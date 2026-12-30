"""``JOB_TTL_DAYS``: old finished jobs go, everything still in use stays."""

from __future__ import annotations

import asyncio
import fcntl
import os
import time
from pathlib import Path

import pytest

from app.domain.chapters import ChapterRequest
from app.domain.jobs import JobStatus
from app.domain.m4b import M4bState, M4bStatus
from app.infrastructure.chapter_requests_fs import FilesystemChapterRequests
from app.infrastructure.m4b_state_fs import FilesystemM4bState
from tests.application.test_m4b_export import _ID, _World
from tests.application.test_pipeline import _job

_DAY = 86_400


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(tmp_path, monkeypatch)


def _age(world: _World, days: float) -> None:
    then = time.time() - days * _DAY
    for path in world.workspace.rglob("*"):
        if path.is_file():
            os.utime(path, (then, then))


def _expire(world: _World) -> list[str]:
    return asyncio.run(world.service.delete_expired(7 * _DAY))


@pytest.mark.parametrize("status", [JobStatus.COMPLETED, JobStatus.FAILED])
def test_old_finished_job_is_deleted(world: _World, status: JobStatus) -> None:
    asyncio.run(world.disk.save_job(_job(id=_ID, status=status)))
    _age(world, 8)
    assert _expire(world) == [_ID]
    assert not world.workspace.exists()


def test_recent_job_is_kept(world: _World) -> None:
    _age(world, 6)
    assert _expire(world) == []


def test_recent_chapter_retry_keeps_an_old_job(world: _World) -> None:
    _age(world, 8)
    os.utime(world.workspace / "chapters.json")
    assert _expire(world) == []


def test_unfinished_job_is_kept_however_old(world: _World) -> None:
    asyncio.run(world.disk.save_job(_job(id=_ID, status=JobStatus.QUEUED)))
    _age(world, 400)
    assert _expire(world) == []


def test_running_job_is_kept(world: _World) -> None:
    lock = world.workspace / ".lock"
    lock.touch()
    _age(world, 8)
    with lock.open("r+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        assert _expire(world) == []
    assert _expire(world) == [_ID]


def test_waiting_chapter_retry_keeps_the_job(world: _World) -> None:
    FilesystemChapterRequests(world.workspace).save(ChapterRequest(ordinal=2))
    _age(world, 8)
    assert _expire(world) == []


def test_running_export_keeps_the_job(world: _World) -> None:
    FilesystemM4bState(world.workspace).save(M4bState(status=M4bStatus.BUILDING))
    _age(world, 8)
    assert _expire(world) == []
