# Implementation plan

- Status: Accepted
- Date: 2026-09-01
- Scope: MVP (AC-01 … AC-12)
- Does not replace: ADRs, `.cursor/rules`, `target-structure.md`

This document sequences **work**. Stack, layout, ports, async jobs, chunking, CPU-first, and Edge TTS as first TTS adapter are already decided (ADR 0001–0010). Do not re-litigate them here.

Chinese → Vietnamese is the **primary demo fixture**, not a language pair to encode in domain or UI constants.

---

## 1. Summary

Thirteen milestones (roughly one PR each) take the repo from governance-only to an MVP that satisfies AC-01–AC-12.

Order: runnable API+Redis Compose → **domain ports and types with unit tests** → **async jobs (HTTP → Redis/RQ → worker)** before any NLLB/Edge SDK → full pipeline **shape** on fakes (parse → chunk → translate → narrate → TTS → FFmpeg merge → pollable status) → real NLLB (CPU distilled) and Edge TTS → **retry, resume, cache** as near-term MVP milestones (ADR 0007), not a later product phase.

Tests live **in each milestone**. Deferred: EPUB/PDF/URL, Postgres/auth/job history, Piper/XTTS/Chatterbox/ElevenLabs, cloning, multi-speaker, subtitles, video, websockets, CI.

---

## 2. Milestone sequence

```text
M1 scaffold/compose (API+Redis)
    ↓
M2 domain contracts (ports, chunker, cache key, job FSM)
    ↓
M3 job HTTP + FS storage + RQ enqueue
    ↓
M4 pipeline orchestrator (fakes) ─── independently testable
    ↓
M5 worker + DI + GET /api/capabilities + Compose worker
    ↓
M6 frontend (typed client against real API)
    ↓
M7 narration processor (real stage, still fake TTS/NLLB)
    ↓
M8 NLLB adapter (CPU distilled)
    ↓
M9 Edge TTS adapter + FFmpeg normalize
    ↓
M10 chunk retry  →  M11 checkpoint resume  →  M12 translation/TTS cache
    ↓
M13 Compose completeness + AC-09/AC-10/AC demo
```

M4 does not require Redis (application tests). M5 is what makes jobs run. M8/M9 may run in parallel after M5; M9 reuses the M4 **concat** argv helper and adds **normalize** argv. Do not start M8/M9 before M2 ports exist.

---

### M1 — Scaffold and Compose (API + Redis)

**Depends on:** none  
**Touches layers:** api, config, devops

**Adds/changes:**

- `backend/` per `docs/ai/target-structure.md`: `pyproject.toml` (Python 3.12+, FastAPI, Pydantic settings, pytest, ruff), `app/config`, `app/api` with `GET /health`, API `Dockerfile` (CPU, no CUDA, no secrets).
- Root `docker-compose.yml`: **api + redis** only; healthchecks; `.env.example` (names only).
- `storage/` remains gitignored.

**Explicitly excludes:** worker, frontend, pipeline, provider SDKs, RQ consumption.

**Acceptance check:**

- `docker compose up` brings api + redis; `GET /health` → 200.
- pytest: settings/health smoke (Redis not required for unit defaults).

**Maps to:** AC-09 (CPU image), AC-10 (partial), requirements §24/§25.

**Env (new):** `REDIS_URL`, `STORAGE_PATH`. Assumption: local bind-mount. Alternatives: S3. Recommendation: filesystem (ADR 0003).

**Image split:** resolved in **M5** — slim API `Dockerfile` (no FFmpeg/PyTorch); worker `Dockerfile.worker` (see §4 Images).

---

### M2 — Domain contracts

**Depends on:** M1  
**Touches layers:** domain

**Adds/changes:**

- Types: BCP-47 `source_language` / `target_language` (`auto` allowed for source only), `JobStatus` StrEnum with **lowercase values** (`queued`, `parsing`, `translating`, `preparing_tts`, `generating_audio`, `merging`, `completed`, `failed`) + legal transitions (one-step **forward** along that pipeline; any **non-terminal** → `FAILED`; `COMPLETED` has **no** outbound hops). `FAILED` is terminal for the **natural pipeline** (worker-boot recover and `process_job` must not run or requeue it). M11 adds **exactly one** gated hop `FAILED → QUEUED`, and **only** via `POST /api/jobs/{job_id}/retry` — not skip/reverse along the pipeline (see M11 / §4 Resume). `error_type` codes from `.cursor/rules/02-backend.mdc`, `Chunk` (stable ids, e.g. `chunk-001`), `TTSSettings`, `Voice`, `AudioArtifact`.
- Ports (no vendor imports): `TranslationProvider` / `TTSProvider` match `docs/ai/provider-development.md`. `NarrationProcessor` is a pipeline-stage port (ADR 0005): `process(text, language) -> str`. `LanguageDetector`: `detect(text) -> LanguageDetection(language_code, confidence)` (low-confidence threshold is M8 **adapter/config**, not a domain constant — §4). Reuse `backend/app/domain` — do not copy a second interface into the worker.
- Pure functions: unicode **character-budget chunker** (language-agnostic, default `max_chars=1200`), **cache-key** helper (`CACHE_OPERATIONS = {translation, tts}`; operation + text + languages + provider + model + voice + settings — any other operation is a domain error, not a new cache stage), job transition guard.
- Tests: transitions, illegal transitions, mixed-script chunking, cache miss when `target_language` or voice changes, detector not used when source is explicit.

**Explicitly excludes:** FastAPI, Redis, FFmpeg, `edge_tts`, `transformers`, HTTP schemas.

**Acceptance check:** `pytest backend/tests` (suite includes M1 health/settings plus domain). No vendor SDKs under `app/domain`.

**Maps to:** AC-06, AC-11 (ports exist), ADR 0001/0002/0004/0005/0006.

**Decided:** chunk budget 1200 Unicode chars as a domain parameter — see §4.

---

### M3 — Job HTTP, storage, enqueue

**Depends on:** M2  
**Touches layers:** api, application, infrastructure, config

**Adds/changes:**

