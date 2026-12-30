from __future__ import annotations

import asyncio
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest

from app.application.pipeline.checkpoint import CheckpointStore
from app.application.pipeline.orchestrator import PipelineOrchestrator
from app.application.pipeline.passthrough import (
    FixedLanguageDetector,
    PassthroughNarrationProcessor,
)
from app.config.factory import build_job_service, build_orchestrator
from app.config.settings import Settings
from app.domain.chunking import Chunk
from app.domain.jobs import Job, JobMode, JobStatus, OutputFormat
from app.infrastructure.checkpoint_fs import CheckpointFilesystem
from app.infrastructure.fake_audio import FakeAudioProcessor
from app.infrastructure.fs_storage import FilesystemJobStorage
from app.infrastructure.rq_queue import RQ_PROCESS_JOB
from app.providers.translation.fake import FakeTranslationProvider
from app.providers.translation.nllb import NllbTranslationProvider
from app.providers.translation.ollama import OllamaTranslationProvider
from app.providers.tts.fake import FakeTTSProvider
from app.workers.runner import boot, process_job
from tests.fakes import InMemoryJobStore


def _persist_job(tmp_path: Path, job: Job, text: str) -> None:
    filesystem = FilesystemJobStorage(tmp_path)
    asyncio.run(filesystem.write_source(job.id, text))
    asyncio.run(filesystem.save_job(job))


def test_rq_process_job_path_resolves() -> None:
    module_path, name = RQ_PROCESS_JOB.rsplit(".", 1)
    assert callable(getattr(import_module(module_path), name))


def test_workers_package_exposes_main_entry() -> None:
    main = import_module("app.workers.__main__")
    assert callable(getattr(main, "boot"))


def test_process_job_completes_with_fakes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = InMemoryJobStore()
    job = Job(
        id="22222222-2222-2222-2222-222222222222",
        status=JobStatus.QUEUED,
        source_language="en-US",
        target_language="ja-JP",
        voice="fake-ja-JP-a",
        speed=1.0,
        output_format=OutputFormat.MP3,
        output_bitrate_kbps=128,
    )
    _persist_job(tmp_path, job, "Hello for the worker.")

    settings = Settings(_env_file=None, storage_path=tmp_path)
    orchestrator = PipelineOrchestrator(
        translation=FakeTranslationProvider(),
        tts=FakeTTSProvider(output_dir=tmp_path / "tts"),
        narration=PassthroughNarrationProcessor(),
        detector=FixedLanguageDetector(),
        audio=FakeAudioProcessor(),
        jobs=store,
        checkpoint_storage_factory=CheckpointFilesystem,
    )

    monkeypatch.setattr("app.workers.runner.Settings", lambda **_: settings)
    monkeypatch.setattr("app.workers.runner.build_orchestrator", lambda _s, **_kw: orchestrator)

    process_job(job.id)

    done = asyncio.run(store.get(job.id))
    assert done is not None
    assert done.status is JobStatus.COMPLETED
    output = tmp_path / "jobs" / job.id / "output.mp3"
    assert output.is_file()
    assert output.read_bytes() == b"FAKEAUDIO"


def test_process_job_completed_is_noop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    job = Job(
        id="33333333-3333-3333-3333-333333333333",
        status=JobStatus.COMPLETED,
        source_language="en-US",
        target_language="ja-JP",
        voice="fake-ja-JP-a",
        speed=1.0,
        output_format=OutputFormat.MP3,
        output_bitrate_kbps=128,
    )
    _persist_job(tmp_path, job, "Already done.")
    settings = Settings(_env_file=None, storage_path=tmp_path)
    runs: list[JobStatus] = []

    class _Capture:
        async def run(
            self,
            captured: Job,
            text: str,
            *,
            workspace: Path,
            deadline: float | None = None,
        ) -> Job:
            del text, workspace, deadline
            runs.append(captured.status)
            return captured

    monkeypatch.setattr("app.workers.runner.Settings", lambda **_: settings)
    monkeypatch.setattr("app.workers.runner.build_orchestrator", lambda _s, **_kw: _Capture())

    process_job(job.id)
    assert runs == []
    done = asyncio.run(FilesystemJobStorage(tmp_path).get_job(job.id))
    assert done is not None
    assert done.status is JobStatus.COMPLETED


def test_process_job_failed_is_noop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    job = Job(
        id="55555555-5555-5555-5555-555555555555",
        status=JobStatus.FAILED,
        source_language="en-US",
        target_language="ja-JP",
        voice="fake-ja-JP-a",
        speed=1.0,
        output_format=OutputFormat.MP3,
        output_bitrate_kbps=128,
    )
    _persist_job(tmp_path, job, "Failed story.")
    settings = Settings(_env_file=None, storage_path=tmp_path)
    runs: list[JobStatus] = []

    class _Capture:
        async def run(
            self,
            captured: Job,
            text: str,
            *,
            workspace: Path,
            deadline: float | None = None,
        ) -> Job:
            del text, workspace, deadline
            runs.append(captured.status)
            return captured

    monkeypatch.setattr("app.workers.runner.Settings", lambda **_: settings)
    monkeypatch.setattr("app.workers.runner.build_orchestrator", lambda _s, **_kw: _Capture())

    process_job(job.id)
    assert runs == []
    done = asyncio.run(FilesystemJobStorage(tmp_path).get_job(job.id))
    assert done is not None
    assert done.status is JobStatus.FAILED


