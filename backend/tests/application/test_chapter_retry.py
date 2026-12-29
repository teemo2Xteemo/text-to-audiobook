"""Retry or regenerate one chapter of a finished or failed job."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.application.jobs import JobService
from app.application.pipeline.orchestrator import PipelineOrchestrator
from app.config.settings import Settings
from app.domain.errors import DomainError, ErrorType
from app.domain.jobs import Job, JobMode, JobStatus
from app.domain.retry import RetryPolicy
from app.infrastructure.chapter_manifest_fs import FilesystemChapterManifest
from app.infrastructure.chapter_requests_fs import FilesystemChapterRequests
from app.infrastructure.checkpoint_fs import CheckpointFilesystem
from app.infrastructure.fs_storage import FilesystemJobStorage
from app.infrastructure.job_store import DualWriteJobStore
from app.workers import chapter_runner, rq_failure, runner
from tests.application.test_chapter_failure import _FailingTranslation, _FailingTTS, _story
from tests.application.test_pipeline import _job, _orchestrator, _pipeline_cache
from tests.fakes import InMemoryJobStore, InMemoryQueue

_ID = "11111111-1111-1111-1111-111111111111"


class _World:
    """The service, the worker entry points, and one job on disk, with fake providers."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, job: Job, **built) -> None:  # type: ignore[no-untyped-def]
        self.tmp_path = tmp_path
        self.workspace = tmp_path / "jobs" / job.id
        self.disk = FilesystemJobStorage(tmp_path)
        self.store = DualWriteJobStore(self.disk, InMemoryJobStore())
        self.queue = InMemoryQueue()
        self.service = JobService(
            jobs=self.store,
            source_storage=self.disk,
            queue=self.queue,
            output_bitrate_kbps=128,
            storage_path=tmp_path,
            disk_jobs=self.disk,
            chapter_manifest_factory=FilesystemChapterManifest,
            chapter_requests_factory=FilesystemChapterRequests,
            checkpoint_storage_factory=CheckpointFilesystem,
        )
        self.audio = None
        settings = Settings(_env_file=None, storage_path=tmp_path)

        max_chars = built.pop("max_chars", 500)

        def _build(*_args: object, **_kwargs: object):  # type: ignore[no-untyped-def]
            made = _orchestrator(
                tmp_path,
                job=job,
                languages=["en-US", "ko-KR"],
                jobs=self.store,  # type: ignore[arg-type]
                max_chars=max_chars,
                retry_policy=RetryPolicy(max_attempts=1, backoff_seconds=0),
                continue_past_failed_chapters=True,
                audio=self.audio,
                **built,
            )
            self.audio = made[6]
            return made[0]

        for module in (runner, chapter_runner):
            monkeypatch.setattr(module, "Settings", lambda **_: settings)
            monkeypatch.setattr(module, "build_orchestrator", _build)
            monkeypatch.setattr(module, "build_job_service", lambda _s: self.service)

    def start(self, job: Job, text: str) -> Job:
        asyncio.run(self.disk.write_source(job.id, text))
        asyncio.run(self.store.save(job))
        runner.process_job(job.id)
        return self.job()

    def job(self) -> Job:
        job = asyncio.run(self.disk.get_job(_ID))
        assert job is not None
        return job

    def retry(self, ordinal: int, **kwargs: object) -> None:
        asyncio.run(self.service.retry_chapter(_ID, ordinal, **kwargs))  # type: ignore[arg-type]

    def work(self) -> None:
        chapter_runner.process_chapters(_ID)

    def chapter(self, ordinal: int):  # type: ignore[no-untyped-def]
        manifest = FilesystemChapterManifest(self.workspace).load()
        assert manifest is not None
        record = manifest.by_ordinal(ordinal)
        assert record is not None
        return record

    def waiting(self) -> list[int]:
        return [item.ordinal for item in FilesystemChapterRequests(self.workspace).list()]


def _narrate(**overrides: object) -> Job:
    return _job(
        source_language="en-US",
        target_language="en-US",
        mode=JobMode.NARRATE,
        voice="voice-en-US",
        **overrides,
    )


