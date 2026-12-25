"""Rule-based answer validation — no LLM cost, runs on every chat response.

Every check here is structural: it compares the answer with the sources it was built from and with
the ideas the rewrite model extracted from the question. None depends on what the question is
about. (An earlier version kept per-theme word lists such as "fitrah must mention dates"; those
only ever covered a handful of topics and silently changed confidence for them.)
"""
from __future__ import annotations

import re
from typing import Any

from app.services.query_expansion import _stem, match_themes, theme_priority

# An answer that asks "how much / how many" must stand on a quoted source, not on a summary alone.
QUESTION_TYPE_RULES: list[dict[str, Any]] = [
    {
        "pattern": r"how\s+much|percentage|percent|what\s+rate|how\s+many",
        "must_have_source_types": ["hadith", "quran"],
        "hint": "amount_question_needs_cited_source",
    },
]

# Fewer than this share of the question's ideas found in the sources: they are about something else.
MIN_CONCEPT_COVERAGE = 0.5
LOW_SOURCE_SCORE = 0.25

_BRACKETED = re.compile(r"\[([^\]\n]{2,80})\]")
_REF_NUMBER = re.compile(r"\d+(?::\d+)?")


def _is_refusal(answer: str) -> bool:
    # Imported here: rag_service imports this module.
    from app.services.rag_service import _is_refusal_answer

    return _is_refusal_answer(answer)


def _concept_root(word: str) -> str:
    """A prefix that survives inflection: backbite/backbiting -> backbit, forget/forgets -> forget."""
    root = _stem(word) or word.lower()
    if len(root) > 4 and root.endswith("e"):
        root = root[:-1]
    return root


def concept_coverage(concepts: list[list[str]] | None, texts: list[str]) -> dict[str, int] | None:
    """How many of the question's ideas the sources mention, using the rewrite's concept groups
    (each group is alternative words for one idea; any one covers it). None without concepts."""
    groups = [[w for w in group if isinstance(w, str) and w.strip()] for group in (concepts or [])]
    groups = [g for g in groups if g]
    if not groups:
        return None
    haystack = " ".join(texts).lower()
    covered = sum(1 for group in groups if any(_concept_root(w) in haystack for w in group))
    return {"covered": covered, "total": len(groups)}


def _ref_key(ref: str) -> tuple[str, str]:
    """('quran', '2:255') for 'Quran 2:255', ('sahih', '431') for 'Sahih al-Bukhari 431'; the
    source family plus the number, so formatting differences ('[Quran 2:255]') do not matter."""
    text = ref.strip().strip("[]").lower()
    numbers = _REF_NUMBER.findall(text)
    family = re.match(r"[a-z]+", text)
    return (family.group(0) if family else "", numbers[0] if numbers else "")


def _resolves(cited: str, source_keys: set[tuple[str, str]], source_refs: list[str]) -> bool:
    key = _ref_key(cited)
    if key[1]:
        return key in source_keys
    text = cited.strip().strip("[]").lower()
    return any(text in ref or ref in text for ref in source_refs)


def _answer_citations(answer: str) -> list[str]:
    """Bracketed references the answer text itself makes ('[Quran 2:255]'); other brackets are ignored."""
    return [m for m in _BRACKETED.findall(answer or "") if _REF_NUMBER.search(m) and re.match(r"\s*[A-Za-z]", m)]


def validate_answer(
    question: str,
    answer: str,
    sources: list[dict],
    analysis: dict[str, Any],
    citations: list[str] | None = None,
) -> dict[str, Any]:
    """Returns {valid, issues, confidence, suggested_notice, themes_checked}."""
    citations = citations or []
    themes = analysis.get("themes") or [t["id"] for t in match_themes(question)]
    themes = sorted(themes, key=theme_priority, reverse=True)
    issues: list[str] = []
    refused = _is_refusal(answer or "")

    if not answer or len(answer.strip()) < 20:
        issues.append("answer_too_short")

    if not sources and not refused:
        issues.append("no_sources")

    top_score = max((float(s.get("score", 0)) for s in sources), default=0.0)
    if sources and not refused and top_score < LOW_SOURCE_SCORE:
        issues.append("low_source_score")

    if refused:
        # A refusal that still lists citations contradicts itself.
        if citations:
            issues.append("refusal_with_citations")
    else:
        source_refs = [str(s.get("ref", "")).lower() for s in sources]
        source_keys = {_ref_key(r) for r in source_refs}
        # Every reference the answer or its citation list names must be one of the retrieved sources.
        named = [*citations, *_answer_citations(answer)]
        if sources and any(not _resolves(c, source_keys, source_refs) for c in named):
            issues.append("citation_not_in_sources")
        if sources and len((answer or "").strip()) >= 20 and not citations:
            issues.append("missing_citations")

        coverage = analysis.get("concept_coverage")
        if isinstance(coverage, dict) and coverage.get("total"):
            if coverage.get("covered", 0) / coverage["total"] < MIN_CONCEPT_COVERAGE:
                issues.append("sources_miss_concepts")

    for rule in QUESTION_TYPE_RULES:
        if re.search(rule["pattern"], question, re.I):
            types = {s.get("type", "") for s in sources}
            needed = rule.get("must_have_source_types") or []
            if sources and needed and not any(t in types for t in needed) and not refused:
                issues.append(rule["hint"])

    valid = len(issues) == 0
    if valid:
        confidence = "high"
    elif len(issues) <= 2:
        confidence = "medium"
    else:
        confidence = "low"

    notice = None
    if not valid:
        notice = (
            "This answer may not fully match your question. "
            "Please check the cited sources below or rephrase your question."
        )

    return {
        "valid": valid,
        "issues": issues,
        "confidence": confidence,
        "themes_checked": themes[:2],
        "suggested_notice": notice,
    }
