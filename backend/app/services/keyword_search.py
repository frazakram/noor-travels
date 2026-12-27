"""Local keyword retrieval when OpenAI embeddings are unavailable."""
import math
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from app.core.config import get_settings
from app.db import get_cursor, use_sqlite
from app.services.query_expansion import DUA_HINT, TERM_BRIDGES, _stem, build_analysis


def _run_query(cur, sql: str, params: tuple | list = ()) -> None:
    """SQLite uses ? placeholders; Postgres/psycopg2 uses %s."""
    if use_sqlite():
        cur.execute(sql, params)
    else:
        cur.execute(sql.replace("?", "%s"), params)


def _row_fields(row: Any, *fields: str) -> tuple[Any, ...]:
    """Read named columns from cursor rows (SQLite + Postgres both return dicts)."""
    if isinstance(row, dict):
        return tuple(row[f] for f in fields)
    return tuple(row[i] for i in range(len(fields)))

STOP_WORDS = frozenset(
    """
    a an the and or but if then else when at by for with about against between into
    through during before after above below to from up down in out on off over under
    again further once here there all each few more most other some such no nor not
    only own same so than too very can will just don should now what which who whom
    whose why how where when is are was were be been being have has had do does did
    doing would could ought i you he she it we they me him her us them my your his
    its our their this that these those am of as
    """.split()
)

TOPIC_RULES: list[dict[str, Any]] = []  # legacy; routing lives in query_expansion.py

SURAH_ALIASES: dict[str, int] = {
    "ikhlas": 112,
    "ikhlaas": 112,
    "iklas": 112,
    "fatiha": 1,
    "fatihah": 1,
    "fateha": 1,
    "baqarah": 2,
    "bakarah": 2,
    "baqara": 2,
    "imran": 3,
    "imraan": 3,
    "aleimran": 3,
    "aliimran": 3,
    "aalimran": 3,
    "aleimraan": 3,
    "aliimraan": 3,
    "yasin": 36,
    "ya-sin": 36,
    "yaseen": 36,
    "mulk": 67,
    "kahf": 18,
    "nas": 114,
    "falaq": 113,
    "kafirun": 109,
    "kafiroon": 109,
    "muzzammil": 73,
    "muddaththir": 74,
    "rahman": 55,
    "waqiah": 56,
    "nisa": 4,
    "nisaa": 4,
    "maidah": 5,
    "anam": 6,
    "araf": 7,
    "anfal": 8,
    "taubah": 9,
    "tawbah": 9,
    "yunus": 10,
    "hud": 11,
    "yusuf": 12,
    "rad": 13,
    "ibrahim": 14,
    "hijr": 15,
    "nahl": 16,
    "isra": 17,
    "mujadila": 58,
    "hashr": 59,
    "mumtahina": 60,
    "saff": 61,
    "jumuah": 62,
    "munafiqun": 63,
    "taghabun": 64,
    "talaq": 65,
    "tahrim": 66,
    "mulk": 67,
    "qalam": 68,
    "haqqah": 69,
    "maarij": 70,
    "jinn": 72,
    "muzzammil": 73,
    "qiyamah": 75,
    "insan": 76,
    "mursalat": 77,
    "naba": 78,
    "naziat": 79,
    "abasa": 80,
    "takwir": 81,
    "infitar": 82,
    "mutaffifin": 83,
    "inshiqaq": 84,
    "buruj": 85,
    "tariq": 86,
    "ala": 87,
    "ghashiyah": 88,
    "fajr": 89,
    "rum": 30,
    "room": 30,
    "roum": 30,
    "balad": 90,
    "shams": 91,
    "layl": 92,
    "duha": 93,
    "sharh": 94,
    "tin": 95,
    "alaq": 96,
    "qadr": 97,
    "bayyinah": 98,
    "zalzalah": 99,
    "adiyat": 100,
    "qariah": 101,
    "takathur": 102,
    "asr": 103,
    "humazah": 104,
    "fil": 105,
    "quraysh": 106,
    "maun": 107,
    "kawthar": 108,
    "shuara": 26,
    "shuaraa": 26,
    "shuaara": 26,
    "dhariyat": 51,
    "dhaariyat": 51,
    "dhariat": 51,
    "tur": 52,
    "saffat": 37,
    "zumar": 39,
    "muminun": 23,
    "muminoon": 23,
    "furqan": 25,
    "ankabut": 29,
    "jathiyah": 45,
    "ahqaf": 46,
    "hashr": 59,
    # Common misspellings / speech-to-text
    "nafl": 114,
    "alnafl": 114,
    "annas": 114,
    "alnas": 114,
}

CHAPTER_SURAH_NUM = re.compile(
    r"(?:"
    r"(?:chapter|surah|sura)\s+(\d{1,3})\b"
    r"|(?:chapter|surah|sura)\s+(?:number|no\.?)\s*(\d{1,3})\b"
    r"|(?:name|nama)(?:\s+of)?\s+(?:the\s+)?(?:chapter|surah|sura)\s+(?:number\s+)?(\d{1,3})\b"
    r"|(?:chapter|surah)\s+(\d{1,3})\s+of\s+(?:the\s+)?quran"
    r"|(?:the\s+)?quran\s+(?:chapter|surah)\s+(\d{1,3})\b"
    r"|what(?:'s|s| is)\s+(?:the\s+)?(?:chapter|surah)\s+(\d{1,3})\b"
    r"|(\d{1,3})\s+of\s+(?:the\s+)?quran\b"
    r")",
    re.I,
)

SURAH_NAME_HINT = re.compile(r"\b(name|called|title|naam|kya\s+naam)\b", re.I)
SURAH_NUMBER_HINT = re.compile(r"\b(number|no\.?)\b", re.I)
SURAH_REVERSE_NUMBER_HINT = re.compile(
    r"(?:surah|sura|chapter)\s+(?:number|no\.?)\s+(?:of|for)\b",
    re.I,
)
SURAH_SUMMARY_HINT = re.compile(
    r"\b(summary|summarize|summarise|overview|teachings|about|explain|meaning|main\s+theme)\b",
    re.I,
)

VERSE_N_OF_CHAPTER = re.compile(
    r"(?:verse|ayah|ayat)\s+(?:number\s+)?(\d{1,3})\s+(?:of|in|from)\s+(?:chapter|surah|sura)\s+(\d{1,3})",
    re.I,
)
CHAPTER_VERSE_N = re.compile(
    r"(?:chapter|surah|sura)\s+(\d{1,3})\s+(?:verse|ayah|ayat)\s+(?:number\s+)?(\d{1,3})",
    re.I,
)
COLON_VERSE_REF = re.compile(r"\b(\d{1,3})\s*:\s*(\d{1,3})\b")
COLON_VERSE_RANGE = re.compile(r"\b(\d{1,3})\s*:\s*(\d{1,3})\s*[-–]\s*(\d{1,3})\b")
VERSE_RANGE_OF_CHAPTER = re.compile(
    r"(?:verses?|ayahs?|ayat)\s+(?:from\s+)?(\d{1,3})\s+to\s+(\d{1,3})\s+(?:of|in|from)\s+(?:chapter|surah|sura)\s+(\d{1,3})",
    re.I,
)
CHAPTER_VERSE_RANGE = re.compile(
    r"(?:chapter|surah|sura)\s+(\d{1,3})\s+(?:verses?|ayahs?|ayat)\s+(\d{1,3})\s+to\s+(\d{1,3})",
    re.I,
)
CHAPTER_VERSE_DASH = re.compile(
    r"(?:chapter|surah|sura)\s+(\d{1,3})\s+(?:verses?|ayahs?|ayat)\s+(\d{1,3})\s*[-–]\s*(\d{1,3})",
    re.I,
)

MAX_VERSE_RANGE = 20

QURAN_CONTEXT = re.compile(r"\b(quran|surah|sura|chapter|ayah|ayat|verse)\b", re.I)
PERIOD_HINT = re.compile(
    r"time\s*period|when\s+(?:was|were)|revelation|revealed|medinan|meccan|makki|madani|era|hijrah|hijra",
    re.I,
)

SEARCH_STOP = STOP_WORDS | frozenset(
    """
    quran kuran chapter surah sura verse ayah ayat whats whats the this that
    time period when reveal revealed revelation era tell give show
    say says said islam islamic teach teaches taught please explain
    allowed allow permissible permitted okay late while can could should if then
    story stories
    """.split()
)

LONG_SURAH_AYAH_LIMIT = 6

SUMMARY_HINTS = re.compile(
    r"summ?a?r[iy]?[sz]e?|summary|overview|explain|meaning|tell me|what is|describe",
    re.I,
)
SURAH_NAME_EXTRACT = re.compile(
    r"(?:summarize|summarise|summary|overview|explain|describe|what\s+is)\s+"
    r"(?:the\s+)?(?:surah|sura|chapter)\s+(.+?)(?:\?|$)",
    re.I,
)
SURAH_NAME_INLINE = re.compile(
    r"(?:surah|sura|chapter)\s+([a-z][\w''-]+(?:\s+[a-z][\w''-]+)?)\s*(?:\?|$)",
    re.I,
)


