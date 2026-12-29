"""Manifest and checkpoint bookkeeping for retrying one chapter."""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path

from app.application.pipeline.checkpoint import (
    STAGE_NARRATED,
    STAGE_NORMALIZED,
    STAGE_TRANSLATED,
    STAGE_TTS,
    CheckpointStore,
)
from app.domain.chapters import ChapterManifest, ChapterStatus
from app.domain.chunking import Chunk
from app.domain.errors import ErrorType
from app.domain.ports import ChapterManifestStore

_AUDIO_STAGES = {STAGE_TTS, STAGE_NORMALIZED}
_TEXT_STAGES = {STAGE_TRANSLATED, STAGE_NARRATED}


class ChapterRun(StrEnum):
    READY = "ready"
    FAILED = "failed"
    # The run budget ended after new progress. The same request has to run again.
    YIELDED = "yielded"


def record_chapter_error(
    store: ChapterManifestStore,
    ordinal: int,
    error_type: ErrorType,
    message: str,
    *,
    stage: str | None = None,
) -> None:
    """Store why a chapter run failed. A chapter that still has its audio stays ready."""
    manifest = store.load()
    record = None if manifest is None else manifest.by_ordinal(ordinal)
    if manifest is None or record is None:
        return
    if record.status is ChapterStatus.READY:
        record.error_type = error_type.value
        record.message = message
        record.error_stage = stage or record.error_stage
    else:
        record.fail(error_type.value, message, stage=stage or record.error_stage)
    store.save(manifest)


def drop_chunks(
    checkpoints: CheckpointStore, chunks: list[Chunk], workspace: Path, *, text: bool
) -> None:
    """Forget the audio of ``chunks``, and their translation too when ``text`` is set.

    The files go as well: the merge reads chunk audio by name, so a leftover half
    of a chapter must not look finished.
    """
    stages = _AUDIO_STAGES | _TEXT_STAGES if text else _AUDIO_STAGES
    checkpoints.drop(chunk_ids={chunk.id for chunk in chunks}, stages=stages)
    for chunk in chunks:
        for path in (workspace / "audio").glob(f"{chunk.id}.*"):
            path.unlink(missing_ok=True)


def failed_chapters_summary(manifest: ChapterManifest) -> tuple[ErrorType, str, str | None] | None:
    """Error type, message, and stage for a job that ended with failed chapters."""
    failed = [item for item in manifest.chapters if item.status is ChapterStatus.FAILED]
    if not failed:
        return None
    first = failed[0]
    return (
        ErrorType(first.error_type or ErrorType.WORKER_FAILED.value),
        f"{len(failed)} of {len(manifest.chapters)} chapters failed: {first.message}",
        first.error_stage,
    )


def is_failed_chapters_message(message: str | None) -> bool:
    return " chapters failed: " in (message or "")
