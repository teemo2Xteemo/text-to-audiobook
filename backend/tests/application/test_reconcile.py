"""Work whose queue entry was lost runs again without a worker restart."""

from __future__ import annotations

import asyncio
import fcntl
from dataclasses import replace
from pathlib import Path

import pytest

from app.domain.chapters import ChapterRequest
from app.domain.jobs import Job, JobStatus, QueueTask
from app.infrastructure.chapter_requests_fs import FilesystemChapterRequests
from tests.application.test_m4b_export import _ID, _World
from tests.application.test_pipeline import _job


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(tmp_path, monkeypatch)


def _save(world: _World, **changes: object) -> Job:
    job = _job(id=_ID, **changes)
    asyncio.run(world.disk.save_job(job))
    return job


def _sweep(world: _World, times: int = 1) -> None:
    lost: frozenset[str] = frozenset()
    for _ in range(times):
        lost = asyncio.run(world.service.reconcile(lost))


def test_queued_job_without_a_queue_entry_is_queued_again(world: _World) -> None:
    queued = _save(world, status=JobStatus.QUEUED)
    _sweep(world, 2)
    assert world.queue.job_ids == [_ID]
    # Losing the queue entry is not a crash of the job.
    assert asyncio.run(world.disk.get_job(_ID)) == queued


def test_one_sweep_only_notes_the_job(world: _World) -> None:
    """A job is saved shortly before it is queued, and a worker takes it off the queue early."""
    _save(world, status=JobStatus.QUEUED)
    _sweep(world, 1)
    assert world.queue.job_ids == []


def test_job_that_is_still_queued_or_running_is_left_alone(world: _World) -> None:
    _save(world, status=JobStatus.GENERATING_AUDIO)
    world.queue.live = {(QueueTask.PROCESS, _ID)}
    _sweep(world, 3)
    assert world.queue.job_ids == []


def test_locked_job_is_left_alone(world: _World) -> None:
    """After a Redis flush the run is no longer in Redis but still works."""
    _save(world, status=JobStatus.GENERATING_AUDIO)
    with (world.workspace / ".lock").open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        _sweep(world, 3)
    assert world.queue.job_ids == []


def test_crashed_run_counts_as_a_recovery_attempt(world: _World) -> None:
    _save(world, status=JobStatus.GENERATING_AUDIO)
    _sweep(world, 2)
    assert world.queue.job_ids == [_ID]
    job = asyncio.run(world.disk.get_job(_ID))
    assert job is not None and job.recovery_attempts == 1


def test_yielded_run_is_continued_and_not_counted_as_a_crash(world: _World) -> None:
    _save(world, status=JobStatus.GENERATING_AUDIO)
    job = asyncio.run(world.disk.get_job(_ID))
    assert job is not None
    asyncio.run(world.disk.save_job(replace(job, continue_requested=True)))
    _sweep(world, 2)
    job = asyncio.run(world.disk.get_job(_ID))
    assert world.queue.job_ids == [_ID]
    assert job is not None
    assert (job.run_count, job.recovery_attempts, job.continue_requested) == (1, 0, False)


@pytest.mark.parametrize("status", [JobStatus.COMPLETED, JobStatus.FAILED])
def test_finished_job_without_waiting_work_is_left_alone(world: _World, status: JobStatus) -> None:
    _save(world, status=status)
    _sweep(world, 3)
    assert (world.queue.job_ids, world.queue.chapter_job_ids, world.queue.m4b_job_ids) == (
        [],
        [],
        [],
    )


def test_lost_chapter_retry_is_queued_again(world: _World) -> None:
    FilesystemChapterRequests(world.workspace).save(ChapterRequest(ordinal=2))
    world.queue.live = {(QueueTask.CHAPTERS, _ID)}
    _sweep(world, 2)
    assert world.queue.chapter_job_ids == []
    world.queue.live = set()
    _sweep(world, 2)
    assert world.queue.chapter_job_ids == [_ID]


def test_lost_m4b_build_is_queued_again(world: _World) -> None:
    world.request()
    world.queue.m4b_job_ids.clear()
    world.queue.live = {(QueueTask.M4B, _ID)}
    _sweep(world, 2)
    assert world.queue.m4b_job_ids == []
    world.queue.live = set()
    _sweep(world, 2)
    assert world.queue.m4b_job_ids == [_ID]


def test_one_unreadable_job_does_not_stop_the_others(world: _World, tmp_path: Path) -> None:
    broken = tmp_path / "jobs" / "00000000-0000-0000-0000-000000000000"
    broken.mkdir()
    (broken / "status.json").write_text("{")
    _save(world, status=JobStatus.QUEUED)
    _sweep(world, 2)
    assert world.queue.job_ids == [_ID]
