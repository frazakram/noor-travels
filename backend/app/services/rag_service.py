import hashlib
import json
import logging
import re
import time
from typing import Any, Callable

from openai import APIError, OpenAI

from app.core.config import get_settings
from app.services.answer_validator import concept_coverage, validate_answer
from app.services.cache import get_cached, make_cache_key, set_cached
from app.services.hybrid_retriever import rerank
from app.services.retrieval import format_short_answer, retrieve_for_question
from app.services.llm import complete, groq_client, groq_models, openai_client
from app.services.query_analyzer import analyze_query

logger = logging.getLogger(__name__)

STRUCTURED_INTENTS = {"surah_summary", "verse_lookup", "verse_range_lookup", "surah_number_lookup"}

# progress(stage, data) reports real pipeline steps to a streaming client:
# "understanding" → "searching" {keywords} → "found" {sources} → "writing".
Progress = Callable[[str, dict[str, Any]], None]


def _no_progress(_stage: str, _data: dict[str, Any]) -> None:
    pass


def _rewrite_for_retrieval(question: str, history: list[dict[str, str]] | None = None) -> dict[str, Any]:
    """Model understanding of the question for retrieval; {} (word matching only) if unavailable."""
    from app.services.llm import rewrite_models
    from app.services.query_analyzer import rewrite_for_retrieval

    try:
        rewrite = rewrite_for_retrieval(groq_client(timeout=6.0), rewrite_models(), question, history)
    except Exception as exc:
        logger.warning(
            "Query rewrite failed; using word matching only: %s",
            str(exc)[:200],
            extra={"event": "rewrite_degraded", "reason": type(exc).__name__},
        )
        return {}
    if not rewrite:
        return {}
    return {
        "llm_keywords": rewrite["keywords"],
        "llm_concepts": rewrite["concepts"],
        "llm_phrases": rewrite["phrases"],
        "llm_standalone": rewrite["standalone"],
        "llm_follow_up": rewrite["follow_up"],
    }

SYSTEM_PROMPT = """You are Noor Safar — an Islamic learning chat assistant for travelers.

YOUR TASK: report what the RETRIEVED SOURCES say about the user's question. Decide which case applies:
1. The sources answer it, directly or through a general statement that covers the user's case
   ("the prayer in a journey was kept at two rak'at" covers Zuhr while travelling; "whoever forgets
   a prayer should pray it when he remembers" covers an overslept Fajr): answer from them.
2. The sources address part of it or a closely related point: say what they do say, cite it, and say
   plainly which part they do not settle.
3. No source is about the question's topic at all: reply with ONLY the refusal phrase given in the user
   message (in the requested response language).
Prefer case 1 or 2 whenever a source is about the topic; case 3 is only for sources on other topics.

GROUNDING (never break these):
- Every fact must come from the retrieved sources, never from your own knowledge of Islam or anything else,
  and every claim must be followed by its citation in brackets.
- Attribute what you report ("Aisha narrated that...", "The Quran says..."), in the sources' own terms.
- Do NOT invent verse numbers, hadith numbers, or dua names.
- Do NOT issue fatwas, personal rulings, or religious opinions of your own.
- Report what a narration describes; do not turn an event into a general ruling (a hadith that
  something happened is not a statement that it is permitted for everyone).
- If the sources do not settle a question that scholars differ on, say what the sources say, note that
  scholars hold different views, and suggest consulting a qualified scholar.

LANGUAGE RULES (strict):
- Write the entire explanation ONLY in the requested response language.
- Do NOT mix Hindi, Urdu, and English in the explanation text.
- Arabic script may appear ONLY when directly quoting a dua or ayah from sources.
- If response language is English: explanation in English; quote Arabic then give meaning in English.
- If response language is Urdu: explanation in Urdu script only.
- If response language is Hindi: explanation in Devanagari Hindi only.

TRANSLITERATION RULES:
- If include_transliteration is true: put ALL roman transliterations in the separate "transliteration" field (not in answer).
- transliteration field: roman Latin script for Arabic quotes and key terms, one per line.
  Never put source references there (they belong in "citations"); if nothing Arabic is quoted, use "".
- If include_transliteration is false: leave transliteration as empty string.

Citation format: [Quran 2:255], [Sahih al-Bukhari 431], [Dua travel-4]
Write plain text: no markdown (no *, **, #, or bullet symbols).

Return JSON:
{
  "answer": "explanation in requested language ONLY, every fact from the sources",
  "transliteration": "roman transliterations or empty string",
  "citations": ["only citations that appear verbatim in the retrieved sources"],
  "confidence": "high|medium|low"
}"""