class _CountedTTS(_FailingTTS):
    """Every call writes different bytes, so a new reading is visible in the files."""

    async def synthesize(self, text, language, voice, settings):  # type: ignore[no-untyped-def]
        artifact = await super().synthesize(text, language, voice, settings)
        artifact.path.write_bytes(f"take{len(self.calls)};".encode())
        return artifact


def test_retrying_the_last_failed_chapter_finishes_the_book(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tts = _CountedTTS(tmp_path, "Bravo")
    world = _World(tmp_path, monkeypatch, _narrate(), tts=tts)
    assert world.start(_narrate(), _story(3)).status is JobStatus.FAILED
    tts.bad.clear()
    tts.calls.clear()

    world.retry(2)
    assert world.queue.chapter_job_ids == [_ID]
    assert world.waiting() == [2]
    world.work()

    assert world.waiting() == []
    assert world.chapter(2).status.value == "ready"
    assert len(tts.calls) == 1
    # Every chapter is ready now, so the book is queued for its merge.
    assert world.job().status is JobStatus.QUEUED
    runner.process_job(_ID)
    assert world.job().status is JobStatus.COMPLETED
    assert len(tts.calls) == 1


def test_a_chapter_that_fails_again_keeps_the_job_failed_with_a_new_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tts = _CountedTTS(tmp_path, "Alpha", "Charlie")
    world = _World(tmp_path, monkeypatch, _narrate(), tts=tts)
    assert world.start(_narrate(), _story(4)).message == "2 of 4 chapters failed: tts failed"
    tts.bad = {"Charlie"}
    world.retry(1)
    world.retry(3)
    world.work()

    assert world.waiting() == []
    assert world.chapter(1).status.value == "ready"
    assert world.chapter(3).status.value == "failed"
    job = world.job()
    assert job.status is JobStatus.FAILED
    assert job.message == "1 of 4 chapters failed: tts failed"


def test_regenerate_rereads_one_chapter_of_a_completed_book(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tts = _CountedTTS(tmp_path)
    cache = _pipeline_cache(tmp_path)
    world = _World(tmp_path, monkeypatch, _narrate(), tts=tts, artifact_cache=cache)
    assert world.start(_narrate(), _story(3)).status is JobStatus.COMPLETED
    before = [(world.workspace / f"chapters/000{n}.mp3").read_bytes() for n in (1, 2, 3)]
    # Clean-up may already have removed every chunk file.
    for path in (world.workspace / "audio").iterdir():
        path.unlink()

    world.retry(2, force=True)
    world.work()

    after = [(world.workspace / f"chapters/000{n}.mp3").read_bytes() for n in (1, 2, 3)]
    assert (after[0], after[2]) == (before[0], before[2])
    assert after[1] == b"take4;"  # Not the cached take 2.
    assert (world.workspace / "output.mp3").read_bytes() == b"".join(after)
    assert world.job().status is JobStatus.COMPLETED
    assert world.chapter(2).generation == 2
    assert world.chapter(1).generation == 1


def test_a_failed_regenerate_keeps_the_old_audio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tts = _CountedTTS(tmp_path)
    world = _World(tmp_path, monkeypatch, _narrate(), tts=tts)
    world.start(_narrate(), _story(2))
    chapter = world.workspace / "chapters/0001.mp3"
    output = (world.workspace / "output.mp3").read_bytes()
    before = chapter.read_bytes()
    tts.bad = {"Alpha"}
    world.retry(1, force=True)
    world.work()

    record = world.chapter(1)
    assert record.status.value == "ready"
    assert record.error_type == ErrorType.TTS_FAILED.value
    assert record.generation == 1
    assert chapter.read_bytes() == before
    assert (world.workspace / "output.mp3").read_bytes() == output
    assert world.job().status is JobStatus.COMPLETED

    # Another chapter must not pull the half-made audio of chapter 1 into the book.
    world.retry(2, force=True)
    world.work()
    assert (world.workspace / "output.mp3").read_bytes() == before + b"take4;"


def test_retranslate_asks_the_translator_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _job(mode=JobMode.TRANSLATE)
    translation = _FailingTranslation()
    cache = _pipeline_cache(tmp_path)
    world = _World(
        tmp_path,
        monkeypatch,
        job,
        tts=_CountedTTS(tmp_path),
        translation=translation,
        artifact_cache=cache,
    )
    world.start(job, _story(2))
    calls = len(translation.calls)
    world.retry(1, force=True)
    world.work()
    assert len(translation.calls) == calls
    world.retry(1, force=True, retranslate=True)
    world.work()
    assert len(translation.calls) == calls + 1
    assert world.chapter(1).generation == 3


def test_retry_rejects_what_it_cannot_do(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(tmp_path, monkeypatch, _narrate(), tts=_CountedTTS(tmp_path))
    done = world.start(_narrate(), _story(2))

    def _message(ordinal: int) -> str:
        with pytest.raises(DomainError) as caught:
            world.retry(ordinal)
        return caught.value.message

    assert _message(1) == "chapter is already ready"
    assert _message(9) == "chapter not found"
    asyncio.run(world.store.save(replace(done, status=JobStatus.GENERATING_AUDIO)))
    assert _message(1) == "job is still running"
    assert world.waiting() == []


def test_whole_job_retry_waits_for_a_chapter_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tts = _CountedTTS(tmp_path, "Bravo")
    world = _World(tmp_path, monkeypatch, _narrate(), tts=tts)
    world.start(_narrate(), _story(3))
    world.retry(2)
    with pytest.raises(DomainError) as caught:
        asyncio.run(world.service.retry(_ID))
    assert caught.value.message == "a chapter is still being generated"


def test_boot_puts_a_lost_chapter_retry_back_on_the_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tts = _CountedTTS(tmp_path, "Bravo")
    world = _World(tmp_path, monkeypatch, _narrate(), tts=tts)
    world.start(_narrate(), _story(3))
    world.retry(2)
    world.queue.chapter_job_ids.clear()
    asyncio.run(world.service.recover_in_progress())
    assert world.queue.chapter_job_ids == [_ID]


def test_a_chapter_longer_than_one_run_continues_without_the_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = "One Alpha sentence here. Two Alpha sentence here. Three Alpha sentence here."
    tts = _CountedTTS(tmp_path)
    world = _World(
        tmp_path,
        monkeypatch,
        _narrate(),
        tts=tts,
        artifact_cache=_pipeline_cache(tmp_path),
        max_chars=30,
    )
    world.start(_narrate(), text)
    first = len(tts.calls)
    assert first > 1
    world.retry(1, force=True)

    # The first run spends its budget after one new chunk.
    def _exhausted(_self: PipelineOrchestrator) -> bool:
        return len(tts.calls) == first + 1 and len(world.queue.chapter_job_ids) == 1

    monkeypatch.setattr(PipelineOrchestrator, "_budget_exhausted", _exhausted)
    world.work()
    assert world.waiting() == [1]
    assert len(world.queue.chapter_job_ids) == 2
    assert world.chapter(1).status.value == "ready"
    world.work()
    assert world.waiting() == []
    assert len(tts.calls) == first * 2
    assert world.chapter(1).generation == 2


class _Killed(BaseException):
    """Stands in for a worker that dies, which no provider wrapper may swallow."""


def test_a_chapter_that_keeps_killing_the_worker_is_given_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Kill(_CountedTTS):
        async def synthesize(self, text, language, voice, settings):  # type: ignore[no-untyped-def]
            if "Bravo" in text:
                raise _Killed
            return await super().synthesize(text, language, voice, settings)

    tts = _CountedTTS(tmp_path, "Bravo")
    world = _World(tmp_path, monkeypatch, _narrate(), tts=tts)
    world.start(_narrate(), _story(3))
    tts.__class__ = _Kill
    world.retry(2)
    for _ in range(3):
        with pytest.raises(_Killed):
            world.work()
    world.work()
    assert world.waiting() == []
    record = world.chapter(2)
    assert record.status.value == "failed"
    assert record.error_type == ErrorType.WORKER_FAILED.value


def _crash_until_quiet(world: _World, monkeypatch: pytest.MonkeyPatch, limit: int = 20) -> int:
    """Run the task the way RQ does: a crash calls the failure hook with that task's meta."""
    monkeypatch.setattr(rq_failure, "Settings", lambda: None)
    monkeypatch.setattr(rq_failure, "build_job_service", lambda _s: world.service)
    for runs in range(1, limit + 1):
        queued = len(world.queue.chapter_job_ids)
        task = SimpleNamespace(args=(_ID,), kwargs={}, meta=world.queue.chapter_meta)
        try:
            world.work()
        except (DomainError, _Killed) as exc:
            rq_failure.handle_chapters_failure(task, None, type(exc), exc, None)
        if len(world.queue.chapter_job_ids) == queued:
            return runs
    return limit


def test_a_run_that_cannot_count_itself_is_not_queued_forever(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _World(tmp_path, monkeypatch, _narrate(), tts=_CountedTTS(tmp_path, "Bravo"))
    world.start(_narrate(), _story(3))
    world.retry(2)

    def _full(*_args: object) -> None:
        raise DomainError(ErrorType.STORAGE_FAILED, "failed to save chapter retry")

    monkeypatch.setattr(FilesystemChapterRequests, "save", _full)
    assert _crash_until_quiet(world, monkeypatch) <= 5
    assert world.waiting() == []
    assert world.chapter(2).error_type == ErrorType.WORKER_FAILED.value


def test_a_deadly_chapter_does_not_use_up_the_attempts_of_the_next_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Kill(_CountedTTS):
        async def synthesize(self, text, language, voice, settings):  # type: ignore[no-untyped-def]
            if "Bravo" in text:
                raise _Killed
            return await super().synthesize(text, language, voice, settings)

    tts = _CountedTTS(tmp_path, "Bravo")
    world = _World(tmp_path, monkeypatch, _narrate(), tts=tts)
    world.start(_narrate(), _story(3))
    tts.__class__ = _Kill
    world.retry(2)
    world.retry(3, force=True)
    assert _crash_until_quiet(world, monkeypatch) < 20
    assert world.waiting() == []
    assert world.chapter(2).status.value == "failed"
    assert world.chapter(3).generation == 2


def test_a_failed_merge_is_retried_without_reading_the_chapter_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tts = _CountedTTS(tmp_path)
    world = _World(tmp_path, monkeypatch, _narrate(), tts=tts)
    world.start(_narrate(), _story(2))
    real = PipelineOrchestrator._merge

    async def _broken(*_args: object) -> None:
        raise DomainError(ErrorType.AUDIO_PROCESSING_FAILED, "audio merge failed")

    monkeypatch.setattr(PipelineOrchestrator, "_merge", _broken)
    world.retry(1, force=True)
    world.work()
    assert world.chapter(1).status.value == "ready"
    assert world.chapter(1).merge_failed
    calls = len(tts.calls)

    monkeypatch.setattr(PipelineOrchestrator, "_merge", real)
    world.retry(1)
    world.work()
    assert len(tts.calls) == calls
    assert world.chapter(1).generation == 2
    assert not world.chapter(1).merge_failed
    assert world.chapter(1).error_type is None
    files = [(world.workspace / f"chapters/000{n}.mp3").read_bytes() for n in (1, 2)]
    assert (world.workspace / "output.mp3").read_bytes() == b"".join(files)


def test_regenerate_leaves_no_chunk_audio_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tts = _CountedTTS(tmp_path)
    world = _World(tmp_path, monkeypatch, _narrate(), tts=tts, prune_chunk_audio=True)
    world.start(_narrate(), _story(3))
    assert not list((world.workspace / "audio").glob("chunk-*"))
    world.retry(2, force=True)
    world.work()
    assert world.chapter(2).generation == 2
    assert not list((world.workspace / "audio").glob("chunk-*"))
    files = [(world.workspace / f"chapters/000{n}.mp3").read_bytes() for n in (1, 2, 3)]
    assert (world.workspace / "output.mp3").read_bytes() == b"".join(files)