def test_process_job_resumes_generating_audio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.application.pipeline.checkpoint import (
        STAGE_NARRATED,
        STAGE_NORMALIZED,
        STAGE_TRANSLATED,
        STAGE_TTS,
        CheckpointStore,
    )
    from app.domain.chunking import chunk_text

    store = InMemoryJobStore()
    job = Job(
        id="44444444-4444-4444-4444-444444444444",
        status=JobStatus.GENERATING_AUDIO,
        source_language="en-US",
        target_language="ja-JP",
        voice="fake-ja-JP-a",
        speed=1.0,
        output_format=OutputFormat.MP3,
        output_bitrate_kbps=128,
    )
    text = "Alpha is first. Bravo is second. Charlie is third. Delta is fourth. Echo is fifth."
    chunks = chunk_text(text, max_chars=20)
    assert len(chunks) == 5
    asyncio.run(store.save(job))
    _persist_job(tmp_path, job, text)

    settings = Settings(_env_file=None, storage_path=tmp_path)
    workspace = tmp_path / "jobs" / job.id
    workspace.mkdir(parents=True, exist_ok=True)
    checkpoints = CheckpointStore(storage=CheckpointFilesystem(workspace))
    for chunk in chunks[:2]:
        translated = workspace / "chunks" / f"{chunk.id}.translated.txt"
        translated.parent.mkdir(parents=True, exist_ok=True)
        translated.write_text(f"seed-{chunk.id}", encoding="utf-8")
        checkpoints.record(chunk.id, STAGE_TRANSLATED, translated)
        narrated = workspace / "chunks" / f"{chunk.id}.narrated.txt"
        narrated.write_text(f"seed-narrated-{chunk.id}", encoding="utf-8")
        checkpoints.record(chunk.id, STAGE_NARRATED, narrated)
        raw = workspace / "audio" / f"{chunk.id}.mp3"
        raw.parent.mkdir(parents=True, exist_ok=True)
        raw.write_bytes(b"SEEDAUDIO")
        checkpoints.record(chunk.id, STAGE_TTS, raw)
        normalized = workspace / "audio" / f"{chunk.id}.normalized.mp3"
        normalized.write_bytes(b"SEEDAUDIO")
        checkpoints.record(chunk.id, STAGE_NORMALIZED, normalized)

    translation = FakeTranslationProvider(["en-US", "ja-JP"])
    tts = FakeTTSProvider(output_dir=tmp_path / "tts")
    orchestrator = PipelineOrchestrator(
        translation=translation,
        tts=tts,
        narration=PassthroughNarrationProcessor(),
        detector=FixedLanguageDetector(),
        audio=FakeAudioProcessor(),
        jobs=store,
        checkpoint_storage_factory=CheckpointFilesystem,
        max_chars=20,
    )
    monkeypatch.setattr("app.workers.runner.Settings", lambda **_: settings)
    monkeypatch.setattr("app.workers.runner.build_orchestrator", lambda _s, **_kw: orchestrator)

    process_job(job.id)

    done = asyncio.run(store.get(job.id))
    assert done is not None
    assert done.status is JobStatus.COMPLETED
    assert chunks[0].text not in [call[0] for call in translation.calls]
    assert chunks[1].text not in [call[0] for call in translation.calls]
    assert sum(1 for call in tts.calls if chunks[0].text in call[0]) == 0
    assert sum(1 for call in tts.calls if chunks[2].text in call[0]) == 1
    assert (tmp_path / "jobs" / job.id / "output.mp3").is_file()


_NARRATE_CHAPTERS = "Chapter 1: Dawn\n\nThe sun rose.\n\nChapter 2: Dusk\n\nThe sun set."


def _narrate_plan(text: str, max_chars: int) -> tuple[list[Chunk], list]:
    """The split `_run_narrate` uses. Resume must load a saved plan instead."""
    from app.application.pipeline.narrate_plan import plan_narration_chunks

    chunks, spans = plan_narration_chunks(text, max_chars=max_chars)
    return list(chunks), list(spans)


def _save_narrate_plan(
    workspace: Path, chunks: list[Chunk], spans: list, *, max_chars: int
) -> None:
    from app.application.pipeline.chapters import build_chapter_manifest
    from app.application.pipeline.narrate_plan import save_narrate_plan
    from app.infrastructure.chapter_manifest_fs import FilesystemChapterManifest

    save_narrate_plan(workspace, chunks)
    FilesystemChapterManifest(workspace).save(build_chapter_manifest(spans, max_chars=max_chars))


def _seed_narrate_chunk(
    workspace: Path,
    checkpoints: CheckpointStore,
    chunk: Chunk,
    *,
    narrated: str,
) -> None:
    from app.application.pipeline.checkpoint import STAGE_NARRATED, STAGE_TRANSLATED

    # Pass-through stores the chunk text. A different file makes narrate drop the chunk.
    translated_path = workspace / "chunks" / f"{chunk.id}.translated.txt"
    translated_path.parent.mkdir(parents=True, exist_ok=True)
    translated_path.write_text(chunk.text, encoding="utf-8")
    checkpoints.record(chunk.id, STAGE_TRANSLATED, translated_path)
    narrated_path = workspace / "chunks" / f"{chunk.id}.narrated.txt"
    narrated_path.write_text(narrated, encoding="utf-8")
    checkpoints.record(chunk.id, STAGE_NARRATED, narrated_path)


def _seed_narrate_audio(workspace: Path, checkpoints: CheckpointStore, chunk: Chunk) -> None:
    from app.application.pipeline.checkpoint import STAGE_NORMALIZED, STAGE_TTS

    raw = workspace / "audio" / f"{chunk.id}.mp3"
    raw.parent.mkdir(parents=True, exist_ok=True)
    raw.write_bytes(b"SEEDAUDIO")
    checkpoints.record(chunk.id, STAGE_TTS, raw)
    normalized = workspace / "audio" / f"{chunk.id}.normalized.mp3"
    normalized.write_bytes(b"SEEDAUDIO")
    checkpoints.record(chunk.id, STAGE_NORMALIZED, normalized)


def _narrate_orchestrator(
    tmp_path: Path,
    store: InMemoryJobStore,
    *,
    max_chars: int,
    translation: FakeTranslationProvider,
    tts: FakeTTSProvider,
) -> PipelineOrchestrator:
    from app.application.pipeline.artifact_cache import CacheIdentity, PipelineArtifactCache
    from app.infrastructure.artifact_cache_fs import FilesystemArtifactCache
    from app.infrastructure.chapter_manifest_fs import FilesystemChapterManifest

    return PipelineOrchestrator(
        translation=translation,
        tts=tts,
        narration=PassthroughNarrationProcessor(),
        detector=FixedLanguageDetector(),
        audio=FakeAudioProcessor(),
        jobs=store,
        artifact_cache=PipelineArtifactCache(
            FilesystemArtifactCache(tmp_path / "cache"),
            CacheIdentity(
                translation_provider="fake",
                translation_model="fake",
                tts_provider="fake",
                tts_model="fake",
            ),
        ),
        checkpoint_storage_factory=CheckpointFilesystem,
        chapter_manifest_factory=FilesystemChapterManifest,
        max_chars=max_chars,
    )