def _extract_verse_keys_from_text(text: str) -> list[str]:
    keys: list[str] = []
    for match in re.finditer(r"(?:quran\s*)?(\d{1,3}):(\d{1,3})", text, re.I):
        keys.append(f"{int(match.group(1))}:{int(match.group(2))}")
    return list(dict.fromkeys(keys))


def _history_verse_keys(history: list[dict[str, str]]) -> list[str]:
    """Verses cited earlier in the conversation, for a question the model judged a follow-up."""
    keys: list[str] = []
    for turn in history[-8:]:
        keys.extend(_extract_verse_keys_from_text(turn.get("content", "")))
    return list(dict.fromkeys(keys))


def _normalize_source_score(score: float) -> float:
    return round(min(1.0, max(0.0, float(score))), 3)


def _chunk_sources(chunks: list[dict]) -> list[dict]:
    return [
        {
            "ref": c["source_ref"],
            "type": c["source_type"],
            "snippet": c["content"][:280],
            "score": _normalize_source_score(c.get("final_score", c.get("similarity", 0))),
        }
        for c in chunks
    ]


def _prioritize_chunks_for_question(question: str, chunks: list[dict]) -> list[dict]:
    from app.services.query_expansion import HADITH_HINT, PROPHET_HINT, TAFSIR_HINT

    if not chunks:
        return chunks
    if HADITH_HINT.search(question) or PROPHET_HINT.search(question):
        hadith = [c for c in chunks if c.get("source_type") == "hadith"]
        other = [c for c in chunks if c.get("source_type") != "hadith"]
        if hadith:
            return hadith + other
    if not TAFSIR_HINT.search(question):
        return chunks
    tafsir = [c for c in chunks if c.get("source_type") == "tafsir"]
    other = [c for c in chunks if c.get("source_type") != "tafsir"]
    return tafsir + other


def chat(
    question: str,
    lang: str = "en",
    history: list[dict[str, str]] | None = None,
    response_lang: str | None = None,
    include_transliteration: bool = True,
    progress: Progress = _no_progress,
) -> dict[str, Any]:
    """Answer a question; every answer, whichever path produced it, is logged as chat_answer."""
    started = time.perf_counter()
    marks: dict[str, float] = {}

    def timed(stage: str, data: dict[str, Any]) -> None:
        marks.setdefault(stage, time.perf_counter())
        progress(stage, data)

    result = _answer(question, lang, history, response_lang, include_transliteration, timed)
    _log_answer(question, response_lang or lang, history or [], result, started, marks)
    return result


# Step durations come from the progress marks: each step runs until the next mark. A step that
# didn't happen (cached answer, structured lookup without the model) has no entry.
_STEPS = (("understanding", "rewrite_ms"), ("searching", "retrieve_ms"), ("found", "prepare_ms"), ("writing", "answer_ms"))