- `POST /api/jobs` → **202** `{ job_id, status: queued }`. Multipart **or** JSON paste. Fields: `source_language`, `target_language`; optional `voice`, `speed`, `output_format` (`mp3` / `wav`). Exactly one of `text` or `file`.
- `GET /api/jobs/{job_id}` → `status` and `stage` both serialize `JobStatus` (same string in M3), `chunk_current` / `chunk_total` (zeros until worker), `error_type` / message, no stack traces. Result locator / audio URL is **M5**, not M3.
- Upload rules: `MAX_UPLOAD_BYTES` (default `52428800`, 50 MiB) for paste and file, measured in bytes. Over-limit uploads return HTTP 413 `PAYLOAD_TOO_LARGE` with the received size and the limit. `.txt` / text MIME, sanitized filename, no `../`; write `storage/jobs/{job_id}/source.txt`.
- Redis job record + RQ enqueue (`job_id` only; queue name `jobs`; func path `app.workers.process_job` — callable arrives in M5). API does **not** run translation/TTS.
- Routes call `JobService` only. Domain ports: `JobStore`, `JobQueue`, `SourceTextStorage`. Redis/RQ/FS adapters in `infrastructure/`. Wire in `config/` (M5 extends this factory for providers — do not add a second composition root in `application/`).
- Errors: envelope `{ "error_type", "message" }`; 400 validation; 404 unknown job (`INVALID_INPUT`, no new enum); 503 `STORAGE_FAILED`.
- `TestClient` tests with a fake application service.

**Explicitly excludes:** worker execution, NLLB/Edge, download until audio exists, auth.

**Acceptance check:** invalid file → `INVALID_INPUT`; create → 202 + uuid. Integration optional: POST then GET `queued`.

**Maps to:** AC-01, §4, §19, §29, §36, ADR 0003.

**API decision:** one endpoint for paste (`text`) and `file`. Unversioned paths (`/health`, `/api/jobs`) — no `/v1` prefix; FastAPI `version` is OpenAPI metadata only (see §4). Error envelope and upload conflict rule as above.  
**Auth decision:** no auth in MVP; UUID is the capability; bind localhost in Compose (see §4).  
**Decided:** dual-write `status.json` + Redis; `speed` on create; `OUTPUT_BITRATE_KBPS` / `MAX_UPLOAD_BYTES` — see §4.

**Env (new):** `OUTPUT_BITRATE_KBPS`, `MAX_UPLOAD_BYTES`.

---

### M4 — Pipeline orchestrator with fakes

**Depends on:** M2  
**Touches layers:** application, infrastructure, tests

**Adds/changes:**

- Application pipeline, **one stage module at a time**: parse → chunk → translate → narrate → TTS → normalize → merge.
- Orchestrator updates `JobStatus`, `chunk_current`, and `chunk_total` through an injected `JobStore` (in-memory/fake in tests). M5 worker: load job → call this orchestrator → persist Redis/FS. No pipeline stage loops in `app.workers`.
- Fakes for translation, TTS, narration, language detection. TTS writes tiny fixture bytes under `storage/jobs/{id}/audio/`.
- `AudioProcessor` is a **domain port** implemented in `infrastructure/` (FFmpeg argv helper + test fake). Not a vendor adapter under `providers/`. No `if provider == "ffmpeg"` in domain/application/routes.
- FFmpeg helper: **argv list only** (`subprocess` argument list; never `shell=True`). M4 ships **concat argv** plus a **fake/pass-through normalize** on `AudioProcessor`. Unit tests use the fake concatenator; they do not require real normalize argv. Resolve the binary **host PATH first**, then the project copy `backend/bin/ffmpeg`. Compose installs ffmpeg via apt **only in `Dockerfile.worker`** (M5); the slim API image does **not** ship FFmpeg. `@pytest.mark.integration` runs concat when either host PATH or `backend/bin/ffmpeg` exists. Real codec/rate/channel normalize argv is **M9**.
- Checkpoint: one file `storage/jobs/{id}/checkpoint.json` — JSON list of `{chunk_id, stage, artifact_path}` with `stage` ∈ `{translated, narrated, tts, normalized}`. Do **not** use `JobStatus` values as checkpoint stages. `status.json` remains the job FSM (M3). Idempotent skip if the matching record exists **and** the artifact file is non-empty. Do not split into per-chunk JSON files in MVP.
- No Python ffmpeg binding (`ffmpeg-python` or similar). Compose FFmpeg binary lands in the **worker** image (M5), not the API image.
- Fake translator threads `target_language` into output so tests prove no hard-coded pair.

**Explicitly excludes:** RQ worker process, real NLLB/Edge, retry backoff, content-addressed cache, frontend, real FFmpeg normalize/encode flags.

**Acceptance check:** pytest on a 3-sentence fixture through fakes; output file exists; `chunk_total >= 1`; domain still vendor-free.

**Maps to:** pipeline shape for AC-02/03/05/12; ADR 0004/0005. Checkpoint contract and FFmpeg split: §4.

---

### M5 — Worker, DI, capabilities, Compose worker

**Depends on:** M3, M4  
**Touches layers:** workers, config (composition root), api, devops

**Adds/changes:**

- RQ worker: load job, call the M4 orchestrator, persist Redis + FS. **Bounded concurrency default 1** = one RQ worker process in Compose; `WORKER_CONCURRENCY` is reserved for later scaling (replicas/processes), not multi-job in one process in M5. No pipeline stage loops in `app.workers`. `WORKER_CONCURRENCY>1` is **experimental** (no child restart, fixed 5s shutdown join); prefer `docker compose up --scale worker=N`. Duplicate runs are prevented by a deterministic RQ id (`process-{job_id}`) plus a per-job `flock` on `jobs/{id}/.lock`, which needs a single host and a local filesystem. Crash recovery is capped by `MAX_RECOVERY_ATTEMPTS` (separate from `RETRY_MAX_ATTEMPTS`); `QUEUED` jobs are re-enqueued without counting.
- Composition root in `config/` only: default `TRANSLATION_PROVIDER=fake`, `TTS_PROVIDER=fake`. Name → adapter **only** in config/registry, never in domain/application/routes. Do not add a second composition root under `application/`.
- When `TTS_PROVIDER=fake`, the composition root wires **`FakeAudioProcessor`** (pass-through normalize/merge). Having FFmpeg in the worker **image** does not mean the pipeline uses FFmpeg yet — real FFmpeg `AudioProcessor` arrives in **M9** with non-fake TTS. Not an `AUDIO_PROVIDER` switch in application.
- `GET /api/capabilities`: response `{ "languages": [...], "voices": [ { "id", "language", "label" } ] }`. Languages = translation `supported_languages()` ∩ languages with ≥1 TTS voice. Query `language` is **optional**: omit → voices for all intersection languages; present → filter. No Edge `*Neural` IDs in api/application.
- Two Compose images: slim API (`Dockerfile`, no PyTorch/FFmpeg); worker (`Dockerfile.worker`, FFmpeg binary now; torch/Edge later). Shared `storage` volume.
- Download when `COMPLETED`: `GET /api/jobs/{job_id}/audio`. `GET /api/jobs/{job_id}` includes `audio_url` (`"/api/jobs/{job_id}/audio"` when `COMPLETED`, else `null`).

