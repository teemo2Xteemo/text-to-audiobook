# ADR 0006: Cache strategy

- Status: Accepted
- Date: 2026-09-01

## Context

Re-generating the same chunk wastes time and may hit provider rate limits. Caching by raw text alone mixes languages, voices, and models.

## Decision

Cache **translation** and **TTS** artifacts separately. Key material:

`operation + text + source_language + target_language + provider + model + voice + relevant settings`

Use a stable hash of a canonical serialization (sorted keys). Store blobs next to the job or in a content-addressed cache directory (gitignored). MVP may use the filesystem; Redis is for queue/status, not large MP3s.

A cache hit must still respect job ownership (do not serve another user’s file via a guessed hash if jobs become multi-user).

## Retention (2026-12, issue #32)

Blobs stay on the filesystem. Redis holds `cache:meta:{operation}:{sha256}` (size, created, last access, hits), the sorted set `cache:lru:{operation}`, and `cache:stats`. The worker expires entries by last use (`CACHE_TTL_DAYS`), then evicts least recently used ones over `CACHE_MAX_BYTES`, across all operations together.

- **Trigger:** at worker start, after a job, and after a voice preview that added a clip, at most every 15 minutes. Nothing else grows the cache, so no scheduler is needed. The quota can be exceeded between checks.
- **Reconciliation:** every cleanup compares Redis with the disk. The disk decides what exists. A file Redis does not know is indexed by its modification time, not deleted. A Redis entry with no file is dropped.
- **Redis down:** lookups and writes still work on files, and cleanup is skipped.

A cached blob can disappear at any time, so callers must treat every lookup as a possible miss.

## Consequences

Changing speed or voice correctly misses cache. Agents must update the key helper when a setting becomes audible.

## Alternatives

- Text-only hash — rejected (wrong-language collisions).
- Always regenerate — rejected for long stories and resume.
