from __future__ import annotations

import asyncio
import re
import time
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from redis.exceptions import RedisError
from rq import Queue, Worker
from rq.job import Callback

from app.domain.errors import DomainError, ErrorType
from app.domain.jobs import QueueStats, QueueTask

RQ_PROCESS_JOB = "app.workers.process_job"
RQ_PROCESS_CHAPTERS = "app.workers.process_chapters"
RQ_ON_CHAPTERS_FAILURE = "app.workers.rq_failure.handle_chapters_failure"
RQ_BUILD_M4B = "app.workers.build_m4b"
RQ_ON_M4B_FAILURE = "app.workers.rq_failure.handle_m4b_failure"
RQ_ON_FAILURE = "app.workers.rq_failure.handle_rq_failure"
RQ_ON_SUCCESS = "app.workers.rq_continue.handle_rq_success"
RQ_QUEUE_NAME = "jobs"
# M4B builds. They take minutes and nobody waits for the next chapter behind one.
RQ_EXPORT_QUEUE_NAME = "exports"

_REGISTRIES = (
    "started_job_registry",
    "failed_job_registry",
    "finished_job_registry",
    "deferred_job_registry",
    "scheduled_job_registry",
)


# ``process-{job}-r{run}``, ``chapters-{job}-{hex}``, ``m4b-{job}-{hex}``; job ids are UUIDs.
_TASK_ID = re.compile(
    r"(process|chapters|m4b)-([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})(?:-|$)"
)


def rq_process_job_id(job_id: str, run_count: int) -> str:
    """Per-run RQ id. The worker is still bookkeeping the previous id when we enqueue."""
    return f"process-{job_id}-r{run_count}"


def _matches_domain(rq_job_id: str, job_id: str) -> bool:
    prefix = f"process-{job_id}"
    return rq_job_id == prefix or rq_job_id.startswith(prefix + "-")


class QueueMonitor:
    def __init__(self, queues: Sequence[Queue]) -> None:
        self._queues = queues

    def read(self) -> dict[str, QueueStats] | None:
        """Per queue name, or ``None`` when Redis does not answer."""
        try:
            return {
                queue.name: QueueStats(
                    # ``Worker.all`` skips workers whose heartbeat expired; ``count`` does not.
                    workers=len(Worker.all(queue=queue)),
                    waiting=queue.count,
                )
                for queue in self._queues
            }
        except RedisError:
            return None


