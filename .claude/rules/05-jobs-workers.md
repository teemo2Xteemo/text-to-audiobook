---
paths:
  - "backend/**/*.py"
---

<!-- GENERATED from .cursor/rules/05-jobs-workers.mdc by .github/scripts/sync_claude_rules.py. Do not edit: change the .mdc, then run `make sync-claude-rules`. -->

# Jobs, chunks, workers

## State machine

Use one enum. Invalid transitions must fail.

`QUEUED → PARSING → TRANSLATING → PREPARING_TTS → GENERATING_AUDIO → MERGING → COMPLETED`

Any **non-terminal** state → `FAILED`. `COMPLETED` has **no** outbound transitions.

`FAILED` is terminal for the **natural pipeline**: worker-boot recover and `process_job` must **not** run or requeue a `failed` job. The **only** legal hop from `FAILED` is `FAILED → QUEUED`, and **only** via `POST /api/jobs/{job_id}/retry` (`JobService.retry`). The orchestrator must **not** perform that hop. Skip and reverse along the pipeline stay illegal (never `GENERATING_AUDIO → PARSING`, never `FAILED → PARSING`). `_advance(target)` is a no-op if status is already at or past `target` on the forward pipeline — that preserves status for checkpoint skip; it is **not** a reverse transition.

Optional later: `CANCELLED`. Serialize as lowercase enum values (`queued`, `failed`, …). Do not scatter raw strings.

## Chunks

Stable `chunk_id`s. Each chunk is independently translatable/synthesizable, cacheable, retryable, and checkpointed.

```text
chunk-001 ✓  chunk-002 ✓  chunk-003 ✗  chunk-004 ✓
→ retry only chunk-003
```

If work stops at chunk 37/100, resume from the last valid checkpoint. Do not recompute completed chunks.

Resume is two steps, not one: (1) worker **boot** re-enqueues **non-terminal** jobs from filesystem `status.json` (`JobStore.list_ids`); it does **not** read `checkpoint.jsonl` and does **not** auto-enqueue `FAILED`. (2) the **orchestrator** loads `checkpoint.jsonl` and skips complete chunk-stages. A `FAILED` job resumes only after `POST /api/jobs/{id}/retry` (same id). A non-terminal job that yields at its run budget is re-enqueued by the RQ success callback without that retry hop and without resetting chunk counters.

## Idempotency and cache

Safe to retry. Cache keys must include operation + text + `source_language` + `target_language` + provider + model + voice + relevant settings — **not text alone**.

Translation/TTS cache is **cross-job** filesystem content-addressed blobs (`storage/cache/{operation}/{sha256}`). Checkpoint skip is **same-job** (`checkpoint.jsonl`, with a one-time read of legacy `checkpoint.json`). Orchestrator order: checkpoint complete → skip cache and provider; else cache lookup; else provider then checkpoint then cache put. On hit, **`shutil.copyfile`** into the job tree — no hardlink. `CACHE_OPERATIONS = {translation, tts}` only. Narration, normalize, and merge are not cache operations. Redis is not used for MP3/text blobs.

## Workers

Queue (Redis) + worker process. Bounded, **configurable** concurrency. Respect provider rate limits. Do not maximize parallelism by default.

Two queues: `jobs` (pipeline, chapter retries) and `exports` (M4B). `WORKER_QUEUES` picks what a worker serves; only one that serves `jobs` recovers, reconciles, and cleans storage.

On SIGTERM the worker ends the run at the next chunk (`app.infrastructure.shutdown`). That yield must not raise `stalled_runs` or `recovery_attempts`.

Process entry is `python -m app.workers`: application recovers non-terminal jobs from `status.json`, then RQ listens. No pipeline stage loops and no `checkpoint.json` I/O in `app.workers`. `process_job` no-ops `COMPLETED` and `FAILED`.

Job progress (`stage`, `chunk_current`, `chunk_total`) is persisted so `GET /api/jobs/{id}` can render the UI.