def test_process_job_resumes_generating_audio_narrate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A narrate job still GENERATING_AUDIO resumes without translation or a rebuilt chapter."""
    from app.application.pipeline.checkpoint import STAGE_CHAPTER, CheckpointStore
    from app.domain.chapters import chapter_checkpoint_id, chapter_disk_name

    store = InMemoryJobStore()
    job = Job(
        id="77777777-7777-7777-7777-777777777777",
        status=JobStatus.GENERATING_AUDIO,
        source_language="en-US",
        target_language="en-US",
        voice="fake-en-US-a",
        speed=1.0,
        output_format=OutputFormat.MP3,
        output_bitrate_kbps=128,
        mode=JobMode.NARRATE,
    )
    chunks, spans = _narrate_plan(_NARRATE_CHAPTERS, max_chars=500)
    assert len(spans) == 2
    assert len(chunks) == 2
    assert spans[0].chunk_first == spans[0].chunk_last == chunks[0].index
    asyncio.run(store.save(job))
    _persist_job(tmp_path, job, _NARRATE_CHAPTERS)

    settings = Settings(_env_file=None, storage_path=tmp_path)
    workspace = tmp_path / "jobs" / job.id
    checkpoints = CheckpointStore(storage=CheckpointFilesystem(workspace))
    _seed_narrate_chunk(workspace, checkpoints, chunks[0], narrated=chunks[0].text)
    _seed_narrate_audio(workspace, checkpoints, chunks[0])
    ready = workspace / chapter_disk_name(spans[0].ordinal, "mp3")
    ready.parent.mkdir(parents=True, exist_ok=True)
    ready.write_bytes(b"CHAPTER-ONE-READY")
    checkpoints.record(chapter_checkpoint_id(spans[0].ordinal), STAGE_CHAPTER, ready)

    translation = FakeTranslationProvider(["en-US"])
    tts = FakeTTSProvider(output_dir=tmp_path / "tts")
    orchestrator = _narrate_orchestrator(
        tmp_path, store, max_chars=500, translation=translation, tts=tts
    )
    monkeypatch.setattr("app.workers.runner.Settings", lambda **_: settings)
    monkeypatch.setattr("app.workers.runner.build_orchestrator", lambda _s, **_kw: orchestrator)

    process_job(job.id)

    done = asyncio.run(store.get(job.id))
    assert done is not None
    assert done.status is JobStatus.COMPLETED
    assert translation.calls == []
    assert not (tmp_path / "cache" / "translation").exists()
    assert (tmp_path / "cache" / "tts").is_dir()
    assert [call[0] for call in tts.calls] == [chunks[1].text]
    assert ready.read_bytes() == b"CHAPTER-ONE-READY"
    assert (workspace / chapter_disk_name(spans[1].ordinal, "mp3")).is_file()
    assert (workspace / "output.mp3").is_file()


def test_process_job_resumes_preparing_tts_narrate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A narrate job still PREPARING_TTS keeps finished narration and never translates."""
    from app.application.pipeline.checkpoint import CheckpointStore

    store = InMemoryJobStore()
    job = Job(
        id="88888888-8888-8888-8888-888888888888",
        status=JobStatus.PREPARING_TTS,
        source_language="en-US",
        target_language="en-US",
        voice="fake-en-US-a",
        speed=1.0,
        output_format=OutputFormat.MP3,
        output_bitrate_kbps=128,
        mode=JobMode.NARRATE,
    )
    chunks, spans = _narrate_plan(_NARRATE_CHAPTERS, max_chars=500)
    assert len(chunks) == 2 and len(spans) == 2
    asyncio.run(store.save(job))
    _persist_job(tmp_path, job, _NARRATE_CHAPTERS)

    settings = Settings(_env_file=None, storage_path=tmp_path)
    workspace = tmp_path / "jobs" / job.id
    checkpoints = CheckpointStore(storage=CheckpointFilesystem(workspace))
    _seed_narrate_chunk(workspace, checkpoints, chunks[0], narrated="KEEP-NARRATED")

    translation = FakeTranslationProvider(["en-US"])
    tts = FakeTTSProvider(output_dir=tmp_path / "tts")
    orchestrator = _narrate_orchestrator(
        tmp_path, store, max_chars=500, translation=translation, tts=tts
    )
    monkeypatch.setattr("app.workers.runner.Settings", lambda **_: settings)
    monkeypatch.setattr("app.workers.runner.build_orchestrator", lambda _s, **_kw: orchestrator)

    process_job(job.id)

    done = asyncio.run(store.get(job.id))
    assert done is not None
    assert done.status is JobStatus.COMPLETED
    assert translation.calls == []
    assert not (tmp_path / "cache" / "translation").exists()
    assert (workspace / "chunks" / f"{chunks[0].id}.narrated.txt").read_text(
        encoding="utf-8"
    ) == "KEEP-NARRATED"
    assert [call[0] for call in tts.calls] == ["KEEP-NARRATED", chunks[1].text]
    assert (workspace / "output.mp3").is_file()


def test_process_job_resumes_narrate_from_saved_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real resume loads narrate-plan.json even when that split is not today's max_chars."""
    from app.application.pipeline.narrate_plan import load_narrate_plan

    store = InMemoryJobStore()
    job = Job(
        id="19191919-1919-1919-1919-191919191919",
        status=JobStatus.GENERATING_AUDIO,
        source_language="en-US",
        target_language="en-US",
        voice="fake-en-US-a",
        speed=1.0,
        output_format=OutputFormat.MP3,
        output_bitrate_kbps=128,
        mode=JobMode.NARRATE,
    )
    saved_chunks, saved_spans = _narrate_plan(_NARRATE_CHAPTERS, max_chars=20)
    fresh_chunks, _fresh_spans = _narrate_plan(_NARRATE_CHAPTERS, max_chars=500)
    assert len(saved_spans) == 2
    assert len(saved_chunks) > len(fresh_chunks)
    assert [chunk.text for chunk in saved_chunks] != [chunk.text for chunk in fresh_chunks]
    asyncio.run(store.save(job))
    _persist_job(tmp_path, job, _NARRATE_CHAPTERS)

    settings = Settings(_env_file=None, storage_path=tmp_path)
    workspace = tmp_path / "jobs" / job.id
    checkpoints = CheckpointStore(storage=CheckpointFilesystem(workspace))
    _save_narrate_plan(workspace, saved_chunks, saved_spans, max_chars=20)
    _seed_narrate_chunk(workspace, checkpoints, saved_chunks[0], narrated=saved_chunks[0].text)
    _seed_narrate_audio(workspace, checkpoints, saved_chunks[0])

    translation = FakeTranslationProvider(["en-US"])
    tts = FakeTTSProvider(output_dir=tmp_path / "tts")
    # 500 would pack each chapter into one chunk. The saved plan must win.
    orchestrator = _narrate_orchestrator(
        tmp_path, store, max_chars=500, translation=translation, tts=tts
    )
    monkeypatch.setattr("app.workers.runner.Settings", lambda **_: settings)
    monkeypatch.setattr("app.workers.runner.build_orchestrator", lambda _s, **_kw: orchestrator)

    process_job(job.id)

    done = asyncio.run(store.get(job.id))
    assert done is not None
    assert done.status is JobStatus.COMPLETED
    assert translation.calls == []
    assert not (tmp_path / "cache" / "translation").exists()
    assert [call[0] for call in tts.calls] == [chunk.text for chunk in saved_chunks[1:]]
    reloaded = load_narrate_plan(workspace)
    assert reloaded is not None
    assert [(chunk.id, chunk.text) for chunk in reloaded] == [
        (chunk.id, chunk.text) for chunk in saved_chunks
    ]
    assert (workspace / "chapters" / "0001.mp3").is_file()
    assert (workspace / "chapters" / "0002.mp3").is_file()
    assert (workspace / "output.mp3").is_file()


