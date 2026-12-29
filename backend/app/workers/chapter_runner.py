"""RQ entry for retrying or regenerating single chapters of a finished job."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import replace

from app.application.pipeline.chapter_retry import ChapterRun, record_chapter_error
from app.application.pipeline.orchestrator import PipelineOrchestrator
from app.config.factory import (
    ProviderConfigurationError,
    build_job_service,
    build_orchestrator,
    settings_for_translation_pin,
    settings_for_tts_pin,
)
from app.config.settings import Settings
from app.domain.errors import ErrorType
from app.domain.jobs import Job, is_terminal
from app.infrastructure.chapter_manifest_fs import FilesystemChapterManifest
from app.infrastructure.chapter_requests_fs import FilesystemChapterRequests
from app.infrastructure.fs_storage import FilesystemJobStorage
from app.infrastructure.job_lock import job_lock

logger = logging.getLogger(__name__)

_LOCK_WAIT_SECONDS = 30.0
_MAX_STALLED_RUNS = 3


def process_chapters(job_id: str) -> None:
    """Work through every accepted chapter retry of one job."""
    asyncio.run(_process(job_id))


async def _process(job_id: str) -> None:
    settings = Settings()
    workspace = settings.storage_path / "jobs" / job_id
    requests = FilesystemChapterRequests(workspace)
    deadline = time.monotonic() + settings.effective_job_run_budget_seconds
    service = build_job_service(settings)
    # A retry accepted while the lock was being released still has to run.
    while requests.list():
        async with job_lock(workspace, wait_seconds=_LOCK_WAIT_SECONDS) as held:
            if not held:
                # The holder is another chapter run, which reads the same requests.
                logger.info("worker_chapters_locked", extra={"job_id": job_id, "chunk_id": None})
                return
            finished = await _drain(settings, job_id, requests, deadline)
        if not finished:
            await service.enqueue_chapters(job_id)
            return
    await service.settle_after_chapters(job_id)


async def _drain(
    settings: Settings, job_id: str, requests: FilesystemChapterRequests, deadline: float
) -> bool:
    """Run the waiting requests. False when the run budget ended first."""
    workspace = settings.storage_path / "jobs" / job_id
    job = await FilesystemJobStorage(settings.storage_path).get_job(job_id)
    if job is None or not is_terminal(job.status):
        # A whole-job run owns the chapters now and redoes the failed ones itself.
        for request in requests.list():
            requests.remove(request.ordinal)
        return True
    manifest_store = FilesystemChapterManifest(workspace)
    try:
        orchestrator = _orchestrator(settings, job)
    except ProviderConfigurationError as exc:
        for request in requests.list():
            record_chapter_error(
                manifest_store,
                request.ordinal,
                ErrorType.PROVIDER_CONFIGURATION_ERROR,
                str(exc),
            )
            requests.remove(request.ordinal)
        return True
    while waiting := requests.list():
        request = waiting[0]
        if request.stalled_runs >= _MAX_STALLED_RUNS:
            record_chapter_error(
                manifest_store,
                request.ordinal,
                ErrorType.WORKER_FAILED,
                f"the worker stopped {_MAX_STALLED_RUNS} times on this chapter",
            )
            requests.remove(request.ordinal)
            continue
        if time.monotonic() >= deadline:
            return False
        # Counted before the work, so a run that dies without a trace still counts.
        request = replace(request, stalled_runs=request.stalled_runs + 1)
        requests.save(request)
        outcome = await _run_one(orchestrator, job, request, requests, workspace, deadline)
        if outcome is ChapterRun.YIELDED:
            requests.save(replace(request, started=True, stalled_runs=0))
            return False
        requests.remove(request.ordinal)
    return True


async def _run_one(  # type: ignore[no-untyped-def]
    orchestrator: PipelineOrchestrator, job, request, requests, workspace, deadline
) -> ChapterRun:
    def _mark_started() -> None:
        requests.save(replace(request, started=True))

    return await orchestrator.run_chapter(
        job, request, workspace=workspace, deadline=deadline, on_started=_mark_started
    )


def _orchestrator(settings: Settings, job: Job) -> PipelineOrchestrator:
    return build_orchestrator(
        settings_for_translation_pin(settings_for_tts_pin(settings, job), job),
        for_mode=job.mode,
        normalizer_settings=settings if job.normalize_text else None,
    )
