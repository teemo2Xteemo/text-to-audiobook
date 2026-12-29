# ADR 0007: Retry and resume

- Status: Accepted
- Date: 2026-09-01

## Context

Requirements Phase 1 lists a thin slice; AC-07/AC-08 require that one failed chunk not destroy the job and that workers can resume. Provider calls are flaky (Edge TTS, rate limits, OOM).

## Decision

MVP **includes** per-chunk retry and checkpoint resume, even if a richer “job history UI” waits for Phase 2.

- Retry policy is bounded and configurable (count + backoff). Only failed chunks are retried.
- After each successful chunk, persist a checkpoint (`chunk_id`, stage, artifact path).
- Worker start: load checkpoint, skip completed artifacts, continue.
- Idempotent writes: same job+chunk+config overwrites or skips, never forks duplicate finals.
- Job-level failure if a chunk exhausts retries; completed chunks remain on disk for later retry of the job.

## Addendum (2026-11-19): run budget

A book does not finish inside `RQ_JOB_TIMEOUT_SECONDS`. The worker passes a monotonic deadline (`JOB_RUN_BUDGET_SECONDS`, default timeout minus 120 seconds, always below the RQ timeout) into `PipelineOrchestrator.run`. Past the deadline the orchestrator stops taking new chunks, waits for in-flight work, and returns the same non-terminal status with `continue_requested`. RQ `on_success` (`handle_rq_success`) re-enqueues that job at the back of the queue and increments `run_count`. A `JobTimeoutException` after the checkpoint count grew does the same instead of `mark_failed`. No checkpoint growth for `MAX_STALLED_RUNS` consecutive runs, or `run_count >= MAX_JOB_RUNS`, fails the job with `TIMEOUT`. `recovery_attempts` resets when this run records a new checkpoint, including inside one long stage. User retry still goes `FAILED → QUEUED` and clears run, stall, and marker fields.

Checkpoints are an append-only `checkpoint.jsonl` (last-write-wins). Compact rewrites that log when it has duplicate lines and refreshes `checkpoint.json` as a snapshot. The JSON file is not deleted: a rollback to a build that only reads `checkpoint.json` still sees finished chunks from the last compact. Lines appended after that compact live only in the JSONL until the next one. Continuation uses a new RQ id per run (`process-{job_id}-r{run_count}`) because the success callback runs before RQ marks the current id finished. A hard timeout is handled only by the RQ `on_failure` callback; the worker exception handler ignores `JobTimeoutException` so it cannot mark the job failed after a continuation was queued. The 120s gap under the RQ timeout is headroom for an in-flight chunk. One provider call longer than the RQ timeout still takes the hard-timeout path, which re-enqueues when checkpoints grew.

## Addendum (2026-12-29): reconciliation

Boot recovery alone left a job `queued` for ever when Redis lost its data while the worker stayed up. The worker now also starts one child process that compares `status.json` with the RQ queue every `RECONCILE_INTERVAL_SECONDS` (`JobService.reconcile`). A Redis lease lets one worker do it at a time. Work counts as lost when it is not queued, not started by a live worker, and its job is not locked, in two checks in a row. A lost `queued` job does not use a recovery attempt, a lost run does.

An enqueue that fails puts the previous `status.json` back, so a retry can be repeated and a yielded run still asks for its continuation. A failed "Continue with Edge" keeps the Edge pin, because the old audio is already dropped.

- **Alternatives:** a transactional outbox (needs a database), RQ scheduler jobs (they live in the Redis that was lost), a thread in the worker (copied into every fork).

## Consequences

Need durable chunk status (files + metadata). Testing must include “fail chunk 3, succeed rest.” Long jobs must also be tested for yield, continuation, stall, and legacy checkpoint migration.

## Alternatives

- Restart entire job on any failure — rejected by AC-07.
- Defer resume to Phase 2 — rejected; it is cheaper to checkpoint while designing storage than to bolt on later.