def _resume_narrate_with_plan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    job_id: str,
    status: JobStatus,
) -> tuple[Path, list[Chunk], list, CheckpointStore, FakeTranslationProvider, FakeTTSProvider]:
    store = InMemoryJobStore()
    job = Job(
        id=job_id,
        status=status,
        source_language="en-US",
        target_language="en-US",
        voice="fake-en-US-a",
        speed=1.0,
        output_format=OutputFormat.MP3,
        output_bitrate_kbps=128,
        mode=JobMode.NARRATE,
    )
    chunks, spans = _narrate_plan(_NARRATE_CHAPTERS, max_chars=500)
    assert len(chunks) == 2 and len(spans) == 2
    asyncio.run(store.save(job))
    _persist_job(tmp_path, job, _NARRATE_CHAPTERS)
    workspace = tmp_path / "jobs" / job.id
    checkpoints = CheckpointStore(storage=CheckpointFilesystem(workspace))
    _save_narrate_plan(workspace, chunks, spans, max_chars=500)
    translation = FakeTranslationProvider(["en-US"])
    tts = FakeTTSProvider(output_dir=tmp_path / f"tts-{job_id[:8]}")
    orchestrator = _narrate_orchestrator(
        tmp_path, store, max_chars=500, translation=translation, tts=tts
    )
    monkeypatch.setattr("app.workers.runner.Settings", lambda **_: _storage_settings(tmp_path))
    monkeypatch.setattr("app.workers.runner.build_orchestrator", lambda _s, **_kw: orchestrator)
    return workspace, chunks, spans, checkpoints, translation, tts


def _storage_settings(tmp_path: Path) -> Settings:
    return Settings(_env_file=None, storage_path=tmp_path)


def test_process_job_narrate_normalizes_a_chunk_without_calling_tts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TTS was checkpointed and the worker died before normalize."""
    from app.application.pipeline.checkpoint import STAGE_TTS

    workspace, chunks, _spans, checkpoints, translation, tts = _resume_narrate_with_plan(
        tmp_path,
        monkeypatch,
        job_id="20202020-2020-2020-2020-202020202020",
        status=JobStatus.GENERATING_AUDIO,
    )
    _seed_narrate_chunk(workspace, checkpoints, chunks[0], narrated=chunks[0].text)
    _seed_narrate_audio(workspace, checkpoints, chunks[0])
    _seed_narrate_chunk(workspace, checkpoints, chunks[1], narrated=chunks[1].text)
    raw = workspace / "audio" / f"{chunks[1].id}.mp3"
    raw.parent.mkdir(parents=True, exist_ok=True)
    raw.write_bytes(b"RAWAUDIO")
    checkpoints.record(chunks[1].id, STAGE_TTS, raw)

    process_job("20202020-2020-2020-2020-202020202020")

    assert tts.calls == []
    assert translation.calls == []
    normalized = workspace / "audio" / f"{chunks[1].id}.normalized.mp3"
    assert normalized.is_file()
    assert normalized.read_bytes() == b"RAWAUDIO"
    assert (workspace / "chapters" / "0002.mp3").is_file()
    assert (workspace / "output.mp3").is_file()


def test_process_job_narrate_rebuilds_a_chapter_file_without_a_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The chapter file was written and the worker died before STAGE_CHAPTER."""
    from app.domain.chapters import chapter_disk_name

    workspace, chunks, _spans, checkpoints, translation, tts = _resume_narrate_with_plan(
        tmp_path,
        monkeypatch,
        job_id="21212121-2121-2121-2121-212121212121",
        status=JobStatus.GENERATING_AUDIO,
    )
    for chunk in chunks:
        _seed_narrate_chunk(workspace, checkpoints, chunk, narrated=chunk.text)
        _seed_narrate_audio(workspace, checkpoints, chunk)
    stale = workspace / chapter_disk_name(1, "mp3")
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_bytes(b"STALE-CHAPTER")

    process_job("21212121-2121-2121-2121-212121212121")

    assert tts.calls == []
    assert translation.calls == []
    assert stale.read_bytes() == b"SEEDAUDIO"
    assert (workspace / "output.mp3").is_file()


def test_process_job_narrate_rebuilds_a_ready_chapter_whose_file_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """chapters.json says ready, but the audio file is gone."""
    from app.domain.chapters import ChapterStatus
    from app.infrastructure.chapter_manifest_fs import FilesystemChapterManifest

    workspace, chunks, _spans, checkpoints, translation, tts = _resume_narrate_with_plan(
        tmp_path,
        monkeypatch,
        job_id="23232323-2323-2323-2323-232323232323",
        status=JobStatus.GENERATING_AUDIO,
    )
    for chunk in chunks:
        _seed_narrate_chunk(workspace, checkpoints, chunk, narrated=chunk.text)
        _seed_narrate_audio(workspace, checkpoints, chunk)
    store = FilesystemChapterManifest(workspace)
    manifest = store.load()
    assert manifest is not None
    manifest.chapters[0].status = ChapterStatus.READY
    manifest.chapters[0].file = "chapters/0001.mp3"
    store.save(manifest)
    assert not (workspace / "chapters" / "0001.mp3").exists()

    process_job("23232323-2323-2323-2323-232323232323")

    assert tts.calls == []
    assert translation.calls == []
    rebuilt = workspace / "chapters" / "0001.mp3"
    assert rebuilt.is_file()
    assert rebuilt.read_bytes() == b"SEEDAUDIO"
    reloaded = FilesystemChapterManifest(workspace).load()
    assert reloaded is not None
    assert reloaded.chapters[0].status is ChapterStatus.READY
    assert (workspace / "output.mp3").is_file()


