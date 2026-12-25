import unittest
from unittest import mock

from app.services import rag_service

CHUNKS = [{"source_ref": "Quran 2:183", "source_type": "quran", "content": "Fasting has been prescribed for you", "final_score": 0.9}]
ANSWER = "Fasting in Ramadan is prescribed so that you may become mindful of Allah [Quran 2:183]."


def fast(analysis, theme_texts=("Fasting has been prescribed. Eat and drink until dawn.",), summary="curated"):
    patches = [
        mock.patch.object(rag_service, "format_short_answer", return_value=ANSWER),
        mock.patch.object(rag_service, "set_cached"),
        mock.patch.object(rag_service, "_theme_source_texts", return_value=list(theme_texts)),
        mock.patch("app.services.query_expansion.get_theme_summary", return_value=summary),
    ]
    for p in patches:
        p.start()
    try:
        return rag_service._try_fast_local_answer("q", "q", "en", CHUNKS, analysis, "key", "groq")
    finally:
        mock.patch.stopall()


class CuratedSummaryGateTest(unittest.TestCase):
    """A curated theme summary answers the theme; it must not answer a narrower question the model read."""

    def test_summary_used_when_the_model_found_nothing_narrower(self):
        self.assertIsNotNone(fast({"themes": ["ramadan"], "intent": "expanded_search"}))

    def test_summary_used_when_the_theme_sources_cover_every_idea(self):
        result = fast({"themes": ["ramadan"], "intent": "expanded_search", "llm_concepts": [["fast"], ["eat", "drink"]]})
        self.assertIsNotNone(result)
        self.assertEqual(result["mode"], "groq_local")

    def test_summary_skipped_when_the_question_needs_an_idea_the_theme_sources_lack(self):
        result = fast({"themes": ["ramadan"], "intent": "expanded_search", "llm_concepts": [["fast"], ["invalidate", "nullify"]]})
        self.assertIsNone(result)  # the model answers from retrieved sources instead

    def test_structured_lookups_never_wait_on_concepts(self):
        result = fast({"themes": [], "intent": "verse_lookup", "llm_concepts": [["zzz"]]}, summary=None)
        self.assertIsNotNone(result)

    def test_no_summary_and_no_structured_intent_goes_to_the_model(self):
        self.assertIsNone(fast({"themes": [], "intent": "expanded_search"}, summary=None))


if __name__ == "__main__":
    unittest.main()
