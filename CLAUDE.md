# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

Noor Safar (نور سفر) — Islamic remembrance, learning, and live khutba translation app. Quran reader, Hadith browser, Duas, RAG chat with citations, prayer times, adhan notifications. India-first, UI in English/Urdu/Hindi. Production: https://noor-travels-chi.vercel.app (GitHub: frazakram/noor-travels).

## Commands

```bash
# Backend (FastAPI, Python 3.12 venv at backend/.venv)
cd backend && .venv/bin/uvicorn app.main:app --reload --port 8000

# Frontend (Next.js 16 — must use --webpack, not Turbopack, per dev script)
cd frontend && npm run dev          # dev:clean kills stale next + wipes .next
cd frontend && npm run build        # production build (use to typecheck)
cd frontend && npm run lint

# Backend smoke tests (needs uvicorn running on :8000)
cd backend && .venv/bin/python ingestion/run_all_tests.py

# RAG retrieval quality eval (offline, forces local SQLite, no LLM)
cd backend && .venv/bin/python ingestion/eval_chat.py

# Chat relevance eval: do answers cite the verses a correct answer must cite? (uses the configured LLM)
cd backend && .venv/bin/python ingestion/eval_relevance.py

# Unit tests
cd backend && .venv/bin/python -m unittest discover -s tests -t .
cd frontend && npm test
```

Unit tests use stdlib `unittest` and `node --test` (no extra deps). `eval_chat.py` only checks keyword presence, so a confidently wrong answer can pass it — `eval_relevance.py` is the real quality gate for chat changes.