**Explicitly excludes:** NLLB weights, Edge network calls, frontend.

**Acceptance check:** Compose api + redis + worker; POST short job using fake capabilities; poll `COMPLETED`; download fixture audio. Capabilities must not hard-code Edge voice IDs in api/application.

**Maps to:** AC-10 (worker), §17–20, AC-11 (factory). Decisions: §4 Images, Compose defaults, Capabilities, Audio download.

**Env (new):** `TRANSLATION_PROVIDER`, `TTS_PROVIDER`, `WORKER_CONCURRENCY`.

---

### M6 — Frontend job UI

**Depends on:** M5  
**Touches layers:** frontend, devops  
**Status:** Implemented. Do not re-scaffold `frontend/`.

**Adds/changes:**

- Vite + React + TypeScript **strict**; typed client; `idle | loading | success | error`.
- Upload or paste; source (incl. Auto); target; voice from capabilities filtered by target; speed; output format; Generate only.
- Poll job status; stage + chunk counts; user-facing `error_type`; player on completion.
- Frontend Dockerfile; `frontend/nginx.conf`; Compose frontend on `127.0.0.1:8080`.
- Empty `VITE_API_BASE_URL` (relative `fetch`); Vite `server.proxy` and nginx proxy `/api` and `/health` to the API. **No FastAPI CORS** in MVP.
- Tests with mocked `fetch` + capability fixtures — not a hard-coded language/voice table.

**Explicitly excludes:** pipeline logic in the client, Next.js, auth, full job history (sessionStorage of last `job_id` is OK), Cancel control / `CANCELLED`. Retry is M11 **HTTP-only** (`POST /api/jobs/{id}/retry`); this SPA has no Retry button.

**Acceptance check:** paste text, pick languages from API, queued → completed, play audio. `tsc --noEmit` clean.

**Maps to:** §17–18, AC-01/02/04/05 (UI), AC-10. Decisions: §4 UI defaults, `auto` source (M6 UI; M8 detector), Frontend origin.

**Env:** `VITE_API_BASE_URL` empty (same-origin); `VITE_DEFAULT_SOURCE_LANGUAGE=auto`; optional `VITE_DEFAULT_TARGET_LANGUAGE` for UI preselect only if present in capabilities — never a TypeScript constant list. Requirements/ADR `DEFAULT_*` map to frontend `VITE_DEFAULT_*`. Frontend `VITE_*` are image **build args**; rebuild Compose after changing them.

---

### M7 — Narration processor

**Depends on:** M4 (wired); M5 so Compose still runs  
**Touches layers:** application (domain-pure helpers OK), **config** (composition-root swap only)  
**Status:** Implemented. Do not re-scaffold the processor.

**Adds/changes:**

- Implement the existing domain `NarrationProcessor` port (`process(text, language) -> str` in `backend/app/domain/ports.py`). Do not define a second protocol.
- Real narration: punctuation, pauses, dialogue, symbols, quotes — **without changing meaning** (ADR 0005). Conservative; fixtures in multiple scripts, not zh/vi-only. Transform catalog: §4 Narration transforms (M7).
- Replace fake/passthrough narrator in DI: `backend/app/config/factory.py` must inject `ConservativeNarrationProcessor` (via `build_narration_processor()` into `build_orchestrator`). **A processor file alone is not done** while `build_orchestrator` still passes `PassthroughNarrationProcessor()`.
- Tests: no dropped clauses; TTS input ≠ raw translation; factory/orchestrator wiring asserts the conservative class.

**Explicitly excludes:** vendor SSML, emotion models, LLM rewrite; number/abbreviation word expansion; locale branching on `language`.

**Acceptance check:** pytest pairs; pipeline asserts narration changed structure (breaks/pauses), not vendor TTS quality. Audit **done** only if `config/factory.py` `build_narration_processor` / `build_orchestrator` returns `ConservativeNarrationProcessor` — not merely that `conservative_narration.py` exists.

**Maps to:** AC-12, §8. Requirements §8 is a **rhythm** requirement, not a paraphrase spec; do not add story words. The Vietnamese rewrite example is illustration only.

---

### M8 — NLLB translation adapter

**Depends on:** M2, M5  
**Touches layers:** providers, config, devops (worker image)  
**Status:** Implemented. Do not re-scaffold the NLLB adapter or `language_detection/`.

**Adds/changes:**

- `backend/app/providers/translation/` NLLB adapter (`NllbTranslationProvider`): map **BCP-47 → FLORES-200** inside the adapter only. `translate()` must **reject** `source_language=auto` with `UNSUPPORTED_LANGUAGE`. The NLLB adapter **must not** import, construct, or call `LanguageDetector` — detection is not nested inside translation.
- `source_language=auto` is resolved to BCP-47 in parse / `resolve_source_language` **before** `translate()`. Composition root (`backend/app/config/factory.py` `build_orchestrator` / `build_language_detector`) injects `CpuLanguageDetector` into the **orchestrator**. Do not pass the detector into the NLLB constructor.
- CPU `LanguageDetector` adapter at `backend/app/providers/language_detection/` (not under `translation/` or `tts/`). Low confidence / unmapped ISO → `INVALID_INPUT` telling the user to set `source_language`; **do not** assume Chinese. Threshold is adapter/config (`LANGUAGE_DETECT_MIN_CONFIDENCE`), not a domain constant. `DetectorFactory.seed` is fixed in the adapter.
- `NLLB_MODEL_ID` env (not a domain constant). Default: `facebook/nllb-200-distilled-600M` (§4). Worker image **installs** CPU torch + optional extra `.[nllb]` (`transformers`, `sentencepiece`); **API image does not** (`pip install .` only — no torch / transformers).
- Token overflow: if tokenized length exceeds the model max, raise `TRANSLATION_FAILED`. Tokenizer `truncation=False`. No silent truncation; no suffix-split in M8.
- `TRANSLATION_PROVIDER=nllb` via env/profile; default Compose stays `fake` for fast boot.
- Unit tests mock the model wrapper; optional `@pytest.mark.integration`.
- `UNSUPPORTED_LANGUAGE` for unmapped BCP-47 / unsupported pairs.

**Explicitly excludes:** LibreTranslate/OpenAI/Gemini, GPU, 3.3B as default.

**Acceptance check:** mapping + unsupported-pair unit tests. Manual: `zh-CN` → `vi-VN` **and** a second pair the distilled model supports, to prove no hard-coded pair.