def _normalize_name(name: str) -> str:
    n = name.lower().strip()
    for _ in range(2):
        n = re.sub(r"^(?:al|aal|ale|ar|as|at|ad|an)[\s'-]+", "", n)
    return re.sub(r"[^a-z0-9]", "", n)


def _extract_surah_name_phrase(question: str) -> str | None:
    """Extract surah name from 'surah number of X' style questions."""
    patterns = [
        r"(?:surah|sura|chapter)\s+(?:number|no\.?)\s+(?:of|for)\s+(.+?)(?:\?|$)",
        r"(?:number|no\.?)\s+(?:of|for)\s+(?:the\s+)?(?:surah|sura|chapter)\s+(.+?)(?:\?|$)",
    ]
    q = question.strip()
    for pat in patterns:
        m = re.search(pat, q, re.I)
        if m:
            return m.group(1).strip().rstrip("?.!")
    return None


def lookup_surah_by_name_phrase(phrase: str) -> int | None:
    """Map a surah name phrase (possibly misspelled) to surah number."""
    if not phrase:
        return None

    norm_phrase = _normalize_name(phrase)
    if len(norm_phrase) < 3:
        return None
    for alias, number in SURAH_ALIASES.items():
        if _normalize_name(alias) == norm_phrase:
            return number

    with get_cursor() as cur:
        cur.execute("SELECT number, name_en, name_en_translation FROM surahs")
        rows = cur.fetchall()

    exact: int | None = None
    contains: tuple[int, int] | None = None
    fuzzy_candidates: list[tuple[str, int]] = []

    for row in rows:
        num, name_en, name_tr = _row_fields(row, "number", "name_en", "name_en_translation")
        for name in (name_en, name_tr or ""):
            norm_name = _normalize_name(name)
            if len(norm_name) < 3:
                continue
            fuzzy_candidates.append((norm_name, int(num)))
            if norm_name == norm_phrase:
                exact = int(num)
            elif len(norm_name) >= 5 and (norm_phrase in norm_name or norm_name in norm_phrase):
                if not contains or len(norm_name) > contains[1]:
                    contains = (int(num), len(norm_name))

    if exact:
        return exact
    if contains:
        return contains[0]

    import difflib

    names = [n for n, _ in fuzzy_candidates]
    close = difflib.get_close_matches(norm_phrase, names, n=1, cutoff=0.68)
    if close:
        return next(num for n, num in fuzzy_candidates if n == close[0])

    return None


def detect_surah_number_lookup(question: str) -> int | None:
    if not SURAH_REVERSE_NUMBER_HINT.search(question) and not re.search(
        r"\bnumber\b.*\b(?:surah|sura|chapter)\b", question, re.I
    ):
        return None
    phrase = _extract_surah_name_phrase(question)
    if phrase:
        return lookup_surah_by_name_phrase(phrase)
    return None


def _has_surah_context(question: str) -> bool:
    return bool(
        QURAN_CONTEXT.search(question)
        or SUMMARY_HINTS.search(question)
        or re.search(r"about\s+(?:the\s+)?(?:surah|sura|chapter)", question, re.I)
        or PERIOD_HINT.search(question)
    )


def detect_verse_range(question: str) -> tuple[int, int, int] | None:
    """Return (surah_number, start_ayah, end_ayah) for a verse range request."""
    q = question.strip()

    m = VERSE_RANGE_OF_CHAPTER.search(q)
    if m:
        start, end, surah = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if start > end:
            start, end = end, start
        if 1 <= surah <= 114 and 1 <= start <= 286 and 1 <= end <= 286 and (end - start + 1) <= MAX_VERSE_RANGE:
            return surah, start, end

    m = CHAPTER_VERSE_RANGE.search(q)
    if m:
        surah, start, end = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if start > end:
            start, end = end, start
        if 1 <= surah <= 114 and 1 <= start <= 286 and 1 <= end <= 286 and (end - start + 1) <= MAX_VERSE_RANGE:
            return surah, start, end

    m = CHAPTER_VERSE_DASH.search(q)
    if m:
        surah, start, end = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if start > end:
            start, end = end, start
        if 1 <= surah <= 114 and 1 <= start <= 286 and 1 <= end <= 286 and (end - start + 1) <= MAX_VERSE_RANGE:
            return surah, start, end

    m = COLON_VERSE_RANGE.search(q)
    if m:
        surah, start, end = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if start > end:
            start, end = end, start
        if 1 <= surah <= 114 and 1 <= start <= 286 and 1 <= end <= 286 and (end - start + 1) <= MAX_VERSE_RANGE:
            return surah, start, end

    return None


def is_verse_query(question: str) -> bool:
    return detect_verse_range(question) is not None or detect_verse_reference(question) is not None


def detect_verse_reference(question: str) -> tuple[int, int] | None:
    """Return (surah_number, ayah_number) when a specific verse is requested."""
    if detect_verse_range(question):
        return None

    q = question.strip()

    m = VERSE_N_OF_CHAPTER.search(q)
    if m:
        ayah, surah = int(m.group(1)), int(m.group(2))
        if 1 <= surah <= 114 and 1 <= ayah <= 286:
            return surah, ayah

    m = CHAPTER_VERSE_N.search(q)
    if m:
        surah, ayah = int(m.group(1)), int(m.group(2))
        if 1 <= surah <= 114 and 1 <= ayah <= 286:
            return surah, ayah

    m = COLON_VERSE_REF.search(q)
    if m:
        surah, ayah = int(m.group(1)), int(m.group(2))
        if 1 <= surah <= 114 and 1 <= ayah <= 286:
            return surah, ayah

    m = re.search(r"([a-z][\w''-]+(?:\s+[a-z][\w''-]+)?)\s+ayah\s+(\d{1,3})\b", question, re.I)
    if m:
        surah = lookup_surah_by_name_phrase(m.group(1).strip())
        ayah = int(m.group(2))
        if surah and 1 <= ayah <= 286:
            return surah, ayah

    return None


# Several prophets share a name with a surah (Yunus, Yusuf, Ibrahim, Nuh, Maryam, Hud...).
PROPHET_CONTEXT = re.compile(r"\b(?:prophet|nabi|hazrat|story|stories|qissa|messenger|life\s+of)\b", re.I)
TRAILING_REQUEST_WORDS = re.compile(
    r"\s+(?:summary|summari[sz]e|overview|meaning|explanation|tafsir|translation|about|in\s+(?:english|urdu|hindi)|please)\b.*$",
    re.I,
)
# Surah names that are also daily-prayer/time words; they need an explicit "surah".
PRAYER_NAMED_SURAHS = frozenset({"asr", "fajr", "duha", "layl", "lail"})
EXPLICIT_SURAH = re.compile(r"\b(?:surah|sura|surat|soorah|chapter)\b|سورہ|سورة|सूरह", re.I)


def detect_surah_number(question: str) -> int | None:
    q = question.lower()
    if PROPHET_CONTEXT.search(question) and not EXPLICIT_SURAH.search(question):
        return None

    m = CHAPTER_SURAH_NUM.search(q)
    if m:
        num = next(int(g) for g in m.groups() if g)
        if 1 <= num <= 114:
            return num

    for pat in (SURAH_NAME_EXTRACT, SURAH_NAME_INLINE):
        m = pat.search(question)
        if m:
            phrase = m.group(1).strip().rstrip("?.!")
            # "Al-Fajr summary" -> "Al-Fajr": trailing request words aren't part of the name.
            phrase = TRAILING_REQUEST_WORDS.sub("", phrase).strip()
            if phrase and not phrase.isdigit():
                hit = lookup_surah_by_name_phrase(phrase)
                if hit:
                    return hit

    # A bare surah name elsewhere in a sentence is usually something else ("Dhuhr and Asr",
    # "the people" -> nas): only resolve it when the question is about a surah.
    explicit = bool(EXPLICIT_SURAH.search(question))
    if not explicit and not SUMMARY_HINTS.search(question):
        return None

    cleaned = re.sub(
        r"summ?a?r[iy]?[sz]e?|summary|overview|for me|please|tell me|about|explain|"
        r"meaning|what is|what's|whats|describe|the|surah|sura|surat|chapter|of|and",
        " ",
        q,
    )
    cleaned = re.sub(r"[^\w\s'-]", " ", cleaned)

    tokens = [
        t.strip("-'")
        for t in cleaned.split()
        if t.strip("-'") and t.strip("-'") not in SEARCH_STOP
    ]

    for token in tokens:
        if token in PRAYER_NAMED_SURAHS and not explicit:
            continue
        if token in SURAH_ALIASES:
            return SURAH_ALIASES[token]
        norm = _normalize_name(token)
        for alias, num in SURAH_ALIASES.items():
            if _normalize_name(alias) == norm:
                return num

    for i in range(len(tokens)):
        for j in range(i + 1, min(i + 4, len(tokens)) + 1):
            joined = _normalize_name("".join(tokens[i:j]))
            if joined in SURAH_ALIASES:
                return SURAH_ALIASES[joined]

    if not _has_surah_context(question):
        return None

    norm_q = _normalize_name("".join(tokens))
    if not norm_q:
        return None

    with get_cursor() as cur:
        cur.execute("SELECT number, name_en, name_en_translation FROM surahs")
        rows = cur.fetchall()

    best_num: int | None = None
    best_len = 0
    for row in rows:
        num, name_en, name_tr = _row_fields(row, "number", "name_en", "name_en_translation")
        # An English translated name ("Friday", "The Light", "The Cow") is also an ordinary word, so
        # it only names a surah when the question says surah/chapter; "what is the importance of
        # Friday prayer" is not a request for Surah Al-Jumu'ah. The transliterated name (Al-Jumu'ah)
        # is distinctive enough to resolve on the weaker "what is / explain" hints too.
        for name in ((name_en, name_tr or "") if explicit else (name_en,)):
            norm_name = _normalize_name(name)
            if len(norm_name) < 5:
                continue
            if norm_name == norm_q:
                return int(num)
            if norm_name in norm_q and len(norm_name) >= 6:
                if len(norm_name) > best_len:
                    best_num, best_len = int(num), len(norm_name)
            for token in tokens:
                if _normalize_name(token) == norm_name:
                    return int(num)
    return best_num


