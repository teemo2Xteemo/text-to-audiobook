"""The worker keeps the shared cache in bounds without putting jobs at risk."""

import logging
from pathlib import Path

import pytest

from app.config import factory
from app.config.settings import Settings
from app.workers import cache_cleanup, runner


class _Retention:
    def __init__(self, error: Exception | None = None, result: object = None) -> None:
        self.calls: list[str] = []
        self._error = error
        self._result = result

    def run(self) -> object:
        self.calls.append("run")
        return self._result

    def run_if_due(self) -> None:
        self.calls.append("run_if_due")
        if self._error is not None:
            raise self._error


def _use(monkeypatch: pytest.MonkeyPatch, module: object, retention: _Retention) -> None:
    monkeypatch.setattr(module, "build_cache_retention", lambda _settings: retention)


def test_cleanup_runs_after_the_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []

    async def _process(job_id: str) -> None:
        order.append(job_id)

    class _Ordered(_Retention):
        def run_if_due(self) -> None:
            order.append("cleanup")

    monkeypatch.setattr(runner, "Settings", lambda: Settings(_env_file=None, storage_path=tmp_path))
    monkeypatch.setattr(runner, "_process_job_async", _process)
    _use(monkeypatch, factory, _Ordered())
    runner.process_job("job-1")
    assert order == ["job-1", "cleanup"]


def test_cleanup_error_does_not_fail_a_finished_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def _process(job_id: str) -> None:
        del job_id

    monkeypatch.setattr(runner, "Settings", lambda: Settings(_env_file=None, storage_path=tmp_path))
    monkeypatch.setattr(runner, "_process_job_async", _process)
    _use(monkeypatch, factory, _Retention(error=OSError("disk")))
    with caplog.at_level(logging.ERROR, logger="app.config.factory"):
        runner.process_job("job-1")
    assert any(record.message == "cache_cleanup_failed" for record in caplog.records)


def test_command_ignores_the_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    retention = _Retention(result=object())
    _use(monkeypatch, cache_cleanup, retention)
    assert cache_cleanup.main() == 0
    assert retention.calls == ["run"]


def test_command_reports_when_redis_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    _use(monkeypatch, cache_cleanup, _Retention(result=None))
    assert cache_cleanup.main() == 1