def _log_answer(
    question: str, lang: str, history: list, result: dict[str, Any], started: float, marks: dict[str, float]
) -> None:
    """One line per answer: what produced it, whether it refused, and where the time went.
    No question text (it can contain personal details), only a fingerprint to count repeats."""
    end = time.perf_counter()
    points = sorted([*((marks[stage], name) for stage, name in _STEPS if stage in marks)])
    steps = {}
    for i, (at, name) in enumerate(points):
        steps[name] = round(((points[i + 1][0] if i + 1 < len(points) else end) - at) * 1000)
    if points:
        steps["analyze_ms"] = round((points[0][0] - started) * 1000)
    sources = result.get("sources") or []
    data = {
        "mode": result.get("mode", "unknown"),
        "llm_model": result.get("llm_model"),
        "cached": bool(result.get("from_cache")),
        "refused": _is_refusal_answer(result.get("answer") or ""),
        "confidence": result.get("confidence"),
        "sources": len(sources),
        "source_types": sorted({s.get("type") for s in sources if s.get("type")}),
        "citations": len(result.get("citations") or []),
        "lang": lang,
        "history_turns": len(history),
        "q_fingerprint": hashlib.sha256(" ".join(question.lower().split()).encode()).hexdigest()[:12],
        "q_chars": len(question),
        "total_ms": round((end - started) * 1000),
        **steps,
    }
    logger.info("chat answer", extra={"event": "chat_answer", "data": data})


def _answer(
    question: str,
    lang: str,
    history: list[dict[str, str]] | None,
    response_lang: str | None,
    include_transliteration: bool,
    progress: Progress,
) -> dict[str, Any]:
    settings = get_settings()
    history = history or []
    out_lang = response_lang or lang
    # Whether a question continues the conversation is decided in exactly one place: the
    # rewrite model, which reads the recent turns. Until it says "follow-up", a question stands
    # alone, so an earlier topic can never leak into a new one.
    standalone = question.strip()
    history_verse_keys: list[str] = []

    history_tail = " ".join(m["content"] for m in history[-2:])
    cache_key = make_cache_key(question, out_lang, history_tail, include_transliteration)
    cached = get_cached(cache_key)
    if cached:
        cached["from_cache"] = True
        return cached

    if settings.use_groq_chat:
        from app.services.keyword_search import analyze_keyword_query

        # analyze_keyword_query recognises surah/verse questions; a structured intent must
        # not also carry keyword themes ("Surah Al-Asr" is not about Asr prayer timing).
        _la = analyze_keyword_query(standalone, out_lang)
        if _la.get("intent") in STRUCTURED_INTENTS:
            _la = {**_la, "themes": []}
        else:
            progress("understanding", {})
            # The model reads the raw question with the conversation and resolves follow-ups itself.
            rewrite = _rewrite_for_retrieval(question, history)
            if history and rewrite.get("llm_follow_up") and rewrite.get("llm_standalone"):
                standalone = rewrite["llm_standalone"]
                history_verse_keys = _history_verse_keys(history)
                _la = analyze_keyword_query(standalone, out_lang)
                if _la.get("intent") in STRUCTURED_INTENTS:
                    _la = {**_la, "themes": []}
            _la = {**_la, **rewrite}
        progress("searching", {"keywords": (_la.get("llm_keywords") or _la.get("search_terms") or [])[:6]})
        local_analysis = {
            **_la,
            "search_queries_en": _la.get("search_terms") or [standalone],
            "standalone_question": standalone,
            "history_verse_keys": history_verse_keys,
        }
        client = groq_client()
        try:
            result = _chat_with_openai(
                client,
                question,
                out_lang,
                history,
                include_transliteration,
                analysis=local_analysis,
                cache_key=cache_key,
                models=groq_models(),
                mode="groq",
                progress=progress,
            )
            result = _apply_validation(question, result)
            set_cached(cache_key, result)
            return result
        except APIError as exc:
            # Any Groq failure (quota, auth, 5xx, network) degrades to the grounded
            # local answer instead of a 500 — always logged so the degrade is visible.
            logger.error(
                "Groq chat failed, serving local answer: %s",
                str(exc)[:300],
                extra={"event": "chat_degraded", "provider": "groq", "reason": type(exc).__name__},
            )
        return _chat_local(
            question,
            out_lang,
            include_transliteration,
            reason="Groq unavailable",
            standalone=standalone,
            history_verse_keys=history_verse_keys,
        )

    if not settings.use_openai_chat:
        return _chat_local(
            question,
            out_lang,
            include_transliteration,
            cache_key=cache_key,
            intentional_local=True,
            standalone=standalone,
            history_verse_keys=history_verse_keys,
        )

    client = openai_client()
    try:
        result = _chat_with_openai(
            client,
            question,
            out_lang,
            history,
            include_transliteration,
            analysis=None,
            cache_key=cache_key,
        )
        result = _apply_validation(question, result)
        set_cached(cache_key, result)
        return result
    except APIError as exc:
        if not _is_quota_or_auth_error(exc):
            raise
        logger.error(
            "OpenAI chat failed, serving local answer: %s",
            str(exc)[:300],
            extra={"event": "chat_degraded", "provider": "openai", "reason": type(exc).__name__},
        )
        return _chat_local(
            question,
            out_lang,
            include_transliteration,
            reason=str(exc.message) if hasattr(exc, "message") else "OpenAI unavailable",
            standalone=standalone,
            history_verse_keys=history_verse_keys,
        )


