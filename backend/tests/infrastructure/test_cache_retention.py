"""Redis index, TTL/LRU eviction and reconciliation of the shared artifact cache."""

import os
from pathlib import Path

import fakeredis
import pytest
from redis import Redis
from redis.exceptions import ConnectionError as RedisConnectionError

from app.infrastructure.artifact_cache_fs import FilesystemArtifactCache
from app.infrastructure.artifact_cache_index import IndexedArtifactCache, RedisCacheIndex
from app.infrastructure.artifact_cache_retention import CacheRetention

DAY = 86_400
KEY_A, KEY_B, KEY_C = "a" * 64, "b" * 64, "c" * 64


class _Clock:
    def __init__(self, now: float = 1_000 * DAY) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class _Setup:
    def __init__(self, tmp_path: Path, *, ttl_days: int = 14, max_bytes: int = 0) -> None:
        self.tmp = tmp_path
        self.root = tmp_path / "cache"
        self.clock = _Clock()
        self.redis = fakeredis.FakeRedis(decode_responses=True)
        self.index = RedisCacheIndex(self.redis, ttl_seconds=ttl_days * DAY, clock=self.clock)
        self.cache = IndexedArtifactCache(FilesystemArtifactCache(self.root), self.index)
        self.retention = CacheRetention(
            self.root,
            self.index,
            ttl_seconds=ttl_days * DAY,
            max_bytes=max_bytes,
            clock=self.clock,
        )

    def put(self, key: str, size: int = 10, operation: str = "tts") -> None:
        source = self.tmp / "source.bin"
        source.write_bytes(b"x" * size)
        self.cache.put(operation, key, source)
        os.utime(self.root / operation / key, (self.clock.now, self.clock.now))

    def get(self, key: str, operation: str = "tts") -> bool:
        return self.cache.get(operation, key, self.tmp / "out.bin")

    def exists(self, key: str, operation: str = "tts") -> bool:
        return (self.root / operation / key).exists()


def test_put_and_get_record_metadata_and_lru_score(tmp_path: Path) -> None:
    setup = _Setup(tmp_path)
    created = setup.clock.now
    setup.put(KEY_A, size=10)
    setup.clock.now += 60
    assert setup.get(KEY_A) is True
    assert setup.get(KEY_A) is True

    meta = setup.redis.hgetall(f"cache:meta:tts:{KEY_A}")
    assert meta["size_bytes"] == "10"
    assert float(meta["created_at"]) == created
    assert float(meta["last_accessed_at"]) == created + 60
    assert meta["hit_count"] == "2"
    assert setup.redis.zscore("cache:lru:tts", KEY_A) == created + 60
    assert 0 < setup.redis.ttl(f"cache:meta:tts:{KEY_A}") <= 14 * DAY


def test_stats_count_files_bytes_hits_and_misses(tmp_path: Path) -> None:
    setup = _Setup(tmp_path)
    setup.put(KEY_A, size=10)
    setup.put(KEY_A, size=30)  # The same key again replaces the blob.
    setup.put(KEY_B, size=5, operation="translation")
    setup.get(KEY_A)
    setup.get(KEY_C)

    stats = setup.index.stats()
    assert stats is not None
    assert (stats.files, stats.size_bytes) == (2, 35)
    assert (stats.hits, stats.misses) == (1, 1)
    assert stats.hit_ratio == 0.5


def test_hit_on_a_blob_redis_forgot_is_indexed_again(tmp_path: Path) -> None:
    setup = _Setup(tmp_path)
    setup.put(KEY_A, size=10)
    setup.redis.flushall()
    assert setup.get(KEY_A) is True
    stats = setup.index.stats()
    assert stats is not None
    assert (stats.files, stats.size_bytes) == (1, 10)


def test_cache_works_when_redis_is_down(tmp_path: Path) -> None:
    setup = _Setup(tmp_path)

    class _Down:
        def __getattr__(self, name: str) -> object:
            raise RedisConnectionError("connection refused")

    down: Redis = _Down()  # type: ignore[assignment]
    index = RedisCacheIndex(down, ttl_seconds=DAY)
    cache = IndexedArtifactCache(FilesystemArtifactCache(setup.root), index)
    source = tmp_path / "in.bin"
    source.write_bytes(b"audio")
    cache.put("tts", KEY_A, source)
    assert cache.get("tts", KEY_A, tmp_path / "out.bin") is True
    assert cache.get("tts", KEY_B, tmp_path / "out.bin") is False
    assert index.stats() is None


