# Multilingual story → audiobook

Web app that takes story text in a **user-selected source language** (or auto-detect) and produces narration audio in a **user-selected target language**.

Chinese → Vietnamese is a common example, not the only supported pair. Languages and voices come from `GET /api/capabilities`, not from a hard-coded list.

## Current status

- Product requirements: [`text-story-to-audiobook-requirements.md`](text-story-to-audiobook-requirements.md)
- AI coding rules: [`.cursor/rules/`](.cursor/rules/)
- Agent docs: [`docs/ai/`](docs/ai/)
- Implementation plan: [`docs/ai/implementation-plan.md`](docs/ai/implementation-plan.md)
- Architecture decisions: [`docs/adr/`](docs/adr/)
- Feature specifications & plans: [`docs/superpowers/`](docs/superpowers/)

**MVP & Extended Capabilities in place:**
- **Core Pipeline (M1–M13):** FastAPI async jobs, Redis/RQ queue, domain ports, chunking with retry & checkpoint resume, translation/TTS caching, conservative narration, NLLB CPU adapter, Edge TTS + FFmpeg audio normalization, Docker Compose ([ADR 0010](docs/adr/0010-stack-and-project-layout.md)).
- **Translation Adapters:** NLLB (CPU distilled), Ollama/TranslateGemma ([ADR 0011](docs/adr/0011-ollama-translategemma-optional-translation.md)), Google Gemini API (`TRANSLATION_PROVIDER=gemini`), OpenRouter, Groq, and offline fakes. A clean clone still boots with `fake`. When `TRANSLATION_PROVIDER=openrouter`, the default profile is DeepSeek V4 Flash.
- **Narrate Mode & Pre-Submit Analysis:** Direct speech synthesis from text in source language without translation or LLM calls, script encoding and chapter analysis, fast candidate language detection, and voice audition previews.
- **High-Throughput Parallel Chunks:** Asynchronous parallel chunk processing with configurable concurrency limits for rapid translation and audio generation.
- **Audio & Subtitle Sync:** Timed SRT subtitle generation, automatic timestamp alignment, and synchronized timeline merging.
- **Web UI & Hot Reload:** One screen each to prepare, make, and listen; one player for all chapters; a list of recent audiobooks kept in the browser; hybrid host-Vite HMR dev mode.

### OpenRouter profiles

| Profile | Model | When it is the default |
| --- | --- | --- |
| `openrouter-deepseek-v4-flash` | `deepseek/deepseek-v4-flash` (paid) | `TRANSLATION_PROVIDER=openrouter` and `OPENROUTER_TRANSLATION_MODEL` is unset or set to this id |
| `openrouter-auto` | `openrouter/auto` | `OPENROUTER_TRANSLATION_MODEL=openrouter/auto` |

**Upgrade:** installs that used OpenRouter without setting `OPENROUTER_TRANSLATION_MODEL` previously defaulted to `openrouter/auto`. They now default to `deepseek/deepseek-v4-flash`. Jobs that already stored a translation pin keep that model. To keep auto-routing for new jobs, set `OPENROUTER_TRANSLATION_MODEL=openrouter/auto`.

## For coding agents

Start at [`AGENTS.md`](AGENTS.md) and [`docs/ai/README.md`](docs/ai/README.md). Do not hard-code languages or vendor SDKs into domain logic.

## Quick commands with Make

A `Makefile` at the repository root wraps setup, Compose, tests, and lint. GNU Make is a prerequisite. Install it with apt — there is no Make target for this, because that target could not run until Make is already installed:

```bash
sudo apt update && sudo apt install -y make
```

```bash
make help          # Show all available make targets
make setup         # Create .env and install backend/frontend deps into backend/.venv
make up            # Start all Docker services in background
make dev-hybrid    # Rebuild backend images with the dev source mount, then run Vite on the host
make dev-hybrid-build  # Deprecated alias of dev-hybrid
make test          # Run all unit tests (backend pytest + frontend vitest)
make lint          # Run ruff check/format and TypeScript typecheck
make check         # Run full pre-commit verification (lint + test + security/policy scans)
make down          # Stop all containers
make clean         # Remove host-owned caches; prints a Docker command if root owns them
```

## Run

Copy the example env file, then start the services (frontend, api, worker, worker-exports, redis). CPU only — Compose has no GPU runtime.

```bash
cp .env.example .env
docker compose up --build
```

| Service | URL |
| --- | --- |
| Job UI | http://127.0.0.1:8080 |
| API health | http://127.0.0.1:8000/health → `{"status":"ok","service":"api"}` |
| Redis | 127.0.0.1:6379 |

The **worker** image installs FFmpeg via apt (the slim API image does not). FFmpeg is invoked with argv lists only; no Python ffmpeg binding. API and worker start as root only long enough to `chown` the `./storage` bind-mount (a **real directory**, not a symlink; `chown` walks the tree on every start and can get slower as `storage/` grows), then drop to uid 1000 (`app`). Frontend nginx listens on container port 80, published as `127.0.0.1:8080`.

### Configuration