**Maps to:** AC-02, AC-09, §7, ADR 0009. Decisions: §4 NLLB model, `auto` source (M8).

**Env:** `NLLB_MODEL_ID` default `facebook/nllb-200-distilled-600M` (§4). `LANGUAGE_DETECT_MIN_CONFIDENCE` default `0.5` — not a domain constant.

---

### M9 — Edge TTS adapter + FFmpeg normalize

**Depends on:** M4 FFmpeg helper, M5 DI, M7  
**Touches layers:** providers, infrastructure, config  
**Status:** Implemented. Do not re-scaffold the Edge TTS adapter or FFmpeg normalize argv.

**Adds/changes:**

- `EdgeTTSProvider`: `voices_for(language)`, `synthesize` with `TTSSettings` (**speed only**). Do not add pitch/volume to `TTSSettings` or `POST /api/jobs` in MVP (public API lock, §4 Bitrate / speed; cache identity, ADR 0006). Voice IDs stay in adapter/config.
- Normalize Edge output with FFmpeg **before** merge: implement real FFmpeg normalize argv (codec/rate/channels); reuse the M4 concat helper. The M4 normalize **stage** stays; only the argv/encoder is filled in here. Composition root switches from `FakeAudioProcessor` (M5 fake TTS) to the real FFmpeg `AudioProcessor` when TTS is non-fake.
- `TTS_PROVIDER=edge`; capabilities list real voices for `target_language`.
- Slim API may `pip install ".[edge]"` so `GET /api/capabilities` can list voices: `edge-tts` is a lightweight network SDK (no model weights, no FFmpeg), which is not a precedent for installing compute-heavy provider SDKs (NLLB/torch, local TTS models) on the API image.
- Unit tests with mocked Edge client; voice/language mismatch → typed error. Optional live integration marker.

**Explicitly excludes:** Piper/XTTS/ElevenLabs, cloning, a global `vi-VN-*` in domain, pitch/volume on `TTSSettings` or the job API. Per-language default = first listed voice or env map.

**Acceptance check:** `target_language=vi-VN` → playable MP3 (AC example). Another target → different voice list. Domain, application, and API routes still do not import `edge_tts` (lazy import only in `providers/tts/` + composition root).

**Maps to:** AC-03, AC-04, AC-05, AC-11, §9–12, ADR 0008.

**Env:** `TTS_PROVIDER`; optional `TTS_DEFAULT_VOICE_BY_LANGUAGE` (`bcp47=voiceId` comma pairs). If unset, first `voices_for(target_language)`. Normalize: 44100 Hz mono; MP3 `libmp3lame` at `OUTPUT_BITRATE_KBPS`; WAV `pcm_s16le`.

---

### M10 — Chunk retry

**Depends on:** M4/M5  
**Touches layers:** application, domain, config  
**Status:** Implemented. Do not re-scaffold retry policy or `with_chunk_retry`.

**Adds/changes:**

- Bounded per-chunk retry (count + backoff from config). Retry only failures.
- Locked policy (§4): `RETRY_MAX_ATTEMPTS=3` is 3 **total** attempts; `RETRY_BACKOFF_SECONDS=1` exponential 1s then 2s; translation and TTS only; no `tenacity`; no new HTTP. Compose wires `RETRY_*` on the worker (and API) **service** — not a retry loop in `app.workers`.
- Fake that fails `chunk-003` then succeeds; assert 001/002/004 not re-synthesized.
- Exhaust → job `FAILED`; completed artifacts kept. Map flakes to `TRANSLATION_FAILED` / `TTS_FAILED` / `PROVIDER_RATE_LIMIT` / `TIMEOUT`.

**Explicitly excludes:** “regenerate entire job” as the only recovery path.

**Acceptance check:** pytest fail-chunk-3. Logs: `job_id`, `chunk_id`, `retry_count` — no full story, no secrets.

**Maps to:** AC-07, §21, ADR 0007.

**Env:** `RETRY_MAX_ATTEMPTS`, `RETRY_BACKOFF_SECONDS` (§4).

---

### M11 — Checkpoint resume

**Depends on:** M10  
**Touches layers:** api, application, domain, workers, infrastructure  
**Status:** Implemented. Do not re-scaffold resume, HTTP retry, or worker-boot recover. Deferred (does not block M12): `JobService` still constructs `FilesystemJobStorage` for recover/retry instead of a disk-authoritative port method.

**Adds/changes:**

Two **separate** mechanisms. Do not collapse them into “worker loads checkpoint.json”, and do not invent reverse FSM edges.

1. **Worker process boot — queue recover from `status.json`.** Entry: `python -m app.workers` (Compose worker `command` and `Dockerfile.worker` `CMD`; not raw `rq worker`). On process start, an **application** use-case (`JobService.recover_in_progress`) lists job ids via `JobStore.list_ids()`: UUID-only directories under `storage/jobs/` that contain `status.json`. Filesystem is the recover source of truth; Redis is the GET cache (M3 dual-write) — do not recover by listing Redis keys. For each job whose status is **non-terminal** (`queued` … `merging`), enqueue that **same** `job_id`. Then start RQ. Do **not** auto-enqueue `completed` or `failed`. `app.workers` does **not** read `checkpoint.json` and does **not** loop pipeline stages.

2. **Orchestrator resume — skip artifacts via `checkpoint.json`.** When `process_job` runs a **non-terminal** job, `PipelineOrchestrator.run` loads `storage/jobs/{id}/checkpoint.json` (M4 contract, §4). Skip a chunk-stage iff the matching record exists **and** the artifact file is non-empty. Continue at the first incomplete/failed chunk-stage. Re-parse/re-chunk from stored `source.txt` (stable `chunk-00N` ids). Merge is **not** a checkpoint stage — always re-merge. Do not invent a second checkpoint layout or reuse `JobStatus` as per-chunk `stage`. `process_job` **no-ops** `COMPLETED` and `FAILED` (it does not call into resume skip for those).

Checkpoint FS I/O (`checkpoint.json` read/write, path confinement, atomic replace) lives in `infrastructure/checkpoint_fs.py`. The skip rule stays in `application/pipeline/checkpoint.py`.

**FSM — `FAILED` is still terminal except one gated hop:**