def analyze_keyword_query(question: str, lang: str = "en") -> dict[str, Any]:
    q = question.lower().strip()
    verse_range = detect_verse_range(question)
    if verse_range:
        surah_number, start_ayah, end_ayah = verse_range
        verse_keys = [f"{surah_number}:{n}" for n in range(start_ayah, end_ayah + 1)]
        return {
            "search_terms": [],
            "source_filter": ["quran", "tafsir"],
            "verse_keys": verse_keys,
            "surah_number": surah_number,
            "ayah_start": start_ayah,
            "ayah_end": end_ayah,
            "topic": "verse_range_lookup",
            "detected_language": lang,
            "intent": "verse_range_lookup",
            "wants_period": False,
            "standalone_question": question,
        }

    verse_ref = detect_verse_reference(question)
    if verse_ref:
        surah_number, ayah_number = verse_ref
        return {
            "search_terms": [],
            "source_filter": ["quran", "tafsir"],
            "verse_keys": [f"{surah_number}:{ayah_number}"],
            "surah_number": surah_number,
            "ayah_number": ayah_number,
            "topic": "verse_lookup",
            "detected_language": lang,
            "intent": "verse_lookup",
            "wants_period": False,
            "standalone_question": question,
        }

    reverse_surah = detect_surah_number_lookup(question)
    if reverse_surah:
        return {
            "search_terms": [],
            "source_filter": ["quran"],
            "verse_keys": [],
            "surah_number": reverse_surah,
            "topic": "surah_number_lookup",
            "detected_language": lang,
            "intent": "surah_number_lookup",
            "wants_period": False,
            "standalone_question": question,
        }

    surah_number = detect_surah_number(question)
    if surah_number:
        if SURAH_REVERSE_NUMBER_HINT.search(question) or (
            SURAH_NUMBER_HINT.search(question) and _extract_surah_name_phrase(question)
        ):
            return {
                "search_terms": [],
                "source_filter": ["quran"],
                "verse_keys": [],
                "surah_number": surah_number,
                "topic": "surah_number_lookup",
                "detected_language": lang,
                "intent": "surah_number_lookup",
                "wants_period": False,
                "standalone_question": question,
            }
        return {
            "search_terms": [],
            "source_filter": ["quran", "tafsir"],
            "verse_keys": [],
            "surah_number": surah_number,
            "topic": "surah_summary",
            "detected_language": lang,
            "intent": "surah_summary",
            "wants_period": bool(PERIOD_HINT.search(question)),
            "standalone_question": question,
        }

    terms = extract_search_terms(question)
    expanded = build_analysis(question, lang, terms)
    return {
        **expanded,
        "verse_keys": expanded.get("verse_keys") or [],
        "topic": "",
        "intent": expanded.get("intent", "search"),
    }


def extract_search_terms(text: str, min_len: int = 3) -> list[str]:
    raw = re.findall(r"[a-zA-Z\u0600-\u06FF\u0900-\u097F]{2,}", text.lower())
    terms = []
    for t in raw:
        if t in SEARCH_STOP or len(t) < min_len:
            continue
        terms.append(t)
    return list(dict.fromkeys(terms))


MAX_SEARCH_TERMS = 12


def _roots(terms: list[str]) -> list[str]:
    """Match every term by its root so inflections meet ("backbiting"/"backbite" -> "backbit")."""
    out: list[str] = []
    seen: set[str] = set()
    for term in terms:
        root = _stem(term) or term.lower()
        if root not in seen:
            seen.add(root)
            out.append(root)
    return out[:MAX_SEARCH_TERMS]


def _term_weights(texts: list[str], terms: list[str]) -> dict[str, float]:
    """IDF-style weights over the candidate set: a term found in few rows says more than one found everywhere."""
    lowered = [t.lower() for t in texts]
    total = max(1, len(lowered))
    weights = {}
    for term in terms:
        df = sum(1 for text in lowered if term.lower() in text)
        # A term no candidate contains can't separate candidates; don't let it dilute the rest.
        weights[term] = math.log(1 + total / (1 + df)) if df else 0.0
    return weights


# term (and its root) -> index of the model concept it belongs to. The rewrite model groups
# alternatives ("backbite", "gossip", "slander") into one concept; a source that uses any one
# of them covers that concept. Without this, every synonym counted as a separate requirement
# and a verse using the exact word scored lower the more synonyms the model added.
Synonyms = dict[str, int]


def concept_synonyms(concepts: list[list[str]] | None) -> Synonyms:
    out: Synonyms = {}
    for index, group in enumerate(concepts or []):
        for word in group:
            out[word.lower()] = index
            out[_stem(word) or word.lower()] = index
    return out


_BRIDGE_BY_ROOT: dict[str, str] = {}


def _first_bridge(term: str) -> str:
    """The translation-vocabulary synonym of a term ("combining" -> "together"), looked up by
    stem too: searches match rooted words ("combin"), but TERM_BRIDGES is keyed by whole words."""
    if not _BRIDGE_BY_ROOT:
        for key, values in TERM_BRIDGES.items():
            _BRIDGE_BY_ROOT.setdefault(key.lower(), values[0].lower())
            _BRIDGE_BY_ROOT.setdefault(_stem(key) or key.lower(), values[0].lower())
    term = term.lower()
    return _BRIDGE_BY_ROOT.get(term) or _BRIDGE_BY_ROOT.get(_stem(term) or term, "")


def _same_concept(a: str, b: str, synonyms: Synonyms | None = None) -> bool:
    """A word and its stem ("travelling"/"travell"), a word and its synonym bridge ("combine"/"together"),
    or two alternatives the model grouped as one concept.

    Only a bridge's first entry is a synonym; later entries are separate evidence
    (Yunus -> Jonah is the same name, "fish" is an additional clue).
    """
    a, b = a.lower(), b.lower()
    if a.startswith(b) or b.startswith(a):
        return True
    if synonyms and a in synonyms and synonyms.get(a) == synonyms.get(b):
        return True
    bridge_a, bridge_b = _first_bridge(a), _first_bridge(b)
    return bool(bridge_a and (bridge_a.startswith(b) or b.startswith(bridge_a))) or bool(
        bridge_b and (bridge_b.startswith(a) or a.startswith(bridge_b))
    )


def _concept_groups(terms: list[str], synonyms: Synonyms | None = None) -> list[list[str]]:
    """Terms that name the same idea share a group. Linking is transitive and order-independent:
    "travell" and "travel" are one idea even when a synonym ("journey") joins one of them first,
    otherwise one idea counts as several and a text that merely repeats it outscores a better one."""
    groups: list[list[str]] = []
    for term in terms:
        linked = [g for g in groups if any(_same_concept(term, member, synonyms) for member in g)]
        merged = [term]
        for g in linked:
            merged.extend(g)
            groups.remove(g)
        groups.append(merged)
    return groups


PREFILTER_LIMIT = 60
# A term found in more than this share of rows ("sin", "punish" in tafsir) says little about
# relevance but makes the database recheck thousands of rows; it still adds to the score of
# rows that match the query's rarer terms, but it can't bring a row in on its own.
COMMON_TERM_SHARE = 0.04
# Source tables are only written by ingestion, so a term's document frequency never changes
# within an instance's lifetime. Keyed by (table, filter, text expression, term).
_df_cache: dict[tuple[str, str, str, str], int] = {}
_df_total: dict[tuple[str, str], int] = {}
_DF_CACHE_MAX = 20_000


