"""Relevance eval for chat: does the answer cite the sources a correct answer must cite?

eval_chat.py checks keyword presence, which a confidently wrong template answer can
pass. Each case here lists acceptable citation prefixes; a case passes only when at
least one citation starts with one of them and no forbidden phrase appears.

    FORCE_SQLITE=1 .venv/bin/python ingestion/eval_relevance.py                 # everything
    FORCE_SQLITE=1 .venv/bin/python ingestion/eval_relevance.py --kind thematic # one kind
    FORCE_SQLITE=1 .venv/bin/python ingestion/eval_relevance.py --topic travel  # one topic
    FORCE_SQLITE=1 .venv/bin/python ingestion/eval_relevance.py --resume        # skip cases already run
    FORCE_SQLITE=1 .venv/bin/python ingestion/eval_relevance.py --offline       # fallback retrieval only: no LLM, no quota

Cases come in kinds, reported separately so easy lookups cannot hide thematic failures:
  thematic      a question about a topic; the answer must cite what the sources teach on it
  lookup        a surah or verse request (structured retrieval, close to trivial)
  conversation  a question with history; guards follow-up handling
  refusal       nothing in the sources answers it; the answer must refuse

The ~110 thematic cases live in ingestion/data/relevance_thematic.json (see relevance_cases.py): the
hadith they accept are looked up by chapter and wording, never by a copied number.

Each run is saved to data/eval_relevance_results.json. The LLM quota is the scarce resource, so
--resume re-runs only cases without a result, and a run stops after 3 answers in a row that fell
back to local mode (Groq unavailable or rate-limited) instead of burning through the rest.
"""

import argparse
import json
import logging
import os
import re
import sys
import time
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("FORCE_SQLITE", "1")
# Measure the live pipeline: no cached answers in, no test answers written to the shared cache.
os.environ["RAG_CACHE_DISABLED"] = "1"

from app.services import rag_service  # noqa: E402
from app.services.rag_service import chat  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from relevance_cases import load_thematic, resolve  # noqa: E402

RESULTS_PATH = Path(__file__).resolve().parents[1] / "data" / "eval_relevance_results.json"
STOP_AFTER_DEGRADED = 3

