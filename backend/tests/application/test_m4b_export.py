from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.application.jobs import JobService
from app.config.settings import Settings
from app.domain.chapters import ChapterManifest, ChapterRecord, ChapterStatus
from app.domain.errors import DomainError, ErrorType
from app.domain.jobs import Job, JobStatus
from app.infrastructure.chapter_manifest_fs import FilesystemChapterManifest
from app.infrastructure.chapter_requests_fs import FilesystemChapterRequests
from app.infrastructure.fake_audio import FakeAudioProcessor
from app.infrastructure.fs_storage import FilesystemJobStorage
from app.infrastructure.m4b_state_fs import FilesystemM4bState
from app.workers import m4b_runner, rq_failure
from tests.application.test_pipeline import _job
from tests.fakes import InMemoryQueue

_ID = "11111111-1111-1111-1111-111111111111"


class _World:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.workspace = tmp_path / "jobs" / _ID
        self.disk = FilesystemJobStorage(tmp_path)
        self.queue = InMemoryQueue()
        self.audio = FakeAudioProcessor()
        self.service = JobService(
            jobs=_Store(self.disk),  # type: ignore[arg-type]
            source_storage=self.disk,
            queue=self.queue,
            output_bitrate_kbps=128,
            storage_path=tmp_path,
            disk_jobs=self.disk,
            chapter_manifest_factory=FilesystemChapterManifest,
            chapter_requests_factory=FilesystemChapterRequests,
            m4b_state_factory=FilesystemM4bState,
        )
        settings = Settings(_env_file=None, storage_path=tmp_path)
        for module in (m4b_runner, rq_failure):
            monkeypatch.setattr(module, "Settings", lambda **_: settings)
            monkeypatch.setattr(module, "build_job_service", lambda _s: self.service)
        monkeypatch.setattr(m4b_runner, "build_audio_processor", lambda _s: self.audio)
        asyncio.run(self.disk.save_job(_job(status=JobStatus.COMPLETED)))
        self.save_chapters(ChapterStatus.READY)

    def save_chapters(self, second: ChapterStatus, *, generation: int = 1) -> None:
        records = [
            ChapterRecord(
                ordinal=ordinal,
                kind="chapter",
                chapter_number=ordinal,
                title_source="",
                title=title,
                chunk_first=ordinal,
                chunk_last=ordinal,
                status=status,
                generation=generation,
                duration_ms=1500 * ordinal,
                size_bytes=3,
            )
            for ordinal, title, status in (
                (1, "Chương 1: Dawn", ChapterStatus.READY),
                (2, "Dusk", second),
            )
        ]
        FilesystemChapterManifest(self.workspace).save(
            ChapterManifest(
                version=1, max_chars=1200, chapter_aware=True, detector="v2", chapters=records
            )
        )
        for ordinal in (1, 2):
            path = self.workspace / f"chapters/{ordinal:04d}.mp3"
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"ch" + str(ordinal).encode())

    def request(self):  # type: ignore[no-untyped-def]
        return asyncio.run(self.service.request_m4b(_ID))

    def view(self):  # type: ignore[no-untyped-def]
        return asyncio.run(self.service.m4b_view(_ID))


class _Store:
    def __init__(self, disk: FilesystemJobStorage) -> None:
        self._disk = disk

    async def save(self, job: Job) -> None:
        await self._disk.save_job(job)

    async def get(self, job_id: str) -> Job | None:
        return await self._disk.get_job(job_id)

    async def delete(self, job_id: str) -> None:
        await self._disk.delete_job(job_id)


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(tmp_path, monkeypatch)


def test_build_writes_one_file_with_a_marker_per_chapter(world: _World) -> None:
    assert world.view().status == "absent"
    assert world.request().status == "building"
    assert world.queue.m4b_job_ids == [_ID]
    m4b_runner.build_m4b(_ID)

    assert world.view().status == "ready"
    assert (world.workspace / "exports/book.m4b").read_bytes() == b"ch1ch2"
    (call,) = world.audio.m4b_calls
    assert [(mark.title, mark.start_ms, mark.end_ms) for mark in call] == [
        ("Chương 1: Dawn", 0, 1500),
        ("Dusk", 1500, 4500),
    ]


def test_second_request_does_not_build_twice(world: _World) -> None:
    world.request()
    world.request()
    assert world.queue.m4b_job_ids == [_ID]
    m4b_runner.build_m4b(_ID)
    assert world.request().status == "ready"
    assert world.queue.m4b_job_ids == [_ID]


def test_a_regenerated_chapter_makes_the_file_stale(world: _World) -> None:
    world.request()
    m4b_runner.build_m4b(_ID)
    world.save_chapters(ChapterStatus.READY, generation=2)
    assert world.view().status == "stale"
    assert world.request().status == "building"
    m4b_runner.build_m4b(_ID)
    assert world.view().status == "ready"


def test_every_chapter_has_to_be_ready(world: _World) -> None:
    world.save_chapters(ChapterStatus.FAILED)
    with pytest.raises(DomainError) as caught:
        world.request()
    assert caught.value.message == "not every chapter is ready"
    assert world.queue.m4b_job_ids == []


def test_a_failed_build_reports_why_and_can_be_repeated(world: _World) -> None:
    world.audio.m4b_error = DomainError(ErrorType.AUDIO_PROCESSING_FAILED, "ffmpeg failed")
    world.request()
    m4b_runner.build_m4b(_ID)
    view = world.view()
    assert (view.status, view.message) == ("failed", "ffmpeg failed")
    assert not (world.workspace / "exports/book.m4b").exists()
    world.audio.m4b_error = None
    assert world.request().status == "building"


def test_a_killed_build_is_marked_failed(world: _World) -> None:
    from types import SimpleNamespace

    world.request()
    rq_failure.handle_m4b_failure(SimpleNamespace(args=(_ID,)), None, None, None, None)
    assert world.view().status == "failed"


def test_boot_queues_an_unfinished_build_again(world: _World) -> None:
    world.request()
    world.queue.m4b_job_ids.clear()
    asyncio.run(world.service.recover_in_progress())
    assert world.queue.m4b_job_ids == [_ID]
