"""One bad chapter must not stop the book (CHAPTER_FAILURE_MODE=continue)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from app.application.pipeline.edge_fallback import is_tts_engine_failure
from app.application.pipeline.orchestrator import PipelineOrchestrator
from app.domain.chapters import ChapterManifest, ChapterStatus
from app.domain.errors import DomainError, ErrorType
from app.domain.jobs import Job, JobMode, JobStatus
from app.domain.retry import RetryPolicy
from app.infrastructure.chapter_manifest_fs import FilesystemChapterManifest
from app.infrastructure.fake_audio import FakeAudioProcessor
from app.providers.translation.fake import FakeTranslationProvider
from app.providers.tts.fake import FakeTTSProvider
from tests.application.test_pipeline import _job, _orchestrator, _run, _voices_for

_NAMES = ("Alpha", "Bravo", "Charlie", "Delta", "Echo", "Foxtrot")


def _story(count: int) -> str:
    return "\n\n".join(
        f"Chapter {number}: Part {number}\n\nThe {_NAMES[number - 1]} story."
        for number in range(1, count + 1)
    )


class _FailingTTS(FakeTTSProvider):
    """Fails while the text holds one of ``bad``."""

    def __init__(self, tmp_path: Path, *bad: str, error: ErrorType = ErrorType.TTS_FAILED) -> None:
        super().__init__(_voices_for("en-US", "ko-KR"), tmp_path / "tts-scratch")
        self.bad = set(bad)
        self.error = error

    async def synthesize(self, text, language, voice, settings):  # type: ignore[no-untyped-def]
        artifact = await super().synthesize(text, language, voice, settings)
        if any(word in text for word in self.bad):
            raise DomainError(self.error, "tts failed")
        return artifact


class _FailingTranslation(FakeTranslationProvider):
    def __init__(self, *bad: str) -> None:
        super().__init__(["en-US", "ko-KR"])
        self.bad = set(bad)

    async def translate(self, text: str, source_language: str, target_language: str) -> str:
        if any(word in text for word in self.bad):
            raise DomainError(ErrorType.TRANSLATION_FAILED, "translation failed")
        return await super().translate(text, source_language, target_language)


def _narrate_job(**overrides: object) -> Job:
    return _job(
        source_language="en-US",
        target_language="en-US",
        mode=JobMode.NARRATE,
        voice="voice-en-US",
        **overrides,
    )


def _build(
    tmp_path: Path, job: Job, **overrides: object
) -> tuple[PipelineOrchestrator, Path, FakeAudioProcessor]:
    built = _orchestrator(
        tmp_path,
        job=job,
        languages=["en-US", "ko-KR"],
        max_chars=500,
        retry_policy=RetryPolicy(max_attempts=1, backoff_seconds=0),
        continue_past_failed_chapters=True,
        **overrides,  # type: ignore[arg-type]
    )
    orchestrator, workspace, audio = built[0], built[1], built[6]
    return orchestrator, workspace, audio


def _manifest(workspace: Path) -> ChapterManifest:
    manifest = FilesystemChapterManifest(workspace).load()
    assert manifest is not None
    return manifest


def _statuses(workspace: Path) -> list[str]:
    return [chapter.status.value for chapter in _manifest(workspace).chapters]


def _requeue(job: Job) -> Job:
    """What ``JobService.retry`` saves before the next run."""
    return replace(
        job,
        status=JobStatus.QUEUED,
        error_type=None,
        message=None,
        error_stage=None,
        chunk_current=0,
    )


def _spoken(tts: FakeTTSProvider, word: str) -> int:
    return sum(1 for call in tts.calls if word in call[0])


def test_one_failed_chapter_does_not_stop_the_others(tmp_path: Path) -> None:
    job = _narrate_job()
    tts = _FailingTTS(tmp_path, "Bravo")
    orchestrator, workspace, _ = _build(tmp_path, job, tts=tts)
    result = _run(orchestrator, job, workspace, text=_story(4))

    assert _statuses(workspace) == ["ready", "failed", "ready", "ready"]
    failed = _manifest(workspace).chapters[1]
    assert failed.error_type == ErrorType.TTS_FAILED.value
    assert failed.message == "tts failed"
    assert result.status is JobStatus.FAILED
    assert result.error_type is ErrorType.TTS_FAILED
    assert result.message == "1 of 4 chapters failed: tts failed"
    assert not (workspace / "output.mp3").exists()


def test_retry_redoes_only_the_failed_chapter(tmp_path: Path) -> None:
    job = _narrate_job()
    tts = _FailingTTS(tmp_path, "Bravo")
    orchestrator, workspace, _ = _build(tmp_path, job, tts=tts)
    failed = _run(orchestrator, job, workspace, text=_story(3))
    tts.bad.clear()
    tts.calls.clear()

    done = _run(orchestrator, _requeue(failed), workspace, text=_story(3))

    assert done.status is JobStatus.COMPLETED
    assert _statuses(workspace) == ["ready", "ready", "ready"]
    assert len(tts.calls) == 1
    assert _spoken(tts, "Bravo") == 1
    assert _manifest(workspace).chapters[1].error_type is None
    assert (workspace / "output.mp3").is_file()


def test_a_continued_run_does_not_try_the_failed_chapter_again(tmp_path: Path) -> None:
    job = _narrate_job()
    tts = _FailingTTS(tmp_path, "Bravo")
    orchestrator, workspace, _ = _build(tmp_path, job, tts=tts)
    failed = _run(orchestrator, job, workspace, text=_story(3))
    tts.calls.clear()

    continued = replace(failed, status=JobStatus.GENERATING_AUDIO, error_type=None, message=None)
    again = _run(orchestrator, continued, workspace, text=_story(3))

    assert again.status is JobStatus.FAILED
    assert again.message == "1 of 3 chapters failed: tts failed"
    assert tts.calls == []


def test_three_chapters_failing_in_a_row_stop_the_job(tmp_path: Path) -> None:
    job = _narrate_job()
    tts = _FailingTTS(tmp_path, *_NAMES)
    orchestrator, workspace, _ = _build(tmp_path, job, tts=tts)
    result = _run(orchestrator, job, workspace, text=_story(6))

    assert result.status is JobStatus.FAILED
    assert result.message == "tts failed"
    assert _statuses(workspace) == ["failed", "failed", "failed", "pending", "pending", "pending"]


def test_a_success_between_failures_restarts_the_count(tmp_path: Path) -> None:
    job = _narrate_job()
    tts = _FailingTTS(tmp_path, "Alpha", "Bravo", "Delta", "Echo")
    orchestrator, workspace, _ = _build(tmp_path, job, tts=tts)
    result = _run(orchestrator, job, workspace, text=_story(6))

    assert _statuses(workspace) == ["failed", "failed", "ready", "failed", "failed", "ready"]
    assert result.message == "4 of 6 chapters failed: tts failed"


@pytest.mark.parametrize(
    "error",
    [
        ErrorType.PROVIDER_CONFIGURATION_ERROR,
        ErrorType.STORAGE_FAILED,
        ErrorType.UNSUPPORTED_LANGUAGE,
    ],
)
def test_an_error_that_hits_every_chapter_stops_at_once(tmp_path: Path, error: ErrorType) -> None:
    job = _narrate_job()
    tts = _FailingTTS(tmp_path, "Alpha", error=error)
    orchestrator, workspace, _ = _build(tmp_path, job, tts=tts)
    result = _run(orchestrator, job, workspace, text=_story(3))

    assert result.error_type is error
    assert len(tts.calls) == 1
    assert _statuses(workspace) == ["pending", "pending", "pending"]


def test_a_book_without_chapters_fails_as_before(tmp_path: Path) -> None:
    job = _narrate_job()
    tts = _FailingTTS(tmp_path, "Alpha")
    orchestrator, workspace, _ = _build(tmp_path, job, tts=tts)
    result = _run(orchestrator, job, workspace, text="The Alpha story.")
    assert result.status is JobStatus.FAILED
    assert result.message == "tts failed"


def test_translation_failure_skips_that_chapter_in_later_stages(tmp_path: Path) -> None:
    job = _job(mode=JobMode.TRANSLATE)
    translation = _FailingTranslation("Bravo")
    tts = _FailingTTS(tmp_path)
    orchestrator, workspace, _ = _build(tmp_path, job, tts=tts, translation=translation)
    result = _run(orchestrator, job, workspace, text=_story(3))

    assert _statuses(workspace) == ["ready", "failed", "ready"]
    assert len(tts.calls) == 2
    assert result.error_type is ErrorType.TRANSLATION_FAILED
    # The stage is where the chapter failed, not where the run ended, so the
    # Edge button is not offered for a translation problem.
    assert result.error_stage == JobStatus.TRANSLATING.value
    assert is_tts_engine_failure(result) is False


def test_voice_failure_in_one_chapter_still_offers_edge(tmp_path: Path) -> None:
    job = _narrate_job()
    tts = _FailingTTS(tmp_path, "Bravo", error=ErrorType.PROVIDER_RATE_LIMIT)
    orchestrator, workspace, _ = _build(tmp_path, job, tts=tts)
    result = _run(orchestrator, job, workspace, text=_story(3))
    assert result.error_stage == JobStatus.GENERATING_AUDIO.value
    assert is_tts_engine_failure(result) is True


def test_failed_assembly_does_not_stop_the_others(tmp_path: Path) -> None:
    class _BadMerge(FakeAudioProcessor):
        async def merge(self, sources, destination, **kwargs):  # type: ignore[no-untyped-def]
            if destination.name == "0001.mp3":
                raise DomainError(ErrorType.AUDIO_PROCESSING_FAILED, "ffmpeg failed")
            return await super().merge(sources, destination, **kwargs)

    job = _narrate_job()
    orchestrator, workspace, _ = _build(tmp_path, job, tts=_FailingTTS(tmp_path), audio=_BadMerge())
    result = _run(orchestrator, job, workspace, text=_story(3))
    assert _statuses(workspace) == ["failed", "ready", "ready"]
    assert _manifest(workspace).chapters[0].attempts == 1
    assert result.message == "1 of 3 chapters failed: ffmpeg failed"


def test_ready_chapter_needs_no_chunk_audio(tmp_path: Path) -> None:
    """Chunk audio may be cleaned up once its chapter file exists."""
    job = _narrate_job()
    tts = _FailingTTS(tmp_path, "Bravo")
    orchestrator, workspace, audio = _build(tmp_path, job, tts=tts)
    failed = _run(orchestrator, job, workspace, text=_story(3))
    for name in ("chunk-001", "chunk-003"):
        for path in (workspace / "audio").glob(f"{name}*"):
            path.unlink()
    tts.bad.clear()
    tts.calls.clear()

    done = _run(orchestrator, _requeue(failed), workspace, text=_story(3))

    assert done.status is JobStatus.COMPLETED
    assert len(tts.calls) == 1
    assert [path.name for path in audio.merge_calls[-1]] == [
        "0001.mp3",
        "chunk-002.normalized.mp3",
        "0003.mp3",
    ]
    assert _manifest(workspace).chapters[0].status is ChapterStatus.READY
