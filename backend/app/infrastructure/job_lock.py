"""The per-job ``.lock`` file. Whoever holds it is the only writer of that workspace."""

from __future__ import annotations

import asyncio
import fcntl
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

_POLL_SECONDS = 0.5


@asynccontextmanager
async def job_lock(workspace: Path, *, wait_seconds: float = 0.0) -> AsyncIterator[bool]:
    """Yield True while holding the lock, or False when it stayed taken."""
    workspace.mkdir(parents=True, exist_ok=True)
    give_up_at = time.monotonic() + wait_seconds
    with (workspace / ".lock").open("a+", encoding="utf-8") as handle:
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= give_up_at:
                    yield False
                    return
                await asyncio.sleep(_POLL_SECONDS)
        try:
            yield True
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