- Forward pipeline unchanged. Any non-terminal → `FAILED`. Skip and reverse along the pipeline stay **illegal** (`GENERATING_AUDIO → PARSING` is never a transition).
- `COMPLETED`: no outbound hops. Worker boot and `process_job` skip it.
- `FAILED`: terminal for the **natural pipeline** and for **boot recover** (a crashed-to-`FAILED` job must **not** start again just because the worker process restarted). The **only** legal hop out of `FAILED` is `FAILED → QUEUED`, and **only** when `JobService.retry` handles `POST /api/jobs/{job_id}/retry`. The orchestrator **never** performs `FAILED → QUEUED`. `FAILED → PARSING`, `FAILED → FAILED`, and any other outbound hop stay illegal.
- Orchestrator `_advance(target)` is a **no-op** if `job.status` is already **at or past** `target` on the forward pipeline. That preserves status (e.g. stay `generating_audio`) so checkpoint skip can run; it is **not** a reverse transition and must not bypass `assert_legal_transition` for hops that are not at-or-past.

**HTTP retry (shipped, not optional):** `POST /api/jobs/{job_id}/retry` — `FAILED` only; same `job_id`; keep `source.txt` + `checkpoint.json` + chunk artifacts; clear `error_type` / `message`; languages/voice/speed unchanged. Success: **202** `{ job_id, status: queued }`. Missing: **404** `INVALID_INPUT` `"job not found"`. `COMPLETED` or in-progress: **409** `INVALID_INPUT` `"job cannot be retried"`.

**SPA:** M11 does **not** add a Retry (or Cancel) control. Retry is API-only (`curl` / operator) **through MVP**. A UI Retry button, if ever, is **post-MVP / Phase 2** — it is **not** Cancel and must not invent `CANCELLED`.

**Tests:** stop after chunk 2 of 5; re-invoke; fakes show 1–2 not regenerated. `process_job` no-op on `COMPLETED`/`FAILED`. Recover enqueues non-terminal ids only.

**Explicitly excludes:** distributed locks beyond one worker per job; `CANCELLED`; auto-requeue of `FAILED` on boot; frontend Retry button; M12 cache.

**Acceptance check:** pytest resume (chunk 2 of 5). Manual: stop Compose worker **mid-job** (application status still non-terminal), start again, job finishes without redoing early chunks. A job already `FAILED` does **not** finish on worker restart; it requires `POST /api/jobs/{id}/retry` (same id), after which the orchestrator skips valid checkpoints.

**Maps to:** AC-08, §31, ADR 0007.

---

### M12 — Translation and TTS cache

**Depends on:** M2 `build_cache_key` / `CACHE_OPERATIONS`; **M11** checkpoint skip (same job). Prefer after M9 so keys include real provider/model/voice. Unit tests against fakes may exist after M4; do **not** ship cache without the orchestrator order checkpoint → cache → provider.  
**Touches layers:** application, infrastructure  
**Status:** Implemented. Do not re-scaffold the artifact cache or a second key helper. Reuse `build_cache_key` and `CACHE_OPERATIONS = {translation, tts}`. Details locked in §4 Cache.

**Adds/changes:**

Two **separate** mechanisms. Do not collapse them into “cache is resume” or “checkpoint is the content-addressed store.”

1. **Same-job skip — `checkpoint.json` (M4/M11).** Unchanged. If the matching record exists **and** the artifact is non-empty, skip **cache lookup and** the provider for that chunk-stage.
2. **Cross-job reuse — filesystem content-addressed blobs.** Canonical files live under gitignored `storage/cache/{operation}/{sha256}` (`operation` ∈ `CACHE_OPERATIONS`). Redis DualWrite stays the job-status GET cache (M3); **do not** store translation text or TTS bytes in Redis.

- Reuse M2 `build_cache_key` (full ADR 0006 material). `CACHE_OPERATIONS = {translation, tts}` — adding `narration` (or normalize/merge) is out of scope, not an extension of the helper.
- On cache **hit:** `shutil.copyfile` the blob into `storage/jobs/{id}/` (the job’s own `chunks/` or `audio/` path), then `checkpoints.record` as if the stage just completed. **No hardlink** (`os.link` / `os.symlink`): the job copy must stay independent of the cache blob.
- On cache **miss:** call the provider (with M10 retry for translation/TTS), write the workspace artifact, record the checkpoint, **then** `copyfile` into `storage/cache/`.
- Policy (lookup/put, key material, hit vs miss) lives in `application/`. Path confinement and atomic replace live in `infrastructure/` (same split as checkpoint FS I/O). Routes, `app.workers`, and `providers/` do not own cache I/O.
- Tests: different `target_language` → miss; identical inputs → hit (second **job_id** does not recall translation/TTS fakes); speed change → TTS miss (translation may still hit); valid same-job checkpoint for `translated`/`tts` → **no** cache get and **no** provider call.

**Explicitly excludes:** Redis for MP3/text blobs; multi-user cache ACL; hardlink/symlink into the job tree; caching narration, normalize, or merge; merging checkpoint into cache (or the reverse); a second cache-key helper; `CACHE_PATH` env (root is `{STORAGE_PATH}/cache`).

**Acceptance check:** pytest hit/miss; second identical job does not recall fakes/providers; checkpoint-complete chunk-stages do not cache-get or call the provider.

**Maps to:** §22, ADR 0006, §4 Cache.

May be implemented against fakes after M4, but shipping it after M9 is the useful default — and only with M11 skip order.

---

### M13 — Compose completeness and MVP acceptance

**Depends on:** M6, M9, M11 (M12 strongly recommended before calling MVP done)  
**Touches layers:** devops, infrastructure (entrypoint), tests (frontend tests only: assert no Retry; no product UI or new API routes)  
**Status:** Implemented. Do not re-scaffold Compose, Dockerfiles, or demo fixtures. SPA Retry stays operator-only (`curl`); Cursor stop hooks stay disabled. Fixture paths: `backend/tests/fixtures/sample-zh-CN.txt` and `sample-en-US.txt` — user still selects languages in the UI.

**Adds/changes:**

- Documented `docker compose up`: frontend + api + worker + redis; FFmpeg in worker; **no GPU**. Default `TRANSLATION_PROVIDER=fake` / `TTS_PROVIDER=fake`; nllb/edge via `.env` then `docker compose up --build`.
- Complete `.env.example`, including `RQ_JOB_TIMEOUT_SECONDS` (default 1800; api + worker).
- RQ `on_failure` / worker exception handler → `JobService.mark_failed` so a timeout-killed job becomes `failed` (`TIMEOUT`) instead of hanging non-terminal.
- Healthchecks: API `GET /health`; worker Python Redis `ping` via `REDIS_URL` (no worker HTTP `/health`); frontend `/health`; redis `redis-cli ping`. See `docker-compose.yml`.
- Non-root: API and worker `ENTRYPOINT` is `python -m app.infrastructure.storage_entrypoint` — `lchown` `STORAGE_PATH` (no symlink follow), drop to uid 1000 (`app`), then exec CMD (`storage_entrypoint.py`).
- Fixtures: `backend/tests/fixtures/sample-zh-CN.txt` — operator selects `zh-CN` / `vi-VN` in the UI. Second pair: `backend/tests/fixtures/sample-en-US.txt`; operator selects `en-US` → `vi-VN` from capabilities. Not domain/UI constants.
- Cursor stop hooks stay disabled. Later enablement is `docs/ai/hooks.md`, not this milestone.

