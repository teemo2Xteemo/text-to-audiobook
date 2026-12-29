"""A run that could not be queued must leave the job in a state somebody can act on."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path

import pytest

from app.application.jobs import JobService
from app.domain.errors import DomainError, ErrorType
from app.domain.jobs import Job, JobStatus
from tests.application.test_edge_fallback import _failed, _service
from tests.fakes import FailingQueue

_RUNNING = replace(
    _failed(error=None, message=None, stage=None, status=JobStatus.GENERATING_AUDIO),
    progress_marker=5,
    run_count=2,
)


def _attempt(
    tmp_path: Path, job: Job, action: Callable[[JobService], Awaitable[object]]
) -> tuple[JobService, Job]:
    service, _, disk = _service(tmp_path)
    working = service._queue
    service._queue = FailingQueue()  # type: ignore[assignment]
    asyncio.run(disk.save_job(job))
    asyncio.run(disk.write_source(job.id, "story"))
    with pytest.raises(RuntimeError):
        asyncio.run(action(service))  # type: ignore[arg-type]
    service._queue = working
    saved = asyncio.run(disk.get_job(job.id))
    assert saved is not None
    return service, saved


def test_retry_keeps_the_failure_so_the_user_can_retry_again(tmp_path: Path) -> None:
    failed = _failed()
    service, saved = _attempt(tmp_path, failed, lambda s: s.retry(failed.id))
    assert saved == failed
    assert asyncio.run(service.retry(failed.id)).status is JobStatus.QUEUED


def test_continue_with_edge_stays_failed_on_edge_and_can_be_retried(tmp_path: Path) -> None:
    failed = _failed()
    service, saved = _attempt(tmp_path, failed, lambda s: s.continue_with_edge(failed.id))
    # The old audio is gone and the chapters say Edge, so the Edge pin has to stay.
    assert saved.status is JobStatus.FAILED
    assert (saved.error_type, saved.message) == (ErrorType.PROVIDER_RATE_LIMIT, failed.message)
    assert saved.tts_engine == "edge"
    assert asyncio.run(service.retry(failed.id)).tts_engine == "edge"


def test_yielded_run_still_asks_to_be_continued(tmp_path: Path) -> None:
    job = replace(_RUNNING, continue_requested=True)
    service, saved = _attempt(tmp_path, job, lambda s: s.continue_if_requested(job.id))
    assert saved == job
    continued = asyncio.run(service.continue_if_requested(job.id))
    assert continued is not None and continued.run_count == job.run_count + 1


def test_timed_out_run_is_not_marked_as_handled(tmp_path: Path) -> None:
    def _timeout(service: JobService) -> Awaitable[object]:
        return service.continue_after_timeout(_RUNNING.id, timeout_seconds=1, rq_job_id="rq-1")

    service, saved = _attempt(tmp_path, _RUNNING, _timeout)
    assert saved == _RUNNING


def test_failed_recovery_does_not_use_up_an_attempt(tmp_path: Path) -> None:
    _, saved = _attempt(tmp_path, _RUNNING, lambda s: s.recover_killed(_RUNNING.id))
    assert saved == _RUNNING


def test_rollback_leaves_a_job_alone_that_a_worker_already_changed(tmp_path: Path) -> None:
    """Redis can take the task and still lose the answer."""
    failed = _failed()
    service, _, disk = _service(tmp_path)
    asyncio.run(disk.save_job(failed))

    class _TakenThenLost(FailingQueue):
        async def enqueue(self, job_id: str, **_kwargs: object) -> None:
            job = await disk.get_job(job_id)
            assert job is not None
            await disk.save_job(replace(job, status=JobStatus.PARSING))
            raise DomainError(ErrorType.STORAGE_FAILED, "failed to enqueue job")

    service._queue = _TakenThenLost()  # type: ignore[assignment]
    with pytest.raises(DomainError):
        asyncio.run(service.retry(failed.id))
    saved = asyncio.run(disk.get_job(failed.id))
    assert saved is not None and saved.status is JobStatus.PARSING
