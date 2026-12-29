from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from app.api.deps import get_cache_index, get_settings
from app.config.settings import Settings
from app.domain.ports import CacheStatsReader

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