def _document_frequencies(cur, table: str, text_expr: str, terms: list[str], extra_where: str) -> tuple[int, dict[str, int]]:
    scope = f" WHERE {extra_where}" if extra_where else ""
    also = f" AND {extra_where}" if extra_where else ""
    total_key = (table, extra_where)
    missing = [t for t in terms if (table, extra_where, text_expr, t.lower()) not in _df_cache]
    if missing or total_key not in _df_total:
        # One scalar subquery per term, so each count can use the trigram index (migration 011).
        df_sql = f"SELECT (SELECT COUNT(*) FROM {table}{scope}) AS n" + "".join(
            f", (SELECT COUNT(*) FROM {table} WHERE {text_expr} ILIKE ?{also}) AS d{i}"
            for i in range(len(missing))
        )
        _run_query(cur, df_sql, [f"%{t}%" for t in missing])
        counts = cur.fetchone() or {}
        if len(_df_cache) > _DF_CACHE_MAX:
            _df_cache.clear()
        _df_total[total_key] = int(counts.get("n") or 0)
        for i, t in enumerate(missing):
            _df_cache[(table, extra_where, text_expr, t.lower())] = int(counts.get(f"d{i}") or 0)
    return _df_total[total_key], {t: _df_cache[(table, extra_where, text_expr, t.lower())] for t in terms}


def _ranked_rows(
    table: str, text_expr: str, select_cols: str, terms: list[str], extra_where: str = ""
) -> tuple[list[dict], dict[str, float]]:
    """Rank candidates inside the database and return only the top PREFILTER_LIMIT rows.

    Pulling every row that contains any term into Python (thousands for a word like
    "prayer") made retrieval network-bound. The database computes each term's document
    frequency over the whole table (IDF), scores rows by the weights of the terms they
    contain, and sends back the best few; precise scoring then runs on those rows with
    the same table-wide weights.
    """
    if not terms:
        return [], {}
    with get_cursor() as cur:
        total, dfs = _document_frequencies(cur, table, text_expr, terms, extra_where)
        weights = {t: (math.log(1 + total / (1 + dfs[t])) if dfs[t] else 0.0) for t in terms}
        live = [t for t in terms if dfs[t]]
        if not live:
            return [], weights
        informative = [t for t in live if dfs[t] <= COMMON_TERM_SHARE * total] or live
        score_expr = " + ".join(
            f"(CASE WHEN {text_expr} ILIKE ? THEN {weights[t]:.6f} ELSE 0 END)" for t in live
        )
        match_expr = " OR ".join(f"{text_expr} ILIKE ?" for _ in informative)
        where = f"({match_expr})" + (f" AND {extra_where}" if extra_where else "")
        sql = (
            f"SELECT {select_cols}, ({score_expr}) AS prefilter_score FROM {table} "
            f"WHERE {where} ORDER BY prefilter_score DESC LIMIT {PREFILTER_LIMIT}"
        )
        _run_query(cur, sql, [f"%{t}%" for t in live] + [f"%{t}%" for t in informative])
        return cur.fetchall(), weights


SUPPORTING_WEIGHT = 0.35  # a theme's added words count a third as much as the words the user wrote


def _coverage_scores(
    texts: list[str],
    terms: list[str],
    weights: dict[str, float] | None = None,
    synonyms: Synonyms | None = None,
    supporting: frozenset[str] = frozenset(),
) -> list[float]:
    """Relevance in 0..1: weighted share of the query's concepts a text contains.

    Rare terms weigh more (IDF over the candidate set), a word and its stem count once,
    and adjacent query terms found together ("six days") earn a phrase bonus.
    """
    weights = weights if weights is not None else _term_weights(texts, terms)
    if supporting:
        weights = {t: w * SUPPORTING_WEIGHT if t.lower() in supporting else w for t, w in weights.items()}
    pairs = [f"{a.lower()} {b.lower()}" for a, b in zip(terms, terms[1:])]
    concepts = _concept_groups(terms, synonyms)
    raw = []
    for text in texts:
        lower = text.lower()
        # A word and its stem ("travelling"/"travell") are one concept: count it once.
        matched = sum(
            max((weights[t] for t in group if t.lower() in lower), default=0.0) for group in concepts
        )
        phrase = sum(1 for p in pairs if p in lower)
        # Long passages (2,000-char tafsir) contain many words by sheer length; damp them mildly.
        length_damping = 1 + 0.3 * max(0.0, math.log(len(lower) / 400)) if lower else 1.0
        raw.append(matched * (1 + 0.5 * phrase) / length_damping if matched else 0.0)
    # Coverage of the query's concepts, so scores compare across sources (verses vs hadith).
    # Concepts no candidate contains weigh 0 and so don't count against anyone.
    # Expansion adds bridges and theme words, so no text covers every concept; a text that
    # covers the three most informative ones is a full match.
    concept_weights = sorted((max(weights[t] for t in group) for group in concepts), reverse=True)
    total = sum(concept_weights[:3]) or 1.0
    return [min(1.0, r / total) for r in raw]


def _score_text(text: str, terms: list[str]) -> float:
    if not terms:
        return 0.0
    lower = text.lower()
    hits = sum(1 for t in terms if t in lower)
    if hits == 0:
        return 0.0
    # Reward matching multiple distinct terms, not just one common word
    ratio = hits / len(terms)
    bonus = 0.15 * (hits - 1) if hits > 1 else 0.0
    return min(1.0, ratio + bonus)


def _fetch_hadith_by_refs(refs: list[str]) -> list[dict]:
    if not refs:
        return []
    results = []
    with get_cursor() as cur:
        for ref in refs:
            if use_sqlite():
                cur.execute(
                    "SELECT id, reference, chapter_en, arabic, english FROM hadiths WHERE reference = ?",
                    (ref,),
                )
            else:
                cur.execute(
                    "SELECT id, reference, chapter_en, arabic, english FROM hadiths WHERE reference = %s",
                    (ref,),
                )
            row = cur.fetchone()
            if not row:
                continue
            hid, reference, ch, ar, en = _row_fields(
                row, "id", "reference", "chapter_en", "arabic", "english"
            )
            content = f"{reference}. Chapter: {ch}. English: {en[:2000]}."
            results.append(
                {
                    "source_type": "hadith",
                    "source_ref": reference,
                    "content": content,
                    "metadata": {"hadith_id": hid, "curated": True},
                    "similarity": 0.96,
                }
            )
    return results


def _fetch_ayah_chunks(verse_keys: list[str]) -> list[dict]:
    if not verse_keys:
        return []
    results = []
    keys = list(dict.fromkeys(verse_keys))
    with get_cursor() as cur:
        if use_sqlite():
            rows = []
            for vk in keys:
                cur.execute(
                    """
                    SELECT verse_key, arabic, transliteration, translation_en, translation_ur
                    FROM ayahs WHERE verse_key = ?
                    """,
                    (vk,),
                )
                row = cur.fetchone()
                if row:
                    rows.append(row)
        else:
            cur.execute(
                """
                SELECT verse_key, arabic, transliteration, translation_en, translation_ur
                FROM ayahs WHERE verse_key = ANY(%s)
                """,
                (keys,),
            )
            rows = cur.fetchall()

        by_key = {}
        for row in rows:
            vk, ar, tr, en, ur = _row_fields(
                row, "verse_key", "arabic", "transliteration", "translation_en", "translation_ur"
            )
            by_key[vk] = (ar, tr, en, ur)

        for vk in keys:
            if vk not in by_key:
                continue
            ar, tr, en, ur = by_key[vk]
            content = f"Quran {vk}. Arabic: {ar}. English: {en}. Urdu: {ur}."
            results.append(
                {
                    "source_type": "quran",
                    "source_ref": f"Quran {vk}",
                    "content": content,
                    "metadata": {"verse_key": vk, "curated": True},
                    "similarity": 0.95,
                }
            )
    return results


def _search_ayahs(
    terms: list[str], limit: int, synonyms: Synonyms | None = None, supporting: frozenset[str] = frozenset()
) -> list[dict]:
    if not terms:
        return []
    terms = _roots(terms)
    rows, weights = _ranked_rows(
        "ayahs",
        "(COALESCE(translation_en, '') || ' ' || COALESCE(transliteration, '') || ' ' || COALESCE(translation_ur, ''))",
        "verse_key, arabic, transliteration, translation_en, translation_ur",
        terms,
    )
    results = []
    fields = [
        _row_fields(row, "verse_key", "arabic", "transliteration", "translation_en", "translation_ur")
        for row in rows
    ]
    scores = _coverage_scores([f"{en} {tr}" for _vk, _ar, tr, en, _ur in fields], terms, weights, synonyms, supporting)
    for (vk, ar, tr, en, ur), score in zip(fields, scores):
        content = f"Quran {vk}. Arabic: {ar}. English: {en}. Urdu: {ur}."
        if score < 0.2:
            continue
        results.append(
            {
                "source_type": "quran",
                "source_ref": f"Quran {vk}",
                "content": content,
                "metadata": {"verse_key": vk},
                "similarity": score,
            }
        )

    results.sort(key=lambda x: x["similarity"], reverse=True)
    return results[:limit]