Chat retrieval is model-first: `query_analyzer.rewrite_for_retrieval` (Groq, `GROQ_REWRITE_MODELS`) turns the question into concepts (each a group of alternative words in the translations' vocabulary; a source using any one of them covers that concept) plus phrases for vector search; `TERM_BRIDGES`/regex themes are only the offline fallback. Conversation context is decided in one place only: the rewrite's `follow_up` flag. A question is standalone unless the model says it refers back — no word-count or keyword heuristics for follow-ups (they mixed old topics into new questions); `eval_relevance.py` has conversation cases guarding this. Fix wrong retrieval in the rewrite prompt or ranking, never with per-question word lists. Hadith numbers are this dataset's sequential ids, **not** sunnah.com's standard numbering — never copy a hadith number from an outside source into curated data; look it up by text (a unit test checks curated references match their theme).

**Critical rule: never push without testing locally first.** Run the app, verify the change works, then push.

## Architecture

Monorepo deployed as **two Vercel Services** (defined in root `vercel.json`): `frontend/` (Next.js) serves `/`, `backend/` (FastAPI, entrypoint `app.main:app`) serves `/api/*`. Exception: `/api/embed` is a Next.js route (Xenova/transformers.js embeddings in the frontend service; guarded by `EMBED_SECRET` when set). Functions run in `sin1`, next to the Supabase DB (`ap-southeast-1`) — see `VERCEL_DEPLOY.md` for env vars, monitoring and backups. `frontend/lib/api.ts` prefixes requests with `NEXT_PUBLIC_API_URL` (empty in prod — same origin; `http://localhost:8000` locally via `frontend/.env.local`).

### Backend (`backend/`)

- `app/api/` — routers, one per feature: `quran`, `quran_audio`, `hadith`, `hadith_topics`, `duas`, `rag` (chat), `tts`, `khutba` (live transcription + `khutbah_match` 3-tier transcript matching), `recite` (recitation scoring — deterministic word alignment, no LLM), `salah` (prayer times), `auth`. All mounted under `/api/<name>` in `app/main.py`.
- `app/core/config.py` — pydantic-settings `Settings`, reads `backend/.env`. Provider switches live here:
  - `CHAT_PROVIDER`: `local` (template answers) / `groq` (active in prod: `openai/gpt-oss-20b`, falling back through `GROQ_FALLBACK_MODELS`) / `openai`
  - `EMBEDDING_PROVIDER`: `xenova` in prod (backend calls the Next.js `/api/embed` route: MiniLM, 384 dims = the `document_chunks.embedding` column). `local` (bge-m3, 1024 dims) and `openai` (1536) don't match the prod column.
- `app/db.py` — **dual-mode DB**: Supabase Postgres (`POSTGRES_URL`, pooled, retried) or SQLite at `backend/data/noor_safar.db` when `FORCE_SQLITE=1` or no Postgres URL is set. There is deliberately **no** runtime fallback from Postgres to SQLite: an unreachable DB raises `DatabaseUnavailable` → 503. Placeholder style differs (`%s` vs `?`) — `get_cursor()` handles it (and rewrites `ILIKE`→`LIKE` for SQLite); use `ILIKE` for text search, since Postgres `LIKE` is case-sensitive.
- `app/services/llm.py` — the only place LLM clients are built: bounded timeouts, and Groq calls walk `GROQ_CHAT_MODEL` then `GROQ_FALLBACK_MODELS`. Don't construct `OpenAI(...)` elsewhere.
- Observability: JSON logs to stdout (`app/core/logging_setup.py`); every degraded path logs an `event` (`chat_degraded`, `llm_fallback`, `semantic_degraded`, `db_unavailable`). `/api/health` is shallow; `/api/health/deep` runs a real DB query and a 1-token LLM call — point an uptime monitor at it. Client errors (web page, WebView, native crashes) go to `POST /api/telemetry/errors` (`app/api/telemetry.py`, table `client_errors`, one row per server-computed fingerprint with an `occurrences` count, no user id/IP/query string); the client side is `frontend/lib/error-reporter.ts` (sendBeacon, batched, capped, never blocks) and the APK's `CrashReports.kt` (saved to a file, sent on next launch). Read them with `ingestion/client_errors.py`.
- `app/services/` — RAG pipeline: `query_analyzer`/`query_expansion` (intent, TAFSIR_HINT, thematic clusters) → `retrieval.py` (routes verse/surah lookups to `keyword_search.py`, themes to `hybrid_retriever` keyword+pgvector semantic) → `rag_service.py` (LLM call with last-6-turn session memory, `_validate_citations` filters hallucinated refs) → `answer_validator`. Answers must always cite sources (Surah:Ayah, collection+number) — retrieval-grounded only, no free-form religious answers.
- `ingestion/` — one-off scripts run locally against prod Postgres or local SQLite: `migrate.py` (tables), `fetch_quran/hadith/khutbahs.py`, `seed_duas.py`, `embed_index.py`, `ingest_tafsir.py` (Ibn Kathir, `--resume`). Build vectors with `EMBEDDING_PROVIDER=xenova EMBED_API_URL=http://localhost:3001/api/embed embed_index.py` against a local `npm run dev` (same route code and model as prod, verified identical vectors, ~40 min instead of hours). The question library's canonical answers live in `ingestion/data/question-library-answers.json`; `library_shards.py` writes the 128 shards the site fetches (`frontend/public/data/answers/`, hash shared with `frontend/lib/library-shards.ts`). Schema lives in `migrations/` as numbered SQL files, each with a `_sqlite` twin — new migrations need both variants. Apply with `ingestion/migrate.py --apply` (tracked in `app_migrations`; never run SQL files by hand).
- Semantic vectors live in `document_chunks` (pgvector) with `source_type` ∈ quran/hadith/dua, built from **English text only** (Arabic/Urdu in the embedded text wrecked similarity) and tagged `metadata.embed_model`; search reads only rows whose tag equals `Settings.semantic_model`, and the backend refuses `/api/embed` responses from another model. Changing the model = update the route's `MODEL` + `semantic_model`, re-run `embed_index.py` (resumable, replaces rows in place), rebuild `scripts/build_quran_en_embeddings.py` for the quote identifier, and check `ingestion/eval_semantic.py` (no LLM, 34 cases). Vector search runs alongside keyword search whenever the rewrite produced phrases. Keyword retrieval (`keyword_search.py`) is the main path: IDF-weighted concept coverage across verses/hadith/tafsir, with `TERM_BRIDGES` in `query_expansion.py` mapping user vocabulary to the translation's (Yunus→Jonah, Dhuhr→Zuhr). Bump `CACHE_VERSION` in `services/cache.py` whenever answers change, or old answers keep being served from the 7-day cache.

### Frontend (`frontend/`)

- Next.js 16 App Router, React 19, Tailwind. Pages: `/` (home dashboard widgets in `components/home/`), `/quran/[surah]` (reader — `SurahClient.tsx`, a bounded window of ≤54 mounted ayahs, `lib/ayah-window.ts`), `/quran/listen` (audiobook), `/ask`, `/duas`, `/hadith`, `/khutba`, `/learn-quran` (course + quizzes), `/ibadah` (Ibadah Guide: 20 Hanafi step-by-step guides, one JSON per guide in `content/ibadah/`, statically generated; every Quran/hadith ref carries a quote that `backend/tests/test_ibadah_refs.py` checks against the corpus; anything outside the Bukhari-only corpus is a `fiqh` ref; a guide shows a "draft" notice until `status: "reviewed"` + `reviewedBy`; add new slugs to `IBADAH_SLUGS`), `/library`, `/recite` (recitation scoring), `/travel-duas`, `/hadith-of-day`, `/settings`, `/account`.
- Account sync of personal progress (`lib/progress-sync.ts`, pure merge in `lib/progress-sync-core.ts`, backend `app/api/sync.py`, table `user_sync_docs`): Quran bookmarks/last read, hadith favorites, adhkar bookmarks and today's counts, prayer log, hifz. Stores stay localStorage-first; after saving they call `notifyProgressChanged(ns)` (`lib/sync-signal.ts`) and the sync sends only changed items, debounced, in the background. Per-item last-writer-wins with tombstones; client and server merge rules must stay identical. A new synced store needs a codec in the core file, an entry in `STORES`, the namespace in `NAMESPACES` on both sides, and a `useProgressSynced` listener on pages that show it.
- `lib/i18n.ts` — all UI strings as an EN/UR/HI translations object; every user-facing string must go through it.
- `lib/native-bridge.ts` — `NoorAndroid` JS bridge for the Android WebView APK (audio playback queue, prayer/hadith alarm scheduling). Guard calls: the bridge only exists inside the APK. The Android Studio project is separate (`~/AndroidStudioProjects/noortravels`, not a git repo).
- Reminders (adhkar morning/evening, Surah Al-Kahf + Jumu'ah on Fridays, suhoor/iftar in Ramadan, Learn Quran, gratitude): definitions in `lib/reminders.ts`, the home dropdown `components/home/RemindersPanel.tsx`, scheduling in `lib/notification-schedule.ts` `applyReminders`. In the APK (1.10+) the whole list, already localized, goes to bridge `setReminders`; `Reminders.kt` arms one alarm per reminder from the prayer days `PrayerTimesRefresher` fetches (Ramadan = the API's Hijri month) and re-arms after firing, on boot, from the daily worker and when exact alarms are granted. Message texts name the offsets ("Fajr is in 45 minutes"): change both together. The web only notifies while a tab is open; APKs before 1.10 get an "update the app" note.
- Prayer-time stack: `hooks/useSalah.ts` (fetch + timezone-aware midnight refresh) + `lib/salah.ts`, `lib/salah-streak.ts`, `lib/notification-schedule.ts`/`notification-prefs.ts`.
- Audio stack: `hooks/useSurahAudio.ts` + `lib/quran-audio.ts` (web speech + native queue) + `lib/media-session.ts`.
- Native (APK) playback state is owned by the player, not the page: `PlaybackSessionStore.kt` persists `{sessionId, surah, ayahIndex, playing, active, endReason}`; the reader pulls it on load and on every app resume (`lib/playback-session.ts` `reconcileDecision`, bridge `getQuranPlaybackSession`) and only uses pushed events (`noorOnAyahIndex`/`noorOnPlaybackState`, tagged with the session id) as hints — events are lost whenever the WebView is paused or replaced. Rules learned the hard way: never `startForegroundService` from the bridge while the service runs (hand the queue to `QuranPlaybackService.instance`; Android 12+ crashes the app on a background start); keep one ExoPlayer/MediaSession per service lifetime (releasing it per queue demoted the service and Android stopped it mid-surah); never put artwork bytes on queue items (Media3 copies them per item — Al-Baqarah got the app low-memory-killed at 764 MB); the recited-word highlight lives in `lib/word-highlight.ts`, not React state (it re-rendered every ayah several times a second).
- Offline surah audio (APK 1.8+ only, `components/SurahAudioDownload.tsx`, `lib/offline-audio.ts`): the audio CDNs (notably `cdn.islamic.network`, which serves most reciters and the English translation) send no CORS headers, so the browser can't save their files and a backend proxy would push hundreds of requests per surah through Vercel. Downloads therefore happen natively (`QuranAudioStore.kt`, bridge `downloadQuranAudio`/`quranAudioStatus`/`deleteQuranAudio`), and `QuranPlaybackService` swaps any queue URL for its saved file (`playableUri`), so the JS queue never changes. The surah's `/api/quran/audio/surahs/N` response is stored in IndexedDB so the reader can still resolve clips offline. Hindi translation audio is TTS (online only). Verse text offline comes from the separate offline pack.
- `scripts/patch-onnx.js` (postinstall) stubs onnxruntime-node with onnxruntime-web so `@huggingface/transformers` runs pure-WASM on Vercel; `next.config.js` keeps it in `serverExternalPackages`. Don't "fix" these away.

### Android APK releases

The Android Studio project (`~/AndroidStudioProjects/noortravels`) is separate and not a git repo, so its changes are never part of a backend/frontend commit. **Any change under `app/src/main/java/` needs an APK rebuild before it does anything on a device.**

Whenever you change the native side, bump the version in the same pass — otherwise there is no way to tell an old APK from a new one on the phone:

1. `app/build.gradle.kts` — increment `versionCode` (integer, must always go up) and `versionName` (human string).
2. Rebuild, install, and confirm in **Settings → App version** (from `NoorJsBridge.appVersion()`, shown only inside the APK).
3. **Publish the GitHub release** — upload the new `app-release.apk` to `frazakram/noor-safar-releases` under a tag matching `versionName`. `/download` and the in-app updater both resolve `releases/latest/download/app-release.apk`, so until this happens every user still gets the previous APK.
4. **Only then** bump `frontend/public/app-version.json` to the same `versionCode`/`versionName`.

**Step 4 must come after step 3, never before.** `MainActivity.checkForAppUpdate()` prompts whenever the JSON's `versionCode` exceeds the installed one and then downloads `releases/latest`. If the JSON advertises a version that has no release yet, users are told to update, receive the *old* APK, and get prompted again on every launch — an endless update loop. Verify with:

```bash
curl -sIL "https://github.com/frazakram/noor-safar-releases/releases/latest/download/app-release.apk" \
  | grep -iE "^location" | head -1   # the tag it resolves to must match app-version.json
```

Verify native changes compile before handing them over — the JS side fails silently otherwise:
```bash
cd ~/AndroidStudioProjects/noortravels && \
  JAVA_HOME="/Applications/Android Studio.app/Contents/jbr/Contents/Home" ./gradlew :app:compileDebugKotlin
```

New bridge methods must be optional in `lib/native-bridge.ts` (`method?:`) and guarded at the call site, because users run older APKs for a long time.

### Vercel runtime gotchas (Python serverless)

- WebSockets don't work (frames dropped at edge) — khutba live uses HTTP POST `/api/khutba/live-chunk` with base64 audio in JSON.
- Binary multipart bodies get corrupted — always send audio as base64-in-JSON, never raw multipart.
- No Vercel CLI on this machine — env vars only via the Vercel dashboard, then Redeploy. See `VERCEL_DEPLOY.md` for env var list and one-time Postgres seeding steps.
- **`backend/pyproject.toml` is what Vercel installs from, not `requirements.txt`.** It carries its own `dependencies` list plus the `[tool.vercel]` block; `requirements.txt` only serves the local venv. A dependency added to just one of them installs locally, works in every local test, and is missing in production — add new packages to **both**. (`numpy` sits in `requirements.txt` alone, which is why `quran_identify` has to treat its import as optional.)
- Never import an optional/heavy dependency at module scope in a router. `app/main.py` imports every router, so one failed import 500s the entire API — `/api/health` included — instead of just the feature that needs it. Import inside the handler and return a typed error (see `khutba_pdf`).

## Environment

`backend/.env` (never commit) holds `POSTGRES_URL`, `GROQ_API_KEY`, `OPENAI_API_KEY`, `DEEPGRAM_API_KEY`, provider switches. Local dev: `FORCE_SQLITE=1`. Examples in `backend/.env.example`, `frontend/.env.example`, `.env.vercel.example`; `scripts/prepare_vercel_env.py` generates the Vercel import file.