class RQJobQueue:
    def __init__(
        self,
        queue: Queue,
        *,
        job_timeout: int,
        result_ttl: int | None = None,
        m4b_timeout: int | None = None,
        exports: Queue | None = None,
    ) -> None:
        """``exports`` takes the M4B builds. Without it they share ``queue``."""
        self._exports = exports if exports is not None else queue
        self._m4b_timeout = m4b_timeout or job_timeout
        self._queue = queue
        self._job_timeout = job_timeout
        self._result_ttl = result_ttl

    async def enqueue(
        self,
        job_id: str,
        *,
        run_count: int = 0,
        keep_running: bool = False,
    ) -> None:
        try:
            await asyncio.to_thread(self._enqueue_sync, job_id, run_count, keep_running)
        except Exception as exc:
            raise DomainError(ErrorType.STORAGE_FAILED, "failed to enqueue job") from exc

    def _enqueue_sync(self, job_id: str, run_count: int, keep_running: bool) -> None:
        if self._has_queued(job_id, run_count):
            return
        if not keep_running:
            # Crash recovery and user retry drop stale started/failed entries.
            # Continuation must not: the callback runs while that job is still started,
            # and deleting it lets the worker's success path expire the replacement.
            self._drop_not_queued(job_id, run_count)
        rq_job_id = rq_process_job_id(job_id, run_count)
        existing = self._fetch(rq_job_id)
        if existing is not None and _job_status(existing) == "queued":
            return
        if existing is not None:
            if keep_running:
                rq_job_id = f"{rq_job_id}-{uuid.uuid4().hex[:8]}"
            else:
                self._delete(existing, rq_job_id)
        payload: dict[str, object] = {
            "job_id": rq_job_id,
            "job_timeout": self._job_timeout,
            "on_failure": Callback(RQ_ON_FAILURE),
            "on_success": Callback(RQ_ON_SUCCESS),
        }
        if self._result_ttl is not None:
            payload["result_ttl"] = self._result_ttl
        self._queue.enqueue(RQ_PROCESS_JOB, job_id, **payload)

    async def enqueue_chapters(
        self, job_id: str, *, meta: Mapping[str, object] | None = None
    ) -> None:
        """Extra entries are harmless: a run with no waiting request ends at once."""
        await self._enqueue_task(
            RQ_PROCESS_CHAPTERS,
            job_id,
            "chapters",
            self._job_timeout,
            RQ_ON_CHAPTERS_FAILURE,
            meta=meta,
        )

    async def enqueue_m4b(self, job_id: str) -> None:
        await self._enqueue_task(
            RQ_BUILD_M4B,
            job_id,
            "m4b",
            self._m4b_timeout,
            RQ_ON_M4B_FAILURE,
            queue=self._exports,
        )

    async def live_tasks(self) -> frozenset[tuple[QueueTask, str]]:
        try:
            return await asyncio.to_thread(self._live_tasks_sync)
        except Exception as exc:
            raise DomainError(ErrorType.STORAGE_FAILED, "failed to read the job queue") from exc

    def _live_tasks_sync(self) -> frozenset[tuple[QueueTask, str]]:
        rq_ids: list[str] = []
        queues = [self._queue] if self._exports is self._queue else [self._queue, self._exports]
        for queue in queues:
            rq_ids += queue.job_ids
            rq_ids += queue.deferred_job_registry.get_job_ids(cleanup=False)
            rq_ids += queue.scheduled_job_registry.get_job_ids(cleanup=False)
            # A worker keeps extending the score of its entry, so an old score is a dead
            # worker. ``get_job_ids`` would hide that, or fail the job while cleaning up.
            started = queue.started_job_registry
            running = queue.connection.zrangebyscore(started.key, time.time(), "+inf")
            rq_ids.extend(started.parse_job_id(entry) for entry in running)
        matches = (_TASK_ID.match(str(rq_id)) for rq_id in rq_ids)
        return frozenset((QueueTask(m.group(1)), m.group(2)) for m in matches if m is not None)

    async def _enqueue_task(
        self,
        task: str,
        job_id: str,
        prefix: str,
        timeout: int,
        on_failure: str,
        *,
        meta: Mapping[str, object] | None = None,
        queue: Queue | None = None,
    ) -> None:
        payload: dict[str, object] = {
            "job_id": f"{prefix}-{job_id}-{uuid.uuid4().hex[:8]}",
            "job_timeout": timeout,
            "on_failure": Callback(on_failure),
        }
        if meta:
            payload["meta"] = dict(meta)
        if self._result_ttl is not None:
            payload["result_ttl"] = self._result_ttl
        try:
            await asyncio.to_thread((queue or self._queue).enqueue, task, job_id, **payload)
        except Exception as exc:
            raise DomainError(ErrorType.STORAGE_FAILED, "failed to enqueue job") from exc

    def _has_queued(self, job_id: str, run_count: int) -> bool:
        for rq_id in self._candidate_ids(job_id, run_count):
            existing = self._fetch(rq_id)
            if existing is not None and _job_status(existing) == "queued":
                return True
        return False

    def _drop_not_queued(self, job_id: str, run_count: int) -> None:
        for rq_id in self._candidate_ids(job_id, run_count):
            existing = self._fetch(rq_id)
            if existing is None or _job_status(existing) == "queued":
                continue
            self._delete(existing, rq_id)

    def _delete(self, existing: Any, rq_id: str) -> None:
        try:
            existing.delete()
        except ValueError:
            # RQ lets the execution of a dead worker expire, then cannot delete the job
            # that still lists it. The started entry has to go too: RQ would later report
            # it as abandoned, and that failure would hit the new run.
            started = self._queue.started_job_registry
            for entry in self._queue.connection.zrange(started.key, 0, -1):
                if started.parse_job_id(entry) == rq_id:
                    self._queue.connection.zrem(started.key, entry)
            self._queue.connection.delete(existing.execution_registry.key)
            existing.delete()

    def _candidate_ids(self, job_id: str, run_count: int) -> list[str]:
        ordered: list[str] = []
        seen: set[str] = set()

        def add(value: object) -> None:
            text = str(value)
            if text in seen or not _matches_domain(text, job_id):
                return
            seen.add(text)
            ordered.append(text)

        add(f"process-{job_id}")
        add(rq_process_job_id(job_id, run_count))
        job_ids = getattr(self._queue, "job_ids", None)
        if job_ids:
            for rq_id in list(job_ids):
                add(rq_id)
        # Queued ids plus registry membership. FinishedJobRegistry only holds
        # ids until result_ttl, which is enough to avoid clobbering a live run.
        for name in _REGISTRIES:
            registry = getattr(self._queue, name, None)
            getter = getattr(registry, "get_job_ids", None)
            if not callable(getter):
                continue
            try:
                # Without the cleanup, which runs the failure hooks of abandoned entries.
                ids = getter(cleanup=False)
            except Exception:
                continue
            for rq_id in ids:
                add(rq_id)
        return ordered

    def _fetch(self, rq_job_id: str) -> object | None:
        fetch_job = getattr(self._queue, "fetch_job", None)
        if not callable(fetch_job):
            return None
        return fetch_job(rq_job_id)


def _job_status(job: object) -> str:
    getter = getattr(job, "get_status", None)
    if not callable(getter):
        return ""
    try:
        return str(getter(refresh=False))
    except TypeError:
        return str(getter())
