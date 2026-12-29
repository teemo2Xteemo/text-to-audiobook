"""Redis metadata and LRU index for the filesystem artifact cache.

Blobs stay on disk (ADR 0006). Redis only remembers their size and last use, so it can
be empty, restarted or down: the cache keeps working and cleanup rebuilds the index.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from redis import Redis
from redis.exceptions import RedisError

from app.domain.cache import CACHE_OPERATIONS, CacheStats
from app.infrastructure.artifact_cache_fs import FilesystemArtifactCache

logger = logging.getLogger(__name__)

STATS_KEY = "cache:stats"
CLEANUP_KEY = "cache:cleanup:recent"
_BATCH = 500


def meta_key(operation: str, key: str) -> str:
    return f"cache:meta:{operation}:{key}"


def lru_key(operation: str) -> str:
    return f"cache:lru:{operation}"


@dataclass(frozen=True)
class CacheEntry:
    operation: str
    key: str
    size_bytes: int
    last_accessed_at: float


class RedisCacheIndex:
    """``record_*`` and ``stats`` never raise. The cleanup methods let RedisError out."""

    def __init__(
        self,
        client: Redis,
        *,
        ttl_seconds: int,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """``client`` must decode responses. ``ttl_seconds`` 0 keeps metadata forever."""
        self._client = client
        self._ttl = ttl_seconds
        self._clock = clock

    def record_put(self, operation: str, key: str, size_bytes: int) -> None:
        try:
            self._write(operation, key, size_bytes, hit_count=0)
        except RedisError:
            self._warn(operation)

    def record_hit(self, operation: str, key: str, size_bytes: int) -> None:
        now = self._clock()
        name = meta_key(operation, key)
        try:
            self._client.hincrby(STATS_KEY, "hits", 1)
            if not self._client.exists(name):
                # Redis lost this entry (restart, expiry) while the blob survived.
                self._write(operation, key, size_bytes, hit_count=1)
                return
            pipe = self._client.pipeline()
            pipe.hset(name, "last_accessed_at", now)
            pipe.hincrby(name, "hit_count", 1)
            if self._ttl:
                pipe.expire(name, self._ttl)
            pipe.zadd(lru_key(operation), {key: now})
            pipe.execute()
        except RedisError:
            self._warn(operation)

    def record_miss(self, operation: str) -> None:
        try:
            self._client.hincrby(STATS_KEY, "misses", 1)
        except RedisError:
            self._warn(operation)

    def stats(self) -> CacheStats | None:
        """Current totals, or ``None`` when Redis cannot answer."""
        try:
            raw = self._client.hgetall(STATS_KEY)
            files = sum(int(self._client.zcard(lru_key(op))) for op in CACHE_OPERATIONS)
        except RedisError:
            return None
        return CacheStats(
            files=files,
            size_bytes=max(0, int(raw.get("bytes", 0))),
            hits=int(raw.get("hits", 0)),
            misses=int(raw.get("misses", 0)),
        )

    def last_access(self) -> dict[tuple[str, str], float]:
        found: dict[tuple[str, str], float] = {}
        for operation in CACHE_OPERATIONS:
            for key, score in self._client.zrange(lru_key(operation), 0, -1, withscores=True):
                found[(operation, key)] = float(score)
        return found

    def adopt(self, entries: Iterable[CacheEntry]) -> None:
        """Index blobs Redis does not know, dated by their file time."""
        pipe = self._client.pipeline(transaction=False)
        for number, entry in enumerate(entries, start=1):
            self._queue_entry(pipe, entry, hit_count=0)
            if number % _BATCH == 0:
                pipe.execute()
        pipe.execute()

    def forget(self, keys: Iterable[tuple[str, str]]) -> None:
        pipe = self._client.pipeline(transaction=False)
        for number, (operation, key) in enumerate(keys, start=1):
            pipe.delete(meta_key(operation, key))
            pipe.zrem(lru_key(operation), key)
            if number % _BATCH == 0:
                pipe.execute()
        pipe.execute()

    def set_total_bytes(self, size_bytes: int) -> None:
        """Replace the running total with what cleanup measured on disk."""
        self._client.hset(STATS_KEY, "bytes", size_bytes)

    def claim_cleanup(self, interval_seconds: int) -> bool:
        """True for one caller per interval, across all workers."""
        return bool(self._client.set(CLEANUP_KEY, "1", nx=True, ex=interval_seconds))

    def _write(self, operation: str, key: str, size_bytes: int, *, hit_count: int) -> None:
        previous = self._client.hget(meta_key(operation, key), "size_bytes")
        pipe = self._client.pipeline()
        entry = CacheEntry(operation, key, size_bytes, self._clock())
        self._queue_entry(pipe, entry, hit_count=hit_count)
        pipe.hincrby(STATS_KEY, "bytes", size_bytes - int(previous or 0))
        pipe.execute()

    def _queue_entry(self, pipe: Redis, entry: CacheEntry, *, hit_count: int) -> None:
        name = meta_key(entry.operation, entry.key)
        pipe.hset(
            name,
            mapping={
                "size_bytes": entry.size_bytes,
                "created_at": entry.last_accessed_at,
                "last_accessed_at": entry.last_accessed_at,
                "hit_count": hit_count,
            },
        )
        if self._ttl:
            pipe.expire(name, self._ttl)
        pipe.zadd(lru_key(entry.operation), {entry.key: entry.last_accessed_at})

    @staticmethod
    def _warn(operation: str) -> None:
        logger.warning(
            "cache_index_unavailable",
            extra={"job_id": None, "chunk_id": None, "operation": operation},
        )


class IndexedArtifactCache:
    """``ArtifactCache`` that reports every lookup and write to the Redis index."""

    def __init__(self, blobs: FilesystemArtifactCache, index: RedisCacheIndex) -> None:
        self._blobs = blobs
        self._index = index

    def get(self, operation: str, key: str, destination: Path) -> bool:
        hit = self._blobs.get(operation, key, destination)
        if hit:
            self._index.record_hit(operation, key, destination.stat().st_size)
        else:
            self._index.record_miss(operation)
        return hit

    def put(self, operation: str, key: str, source: Path) -> None:
        size = source.stat().st_size if source.is_file() else 0
        self._blobs.put(operation, key, source)
        if size:
            self._index.record_put(operation, key, size)