def _is_quota_or_auth_error(exc: APIError) -> bool:
    code = getattr(exc, "code", None) or ""
    body = str(exc).lower()
    return code in ("insufficient_quota", "rate_limit_exceeded", "invalid_api_key") or "quota" in body


def _public_analysis(analysis: dict, chunks: list[dict] | None = None) -> dict:
    out = {
        "intent": analysis.get("intent", ""),
        "detected_language": analysis.get("detected_language", ""),
        "sources_searched": analysis.get("source_filter", []),
        "themes": analysis.get("themes", []),
    }
    # How many of the model's ideas for this question the sources mention (answer_validator reads it).
    coverage = concept_coverage(analysis.get("llm_concepts"), [c.get("content", "") for c in chunks or []])
    if coverage:
        out["concept_coverage"] = coverage
    return out


def _apply_validation(question: str, result: dict[str, Any]) -> dict[str, Any]:
    """Run rule-based checks; adjust confidence and surface issues."""
    analysis = result.get("analysis") or {}
    if isinstance(analysis, dict) and "themes" not in analysis:
        from app.services.query_expansion import build_analysis
        from app.services.keyword_search import extract_search_terms

        full = build_analysis(question, analysis.get("detected_language", "en"), extract_search_terms(question))
        analysis = {**full, **analysis}

    validation = validate_answer(
        question,
        result.get("answer", ""),
        result.get("sources") or [],
        analysis,
        result.get("citations") or [],
    )
    result["validation"] = {
        "valid": validation["valid"],
        "issues": validation["issues"],
        "themes_checked": validation.get("themes_checked", []),
    }
    if not validation["valid"]:
        result["confidence"] = validation["confidence"]
        if validation.get("suggested_notice") and not result.get("notice"):
            result["notice"] = validation["suggested_notice"]
    return result


