import asyncio
import time
from importlib import import_module

from rq.job import Callback

from app.infrastructure.rq_queue import (
    RQ_ON_FAILURE,
    RQ_ON_SUCCESS,
    RQ_PROCESS_JOB,
    RQJobQueue,
    rq_process_job_id,
)


class _CaptureQueue:
    def __init__(self) -> None:
        self.kwargs: dict[str, object] = {}
        self.args: tuple[object, ...] = ()

    def enqueue(self, *args: object, **kwargs: object) -> None:
        self.args = args
        self.kwargs = kwargs


def test_enqueue_sets_timeout_and_on_failure() -> None:
    queue = _CaptureQueue()
    asyncio.run(RQJobQueue(queue, job_timeout=1800).enqueue("11111111-1111-1111-1111-111111111111"))
    assert queue.args[0] == RQ_PROCESS_JOB
    assert queue.kwargs["job_timeout"] == 1800
    on_failure = queue.kwargs["on_failure"]
    assert isinstance(on_failure, Callback)
    assert on_failure.name == RQ_ON_FAILURE
    on_success = queue.kwargs["on_success"]
    assert isinstance(on_success, Callback)
    assert on_success.name == RQ_ON_SUCCESS


def test_rq_on_failure_path_resolves() -> None:
    module_path, name = RQ_ON_FAILURE.rsplit(".", 1)
    assert callable(getattr(import_module(module_path), name))


def test_rq_on_success_path_resolves() -> None:
    module_path, name = RQ_ON_SUCCESS.rsplit(".", 1)
    assert callable(getattr(import_module(module_path), name))


def test_enqueue_runs_in_worker_thread() -> None:
    import threading

    main_thread = threading.current_thread()
    seen: list[threading.Thread] = []

    class _ThreadQueue(_CaptureQueue):
        def enqueue(self, *args: object, **kwargs: object) -> None:
            seen.append(threading.current_thread())
            super().enqueue(*args, **kwargs)

    queue = _ThreadQueue()
    asyncio.run(RQJobQueue(queue, job_timeout=1800).enqueue("11111111-1111-1111-1111-111111111111"))  # type: ignore[arg-type]
    assert len(seen) == 1
    assert seen[0] is not main_thread


def test_enqueue_uses_deterministic_job_id_and_skips_when_already_queued() -> None:
    job_id = "11111111-1111-1111-1111-111111111111"

    class _ExistingJob:
        def __init__(self, status: str) -> None:
            self._status = status

        def get_status(self, refresh: bool = True) -> str:
            del refresh
            return self._status

        def delete(self) -> None:
            return None

    class _DedupQueue(_CaptureQueue):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0
            self.existing: dict[str, _ExistingJob] = {}

        def fetch_job(self, rq_job_id: str) -> _ExistingJob | None:
            return self.existing.get(rq_job_id)

        def enqueue(self, *args: object, **kwargs: object) -> None:
            self.calls += 1
            super().enqueue(*args, **kwargs)
            rq_id = str(kwargs["job_id"])
            self.existing[rq_id] = _ExistingJob("queued")

    queue = _DedupQueue()
    rq_queue = RQJobQueue(queue, job_timeout=1800)  # type: ignore[arg-type]
    asyncio.run(rq_queue.enqueue(job_id))
    asyncio.run(rq_queue.enqueue(job_id))
    assert queue.calls == 1
    assert queue.kwargs["job_id"] == rq_process_job_id(job_id, 0)

    # When the previous RQ job is failed/finished, re-enqueueing is allowed (e.g. retry)
    queue.existing[rq_process_job_id(job_id, 0)] = _ExistingJob("failed")
    asyncio.run(rq_queue.enqueue(job_id))
    assert queue.calls == 2


def test_enqueue_replaces_stale_started_entry_after_crash() -> None:
    job_id = "11111111-1111-1111-1111-111111111111"
    rq_id = f"process-{job_id}"
    deleted: list[str] = []

    class _StartedJob:
        def get_status(self, refresh: bool = True) -> str:
            del refresh
            return "started"

        def delete(self) -> None:
            deleted.append(rq_id)

    class _CrashedQueue(_CaptureQueue):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def fetch_job(self, rq_job_id: str) -> _StartedJob | None:
            return _StartedJob() if rq_job_id == rq_id else None

        def enqueue(self, *args: object, **kwargs: object) -> None:
            self.calls += 1
            super().enqueue(*args, **kwargs)

    queue = _CrashedQueue()
    asyncio.run(RQJobQueue(queue, job_timeout=1800).enqueue(job_id))  # type: ignore[arg-type]
    assert deleted == [rq_id]
    assert queue.calls == 1
    assert queue.kwargs["job_id"] == rq_process_job_id(job_id, 0)


