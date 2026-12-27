"""Unified retrieval: local embeddings + keyword fallback."""
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from app.core.config import get_settings
from app.db import DatabaseUnavailable, get_conn, use_sqlite
from app.services.hybrid_retriever import align_semantic_scores, rerank, semantic_retrieve
from app.services.keyword_search import (
    _hadith_topic_terms,
    _search_hadiths,
    extract_search_terms,
    fetch_duas_by_categories,
    format_curated_answer,
    format_dua_answer,
    format_surah_number_answer,
    format_surah_summary_answer,
    format_verse_answer,
    format_verse_range_answer,
    keyword_retrieve_smart,
)
from app.services.query_expansion import DUA_HINT, HADITH_HINT, PROPHET_HINT, TAFSIR_HINT, build_analysis, get_theme_summary, infer_dua_categories


def _is_surah_number_question(question: str) -> bool:
    from app.services.keyword_search import detect_surah_number_lookup

    return detect_surah_number_lookup(question) is not None


logger = logging.getLogger(__name__)

_CHUNK_COUNT_TTL_S = 600
_SEMANTIC_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="semantic")
_chunk_count_cache: tuple[float, int] | None = None


def _embedding_chunk_count() -> int:
    """Row count of document_chunks — only changes on re-ingestion, so cached per instance."""
    global _chunk_count_cache
    now = time.monotonic()
    if _chunk_count_cache and now - _chunk_count_cache[0] < _CHUNK_COUNT_TTL_S:
        return _chunk_count_cache[1]
    count = _count_embedding_chunks()
    _chunk_count_cache = (now, count)
    return count


def _count_embedding_chunks() -> int:
    try:
        with get_conn() as conn:
            cur = conn.cursor()
            # Only vectors from the model /api/embed serves are searchable (see Settings.semantic_model).
            tag = "json_extract(metadata, '$.embed_model')" if use_sqlite() else "metadata->>'embed_model'"
            mark = "?" if use_sqlite() else "%s"
            cur.execute(f"SELECT COUNT(*) FROM document_chunks WHERE {tag} = {mark}", (get_settings().semantic_model,))
            row = cur.fetchone()
            if use_sqlite():
                return int(row[0] if not isinstance(row, dict) else list(row.values())[0])
            return int(row["count"] if isinstance(row, dict) else row[0])
    except DatabaseUnavailable:
        raise
    except Exception:
        logger.warning("document_chunks count failed; semantic search disabled", exc_info=True)
        return 0


def _retrieve_by_themes(
    question: str,
    lang: str,
    clusters: list[dict],
    analysis: dict[str, Any],
    *,
    wants_tafsir: bool = False,
    wants_prophet_hadith: bool = False,
) -> list[dict] | None:
    """Fast path: fetch only curated theme pins (skips slow broad keyword scan)."""
    if not clusters:
        return None

    from app.services.keyword_search import (
        _fetch_ayah_chunks,
        _fetch_hadith_by_refs,
        _search_duas,
        _search_hadiths,
    )

    candidates: list[dict] = []
    all_keys: list[str] = []
    all_refs: list[str] = []
    dua_cats: list[str] = []
    search_terms: list[str] = list(analysis.get("search_terms") or [])

    for cluster in clusters:
        all_keys.extend(cluster.get("verse_keys") or [])
        all_refs.extend(cluster.get("hadith_refs") or [])
        dua_cats.extend(cluster.get("dua_categories") or [])
        search_terms.extend(cluster.get("terms") or [])

    all_keys = list(dict.fromkeys(all_keys))
    all_refs = list(dict.fromkeys(all_refs))
    dua_cats = list(dict.fromkeys(dua_cats))
    search_terms = list(dict.fromkeys(search_terms))[:6]

    if all_keys:
        candidates.extend(_fetch_ayah_chunks(all_keys))
    if all_refs:
        candidates.extend(_fetch_hadith_by_refs(all_refs))
    if dua_cats:
        candidates.extend(_search_duas(search_terms, 6, dua_cats))
    if wants_prophet_hadith:
        hadith_hits = _search_hadiths(search_terms, 6)
        for h in hadith_hits:
            h["final_score"] = 0.93
        candidates.extend(hadith_hits)

    if not candidates:
        return None

    if wants_tafsir:
        verse_keys = list(dict.fromkeys(
            vk for cluster in clusters for vk in (cluster.get("verse_keys") or [])
        ))
        if verse_keys:
            tafsir_chunks = _fetch_tafsir_chunks(verse_keys)
            for t in tafsir_chunks:
                t["final_score"] = 0.80
            candidates.extend(tafsir_chunks)

    for p in candidates:
        p.setdefault("metadata", {})["theme_pinned"] = True
        if p.get("source_type") == "hadith" and wants_prophet_hadith:
            p["final_score"] = max(float(p.get("final_score", 0)), 0.93)
        else:
            p["final_score"] = 0.85

    merged = rerank(" ".join(analysis.get("search_terms", [question])), candidates, get_settings().rag_retrieval_k)
    return _filter_dua_by_theme(merged, analysis)


