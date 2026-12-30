from __future__ import annotations

import json
from pathlib import Path

import fakeredis
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.config.settings import Settings
from app.workers import reconciler
from app.workers.reconciler import Lease, Reconciler


class _Service:
    def __init__(self) -> None:
        self.seen: list[frozenset[str]] = []
        self.error: Exception | None = None

    async def reconcile(self, suspects: frozenset[str]) -> frozenset[str]:
        self.seen.append(suspects)
        if self.error is not None:
            raise self.error
        return frozenset({"job"})


def _reconciler(redis: fakeredis.FakeRedis, service: _Service, *, ttl: int = 60) -> Reconciler:
    return Reconciler(lambda: service, Lease(redis, ttl_seconds=ttl))  # type: ignore[arg-type,return-value]


def test_a_sweep_gets_the_suspects_of_the_previous_one() -> None:
    service = _Service()
    worker = _reconciler(fakeredis.FakeRedis(), service)
    worker.sweep()
    worker.sweep()
    assert service.seen == [frozenset(), frozenset({"job"})]


def test_only_one_worker_sweeps() -> None:
    redis, first, second = fakeredis.FakeRedis(), _Service(), _Service()
    leader, follower = _reconciler(redis, first), _reconciler(redis, second)
    for _ in range(3):
        leader.sweep()
        follower.sweep()
    assert (len(first.seen), len(second.seen)) == (3, 0)


def test_another_worker_takes_over_when_the_lease_is_gone() -> None:
    redis, first, second = fakeredis.FakeRedis(), _Service(), _Service()
    leader, follower = _reconciler(redis, first), _reconciler(redis, second)
    leader.sweep()
    redis.flushall()
    follower.sweep()
    leader.sweep()
    assert (len(first.seen), len(second.seen)) == (1, 1)


def test_lease_expires_when_its_worker_dies() -> None:
    redis = fakeredis.FakeRedis()
    Lease(redis, ttl_seconds=60).hold()
    [key] = redis.keys()
    assert 0 < redis.ttl(key) <= 60


def test_failed_sweep_does_not_end_the_reconciler() -> None:
    service = _Service()
    worker = _reconciler(fakeredis.FakeRedis(), service)
    service.error = RedisConnectionError("down")
    worker.sweep()
    service.error = None
    worker.sweep()
    assert len(service.seen) == 2


def test_zero_interval_turns_the_reconciler_off(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, storage_path=tmp_path, reconcile_interval_seconds=0)
    assert reconciler.start(settings) is None


def test_started_process_requeues_a_lost_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """The real child process, with a service that only records its calls."""

    class _Recording(_Service):
        async def reconcile(self, suspects: frozenset[str]) -> frozenset[str]:
            with (tmp_path / "sweeps").open("a") as out:
                out.write(json.dumps(sorted(suspects)) + "\n")
            return frozenset({"job"})

    monkeypatch.setattr(reconciler, "build_job_service", lambda _settings: _Recording())
    monkeypatch.setattr(
        reconciler.Redis, "from_url", staticmethod(lambda _url: fakeredis.FakeRedis())
    )
    settings = Settings(_env_file=None, storage_path=tmp_path, reconcile_interval_seconds=1)
    process = reconciler.start(settings)
    assert process is not None
    process.join(timeout=3)
    assert process.is_alive()
    process.terminate()
    process.join(timeout=5)
    assert not process.is_alive()
    assert (tmp_path / "sweeps").read_text().splitlines()[:2] == ["[]", '["job"]']