`MAX_UPLOAD_BYTES` (default `52428800`, 50 MiB) is the upload size limit. The API enforces it, `GET /api/capabilities` returns it as `limits.max_upload_bytes`, and the UI uses that value for the file check, the pasted-text check, and the message. Size is bytes, not characters (pasted text is measured as UTF-8). The story text itself is checked as exact UTF-8 bytes. The raw HTTP body may be a little larger (`MAX_UPLOAD_BYTES` plus 4096 bytes of framing). A JSON paste whose quoting expands past that allowance is rejected even when the UI's text check passed.

Nginx allows request bodies up to `64m` on `/api/` (`client_max_body_size`), which is above the default 50 MiB limit. The API then returns HTTP 413 `PAYLOAD_TOO_LARGE` and names the received size and the limit. If you raise `MAX_UPLOAD_BYTES` above 64 MiB, raise that nginx directive as well so a legal upload is not rejected by the proxy. A proxy HTML 413 is shown in the UI as a short "too large" message. Chunked requests with no `Content-Length` are capped in the API as well; the process stops reading once the allowance is passed.

A `.env` copied from an older example may still contain `MAX_UPLOAD_BYTES=2000000`. That value overrides the new default until you change it.

About 1 million CJK characters is 3 MB of UTF-8; 1 million Latin or Vietnamese characters is roughly 1–1.5 MB. A 5-million-character novel is about 15 MB of UTF-8 and fits the upload default. Uploading it only creates the job. One worker run stops at `JOB_RUN_BUDGET_SECONDS` (unset: `RQ_JOB_TIMEOUT_SECONDS` minus 120 seconds) and re-enqueues itself, so a book finishes across runs without Retry and without the UI showing `FAILED` between them. Completed chunks stay in `checkpoint.jsonl`. A run that makes no checkpoint progress fails after `MAX_STALLED_RUNS` (default 3). `MAX_JOB_RUNS` (default 500) is a safety cap. Raising `RQ_JOB_TIMEOUT_SECONDS` is only an escape hatch for one longer run. Per-chapter fan-out is still [#29](https://github.com/teemo2Xteemo/text-to-audiobook/issues/29). This continuation is the fix for book-length jobs that exceed the default worker timeout ([#31](https://github.com/teemo2Xteemo/text-to-audiobook/issues/31), [#43](https://github.com/teemo2Xteemo/text-to-audiobook/issues/43)).

Change `MAX_UPLOAD_BYTES` in `.env` and restart the API to raise or lower the limit in the API and the UI together. Rebuild the frontend image so nginx picks up the `64m` cap. A current UI learns the numeric limit from the API.

Default providers are `fake` / `fake` so a clean clone boots **offline**. `VITE_*` values are baked into the frontend image; after changing them, run `docker compose up --build` again.

### Running it on a server

- **Alert on `GET http://127.0.0.1:8000/health/ready`.** It returns 503 when Redis does not answer or `storage/` is not writable, so a new job could not be accepted. It also lists live workers and waiting tasks per queue, and the free disk space. Zero workers is still a 200, so check `queues.jobs.workers` too. `/health` only says that the process runs. Both are on the API port.
- **Stopping and updating.** `docker compose up` and `stop` let a worker finish its current chunk, up to 2 minutes (`stop_grace_period`). The next worker continues from there, and the stop does not count as a crash or a stalled run. An M4B build cannot pause: one that needs longer is started again. Update `api` and the workers together, because they share the queue names.
- **Two workers.** `worker` runs the jobs and `worker-exports` builds M4B files, so an export never delays a job. `WORKER_QUEUES` (`jobs,exports` by default) says what a worker serves. A worker started by hand serves both.
- **Request limits.** One client can create `JOB_CREATE_RATE_PER_MINUTE` jobs (default 30). Nginx passes on the client address. If you put another proxy in front of it, nginx sees only that proxy, so all its users share one limit until you set `real_ip_header` and `set_real_ip_from` in `frontend/nginx.conf`. There is no login: keep the ports on `127.0.0.1` or put authentication in front.
- **Logs** are rotated at 5 files of 20 MB per container.
- **Python versions** are pinned in `backend/constraints.txt` for Docker, CI, and `make setup`. After a change in `pyproject.toml`, or to update, run `make lock` (needs [uv](https://docs.astral.sh/uv/)) and commit the file. PyTorch is not pinned there, because the worker image takes it from the CPU index.

### Disk use and cleanup

When a job completes and its final audio and chapter files check out, the worker deletes that job's `audio/chunk-*` files. The outputs, chapter files, chunk text, manifest, and checkpoints stay. A failed job, or one with an unfinished chapter, keeps its chunk audio for Retry. `PRUNE_CHUNK_AUDIO=false` turns this off. Jobs that completed before this version are not touched.

Translations and voice audio, including voice previews, are also kept in `storage/cache` and shared between jobs. Cleanup removes entries unused for `CACHE_TTL_DAYS` (default 14), then the least recently used ones until the cache is under `CACHE_MAX_BYTES` (default 10 GiB). `0` turns that limit off. It runs when the worker starts, after a job, and after a new voice preview, at most every 15 minutes, so the cache can pass the quota for a while. A removed entry only means that text is translated or voiced again if a later job needs it, which can cost provider calls.

Finished jobs are kept for ever by default. Set `JOB_TTL_DAYS` to delete a completed or failed job, **with its audio**, once nothing about it has changed for that many days. A queued or running job is never deleted, nor is one with a waiting chapter retry or a running M4B build. It runs when the worker starts and after a job.

Redis holds each entry's size and last use. If Redis loses them, the next check rebuilds the list from the files and uses their write time as last use. To clean up now:

```bash
docker compose exec -u app worker python -m app.workers.cache_cleanup
```

`GET http://127.0.0.1:8000/health/cache` returns the number of files, total size, limits, and hits and misses. It is on the API port only, not on port 8080.

### Offline smoke (fakes)

1. `cp .env.example .env` and `docker compose up --build` (leave `TRANSLATION_PROVIDER=fake`, `TTS_PROVIDER=fake`).
2. Open http://127.0.0.1:8080 and confirm `GET /health` on port 8000.

### Acceptance demo (NLLB + Edge)

Needs network on first worker start, CPU, and about 16 GB RAM. Distilled NLLB weights download into the Compose `huggingface-cache` volume (`HF_HOME=/data/huggingface` in the worker — not a Settings field). Never commit those weights. Edge TTS also needs network. Do not set `NLLB_MODEL_ID` to 3.3B.

1. In `.env` set `TRANSLATION_PROVIDER=nllb` and `TTS_PROVIDER=edge`.
2. `docker compose up --build`.
3. In the UI, **upload** [`backend/tests/fixtures/sample-zh-CN.txt`](backend/tests/fixtures/sample-zh-CN.txt) (or paste the same text). Select source **zh-CN** (or Auto) and target **vi-VN** from the capabilities dropdowns, then a matching voice. Generate and wait until the job is `completed`; play the MP3.
4. Second pair (same UI, still from capabilities — not a hard-coded pair): upload or paste [`backend/tests/fixtures/sample-en-US.txt`](backend/tests/fixtures/sample-en-US.txt), select source **en-US** and target **vi-VN**, generate, and play.

### Optional literary translation (Ollama + TranslateGemma)

NLLB stays the Compose/MVP default. For local LLM translation ([ADR 0011](docs/adr/0011-ollama-translategemma-optional-translation.md)), run Ollama **on the host** (do not co-load NLLB in the same worker):

```bash
ollama pull translategemma:4b
```

In `.env`, set only:

```bash
TRANSLATION_PROVIDER=ollama
```

Compose maps `host.docker.internal` into **api** and **worker** (`extra_hosts`) and defaults `OLLAMA_BASE_URL` to `http://host.docker.internal:11434`. Restart **api and worker** after changing the provider (`GET /api/capabilities` is built from the translation provider). Override `OLLAMA_BASE_URL` only if Ollama is not on the host (LAN IP). A host-run worker (no Compose) still uses Settings default `http://127.0.0.1:11434`. Leave `TTS_PROVIDER=edge` or `fake`. Raise `RQ_JOB_TIMEOUT_SECONDS` if long chapters plus a slow CPU model exceed the worker soft timeout (`OLLAMA_HTTP_TIMEOUT_SECONDS` is per HTTP call, not the RQ limit).

There is **no Retry or Cancel button** in the SPA. To retry a `failed` job (same `job_id`, keeps checkpoints):

```bash
curl -sS -X POST "http://127.0.0.1:8000/api/jobs/${JOB_ID}/retry"
```

GitHub Actions (`.github/workflows/ci.yml`) runs unit tests, linters, and a secret/policy scan on `main` and pull requests. It skips `@pytest.mark.integration` (real FFmpeg) and does not run Compose E2E.

Frontend unit tests and typecheck (Node 22):

```bash
cd frontend
npm ci
npm test
npm run typecheck
```

### Local UI development with Hot Reload (Hybrid Mode)

When actively developing UI components and styling, running the frontend inside the standard Docker Compose stack (`docker compose up`) serves pre-built static assets via Nginx on port 8080, which requires rebuilding the Docker image on every change.

To get instant **Hot Module Replacement (HMR)** with sub-second feedback, run the backend services in Docker and Vite dev server directly on the host:

0. **Ensure root environment file exists:**
   ```bash
   cp -n .env.example .env
   ```
   Vite is configured (`envDir: ".."`) to read `VITE_*` variables directly from the repository root `.env`. Keep `VITE_API_BASE_URL` empty (the default) so requests route through the Vite proxy rather than triggering direct CORS requests.

1. **Start backend services in Docker:**
   ```bash
   docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build redis api worker
   ```
   This rebuilds the api and worker images, so dependency changes in the image are installed, and boots Redis, FastAPI (published on `127.0.0.1:8000`), and the RQ worker. The dev overlay bind-mounts `./backend/app` into those containers and starts uvicorn with `--reload`. `make dev-hybrid` runs this same Compose command, then `npm run dev` in `frontend/`. `make dev-hybrid-build` is a deprecated alias that prints a note and runs `dev-hybrid`.

   `make up` and `docker compose up` use `docker-compose.yml` alone and run the code baked into the image. Rebuild the dev stack when `pyproject.toml` or the Dockerfiles change. The RQ worker does not auto-reload; restart the worker container after worker code changes.

2. **Start Vite development server on the host:**
   ```bash
   cd frontend
   npm ci
   npm run dev
   ```
   Open **http://127.0.0.1:5173** in your browser (`host: "127.0.0.1"` and `strictPort: true` ensure consistent IPv4 binding on port 5173).

3. **Instant HMR & Proxying Benefits:**
   - Edits to React components in `frontend/src/` reflect immediately via Vite HMR without a full page reload (root config or HTML edits trigger a standard reload).
   - Vite proxies `/api` and `/health` directly to `http://127.0.0.1:8000`. Upstream `Host` header is rewritten with `changeOrigin: true`. Audio responses and Range/206 seek requests are streamed natively by Vite's proxy without buffering.
   - Connecting directly to `127.0.0.1:8000` on the host avoids the short Docker Nginx 502 described in [Troubleshooting](#frontend-api-returns-502-after-recreating-api) (though temporary connection errors will appear while `api` is actively restarting).

4. **Teardown backend services when done:**
   ```bash
   docker compose down
   ```

Backend unit tests (Redis not required). From the **repo root**, `pytest.ini` registers the `integration` marker:

```bash
backend/.venv/bin/pytest -m "not integration"
```

Or from `backend/` (same marker, via `pyproject.toml`):

```bash
cd backend
python -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/pytest -m "not integration"
```

## Optional VieNeu-TTS sidecar (Vietnamese, CPU)

`docker compose --profile vieneu up` builds and starts the upstream
[VieNeu-TTS](https://github.com/pnnbao97/VieNeu-TTS) OpenAI-style server (first start downloads the model).
Set `TTS_PROVIDER=vieneu` (or pick the engine per job); `VIENEU_PRECISION=fp32|int8` and
`VIENEU_MODEL_DIR` (model cache mount) configure the sidecar. The build is pinned to an upstream commit in `docker-compose.yml`; bumping it is a manual, reviewed change.
The default `docker compose up` is unchanged.

Known limits:

- `VIENEU_MAX_CONCURRENCY` applies per job. A CPU sidecar serves one stream at a time (fp32) and
  answers 429 when its queue is full, so keep `WORKER_CONCURRENCY=1` and one worker container.
- A job pins the engine, not the model. Changing `FISH_AUDIO_MODEL` or `VIENEU_PRECISION` while a
  job is unfinished mixes two models in one audiobook. Let running jobs finish first.
- Raw chunk files are named after the output format, so a VieNeu chunk called `chunk-000.mp3` holds
  WAV data. FFmpeg reads the content, so the final audio is correct.
- Voices added on the sidecar appear within about 5 minutes.

**Long books on CPU.** The sidecar runs at roughly RTF 0.5–0.7 on a 4-core CPU, so one
worker run covers about 45–60 minutes of audio at the default budget. The job continues
itself onto the next run and keeps finished chunks. A timeout that still made checkpoint
progress is re-enqueued the same way. Retry is only for a job that stalled or failed.

## API Reference

The FastAPI backend exposes endpoints for capabilities discovery, pre-submit script analysis and voice auditions, asynchronous job lifecycle management, and audio/subtitle downloads.

### Capabilities (`GET /api/capabilities`)

Returns supported languages, available voices, active translation profiles, and duration estimation metrics.

```bash
curl -sS http://127.0.0.1:8000/api/capabilities
```

**Fields:**
- `languages`: Languages supported for translation (intersection of translation provider and TTS voices).
- `narrate_languages`: Languages directly supported by the TTS provider for narration without translation.
- `voices`: Available voices with `id`, `language`, `label`, `engine`, `gender` (`female`, `male`, or empty when the provider does not say) and `description`. Filterable via query parameter: `?language=<bcp47>`.
- `translation_profiles`: Configured translation profiles (`id`, `provider`, `model`, `label`, `badge`, `description`, `is_default`, `supported_languages`).
- `estimate_defaults`: Default duration calculation parameters (`chars_per_second`, `preview_wpm`).
- `text_normalization`: `true` when `TEXT_NORMALIZER_PROVIDER` is set, so jobs may request `normalize_text`.

---

### Pre-Submit Analysis & Auditions

Clients can inspect file encoding, language candidates, chapter splits, and audition voice snippets before creating a job.

#### 1. Language Detection (`POST /api/detect-language`)

Fast candidate language detection on a sample (evaluates up to the first 8 KB) with confidence scores and preview lines. Accepts JSON (`{"text": "..."}`) or multipart form data.

```bash
curl -sS -X POST http://127.0.0.1:8000/api/detect-language \
  -H "Content-Type: application/json" \
  -d '{"text": "Once upon a time in a faraway kingdom..."}'
```

**Response:**
```json
{
  "language": "en-US",
  "confidence": 0.99,
  "needs_confirmation": false,
  "candidates": [
    {"language": "en-US", "confidence": 0.99}
  ],
  "preview_lines": ["Once upon a time in a faraway kingdom..."]
}
```
*Note:* If top candidate `confidence` falls below `LANGUAGE_CONFIRM_THRESHOLD` (default `0.70`), `needs_confirmation` is set to `true`.

#### 2. Pre-Submit Script Analysis (`POST /api/analyze`)

Comprehensive analysis for full text or uploaded files (`.txt`). Detects file encoding (UTF-8, GB18030, Shift-JIS, etc.), ranked language candidates, chapter breakdown, and estimated audio and processing times. Accepts JSON or multipart form data.

```bash
curl -sS -X POST http://127.0.0.1:8000/api/analyze \
  -F "file=@story.txt"
```

**Response:**
```json
{
  "encoding": "utf-8",
  "language": "zh-CN",
  "confidence": 0.98,
  "needs_confirmation": false,
  "candidates": [
    {"language": "zh-CN", "confidence": 0.98}
  ],
  "chapters_count": 10,
  "chapters_preview": [
    {
      "index": 1,
      "ordinal": 1,
      "kind": "chapter",
      "title": "第一章 少年",
      "char_count": 2840,
      "chapter_number": 1
    }
  ],
  "chapters_span_count": 12,
  "chapters_preview_truncated": false,
  "chapter_detection_confidence": 0.97,
  "chapter_detection_uncertain": false,
  "duration_estimate_seconds": 189.3,
  "process_time_estimate_seconds": 28.4,
  "preview_lines": ["第一章 少年", "..."]
}
```

`chapters_count` counts `kind: "chapter"` only. `chapters_span_count` counts every span, including a preface or volume. `index` and `ordinal` are the same unique 1-based span id. `chapter_number` is the printed chapter number and may restart after a volume; it is `null` for a preface or volume. When `chapter_detection_uncertain` is true, the narrate panel asks the user to check the list before generating. Preview returns at most 100 spans.

A narrate job writes `chunks/narrate-plan.json` on its first split and reuses that plan if the worker resumes. Deploying a new heading detector therefore does not hand an already finished chunk's audio to different text. A job that already has checkpoints but no plan (started before this file existed) redoes any chunk whose saved text no longer matches the new split, instead of mixing the old audio into the new chapter.

#### 3. Voice Audition Preview (`POST /api/tts/preview`)

Generates a short audition snippet (~10 seconds, maximum 300 characters) for quick voice and speed evaluation before submitting a job.

```bash
curl -sS -X POST http://127.0.0.1:8000/api/tts/preview \
  -H "Content-Type: application/json" \
  -d '{
    "text": "Hello, this is an audio audition preview.",
    "voice": "en-US-JennyNeural",
    "speed": 1.0
  }'
```

**Response:**
```json
{
  "audio_base64": "<base64-encoded-audio>",
  "mime_type": "audio/mpeg",
  "playback_rate": 1.0
}
```

`playback_rate` is the speed the player must apply itself. It differs from 1.0 only for engines that ignore `speed` (VieNeu).

> [!NOTE]
> **Rate Limiting & Reverse Proxy Configuration:**
> To protect upstream TTS providers against quota exhaustion, the preview endpoint enforces a sliding-window rate limit (default: 30 requests per minute per client host, configured via `TTS_PREVIEW_RATE_PER_MINUTE`). Rate limiting tracks `request.client.host` to prevent spoofing. The Compose stack already does this for its own nginx. When you run the API behind another reverse proxy (e.g. Caddy, Nginx, or Traefik), configure Uvicorn with `--forwarded-allow-ips` or ensure proxy headers middleware is enabled so the client IP is accurately forwarded from `X-Forwarded-For` instead of attributing all traffic to the proxy gateway.

---

### Job Lifecycle

#### 1. Create Job (`POST /api/jobs`)

Creates an asynchronous generation job. Accepts JSON (`CreateJobJsonBody`) or multipart form data (`file` or `text`). Returns HTTP 202 with `job_id` and initial `status: "queued"`.

| Field | Type | Default | Description |
|---|---|---|---|
| `text` / `file` | string / file | *Required* | Exactly one of plain text or an uploaded `.txt`, `.srt`, `.vtt`, or `.ass` file. ASS (by extension or content) is only accepted with `mode=subtitle`. |
| `mode` | string | `"translate"` | `"translate"` (translate then narrate), `"narrate"` (direct narration, zero model cost), or `"subtitle"` (translate subtitles or text and download the file; no audio). |
| `document_format` | string | `"txt"` | Subtitle mode only. `"txt"`, `"srt"`, `"vtt"`, or `"ass"`. Ignored when the content is itself SRT, WebVTT, or ASS: the output keeps that format. |
| `source_language` | string | `"auto"` | BCP-47 language tag or `"auto"` (auto-detected via language detector). |
| `target_language` | string | `""` | Target language tag. Required in `translate` mode. In `narrate` mode, optional (defaults to resolved source language). |
| `voice` | string | `null` | Voice ID. If omitted, resolved via language-family fallback matching the language. |
| `speed` | float | `1.0` | Speech rate multiplier (`0.5` to `2.0`). |
| `output_format` | string | `"mp3"` | Audio output container: `"mp3"` or `"wav"`. |
| `translation_profile_id` | string | `null` | Optional translation profile from capabilities. Allowed in `translate` mode; rejected in `narrate` mode. |
| `srt_timing` | string | `"continuous"` | Narrate mode with `.srt`/`.vtt` input only. `"continuous"` reads the subtitles as one story (cues joined; a new paragraph after a > 2 s pause that ends a sentence). `"aligned"` voices each cue on its timestamp and also writes timed subtitles. Rejected in `translate` mode, which always uses the cue timeline. Ignored for non-subtitle input and in `subtitle` mode. |
| `normalize_text` | boolean | `false` | Narrate mode only (rejected in `translate`). Rewrite numbers, dates and abbreviations as spoken words with an LLM before narration (no translation). Output that fails a fidelity check (changed lines, lost text, new script, preamble) is discarded and the original chunk is narrated. Requires `TEXT_NORMALIZER_PROVIDER` (`groq` or `openrouter`, reusing that provider's key and model); otherwise `PROVIDER_CONFIGURATION_ERROR`. Adds model cost. Ignored in `subtitle` mode. |

**Narrate Mode Example (Direct Narration Without Translation):**
```bash
curl -sS -X POST http://127.0.0.1:8000/api/jobs \
  -H "Content-Type: application/json" \
  -d '{
    "text": "This story is narrated directly in the original language without translation...",
    "mode": "narrate",
    "source_language": "en-US",
    "output_format": "mp3"
  }'
```

**Translate Mode Example:**
```bash
curl -sS -X POST http://127.0.0.1:8000/api/jobs \
  -H "Content-Type: application/json" \
  -d '{
    "text": "Once upon a time in a faraway kingdom...",
    "mode": "translate",
    "source_language": "en-US",
    "target_language": "vi-VN",
    "output_format": "mp3"
  }'
```
*Note:* In `translate` mode, if `source_language == target_language`, translation is automatically bypassed using pass-through checkpoints.

**Translate-only example** (no voice, no audio). Voice, speed, audio format, `tts_engine`, `normalize_text`, and `srt_timing` are ignored:

```bash
curl -sS -X POST http://127.0.0.1:8000/api/jobs \
  -F "mode=subtitle" \
  -F "source_language=en-US" \
  -F "target_language=vi-VN" \
  -F "file=@video01.srt"
```

A `.srt`, `.vtt`, or `.ass` file (or pasted subtitle text) keeps its cue count and timecodes. Plain text or a `.txt` file uses `document_format` (default `txt`). When that format is timed, cues are placed back-to-back from `00:00:00` at about 1–7 seconds each. In plain text, blank lines and divider lines such as `***` or `----` are kept as they are and are not translated. A line longer than the chunk size is translated sentence by sentence and rejoined on the same line.

*Note:* Narrating chaptered text inserts `NARRATE_CHAPTER_PAUSE_MS` (default 1500 ms, `0` disables) of silence between chapters in the merged audio.

#### 2. Get Job Status (`GET /api/jobs/{job_id}`)

Polls current progress, stage, chunk counters, error details, and artifact download links.

```bash
curl -sS http://127.0.0.1:8000/api/jobs/${JOB_ID}
```

**Response:**
```json
{
  "job_id": "c9a646d3-9c61-4cc9-bc07-7b833ef1cbbe",
  "status": "completed",
  "stage": "completed",
  "mode": "narrate",
  "chunk_current": 4,
  "chunk_total": 4,
  "source_language": "vi-VN",
  "target_language": "vi-VN",
  "voice": "vi-VN-HoaiMyNeural",
  "speed": 1.0,
  "output_format": "mp3",
  "audio_url": "/api/jobs/c9a646d3-9c61-4cc9-bc07-7b833ef1cbbe/audio",
  "subtitles_url": "/api/jobs/c9a646d3-9c61-4cc9-bc07-7b833ef1cbbe/subtitles",
  "error_type": null,
  "message": null
}
```

#### 3. Download Artifacts

- **Audio:** `GET /api/jobs/{job_id}/audio` — streams the generated audiobook (`audio/mpeg` or `audio/wav`) with HTTP Range (206) seek support. Available once the job is `completed`. Subtitle-mode jobs have no `audio_url`.
- **Translated document:** `GET /api/jobs/{job_id}/document` — downloads the translate-only result (`text/plain`, `application/x-subrip`, `text/vtt`, or `text/x-ssa`) as `<stem>.<target_language>.<ext>`. `409` before the job is `completed`. `GET /api/jobs/{job_id}` sets `document_url` when the file is ready.
- **Subtitles:** `GET /api/jobs/{job_id}/subtitles` — downloads timed SubRip subtitles (`.srt`) aligned with narration timestamps. Not used by subtitle mode.
- **Chapters:** `GET /api/jobs/{job_id}/chapters` — lists spans (preface, volume, chapter) with status, duration, size, and error. `?status=ready|failed|pending|generating`, `?q=`, `?offset=`, `?limit=` (default 100, max 200). A job with no manifest returns `total: 0`. `chapters_total`, `chapters_ready`, `chapters_failed`, `chapters_url`, and `zip_url` are also on `GET /api/jobs/{job_id}` (`zip_url` is set once at least one chapter file is ready).
- **One chapter:** `GET /api/jobs/{job_id}/chapters/{ordinal}/audio` — streams that file while the job is still running or has failed. `ordinal` is the unique span index (`0001` on disk), not the printed chapter number. `?download=1` sends `Content-Disposition: attachment`. `409` until that chapter is `ready`.
- **ZIP:** `GET /api/jobs/{job_id}/chapters.zip` — streams the ready chapter files (`application/zip`, stored, ZIP64) named `0001 - <title>.mp3` in ordinal order. `X-Chapters-Partial: true` and `X-Chapters-Included: 412/800` until every span is included. `409` when none are ready. The archive is not stored on disk.
- **Retry one chapter:** `POST /api/jobs/{job_id}/chapters/{ordinal}/retry` with `{"force": false, "stages": ["tts"]}`. A `ready` chapter is only read again with `"force": true`; `"stages": ["translate"]` also translates it again. Returns `202`. `409` while the job is running, or when the chapter is `ready` and `force` is false. The old file stays downloadable until the new one is complete, and stays in place if the new attempt fails. The merged audiobook is rebuilt afterwards; when the last failed chapter becomes ready, the job finishes by itself. If only that rebuild fails, the chapter has `merge_failed: true`, and a retry without `force` merges again without reading the chapter.
- **M4B:** `POST /api/jobs/{job_id}/m4b` builds one AAC file with a chapter mark per span. `409` until every chapter is `ready`. `GET /api/jobs/{job_id}/m4b` returns `status` (`absent`, `building`, `ready`, `stale`, `failed`), `progress`, and `download_url`; `GET /api/jobs/{job_id}/m4b/file` downloads it. `stale` means a chapter was read again after the build. `M4B_BITRATE_KBPS` (default 64) sets the size. Builds have their own queue and, in Compose, their own worker, so other jobs do not wait for one. `M4B_BUILD_TIMEOUT_SECONDS` limits a build.

A failed chapter does not stop the ones after it (`CHAPTER_FAILURE_MODE=continue`, the default). The job then ends `failed` with `N of M chapters failed`, and the finished chapters stay downloadable. A provider configuration, storage, or unsupported-language error, or three failed chapters in a row, still ends the run at once. `CHAPTER_FAILURE_MODE=abort` stops at the first failure.

Unheaded text is one chapter and the UI keeps the single audiobook button. Timed SRT stays one merged file and has no chapter list. A job that was already running when this landed (checkpoints, no manifest) finishes as a single file.

New translate jobs also stop a chunk at a chapter boundary, so a short chapter is its own request. A book translated before this change misses the translation cache on those shorter chunks and may spend a few more provider calls. Chunks do not carry hidden context into the next chunk.

#### 4. Retry Failed Job (`POST /api/jobs/{job_id}/retry`)

Retries a job in `failed` status from its last valid checkpoint without repeating completed chunks. Returns HTTP 202.

```bash
curl -sS -X POST http://127.0.0.1:8000/api/jobs/${JOB_ID}/retry
```

#### 5. Continue with Edge (`POST /api/jobs/{job_id}/continue-with-edge`)

When a Fish or VieNeu job fails because that voice engine failed (rate limit, quota, sidecar down), this re-queues **unfinished** chapters on Edge. Chapters already `ready` keep their audio and engine. The chapter list records `tts_engine` and a note, and `GET /api/jobs/{job_id}` includes `tts_mix_warning` (for a book with no chapter breaks: the rest of the audio is read with Edge). Nothing switches engines unless this endpoint is called.

`TTS_FALLBACK_SCOPE=off` or an empty `TTS_FALLBACK_ENGINE` hides the action and returns 409 `edge fallback is not enabled`. `TTS_FALLBACK_ENGINE` must be `edge` or empty; any other value prevents the process from starting. Other 409s: wrong state, the job already uses Edge, the failure was not the voice engine, or a worker still holds the job. A second click while the Edge run is queued returns 202 and does not rebuild finished chapters. Returns HTTP 202. Edge must be enabled (`TTS_PROVIDER` or `TTS_ENGINES_ENABLED`).

```bash
curl -sS -X POST http://127.0.0.1:8000/api/jobs/${JOB_ID}/continue-with-edge
```

## Troubleshooting

### Frontend `/api` returns 502 after recreating `api`

Nginx looks the name `api` up again every 10 seconds, so a 502 right after `api` was recreated goes away by itself. If it stays, `api` is not running: check `docker compose ps` and `docker compose logs api`. A frontend image built before this change keeps the old address until you rebuild it with `docker compose up -d --build frontend`.

### Retrying jobs across an upgrade that changes chunking

Retry resumes from per-chunk checkpoints keyed by chunk id only. When an upgrade changes how text is
split (subtitle paragraphing, sound-effect/rolling-cue handling, chapter detection,
`CHUNK_MAX_CHARS`), a job that **failed before the upgrade** can reuse chunks cut at the old
boundaries and repeat or skip passages. Before retrying such a job (any SRT job, narrate or
translate, and chaptered text), delete its `storage/jobs/<job_id>/chunks`, `audio`, `chapters`,
`chapters.json`, `checkpoint.jsonl`, and legacy `checkpoint.json`, or create a new job.

### Job stays `translating` / `generating_audio` after the worker dies

RQ **soft timeout** (`JobTimeoutException` / `RQ_JOB_TIMEOUT_SECONDS`) is the hard backstop behind `JOB_RUN_BUDGET_SECONDS`. A run that recorded a new checkpoint is re-enqueued and stays on its current stage. A run with no new checkpoint is marked `failed` with `error_type=TIMEOUT` (`job exceeded the worker timeout`). The same `TIMEOUT` is used when `MAX_STALLED_RUNS` or `MAX_JOB_RUNS` is hit. Retry with `POST /api/jobs/{job_id}/retry` after a real failure; that resets the run and stall counters. `GET /api/jobs/{job_id}` includes `run_count` (the UI appends it when it is greater than 1).

**Hard kill is a separate path.** When only the task process dies (OOM, `SIGKILL`), RQ runs no failure hook, so the worker's `work_horse_killed_handler` ends the leftover FFmpeg and re-enqueues the job from its checkpoint. Each kill counts toward the crash recovery limit, then the job is `FAILED` with `WORKER_FAILED`. An M4B build that is killed becomes `failed`. When the whole worker dies, the next worker boot re-enqueues its jobs (M11), in submission order.

**Lost queue entries are found while the worker runs.** Every `RECONCILE_INTERVAL_SECONDS` (60 by default, 0 turns it off) one worker compares `status.json` with the Redis queue. A job, chapter retry, or M4B build that nobody runs in two checks in a row is queued again and logged as `job_work_lost`. So a wiped Redis costs about two minutes instead of a manual restart. A second worker that died takes about 90 seconds longer, because RQ first has to miss its heartbeat.

### Read the logs

The API and the worker print one JSON line per event on stderr, with `event`, `level`, `job_id`, and `stage` fields. Set `LOG_LEVEL` to change how much. To follow one job:

```bash
docker compose logs --no-log-prefix -f api worker | grep '"job_id": "<job_id>"'
```

### `STORAGE_PATH` must be a real directory

Do not point `STORAGE_PATH` at a symlink. The entrypoint only `lchown`s a symlink itself (it does not follow the target, so contents may stay root-owned and uid 1000 cannot write). Compose’s `./storage` bind-mount is a real directory.

### Ollama translation (`TRANSLATION_PROVIDER=ollama`)

**Ollama is not running / connection refused.** Compose defaults `OLLAMA_BASE_URL` to `http://host.docker.internal:11434` and adds `extra_hosts` so that hostname is the **host**, not the container. Confirm `ollama serve` is listening on the host. A host-run process (no Compose) uses `http://127.0.0.1:11434`. Jobs should fail with typed `TRANSLATION_FAILED` or `TIMEOUT`, not stay non-terminal.

**Model not pulled.** `ollama pull translategemma:4b` (or `:12b`). A missing tag typically returns HTTP 4xx/5xx mapped to `TRANSLATION_FAILED`.

**Timeout under load.** `OLLAMA_HTTP_TIMEOUT_SECONDS` is the per-request HTTP timeout (default 120). RQ still kills the worker function at `RQ_JOB_TIMEOUT_SECONDS`. Raise the RQ value for long chapters on CPU; raising only the HTTP timeout does not keep the job alive past RQ.

**Do not co-load NLLB.** When `TRANSLATION_PROVIDER=ollama`, the factory does not construct the NLLB engine. Do not also set the worker to load NLLB weights in the same process.

### `make clean` and root-owned caches

`make clean` deletes host-owned `__pycache__`, pytest, and Ruff caches. Docker can leave `.pytest_cache` and `.ruff_cache` owned by root or `nobody`. When `rm` cannot delete those paths, `make clean` exits non-zero and prints:

```bash
docker run --rm -v "$PWD:/work" -w /work alpine rm -rf .pytest_cache backend/.pytest_cache .ruff_cache backend/.ruff_cache .coverage htmlcov
```

Host `make lint-backend` already keeps the Ruff cache under `/tmp` (`RUFF_CACHE_DIR`). Root-owned `__pycache__` directories are skipped rather than failing the target; remove them with the same `docker run` command if they remain.

### Translation profiles & Worker environment

When running API and worker processes in separate containers, all credentials or backends behind advertised profiles (such as `GEMINI_API_KEY` for Google Gemini or `OLLAMA_BASE_URL` for Ollama) must be configured in the **worker environment** as well. The web API discovers available profiles from its own environment, but background translation jobs execute inside the worker process. If a worker lacks the required configuration (e.g. missing `GEMINI_API_KEY`), the job immediately transitions to terminal `FAILED` status with `error_type: PROVIDER_CONFIGURATION_ERROR`.
