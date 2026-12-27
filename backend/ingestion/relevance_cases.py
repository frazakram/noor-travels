"""Thematic cases for eval_relevance.py, resolved against the corpus at run time.

Hadith numbers in this dataset are its own sequential ids, not sunnah.com's, so no case copies a
number from outside. A case names what a right answer must draw on, and the hadith it may cite are
looked up by their chapter and wording in the database the pipeline itself searches:

    verses          {"4:101": "shorten"}   Quran verses; the word must occur in the translation (unit-tested)
    chapters        ["Fasting"]            hadith chapters (chapter_en) a right answer may cite
    contains_any    ["journey", "travel"]  narrows those chapters to hadith whose text has one of these words
    phrases         ["after defecation"]   also accepts any hadith, in any chapter, whose text has the phrase
                                           (for a hadith that states the rule but is filed elsewhere)
    prefixes        ["Dua travel"]         other citation prefixes (duas)
    forbid          [...]                  phrases that mark a wrong answer

Data: ingestion/data/relevance_thematic.json
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

DATA = Path(__file__).resolve().parent / "data" / "relevance_thematic.json"


def load_thematic() -> list[dict]:
    return json.loads(DATA.read_text(encoding="utf-8"))


def _db() -> sqlite3.Connection:
    from app.db import SQLITE_PATH

    conn = sqlite3.connect(SQLITE_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def hadith_refs(case: dict, conn: sqlite3.Connection) -> list[str]:
    """Exact references ("Sahih al-Bukhari 1074") of the hadith the case accepts."""
    chapters, words, phrases = case.get("chapters") or [], case.get("contains_any") or [], case.get("phrases") or []
    refs: list[str] = []
    if chapters or words:
        sql, args = "SELECT reference FROM hadiths WHERE 1=1", []
        if chapters:
            sql += f" AND chapter_en IN ({','.join('?' * len(chapters))})"
            args += chapters
        if words:
            sql += " AND (" + " OR ".join("lower(english) LIKE ?" for _ in words) + ")"
            args += [f"%{w.lower()}%" for w in words]
        refs += [r["reference"] for r in conn.execute(sql, args)]
    if phrases:
        sql = "SELECT reference FROM hadiths WHERE " + " OR ".join("lower(english) LIKE ?" for _ in phrases)
        refs += [r["reference"] for r in conn.execute(sql, [f"%{ph.lower()}%" for ph in phrases])]
    return list(dict.fromkeys(refs))


def resolve(cases: list[dict]) -> list[dict]:
    """Each case gets `expect` (verse/dua prefixes) and `expect_exact` (hadith references)."""
    conn = _db()
    try:
        out = []
        for case in cases:
            out.append(
                {
                    **case,
                    "expect": [f"Quran {k}" for k in case.get("verses", {})] + list(case.get("prefixes", [])),
                    "expect_exact": hadith_refs(case, conn),
                }
            )
        return out
    finally:
        conn.close()
