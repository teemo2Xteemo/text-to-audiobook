"""Finds jobs whose queue entry was lost and queues them again, without a worker restart.

It runs in its own process: RQ blocks the main one, and a thread there would be
copied into every task that RQ forks.
"""

from __future__ import annotations

import asyncio
import logging
import signal
import time
import uuid
from collections.abc import Callable
from multiprocessing import Process, parent_process

from redis import Redis

from app.application.jobs import JobService
from app.config.factory import build_job_service
from app.config.logging import configure_logging
from app.config.settings import Settings

logger = logging.getLogger(__name__)

LEASE_KEY = "jobs:reconciler"


class Lease:
    """Lets one worker at a time do the sweeps. Two by accident are harmless."""

    def __init__(self, client: Redis, *, ttl_seconds: int) -> None:
        self._client = client
        self._ttl = ttl_seconds
        self._token = uuid.uuid4().hex.encode()

    def hold(self) -> bool:
        if self._client.set(LEASE_KEY, self._token, nx=True, ex=self._ttl):
            return True
        if self._client.get(LEASE_KEY) != self._token:
            return False
        self._client.expire(LEASE_KEY, self._ttl)
        return True


class Reconciler:
    def __init__(self, build_service: Callable[[], JobService], lease: Lease) -> None:
        self._build_service = build_service
        self._lease = lease
        self._suspects: frozenset[str] = frozenset()

    def sweep(self) -> None:
        """Never raises: Redis may be the very thing that is down."""
        try:
            if not self._lease.hold():
                self._suspects = frozenset()
                return
            self._suspects = asyncio.run(self._build_service().reconcile(self._suspects))
        except Exception as exc:
            logger.warning(
                "reconcile_failed",
                extra={"job_id": None, "chunk_id": None, "reason": type(exc).__name__},
            )


def start(settings: Settings) -> Process | None:
    if settings.reconcile_interval_seconds == 0:
        return None
    process = Process(target=_run, args=(settings,), daemon=True)
    process.start()
    return process


def _run(settings: Settings) -> None:
    configure_logging(settings.log_level)
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl-C: the worker ends this process.
    interval = settings.reconcile_interval_seconds
    lease = Lease(Redis.from_url(str(settings.redis_url)), ttl_seconds=interval * 3)
    reconciler = Reconciler(lambda: build_job_service(settings), lease)
    parent = parent_process()
    while parent is None or parent.is_alive():
        reconciler.sweep()
        time.sleep(interval)