def retrieve_for_question(
    question: str,
    lang: str = "en",
    *,
    context_verse_keys: list[str] | None = None,
    extra_terms: list[str] | None = None,
    semantic_queries: list[str] | None = None,
    concepts: list[list[str]] | None = None,
) -> tuple[list[dict], dict[str, Any]]:
    """extra_terms / semantic_queries come from the LLM rewrite (query_analyzer.rewrite_for_retrieval):
    keywords in the translations' own vocabulary and short phrases for vector search."""
    """Retrieve relevant chunks: semantic (bge-m3) when indexed, plus keyword expansion."""
    settings = get_settings()

    from app.services.keyword_search import _fetch_ayah_chunks, _has_surah_context, detect_surah_number, is_verse_query
    from app.services.query_expansion import extract_quote_to_identify, match_themes

    # User pasted a literal translation quote and wants its source verse — this needs
    # exact/near-exact quote matching (quran_identify), not thematic keyword/semantic
    # retrieval, which isn't built for it (see app/services/quran_identify.py docstring).
    quoted = extract_quote_to_identify(question)
    if quoted:
        from app.services.quran_identify import identify as identify_quote

        quote_result = identify_quote(quoted)
        quote_candidates = quote_result["candidates"]
        if quote_candidates and quote_candidates[0]["confidence"] in ("high", "medium"):
            top_verse = quote_candidates[0]["verse_key"]
            chunks = _fetch_ayah_chunks([c["verse_key"] for c in quote_candidates[:3]])
            return chunks, {
                "intent": "verse_lookup",
                "verse_keys": [top_verse],
                "search_terms": extract_search_terms(quoted),
            }
        # No confident match — fall through to the generic retrieval below unchanged,
        # so the user still gets something rather than nothing.

    is_explanation = bool(TAFSIR_HINT.search(question))
    ctx_keys = context_verse_keys or []

    # Route direct verse/surah lookups through keyword_retrieve_smart, but if this is an
    # explanation question augment with tafsir before returning.
    if is_verse_query(question) or _is_surah_number_question(question):
        chunks, analysis = keyword_retrieve_smart(question, lang)
        if ctx_keys:
            analysis = {**analysis, "verse_keys": list(dict.fromkeys((analysis.get("verse_keys") or []) + ctx_keys))}
        if is_explanation or ctx_keys:
            chunks = _augment_with_tafsir(question, chunks, analysis)
        return chunks, analysis

    surah_num = detect_surah_number(question)
    if surah_num and not (PROPHET_HINT.search(question) or HADITH_HINT.search(question)) and not (
        DUA_HINT.search(question) and not _has_surah_context(question)
    ):
        has_theme = bool(match_themes(question))
        if not has_theme:
            chunks, analysis = keyword_retrieve_smart(question, lang)
            if is_explanation:
                chunks = _augment_with_tafsir(question, chunks, analysis)
            return chunks, analysis

    analysis = build_analysis(question, lang, extract_search_terms(question))
    if extra_terms:
        seen = {t.lower() for t in extra_terms}
        analysis = {
            **analysis,
            "search_terms": list(extra_terms) + [t for t in analysis["search_terms"] if t.lower() not in seen],
        }
    if context_verse_keys:
        merged_keys = list(dict.fromkeys((analysis.get("verse_keys") or []) + context_verse_keys))
        analysis = {**analysis, "verse_keys": merged_keys}
    source_filter = analysis["source_filter"]
    matched_clusters = match_themes(question)

    wants_hadith = bool(PROPHET_HINT.search(question) or HADITH_HINT.search(question))

    themed = _retrieve_by_themes(
        question,
        lang,
        matched_clusters,
        analysis,
        wants_tafsir=is_explanation
        or bool(ctx_keys)
        or bool(re.search(r"\b(context|why|meaning|background|story|teach)\b", question, re.I)),
        wants_prophet_hadith=wants_hadith,
    )
    # Regex themes are a coarse stand-in for understanding; when the model has already read
    # the question they may add their pinned sources below but must not replace the search.
    if themed and not extra_terms:
        return themed, analysis

    candidates: list[dict] = []
    # Model-written phrases don't depend on keyword results, so their vector search (an
    # embedding call plus pgvector) runs while the keyword search does.
    semantic_ahead = (
        _SEMANTIC_POOL.submit(semantic_retrieve, semantic_queries, source_filter)
        if semantic_queries and _embedding_chunk_count() > 50
        else None
    )
    kw_chunks, kw_analysis = keyword_retrieve_smart(question, lang, extra_terms, concepts)
    if not (matched_clusters and kw_analysis.get("intent") == "surah_summary"):
        candidates.extend(kw_chunks)
    analysis = {**kw_analysis, **analysis, "search_terms": analysis["search_terms"]}

    from app.services.keyword_search import _fetch_ayah_chunks
    for cluster in ([] if extra_terms else matched_clusters):
        pinned = _fetch_ayah_chunks(cluster.get("verse_keys") or [])
        for p in pinned:
            p["final_score"] = 0.85
            p.setdefault("metadata", {})["theme_pinned"] = True
        candidates.extend(pinned)

    wants_context = is_explanation or bool(ctx_keys) or bool(
        re.search(r"\b(context|why|meaning|background|story|teach)\b", question, re.I)
    )
    if (matched_clusters and wants_context) or (ctx_keys and wants_context):
        all_verse_keys = list(ctx_keys)
        for cluster in matched_clusters:
            all_verse_keys.extend(cluster.get("verse_keys") or [])
        if analysis.get("verse_keys"):
            all_verse_keys.extend(analysis["verse_keys"])
        all_verse_keys = list(dict.fromkeys(all_verse_keys))
        if all_verse_keys:
            tafsir_chunks = _fetch_tafsir_chunks(all_verse_keys)
            for t in tafsir_chunks:
                t["final_score"] = 0.80
            candidates.extend(tafsir_chunks)

    structured_intent = analysis.get("intent") in (
        "surah_summary",
        "verse_lookup",
        "verse_range_lookup",
        "surah_number_lookup",
    )
    # Vector search matches meaning rather than words. With model-written phrases it always
    # runs (that's what catches questions worded unlike the translation); without them it's
    # only a backstop when keyword retrieval came up short.
    # A matched regex theme no longer switches vector search off when the model wrote phrases: the
    # themes are a coarse stand-in for understanding, and on themed questions (fasting, zakat, Friday)
    # the model's phrase is often near-verbatim the hadith that answers it. Only the backstop (no
    # phrases, plenty of keyword results) still defers to a matched theme.
    need_semantic = (
        _embedding_chunk_count() > 50
        and not structured_intent
        and (bool(semantic_queries) or (not matched_clusters and len(candidates) < 5))
    )
    if need_semantic:
        try:
            semantic_hits = (
                semantic_ahead.result() if semantic_ahead is not None else semantic_retrieve([question], source_filter)
            )
            align_semantic_scores(kw_chunks, semantic_hits, settings.rag_min_similarity)
            candidates.extend(semantic_hits)
        except DatabaseUnavailable:
            raise
        except Exception:
            logger.warning(
                "Semantic retrieval failed; continuing with keyword results",
                exc_info=True,
                extra={"event": "semantic_degraded"},
            )

    merged = rerank(
        " ".join(analysis["search_terms"]), candidates, settings.rag_retrieval_k, model_read=bool(extra_terms or semantic_queries)
    )
    merged = _filter_dua_by_theme(merged, analysis)

    if (HADITH_HINT.search(question) or PROPHET_HINT.search(question)) and not any(
        c.get("source_type") == "hadith" for c in merged
    ):
        topic_terms = _hadith_topic_terms(analysis.get("search_terms") or extract_search_terms(question))
        hadith_hits = _search_hadiths(topic_terms or extract_search_terms(question), 6)
        for h in hadith_hits:
            h["final_score"] = 0.93
        if hadith_hits:
            merged = hadith_hits + merged

    if DUA_HINT.search(question) and not any(c.get("source_type") == "dua" for c in merged):
        cats = analysis.get("dua_categories") or infer_dua_categories(question)
        dua_chunks = fetch_duas_by_categories(cats, 3) if cats else []
        if not dua_chunks:
            dua_chunks = fetch_duas_by_categories(["general"], 1)
        for d in dua_chunks:
            d["final_score"] = 0.95
        merged = dua_chunks + merged

    return merged, analysis


