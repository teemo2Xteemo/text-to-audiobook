# ADR 0004: Chunk-based processing

- Status: Accepted
- Date: 2026-09-01

## Context

Translation and TTS APIs have size/time limits. Loading 100k+ characters of audio into RAM will crash a 16GB CPU box. Language-specific chunking (e.g. “Chinese sentence only”) would break other sources.

## Decision

Parse into chapters/paragraphs/sentences as available, then pack **stable `chunk_id`s** under character/token budgets that are **language-agnostic** (unicode-aware counts, not “English words”).

Each chunk is the unit of translation, narration, TTS, cache, retry, and checkpoint. Audio is written to per-chunk files and merged with FFmpeg from a concat list, not concatenated in Python memory.

## Consequences

Progress UI can show `12/35`. Partial failure is expressible. Chunk boundaries may need overlap/context later; do not add overlap until a provider quality issue is demonstrated.

## Alternatives

- One request per story — rejected (AC long-story).
- Tokenizers tied to a single script — rejected as a domain rule; adapters may apply extra limits.

## Addendum: per-chapter audio (issue #29)

A detected span (preface, volume, or chapter) is also an output unit. The worker writes `jobs/<id>/chapters.json` once, next to the saved chunk plan, before any chunk work. Counts stay off `Job`: `GET /api/jobs/{id}` reads the manifest. Each span's file is `chapters/{ordinal:04d}.{ext}`, where `ordinal` is the unique span index from chapter detection, not the printed chapter number.

Assembly runs as soon as every chunk in that span is normalized, including when a run budget yields before the book merge. A finished `chapter-NNNN` checkpoint is not rebuilt. The merged `output.{ext}` is still produced for `GET /audio` after the job completes. Jobs that were already checkpointed without a manifest keep the previous packer and the single-file download.

Timed SRT stays one timeline and does not get a manifest. Unheaded text is one span: the UI keeps the single download button and hides the chapter list when `chapters_total` is 0 or 1.

ZIP downloads stream ready files with ZIP64 and store compression (no second encode, no full-book buffer). M4B export, per-chapter retry, and continuing past a failed chapter are in the next addendum.

## Addendum: chapter failures, chapter retry, and M4B (issue #29)

**A failed chapter is contained.** The run records the error on the chapter and goes on. The job still ends `failed` ("N of M chapters failed"): there is no new job state, so every client that handles `failed` keeps working and the job retry picks up only unfinished chapters. Errors that no chapter can escape (provider configuration, storage, unsupported language) and three failures in a row end the run, so a dead provider does not burn the retry budget of 800 chapters. `CHAPTER_FAILURE_MODE=abort` restores the old behavior.

**A chapter retry is a stored request**, `jobs/<id>/chapter-requests/NNNN.json`, not a job state change. One worker task per job drains them under the job lock, so two clicks or two workers cannot write the same chapter. Requests survive a restart. The merge goes through a staging directory, so the old chapter file is served until the new one is complete.

**M4B is an export of finished chapter files**, not a pipeline stage. Its state (`exports/m4b.json`) holds a signature of the chapters it was built from; a different signature reads as `stale`. It is built only on request because it is a second encode of the whole book. The merged audio has a pause between narrated chapters; the M4B has none.

- Alternatives: a `completed_with_errors` state — rejected, it touches every client and the job FSM for a case `failed` plus chapter counts already describes. Building the M4B inside `GET` — rejected, HTTP must not wait on FFmpeg. A separate queue for exports — deferred until builds are seen to delay jobs.

## Addendum: a separate queue for exports

The delay that the previous addendum was waiting for is now measured: encoding one hour of audio took 32 s of FFmpeg, so a 20-hour book holds the only worker for about ten minutes (extrapolated). M4B builds therefore go to the RQ queue `exports`, and Compose runs `worker-exports` for it. `WORKER_QUEUES` says which queues a worker serves. The default is both, so one process still runs everything outside Compose.

Only a worker that serves `jobs` recovers jobs at boot, reconciles, and cleans storage. Two workers doing it at the same boot would count one crash twice.

- Cost: one more idle container, about as large as an idle worker. The API and the workers have to be updated together. After a rollback, the old reconciler finds waiting builds and queues them on `jobs`.
- Alternatives: `WORKER_CONCURRENCY=2` — rejected, two exports would still block both processes, and it also doubles model memory for local translation.