def _chat_local(
    question: str,
    out_lang: str,
    include_transliteration: bool,
    reason: str = "",
    cache_key: str | None = None,
    intentional_local: bool = False,
    standalone: str | None = None,
    history_verse_keys: list[str] | None = None,
) -> dict[str, Any]:
    query = standalone or question
    chunks, analysis = retrieve_for_question(
        query,
        out_lang,
        context_verse_keys=history_verse_keys or [],
    )
    from app.services.query_expansion import HADITH_HINT, PROPHET_HINT

    wants_hadith = bool(HADITH_HINT.search(query) or PROPHET_HINT.search(query))
    hadith_reserve: list[dict] = []
    if wants_hadith:
        curated = [
            c
            for c in chunks
            if c.get("source_type") == "hadith"
            and (c.get("metadata") or {}).get("curated")
        ]
        if curated:
            hadith_reserve = curated
        else:
            hadith_reserve = sorted(
                [c for c in chunks if c.get("source_type") == "hadith"],
                key=lambda c: float(c.get("final_score", c.get("similarity", 0))),
                reverse=True,
            )[:3]
    if analysis.get("intent") not in ("verse_lookup", "verse_range_lookup"):
        chunks = rerank(" ".join(analysis.get("search_terms", [query])), chunks, get_settings().rag_final_k)
    if hadith_reserve:
        seen = {c.get("source_ref") for c in chunks}
        for h in hadith_reserve:
            if h.get("source_ref") not in seen:
                chunks.insert(0, h)
    if wants_hadith:
        for c in chunks:
            if c.get("source_type") == "hadith":
                c["final_score"] = max(float(c.get("final_score", c.get("similarity", 0))), 0.9)
    chunks = _prioritize_chunks_for_question(query, chunks)

    if not chunks:
        result = {
            "answer": _no_result_message(out_lang),
            "transliteration": "",
            "citations": [],
            "sources": [],
            "confidence": "low",
            "analysis": _public_analysis(analysis),
            "from_cache": False,
            "mode": "local",
        }
        if intentional_local:
            result["notice"] = _local_mode_notice(out_lang)
        elif reason:
            result["notice"] = _fallback_notice(out_lang, reason)
        return _apply_validation(question, result)

    answer = format_short_answer(query, chunks, analysis, out_lang)
    source_limit = 20 if analysis.get("intent") == "verse_range_lookup" else 6
    citations = [_ref_from_chunk(c) for c in chunks[: min(4, source_limit)]]
    confidence = (
        "high"
        if analysis.get("intent") in ("surah_summary", "verse_lookup", "verse_range_lookup")
        else "medium"
    )
    source_snippet_len = 600

    result = {
        "answer": answer,
        "transliteration": "",
        "citations": citations,
        "confidence": confidence,
        "sources": [
            {
                "ref": c["source_ref"],
                "type": c["source_type"],
                "snippet": _clean_source_snippet(c["content"], source_snippet_len),
                "score": _normalize_source_score(c.get("final_score", c.get("similarity", 0))),
            }
            for c in chunks[:source_limit]
        ],
        "analysis": _public_analysis(analysis),
        "from_cache": False,
        "mode": "local",
    }
    if intentional_local:
        result["notice"] = _local_mode_notice(out_lang)
    elif reason:
        result["notice"] = _fallback_notice(out_lang, reason)

    result = _apply_validation(question, result)
    if cache_key:
        set_cached(cache_key, result)
    return result


def _local_mode_notice(lang: str) -> str:
    notes = {
        "en": "Answers are generated from your local Quran, Hadith, and dua database (no paid AI). Expand sources to verify.",
        "ur": "جوابات مقامی قرآن، حدیث اور دعا کے ڈیٹابیس سے ہیں (بلا معاوضہ AI)۔ تصدیق کے لیے ذرائع دیکھیں۔",
        "hi": "उत्तर स्थानीय कुरान, हदीस और दुआ डेटाबेस से हैं (मुफ़्त AI नहीं)। सत्यापन के लिए स्रोत देखें।",
    }
    return notes.get(lang, notes["en"])


def _fallback_notice(lang: str, reason: str) -> str:
    notes = {
        "en": "AI summary unavailable (OpenAI quota). Showing matching sources from local database.",
        "ur": "AI خلاصہ دستیاب نہیں (OpenAI کوٹہ)۔ مقامی ڈیٹابیس سے ملتے جلے ذرائع دکھائے جا رہے ہیں۔",
        "hi": "AI सारांश उपलब्ध नहीं (OpenAI कोटा)। स्थानीय डेटाबेस से मिलते-जुलते स्रोत दिखाए जा रहे हैं।",
    }
    return notes.get(lang, notes["en"])


def _format_keyword_answer(chunks: list[dict], lang: str) -> str:
    intros = {
        "en": "Here are the closest matches from Quran, Hadith, and duas:",
        "ur": "قرآن، حدیث اور دعاؤں سے ملتے جلے نتائج:",
        "hi": "कुरान, हदीस और दुआओं से मिलते-जुलते परिणाम:",
    }
    lines = [intros.get(lang, intros["en"])]
    for c in chunks[:3]:
        snippet = c["content"][:500].strip()
        lines.append(f"\n• {c['source_ref']}\n{snippet}")
    return "\n".join(lines)


