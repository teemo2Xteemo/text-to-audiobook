from fastapi import Request

from app.application.capabilities import CapabilitiesService
from app.application.jobs import JobService
from app.config.factory import (
    build_cache_index,
    build_capabilities_service,
    build_job_service,
    build_language_detector,
    build_queue_monitor,
    build_tts_engines,
    build_tts_provider,
)
from app.config.settings import Settings
from app.domain.ports import CacheStatsReader, LanguageDetector, QueueStatsReader, TTSProvider


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_job_service(request: Request) -> JobService:
    existing = getattr(request.app.state, "job_service", None)
    if existing is not None:
        return existing
    created = build_job_service(request.app.state.settings, tts_engines=get_tts_engines(request))
    request.app.state.job_service = created
    return created


def get_capabilities_service(request: Request) -> CapabilitiesService:
    existing = getattr(request.app.state, "capabilities_service", None)
    if existing is not None:
        return existing
    created = build_capabilities_service(
        request.app.state.settings, tts_engines=get_tts_engines(request)
    )
    request.app.state.capabilities_service = created
    return created


def get_cache_index(request: Request) -> CacheStatsReader:
    existing = getattr(request.app.state, "cache_index", None)
    if existing is not None:
        return existing
    created = build_cache_index(request.app.state.settings)
    request.app.state.cache_index = created
    return created


def get_queue_monitor(request: Request) -> QueueStatsReader:
    existing = getattr(request.app.state, "queue_monitor", None)
    if existing is not None:
        return existing
    created = build_queue_monitor(request.app.state.settings)
    request.app.state.queue_monitor = created
    return created


def get_language_detector(request: Request) -> LanguageDetector:
    existing = getattr(request.app.state, "language_detector", None)
    if existing is not None:
        return existing
    created = build_language_detector(request.app.state.settings)
    request.app.state.language_detector = created
    return created


def get_tts_provider(request: Request) -> TTSProvider:
    existing = getattr(request.app.state, "tts_provider", None)
    if existing is not None:
        return existing
    settings = request.app.state.settings
    shared = get_tts_engines(request).get(settings.tts_provider.strip().lower())
    # Building again surfaces the configuration error behind a ``None`` engine.
    created = shared if shared is not None else build_tts_provider(settings)
    request.app.state.tts_provider = created
    return created


def get_tts_engines(request: Request) -> dict[str, TTSProvider | None]:
    existing = getattr(request.app.state, "tts_engines", None)
    if existing is not None:
        return existing
    created = build_tts_engines(request.app.state.settings)
    request.app.state.tts_engines = created
    return created
