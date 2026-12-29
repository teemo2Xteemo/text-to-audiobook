"""RQ entry for the M4B export."""

from __future__ import annotations

import asyncio
import logging

from app.application.m4b_export import build_m4b as export_m4b
from app.config.factory import build_audio_processor, build_job_service
from app.config.settings import Settings
from app.domain.m4b import M4bStatus
from app.infrastructure.fs_storage import FilesystemJobStorage
from app.infrastructure.job_lock import job_lock
from app.infrastructure.m4b_state_fs import FilesystemM4bState

logger = logging.getLogger(__name__)

# Lets the encoder stop by itself, with a clear message, before RQ kills the task.
_TIMEOUT_MARGIN_SECONDS = 30.0


def build_m4b(job_id: str) -> None:
    asyncio.run(_build(job_id))


async def _build(job_id: str) -> None:
    settings = Settings()
    workspace = settings.storage_path / "jobs" / job_id
    job = await FilesystemJobStorage(settings.storage_path).get_job(job_id)
    if job is None:
        logger.error("worker_job_missing", extra={"job_id": job_id, "chunk_id": None})
        return
    store = FilesystemM4bState(workspace)
    # Its own lock: a chapter retry may run during a long encode.
    async with job_lock(workspace / "exports") as held:
        if not held or store.load().status is not M4bStatus.BUILDING:
            return
        timeout = float(settings.m4b_build_timeout_seconds)
        state = await export_m4b(
            job=job,
            manifest=build_job_service(settings).load_chapter_manifest(job_id),
            workspace=workspace,
            audio=build_audio_processor(settings),
            store=store,
            bitrate_kbps=settings.m4b_bitrate_kbps,
            timeout_seconds=max(timeout / 2, timeout - _TIMEOUT_MARGIN_SECONDS),
        )
    logger.info(
        "m4b_finished",
        extra={"job_id": job_id, "chunk_id": None, "status": state.status.value},
    )
