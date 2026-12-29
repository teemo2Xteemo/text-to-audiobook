import fakeredis
import pytest
from fastapi.testclient import TestClient

from app.domain.cache import CacheStats
from app.infrastructure.artifact_cache_index import RedisCacheIndex


class _Index:
    def __init__(self, stats: CacheStats | None) -> None:
        self._stats = stats

    def stats(self) -> CacheStats | None:
        return self._stats


def test_cache_health_reports_size_and_hit_ratio(client: TestClient) -> None:
    client.app.state.cache_index = _Index(  # type: ignore[attr-defined]
        CacheStats(files=3, size_bytes=300, hits=3, misses=1)
    )
    response = client.get("/health/cache")
    assert response.status_code == 200
    assert response.json() == {
        "available": True,
        "files": 3,
        "size_bytes": 300,
        "max_bytes": 10_737_418_240,
        "ttl_days": 14,
        "hits": 3,
        "misses": 1,
        "hit_ratio": 0.75,
    }


def test_cache_health_without_redis_is_still_ok(client: TestClient) -> None:
    client.app.state.cache_index = _Index(None)  # type: ignore[attr-defined]
    response = client.get("/health/cache")
    assert response.status_code == 200
    body = response.json()
    assert body["available"] is False
    assert body["files"] is None
    assert body["hit_ratio"] is None


def test_new_preview_is_indexed_and_triggers_cleanup(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Previews fill the shared cache too, even when no job ever runs."""
    redis = fakeredis.FakeRedis(decode_responses=True)
    index = RedisCacheIndex(redis, ttl_seconds=0)
    monkeypatch.setattr("app.config.factory.build_cache_index", lambda _settings: index)
    voice = client.get("/api/capabilities").json()["voices"][0]["id"]
    payload = {"text": "Hello there.", "voice": voice}

    assert client.post("/api/tts/preview", json=payload).status_code == 200
    stats = index.stats()
    assert stats is not None
    assert (stats.files, stats.hits) == (1, 0)
    assert redis.exists("cache:cleanup:recent")

    redis.delete("cache:cleanup:recent")
    assert client.post("/api/tts/preview", json=payload).status_code == 200
    stats = index.stats()
    assert stats is not None
    assert (stats.files, stats.hits) == (1, 1)
    # A hit adds nothing to the cache, so it does not start a cleanup.
    assert not redis.exists("cache:cleanup:recent")