def _augment_with_tafsir(question: str, chunks: list[dict], analysis: dict) -> list[dict]:
    """For explanation questions on direct verse lookups, append tafsir for those verses."""
    verse_keys = analysis.get("verse_keys") or []
    if not verse_keys:
        # extract verse refs from already-retrieved quran chunks
        for c in chunks:
            if c.get("source_type") == "quran":
                ref = c.get("source_ref", "")
                parts = ref.replace("Quran ", "").split(":")
                if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                    verse_keys.append(f"{parts[0]}:{parts[1]}")
    if not verse_keys:
        return chunks
    tafsir_chunks = _fetch_tafsir_chunks(verse_keys[:6])
    for t in tafsir_chunks:
        t["final_score"] = 0.80
    return chunks + tafsir_chunks


def _fetch_tafsir_chunks(verse_keys: list[str]) -> list[dict]:
    """Fetch tafsir chunks from document_chunks and tafsir table for given verse keys."""
    if not verse_keys:
        return []
    results = []
    seen: set[str] = set()
    try:
        with get_conn() as conn:
            cur = conn.cursor()
            for vk in verse_keys:
                ref = f"Tafsir Ibn Kathir {vk}"
                if use_sqlite():
                    cur.execute(
                        "SELECT source_ref, content, source_type FROM document_chunks WHERE source_ref = ?",
                        (ref,),
                    )
                else:
                    cur.execute(
                        "SELECT source_ref, content, source_type FROM document_chunks WHERE source_ref = %s",
                        (ref,),
                    )
                row = cur.fetchone()
                if row:
                    if isinstance(row, dict):
                        ref_val, content, stype = row["source_ref"], row["content"], row["source_type"]
                    else:
                        ref_val, content, stype = row[0], row[1], row[2]
                    if ref_val not in seen:
                        seen.add(ref_val)
                        results.append({
                            "source_ref": ref_val,
                            "content": content,
                            "source_type": stype,
                            "similarity": 0.80,
                        })

                if use_sqlite():
                    cur.execute(
                        "SELECT verse_key, source, text FROM tafsir WHERE verse_key = ? AND source IN ('ibn_kathir_en', 'maududi_ur')",
                        (vk,),
                    )
                else:
                    cur.execute(
                        "SELECT verse_key, source, text FROM tafsir WHERE verse_key = %s AND source IN ('ibn_kathir_en', 'maududi_ur')",
                        (vk,),
                    )
                for trow in cur.fetchall() or []:
                    if isinstance(trow, dict):
                        tvk, src, txt = trow["verse_key"], trow["source"], trow["text"]
                    else:
                        tvk, src, txt = trow[0], trow[1], trow[2]
                    ref_val = f"Tafsir {tvk} ({src})"
                    if ref_val in seen:
                        continue
                    seen.add(ref_val)
                    results.append({
                        "source_ref": ref_val,
                        "content": f"Tafsir {src} {tvk}: {txt[:2500]}",
                        "source_type": "tafsir",
                        "similarity": 0.82,
                        "metadata": {"verse_key": tvk, "tafsir_source": src},
                    })
    except DatabaseUnavailable:
        raise
    except Exception:
        logger.warning("Tafsir lookup failed", exc_info=True, extra={"event": "tafsir_degraded"})
    return results