HADITH_META_TERMS = frozenset({
    "hadith", "hadeeth", "bukhari", "sahih", "prophet", "say", "said", "there", "islam", "islamic",
    "what", "did", "about", "tell", "prophet's", "messenger", "sunnah", "regarding", "muhammad",
})


def _hadith_topic_terms(terms: list[str]) -> list[str]:
    topic = [t for t in terms if t.lower() not in HADITH_META_TERMS and len(t) > 2]
    expanded: list[str] = []
    synonyms = {
        "gossip": "slander", "gossiping": "slander", "aqiqah": "sacrifice",
        "breastfeeding": "suckling", "fitr": "fitrah", "adha": "sacrifice",
    }
    for t in topic:
        expanded.append(t)
        if t.lower() in synonyms:
            expanded.append(synonyms[t.lower()])
    return expanded or terms[:4]


def _search_hadiths(
    terms: list[str], limit: int, synonyms: Synonyms | None = None, supporting: frozenset[str] = frozenset()
) -> list[dict]:
    if not terms:
        return []
    topic_terms = _roots(_hadith_topic_terms(terms))
    rows, weights = _ranked_rows(
        "hadiths",
        "(COALESCE(chapter_en, '') || ' ' || COALESCE(english, ''))",
        "id, reference, chapter_en, arabic, SUBSTR(english, 1, 1500) AS english",
        topic_terms,
    )
    results = []
    fields = [_row_fields(row, "id", "reference", "chapter_en", "arabic", "english") for row in rows]
    scores = _coverage_scores([f"{ch} {en[:1500]}" for _h, _r, ch, _a, en in fields], topic_terms, weights, synonyms, supporting)
    for (hid, ref, ch, ar, en), score in zip(fields, scores):
        content = f"{ref}. Chapter: {ch}. English: {en[:1500]}."
        if score < 0.35:
            continue
        results.append(
            {
                "source_type": "hadith",
                "source_ref": ref,
                "content": content,
                "metadata": {"hadith_id": hid},
                "similarity": score,
            }
        )

    results.sort(key=lambda x: x["similarity"], reverse=True)
    return results[:limit]


def _search_duas(terms: list[str], limit: int, dua_categories: list[str] | None = None) -> list[dict]:
    if not terms:
        return []
    clauses = []
    params: list[Any] = []
    for t in terms[:6]:
        clauses.append("(title_en ILIKE ? OR translation_en ILIKE ? OR translation_ur ILIKE ?)")
        pat = f"%{t}%"
        params.extend([pat, pat, pat])

    where = " OR ".join(clauses)
    category_sql = ""
    if dua_categories:
        placeholders = ", ".join("?" * len(dua_categories))
        category_sql = f" AND category IN ({placeholders})"
        params.extend(dua_categories)

    # No SQL-level LIMIT — see _search_ayahs for why. duas is a small curated table.
    sql = """
        SELECT id, title_en, arabic, transliteration, translation_en, translation_ur, source, category
        FROM duas WHERE (""" + where + ")" + category_sql

    results = []
    with get_cursor() as cur:
        _run_query(cur, sql, params)
        rows = cur.fetchall()

    for row in rows:
        did, title, ar, tr, en, ur, src, row_cat = _row_fields(
            row,
            "id",
            "title_en",
            "arabic",
            "transliteration",
            "translation_en",
            "translation_ur",
            "source",
            "category",
        )
        content = (
            f"Dua {did}: {title}. Arabic: {ar}. Transliteration: {tr}. "
            f"English: {en}. Urdu: {ur}. Source: {src}"
        )
        score = _score_text(content, terms)
        if score < 0.35:
            continue
        results.append(
            {
                "source_type": "dua",
                "source_ref": f"Dua {did}",
                "content": content,
                "metadata": {"dua_id": did, "category": row_cat},
                "similarity": score,
            }
        )

    results.sort(key=lambda x: x["similarity"], reverse=True)
    return results[:limit]


def fetch_duas_by_categories(categories: list[str], limit: int = 2) -> list[dict]:
    """Load dua chunks directly from DB when retrieval missed them."""
    if not categories:
        return []
    placeholders = ", ".join("?" * len(categories))
    sql = f"""
        SELECT id, title_en, arabic, transliteration, translation_en, translation_ur, source, category
        FROM duas WHERE category IN ({placeholders})
        LIMIT ?
    """
    results: list[dict] = []
    with get_cursor() as cur:
        _run_query(cur, sql, [*categories, limit * 2])
        rows = cur.fetchall()

    for row in rows:
        did, title, ar, tr, en, ur, src, row_cat = _row_fields(
            row,
            "id",
            "title_en",
            "arabic",
            "transliteration",
            "translation_en",
            "translation_ur",
            "source",
            "category",
        )
        content = (
            f"Dua {did}: {title}. Arabic: {ar}. Transliteration: {tr}. "
            f"English: {en}. Urdu: {ur}. Source: {src}"
        )
        results.append(
            {
                "source_type": "dua",
                "source_ref": f"Dua {did}",
                "content": content,
                "metadata": {"dua_id": did, "category": row_cat},
                "similarity": 1.0,
            }
        )
    return results[:limit]


def _search_tafsir(
    terms: list[str], limit: int, synonyms: Synonyms | None = None, supporting: frozenset[str] = frozenset()
) -> list[dict]:
    if not terms:
        return []
    terms = _roots(terms)
    rows, weights = _ranked_rows(
        "tafsir", "SUBSTR(text, 1, 2000)", "verse_key, source, SUBSTR(text, 1, 2000) AS text", terms, "source IN ('ibn_kathir_en', 'maududi_ur')"
    )
    results = []
    fields = [_row_fields(row, "verse_key", "source", "text") for row in rows]
    scores = _coverage_scores([txt[:2000] for _vk, _src, txt in fields], terms, weights, synonyms, supporting)
    for (vk, src, txt), score in zip(fields, scores):
        content = f"Tafsir {src} {vk}: {txt[:2000]}"
        if score < 0.25:
            continue
        results.append(
            {
                "source_type": "tafsir",
                "source_ref": f"Tafsir {vk} ({src})",
                "content": content,
                "metadata": {"verse_key": vk, "tafsir_source": src},
                "similarity": score,
            }
        )

    results.sort(key=lambda x: x["similarity"], reverse=True)
    return results[:limit]


def _fetch_surah_summary_chunks(surah_number: int) -> list[dict]:
    chunks: list[dict] = []
    with get_cursor() as cur:
        _run_query(
            cur,
            """
            SELECT verse_key, arabic, transliteration, translation_en, translation_ur, ayah_number
            FROM ayahs WHERE surah_number = ? ORDER BY ayah_number
            """,
            (surah_number,),
        )
        ayah_rows = cur.fetchall()
        ayah_count = len(ayah_rows)
        show_nums = set(_representative_ayah_numbers(ayah_count))
        tafsir_anchors = _tafsir_anchor_ayahs(ayah_count)

    tafsir_en, tafsir_ur = _fetch_tafsir_at_ayahs(surah_number, tafsir_anchors)

    for row in ayah_rows:
        vk, ar, tr, en, ur, num = _row_fields(
            row,
            "verse_key",
            "arabic",
            "transliteration",
            "translation_en",
            "translation_ur",
            "ayah_number",
        )
        if num not in show_nums:
            continue
        content = f"Quran {vk}. Arabic: {ar}. English: {en}. Urdu: {ur}."
        chunks.append(
            {
                "source_type": "quran",
                "source_ref": f"Quran {vk}",
                "content": content,
                "metadata": {"verse_key": vk, "surah_summary": True},
                "similarity": 0.99,
            }
        )

    for anchor in tafsir_anchors:
        en_txt = tafsir_en.get(anchor)
        if en_txt:
            chunks.append(
                {
                    "source_type": "tafsir",
                    "source_ref": f"Tafsir {surah_number}:{anchor} (ibn_kathir_en)",
                    "content": f"Tafsir ibn_kathir_en {surah_number}:{anchor}: {en_txt[:2500]}",
                    "metadata": {
                        "verse_key": f"{surah_number}:{anchor}",
                        "tafsir_source": "ibn_kathir_en",
                        "surah_summary": True,
                    },
                    "similarity": 0.98 - (anchor * 0.0001),
                }
            )
        ur_txt = tafsir_ur.get(anchor)
        if ur_txt:
            chunks.append(
                {
                    "source_type": "tafsir",
                    "source_ref": f"Tafsir {surah_number}:{anchor} (maududi_ur)",
                    "content": f"Tafsir maududi_ur {surah_number}:{anchor}: {ur_txt[:1500]}",
                    "metadata": {
                        "verse_key": f"{surah_number}:{anchor}",
                        "tafsir_source": "maududi_ur",
                        "surah_summary": True,
                    },
                    "similarity": 0.97 - (anchor * 0.0001),
                }
            )

    return chunks


