import os
import shutil
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel

from app.api.deps import get_cache_index, get_queue_monitor, get_settings
from app.config.settings import Settings
from app.domain.ports import CacheStatsReader, QueueStatsReader

router = APIRouter()


class HealthResponse(BaseModel):
    status: Literal["ok"]
    service: Literal["api"]


class CacheHealthResponse(BaseModel):
    """Counts are ``None`` when Redis is unavailable. The cache itself still works."""

    available: bool
    files: int | None
    size_bytes: int | None
    max_bytes: int
    ttl_days: int
    hits: int | None
    misses: int | None
    hit_ratio: float | None


@router.get("/health", response_model=HealthResponse)
def health() -> HealthResponse:
    return HealthResponse(status="ok", service="api")


class QueueHealth(BaseModel):
    workers: int
    waiting: int


class ReadyResponse(BaseModel):
    ready: bool
    redis: bool
    storage_writable: bool
    disk_free_bytes: int | None
    queues: dict[str, QueueHealth]


@router.get("/health/ready", response_model=ReadyResponse)
def ready(
    response: Response,
    settings: Annotated[Settings, Depends(get_settings)],
    monitor: Annotated[QueueStatsReader, Depends(get_queue_monitor)],
) -> ReadyResponse:
    """503 while a new job could not be accepted. ``/health`` only says the process runs.

    No live worker is not a 503: the API still takes jobs. Alert on ``workers`` instead.
    """
    queues = monitor.read()
    try:
        free = shutil.disk_usage(settings.storage_path).free
        writable = os.access(settings.storage_path, os.W_OK)
    except OSError:
        free, writable = None, False
    is_ready = queues is not None and writable
    if not is_ready:
        response.status_code = 503
    return ReadyResponse(
        ready=is_ready,
        redis=queues is not None,
        storage_writable=writable,
        disk_free_bytes=free,
        queues={
            name: QueueHealth(workers=item.workers, waiting=item.waiting)
            for name, item in (queues or {}).items()
        },
    )


@router.get("/health/cache", response_model=CacheHealthResponse)
def cache_health(
    settings: Annotated[Settings, Depends(get_settings)],
    index: Annotated[CacheStatsReader, Depends(get_cache_index)],
) -> CacheHealthResponse:
    stats = index.stats()
    return CacheHealthResponse(
        available=stats is not None,
        files=stats.files if stats else None,
        size_bytes=stats.size_bytes if stats else None,
        max_bytes=settings.cache_max_bytes,
        ttl_days=settings.cache_ttl_days,
        hits=stats.hits if stats else None,
        misses=stats.misses if stats else None,
        hit_ratio=stats.hit_ratio if stats else None,
    )
