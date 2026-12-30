"""Tells the process that runs a task that its worker is shutting down.

``docker compose up`` and ``stop`` send SIGTERM to the worker only. RQ then waits for the
running task, which can take the whole run budget, until Docker kills everything. So the
worker passes the news on, and the pipeline ends the run at the next chunk.
"""

from __future__ import annotations

import os
import signal
from collections.abc import Callable
from contextlib import suppress

from rq import Worker
from rq.worker import WorkerStatus

_SIGNAL = signal.SIGUSR1


class _Stopping:
    def __init__(self) -> None:
        self._requested = False

    def requested(self) -> bool:
        return self._requested

    def listen(self) -> None:
        signal.signal(_SIGNAL, self._on_signal)

    def _on_signal(self, _signum: int, _frame: object) -> None:
        self._requested = True


stopping = _Stopping()


class DrainingWorker(Worker):
    """An RQ worker whose warm shutdown also ends the running task early."""

    # Called first, so other workers can stop at the same time as this one.
    on_stop: Callable[[], None] | None = None

    def work(self, *args: object, **kwargs: object) -> bool:
        # Before the first fork: the task process inherits the handler, so a signal
        # that arrives while it starts is not lost and does not kill it.
        stopping.listen()
        return super().work(*args, **kwargs)  # type: ignore[arg-type]

    def handle_warm_shutdown_request(self) -> None:
        super().handle_warm_shutdown_request()
        if self.on_stop is not None:
            self.on_stop()
        if self.get_state() == WorkerStatus.BUSY and self.horse_pid:
            with suppress(OSError):
                os.kill(self.horse_pid, _SIGNAL)