def _fetch_verse_range_chunks(surah_number: int, start_ayah: int, end_ayah: int) -> list[dict]:
    verse_keys = [f"{surah_number}:{n}" for n in range(start_ayah, end_ayah + 1)]
    return _fetch_ayah_chunks(verse_keys)


def _fetch_verse_lookup_chunks(verse_key: str) -> list[dict]:
    chunks = _fetch_ayah_chunks([verse_key])
    surah_num, ayah_num = verse_key.split(":")
    with get_cursor() as cur:
        for source in ("ibn_kathir_en", "maududi_ur"):
            _run_query(
                cur,
                "SELECT text FROM tafsir WHERE verse_key = ? AND source = ?",
                (verse_key, source),
            )
            row = cur.fetchone()
            if not row:
                continue
            txt = _row_fields(row, "text")[0]
            if not txt or len(txt.strip()) < 20:
                continue
            chunks.append(
                {
                    "source_type": "tafsir",
                    "source_ref": f"Tafsir {verse_key} ({source})",
                    "content": f"Tafsir {source} {verse_key}: {txt[:2000]}",
                    "metadata": {"verse_key": verse_key, "tafsir_source": source, "verse_lookup": True},
                    "similarity": 0.98,
                }
            )
    return chunks


_SEARCH_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="kw-search")