def _top_chunk_score(chunks: list[dict]) -> float:
    return max((float(c.get("final_score", c.get("similarity", 0))) for c in chunks), default=0.0)


def _is_generic_pointer(answer: str) -> bool:
    lower = answer.lower()
    return any(
        p in lower
        for p in (
            "see the sources below",
            "ذیل میں",
            "नीचे",
            "could not find",
        )
    )



def _theme_source_texts(themes: list[str]) -> list[str]:
    """Text of the verses and hadith a curated theme summary is built on."""
    from app.services.keyword_search import _fetch_ayah_chunks, _fetch_hadith_by_refs
    from app.services.query_expansion import _CLUSTER_BY_ID

    keys: list[str] = []
    refs: list[str] = []
    for theme in themes:
        cluster = _CLUSTER_BY_ID.get(theme) or {}
        keys.extend(cluster.get("verse_keys") or [])
        refs.extend(cluster.get("hadith_refs") or [])
    pinned = _fetch_ayah_chunks(list(dict.fromkeys(keys))) + _fetch_hadith_by_refs(list(dict.fromkeys(refs)))
    return [c.get("content", "") for c in pinned]


def _try_fast_local_answer(
    question: str,
    standalone: str,
    out_lang: str,
    chunks: list[dict],
    merged_analysis: dict[str, Any],
    cache_key: str,
    mode: str,
) -> dict[str, Any] | None:
    """Return a grounded local answer without calling the LLM when retrieval is confident."""
    if not chunks:
        return None

    answer = format_short_answer(standalone or question, chunks, merged_analysis, out_lang)
    if not answer or len(answer.strip()) < 20 or _is_refusal_answer(answer):
        return None

    intent = merged_analysis.get("intent", "")
    themes = merged_analysis.get("themes") or []
    top_score = _top_chunk_score(chunks)

    from app.services.query_expansion import get_theme_summary

    # Only hand-written answers skip the LLM: structured surah/verse answers and curated
    # theme summaries. Anything else is a raw snippet dump, which the LLM does far better.
    if intent in STRUCTURED_INTENTS:
        confidence = "high"
    elif get_theme_summary(themes, out_lang):
        # A curated summary answers a whole theme and is chosen by a regex. If the model read the
        # question as something narrower ("what invalidates the fast", "قصر نماز") and the sources
        # that summary rests on don't mention every idea the question needs, the summary would
        # answer a different question: the model writes from the retrieved sources instead.
        concepts = merged_analysis.get("llm_concepts")
        if concepts:
            coverage = concept_coverage(concepts, _theme_source_texts(themes))
            if coverage and coverage["covered"] < coverage["total"]:
                return None
        confidence = "high"
    else:
        return None

    result = {
        "answer": answer,
        "transliteration": "",
        "citations": [_ref_from_chunk(c) for c in chunks[:4]],
        "confidence": confidence,
        "sources": _chunk_sources(chunks),
        "analysis": _public_analysis(merged_analysis, chunks),
        "from_cache": False,
        "mode": f"{mode}_local",
    }
    set_cached(cache_key, result)
    return result


