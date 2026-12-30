"""``docker compose up`` replaces a busy worker without losing its work."""

from __future__ import annotations

import os
import signal
from collections.abc import Generator
from pathlib import Path

import fakeredis
import pytest
from rq import Queue

from app.config.settings import Settings
from app.infrastructure import shutdown
from app.infrastructure.shutdown import DrainingWorker, stopping
from app.workers import runner


@pytest.fixture(autouse=True)
def _restore() -> Generator[None, None, None]:
    previous = signal.getsignal(signal.SIGUSR1)
    yield
    signal.signal(signal.SIGUSR1, previous)
    stopping._requested = False


def _worker() -> DrainingWorker:
    redis = fakeredis.FakeRedis()
    return DrainingWorker([Queue("jobs", connection=redis)], connection=redis)


def test_signal_sets_the_flag() -> None:
    stopping.listen()
    assert stopping.requested() is False
    os.kill(os.getpid(), signal.SIGUSR1)
    assert stopping.requested() is True


@pytest.mark.parametrize(("state", "expected"), [("busy", [(4242, signal.SIGUSR1)]), ("idle", [])])
def test_warm_shutdown_tells_the_running_task(
    state: str, expected: list[tuple[int, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(shutdown.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    worker = _worker()
    worker._horse_pid = 4242
    worker.set_state(state)
    called: list[str] = []
    worker.on_stop = lambda: called.append("stop")
    worker.handle_warm_shutdown_request()
    assert sent == expected
    assert called == ["stop"]


def test_children_stop_with_the_main_worker_and_get_one_signal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second SIGTERM would make RQ kill the running task."""
    events: list[str] = []

    class _Process:
        def __init__(self, **_: object) -> None: ...

        def start(self) -> None: ...

        def is_alive(self) -> bool:
            return True

        def terminate(self) -> None:
            events.append("terminate")

        def join(self, timeout: float) -> None:
            events.append("join")

    def run_worker(_settings: Settings, on_stop: object) -> None:
        on_stop()  # type: ignore[operator]
        events.append("main task ends")

    monkeypatch.setattr(runner, "Process", _Process)
    monkeypatch.setattr(runner, "_run_worker", run_worker)
    runner._listen(Settings(_env_file=None, worker_concurrency=2))
    assert events == ["terminate", "main task ends", "join"]


@pytest.mark.parametrize(
    ("queues", "expected"),
    [("jobs,exports", ["recover", "clean", "watch", "listen"]), ("exports", ["listen"])],
)
def test_only_the_jobs_worker_recovers_and_cleans(
    queues: str, expected: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    settings = Settings(_env_file=None, storage_path=tmp_path, worker_queues=queues)

    async def recover(_settings: Settings) -> list[str]:
        events.append("recover")
        return []

    monkeypatch.setattr(runner, "Settings", lambda: settings)
    monkeypatch.setattr(runner, "_recover_async", recover)
    monkeypatch.setattr(runner, "clean_storage", lambda _s: events.append("clean"))
    monkeypatch.setattr(runner.reconciler, "start", lambda _s: events.append("watch"))
    monkeypatch.setattr(runner, "_listen", lambda _s: events.append("listen"))
    runner.boot()
    assert events == expected