def _filter_dua_by_theme(chunks: list[dict], analysis: dict[str, Any]) -> list[dict]:
    """Drop off-theme duas when a thematic cluster specifies dua_categories."""
    dua_categories = analysis.get("dua_categories") or []
    if not dua_categories:
        return chunks
    filtered: list[dict] = []
    for c in chunks:
        if c.get("source_type") != "dua":
            filtered.append(c)
            continue
        cat = (c.get("metadata") or {}).get("category", "travel")
        if cat in dua_categories:
            filtered.append(c)
    return filtered if filtered else [c for c in chunks if c.get("source_type") != "dua"]


def format_short_answer(
    question: str,
    chunks: list[dict],
    analysis: dict[str, Any],
    lang: str,
) -> str:
    """Return a concise answer; full quotes live in sources for the UI to expand."""
    if analysis.get("intent") == "verse_range_lookup" and analysis.get("surah_number"):
        return format_verse_range_answer(
            analysis["surah_number"],
            analysis["ayah_start"],
            analysis["ayah_end"],
            lang,
        )

    if analysis.get("intent") == "verse_lookup" and analysis.get("verse_keys"):
        if TAFSIR_HINT.search(question):
            tafsir_chunks = [c for c in chunks if c.get("source_type") == "tafsir"]
            if tafsir_chunks:
                tafsir_answer = _build_answer_from_chunks(tafsir_chunks, lang, question)
                if tafsir_answer:
                    return tafsir_answer
        return format_verse_answer(analysis["verse_keys"][0], lang)

    if analysis.get("intent") == "surah_number_lookup" and analysis.get("surah_number"):
        return format_surah_number_answer(analysis["surah_number"], lang)

    if analysis.get("intent") == "surah_summary" and analysis.get("surah_number"):
        return format_surah_summary_answer(analysis["surah_number"], lang, question)

    themes = analysis.get("themes") or []
    if PROPHET_HINT.search(question) or HADITH_HINT.search(question):
        hadith_chunks = [c for c in chunks if c.get("source_type") == "hadith"]
        if hadith_chunks:
            prophet_answer = _build_answer_from_chunks(hadith_chunks, lang, question)
            if prophet_answer:
                return prophet_answer

    if DUA_HINT.search(question):
        dua_answer = format_dua_answer(chunks, lang)
        if dua_answer:
            return dua_answer
        cats = analysis.get("dua_categories") or infer_dua_categories(question)
        if cats:
            fallback_duas = fetch_duas_by_categories(cats, 2)
            dua_answer = format_dua_answer(fallback_duas, lang)
            if dua_answer:
                return dua_answer
        general = fetch_duas_by_categories(["general"], 1)
        general_answer = format_dua_answer(general, lang)
        if general_answer:
            intro = {
                "en": "While there is no single prescribed dua specifically for this topic, Muslims commonly recite:",
                "ur": "اس مخصوص موضوع کی کوئی مخصوص دعا نہیں، مسلمان عام طور پر یہ دعا پڑھتے ہیں:",
                "hi": "इस विशेष विषय की कोई मुकर्रर दुआ नहीं है, मुसलमान आम तौर पर यह दुआ पढ़ते हैं:",
            }
            return f"{intro.get(lang, intro['en'])}\n\n{general_answer}"

    themed = get_theme_summary(themes, lang)
    if themed and not (HADITH_HINT.search(question) or PROPHET_HINT.search(question) or DUA_HINT.search(question)):
        return themed

    curated = format_curated_answer(chunks, lang, analysis)
    if curated:
        return curated

    if DUA_HINT.search(question):
        built = _build_answer_from_chunks(chunks, lang, question)
        if built and re.search(r"[\u0600-\u06FF]", built):
            return built
        if lang == "ur":
            return (
                "اس مخصوص موضوع کی دعا ہمارے مجموعے میں نہیں ہے۔ "
                "ذیل میں قرآن و حدیث سے متعلقہ حوالے دیکھیں۔"
            )
        if lang == "hi":
            return (
                "इस विषय की विशेष दुआ हमारे संग्रह में नहीं है। "
                "नीचे कुरान और हदीस के संबंधित स्रोत देखें।"
            )
        return (
            "We don't have a dedicated dua for this topic in our collection yet. "
            "See the sources below for related Quran and Hadith passages."
        )

    # Always try to surface real content from chunks — never leave users with a generic pointer.
    built = _build_answer_from_chunks(chunks, lang, question)
    if built:
        return built

    if lang == "ur":
        return "ذیل میں آپ کے سوال سے متعلقہ قرآن، حدیث اور دعاؤں کے حوالے ہیں۔"
    if lang == "hi":
        return "नीचे आपके प्रश्न से संबंधित कुरान, हदीस और दुआ के स्रोत हैं।"
    return "See the sources below for relevant Quran, Hadith, and dua passages related to your question."