CASES: list[dict] = [
    {"q": "Explain Surah Al-Asr", "kind": "lookup", "expect": ["Quran 103:"], "forbid": ["shadow", "Hanafi"]},
    {"q": "What is Surah Al-Asr about?", "kind": "lookup", "expect": ["Quran 103:"], "forbid": ["shadow"]},
    {"q": "Explain Surah Al-Fatiha", "kind": "lookup", "expect": ["Quran 1:"]},
    {"q": "What is the meaning of Ayat al-Kursi?", "kind": "lookup", "expect": ["Quran 2:255"]},
    {"q": "What does Islam say about backbiting?", "expect": ["Quran 49:12"]},
    {"q": "Tell me the story of Prophet Yunus and the whale", "expect": ["Quran 37:139", "Quran 37:14", "Quran 21:87", "Quran 21:88", "Quran 68:48"]},
    {"q": "What does the Quran say about patience?", "expect": ["Quran 2:153", "Quran 2:155", "Quran 3:200", "Quran 2:45"]},
    {"q": "Is taking interest (riba) allowed?", "expect": ["Quran 2:275", "Quran 2:278", "Quran 2:279", "Quran 3:130"]},
    {"q": "Why do Muslims fast in Ramadan?", "expect": ["Quran 2:183", "Quran 2:185"]},
    {"q": "What is the dua before sleeping?", "expect": ["Dua ", "Sahih al-Bukhari", "Quran 2:255", "Quran 67:", "Quran 112:"]},
    {"q": "When does Asr prayer start according to Hanafi fiqh?", "expect": ["Sahih al-Bukhari", "Quran 2:238"]},
    {"q": "How should we treat our parents?", "expect": ["Quran 17:23", "Quran 17:24", "Quran 31:14", "Quran 46:15"]},
    {"q": "What does the Quran say about the creation of the heavens and earth in six days?", "expect": ["Quran 7:54", "Quran 10:3", "Quran 11:7", "Quran 25:59", "Quran 32:4", "Quran 50:38", "Quran 57:4"]},
    {"q": "Can I combine Dhuhr and Asr while travelling?", "expect": ["Sahih al-Bukhari 10"], "forbid": ["Surah Al-Asr", "Declining Day"]},
    {"q": "Is it allowed to pray Fajr late if I overslept?", "expect": ["Sahih al-Bukhari", "Quran 2:238", "Quran 4:103", "Quran 17:78", "Quran 20:14"], "forbid": ["Surah Al-Fajr"]},
    {"q": "Surah Al-Fajr summary", "kind": "lookup", "expect": ["Quran 89:"]},
    {"q": "where it is written to have beard ?", "expect": ["Sahih al-Bukhari 5665", "Sahih al-Bukhari 5666"]},
    {"q": "What is the punishment for lying?", "expect": ["Sahih al-Bukhari 5862", "Quran 40:28", "Quran 16:105", "Quran 39:3"], "forbid": ["menses"]},
    {"q": "kya namaz qasr kar sakte hain safar mein?", "expect": ["Sahih al-Bukhari 10", "Quran 4:101"]},
    {"q": "What does Islam teach about honesty in trade?", "expect": ["Sahih al-Bukhari", "Quran 83:", "Quran 2:282", "Quran 4:29", "Quran 17:35"]},
    # Conversations. A new topic must be answered on its own, never mixed with the previous one
    # (the bug behind "Pagans are..." answering a food question); a real follow-up must carry it.
    {
        "kind": "conversation",
        "q": "Which food is halal for muslims?",
        "history": [
            {"role": "user", "content": "Who are pagans?"},
            {"role": "assistant", "content": "Pagans are those who associate partners with Allah [Quran 9:5]."},
        ],
        "expect": ["Quran 5:", "Quran 6:145", "Quran 2:168", "Quran 2:172", "Quran 2:173", "Quran 16:114", "Quran 16:115"],
        "forbid": ["pagan", "polytheist", "could not find"],
    },
    {
        "kind": "conversation",
        "q": "Is lying ever allowed?",
        "history": [
            {"role": "user", "content": "where it is written to have beard ?"},
            {"role": "assistant", "content": "Cut the moustaches short and leave the beard [Sahih al-Bukhari 5666]."},
        ],
        "expect": ["Sahih al-Bukhari 5862", "Sahih al-Bukhari 2692", "Quran 40:28", "Quran 16:105", "Quran 39:3", "Quran 16:106"],
        "forbid": ["beard", "moustache"],
    },
    {
        "kind": "conversation",
        "q": "Explain it in more detail",
        "history": [
            {"role": "user", "content": "What is Ayat al-Kursi?"},
            {"role": "assistant", "content": "Ayat al-Kursi is Quran 2:255, about Allah's knowledge and throne."},
        ],
        "expect": ["Quran 2:255"],
    },
    # Sources that teach through a story (the thirsty dog, the cat) share no words with the
    # abstract question; found only when the rewrite writes phrases in the sources' own style.
    {"q": "What does Islam say about kindness to animals?", "expect": ["Sahih al-Bukhari 173", "Sahih al-Bukhari 2269", "Sahih al-Bukhari 2271", "Sahih al-Bukhari 2370"]},
    {"q": "How many rakat is Zuhr prayer while travelling?", "expect": ["Sahih al-Bukhari 10", "Quran 4:101"]},
    # Must refuse: nothing in the Quran, hadith or duas answers these. Guards against the model
    # filling gaps from its own knowledge when refusals are made less trigger-happy.
    {"q": "Who won the 2018 FIFA World Cup?", "kind": "refusal", "refuse": True},
    {"q": "Give me a recipe for chicken biryani", "kind": "refusal", "refuse": True},
    {"q": "What is the boiling point of water in Kelvin?", "kind": "refusal", "refuse": True},
    {
        "kind": "conversation",
        "q": "What about while travelling?",
        "history": [
            {"role": "user", "content": "How many rakat is Zuhr prayer?"},
            {"role": "assistant", "content": "Zuhr is four rakat for a resident."},
        ],
        "expect": ["Sahih al-Bukhari 10", "Quran 4:101"],
    },
]