**Explicitly excludes:** k8s, CDN, TLS, CI matrix, committing model weights, SPA Retry/Cancel, `CANCELLED`, enabling stop hooks.

**Acceptance check:** §3 table; `docker compose up` from a clean clone with env file.

**Maps to:** AC-09, AC-10, §37 Phase 1, §41.

---

## 3. AC coverage map

| AC | Meaning | Milestone(s) | Deferred? |
| --- | --- | --- | --- |
| AC-01 | Upload `.txt` is readable (Chinese as example) | M3, M6 | No — fixture, not domain rule |
| AC-02 | Translate `source_language` → `target_language` | M2, M4, M8, M6 | No |
| AC-03 | TTS of target-language text (Vietnamese as example) | M4, M9 | No — `synthesize(language=target)` |
| AC-04 | Voice compatible with target (Vietnamese as example) | M5, M6, M9 | No — no universal vi voice in domain |
| AC-05 | Playable MP3 | M4, M9, M6 | No |
| AC-06 | Language-agnostic chunking | M2; scale in M8/M9 | No |
| AC-07 | One chunk fail does not destroy the job | M10 | No (MVP per ADR 0007) |
| AC-08 | Resume | M4 checkpoints + M11 | No |
| AC-09 | No GPU | M1, M5, M8, M13 | No |
| AC-10 | `docker compose up` | M1, M5, M6, M13 | No |
| AC-11 | Replace Edge TTS without rewriting business logic | M2, M5, M9 (FakeTTS + EdgeTTS) | No Piper required to prove this |
| AC-12 | Narration rhythm, not raw translation | M7 | No — tested transforms, not YouTube match |

Not in AC scope: §32 quality dashboard, §33 YouTube analysis, Phase 2–4 features.

**MVP done:** M13 checklist green — Compose on CPU; paste/upload; languages/voices from capabilities; playable MP3; language-agnostic chunks; retry + resume; Edge replaceable at adapter/factory; narration is a separate tested stage.

---

## 4. Open decisions

Resolve with Assumption / Impact / Alternatives / Recommendation before or during the named milestone. Do not silently invent product behavior. Items marked **decided** are locked; do not re-open them.

### Chunk budget (M2) — decided

- **Decided (M2):** Domain chunker default `max_chars=1200` Unicode characters. Pack paragraphs then sentences; oversize units hard-split by character with ids `chunk-00N` (no suffix in domain). Not an env/`Settings` field in M2 (domain config ≠ application config).
- Adapter may further split with suffix ids (`chunk-003.2`) only if needed — then a short ADR.

### API URL version (M1, M3) — decided

- **Decided:** Unversioned paths as already specified: `GET /health`, `POST /api/jobs`, `GET /api/jobs/{job_id}`, `GET /api/jobs/{job_id}/audio`, `POST /api/jobs/{job_id}/retry`, `GET /api/capabilities`. No `/api/v1` (or other version segment). FastAPI app `version` (e.g. `0.1.0`) is OpenAPI metadata only, not a URL prefix.
- Revisit when there is a second public consumer or a breaking API; do not add `/v1` in MVP.

### Capabilities (M5) — decided

- **Decided (M5):** `GET /api/capabilities` returns `{ "languages": [...], "voices": [ { "id", "language", "label" } ] }`. Languages = translation ∩ TTS (≥1 voice). Query `language` is optional (omit = all intersection voices; present = filter). Fixtures for fake providers live only under `providers/`, never as domain/UI constants.

### Audio download / result locator (M5) — decided

- **Decided (M5):** `GET /api/jobs/{job_id}/audio` serves the artifact when `COMPLETED`. Status JSON includes `audio_url`: `"/api/jobs/{job_id}/audio"` when `COMPLETED`, else `null` (relative path, not an absolute URL).

### NLLB model (M8) — decided

- **Decided (M8):** Default `NLLB_MODEL_ID=facebook/nllb-200-distilled-600M`. Never 3.3B in default Compose (ADR 0009). First run downloads into a worker volume (`HF_HOME`), not the API image. 1.3B / cloud translators remain later adapters, not the MVP default.

### `auto` source (M6, M8) — decided

- **Decided (M6):** UI always offers Auto first on source and POSTs `source_language=auto`. No low-confidence dialog in the SPA. Do not assume Chinese.
- **Decided (M8):** CPU `LanguageDetector` adapter at `backend/app/providers/language_detection/` (e.g. langdetect). Composition root injects it into the orchestrator (`build_language_detector` → `build_orchestrator`). The NLLB adapter **never** calls `LanguageDetector`. Parse resolves `auto` → BCP-47 **before** `translate()`. NLLB maps BCP-47 → FLORES only; `translate(..., source_language="auto")` → `UNSUPPORTED_LANGUAGE`. Low confidence or unmapped ISO → user-facing `INVALID_INPUT` to set `source_language` (not frontend logic). No “assume zh”. Env `LANGUAGE_DETECT_MIN_CONFIDENCE` default `0.5` (adapter/config, not a domain constant). Over-token NLLB input → `TRANSLATION_FAILED`; no silent truncation.

### Job metadata (M3) — decided

- **Decided (M3):** Dual-write; `storage/jobs/{id}/status.json` is resume source of truth; Redis is the GET cache (extends ADR 0003). Redis flush alone must not make resume impossible.

### Checkpoint on-disk contract (M4) — decided

- **Decided (M4):** One file `storage/jobs/{id}/checkpoint.json`. JSON list of `{chunk_id, stage, artifact_path}` with `stage` ∈ `{translated, narrated, tts, normalized}`. Skip when the matching record exists **and** the artifact file is non-empty. Do not use `JobStatus` values here. `status.json` stays the job FSM. No per-chunk checkpoint files in MVP.

### FFmpeg concat vs normalize (M4, M9) — decided

- **Decided (M4/M9):** M4 ships **concat argv** plus a **fake/pass-through normalize** on `AudioProcessor`. Unit tests do not require real normalize argv. M9 implements real FFmpeg normalize argv (codec/rate/channels) before merge and reuses the M4 concat helper. The normalize **pipeline stage** exists in M4 (fake). Resolve ffmpeg **host PATH first**, else `backend/bin/ffmpeg`. Compose installs the ffmpeg **binary** (apt) in **`Dockerfile.worker` only** (M5); slim API image has no FFmpeg. No Python ffmpeg binding.

