import unittest
from unittest import mock

from app.services import hybrid_retriever, retrieval
from app.services.hybrid_retriever import align_semantic_scores, rerank


def chunk(ref, similarity, content="x", **extra):
    return {"source_ref": ref, "source_type": "hadith", "content": content, "similarity": similarity, **extra}


class AlignSemanticScoresTest(unittest.TestCase):
    def test_best_vector_hit_is_as_strong_as_the_best_keyword_hit(self):
        # Raw: cosine 0.70 vs keyword 0.95. Ranked together the vector hit would never win a slot.
        keyword = [chunk("K1", 0.95), chunk("K2", 0.80), chunk("K3", 0.60)]
        semantic = [chunk("S1", 0.70), chunk("S2", 0.55)]
        align_semantic_scores(keyword, semantic)
        self.assertAlmostEqual(semantic[0]["similarity"], 0.95)
        self.assertLess(semantic[1]["similarity"], semantic[0]["similarity"])
        self.assertGreaterEqual(semantic[1]["similarity"], 0.80 - 1e-9)  # never below the keyword median
        self.assertEqual(semantic[0]["semantic_similarity"], 0.70)  # the raw cosine is kept

    def test_a_barely_related_best_hit_is_not_promoted_to_the_top(self):
        keyword = [chunk("K1", 0.95), chunk("K2", 0.60)]
        confident = [chunk("S1", 0.70)]
        weak = [chunk("S1", 0.51)]
        align_semantic_scores(keyword, confident)
        align_semantic_scores(keyword, weak)
        self.assertGreater(confident[0]["similarity"], weak[0]["similarity"])
        self.assertLess(weak[0]["similarity"], 0.95)

    def test_a_source_found_both_ways_gets_a_bonus(self):
        keyword = [chunk("BOTH", 0.70), chunk("K2", 0.60)]
        semantic = [chunk("BOTH", 0.66), chunk("S2", 0.55)]
        align_semantic_scores(keyword, semantic)
        self.assertGreater(keyword[0]["similarity"], 0.70)
        self.assertGreater(semantic[0]["similarity"], semantic[1]["similarity"])

    def test_nothing_changes_when_one_retriever_found_nothing(self):
        keyword, semantic = [chunk("K1", 0.9)], [chunk("S1", 0.6)]
        align_semantic_scores([], semantic)
        align_semantic_scores(keyword, [])
        self.assertEqual((keyword[0]["similarity"], semantic[0]["similarity"]), (0.9, 0.6))

    def test_vector_only_hit_now_survives_the_final_cut(self):
        # The regression this exists for: the exact verse ranked first by meaning ended 20th of 20.
        same_words = "touch the quran without wudu"
        keyword = [chunk(f"K{i}", 0.9 - i * 0.02, content=same_words) for i in range(8)]
        semantic = [chunk("Quran 56:79", 0.82, content=same_words)]
        raw = [dict(c) for c in keyword + semantic]
        align_semantic_scores(keyword, semantic)
        refs_before = [c["source_ref"] for c in rerank("touch quran wudu", raw, 5)]
        refs_after = [c["source_ref"] for c in rerank("touch quran wudu", keyword + semantic, 5)]
        self.assertNotIn("Quran 56:79", refs_before)
        self.assertIn("Quran 56:79", refs_after)


class BoostScalingTest(unittest.TestCase):
    def pool(self):
        curated = chunk("CURATED", 0.40, metadata={"curated": True})
        answer = chunk("ANSWER", 0.95)
        return [curated, answer]

    def test_without_the_model_a_curated_source_still_wins(self):
        self.assertEqual(rerank("q", self.pool(), 2)[0]["source_ref"], "CURATED")

    def test_when_the_model_read_the_question_evidence_beats_a_boost(self):
        self.assertEqual(rerank("q", self.pool(), 2, model_read=True)[0]["source_ref"], "ANSWER")

    def test_a_boost_still_breaks_a_near_tie_for_the_model(self):
        pool = [chunk("PLAIN", 0.70), chunk("CURATED", 0.70, metadata={"curated": True})]
        self.assertEqual(rerank("q", pool, 2, model_read=True)[0]["source_ref"], "CURATED")


class SemanticGateTest(unittest.TestCase):
    """A matched regex theme must not switch vector search off when the model wrote phrases."""

    def run_retrieval(self, themes, phrases, keyword_count):
        keyword = [chunk(f"K{i}", 0.9 - i * 0.05) for i in range(keyword_count)]
        semantic_hits = [chunk("S1", 0.7)]
        analysis = {"search_terms": ["fast", "forget"], "source_filter": ["quran", "hadith"], "intent": "thematic"}
        with mock.patch.object(retrieval, "match_themes", return_value=themes, create=True), \
                mock.patch("app.services.query_expansion.match_themes", return_value=themes), \
                mock.patch.object(retrieval, "_embedding_chunk_count", return_value=1000), \
                mock.patch.object(retrieval, "keyword_retrieve_smart", return_value=(keyword, analysis)), \
                mock.patch.object(retrieval, "semantic_retrieve", return_value=semantic_hits) as semantic, \
                mock.patch.object(retrieval, "_retrieve_by_themes", return_value=[]):
            retrieval.retrieve_for_question(
                "what if I forget and eat while fasting", "en",
                extra_terms=["forget", "fast"] if phrases else None, semantic_queries=phrases, concepts=None,
            )
        return semantic.called

    def test_runs_with_a_matched_theme_when_the_model_wrote_phrases(self):
        self.assertTrue(self.run_retrieval([{"id": "ramadan", "terms": [], "verse_keys": [], "priority": 1, "dua_categories": []}], ["whoever forgets and eats"], 8))

    def test_runs_without_a_theme_when_the_model_wrote_phrases(self):
        self.assertTrue(self.run_retrieval([], ["whoever forgets and eats"], 8))

    def test_backstop_still_defers_to_a_matched_theme_without_phrases(self):
        self.assertFalse(self.run_retrieval([{"id": "ramadan", "terms": [], "verse_keys": [], "priority": 1, "dua_categories": []}], None, 2))

    def test_backstop_runs_without_a_theme_when_keyword_results_are_short(self):
        self.assertTrue(self.run_retrieval([], None, 2))


if __name__ == "__main__":
    unittest.main()


class RrfMergeKeepsTheStrongestMatchTest(unittest.TestCase):
    def test_a_source_keeps_its_best_similarity_across_phrases(self):
        # Matches phrase 1 at 0.84 and phrase 2 at 0.50: the merged hit must say 0.84, not 0.50.
        first = [{"source_ref": "Quran 56:79", "similarity": 0.84}, {"source_ref": "A", "similarity": 0.70}]
        second = [{"source_ref": "B", "similarity": 0.66}, {"source_ref": "Quran 56:79", "similarity": 0.50}]
        merged = {c["source_ref"]: c for c in hybrid_retriever._rrf_merge([first, second])}
        self.assertEqual(merged["Quran 56:79"]["similarity"], 0.84)
        self.assertGreater(merged["Quran 56:79"]["rrf_score"], merged["A"]["rrf_score"])  # found twice
