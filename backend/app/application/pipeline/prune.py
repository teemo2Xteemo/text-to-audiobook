"""Remove a completed job's intermediate chunk audio."""

from __future__ import annotations

import logging
from pathlib import Path

from app.domain.chapters import ChapterStatus
from app.domain.errors import DomainError
from app.domain.jobs import Job, JobMode, JobStatus
from app.domain.ports import AudioProcessor, ChapterManifestStore

logger = logging.getLogger(__name__)

# Everything the pipeline writes under audio/: raw, .normalized, .speed, .tempo, .speech
# per chunk, plus the silence placed between narrated chapters.
_INTERMEDIATE_AUDIO = ("chunk-*", "chapter-pause.*")


async def prune_chunk_audio(
    job: Job,
    workspace: Path,
    *,
    audio: AudioProcessor,
    manifest_store: ChapterManifestStore | None,
) -> int:
    """Delete chunk audio nothing can need any more. Returns the number of files.

    Call only after ``COMPLETED`` is stored: a crash before that resumes from these
    files. Every chapter must be ready and on disk too, because retrying a chapter
    reuses its finished chunks. The text under ``chunks/`` stays. Never raises for a
    storage or audio error, since the job is already done.
    """
    if job.status is not JobStatus.COMPLETED or job.mode is JobMode.SUBTITLE:
        return 0
    extra = {"job_id": job.id, "chunk_id": None}
    removed = 0
    try:
        output = workspace / f"output.{job.output_format.value}"
        if not _nonempty(output) or await audio.get_duration_ms(output) <= 0:
            logger.warning("chunk_audio_kept", extra={**extra, "reason": "output_unverified"})
            return 0
        if not _chapters_done(workspace, manifest_store):
            logger.info("chunk_audio_kept", extra={**extra, "reason": "chapter_unfinished"})
            return 0
        for pattern in _INTERMEDIATE_AUDIO:
            for path in list((workspace / "audio").glob(pattern)):
                path.unlink(missing_ok=True)
                removed += 1
    except (DomainError, OSError):
        logger.warning("chunk_audio_prune_failed", extra={**extra, "removed": removed})
        return removed
    logger.info("chunk_audio_pruned", extra={**extra, "removed": removed})
    return removed


def _chapters_done(workspace: Path, store: ChapterManifestStore | None) -> bool:
    manifest = store.load() if store is not None else None
    if manifest is None:
        # Timed SRT and legacy jobs have one output and no chapters. A manifest that
        # exists but cannot be read says nothing about its chapters, so keep the audio.
        return not (workspace / "chapters.json").exists()
    return all(
        record.status is ChapterStatus.READY
        and record.file is not None
        and _nonempty(workspace / record.file)
        for record in manifest.chapters
    )


def _nonempty(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0