### AudioProcessor layer (M4, M5, M9) — decided

- **Decided (M4):** `AudioProcessor` is a domain port implemented in `infrastructure/` (FFmpeg argv + test fake). Not a vendor adapter under `providers/`. Application never switches on `ffmpeg` as a provider name.
- **Decided (M5):** When `TTS_PROVIDER=fake`, composition root selects `FakeAudioProcessor` (pass-through). Worker image may still contain the ffmpeg binary for readiness; the pipeline does not use it until M9.
- **Decided (M9):** Real FFmpeg `AudioProcessor` with non-fake TTS (Edge).

### Pipeline FSM owner (M4, M5) — decided

- **Decided (M4/M5):** The M4 orchestrator advances `JobStatus` / `chunk_current` / `chunk_total` via injected ports. M5 worker loads the job, calls the orchestrator, and persists Redis/FS. No pipeline loops in `app.workers`. M11 boot recover (`JobStore.list_ids` + enqueue non-terminal) is an application use-case invoked from worker `__main__` **before** RQ listen — still not a pipeline loop, and still not checkpoint I/O, in `app.workers`.

### RQ worker timeout (M13 hotfix) — decided

- **Assumption:** RQ `JobTimeoutException` aborts `process_job` without `PipelineOrchestrator._fail`, so `status.json` stayed non-terminal and GET polling never showed an error (live: RQ default 180s while still `translating`). Soft timeout hooks do **not** cover OOM / `SIGKILL` / work-horse hard kill; a killed work-horse is re-enqueued by `handle_work_horse_killed`; a killed worker is re-enqueued by the next boot.
- **Impact:** Soft timeout → operator-visible `failed` + `error_type=TIMEOUT`; uncaught worker exceptions → `WORKER_FAILED` (not `STORAGE_FAILED`); `POST /api/jobs/{id}/retry` works; boot recover does not re-enqueue a job that `mark_failed` persisted. DualWrite GET is disk-authoritative when `status.json` exists (Redis is write-through); a stale terminal Redis `failed` cannot hide a filesystem `queued` after retry.
- **Alternatives:** New milestone; rely on boot recover to silently retry; hard-code timeout only (no env); Redis-first GET for in-progress polls only.
- **Recommendation (implemented):** `JobService.mark_failed` from RQ `on_failure` plus worker `exception_handlers`. `RQ_JOB_TIMEOUT_SECONDS` (default 1800) on api and worker — hardware-dependent, not a domain constant. DualWrite `save` invalidates the GET cache if the cache write fails after filesystem write. No new milestone.

### Resume (M11) — decided

- **Decided (M11) — two mechanisms, do not merge:** (1) **Boot / queue recover** reads filesystem `status.json` via `JobStore.list_ids()` (UUID directories that contain `status.json`; Redis is not the recover source) and enqueues **non-terminal** jobs (`queued` … `merging`), then starts RQ. Command: `python -m app.workers`. Do **not** enqueue `failed` or `completed` on boot. Workers do **not** parse `checkpoint.json`. (2) **Orchestrator / artifact skip** loads `checkpoint.json` (M4) when running a non-terminal job and skips a chunk-stage iff the matching record exists **and** the artifact is non-empty. Merge always re-runs. `process_job` no-ops `COMPLETED` and `FAILED`.
- **Decided (M11) — HTTP retry shipped:** `POST /api/jobs/{job_id}/retry` for **`FAILED` only**; same id; reuse `source.txt` + checkpoints + chunk artifacts; clear `error_type` / `message`; 202 `{ job_id, status: queued }`; 404 unknown; 409 if status is not `FAILED`. No SPA Retry (or Cancel) control in M11 **or M13**. A UI Retry, if ever, is post-MVP / Phase 2.
- **Decided (M11) — FSM:** `FAILED` remains terminal for the natural pipeline and for boot recover. The **only** outbound hop is `FAILED → QUEUED`, and **only** through that retry endpoint / `JobService.retry`. The orchestrator never issues that hop. Skip/reverse along the forward pipeline stay illegal. `_advance(target)` is a no-op when status is already at or past `target`; that is not a reverse edge. Do not add `RESUMING`.
- **Decided (M11) — layers:** Checkpoint JSON I/O in `infrastructure/checkpoint_fs.py`; skip policy in `application/pipeline/checkpoint.py`. `JobStore.list_ids()` is the domain port for recover listing (FS implementation).

### Cache (M12) — decided

- **Decided (M12) — two mechanisms, do not merge:** (1) **Checkpoint** = skip **inside the same** `job_id` via `storage/jobs/{id}/checkpoint.json` (M4/M11). (2) **Cache** = **cross-job** content-addressed blobs under gitignored **`storage/cache/`**. A cache hit is not a substitute for `checkpoint.json`; a checkpoint hit is not a cache lookup.
- **Decided (M12) — filesystem only, copyfile only:** Canonical blobs are `{STORAGE_PATH}/cache/{operation}/{sha256}` with `operation` ∈ `CACHE_OPERATIONS`. On hit, copy into `storage/jobs/{id}/` with **`shutil.copyfile`**. Do **not** `os.link` / hardlink / symlink. Redis remains queue + DualWrite GET `status.json` (M3); **never** a translation/TTS artifact store.
- **Decided (M12) — translation and TTS only:** Reuse M2 `build_cache_key` and **`CACHE_OPERATIONS = {translation, tts}`**. Any other operation is a domain error, not a new cache stage. Do **not** cache narration, normalize, or merge (merge is also not a checkpoint stage).
- **Decided (M12) — orchestrator order:** For each translation or TTS chunk-stage: if checkpoint is complete (record **and** nonempty artifact) → skip cache get **and** skip provider. Else cache lookup; hit → `copyfile` into the job path → `checkpoints.record`. Miss → provider (M10 retry on those stages) → write workspace artifact → checkpoint → cache put (`copyfile` into `storage/cache/`). Cache put failure after a successful workspace+checkpoint write is logged, not a job failure.
- **Decided (M12) — layers:** Lookup/put policy and key material in `application/` (e.g. `application/pipeline/artifact_cache.py`). FS I/O (hex key confine, atomic replace) in `infrastructure/` (e.g. `artifact_cache_fs.py`). Domain keeps the key helper only. Workers/routes/providers do not own cache.

### Retry (M10) — decided

