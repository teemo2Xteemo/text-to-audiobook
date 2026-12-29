"""Chunk audio is removed only once a completed job no longer needs it."""

from pathlib import Path

import pytest

from app.domain.chapters import ChapterStatus
from app.domain.errors import DomainError, ErrorType
from app.domain.jobs import Job, JobMode, JobStatus, OutputFormat
from app.infrastructure.chapter_manifest_fs import FilesystemChapterManifest
from app.infrastructure.fake_audio import FakeAudioProcessor
from app.providers.tts.fake import FakeTTSProvider
from tests.application.test_pipeline import _job, _orchestrator, _run, _voices_for
from tests.fakes import InMemoryJobStore

_STORY = "Chapter 1: Dawn\n\nThe sun rose.\n\nChapter 2: Dusk\n\nThe sun set."
_SRT = (
    "1\n00:00:01,000 --> 00:00:02,000\nHello there.\n\n"
    "2\n00:00:05,000 --> 00:00:06,000\nGoodbye now.\n"
)


def _narrate_job(**overrides: object) -> Job:
    values: dict[str, object] = {
        "source_language": "en-US",
        "target_language": "en-US",
        "mode": JobMode.NARRATE,
        "voice": "voice-en-US",
    }
    values.update(overrides)
    return _job(**values)


def _audio_files(workspace: Path) -> list[str]:
    return sorted(path.name for path in (workspace / "audio").glob("*"))


def test_completed_job_keeps_outputs_and_drops_chunk_audio(tmp_path: Path) -> None:
    job = _narrate_job()
    orchestrator, workspace, *_ = _orchestrator(
        tmp_path, job=job, languages=["en-US"], chapter_pause_ms=500, prune_chunk_audio=True
    )
    result = _run(orchestrator, job, workspace, text=_STORY)

    assert result.status is JobStatus.COMPLETED
    assert _audio_files(workspace) == []
    assert (workspace / "output.mp3").stat().st_size > 0
    assert (workspace / "chapters" / "0001.mp3").is_file()
    assert (workspace / "chapters" / "0002.mp3").is_file()
    assert (workspace / "chapters.json").is_file()
    assert (workspace / "checkpoint.jsonl").is_file()
    # The narrated text is small and lets a chapter be synthesized again.
    assert (workspace / "chunks" / "chunk-001.narrated.txt").is_file()


def test_timed_srt_job_drops_every_intermediate_audio_file(tmp_path: Path) -> None:
    job = _job(target_language="en-US", output_format=OutputFormat.WAV)
    audio = FakeAudioProcessor()
    # More than 3 s of drift, so the timeline also writes a tempo file.
    # The decoded copy has its own name: in a WAV job the raw voice file is chunk-001.wav.
    audio.set_duration("chunk-001.speech.wav", 9000)
    orchestrator, workspace, *_ = _orchestrator(
        tmp_path, job=job, languages=["en-US"], audio=audio, prune_chunk_audio=True
    )
    result = _run(orchestrator, job, workspace, text=_SRT)

    assert result.status is JobStatus.COMPLETED
    assert audio.tempo_calls
    assert _audio_files(workspace) == []
    assert (workspace / "output.wav").is_file()
    assert (workspace / "output.srt").is_file()


def test_pruning_can_be_turned_off(tmp_path: Path) -> None:
    job = _narrate_job()
    orchestrator, workspace, *_ = _orchestrator(
        tmp_path, job=job, languages=["en-US"], prune_chunk_audio=False
    )
    assert _run(orchestrator, job, workspace, text=_STORY).status is JobStatus.COMPLETED
    assert "chunk-001.normalized.mp3" in _audio_files(workspace)


def test_failed_job_keeps_chunk_audio_for_retry(tmp_path: Path) -> None:
    class _FailsOnSecondChunk(FakeTTSProvider):
        async def synthesize(self, text, language, voice, settings):  # type: ignore[no-untyped-def]
            if "set" in text:
                raise DomainError(ErrorType.TTS_FAILED, "tts failed")
            return await super().synthesize(text, language, voice, settings)

    job = _narrate_job()
    orchestrator, workspace, *_ = _orchestrator(
        tmp_path,
        job=job,
        languages=["en-US"],
        tts=_FailsOnSecondChunk(_voices_for("en-US"), tmp_path / "tts-scratch"),
        prune_chunk_audio=True,
    )
    assert _run(orchestrator, job, workspace, text=_STORY).status is JobStatus.FAILED
    assert "chunk-001.normalized.mp3" in _audio_files(workspace)


