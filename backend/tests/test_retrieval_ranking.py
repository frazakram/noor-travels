import os
import sqlite3
import unittest

from app.db import SQLITE_PATH
from app.services.keyword_search import _concept_groups, _coverage_scores, _roots
from app.services.query_expansion import build_analysis


def _group_of(groups, word):
    return next(g for g in groups if word in g)


class ConceptGroupingTest(unittest.TestCase):
    """Terms naming one idea must share a group, or a text that repeats the idea outscores a better one."""

    def test_word_stem_and_synonym_bridge_form_one_idea(self):
        # Searches match rooted words ("combin"), TERM_BRIDGES is keyed by whole words ("combining").
        groups = _concept_groups(_roots(["combining", "together", "journey", "travelling", "travel"]))
        self.assertIn("together", _group_of(groups, "combin"))
        travel = _group_of(groups, "travel")
        self.assertTrue({"travell", "journey"} <= set(travel), travel)

    def test_grouping_does_not_depend_on_term_order(self):
        terms = ["travelling", "travel", "journey", "combining", "together", "prayers"]
        forward = sorted(sorted(g) for g in _concept_groups(_roots(terms)))
        backward = sorted(sorted(g) for g in _concept_groups(_roots(list(reversed(terms)))))
        self.assertEqual(forward, backward)

    def test_unrelated_words_stay_apart(self):
        groups = _concept_groups(_roots(["prayers", "journey", "fasting"]))
        self.assertEqual(len(groups), 3)


class SupportingTermsTest(unittest.TestCase):
    def test_theme_words_are_reported_as_supporting(self):
        analysis = build_analysis("ruling on combining prayers while travelling", "en", ["ruling", "combining", "prayers", "travelling"])
        supporting = analysis["supporting_terms"]
        self.assertTrue(supporting)
        for word in ("ruling", "combining", "prayers", "travelling", "together", "journey"):
            self.assertNotIn(word, [s.lower() for s in supporting])  # the user's own words and their bridges

    def test_no_theme_no_supporting_terms(self):
        self.assertEqual(build_analysis("manners for social media", "en", ["manners", "social", "media"])["supporting_terms"], [])

    def test_a_text_matching_only_supporting_words_scores_below_one_matching_the_question(self):
        terms = ["combin", "travel", "safety", "vehicle"]
        own = "he combined the two prayers while he was on a travel"
        only_theme = "pray for safety in your vehicle"
        weights = {"combin": 2.0, "travel": 2.0, "safety": 2.0, "vehicle": 2.0}
        plain = _coverage_scores([own, only_theme], terms, weights)
        damped = _coverage_scores([own, only_theme], terms, weights, supporting=frozenset({"safety", "vehicle"}))
        self.assertGreater(damped[0], damped[1])
        self.assertLess(damped[1], plain[1])  # theme-only evidence counts for less than it used to


@unittest.skipUnless(SQLITE_PATH.exists(), "needs the local corpus (backend/data/noor_safar.db)")
class OfflineRetrievalRegressionTest(unittest.TestCase):
    """Word-matching fallback (no model): the question that used to return an unrelated Eid narration."""

    @classmethod
    def setUpClass(cls):
        os.environ["FORCE_SQLITE"] = "1"

    def test_combining_prayers_while_travelling_finds_the_travel_prayer_chapter(self):
        from app.services.retrieval import retrieve_for_question

        chunks, _ = retrieve_for_question("ruling on combining prayers while travelling", "en")
        refs = [c["source_ref"] for c in chunks if c["source_type"] == "hadith"][:3]
        self.assertTrue(refs)
        with sqlite3.connect(SQLITE_PATH) as conn:
            chapters = [
                conn.execute("SELECT chapter_en FROM hadiths WHERE reference = ?", (r,)).fetchone()[0] for r in refs
            ]
        self.assertTrue(
            any("Shortening the Prayers" in ch or "Times of the Prayers" in ch for ch in chapters), chapters
        )


if __name__ == "__main__":
    unittest.main()
