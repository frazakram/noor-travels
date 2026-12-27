import json
import re
import sqlite3
import sys
import unittest
from pathlib import Path

from app.db import SQLITE_PATH

INGESTION = Path(__file__).resolve().parents[1] / "ingestion"
sys.path.insert(0, str(INGESTION))

from relevance_cases import DATA, hadith_refs, load_thematic  # noqa: E402

TOPICS = {"travel", "prayer", "wudu", "fasting", "zakat", "manners", "family", "finance", "faith", "quran", "food", "dress"}


class ThematicCaseShapeTest(unittest.TestCase):
    """The case file is data a human edits; keep it well-formed and free of copied hadith numbers."""

    def setUp(self):
        self.cases = load_thematic()

    def test_enough_cases_across_topics(self):
        self.assertGreaterEqual(len(self.cases), 100)
        self.assertGreaterEqual(len({c["topic"] for c in self.cases}), 10)
        self.assertTrue({c["topic"] for c in self.cases} <= TOPICS)

    def test_urdu_and_hindi_cases_exist(self):
        langs = {c["lang"] for c in self.cases}
        self.assertTrue({"ur", "hi"} <= langs)

    def test_ids_and_questions_are_unique(self):
        self.assertEqual(len({c["id"] for c in self.cases}), len(self.cases))
        self.assertEqual(len({c["q"] for c in self.cases}), len(self.cases))

    def test_every_case_says_what_a_right_answer_cites(self):
        for case in self.cases:
            self.assertTrue(
                case.get("verses") or case.get("chapters") or case.get("contains_any") or case.get("prefixes") or case.get("phrases"),
                f"{case['id']} {case['q']}: no expectation",
            )

    def test_no_hadith_number_is_copied_into_the_data(self):
        text = DATA.read_text(encoding="utf-8")
        self.assertNotRegex(text, r"Sahih al-Bukhari\s+\d", "hadith are selected by chapter and wording, never by number")
        self.assertNotIn("expect_exact", text)


@unittest.skipUnless(SQLITE_PATH.exists(), "needs the local corpus (backend/data/noor_safar.db)")
class ThematicCasesMatchCorpusTest(unittest.TestCase):
    """A case must be answerable from this corpus: its verses say what it claims and its hadith exist."""

    @classmethod
    def setUpClass(cls):
        cls.conn = sqlite3.connect(SQLITE_PATH)
        cls.conn.row_factory = sqlite3.Row
        cls.cases = load_thematic()

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()

    def test_verse_translations_contain_the_stated_word(self):
        for case in self.cases:
            for key, word in (case.get("verses") or {}).items():
                self.assertRegex(key, r"^\d+:\d+$")
                row = self.conn.execute("SELECT translation_en FROM ayahs WHERE verse_key = ?", (key,)).fetchone()
                self.assertIsNotNone(row, f"{case['id']}: no verse {key}")
                self.assertIn(word.lower(), row["translation_en"].lower(), f"{case['id']} {case['q']}: {key} lacks '{word}'")

    def test_chapters_are_real(self):
        known = {r[0] for r in self.conn.execute("SELECT DISTINCT chapter_en FROM hadiths")}
        for case in self.cases:
            for chapter in case.get("chapters") or []:
                self.assertIn(chapter, known, f"{case['id']}: unknown hadith chapter {chapter!r}")

    def test_hadith_selectors_match_something_but_not_everything(self):
        total = self.conn.execute("SELECT COUNT(*) FROM hadiths").fetchone()[0]
        for case in self.cases:
            if case.get("chapters") or case.get("contains_any") or case.get("phrases"):
                refs = hadith_refs(case, self.conn)
                self.assertTrue(refs, f"{case['id']} {case['q']}: selects no hadith")
                self.assertLess(len(refs), total * 0.1, f"{case['id']} {case['q']}: selects too many hadith to mean anything")

    def test_a_phrase_selector_accepts_a_hadith_from_another_chapter(self):
        case = {"chapters": ["Fasting"], "phrases": ["cleanse yourself after defecation"]}
        refs = hadith_refs(case, self.conn)
        row = self.conn.execute("SELECT chapter_en FROM hadiths WHERE lower(english) LIKE ?", ("%cleanse yourself after defecation%",)).fetchone()
        self.assertIsNotNone(row, "the corpus has the hadith the case names")
        self.assertNotEqual(row[0], "Fasting")
        self.assertTrue(any(r.startswith("Sahih al-Bukhari") for r in refs))
        self.assertEqual(len(refs), len(set(refs)))  # no duplicates when both selectors match

    def test_dua_prefixes_exist(self):
        ids = [r[0] for r in self.conn.execute("SELECT id FROM duas")]
        for case in self.cases:
            for prefix in case.get("prefixes") or []:
                self.assertRegex(prefix, r"^Dua ")
                self.assertTrue(any(f"Dua {i}".startswith(prefix) for i in ids), f"{case['id']}: no dua matches {prefix!r}")


if __name__ == "__main__":
    unittest.main()