- **Decided (M10):** `RETRY_MAX_ATTEMPTS=3` is **3 total attempts** (1 try + 2 retries). `RETRY_BACKOFF_SECONDS=1` is a float base. Exponential wait `base * 2^i` after failed attempt `i` = 0, 1 → **1s then 2s**. The “4s” is the next term if attempts are raised. Env stays two scalars. Retry translation and TTS stage calls only; narrate/normalize/merge are not retried.
- **Follow-up (not M10):** `PipelineOrchestrator` still falls back to `RetryPolicy(max_attempts=3, backoff_seconds=1.0)` when omitted; `build_orchestrator` injects the same numbers from Settings. On a later cleanup, require `retry_policy` (no application literals) so Settings is the only default source. Tests that construct the orchestrator directly must then pass a policy.

### Images (M1, M5) — decided

- **Decided (M5):** Two images as in `docs/ai/target-structure.md`: slim API `backend/Dockerfile` (no PyTorch, no FFmpeg); worker `backend/Dockerfile.worker` (FFmpeg now; torch + Edge TTS in M8/M9). Local/integration resolve ffmpeg **host PATH first**, else `backend/bin/ffmpeg`.
- **Decided (M8):** Worker image **installs** CPU torch (PyTorch CPU index, never CUDA wheels) plus `pip install ".[nllb]"`. Slim API stays without torch/transformers.
- **Decided (M9):** Worker installs `".[nllb,edge]"`; API may `pip install ".[edge]"` because Edge is a lightweight network SDK for voice listing, not a compute-heavy runtime — still no FFmpeg/PyTorch on the API. Do not extend this to NLLB/transformers or other heavy provider SDKs.

### Compose default providers (M5, M13) — decided

- **Decided (M5):** Default `TRANSLATION_PROVIDER=fake`, `TTS_PROVIDER=fake` so `compose up` works offline. M8/M9/M13 override via env (`nllb` / `edge`) then `docker compose up --build` (frontend `VITE_*` are image build args; CPU only). `.env.example` documents the override.

### UI defaults (M6) — decided

- **Decided (M6):** No domain default voice/language. Env-driven preselect only. `VITE_DEFAULT_SOURCE_LANGUAGE=auto`. Optional `VITE_DEFAULT_TARGET_LANGUAGE` if set **and** present in capabilities, else first capabilities language. Operator demo may comment `VITE_DEFAULT_TARGET_LANGUAGE=vi-VN` in `.env.example` — never TS/Python literals for zh/vi. Requirements/ADR `DEFAULT_SOURCE_LANGUAGE` / `DEFAULT_TARGET_LANGUAGE` are the concept; the Vite client reads `VITE_DEFAULT_*`.

### Frontend origin / API base (M6) — decided

- **Decided (M6):** Empty `VITE_API_BASE_URL` (relative `fetch('/api/...')`). Vite dev `server.proxy` `/api` and `/health` → `http://127.0.0.1:8000`. Compose nginx (`frontend/nginx.conf`) proxies those paths to `http://api:8000`. **No FastAPI CORS** in MVP. Do not bake `http://api:8000` into the client bundle. Frontend `VITE_*` are baked at image build; `docker compose up --build` after changing them.

### Auth (M3, M13) — decided

- **Decided (M3):** No auth in MVP; UUID is the capability; Compose binds localhost (`127.0.0.1`). Auth when public (§36).

### Bitrate / speed (M3, M9) — decided

- **Decided (M3):** `speed` on `POST /api/jobs` (float, default `1.0`, range `0.5`–`2.0`); `OUTPUT_BITRATE_KBPS` env default `128`, not a request field. Do not offer 320 in MVP UI. No `CANCELLED` state in MVP. M9 must not change this public API.

### Narration transforms (M7) — decided

- **Decided (M7):** Conservative structure only. Punctuation, sentence/paragraph breaks (`\n\n`), ellipsis normalize (`…` / `...`), quote straighten, Unicode dash and excess-punct collapse. Quoted sentences that already end with a terminator stay their own block. Leave digits and abbreviations as-is. `language` is accepted and unused (no locale / `if language ==` branching). No `NARRATION_PROVIDER` env.
- Requirements §8 specifies narration **rhythm**, not a golden paraphrase. Do not add connective words or LLM rewrite.
- Number/abbreviation expansion is out of M7 (would need language tables). Composition root: `config/factory.py` wires `ConservativeNarrationProcessor`; passthrough remains test-only.

---

## 5. Risks

| Risk | Mitigation in this sequence |
| --- | --- |
| NLLB quality / RAM | Fakes first (M4–M6); model only in worker (M8); concurrency 1. |
| Edge TTS ToS / rate limits / outages | FakeTTS + port; retry M10; swap adapter without job rewrite. |
| AC-03/04 vs multilingual rules | zh/vi fixtures; capabilities-driven voices; hooks flag Neural IDs in domain/UI. |
| OOM from parallel chunks | `WORKER_CONCURRENCY=1` from M5. |
| Sync HTTP prototype | No `/generate`; jobs from M3 before real TTS. |
| Resume retrofit | Checkpoints in M4; FS `status.json`; M11 proves restart. |
| FFmpeg injection | Argv helper in M4; job-scoped paths only. |
| Narration over-edit | Conservative M7 tests before paid/slow TTS. |
| Heavy first `compose up` | Fake providers by default. |
| Agent encodes zh→vi | M2 tests + always-apply rules; capabilities before UI. |

---

## 6. Not doing now

Justified by requirements Phase 2–4 (§37), ADR 0008/0009, ADR 0003.

- EPUB, DOCX, PDF, URL ingest
- Chapter UX, persisted job history, extra preview gallery (current-job player is in M6)
- Piper / XTTS / Chatterbox / ElevenLabs / Azure / Google TTS (Fake + Edge satisfy AC-11)
- Voice cloning, multi-speaker, emotion, subtitles
- Images / video / YouTube export
- YouTube reference analysis (§33)
- Postgres, user accounts, end-user API keys
- Websockets
- Kubernetes / production TLS
- GitHub Actions CI as a blocking milestone
- NLLB weights in git or the API image
- `CANCELLED`, multi-tenant ownership
- LLM translation as Compose/MVP default (optional Ollama/TranslateGemma is ADR 0011 / docs/ai/plans/m14-ollama-translation-adapter.md; OpenAI/Gemini remain later).

---

## Implementing a milestone

Follow `docs/ai/coding-workflow.md`: read rules + matching ADRs → smallest change → unit tests with fakes → formatter → diff for secrets and language hard-coding.

Do not implement M8–M12 when asked only for M1. Do not add folders outside `docs/ai/target-structure.md` without an ADR.