def test_keep_running_enqueues_a_new_id_without_deleting_the_started_job() -> None:
    job_id = "11111111-1111-1111-1111-111111111111"
    started_id = rq_process_job_id(job_id, 0)
    deleted: list[str] = []

    class _Row:
        def __init__(self, status: str) -> None:
            self._status = status

        def get_status(self, refresh: bool = False) -> str:
            del refresh
            return self._status

        def delete(self) -> None:
            deleted.append(self._status)

    class _LiveQueue(_CaptureQueue):
        def __init__(self) -> None:
            super().__init__()
            self.rows = {started_id: _Row("started")}

        def fetch_job(self, rq_job_id: str) -> _Row | None:
            return self.rows.get(rq_job_id)

        def enqueue(self, *args: object, **kwargs: object) -> None:
            super().enqueue(*args, **kwargs)
            self.rows[str(kwargs["job_id"])] = _Row("queued")

    queue = _LiveQueue()
    asyncio.run(
        RQJobQueue(queue, job_timeout=30).enqueue(job_id, run_count=1, keep_running=True)  # type: ignore[arg-type]
    )
    assert deleted == []
    assert queue.kwargs["job_id"] == rq_process_job_id(job_id, 1)
    assert started_id in queue.rows


def test_keep_running_suffixes_the_id_when_that_run_is_already_finished() -> None:
    job_id = "11111111-1111-1111-1111-111111111111"
    finished_id = rq_process_job_id(job_id, 2)

    class _Row:
        def __init__(self, status: str) -> None:
            self._status = status

        def get_status(self, refresh: bool = False) -> str:
            del refresh
            return self._status

        def delete(self) -> None:
            raise AssertionError("finished row must stay while the worker is bookkeeping it")

    class _FinishedQueue(_CaptureQueue):
        def __init__(self) -> None:
            super().__init__()
            self.rows = {finished_id: _Row("finished")}

        def fetch_job(self, rq_job_id: str) -> _Row | None:
            return self.rows.get(rq_job_id)

        def enqueue(self, *args: object, **kwargs: object) -> None:
            super().enqueue(*args, **kwargs)

    queue = _FinishedQueue()
    asyncio.run(
        RQJobQueue(queue, job_timeout=30).enqueue(job_id, run_count=2, keep_running=True)  # type: ignore[arg-type]
    )
    new_id = str(queue.kwargs["job_id"])
    assert new_id.startswith(finished_id + "-")
    assert new_id != finished_id
    assert finished_id in queue.rows


def test_rq_queue_enqueue_cleans_started_job_registry_with_fakeredis() -> None:
    import fakeredis
    from rq import Queue
    from rq.executions import Execution

    client = fakeredis.FakeStrictRedis()
    queue = Queue("test-recovery-queue", connection=client)
    job_id = "11111111-1111-1111-1111-111111111111"
    rq_job_id = f"process-{job_id}"

    job = queue.enqueue(RQ_PROCESS_JOB, job_id, job_id=rq_job_id)
    with client.pipeline() as pipe:
        job.prepare_for_execution("worker-test", pipe)
        Execution.create(job, ttl=300, pipeline=pipe, worker_name="worker-test")
        pipe.execute()

    job.refresh()
    assert job.get_status() == "started"
    assert job.id in queue.started_job_registry

    rq_queue = RQJobQueue(queue, job_timeout=1800)
    asyncio.run(rq_queue.enqueue(job_id))

    fresh_id = rq_process_job_id(job_id, 0)
    assert job.id not in queue.started_job_registry
    assert fresh_id in queue.job_ids
    new_job = queue.fetch_job(fresh_id)
    assert new_job is not None
    assert new_job.get_status() == "queued"


def test_enqueue_chapters_has_its_own_task_and_failure_hook() -> None:
    from app.infrastructure.rq_queue import RQ_ON_CHAPTERS_FAILURE, RQ_PROCESS_CHAPTERS

    queue = _CaptureQueue()
    job_id = "11111111-1111-1111-1111-111111111111"
    asyncio.run(RQJobQueue(queue, job_timeout=1800).enqueue_chapters(job_id))
    assert queue.args == (RQ_PROCESS_CHAPTERS, job_id)
    assert queue.kwargs["job_timeout"] == 1800
    # A whole-job enqueue deletes ids that start with "process-<job id>".
    assert not str(queue.kwargs["job_id"]).startswith("process-")
    on_failure = queue.kwargs["on_failure"]
    assert isinstance(on_failure, Callback)
    for path in (RQ_PROCESS_CHAPTERS, RQ_ON_CHAPTERS_FAILURE):
        module_path, name = path.rsplit(".", 1)
        assert callable(getattr(import_module(module_path), name))
    assert on_failure.name == RQ_ON_CHAPTERS_FAILURE


def test_chapter_task_carries_its_crash_count() -> None:
    queue = _CaptureQueue()
    meta = {"state": "2:0", "stuck": 1}
    asyncio.run(RQJobQueue(queue, job_timeout=1800).enqueue_chapters("a", meta=meta))
    assert queue.kwargs["meta"] == meta


