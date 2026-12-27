import re
from concurrent.futures import ThreadPoolExecutor

from app.core.config import get_settings
from app.db import search_embeddings
from app.services.embedding_service import embed_texts

RRF_K = 60

# A source both word matching and vector search found is the strongest evidence either gives.
AGREEMENT_BONUS = 0.15
# Cosine similarity at which a vector search's best hit counts as fully confident; below it the
# hit is scaled down, so a barely-over-threshold match can't claim the top keyword score.
CONFIDENT_COSINE = 0.65
# Editorial boosts (curated answers, theme-pinned verses) exist for the offline fallback, where
# nothing but word matching reads the question. When the model has read it, the retrieved evidence
# decides and a boost may only break near-ties.
CURATED_BOOST = {False: 0.35, True: 0.10}
PINNED_BOOST = {False: 0.55, True: 0.15}
_VECTOR_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="vector-search")


def _tokenize(text: str) -> set[str]:
    return set(re.findall(r"[a-zA-Z\u0600-\u06FF\u0900-\u097F]{3,}", text.lower()))


def _lexical_score(query: str, content: str) -> float:
    q_tokens = _tokenize(query)
    if not q_tokens:
        return 0.0
    c_tokens = _tokenize(content)
    overlap = len(q_tokens & c_tokens)
    return overlap / len(q_tokens)


def _rrf_merge(ranked_lists: list[list[dict]], key_fn=lambda x: x["source_ref"]) -> list[dict]:
    scores: dict[str, float] = {}
    items: dict[str, dict] = {}
    for lst in ranked_lists:
        for rank, item in enumerate(lst):
            key = key_fn(item)
            scores[key] = scores.get(key, 0.0) + 1.0 / (RRF_K + rank + 1)
            # Keep the strongest match: with several query phrases a source matching one at 0.80
            # and another at 0.50 must carry 0.80, not whichever list happened to come last.
            kept = items.get(key)
            if kept is None or float(item.get("similarity", 0)) > float(kept.get("similarity", 0)):
                items[key] = item
    merged = []
    for key, score in sorted(scores.items(), key=lambda x: x[1], reverse=True):
        row = dict(items[key])
        row["rrf_score"] = score
        merged.append(row)
    return merged


def semantic_retrieve(queries: list[str], source_filter: list[str]) -> list[dict]:
    """Vector search only. Word matching is keyword_search's job (indexed, IDF-ranked);
    this path exists to catch sources worded unlike the question."""
    settings = get_settings()
    per_query_k = max(8, settings.rag_retrieval_k // len(queries))
    embeddings = embed_texts(queries)  # one round trip for all phrases
    ranked = list(
        _VECTOR_POOL.map(
            lambda emb: search_embeddings(emb, settings.rag_min_similarity, per_query_k, settings.semantic_model),
            embeddings,
        )
    )
    if source_filter:
        ranked = [[r for r in lst if r["source_type"] in source_filter] for lst in ranked]
    return _rrf_merge(ranked)[: settings.rag_retrieval_k]


def align_semantic_scores(keyword_hits: list[dict], semantic_hits: list[dict], min_similarity: float = 0.5) -> None:
    """Put vector hits on the keyword scale, in place, before the two are ranked together.

    A keyword similarity is the weighted share of the question's concepts a text contains: 0..1, the
    best hits near 1. A vector similarity is a cosine, which for related text sits around 0.5-0.7 and
    never nears 1. Ranked raw, every vector-only hit loses to every keyword hit however good it is
    (the verse "None touch it except the purified" was the top match by meaning for "can I touch the
    Quran without wudu" and still ended 20th of 20). Each retriever's best hit should be as strong as
    the other's, so the vector range is mapped onto [keyword median, keyword best], scaled down when
    even the best cosine is weak. The raw cosine stays in `semantic_similarity`."""
    if not keyword_hits or not semantic_hits:
        return
    keyword_scores = sorted((float(c.get("similarity", 0)) for c in keyword_hits), reverse=True)
    top, low = keyword_scores[0], keyword_scores[len(keyword_scores) // 2]
    cosines = [float(c.get("similarity", 0)) for c in semantic_hits]
    best, worst = max(cosines), min(cosines)
    span = best - worst
    strength = min(1.0, max(0.5, (best - min_similarity) / max(CONFIDENT_COSINE - min_similarity, 1e-6)))
    for c, cosine in zip(semantic_hits, cosines):
        position = 1.0 if span <= 1e-9 else (cosine - worst) / span
        c["semantic_similarity"] = cosine
        c["similarity"] = low + position * strength * (top - low)
    by_ref = {c["source_ref"]: c for c in keyword_hits}
    for c in semantic_hits:
        twin = by_ref.get(c["source_ref"])
        if twin is not None:  # found both ways
            c["similarity"] = min(1.0, c["similarity"] + AGREEMENT_BONUS)
            twin["similarity"] = min(1.0, float(twin["similarity"]) + AGREEMENT_BONUS)


def rerank(query: str, chunks: list[dict], final_k: int, model_read: bool = False) -> list[dict]:
    """LLM-free rerank: combine RRF + lexical overlap on content. model_read: the question was read
    by the rewrite model, so retrieved evidence outweighs the editorial boosts (see CURATED_BOOST)."""
    for c in chunks:
        lex = _lexical_score(query, c.get("content", ""))
        sem = float(c.get("similarity", c.get("rrf_score", 0)))
        rrf = float(c.get("rrf_score", 0))
        boost = CURATED_BOOST[model_read] if c.get("metadata", {}).get("curated") else 0.0
        if c.get("metadata", {}).get("theme_pinned"):
            boost += PINNED_BOOST[model_read]
        c["final_score"] = 0.45 * sem + 0.35 * rrf + 0.20 * lex + boost

    ranked = sorted(chunks, key=lambda x: x["final_score"], reverse=True)
    # Deduplicate by source_ref keeping best score
    seen: dict[str, dict] = {}
    for c in ranked:
        ref = c["source_ref"]
        if ref not in seen or c["final_score"] > seen[ref]["final_score"]:
            seen[ref] = c
    return sorted(seen.values(), key=lambda x: x["final_score"], reverse=True)[:final_k]