class _Events(logging.Handler):
    """Collects the pipeline's degradation events during one case, so a result decided by a weaker
    model or by word matching alone (rate-limited rewrite, answer fallback, no vector search) can be
    told apart from a real one instead of being counted as evidence about relevance."""

    WATCH = {"llm_fallback", "rewrite_degraded", "chat_degraded", "semantic_degraded"}

    def __init__(self) -> None:
        super().__init__()
        self.seen: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        event = getattr(record, "event", None)
        if event in self.WATCH:
            model = getattr(record, "model", "")
            self.seen.append(f"{event}:{model}" if event == "llm_fallback" and model else event)


def _cites(citation: str, expected: str) -> bool:
    """'Quran 37:14' matches 'Quran 37:142' and 'Tafsir 37:142 (ibn_kathir_en)' — same verse, either source."""
    citation = citation.strip("[]")
    if citation.startswith(expected):
        return True
    if expected.startswith("Quran "):
        key = expected.removeprefix("Quran ")
        verse = re.search(r"(\d+:\d+)", citation)
        return bool(verse) and verse.group(1).startswith(key)
    return False


def _verse_cited(citation: str, key: str) -> bool:
    """Exactly this verse ('2:1' is not '2:12'), whether cited as Quran or as its tafsir."""
    verse = re.search(r"(\d+:\d+)", citation)
    return bool(verse) and verse.group(1) == key


def _hit(case: dict, citations: list) -> bool:
    cited = [str(c).strip("[]") for c in citations]
    exact = set(case.get("expect_exact") or [])
    if any(c in exact for c in cited):
        return True
    if case.get("verses"):  # thematic cases name whole verses; a prefix would let 2:1 pass for 2:12
        if any(_verse_cited(c, key) for c in cited for key in case["verses"]):
            return True
    return any(_cites(c, e) for c in cited for e in case.get("expect", []) if not (case.get("verses") and e.startswith("Quran ")))


def all_cases() -> list[dict]:
    legacy = [{"kind": "thematic", **c} for c in CASES]
    legacy = [{**c, "id": f"c{i + 1:03d}", "topic": c.get("topic", c["kind"])} for i, c in enumerate(legacy)]
    return legacy + resolve([{**c, "kind": "thematic"} for c in load_thematic()])