def test_live_tasks_lists_queued_and_running_work_of_every_kind() -> None:
    import fakeredis
    from rq import Queue
    from rq.registry import StartedJobRegistry

    from app.domain.jobs import QueueTask
    from app.infrastructure.rq_queue import RQ_QUEUE_NAME

    redis = fakeredis.FakeRedis()
    rq_queue = Queue(RQ_QUEUE_NAME, connection=redis)
    queue = RQJobQueue(rq_queue, job_timeout=60)
    ids = [f"{digit * 8}-1111-4111-8111-111111111111" for digit in "123456"]
    assert asyncio.run(queue.live_tasks()) == frozenset()

    asyncio.run(queue.enqueue(ids[0]))
    asyncio.run(queue.enqueue(ids[1], run_count=12, keep_running=True))
    asyncio.run(queue.enqueue_chapters(ids[2]))
    asyncio.run(queue.enqueue_m4b(ids[3]))
    started = StartedJobRegistry(RQ_QUEUE_NAME, connection=redis)
    now = int(time.time())
    redis.zadd(started.key, {f"process-{ids[4]}-r0:execution": now + 60})
    # Its worker died: nobody extends the entry any more.
    redis.zadd(started.key, {f"process-{ids[5]}-r0:execution": now - 60})

    assert asyncio.run(queue.live_tasks()) == {
        (QueueTask.PROCESS, ids[0]),
        (QueueTask.PROCESS, ids[1]),
        (QueueTask.CHAPTERS, ids[2]),
        (QueueTask.M4B, ids[3]),
        (QueueTask.PROCESS, ids[4]),
    }
    assert redis.zcard(started.key) == 2  # A look changes nothing.


def test_live_tasks_reports_an_unreachable_queue() -> None:
    import fakeredis
    import pytest
    from rq import Queue

    from app.domain.errors import DomainError, ErrorType

    server = fakeredis.FakeServer()
    server.connected = False
    queue = Queue("jobs", connection=fakeredis.FakeRedis(server=server))
    with pytest.raises(DomainError) as exc:
        asyncio.run(RQJobQueue(queue, job_timeout=60).live_tasks())
    assert exc.value.error_type is ErrorType.STORAGE_FAILED


def test_enqueue_replaces_the_entry_of_a_worker_that_died() -> None:
    """RQ forgets the execution after about 90 s, and then cannot delete its own entry."""
    import fakeredis
    from rq import Queue
    from rq.executions import Execution
    from rq.registry import StartedJobRegistry

    from app.domain.jobs import QueueTask

    job_id = "11111111-1111-4111-8111-111111111111"
    redis = fakeredis.FakeRedis()
    rq_queue = Queue("jobs", connection=redis)
    queue = RQJobQueue(rq_queue, job_timeout=60)
    asyncio.run(queue.enqueue(job_id))
    [rq_id] = rq_queue.job_ids
    job = rq_queue.fetch_job(rq_id)
    assert job is not None
    redis.lrem(rq_queue.key, 0, rq_id)
    job.set_status("started")
    with redis.pipeline() as pipe:
        execution = Execution.create(job, ttl=60, pipeline=pipe)
        pipe.execute()
    started = StartedJobRegistry("jobs", connection=redis)
    redis.delete(execution.key)
    redis.zadd(started.key, {execution.composite_key: time.time() - 60})

    asyncio.run(queue.enqueue(job_id))

    assert rq_queue.job_ids == [rq_id]
    # Left behind, RQ's own cleanup would later report the new run as abandoned.
    assert redis.zcard(started.key) == 0
    assert asyncio.run(queue.live_tasks()) == {(QueueTask.PROCESS, job_id)}


def test_exports_wait_in_their_own_queue_and_still_count_as_live() -> None:
    import fakeredis
    from rq import Queue

    from app.domain.jobs import QueueStats, QueueTask
    from app.infrastructure.rq_queue import RQ_EXPORT_QUEUE_NAME, RQ_QUEUE_NAME, QueueMonitor

    redis = fakeredis.FakeRedis()
    jobs, exports = (Queue(n, connection=redis) for n in (RQ_QUEUE_NAME, RQ_EXPORT_QUEUE_NAME))
    queue = RQJobQueue(jobs, job_timeout=60, exports=exports)
    ids = [f"{digit * 8}-1111-4111-8111-111111111111" for digit in "12"]
    asyncio.run(queue.enqueue(ids[0]))
    asyncio.run(queue.enqueue_m4b(ids[1]))

    assert (jobs.count, exports.count) == (1, 1)
    assert asyncio.run(queue.live_tasks()) == {
        (QueueTask.PROCESS, ids[0]),
        (QueueTask.M4B, ids[1]),
    }
    assert QueueMonitor([jobs, exports]).read() == {
        "jobs": QueueStats(workers=0, waiting=1),
        "exports": QueueStats(workers=0, waiting=1),
    }


def test_queue_monitor_without_redis_reads_nothing() -> None:
    import fakeredis
    from rq import Queue

    from app.infrastructure.rq_queue import QueueMonitor

    server = fakeredis.FakeServer()
    server.connected = False
    queue = Queue("jobs", connection=fakeredis.FakeRedis(server=server))
    assert QueueMonitor([queue]).read() is None