def _chat_with_openai(
    client: OpenAI,
    question: str,
    out_lang: str,
    history: list[dict[str, str]],
    include_transliteration: bool,
    analysis: dict[str, Any] | None,
    cache_key: str,
    models: list[str] | None = None,
    mode: str = "openai",
    progress: Progress = _no_progress,
) -> dict[str, Any]:
    analysis = analysis or analyze_query(client, question, out_lang, history)
    search_queries = analysis["search_queries_en"]
    source_filter = analysis["source_filter"] or ["quran", "hadith", "dua"]
    standalone = analysis.get("standalone_question") or question
    history_verse_keys = analysis.get("history_verse_keys") or []

    # Always use local/unified retrieval (bge-m3 when indexed)
    chunks, _ = retrieve_for_question(
        standalone or question,
        out_lang,
        context_verse_keys=history_verse_keys,
        extra_terms=analysis.get("llm_keywords"),
        semantic_queries=analysis.get("llm_phrases"),
        concepts=analysis.get("llm_concepts"),
    )
    chunks = _prioritize_chunks_for_question(standalone or question, chunks)
    chunks = rerank(
        standalone, chunks, get_settings().rag_final_k,
        model_read=bool(analysis.get("llm_keywords") or analysis.get("llm_phrases")),
    )
    progress("found", {"sources": [c["source_ref"] for c in chunks[:6]]})

    from app.services.keyword_search import extract_search_terms
    from app.services.query_expansion import build_analysis

    merged_analysis = {
        **build_analysis(standalone or question, out_lang, extract_search_terms(standalone or question)),
        **(analysis or {}),
    }
    fast = _try_fast_local_answer(
        question, standalone or question, out_lang, chunks, merged_analysis, cache_key, mode
    )
    if fast:
        return fast

    if not chunks:
        result = {
            "answer": _no_result_message(out_lang),
            "transliteration": "",
            "citations": [],
            "sources": [],
            "confidence": "low",
            "analysis": _public_analysis(analysis),
            "from_cache": False,
        }
        return result

    context = "\n\n---\n\n".join(
        f"SOURCE: [{c['source_ref']}] ({c['source_type']})\n{c['content'][:900]}"
        for c in chunks[:6]
    )

    lang_name = {"en": "English", "ur": "Urdu", "hi": "Hindi"}.get(out_lang, "English")
    refusal_phrase = _localized_refusal(out_lang)

    # Build conversation turns: include last 6 history turns for context
    prior_turns: list[dict] = []
    for h in (history or [])[-6:]:
        if h.get("role") in ("user", "assistant") and h.get("content"):
            prior_turns.append({"role": h["role"], "content": str(h["content"])[:600]})

    llm_messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    llm_messages.extend(prior_turns)
    llm_messages.append({
        "role": "user",
        "content": (
            f"Response language: {lang_name} ONLY\n"
            f"Refusal phrase (only if no source is about the topic): {refusal_phrase}\n"
            f"Include transliteration field: {include_transliteration}\n"
            f"User question: {standalone}\n"
            f"Original message: {question}\n\n"
            f"RETRIEVED SOURCES (these are the ONLY facts you may use):\n{context}\n\n"
            "Use only facts from the RETRIEVED SOURCES above and cite every claim. "
            "Refuse only if no source is about this topic."
        ),
    })

    progress("writing", {})
    response = complete(
        client,
        models or [get_settings().chat_model],
        messages=llm_messages,
        response_format={"type": "json_object"},
        temperature=0,
        # gpt-oss counts its hidden reasoning against this cap; at 450 a long cited answer was cut
        # off mid-JSON (json_validate_failed) and chat silently fell back to another model.
        # Only generated tokens are billed, so the headroom costs nothing on short answers.
        max_tokens=1000,
    )

    try:
        parsed = json.loads(response.choices[0].message.content or "{}")
    except ValueError:
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    answer = (parsed.get("answer") or "").strip()
    if not answer or len(answer) < 12:
        fallback = format_short_answer(standalone or question, chunks, merged_analysis, out_lang)
        if fallback and not _is_refusal_answer(fallback):
            answer = fallback
    # The model refuses when the retrieved sources don't answer the question. Keep that:
    # replacing it with a dump of those same off-topic snippets reads as a wrong answer.
    refused = _is_refusal_answer(answer)

    citations = [] if refused else _validate_citations(parsed.get("citations", []), chunks)
    transliteration = _clean_transliteration(parsed.get("transliteration", "")) if include_transliteration else ""

    result = {
        "answer": answer,
        "transliteration": transliteration,
        "citations": citations,
        "confidence": "low" if refused else parsed.get("confidence", "medium"),
        "sources": _chunk_sources(chunks),
        "analysis": _public_analysis(analysis, chunks[:6]),
        "from_cache": False,
        "mode": mode,
        # The model that actually answered: differs from GROQ_CHAT_MODEL when it fell back.
        "llm_model": getattr(response, "model", None),
    }

    set_cached(cache_key, result)
    return result