def keyword_retrieve_smart(
    question: str,
    lang: str = "en",
    extra_terms: list[str] | None = None,
    concepts: list[list[str]] | None = None,
) -> tuple[list[dict], dict[str, Any]]:
    """extra_terms: model-produced keywords in the translations' vocabulary, searched first.
    concepts: the same keywords grouped into alternatives for one idea (see concept_synonyms)."""
    analysis = analyze_keyword_query(question, lang)
    synonyms = concept_synonyms(concepts)

    if analysis.get("intent") == "verse_range_lookup" and analysis.get("verse_keys"):
        return (
            _fetch_verse_range_chunks(
                analysis["surah_number"],
                analysis["ayah_start"],
                analysis["ayah_end"],
            ),
            analysis,
        )

    if analysis.get("intent") == "verse_lookup" and analysis.get("verse_keys"):
        return _fetch_verse_lookup_chunks(analysis["verse_keys"][0]), analysis

    if analysis.get("intent") == "surah_number_lookup" and analysis.get("surah_number"):
        return _fetch_surah_summary_chunks(analysis["surah_number"]), analysis

    if analysis.get("intent") == "surah_summary" and analysis.get("surah_number"):
        return _fetch_surah_summary_chunks(analysis["surah_number"]), analysis

    terms = analysis["search_terms"]
    if extra_terms:
        seen = {t.lower() for t in extra_terms}
        terms = list(extra_terms) + [t for t in terms if t.lower() not in seen]
        analysis = {**analysis, "search_terms": terms}
    source_filter = analysis["source_filter"]
    dua_categories = analysis.get("dua_categories") or []
    # Theme-added words are supporting evidence only; words the model chose are the question's own.
    own = {t.lower() for t in (extra_terms or [])}
    supporting = frozenset(r.lower() for r in _roots([t for t in analysis.get("supporting_terms") or [] if t.lower() not in own]))
    supporting -= {r.lower() for r in _roots(list(own))}
    settings = get_settings()
    per_source = max(6, settings.rag_retrieval_k // max(1, len(source_filter)))

    candidates: list[dict] = []
    candidates.extend(_fetch_ayah_chunks(analysis.get("verse_keys") or []))
    candidates.extend(_fetch_hadith_by_refs(analysis.get("hadith_refs") or []))

    # Each source is an independent database round trip; run them side by side.
    searches = []
    if "quran" in source_filter:
        searches.append(_SEARCH_POOL.submit(_search_ayahs, terms, per_source, synonyms, supporting))
    if "hadith" in source_filter:
        searches.append(_SEARCH_POOL.submit(_search_hadiths, terms, per_source, synonyms, supporting))
    if "dua" in source_filter:
        searches.append(_SEARCH_POOL.submit(_search_duas, terms, per_source, dua_categories or None))
    if "tafsir" in source_filter:
        searches.append(_SEARCH_POOL.submit(_search_tafsir, terms, per_source // 2, synonyms, supporting))
    for search in searches:
        candidates.extend(search.result())

    seen: dict[str, dict] = {}
    for c in candidates:
        ref = c["source_ref"]
        if ref not in seen or c["similarity"] > seen[ref]["similarity"]:
            seen[ref] = c

    # Each source scored against its own vocabulary (verses never say "Zuhr"), so re-score the
    # merged pool once with shared weights to make verses, hadith and tafsir comparable.
    pool = list(seen.values())
    # Theme-pinned ("curated") sources keep their fixed score only when no model understanding
    # is available; otherwise they compete on relevance like every other candidate.
    searched = pool if extra_terms else [c for c in pool if not c.get("metadata", {}).get("curated")]
    if terms and searched:
        for c, score in zip(searched, _coverage_scores([c["content"] for c in searched], _roots(terms), None, synonyms, supporting)):
            c["similarity"] = score

    ranked = sorted(pool, key=lambda x: x["similarity"], reverse=True)
    has_curated = not extra_terms and any(c.get("metadata", {}).get("curated") for c in ranked)
    if has_curated:
        curated = [c for c in ranked if c.get("metadata", {}).get("curated")]
        other = [c for c in ranked if not c.get("metadata", {}).get("curated") and c["similarity"] >= 0.3]
        ranked = curated + other
    else:
        ranked = [c for c in ranked if c["similarity"] >= 0.3]

    return ranked[: settings.rag_retrieval_k], analysis


def _parse_dua_fields(content: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    title_m = re.match(r"Dua [^:]+:\s*([^.]+)", content)
    if title_m:
        fields["title"] = title_m.group(1).strip()
    for key in ("Arabic", "Transliteration", "English", "Urdu", "Source"):
        m = re.search(
            rf"{key}:\s*(.+?)(?=\s+(?:Transliteration|English|Urdu|Source|Arabic):|$)",
            content,
            re.S,
        )
        if m:
            fields[key.lower()] = m.group(1).strip().rstrip(".")
    return fields


def format_dua_answer(chunks: list[dict], lang: str, max_duas: int = 2) -> str | None:
    """Build a readable dua answer from retrieved dua chunks."""
    duas = [c for c in chunks if c.get("source_type") == "dua"]
    if not duas:
        return None

    intros = {
        "en": "Here are relevant duas from our collection:",
        "ur": "ہمارے مجموعے سے متعلقہ دعائیں:",
        "hi": "हमारे संग्रह से संबंधित दुआएँ:",
    }
    lines = [intros.get(lang, intros["en"]), ""]

    for d in duas[:max_duas]:
        fields = _parse_dua_fields(d.get("content", ""))
        title = fields.get("title") or d.get("source_ref", "Dua")
        ref = d.get("source_ref", "")
        lines.append(f"• {title} ({ref})")
        if fields.get("arabic"):
            lines.append(fields["arabic"])
        if lang == "ur" and fields.get("urdu"):
            lines.append(fields["urdu"])
        elif lang == "hi":
            if fields.get("english"):
                lines.append(fields["english"])
        else:
            if fields.get("english"):
                lines.append(fields["english"])
        if fields.get("transliteration"):
            lines.append(f"({fields['transliteration']})")
        if fields.get("source"):
            src_labels = {"en": "Source", "ur": "ماخذ", "hi": "स्रोत"}
            lines.append(f"{src_labels.get(lang, 'Source')}: {fields['source']}")
        lines.append("")

    return "\n".join(lines).strip()


def format_surah_name_answer(surah_number: int, lang: str) -> str:
    with get_cursor() as cur:
        _run_query(
            cur,
            "SELECT name_en, name_en_translation, name_ar, ayah_count, revelation_type FROM surahs WHERE number = ?",
            (surah_number,),
        )
        row = cur.fetchone()
    if not row:
        return f"Surah {surah_number} not found."

    name_en, name_tr, name_ar, ayah_count, rev = _row_fields(
        row, "name_en", "name_en_translation", "name_ar", "ayah_count", "revelation_type"
    )

    if lang == "ur":
        tr = name_tr or name_en
        return f"سورہ نمبر {surah_number} کا نام {name_ar} ({name_en} — {tr}) ہے۔ یہ {ayah_count} آیات کی {rev} سورہ ہے۔"
    if lang == "hi":
        return (
            f"सूरह संख्या {surah_number} का नाम {name_en} ({name_tr or name_en}) है। "
            f"यह {ayah_count} आयतों की {rev} सूरह है।"
        )
    tr = f" ({name_tr})" if name_tr else ""
    return (
        f"Surah {surah_number} is {name_en}{tr} — {ayah_count} ayahs, {rev} revelation."
    )


def format_surah_number_answer(surah_number: int, lang: str) -> str:
    with get_cursor() as cur:
        _run_query(
            cur,
            "SELECT name_en, name_en_translation, name_ar, ayah_count, revelation_type FROM surahs WHERE number = ?",
            (surah_number,),
        )
        row = cur.fetchone()
    if not row:
        return f"Surah {surah_number} not found."

    name_en, name_tr, name_ar, ayah_count, rev = _row_fields(
        row, "name_en", "name_en_translation", "name_ar", "ayah_count", "revelation_type"
    )

    if lang == "ur":
        tr = name_tr or name_en
        return f"{name_ar} ({name_en}) سورہ نمبر {surah_number} ہے — {ayah_count} آیات، {rev}۔"
    if lang == "hi":
        return f"{name_en} सूरह संख्या {surah_number} है — {ayah_count} आयतें, {rev}।"
    tr = f" ({name_tr})" if name_tr else ""
    return f"{name_en}{tr} is Surah {surah_number} — {ayah_count} ayahs, {rev} revelation."


def _curated_intro(themes: list[str], lang: str, question: str) -> str:
    is_dua = bool(DUA_HINT.search(question))
    if is_dua and "study" in themes:
        return {
            "en": (
                "We don't have a dedicated exam dua in our collection yet. "
                "Related Quranic guidance on knowledge:"
            ),
            "ur": (
                "امتحان کی مخصوص دعا ہمارے مجموعے میں نہیں ہے۔ "
                "علم کے بارے میں قرآنی رہنمائی:"
            ),
            "hi": (
                "परीक्षा की विशेष दुआ हमारे संग्रह में नहीं है। "
                "ज्ञान पर कुरान से संबंधित मार्गदर्शन:"
            ),
        }.get(lang, "Related Quranic guidance on knowledge:")
    if "purpose" in themes:
        return {
            "en": "According to the Quran, the purpose of human life includes:",
            "ur": "قرآن کی روشنی میں انسان کی تخلیق کا مقصد:",
            "hi": "कुरान के अनुसार इंसान की रचना का उद्देश्य:",
        }.get(lang, "According to the Quran:")
    return {
        "en": "Relevant guidance from the Quran:",
        "ur": "قرآن سے متعلقہ رہنمائی:",
        "hi": "कुरान से संबंधित मार्गदर्शन:",
    }.get(lang, "Relevant guidance from the Quran:")


def format_curated_answer(chunks: list[dict], lang: str, analysis: dict[str, Any] | None = None) -> str | None:
    """Short summary when curated Quran verses were topic-matched."""
    curated = [c for c in chunks if c.get("metadata", {}).get("curated")]
    if not curated:
        return None

    themes = (analysis or {}).get("themes") or []
    question = (analysis or {}).get("standalone_question", "")
    from app.services.query_expansion import get_theme_summary

    themed = get_theme_summary(themes, lang)
    if themed:
        return themed
    return _curated_intro(themes, lang, question)


def _is_mostly_latin(text: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return False
    latin = sum(1 for c in letters if ord(c) < 128)
    return latin / len(letters) >= 0.72


def _tafsir_anchor_ayahs(ayah_count: int) -> list[int]:
    if ayah_count <= 1:
        return [1]
    anchors = {1, ayah_count}
    if ayah_count >= 12:
        anchors.add(ayah_count // 2)
    if ayah_count >= 24:
        anchors.add((2 * ayah_count) // 3)
    return sorted(anchors)


def _representative_ayah_numbers(ayah_count: int) -> list[int]:
    if ayah_count <= 8:
        return list(range(1, ayah_count + 1))
    picks = [1, 2, 3, ayah_count // 2, ayah_count - 1, ayah_count]
    return sorted({n for n in picks if 1 <= n <= ayah_count})


def _polish_teaching_bullet(text: str) -> str | None:
    bullet = re.sub(r"\s+", " ", text).strip().rstrip(",")
    if len(bullet) < 25 or len(bullet) > 220:
        return None
    if re.search(r"\b(because|then|and|the|of|who|which|here|because)$", bullet, re.I):
        return None
    if not bullet.endswith(".") and "," in bullet:
        return None
    if re.match(r'^Say,', bullet):
        return None
    if bullet[0].islower():
        bullet = bullet[0].upper() + bullet[1:]
    return bullet


def _extract_ibn_kathir_teaching_bullets(text: str, max_bullets: int = 6) -> list[str]:
    """Pull section themes and 'meaning' explanations from Ibn Kathir English tafsir."""
    flat = re.sub(r"\s+", " ", text).strip()
    bullets: list[str] = []
    seen: set[str] = set()

    for m in re.finditer(
        r"([A-Z][A-Za-z'',\- ]{18,115}?)"
        r"(?:\s+In rejection|\s+Then, Allah|\s+Allah says|\s+Concerning Allah)",
        flat,
    ):
        heading = m.group(1).strip().rstrip(",")
        if heading.startswith("In the Name"):
            continue
        polished = _polish_teaching_bullet(heading)
        if not polished:
            continue
        key = polished.lower()[:55]
        if key not in seen:
            seen.add(key)
            bullets.append(polished)

    theme_terms = (
        "day of judgement",
        "judgment",
        "hereafter",
        "resurrect",
        "warning",
        "proof",
        "paradise",
        "hell",
        "righteous",
        "deny",
        "disbelieve",
        "reward",
        "punishment",
        "taqwa",
    )
    scored: list[tuple[int, str]] = []
    for m in re.finditer(
        r"meaning,\s+([^()]{30,220}?)\.",
        flat,
        re.I,
    ):
        sent = re.sub(r"\s+", " ", m.group(1)).strip().strip("'\"")
        if not _is_mostly_latin(sent):
            continue
        if sent.lower().startswith("an established, firm and peaceful resting"):
            continue
        if sent.lower().startswith("he made them as pegs"):
            continue
        score = sum(1 for t in theme_terms if t in sent.lower())
        if score or len(sent) > 60:
            polished = _polish_teaching_bullet(sent if sent.endswith(".") else sent + ".")
            if polished:
                scored.append((score, polished))

    scored.sort(key=lambda x: (-x[0], -len(x[1])))
    for _score, sent in scored:
        key = sent.lower()[:55]
        if key not in seen:
            seen.add(key)
            bullets.append(sent)

    for m in re.finditer(r"(This is a severe threat[^.]+\.)", flat):
        polished = _polish_teaching_bullet(m.group(1).strip())
        if not polished:
            continue
        key = polished.lower()[:55]
        if key not in seen:
            seen.add(key)
            bullets.append(polished)

    return bullets[:max_bullets]


def _fetch_tafsir_at_ayahs(surah_number: int, ayah_numbers: list[int]) -> tuple[dict[int, str], dict[int, str]]:
    en_map: dict[int, str] = {}
    ur_map: dict[int, str] = {}
    with get_cursor() as cur:
        for num in ayah_numbers:
            vk = f"{surah_number}:{num}"
            _run_query(
                cur,
                "SELECT text FROM tafsir WHERE verse_key = ? AND source = 'ibn_kathir_en'",
                (vk,),
            )
            row = cur.fetchone()
            if row:
                en_map[num] = _row_fields(row, "text")[0]
            _run_query(
                cur,
                "SELECT text FROM tafsir WHERE verse_key = ? AND source = 'maududi_ur'",
                (vk,),
            )
            row = cur.fetchone()
            if row:
                txt = _row_fields(row, "text")[0].strip()
                if len(txt) > 20:
                    ur_map[num] = txt
    return en_map, ur_map


def _build_surah_teaching_bullets(
    ayahs: list,
    lang: str,
    tafsir_en: dict[int, str],
    tafsir_ur: dict[int, str],
) -> list[str]:
    bullets: list[str] = []
    seen: set[str] = set()

    if lang == "ur" and tafsir_ur:
        for txt in tafsir_ur.values():
            for sent in re.split(r"(?<=[۔!?])\s+", txt):
                sent = sent.strip()
                if 25 <= len(sent) <= 220 and sent not in seen:
                    seen.add(sent)
                    bullets.append(sent)

    if tafsir_en:
        per_anchor = [
            _extract_ibn_kathir_teaching_bullets(tafsir_en[anchor], max_bullets=4)
            for anchor in sorted(tafsir_en.keys())
        ]
        per_anchor = [g for g in per_anchor if g]
        idx = 0
        while len(bullets) < 5 and any(idx < len(g) for g in per_anchor):
            for group in per_anchor:
                if idx < len(group):
                    b = group[idx]
                    key = b.lower()[:55]
                    if key not in seen:
                        seen.add(key)
                        bullets.append(b)
            idx += 1

    if len(bullets) < 3:
        indices = _representative_ayah_numbers(len(ayahs))
        use_ur = lang == "ur"
        use_hi = lang == "hi"
        for row in ayahs:
            num, _ar, en, ur, _tr = _row_fields(
                row, "ayah_number", "arabic", "translation_en", "translation_ur", "transliteration"
            )
            if num not in indices:
                continue
            trans = ur if use_ur and ur else en
            if use_hi:
                trans = en
            if trans and len(trans) > 12:
                key = trans.lower()[:55]
                if key not in seen:
                    seen.add(key)
                    bullets.append(trans.strip())

    return bullets[:5]


def _period_note(revelation_type: str, tafsir_text: str, lang: str) -> str:
    if lang == "ur":
        if revelation_type == "Medinan":
            base = (
                "نزولی دور: مدنی — یہ سورہ ہجرتِ مدینہ کے بعد نازل ہوئی۔ "
                "اس میں عموماً مسلمانوں کی جماعت، شریعت، اور اہلِ کتاب سے تعلقات پر گفتگو ہے۔"
            )
        else:
            base = (
                "نزولی دور: مکی — یہ سورہ ہجرت سے پہلے نازل ہوئی۔ "
                "اس میں عموماً ایمان، توحید، اور آخرت پر زور ہے۔"
            )
    elif lang == "hi":
        if revelation_type == "Medinan":
            base = (
                "अवतरण काल: मदनी — हिजरत के बाद नाज़िल। "
                "मुस्लिम समुदाय, शरीयत और अहले किताब से संबंधित विषय।"
            )
        else:
            base = (
                "अवतरण काल: मक्की — हिजरत से पहले नाज़िल। "
                "ईमान, तौहीद और आख़िरत पर अधिक ज़ोर।"
            )
    else:
        if revelation_type == "Medinan":
            base = (
                "Revelation period: Medinan — revealed after the Hijrah to Madinah. "
                "These surahs often address the Muslim community, law, and relations with People of the Book."
            )
        else:
            base = (
                "Revelation period: Meccan — revealed before the Hijrah to Makkah. "
                "These surahs often focus on faith (iman), monotheism (tawheed), and the Hereafter."
            )

    if tafsir_text:
        for sent in re.split(r"(?<=[.!?])\s+", tafsir_text[:4000]):
            if re.search(r"reveal|medinan|meccan|hijrah|hijra|emigration|madinah|makkah", sent, re.I):
                snippet = re.sub(r"\s+", " ", sent).strip()
                if 40 < len(snippet) < 400:
                    base += f"\n• {snippet}"
                    break
    return base


def format_verse_range_answer(surah_number: int, start_ayah: int, end_ayah: int, lang: str) -> str:
    with get_cursor() as cur:
        _run_query(
            cur,
            "SELECT name_en, name_en_translation FROM surahs WHERE number = ?",
            (surah_number,),
        )
        surah = cur.fetchone()
        _run_query(
            cur,
            """
            SELECT ayah_number, arabic, translation_en, translation_ur, transliteration
            FROM ayahs
            WHERE surah_number = ? AND ayah_number BETWEEN ? AND ?
            ORDER BY ayah_number
            """,
            (surah_number, start_ayah, end_ayah),
        )
        rows = cur.fetchall()

    if not surah or not rows:
        return f"Verses {surah_number}:{start_ayah}-{end_ayah} not found."

    name_en, name_tr = _row_fields(surah, "name_en", "name_en_translation")

    if lang == "ur":
        header = f"سورہ {name_en} ({surah_number}:{start_ayah}-{end_ayah})"
        trans_label = "ترجمہ:"
        translit_label = "تلفظ:"
    elif lang == "hi":
        header = f"सूरह {name_en} ({surah_number}:{start_ayah}-{end_ayah})"
        trans_label = "अनुवाद:"
        translit_label = "लिप्यंतरण:"
    else:
        header = f"Quran {surah_number}:{start_ayah}-{end_ayah} — {name_en}"
        if name_tr:
            header += f" ({name_tr})"
        trans_label = "Translation:"
        translit_label = "Transliteration:"

    lines = [header, ""]
    for row in rows:
        num, arabic, trans_en, trans_ur, translit = _row_fields(
            row, "ayah_number", "arabic", "translation_en", "translation_ur", "transliteration"
        )
        trans = (trans_ur or trans_en) if lang == "ur" else trans_en
        lines.append(f"{surah_number}:{num}")
        lines.append(arabic)
        if translit:
            lines.append(f"{translit_label} {translit}")
        if trans:
            lines.append(f"{trans_label} {trans}")
        lines.append("")

    return "\n".join(lines).strip()


def format_verse_answer(verse_key: str, lang: str) -> str:
    surah_number, ayah_number = (int(x) for x in verse_key.split(":"))
    with get_cursor() as cur:
        _run_query(
            cur,
            "SELECT name_en, name_en_translation FROM surahs WHERE number = ?",
            (surah_number,),
        )
        surah = cur.fetchone()
        _run_query(
            cur,
            """
            SELECT arabic, translation_en, translation_ur, transliteration
            FROM ayahs WHERE surah_number = ? AND ayah_number = ?
            """,
            (surah_number, ayah_number),
        )
        ayah = cur.fetchone()

    if not surah or not ayah:
        return f"Verse {verse_key} not found."

    name_en, name_tr = _row_fields(surah, "name_en", "name_en_translation")
    arabic, trans_en, trans_ur, translit = _row_fields(
        ayah, "arabic", "translation_en", "translation_ur", "transliteration"
    )

    if lang == "ur":
        header = f"سورہ {name_en} ({surah_number}:{ayah_number})"
        trans = trans_ur or trans_en
        trans_label = "ترجمہ:"
        translit_label = "تلفظ:"
    elif lang == "hi":
        header = f"सूरह {name_en} ({surah_number}:{ayah_number})"
        trans = trans_en
        trans_label = "अनुवाद:"
        translit_label = "लिप्यंतरण:"
    else:
        header = f"Quran {surah_number}:{ayah_number} — {name_en}"
        if name_tr:
            header += f" ({name_tr})"
        trans = trans_en
        trans_label = "Translation:"
        translit_label = "Transliteration:"

    lines = [header, "", arabic]
    if translit:
        lines.append("")
        lines.append(f"{translit_label} {translit}")
    if trans:
        lines.append("")
        lines.append(f"{trans_label} {trans}")

    return "\n".join(lines)


def format_surah_summary_answer(surah_number: int, lang: str, question: str = "") -> str:
    if question and SURAH_NAME_HINT.search(question) and not SURAH_SUMMARY_HINT.search(question):
        return format_surah_name_answer(surah_number, lang)

    with get_cursor() as cur:
        _run_query(
            cur,
            "SELECT name_en, name_en_translation, ayah_count, revelation_type FROM surahs WHERE number = ?",
            (surah_number,),
        )
        surah = cur.fetchone()
        _run_query(
            cur,
            """
            SELECT ayah_number, arabic, translation_en, translation_ur, transliteration
            FROM ayahs WHERE surah_number = ? ORDER BY ayah_number
            """,
            (surah_number,),
        )
        ayahs = cur.fetchall()

    if not surah or not ayahs:
        return "Surah not found."

    name_en, name_tr, ayah_count, rev = _row_fields(
        surah, "name_en", "name_en_translation", "ayah_count", "revelation_type"
    )
    ayah_count = int(ayah_count)

    tafsir_anchors = _tafsir_anchor_ayahs(ayah_count)
    tafsir_en, tafsir_ur = _fetch_tafsir_at_ayahs(surah_number, tafsir_anchors)
    primary_tafsir = next(iter(tafsir_en.values()), "")

    if lang == "ur":
        header = f"سورہ {name_en} ({surah_number})"
        if name_tr:
            header += f" — {name_tr}"
        header += f" · {ayah_count} آیات · {rev}"
        teaching_label = "اہم تعلیمات:"
        footer = "مکمل آیات اور تفسیر ذیل میں ذرائع میں دستیاب ہیں۔"
    elif lang == "hi":
        header = f"सूरह {name_en} ({surah_number})"
        if name_tr:
            header += f" — {name_tr}"
        header += f" · {ayah_count} आयतें · {rev}"
        teaching_label = "मुख्य शिक्षाएँ:"
        footer = "पूर्ण आयतें और तफ़सीर नीचे स्रोतों में उपलब्ध हैं।"
    else:
        header = f"Surah {name_en} ({surah_number})"
        if name_tr:
            header += f" — {name_tr}"
        header += f" · {ayah_count} ayahs · {rev}"
        teaching_label = "Main teachings:"
        footer = "Full ayah text and tafsir are available in the sources below."

    bullets = _build_surah_teaching_bullets(ayahs, lang, tafsir_en, tafsir_ur)
    if not bullets:
        bullets = [
            _row_fields(row, "translation_en")[0]
            for row in ayahs[:3]
        ]

    wants_period = bool(PERIOD_HINT.search(question)) if question else False
    lines = [header, "", teaching_label]
    for bullet in bullets:
        lines.append(f"• {bullet}")
    if wants_period:
        lines.extend(["", _period_note(rev, primary_tafsir, lang)])
    lines.extend(["", footer])
    return "\n".join(lines)
