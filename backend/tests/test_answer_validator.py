import unittest

from app.services import answer_validator
from app.services.answer_validator import concept_coverage, validate_answer

ANSWER = "Backbiting is likened to eating the flesh of your dead brother [Quran 49:12]."
SOURCES = [
    {"ref": "Quran 49:12", "type": "quran", "snippet": "do not backbite one another", "score": 0.8},
    {"ref": "Sahih al-Bukhari 6064", "type": "hadith", "snippet": "narrated", "score": 0.6},
]
REFUSAL = "I could not find a cited answer for this question in the available Quran, Hadith, and dua sources."


def check(answer=ANSWER, sources=SOURCES, citations=("Quran 49:12",), analysis=None, question="What is backbiting?"):
    return validate_answer(question, answer, sources, analysis or {"themes": []}, list(citations))


class StructuralChecksTest(unittest.TestCase):
    def test_grounded_answer_is_valid(self):
        result = check()
        self.assertTrue(result["valid"], result["issues"])
        self.assertEqual(result["confidence"], "high")
        self.assertIsNone(result["suggested_notice"])

    def test_return_shape_is_kept(self):
        self.assertEqual(
            set(check()), {"valid", "issues", "confidence", "themes_checked", "suggested_notice"}
        )

    def test_no_topic_word_lists_remain(self):
        self.assertFalse(hasattr(answer_validator, "THEME_VALIDATION"))

    def test_answer_is_judged_the_same_whatever_the_topic(self):
        # The old per-theme lists flagged a fasting answer for a travel question and vice versa;
        # only structure matters now.
        for question in ("Can I combine prayers while travelling?", "How much is fitrah?", "Dua before sleeping"):
            result = check(question=question, analysis={"themes": ["travel", "fitrah", "sleep"]})
            self.assertNotIn("theme_travel_missing_keywords", result["issues"])
            self.assertFalse([i for i in result["issues"] if i.startswith("theme_")])

    def test_citation_that_is_not_a_source_is_flagged(self):
        result = check(citations=("Quran 49:12", "Sahih al-Bukhari 9999"))
        self.assertIn("citation_not_in_sources", result["issues"])

    def test_reference_written_in_the_answer_must_be_a_source(self):
        result = check(answer="Backbiting is forbidden in Islam and warned against [Quran 24:15].")
        self.assertIn("citation_not_in_sources", result["issues"])

    def test_citation_formatting_does_not_matter(self):
        result = check(answer="Backbiting is forbidden in Islam and warned against [Quran 49:12].", citations=("[Quran 49:12]",))
        self.assertNotIn("citation_not_in_sources", result["issues"])

    def test_similar_numbers_in_different_collections_do_not_match(self):
        result = check(citations=("Sahih al-Bukhari 49:12",))
        self.assertIn("citation_not_in_sources", result["issues"])

    def test_answer_without_citations_is_flagged(self):
        self.assertIn("missing_citations", check(citations=())["issues"])

    def test_refusal_is_consistent_when_it_cites_nothing(self):
        result = check(answer=REFUSAL, citations=())
        self.assertTrue(result["valid"], result["issues"])

    def test_refusal_that_still_cites_is_flagged(self):
        self.assertIn("refusal_with_citations", check(answer=REFUSAL, citations=("Quran 49:12",))["issues"])

    def test_refusal_without_sources_is_not_a_missing_source_problem(self):
        self.assertNotIn("no_sources", check(answer=REFUSAL, sources=[], citations=())["issues"])

    def test_answer_without_sources_is_flagged(self):
        self.assertIn("no_sources", check(sources=[], citations=())["issues"])

    def test_weak_sources_and_short_answers_are_flagged(self):
        weak = [{**SOURCES[0], "score": 0.1}]
        self.assertIn("low_source_score", check(sources=weak)["issues"])
        self.assertIn("answer_too_short", check(answer="Yes.")["issues"])

    def test_amount_question_needs_a_quran_or_hadith_source(self):
        dua_only = [{"ref": "Dua travel-1", "type": "dua", "snippet": "x", "score": 0.9}]
        result = check(
            question="How many rakat is Fajr?", sources=dua_only, citations=("Dua travel-1",),
            answer="Fajr is two rakat as in the dua collection [Dua travel-1].",
        )
        self.assertIn("amount_question_needs_cited_source", result["issues"])

    def test_confidence_falls_with_the_number_of_issues(self):
        result = check(
            answer="Yes.", citations=(), sources=[{**SOURCES[0], "score": 0.1}],
            analysis={"themes": [], "concept_coverage": {"covered": 0, "total": 2}},
        )
        self.assertGreaterEqual(len(result["issues"]), 3)
        self.assertEqual(result["confidence"], "low")
        self.assertIsNotNone(result["suggested_notice"])


class ConceptCoverageTest(unittest.TestCase):
    CONCEPTS = [["backbite", "slander"], ["forgive", "pardon"]]

    def test_counts_ideas_found_in_the_sources(self):
        texts = ["Do not backbiting one another.", "Allah is Forgiving"]
        self.assertEqual(concept_coverage(self.CONCEPTS, texts), {"covered": 2, "total": 2})

    def test_inflections_match(self):
        self.assertEqual(concept_coverage([["backbite"]], ["he was backbiting"]), {"covered": 1, "total": 1})
        self.assertEqual(concept_coverage([["forget"]], ["whoever forgets a prayer"]), {"covered": 1, "total": 1})

    def test_alternatives_cover_one_idea_together(self):
        self.assertEqual(concept_coverage([["slander", "gossip", "rumour"]], ["spreading a rumour"]), {"covered": 1, "total": 1})

    def test_a_word_is_not_found_inside_another_word(self):
        # Substring matching counted "eat" in "great"/"wheat" and "fast" in "steadfast".
        self.assertEqual(concept_coverage([["eat", "drink"], ["fast"]], ["Allah is great and steadfast; the wheat was heated."])["covered"], 0)
        self.assertEqual(concept_coverage([["sin"]], ["He was single-minded in his business"])["covered"], 0)

    def test_regular_forms_of_a_word_still_match(self):
        covered = concept_coverage([["eat"], ["forget"], ["pray"], ["believe"]], ["He eats, was forgetting, the prayer, the believers"])
        self.assertEqual(covered["covered"], 4)

    def test_a_multi_word_concept_needs_each_of_its_words(self):
        self.assertEqual(concept_coverage([["break fast"]], ["whoever does not break his fast before sunset"])["covered"], 1)
        self.assertEqual(concept_coverage([["break fast"]], ["he did not break the bread"])["covered"], 0)

    def test_no_concepts_means_no_opinion(self):
        self.assertIsNone(concept_coverage(None, ["text"]))
        self.assertIsNone(concept_coverage([], ["text"]))

    def test_sources_about_something_else_are_flagged(self):
        coverage = concept_coverage(self.CONCEPTS, ["The cattle were sacrificed at Eid."])
        self.assertEqual(coverage, {"covered": 0, "total": 2})
        result = check(analysis={"themes": [], "concept_coverage": coverage})
        self.assertIn("sources_miss_concepts", result["issues"])

    def test_half_coverage_is_accepted(self):
        result = check(analysis={"themes": [], "concept_coverage": {"covered": 1, "total": 2}})
        self.assertNotIn("sources_miss_concepts", result["issues"])

    def test_refusal_is_not_penalised_for_missing_concepts(self):
        result = check(answer=REFUSAL, citations=(), analysis={"themes": [], "concept_coverage": {"covered": 0, "total": 2}})
        self.assertNotIn("sources_miss_concepts", result["issues"])


if __name__ == "__main__":
    unittest.main()
