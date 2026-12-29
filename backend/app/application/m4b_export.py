"""Build one M4B with chapter markers from the finished chapter files."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from app.domain.audio import ChapterMark
from app.domain.chapters import ChapterManifest, ChapterStatus, chapter_disk_name
from app.domain.errors import DomainError, ErrorType
from app.domain.jobs import Job
from app.domain.m4b import M4bState, M4bStatus, chapters_signature
from app.domain.ports import AudioProcessor, M4bStateStore

_PROGRESS_STEP = 0.01


def m4b_path(workspace: Path) -> Path:
    return workspace / "exports" / "book.m4b"


def book_title(job: Job) -> str:
    return (job.source_name or f"audiobook-{job.id[:8]}").replace("_", " ")


async def build_m4b(
    *,
    job: Job,
    manifest: ChapterManifest | None,
    workspace: Path,
    audio: AudioProcessor,
    store: M4bStateStore,
    bitrate_kbps: int,
    timeout_seconds: float,
) -> M4bState:
    """Encode the book. A failure is stored in the state, not raised."""
    destination = m4b_path(workspace)
    state = M4bState(M4bStatus.BUILDING)
    reported = 0.0

    def _progress(done: float) -> None:
        nonlocal reported
        if done - reported >= _PROGRESS_STEP:
            reported = done
            store.save(replace(state, progress=round(done, 2)))

    try:
        if manifest is None or any(
            item.status is not ChapterStatus.READY for item in manifest.chapters
        ):
            raise DomainError(ErrorType.INVALID_INPUT, "not every chapter is ready")
        # Taken before the encode: a chapter replaced meanwhile makes the result stale.
        signature = chapters_signature(manifest)
        sources: list[Path] = []
        marks: list[ChapterMark] = []
        start_ms = 0
        for record in manifest.chapters:
            source = workspace / chapter_disk_name(record.ordinal, job.output_format.value)
            if not source.is_file():
                raise DomainError(ErrorType.STORAGE_FAILED, "chapter artifact missing")
            length = record.duration_ms
            if length is None:
                length = await audio.get_duration_ms(source)
            sources.append(source)
            marks.append(ChapterMark(record.title, start_ms, start_ms + length))
            start_ms += length
        await audio.export_m4b(
            sources,
            marks,
            destination,
            title=book_title(job),
            bitrate_kbps=bitrate_kbps,
            timeout_seconds=timeout_seconds,
            on_progress=_progress,
        )
        state = M4bState(M4bStatus.READY, signature=signature, progress=1.0)
    except DomainError as exc:
        state = M4bState(M4bStatus.FAILED, message=exc.message)
    except OSError:
        state = M4bState(M4bStatus.FAILED, message="failed to write the M4B file")
    store.save(state)
    return state