def _extract_chunk_field(content: str, field: str) -> str:
    """Extract a named field from structured chunk content like 'Field: value. Next: ...'"""
    key = f"{field}: "
    idx = content.find(key)
    if idx < 0:
        return ""
    start = idx + len(key)
    m = re.search(r"\.\s+[A-Z][a-z]+:", content[start:])
    if m:
        return content[start : start + m.start()].strip().rstrip(".")
    return content[start:].strip().rstrip(".")


def _build_answer_from_chunks(chunks: list[dict], lang: str, question: str = "") -> str:
    """Build a concrete answer from top retrieved chunks when no specific formatter matches.

    Ensures users always see actual Quran/Hadith/dua text, not just a navigation hint.
    """
    if not chunks:
        return ""

    intros = {
        "en": "Here is what the Quran, Hadith, and duas say:",
        "ur": "قرآن، حدیث اور دعاؤں سے:",
        "hi": "कुरान, हदीस और दुआओं से:",
    }

    parts: list[str] = []
    wants_tafsir = bool(TAFSIR_HINT.search(question))

    # Tafsir-first when user asks for explanation / commentary
    if wants_tafsir:
        for chunk in chunks[:6]:
            if chunk.get("source_type") != "tafsir":
                continue
            content = chunk.get("content", "")
            ref = chunk.get("source_ref", "")
            body = re.sub(r"^Tafsir\s+\S+\s+[\d:]+\s*:\s*", "", content, count=1)
            body = re.sub(r"^Tafsir\s+\S+\s+[\d:]+\s*:\s*", "", body, count=1)
            sentences = re.split(r"(?<=[.!?])\s+", body.strip())
            text = " ".join(sentences[:3]).strip()[:360]
            if len(text) > 30:
                parts.append(f"• {ref}\n{text}")
            if len(parts) >= 2:
                break

    # Dua chunks → use the dedicated formatter (it already knows the content format)
    dua_chunks = [c for c in chunks[:6] if c.get("source_type") == "dua"]
    if dua_chunks:
        dua_text = format_dua_answer(dua_chunks, lang)
        if dua_text:
            parts.append(dua_text)

    # Quran and hadith chunks → extract the translation text
    for chunk in chunks[:8]:
        if len(parts) >= 3:
            break
        stype = chunk.get("source_type", "")
        content = chunk.get("content", "")
        ref = chunk.get("source_ref", "")

        if stype == "dua":
            continue  # already handled above

        if stype == "quran":
            if lang == "ur":
                text = _extract_chunk_field(content, "Urdu")
            elif lang == "hi":
                text = _extract_chunk_field(content, "Hindi") or _extract_chunk_field(content, "English")
            else:
                text = _extract_chunk_field(content, "English")
            if text and len(text) > 10:
                parts.append(f"• {ref}\n{text[:320]}")

        elif stype == "hadith":
            text = _extract_chunk_field(content, "English")
            if text and len(text) > 15:
                parts.append(f"• {ref}\n{text[:320]}")

        elif stype == "tafsir":
            # Strip the "Tafsir src key: " prefix and take the first sentence(s)
            body = re.sub(r"^Tafsir\s+\S+\s+[\d:]+\s*:\s*", "", content, count=1)
            sentences = re.split(r"(?<=[.!?])\s+", body.strip())
            text = " ".join(sentences[:2]).strip()[:280]
            if len(text) > 30:
                parts.append(f"• {ref}\n{text}")

    if not parts:
        return ""

    intro = intros.get(lang, intros["en"])
    return intro + "\n\n" + "\n\n".join(parts)


# Backward-compatible alias
format_answer_from_chunks = format_short_answer
