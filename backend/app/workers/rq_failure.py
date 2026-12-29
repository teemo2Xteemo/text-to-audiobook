"""RQ failure hooks: map worker kill/timeout onto the domain job FSM."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
from contextlib import suppress
from typing import Any

from rq.timeouts import JobTimeoutException

from app.config.factory import ProviderConfigurationError, build_job_service
from app.config.settings import Settings
from app.domain.errors import DomainError, ErrorType
from app.infrastructure.rq_queue import RQ_BUILD_M4B, RQ_PROCESS_CHAPTERS, RQ_PROCESS_JOB

logger = logging.getLogger(__name__)


def handle_rq_failure(
    job: Any, connection: Any, exc_type: Any, exc_value: Any, traceback: Any
) -> None:
    """RQ ``on_failure`` callback: ``(job, connection, *exc_info)``."""
    del connection, traceback
    _apply(job, exc_type, exc_value)


def handle_chapters_failure(
    job: Any, connection: Any, exc_type: Any, exc_value: Any, traceback: Any
) -> None:
    """A chapter run was killed. Its requests are still on disk, so run them again.

    The task's ``meta`` counts the runs that changed nothing, because the disk
    itself may be what fails.
    """
    del connection, exc_type, exc_value, traceback
    job_id = _domain_job_id(job)
    if not job_id:
        return
    try:
        asyncio.run(build_job_service(Settings()).continue_chapters(job_id, _meta(job)))
    except Exception:
        logger.exception("rq_failure_callback_failed", extra={"job_id": job_id, "chunk_id": None})


def handle_m4b_failure(
    job: Any, connection: Any, exc_type: Any, exc_value: Any, traceback: Any
) -> None:
    """A killed export must not stay in ``building``."""
    del connection, exc_type, exc_value, traceback
    job_id = _domain_job_id(job)
    if not job_id:
        return
    try:
        build_job_service(Settings()).fail_m4b(job_id, "the M4B build was stopped")
    except Exception:
        logger.exception("rq_failure_callback_failed", extra={"job_id": job_id, "chunk_id": None})


def handle_worker_exception(job: Any, exc_type: Any, exc_value: Any, traceback: Any) -> None:
    """RQ ``exception_handlers`` omit the connection argument used by ``on_failure``.

    RQ calls ``on_failure`` first and this handler second. ``continue_after_timeout``
    is idempotent per RQ id, so a timeout that the callback already continued is
    a no-op here. If that callback raised before it saved, this call still
    continues or fails the job.
    """
    if str(getattr(job, "func_name", RQ_PROCESS_JOB)) != RQ_PROCESS_JOB:
        return  # Other tasks report through their own ``on_failure``.
    handle_rq_failure(job, None, exc_type, exc_value, traceback)


def handle_work_horse_killed(job: Any, retpid: int, ret_val: int, rusage: Any) -> None:
    """The process that ran the task died without a word, for example out of memory.

    RQ runs no ``on_failure`` callback then, so the job would keep its last status
    until the next worker boot.
    """
    del ret_val, rusage
    _kill_leftover_children(retpid)
    task = str(getattr(job, "func_name", RQ_PROCESS_JOB))
    if task == RQ_PROCESS_CHAPTERS:
        handle_chapters_failure(job, None, None, None, None)
        return
    if task == RQ_BUILD_M4B:
        handle_m4b_failure(job, None, None, None, None)
        return
    job_id = _domain_job_id(job)
    if not job_id:
        return
    try:
        asyncio.run(build_job_service(Settings()).recover_killed(job_id))
    except Exception:
        logger.exception("rq_failure_callback_failed", extra={"job_id": job_id, "chunk_id": None})


def _kill_leftover_children(retpid: int) -> None:
    """The task led its own process group, so its FFmpeg is still in it."""
    if retpid <= 0:
        return
    with suppress(OSError):
        os.killpg(retpid, signal.SIGKILL)


def _apply(job: Any, exc_type: Any, exc_value: Any) -> None:
    job_id = _domain_job_id(job)
    if not job_id:
        logger.error("rq_failure_missing_job_id", extra={"job_id": None, "chunk_id": None})
        return
    try:
        asyncio.run(_mark(job_id, exc_type, exc_value, rq_job_id=_rq_job_id(job)))
    except Exception:
        logger.exception("rq_failure_callback_failed", extra={"job_id": job_id, "chunk_id": None})


async def _mark(
    job_id: str,
    exc_type: Any,
    exc_value: Any,
    *,
    rq_job_id: str | None = None,
) -> None:
    settings = Settings()
    service = build_job_service(settings)
    if exc_type is JobTimeoutException or isinstance(exc_value, JobTimeoutException):
        await service.continue_after_timeout(
            job_id,
            timeout_seconds=settings.rq_job_timeout_seconds,
            rq_job_id=rq_job_id,
        )
        return
    error_type, message = _map_error(exc_type, exc_value, settings.rq_job_timeout_seconds)
    await service.mark_failed(job_id, error_type, message)


def _meta(job: Any) -> dict[str, object]:
    meta = getattr(job, "meta", None)
    return dict(meta) if isinstance(meta, dict) else {}


def _rq_job_id(job: Any) -> str | None:
    raw = getattr(job, "id", None)
    return str(raw) if raw else None


def _domain_job_id(job: Any) -> str | None:
    args = getattr(job, "args", None) or ()
    if args:
        raw = args[0]
        if raw:
            return str(raw)
    kwargs = getattr(job, "kwargs", None) or {}
    raw = kwargs.get("job_id")
    return str(raw) if raw else None


def _map_error(exc_type: Any, exc_value: Any, timeout_seconds: int) -> tuple[ErrorType, str]:
    if isinstance(exc_value, DomainError):
        return exc_value.error_type, exc_value.message
    if exc_type is JobTimeoutException or isinstance(exc_value, JobTimeoutException):
        return ErrorType.TIMEOUT, f"job exceeded the worker timeout ({timeout_seconds}s)"
    if exc_type is ProviderConfigurationError or isinstance(exc_value, ProviderConfigurationError):
        return ErrorType.PROVIDER_CONFIGURATION_ERROR, str(exc_value)
    if exc_type is ValueError or isinstance(exc_value, ValueError):
        msg = str(exc_value)
        if "API_KEY" in msg or "TRANSLATION_PROVIDER" in msg:
            return ErrorType.PROVIDER_CONFIGURATION_ERROR, msg
    name = getattr(exc_type, "__name__", None)
    if not name and exc_value is not None:
        name = type(exc_value).__name__
    if not name:
        name = "Exception"
    return ErrorType.WORKER_FAILED, f"worker task failed ({name})"