def test_blobs_unused_for_the_ttl_expire(tmp_path: Path) -> None:
    setup = _Setup(tmp_path, ttl_days=14)
    setup.put(KEY_A)
    setup.put(KEY_B)
    setup.clock.now += 10 * DAY
    setup.get(KEY_B)
    setup.clock.now += 5 * DAY

    result = setup.retention.run()

    assert (result.expired, result.evicted) == (1, 0)
    assert not setup.exists(KEY_A)
    assert setup.exists(KEY_B)
    assert setup.redis.zscore("cache:lru:tts", KEY_A) is None
    assert not setup.redis.exists(f"cache:meta:tts:{KEY_A}")


def test_least_recently_used_blobs_go_first_across_operations(tmp_path: Path) -> None:
    setup = _Setup(tmp_path, max_bytes=20)
    setup.put(KEY_A, size=10, operation="translation")
    setup.clock.now += 1
    setup.put(KEY_B, size=10)
    setup.clock.now += 1
    setup.put(KEY_C, size=10)
    setup.clock.now += 1
    setup.get(KEY_A, operation="translation")

    result = setup.retention.run()

    assert result.evicted == 1
    assert setup.exists(KEY_A, operation="translation")
    assert not setup.exists(KEY_B)
    assert setup.exists(KEY_C)
    assert (result.files, result.size_bytes) == (2, 20)
    stats = setup.index.stats()
    assert stats is not None
    assert (stats.files, stats.size_bytes) == (2, 20)


def test_zero_disables_the_quota_and_the_ttl(tmp_path: Path) -> None:
    setup = _Setup(tmp_path, ttl_days=0, max_bytes=0)
    setup.put(KEY_A, size=1000)
    setup.clock.now += 1000 * DAY
    result = setup.retention.run()
    assert (result.expired, result.evicted) == (0, 0)
    assert setup.exists(KEY_A)
    assert setup.redis.ttl(f"cache:meta:tts:{KEY_A}") == -1


def test_files_missing_from_redis_are_adopted_not_deleted(tmp_path: Path) -> None:
    setup = _Setup(tmp_path)
    setup.put(KEY_A, size=10)
    written = setup.clock.now
    setup.redis.flushall()
    setup.clock.now += DAY

    result = setup.retention.run()

    assert result.adopted == 1
    assert setup.exists(KEY_A)
    assert setup.redis.zscore("cache:lru:tts", KEY_A) == written
    assert setup.redis.hget(f"cache:meta:tts:{KEY_A}", "size_bytes") == "10"


def test_redis_entries_without_a_file_are_dropped(tmp_path: Path) -> None:
    setup = _Setup(tmp_path)
    setup.put(KEY_A, size=10)
    (setup.root / "tts" / KEY_A).unlink()

    result = setup.retention.run()

    assert result.dropped == 1
    assert setup.redis.zcard("cache:lru:tts") == 0
    assert not setup.redis.exists(f"cache:meta:tts:{KEY_A}")
    stats = setup.index.stats()
    assert stats is not None
    assert (stats.files, stats.size_bytes) == (0, 0)


def test_only_stale_temp_files_and_known_blobs_are_touched(tmp_path: Path) -> None:
    setup = _Setup(tmp_path, max_bytes=1)
    folder = setup.root / "tts"
    folder.mkdir(parents=True)
    stale = folder / f".{KEY_A}.dead.tmp"
    writing = folder / f".{KEY_B}.live.tmp"
    foreign = folder / "notes.txt"
    outside = tmp_path / "outside.bin"
    for path in (stale, writing, foreign, outside):
        path.write_bytes(b"data")
        os.utime(path, (setup.clock.now, setup.clock.now))
    os.utime(stale, (setup.clock.now - DAY, setup.clock.now - DAY))
    link = folder / KEY_C
    link.symlink_to(outside)

    setup.retention.run()

    assert not stale.exists()
    assert writing.exists()
    assert foreign.exists()
    assert outside.exists()
    assert link.is_symlink()


def test_empty_cache_directory_is_fine(tmp_path: Path) -> None:
    result = _Setup(tmp_path).retention.run()
    assert (result.files, result.size_bytes) == (0, 0)


def test_run_if_due_runs_once_per_interval(tmp_path: Path) -> None:
    setup = _Setup(tmp_path)
    assert setup.retention.run_if_due() is not None
    assert setup.retention.run_if_due() is None
    setup.redis.delete("cache:cleanup:recent")
    assert setup.retention.run_if_due() is not None


@pytest.mark.parametrize("method", ["run", "run_if_due"])
def test_cleanup_without_redis_changes_nothing(tmp_path: Path, method: str) -> None:
    """No access times means no safe order to evict in, so wait for Redis."""
    setup = _Setup(tmp_path, max_bytes=1)
    setup.put(KEY_A, size=10)

    def _down(*args: object, **kwargs: object) -> object:
        raise RedisConnectionError("connection refused")

    setup.redis.execute_command = _down  # type: ignore[method-assign]
    assert getattr(setup.retention, method)() is None
    assert setup.exists(KEY_A)