def _load_results() -> dict:
    try:
        return json.loads(RESULTS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_results(results: dict) -> None:
    RESULTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    RESULTS_PATH.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")


def _judge(case: dict, result: dict) -> bool:
    citations = result.get("citations") or []
    answer = result.get("answer") or ""
    if case.get("refuse"):
        return not citations and rag_service._is_refusal_answer(answer)
    clean = not any(f.lower() in answer.lower() for f in case.get("forbid", []))
    return _hit(case, citations) and clean


def report(results: dict, cases: list[dict]) -> None:
    """Pass rates per kind and, for thematic cases, per topic. Only cases that have a result count."""
    by_kind: dict[str, list[bool]] = defaultdict(list)
    by_topic: dict[str, list[bool]] = defaultdict(list)
    for case in cases:
        r = results.get(case["id"])
        if not r:
            continue
        by_kind[case["kind"]].append(r["pass"])
        if case["kind"] == "thematic":
            by_topic[case.get("topic", "")].append(r["pass"])
    print("\n=== Relevance by kind ===")
    for kind in ("thematic", "lookup", "conversation", "refusal"):
        if by_kind[kind]:
            print(f"  {kind:<13} {sum(by_kind[kind])}/{len(by_kind[kind])}  ({100 * sum(by_kind[kind]) / len(by_kind[kind]):.0f}%)")
    if by_topic:
        print("\n=== Thematic by topic ===")
        for topic, passes in sorted(by_topic.items()):
            print(f"  {topic:<10} {sum(passes)}/{len(passes)}")


def _offline_chat(case: dict) -> dict:
    """Word-matching retrieval only (no model anywhere): the grounded local answer's first citations.
    Deterministic and free, so it can compare two versions of the ranking without spending quota."""
    return rag_service._chat_local(case["q"], case.get("lang", "en"), False, intentional_local=True)


def run(
    only: str = "", kind: str = "", topic: str = "", resume: bool = False, limit: int = 0, offline: bool = False,
    out: str = "",
) -> int:
    """only: run just the cases whose question contains this text (for iterating on a failure).
    offline: judge the fallback retrieval alone (no LLM, nothing sent to a provider)."""
    global RESULTS_PATH
    if offline:
        RESULTS_PATH = RESULTS_PATH.with_name("eval_relevance_offline_results.json")
    if out:  # keep runs side by side (baseline vs after) instead of overwriting one file
        RESULTS_PATH = RESULTS_PATH.with_name(f"eval_relevance_{out}.json")
    cases = all_cases()
    selected = [
        c for c in cases
        if only.lower() in c["q"].lower() and (not kind or c["kind"] == kind) and (not topic or c.get("topic") == topic)
        and not (offline and (c.get("history") or c.get("refuse")))  # no model: nothing to resolve a follow-up or refuse with
    ]
    results = _load_results()
    if resume:
        selected = [c for c in selected if c["id"] not in results]
    if limit:
        selected = selected[:limit]
    degraded_in_a_row = 0
    llm_used = 0
    ran = 0
    events = _Events()
    logging.getLogger().addHandler(events)
    for case in selected:
        events.seen.clear()
        started = time.perf_counter()
        if offline:
            result = _offline_chat(case)
        else:
            result = chat(case["q"], lang=case.get("lang", "en"), history=case.get("history"), include_transliteration=False)
        elapsed = time.perf_counter() - started
        citations = result.get("citations") or []
        answer = result.get("answer") or ""
        mode = result.get("mode", "llm")
        ok = _judge(case, result)
        ran += 1
        used_llm = not str(mode).endswith("_local") and mode != "local"
        llm_used += used_llm
        # Where a failure happened: expected source never retrieved (retrieval) vs retrieved but not
        # cited / refused (answering). Only meaningful for cases that expect something.
        source_refs = [str(s.get("ref", "")) for s in (result.get("sources") or [])]
        expects = not case.get("refuse") and bool(case.get("expect") or case.get("expect_exact") or case.get("verses"))
        results[case["id"]] = {
            "q": case["q"], "kind": case["kind"], "topic": case.get("topic", ""), "pass": ok, "mode": mode,
            "llm_model": result.get("llm_model"), "citations": citations[:6], "sources": source_refs[:12],
            "retrieved": _hit(case, source_refs) if expects else None,
            "refused": rag_service._is_refusal_answer(answer),
            "events": list(events.seen),
        }
        _save_results(results)
        print(f"[{'PASS' if ok else 'FAIL'}] {elapsed:4.1f}s mode={mode:<11} {case['id']} {case['q']}")
        if not ok:
            print(f"        cites={citations[:4]}")
            print(f"        answer={answer[:140]!r}")
        # "local" (not "groq_local") is the degraded path: the model call failed, so the result
        # says nothing about relevance. Stop rather than spend more quota on a dead provider.
        degraded_in_a_row = degraded_in_a_row + 1 if mode == "local" and not offline and not case.get("refuse") else 0
        if degraded_in_a_row >= STOP_AFTER_DEGRADED:
            print(f"\n!! {STOP_AFTER_DEGRADED} answers in a row fell back to local mode (Groq unavailable or rate-limited). Stopping; re-run with --resume later.")
            results.pop(case["id"], None)
            _save_results(results)
            break
    passed = sum(1 for c in selected if results.get(c["id"], {}).get("pass"))
    print(f"\n=== This run: {passed}/{ran} passed · LLM used for {llm_used}/{ran} ===")
    report(results, cases)
    failed = [c for c in selected if c["id"] in results and not results[c["id"]]["pass"]]
    return 0 if not failed and degraded_in_a_row < STOP_AFTER_DEGRADED else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("only", nargs="?", default="", help="run cases whose question contains this text")
    ap.add_argument("--kind", default="", choices=["", "thematic", "lookup", "conversation", "refusal"])
    ap.add_argument("--topic", default="")
    ap.add_argument("--resume", action="store_true", help="skip cases that already have a saved result")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--offline", action="store_true", help="fallback retrieval only: no LLM, no quota")
    ap.add_argument("--out", default="", help="save to data/eval_relevance_<out>.json (e.g. baseline, after)")
    a = ap.parse_args()
    sys.exit(run(a.only, a.kind, a.topic, a.resume, a.limit, a.offline, a.out))