def test_boot_recovers_then_listens(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recovered: list[str] = []
    listened: list[bool] = []

    class _Service:
        async def recover_in_progress(self) -> list[str]:
            recovered.append("ok")
            return ["job-id"]

    monkeypatch.setattr(
        "app.workers.runner.Settings", lambda **_: Settings(_env_file=None, storage_path=tmp_path)
    )

    class _Watcher:
        def terminate(self) -> None:
            stopped.append(list(listened))

        def join(self, timeout: float) -> None:
            pass

    stopped: list[list[bool]] = []
    monkeypatch.setattr("app.workers.runner.reconciler.start", lambda _settings: _Watcher())
    monkeypatch.setattr("app.workers.runner.build_job_service", lambda _: _Service())
    monkeypatch.setattr("app.workers.runner._listen", lambda settings: listened.append(True))

    boot()
    assert recovered == ["ok"]
    assert listened == [True]
    assert stopped == [[True]]


def test_listen_uses_settings_timeout_and_failure_handler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.workers.rq_failure import handle_work_horse_killed, handle_worker_exception

    captured: dict[str, object] = {}

    class _FakeRedis:
        @classmethod
        def from_url(cls, url: str) -> object:
            captured["redis_url"] = url
            return object()

    class _FakeQueue:
        def __init__(self, name: str, connection: object, default_timeout: int) -> None:
            captured.setdefault("queues", []).append((name, default_timeout))  # type: ignore[attr-defined]

    class _FakeWorker:
        def __init__(
            self,
            queues: object,
            connection: object = None,
            exception_handlers: object = None,
            work_horse_killed_handler: object = None,
        ) -> None:
            captured["handlers"] = exception_handlers
            captured["killed"] = work_horse_killed_handler

        def work(self) -> None:
            captured["work"] = True

    settings = Settings(_env_file=None, storage_path=tmp_path, rq_job_timeout_seconds=2400)
    monkeypatch.setattr("app.workers.runner.Redis", _FakeRedis)
    monkeypatch.setattr("app.workers.runner.Queue", _FakeQueue)
    monkeypatch.setattr("app.workers.runner.DrainingWorker", _FakeWorker)

    from app.workers.runner import _listen

    _listen(settings)
    assert captured["queues"] == [("jobs", 2400), ("exports", 2400)]
    assert captured["handlers"] == [handle_worker_exception]
    assert captured["killed"] is handle_work_horse_killed
    assert captured["work"] is True


def _queued_job(job_id: str, *, provider: str | None, model: str | None) -> Job:
    return Job(
        id=job_id,
        status=JobStatus.QUEUED,
        source_language="en-US",
        target_language="ja-JP",
        voice=None,
        speed=1.0,
        output_format=OutputFormat.MP3,
        output_bitrate_kbps=128,
        translation_provider=provider,
        translation_model=model,
    )


def _capture_pin(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
) -> dict[str, object]:
    captured: dict[str, object] = {}
    constructed: list[str] = []
    real_init = NllbTranslationProvider.__init__

    def _spy_nllb(self: NllbTranslationProvider, *args: object, **kwargs: object) -> None:
        constructed.append("nllb")
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(NllbTranslationProvider, "__init__", _spy_nllb)

    def _build(effective: Settings, **_kw: Any) -> PipelineOrchestrator:
        orchestrator = build_orchestrator(effective, **_kw)
        captured["provider"] = effective.translation_provider
        captured["model"] = effective.ollama_translation_model
        captured["nllb_model"] = effective.nllb_model_id
        captured["translation"] = orchestrator._translation
        captured["nllb_constructed"] = list(constructed)

        async def _stop(
            job: Job,
            text: str,
            *,
            workspace: Path,
            deadline: float | None = None,
        ) -> Job:
            del text, workspace, deadline
            return job

        orchestrator.run = _stop  # type: ignore[method-assign]
        return orchestrator

    monkeypatch.setattr("app.workers.runner.Settings", lambda **_: settings)
    monkeypatch.setattr("app.workers.runner.build_orchestrator", _build)
    return captured


def test_process_job_uses_ollama_pin_when_env_is_nllb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _queued_job(
        "44444444-4444-4444-4444-444444444444",
        provider="ollama",
        model="translategemma:4b",
    )
    _persist_job(tmp_path, job, "Pinned story.")
    settings = Settings(
        _env_file=None,
        storage_path=tmp_path,
        translation_provider="nllb",
        nllb_model_id="facebook/nllb-200-distilled-600M",
    )
    captured = _capture_pin(monkeypatch, settings)
    process_job(job.id)
    assert captured["provider"] == "ollama"
    assert captured["model"] == "translategemma:4b"
    assert isinstance(captured["translation"], OllamaTranslationProvider)
    assert captured["nllb_constructed"] == []


def test_process_job_without_pin_follows_current_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = "55555555-5555-5555-5555-555555555555"
    pinned = _queued_job(job_id, provider="fake", model="fake")
    _persist_job(tmp_path, pinned, "Legacy story.")
    payload = pinned.to_dict()
    payload.pop("translation_provider")
    payload.pop("translation_model")
    status_path = tmp_path / "jobs" / job_id / "status.json"
    status_path.write_text(__import__("json").dumps(payload), encoding="utf-8")
    settings = Settings(
        _env_file=None,
        storage_path=tmp_path,
        translation_provider="ollama",
        ollama_translation_model="translategemma:12b",
    )
    captured = _capture_pin(monkeypatch, settings)
    process_job(job_id)
    assert captured["provider"] == "ollama"
    assert captured["model"] == "translategemma:12b"


def test_process_job_half_pin_follows_current_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = "66666666-6666-6666-6666-666666666666"
    pinned = _queued_job(job_id, provider="fake", model="fake")
    _persist_job(tmp_path, pinned, "Half pin.")
    payload = pinned.to_dict()
    payload.pop("translation_model")
    (tmp_path / "jobs" / job_id / "status.json").write_text(
        __import__("json").dumps(payload),
        encoding="utf-8",
    )
    settings = Settings(
        _env_file=None,
        storage_path=tmp_path,
        translation_provider="nllb",
        nllb_model_id="facebook/nllb-200-distilled-1.3B",
    )
    captured = _capture_pin(monkeypatch, settings)
    process_job(job_id)
    assert captured["provider"] == "nllb"
    assert captured["nllb_model"] == "facebook/nllb-200-distilled-1.3B"


def test_listen_spawns_extra_processes_when_worker_concurrency_above_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.workers import runner

    events: list[str] = []

    class _FakeProcess:
        def __init__(self, *, target: object, args: tuple[object, ...], daemon: bool) -> None:
            assert target is runner._run_worker
            assert len(args) == 1
            assert daemon is True
            events.append("init")

        def start(self) -> None:
            events.append("start")

        def is_alive(self) -> bool:
            return True

        def terminate(self) -> None:
            events.append("terminate")

        def join(self, timeout: float | None = None) -> None:
            del timeout
            events.append("join")

    monkeypatch.setattr("app.workers.runner.Process", _FakeProcess)
    monkeypatch.setattr(
        "app.workers.runner._run_worker",
        lambda settings, _on_stop: events.append(f"work:{settings.worker_concurrency}"),
    )

    settings = Settings(_env_file=None, storage_path=tmp_path, worker_concurrency=3)
    runner._listen(settings)
    assert events == [
        "init",
        "start",
        "init",
        "start",
        "work:3",
        "terminate",
        "terminate",
        "join",
        "join",
    ]


def test_process_job_skips_when_workspace_lock_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fcntl

    job = _queued_job(
        "77777777-7777-7777-7777-777777777777",
        provider="fake",
        model="fake",
    )
    _persist_job(tmp_path, job, "Locked story.")
    settings = Settings(_env_file=None, storage_path=tmp_path)
    ran: list[str] = []

    def _unexpected_build(effective: Settings, **_kw: Any) -> PipelineOrchestrator:
        del effective, _kw
        ran.append("built")
        raise AssertionError("orchestrator should not be built when job lock is held")

    monkeypatch.setattr("app.workers.runner.Settings", lambda **_: settings)
    monkeypatch.setattr("app.workers.runner.build_orchestrator", _unexpected_build)

    lock_path = tmp_path / "jobs" / job.id / ".lock"
    with lock_path.open("w", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        process_job(job.id)

    assert ran == []


def test_process_job_rereads_job_after_acquiring_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    job = _queued_job("88888888-8888-8888-8888-888888888888", provider="fake", model="fake")
    _persist_job(tmp_path, job, "Finished elsewhere.")
    settings = Settings(_env_file=None, storage_path=tmp_path)
    built: list[str] = []
    real_get = FilesystemJobStorage.get_job
    calls = 0

    async def _get_then_complete(self: FilesystemJobStorage, job_id: str) -> Job | None:
        nonlocal calls
        loaded = await real_get(self, job_id)
        calls += 1
        if calls == 1:
            await self.save_job(replace(job, status=JobStatus.COMPLETED))
        return loaded

    def _unexpected_build(effective: Settings, **_kw: Any) -> PipelineOrchestrator:
        del effective, _kw
        built.append("built")
        raise AssertionError("orchestrator must not be built for a job completed before lock")

    monkeypatch.setattr(FilesystemJobStorage, "get_job", _get_then_complete)
    monkeypatch.setattr("app.workers.runner.Settings", lambda **_: settings)
    monkeypatch.setattr("app.workers.runner.build_orchestrator", _unexpected_build)

    process_job(job.id)
    assert built == []


def test_process_job_fails_with_provider_configuration_error_when_worker_missing_gemini_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.domain.errors import ErrorType

    job = _queued_job(
        "99999999-9999-9999-9999-999999999999",
        provider="gemini",
        model="gemini-3.5-flash",
    )
    _persist_job(tmp_path, job, "Story text")
    settings = Settings(_env_file=None, storage_path=tmp_path, gemini_api_key=None)
    monkeypatch.setattr("app.workers.runner.Settings", lambda **_: settings)

    process_job(job.id)

    service = build_job_service(settings)
    updated = asyncio.run(service.get(job.id))
    assert updated is not None
    assert updated.status == JobStatus.FAILED
    assert updated.error_type == ErrorType.PROVIDER_CONFIGURATION_ERROR
    assert "GEMINI_API_KEY" in (updated.message or "")

    filesystem = FilesystemJobStorage(tmp_path)
    fs_job = asyncio.run(filesystem.get_job(job.id))
    assert fs_job is not None
    assert fs_job.status == JobStatus.FAILED
    assert fs_job.error_type == ErrorType.PROVIDER_CONFIGURATION_ERROR


def test_process_job_narrate_mode_succeeds_without_translation_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = Job(
        id="aaaa1111-2222-3333-4444-555566667777",
        status=JobStatus.QUEUED,
        source_language="vi-VN",
        target_language="vi-VN",
        voice="fake-vi-VN-a",
        speed=1.0,
        output_format=OutputFormat.MP3,
        output_bitrate_kbps=128,
        mode=JobMode.NARRATE,
    )
    _persist_job(tmp_path, job, "Văn bản thử nghiệm.")
    settings = Settings(
        _env_file=None,
        storage_path=tmp_path,
        translation_provider="gemini",
        gemini_api_key=None,
        tts_provider="fake",
    )
    monkeypatch.setattr("app.workers.runner.Settings", lambda **_: settings)

    process_job(job.id)

    service = build_job_service(settings)
    updated = asyncio.run(service.get(job.id))
    assert updated is not None
    assert updated.status == JobStatus.COMPLETED

    filesystem = FilesystemJobStorage(tmp_path)
    fs_job = asyncio.run(filesystem.get_job(job.id))
    assert fs_job is not None
    assert fs_job.status == JobStatus.COMPLETED


def test_process_job_fails_cleanly_when_job_mode_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.domain.errors import ErrorType

    job = Job(
        id="bbbb1111-2222-3333-4444-555566667777",
        status=JobStatus.QUEUED,
        source_language="en-US",
        target_language="en-US",
        voice="fake-en-US-a",
        speed=1.0,
        output_format=OutputFormat.MP3,
        output_bitrate_kbps=128,
        mode=JobMode.UNKNOWN,
    )
    _persist_job(tmp_path, job, "Unknown mode text.")
    settings = Settings(_env_file=None, storage_path=tmp_path)
    monkeypatch.setattr("app.workers.runner.Settings", lambda **_: settings)

    process_job(job.id)

    service = build_job_service(settings)
    updated = asyncio.run(service.get(job.id))
    assert updated is not None
    assert updated.status == JobStatus.FAILED
    assert updated.error_type == ErrorType.INVALID_INPUT
    assert "Unknown job mode" in (updated.message or "")


def test_process_job_narrate_mode_fails_cleanly_when_tts_provider_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.domain.errors import ErrorType

    job = Job(
        id="cccc1111-2222-3333-4444-555566667777",
        status=JobStatus.QUEUED,
        source_language="vi-VN",
        target_language="vi-VN",
        voice="fake-vi-VN-a",
        speed=1.0,
        output_format=OutputFormat.MP3,
        output_bitrate_kbps=128,
        mode=JobMode.NARRATE,
    )
    _persist_job(tmp_path, job, "Văn bản thử nghiệm.")
    settings = Settings(
        _env_file=None,
        storage_path=tmp_path,
        tts_provider="invalid_tts",
    )
    monkeypatch.setattr("app.workers.runner.Settings", lambda **_: settings)

    process_job(job.id)

    service = build_job_service(settings)
    updated = asyncio.run(service.get(job.id))
    assert updated is not None
    assert updated.status == JobStatus.FAILED
    assert updated.error_type == ErrorType.PROVIDER_CONFIGURATION_ERROR
    assert "TTS_PROVIDER" in (updated.message or "")

    filesystem = FilesystemJobStorage(tmp_path)
    fs_job = asyncio.run(filesystem.get_job(job.id))
    assert fs_job is not None
    assert fs_job.status == JobStatus.FAILED
    assert fs_job.error_type == ErrorType.PROVIDER_CONFIGURATION_ERROR


def test_process_job_pinned_fish_rate_limit_fails_job_keeps_checkpoints_and_never_uses_edge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.domain.audio import Voice
    from app.domain.errors import DomainError, ErrorType
    from app.providers.tts.edge import EdgeTTSProvider

    job = Job(
        id="dddd1111-2222-3333-4444-555566667777",
        status=JobStatus.QUEUED,
        source_language="en-US",
        target_language="en-US",
        voice="fish:abc",
        speed=1.0,
        output_format=OutputFormat.MP3,
        output_bitrate_kbps=128,
        mode=JobMode.NARRATE,
        tts_engine="fish",
    )
    _persist_job(tmp_path, job, "\n\n".join(f"Paragraph {i}. " + "word " * 25 for i in range(5)))
    settings = Settings(
        _env_file=None,
        storage_path=tmp_path,
        tts_provider="edge",
        tts_engines_enabled="fish",
        chunk_max_chars=100,
        chunk_tts_concurrency=1,
    )
    edge_calls: list[str] = []

    async def _edge_spy(self: object, text: str, *a: object, **k: object) -> object:
        edge_calls.append(text)
        raise AssertionError("edge must not be used for a fish-pinned job")

    monkeypatch.setattr(EdgeTTSProvider, "synthesize", _edge_spy)

    class _RateLimitedFish(FakeTTSProvider):
        async def synthesize(self, text: str, language: str, voice: str, settings: Any) -> Any:
            if len(self.calls) >= 2:
                raise DomainError(ErrorType.PROVIDER_RATE_LIMIT, "busy")
            return await super().synthesize(text, language, voice, settings)

    fish = _RateLimitedFish(
        voices=[Voice(id="fish:abc", language="en-US", label="f")], output_dir=tmp_path / "tts"
    )
    seen: dict[str, str] = {}

    def _build(effective: Settings, **kw: Any) -> PipelineOrchestrator:
        seen["tts_provider"] = effective.tts_provider
        orchestrator = build_orchestrator(effective, **kw)
        if effective.tts_provider == "fish":
            orchestrator._tts = fish
        orchestrator._audio = FakeAudioProcessor()
        return orchestrator

    async def _no_sleep(_seconds: float) -> None:
        return None

    def _build_fast(effective: Settings, **kw: Any) -> PipelineOrchestrator:
        orchestrator = _build(effective, **kw)
        orchestrator._sleep = _no_sleep
        return orchestrator

    monkeypatch.setattr("app.workers.runner.Settings", lambda **_: settings)
    monkeypatch.setattr("app.workers.runner.build_orchestrator", _build_fast)

    process_job(job.id)

    assert seen["tts_provider"] == "fish"
    done = asyncio.run(FilesystemJobStorage(tmp_path).get_job(job.id))
    assert done is not None
    assert done.status is JobStatus.FAILED
    assert done.error_type is ErrorType.PROVIDER_RATE_LIMIT
    assert len(fish.calls) == 2
    checkpoints = list((tmp_path / "jobs" / job.id).rglob("checkpoint.jsonl"))
    assert checkpoints, "finished chunks must stay checkpointed"
    rows = [
        line for line in checkpoints[0].read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert len(rows) >= 1
    assert edge_calls == []


def test_process_job_narrate_retry_resumes_unfinished_chunks_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.domain.audio import Voice
    from app.domain.errors import DomainError, ErrorType
    from app.infrastructure.rq_queue import RQJobQueue

    job = Job(
        id="eeee1111-2222-3333-4444-555566667777",
        status=JobStatus.QUEUED,
        source_language="en-US",
        target_language="en-US",
        voice="voice-en",
        speed=1.0,
        output_format=OutputFormat.MP3,
        output_bitrate_kbps=128,
        mode=JobMode.NARRATE,
    )
    _persist_job(tmp_path, job, "\n\n".join(f"Paragraph {i}. " + "word " * 25 for i in range(5)))
    settings = Settings(
        _env_file=None, storage_path=tmp_path, chunk_max_chars=100, chunk_tts_concurrency=1
    )
    voices = [Voice(id="voice-en", language="en-US", label="v")]

    class _FailsAfterTwo(FakeTTSProvider):
        async def synthesize(self, text: str, language: str, voice: str, settings: Any) -> Any:
            if len(self.calls) >= 2:
                raise DomainError(ErrorType.INVALID_INPUT, "boom")  # non-retryable
            return await super().synthesize(text, language, voice, settings)

    failing = _FailsAfterTwo(voices=voices, output_dir=tmp_path / "tts-1")
    healthy = FakeTTSProvider(voices=voices, output_dir=tmp_path / "tts-2")
    current = {"tts": failing}

    def _build(effective: Settings, **kw: Any) -> PipelineOrchestrator:
        orchestrator = build_orchestrator(effective, **kw)
        orchestrator._tts = current["tts"]
        orchestrator._audio = FakeAudioProcessor()
        return orchestrator

    monkeypatch.setattr("app.workers.runner.Settings", lambda **_: settings)
    monkeypatch.setattr("app.workers.runner.build_orchestrator", _build)
    monkeypatch.setattr(RQJobQueue, "_enqueue_sync", lambda self, job_id, *args: None)

    process_job(job.id)
    failed = asyncio.run(FilesystemJobStorage(tmp_path).get_job(job.id))
    assert failed is not None and failed.status is JobStatus.FAILED
    assert len(failing.calls) == 2  # the third call raised before being recorded

    current["tts"] = healthy
    retried = asyncio.run(build_job_service(settings).retry(job.id))
    assert retried.status is JobStatus.QUEUED
    process_job(job.id)

    done = asyncio.run(FilesystemJobStorage(tmp_path).get_job(job.id))
    assert done is not None and done.status is JobStatus.COMPLETED
    first_texts = {call[0] for call in failing.calls}
    assert len(healthy.calls) > 0
    assert not first_texts & {call[0] for call in healthy.calls}  # finished chunks not redone
    assert (tmp_path / "jobs" / job.id / "output.mp3").is_file()


def test_rq_budget_continues_until_completed_without_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A short run budget plus slow TTS still reaches COMPLETED across RQ successes."""
    import time

    import fakeredis
    from rq import Queue, SimpleWorker

    from app.application.jobs import JobService
    from app.domain.audio import AudioArtifact, TTSSettings, Voice
    from app.infrastructure.job_store import DualWriteJobStore
    from app.infrastructure.rq_queue import RQ_QUEUE_NAME, RQJobQueue

    class _Clock:
        def __init__(self) -> None:
            self.now = 0.0

        def __call__(self) -> float:
            return self.now

    class _SlowTTS(FakeTTSProvider):
        def __init__(self, clock: _Clock, voices: list[Voice], output_dir: Path) -> None:
            super().__init__(voices, output_dir)
            self._clock = clock

        async def synthesize(
            self, text: str, language: str, voice: str, settings: TTSSettings
        ) -> AudioArtifact:
            await asyncio.sleep(0)
            self._clock.now += 10
            return await super().synthesize(text, language, voice, settings)

    class _FsStore:
        def __init__(self, filesystem: FilesystemJobStorage) -> None:
            self._filesystem = filesystem

        async def save(self, job: Job) -> None:
            await self._filesystem.save_job(job)

        async def get(self, job_id: str) -> Job | None:
            return await self._filesystem.get_job(job_id)

        async def delete(self, job_id: str) -> None:
            await self._filesystem.delete_job(job_id)

        async def list_ids(self) -> list[str]:
            return list(await self._filesystem.list_job_ids())

    clock = _Clock()
    monkeypatch.setattr(time, "monotonic", clock)
    job = Job(
        id="66666666-6666-6666-6666-666666666666",
        status=JobStatus.QUEUED,
        source_language="en-US",
        target_language="ja-JP",
        voice="fake-ja-JP-a",
        speed=1.0,
        output_format=OutputFormat.MP3,
        output_bitrate_kbps=128,
    )
    text = " ".join(f"Sentence {index} is here." for index in range(4))
    _persist_job(tmp_path, job, text)
    filesystem = FilesystemJobStorage(tmp_path)
    settings = Settings(
        _env_file=None,
        storage_path=tmp_path,
        job_run_budget_seconds=5,
        rq_job_timeout_seconds=1800,
        max_stalled_runs=3,
        max_job_runs=20,
    )
    voices = [Voice(id="fake-ja-JP-a", language="ja-JP", label="Japanese A")]
    tts = _SlowTTS(clock, voices, tmp_path / "tts")
    orchestrator = PipelineOrchestrator(
        translation=FakeTranslationProvider(["en-US", "ja-JP"]),
        tts=tts,
        narration=PassthroughNarrationProcessor(),
        detector=FixedLanguageDetector("en-US"),
        audio=FakeAudioProcessor(),
        jobs=_FsStore(filesystem),
        checkpoint_storage_factory=CheckpointFilesystem,
        max_chars=22,
        tts_concurrency=1,
    )
    connection = fakeredis.FakeStrictRedis()
    queue = Queue(RQ_QUEUE_NAME, connection=connection)
    rq_queue = RQJobQueue(queue, job_timeout=3600)
    service = JobService(
        jobs=DualWriteJobStore(filesystem, _FsStore(filesystem)),
        source_storage=filesystem,
        queue=rq_queue,
        output_bitrate_kbps=128,
        storage_path=tmp_path,
        disk_jobs=filesystem,
        max_stalled_runs=3,
        max_job_runs=20,
    )
    monkeypatch.setattr("app.workers.runner.Settings", lambda **_: settings)
    monkeypatch.setattr("app.workers.runner.build_orchestrator", lambda _s, **_kw: orchestrator)
    monkeypatch.setattr("app.workers.rq_continue.Settings", lambda **_: settings)
    monkeypatch.setattr("app.workers.rq_continue.build_job_service", lambda _s: service)
    monkeypatch.setattr("app.workers.rq_failure.Settings", lambda **_: settings)
    monkeypatch.setattr("app.workers.rq_failure.build_job_service", lambda _s: service)

    asyncio.run(rq_queue.enqueue(job.id))
    worker = SimpleWorker([queue], connection=connection)
    seen_failed = False
    for _ in range(12):
        current = asyncio.run(filesystem.get_job(job.id))
        assert current is not None
        if current.status is JobStatus.FAILED:
            seen_failed = True
            break
        if current.status is JobStatus.COMPLETED:
            break
        worker.work(burst=True, logging_level="ERROR")
    done = asyncio.run(filesystem.get_job(job.id))
    assert done is not None
    assert not seen_failed
    assert done.status is JobStatus.COMPLETED, done.message
    assert done.run_count > 1
    assert done.chunk_current == done.chunk_total
    assert (tmp_path / "jobs" / job.id / "output.mp3").is_file()


def test_continuation_survives_expiry_of_the_finished_rq_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The yielding run's result TTL must not delete the continuation queued under a new id."""
    import time

    import fakeredis
    from rq import Queue, SimpleWorker

    from app.application.jobs import JobService
    from app.domain.audio import AudioArtifact, TTSSettings, Voice
    from app.infrastructure.job_store import DualWriteJobStore
    from app.infrastructure.rq_queue import RQ_QUEUE_NAME, RQJobQueue, rq_process_job_id

    class _Clock:
        def __init__(self) -> None:
            self.now = 0.0

        def __call__(self) -> float:
            return self.now

    class _SlowTTS(FakeTTSProvider):
        def __init__(self, clock: _Clock, voices: list[Voice], output_dir: Path) -> None:
            super().__init__(voices, output_dir)
            self._clock = clock

        async def synthesize(
            self, text: str, language: str, voice: str, settings: TTSSettings
        ) -> AudioArtifact:
            self._clock.now += 10
            return await super().synthesize(text, language, voice, settings)

    class _FsStore:
        def __init__(self, filesystem: FilesystemJobStorage) -> None:
            self._filesystem = filesystem

        async def save(self, job: Job) -> None:
            await self._filesystem.save_job(job)

        async def get(self, job_id: str) -> Job | None:
            return await self._filesystem.get_job(job_id)

        async def delete(self, job_id: str) -> None:
            await self._filesystem.delete_job(job_id)

        async def list_ids(self) -> list[str]:
            return list(await self._filesystem.list_job_ids())

    clock = _Clock()
    monkeypatch.setattr(time, "monotonic", clock)
    job = Job(
        id="77777777-7777-7777-7777-777777777777",
        status=JobStatus.QUEUED,
        source_language="en-US",
        target_language="ja-JP",
        voice="fake-ja-JP-a",
        speed=1.0,
        output_format=OutputFormat.MP3,
        output_bitrate_kbps=128,
    )
    text = " ".join(f"Sentence {index} is here." for index in range(3))
    _persist_job(tmp_path, job, text)
    filesystem = FilesystemJobStorage(tmp_path)
    settings = Settings(
        _env_file=None,
        storage_path=tmp_path,
        job_run_budget_seconds=5,
        rq_job_timeout_seconds=1800,
    )
    voices = [Voice(id="fake-ja-JP-a", language="ja-JP", label="Japanese A")]
    tts = _SlowTTS(clock, voices, tmp_path / "tts")
    orchestrator = PipelineOrchestrator(
        translation=FakeTranslationProvider(["en-US", "ja-JP"]),
        tts=tts,
        narration=PassthroughNarrationProcessor(),
        detector=FixedLanguageDetector("en-US"),
        audio=FakeAudioProcessor(),
        jobs=_FsStore(filesystem),
        checkpoint_storage_factory=CheckpointFilesystem,
        max_chars=22,
        tts_concurrency=1,
    )
    connection = fakeredis.FakeStrictRedis()
    queue = Queue(RQ_QUEUE_NAME, connection=connection)
    rq_queue = RQJobQueue(queue, job_timeout=3600, result_ttl=1)
    service = JobService(
        jobs=DualWriteJobStore(filesystem, _FsStore(filesystem)),
        source_storage=filesystem,
        queue=rq_queue,
        output_bitrate_kbps=128,
        storage_path=tmp_path,
        disk_jobs=filesystem,
    )
    monkeypatch.setattr("app.workers.runner.Settings", lambda **_: settings)
    monkeypatch.setattr("app.workers.runner.build_orchestrator", lambda _s, **_kw: orchestrator)
    monkeypatch.setattr("app.workers.rq_continue.Settings", lambda **_: settings)
    monkeypatch.setattr("app.workers.rq_continue.build_job_service", lambda _s: service)

    asyncio.run(rq_queue.enqueue(job.id, run_count=0))
    worker = SimpleWorker([queue], connection=connection)
    assert worker.work(burst=True, max_jobs=1, logging_level="ERROR")
    yielded = asyncio.run(filesystem.get_job(job.id))
    assert yielded is not None
    assert yielded.status is not JobStatus.COMPLETED
    assert yielded.run_count == 1
    continuation_id = rq_process_job_id(job.id, 1)
    assert continuation_id != rq_process_job_id(job.id, 0)
    time.sleep(1.5)
    continuation = queue.fetch_job(continuation_id)
    assert continuation is not None
    assert continuation.get_status() == "queued"
    calls_after_yield = len(tts.calls)

    for _ in range(8):
        current = asyncio.run(filesystem.get_job(job.id))
        assert current is not None
        if current.status is JobStatus.COMPLETED:
            break
        assert current.status is not JobStatus.FAILED
        worker.work(burst=True, max_jobs=1, logging_level="ERROR")
    done = asyncio.run(filesystem.get_job(job.id))
    assert done is not None
    assert done.status is JobStatus.COMPLETED, done.message
    assert done.run_count > 1
    assert len(tts.calls) > calls_after_yield
    assert len({call[0] for call in tts.calls}) == len(tts.calls)