def test_completed_job_with_an_unfinished_chapter_keeps_chunk_audio(tmp_path: Path) -> None:
    """A job may finish around a failed chapter; its retry still needs the chunks."""

    class _ChapterFailsAfterMerge(FakeAudioProcessor):
        async def merge(self, sources, destination, **kwargs):  # type: ignore[no-untyped-def]
            artifact = await super().merge(sources, destination, **kwargs)
            if destination.name == "output.mp3":
                store = FilesystemChapterManifest(destination.parents[2])
                manifest = store.load()
                assert manifest is not None
                manifest.chapters[1].invalidate()
                assert manifest.chapters[1].status is not ChapterStatus.READY
                store.save(manifest)
            return artifact

    job = _narrate_job()
    orchestrator, workspace, *_ = _orchestrator(
        tmp_path,
        job=job,
        languages=["en-US"],
        audio=_ChapterFailsAfterMerge(),
        prune_chunk_audio=True,
    )
    assert _run(orchestrator, job, workspace, text=_STORY).status is JobStatus.COMPLETED
    assert "chunk-002.normalized.mp3" in _audio_files(workspace)


def test_missing_chapter_file_keeps_chunk_audio(tmp_path: Path) -> None:
    class _LosesChapterFile(FakeAudioProcessor):
        async def merge(self, sources, destination, **kwargs):  # type: ignore[no-untyped-def]
            artifact = await super().merge(sources, destination, **kwargs)
            if destination.name == "output.mp3":
                (destination.parents[2] / "chapters" / "0001.mp3").unlink()
            return artifact

    job = _narrate_job()
    orchestrator, workspace, *_ = _orchestrator(
        tmp_path, job=job, languages=["en-US"], audio=_LosesChapterFile(), prune_chunk_audio=True
    )
    assert _run(orchestrator, job, workspace, text=_STORY).status is JobStatus.COMPLETED
    assert "chunk-001.normalized.mp3" in _audio_files(workspace)


def test_unreadable_manifest_keeps_chunk_audio(tmp_path: Path) -> None:
    class _CorruptsManifest(FakeAudioProcessor):
        async def merge(self, sources, destination, **kwargs):  # type: ignore[no-untyped-def]
            artifact = await super().merge(sources, destination, **kwargs)
            if destination.name == "output.mp3":
                (destination.parents[2] / "chapters.json").write_text("{", encoding="utf-8")
            return artifact

    job = _narrate_job()
    orchestrator, workspace, *_ = _orchestrator(
        tmp_path, job=job, languages=["en-US"], audio=_CorruptsManifest(), prune_chunk_audio=True
    )
    assert _run(orchestrator, job, workspace, text=_STORY).status is JobStatus.COMPLETED
    assert "chunk-001.normalized.mp3" in _audio_files(workspace)


@pytest.mark.parametrize("duration", [0, DomainError(ErrorType.AUDIO_PROCESSING_FAILED, "bad")])
def test_unreadable_output_keeps_chunk_audio(tmp_path: Path, duration: object) -> None:
    class _BadOutput(FakeAudioProcessor):
        async def get_duration_ms(self, path: Path) -> int:
            if path.name == "output.mp3":
                if isinstance(duration, Exception):
                    raise duration
                return int(duration)  # type: ignore[call-overload]
            return await super().get_duration_ms(path)

    job = _narrate_job()
    orchestrator, workspace, *_ = _orchestrator(
        tmp_path, job=job, languages=["en-US"], audio=_BadOutput(), prune_chunk_audio=True
    )
    assert _run(orchestrator, job, workspace, text=_STORY).status is JobStatus.COMPLETED
    assert "chunk-001.normalized.mp3" in _audio_files(workspace)


def test_chunk_audio_is_still_there_when_completed_is_saved(tmp_path: Path) -> None:
    """A crash before COMPLETED is stored must be able to resume from the chunks."""
    seen: list[list[str]] = []

    class _Store(InMemoryJobStore):
        async def save(self, job: Job) -> None:
            if job.status is JobStatus.COMPLETED and not seen:
                seen.append(_audio_files(tmp_path / "jobs" / job.id))
            await super().save(job)

    job = _narrate_job()
    orchestrator, workspace, *_ = _orchestrator(
        tmp_path, job=job, languages=["en-US"], jobs=_Store(), prune_chunk_audio=True
    )
    _run(orchestrator, job, workspace, text=_STORY)
    assert "chunk-001.normalized.mp3" in seen[0]


def test_prune_error_does_not_fail_the_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    job = _narrate_job()
    orchestrator, workspace, *_ = _orchestrator(
        tmp_path, job=job, languages=["en-US"], prune_chunk_audio=True
    )
    real_unlink = Path.unlink

    def _unlink(self: Path, missing_ok: bool = False) -> None:
        if self.parent.name == "audio":
            raise PermissionError("read-only")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", _unlink)
    assert _run(orchestrator, job, workspace, text=_STORY).status is JobStatus.COMPLETED
