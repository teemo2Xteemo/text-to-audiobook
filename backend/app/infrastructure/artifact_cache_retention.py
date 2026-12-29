"""Keep the shared artifact cache inside its age limit and disk quota."""

from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from redis.exceptions import RedisError

from app.domain.cache import CACHE_OPERATIONS
from app.infrastructure.artifact_cache_index import CacheEntry, RedisCacheIndex

logger = logging.getLogger(__name__)

CLEANUP_INTERVAL_SECONDS = 900
# A blob copy takes seconds. A temp file this old belongs to a process that died.
_STALE_TEMP_SECONDS = 3600
_BLOB_NAME = re.compile(r"[0-9a-f]{64}")
_TEMP_NAME = re.compile(r"\.[0-9a-f]{64}\..+\.tmp")


@dataclass(frozen=True)
class CleanupResult:
    files: int
    size_bytes: int
    expired: int
    evicted: int
    adopted: int
    dropped: int


class CacheRetention:
    def __init__(
        self,
        root: Path,
        index: RedisCacheIndex,
        *,
        ttl_seconds: int,
        max_bytes: int,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """``ttl_seconds`` 0 never expires a blob. ``max_bytes`` 0 means no quota."""
        self._root = root
        self._index = index
        self._ttl = ttl_seconds
        self._max_bytes = max_bytes
        self._clock = clock

    def run_if_due(self) -> CleanupResult | None:
        """``run`` at most once per interval, however many workers call it."""
        try:
            if not self._index.claim_cleanup(CLEANUP_INTERVAL_SECONDS):
                return None
        except RedisError:
            self._skipped()
            return None
        return self.run()

    def run(self) -> CleanupResult | None:
        """Reconcile Redis with the disk, expire by age, then evict least recently used.

        The disk is the truth for what exists, Redis for when it was last used. Returns
        ``None`` without deleting any blob when Redis cannot be read. A blob removed while
        a job wants it is only a cache miss.
        """
        try:
            # Read Redis before the disk. A blob stored in between then looks unknown and
            # is adopted. The other order would drop it as an entry without a file.
            last_access = self._index.last_access()
            return self._clean(last_access)
        except RedisError:
            self._skipped()
            return None

    def _clean(self, last_access: dict[tuple[str, str], float]) -> CleanupResult:
        entries: list[CacheEntry] = []
        unknown: list[CacheEntry] = []
        for found in self._scan():
            used = last_access.pop((found.operation, found.key), None)
            if used is None:
                unknown.append(found)
                entries.append(found)
            else:
                entries.append(CacheEntry(found.operation, found.key, found.size_bytes, used))
        orphans = list(last_access)

        entries.sort(key=lambda entry: entry.last_accessed_at)
        total = sum(entry.size_bytes for entry in entries)
        cutoff = self._clock() - self._ttl if self._ttl else None
        removed: set[tuple[str, str]] = set()
        expired = evicted = 0
        for entry in entries:
            too_old = cutoff is not None and entry.last_accessed_at < cutoff
            over_quota = bool(self._max_bytes) and total > self._max_bytes
            if not too_old and not over_quota:
                break
            if not self._unlink(self._root / entry.operation / entry.key):
                continue
            total -= entry.size_bytes
            removed.add((entry.operation, entry.key))
            if too_old:
                expired += 1
            else:
                evicted += 1

        adopted = [entry for entry in unknown if (entry.operation, entry.key) not in removed]
        self._index.adopt(adopted)
        self._index.forget([*orphans, *removed])
        self._index.set_total_bytes(total)
        result = CleanupResult(
            files=len(entries) - len(removed),
            size_bytes=total,
            expired=expired,
            evicted=evicted,
            adopted=len(adopted),
            dropped=len(orphans),
        )
        logger.info("cache_cleanup", extra={"job_id": None, "chunk_id": None, **asdict(result)})
        return result

    def _scan(self) -> list[CacheEntry]:
        """Blobs on disk, dated by file time. Removes temp files a dead writer left."""
        found: list[CacheEntry] = []
        stale = self._clock() - _STALE_TEMP_SECONDS
        for operation in sorted(CACHE_OPERATIONS):
            folder = self._root / operation
            if not folder.is_dir():
                continue
            with os.scandir(folder) as items:
                for item in items:
                    try:
                        if not item.is_file(follow_symlinks=False):
                            continue
                        stat = item.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if _BLOB_NAME.fullmatch(item.name):
                        found.append(CacheEntry(operation, item.name, stat.st_size, stat.st_mtime))
                    elif _TEMP_NAME.fullmatch(item.name) and stat.st_mtime < stale:
                        self._unlink(folder / item.name)
        return found

    @staticmethod
    def _unlink(path: Path) -> bool:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning(
                "cache_unlink_failed",
                extra={"job_id": None, "chunk_id": None, "reason": type(exc).__name__},
            )
            return False
        return True

    @staticmethod
    def _skipped() -> None:
        logger.warning("cache_cleanup_skipped", extra={"job_id": None, "chunk_id": None})