_SOURCE_REF = re.compile(
    r"\[?\b(?:Quran|Tafsir|Dua|Sahih\s+al-\w+|Sunan\s+\w+(?:\s+\w+)?|Jami`?\s*at-Tirmidhi)\s+[\w:-]+(?:\s*\([^)]*\))?\]?",
    re.I,
)


def _clean_transliteration(text: Any) -> str:
    """Transliteration is Arabic in Latin letters. The model sometimes fills it with source
    references instead; those are already shown as citations, so drop them."""
    if not isinstance(text, str):
        return ""
    lines = (_SOURCE_REF.sub("", line).strip(" ,;·-") for line in text.splitlines())
    return "\n".join(line for line in lines if re.search(r"[A-Za-z]{2}", line))


def ask(query: str, lang: str = "en") -> dict[str, Any]:
    return chat(query, lang, history=[], response_lang=lang, include_transliteration=True)


def _validate_citations(citations: list, chunks: list[dict]) -> list[str]:
    if not citations:
        return [_ref_from_chunk(c) for c in chunks[:3]]

    chunk_text = " ".join(c["source_ref"] + " " + c["content"] for c in chunks).lower()
    valid = []
    for cite in citations:
        cite_l = str(cite).lower()
        # Whole-number matches only: a hallucinated "Bukhari 43" must not pass
        # because "431" appears somewhere in the retrieved text.
        nums = re.findall(r"\d+:\d+|\d+", cite_l)
        matched = any(
            re.search(rf"(?<![\d:]){re.escape(n)}(?![\d:])", chunk_text) for n in nums
        )
        if matched or (not nums and cite_l in chunk_text):
            valid.append(cite)
    return valid or [_ref_from_chunk(c) for c in chunks[:2]]


def _clean_source_snippet(content: str, max_len: int) -> str:
    text = content.strip()
    if len(text) <= max_len:
        return text
    return text[: max_len - 1].rstrip() + "…"


def _ref_from_chunk(c: dict) -> str:
    return c["source_ref"]


def _refusal_phrases() -> tuple[str, ...]:
    return (
        "could not find a cited answer",
        "could not find a cited answer for this question",
        "میں قرآن",
        "मैं कुरान",
    )


def _is_refusal_answer(answer: str) -> bool:
    lower = (answer or "").lower()
    return any(p in lower for p in _refusal_phrases())


def _localized_refusal(lang: str) -> str:
    messages = {
        "en": "I could not find a cited answer for this question in the available Quran, Hadith, and dua sources.",
        "ur": "میں قرآن، حدیث اور دعاؤں میں اس سوال کا حوالہ شدہ جواب نہیں ڈھونڈ سکا۔",
        "hi": "मैं कुरान, हदीस और दुआओं में इस प्रश्न का उद्धृत उत्तर नहीं ढूंढ सका।",
    }
    return messages.get(lang, messages["en"])


def _no_result_message(lang: str) -> str:
    messages = {
        "en": "I could not find a cited answer in the Quran, Hadith, or duas for this question. Try rephrasing or ask about travel, prayer, patience, or remembrance.",
        "ur": "میں قرآن، حدیث یا دعاؤں میں اس سوال کا حوالہ شدہ جواب نہیں ڈھونڈ سکا۔ براہ کرم سوال دوسرے الفاظ میں پوچھیں۔",
        "hi": "मैं कुरान, हदीस या दुआओं में इस प्रश्न का उद्धृत उत्तर नहीं ढूंढ सका। कृपया प्रश्न दोबारा पूछें।",
    }
    return messages.get(lang, messages["en"])
