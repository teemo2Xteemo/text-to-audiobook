from __future__ import annotations

import asyncio
import importlib.util
import logging
from dataclasses import replace
from pathlib import Path

from redis import Redis
from redis.backoff import NoBackoff
from redis.retry import Retry
from rq import Queue

from app.application.capabilities import CapabilitiesService
from app.application.jobs import JobService
from app.application.pipeline.artifact_cache import CacheIdentity, PipelineArtifactCache
from app.application.pipeline.conservative_narration import ConservativeNarrationProcessor
from app.application.pipeline.orchestrator import PipelineOrchestrator
from app.config.settings import Settings, parse_tts_default_voice_by_language
from app.domain.jobs import Job, JobMode
from app.domain.ports import (
    AudioProcessor,
    LanguageDetector,
    NarrationProcessor,
    NullTranslationProvider,
    TextNormalizer,
    TranslationProvider,
    TTSProvider,
)
from app.domain.retry import RetryPolicy
from app.domain.translation_profile import TranslationProfile
from app.infrastructure.artifact_cache_fs import FilesystemArtifactCache
from app.infrastructure.artifact_cache_index import IndexedArtifactCache, RedisCacheIndex
from app.infrastructure.artifact_cache_retention import CacheRetention
from app.infrastructure.chapter_manifest_fs import FilesystemChapterManifest
from app.infrastructure.chapter_requests_fs import FilesystemChapterRequests
from app.infrastructure.checkpoint_fs import CheckpointFilesystem
from app.infrastructure.fake_audio import FakeAudioProcessor
from app.infrastructure.ffmpeg_audio import FFmpegAudioProcessor
from app.infrastructure.fs_storage import FilesystemJobStorage
from app.infrastructure.job_store import DualWriteJobStore
from app.infrastructure.m4b_state_fs import FilesystemM4bState
from app.infrastructure.redis_job_store import RedisJobCache
from app.infrastructure.rq_queue import (
    RQ_EXPORT_QUEUE_NAME,
    RQ_QUEUE_NAME,
    QueueMonitor,
    RQJobQueue,
)
from app.infrastructure.shutdown import stopping
from app.providers.translation.fake import FakeTranslationProvider
from app.providers.tts.fake import FakeTTSProvider

logger = logging.getLogger(__name__)

_DAY_SECONDS = 86_400


class ProviderConfigurationError(ValueError):
    """Raised when provider configuration or required credentials are missing."""


class UnknownProviderError(ProviderConfigurationError):
    """Raised when ``TRANSLATION_PROVIDER`` or ``TTS_PROVIDER`` is not registered."""


def _progress_marker_reader(settings: Settings):
    """Checkpoint count on disk, so a timeout between record and status save still counts."""

    def read(job_id: str) -> int:
        from app.domain.errors import DomainError

        workspace = settings.storage_path / "jobs" / job_id
        try:
            raw = CheckpointFilesystem(workspace).load_raw(migrate=False)
        except DomainError:
            return 0
        keys: set[tuple[str, str]] = set()
        for item in raw:
            if not isinstance(item, dict):
                continue
            chunk_id = item.get("chunk_id")
            stage = item.get("stage")
            if chunk_id and stage:
                keys.add((str(chunk_id), str(stage)))
        return len(keys)

    return read


def build_job_service(
    settings: Settings, *, tts_engines: dict[str, TTSProvider | None] | None = None
) -> JobService:
    """``tts_engines`` lets the API share one set of providers (and their voice probes)."""
    filesystem, store, queue = _infrastructure(settings)
    provider, model = translation_pin_from_settings(settings)
    profiles = build_available_translation_profiles(settings)
    engines = tts_engines if tts_engines is not None else build_tts_engines(settings)
    default_engine = settings.tts_provider.strip().lower()
    return JobService(
        jobs=store,
        source_storage=filesystem,
        queue=queue,
        output_bitrate_kbps=settings.output_bitrate_kbps,
        storage_path=settings.storage_path,
        disk_jobs=filesystem,
        max_recovery_attempts=settings.max_recovery_attempts,
        max_stalled_runs=settings.max_stalled_runs,
        max_job_runs=settings.max_job_runs,
        progress_marker_reader=_progress_marker_reader(settings),
        translation_provider=provider,
        translation_model=model,
        available_profiles=profiles,
        tts=engines.get(default_engine),
        tts_engines=engines,
        default_tts_engine=default_engine,
        detector=build_language_detector(settings),
        language_confirm_threshold=settings.language_confirm_threshold,
        text_normalization_available=settings.text_normalization_enabled,
        chapter_manifest_factory=FilesystemChapterManifest,
        chapter_requests_factory=FilesystemChapterRequests,
        m4b_state_factory=FilesystemM4bState,
        fallback_engine=settings.tts_fallback_engine,
        fallback_scope=settings.tts_fallback_scope,
        checkpoint_storage_factory=CheckpointFilesystem,
    )


def _nllb_available() -> bool:
    try:
        return (
            importlib.util.find_spec("transformers") is not None
            and importlib.util.find_spec("sentencepiece") is not None
        )
    except (ImportError, ValueError, AttributeError):
        return False


def _languages_for_provider(provider: str) -> tuple[str, ...]:
    if provider in ("groq", "openrouter"):
        from app.providers.translation.openai_compatible import SUPPORTED_LANGUAGES

        return SUPPORTED_LANGUAGES
    if provider == "gemini":
        from app.providers.translation.gemini import SUPPORTED_LANGUAGES

        return SUPPORTED_LANGUAGES
    if provider == "nllb":
        from app.providers.translation.nllb import SUPPORTED_LANGUAGES

        return SUPPORTED_LANGUAGES
    if provider == "ollama":
        from app.providers.translation.ollama import SUPPORTED_LANGUAGES

        return SUPPORTED_LANGUAGES
    return tuple(FakeTranslationProvider().supported_languages())


def build_available_translation_profiles(settings: Settings) -> list[TranslationProfile]:
    name = settings.translation_provider.strip().lower()
    default_provider, default_model = translation_pin_from_settings(settings)
    if name == "fake":
        return [
            TranslationProfile(
                id="fake",
                provider="fake",
                model="fake",
                label="Fake Translation (Mock)",
                badge="MOCK",
                description="Mock translation for tests",
                is_default=True,
                supported_languages=_languages_for_provider("fake"),
            )
        ]

    profiles: list[TranslationProfile] = []

    gemini_key = (
        settings.gemini_api_key.get_secret_value().strip()
        if settings.gemini_api_key is not None
        else ""
    )
    if gemini_key:
        gemini_langs = _languages_for_provider("gemini")
        profiles.append(
            TranslationProfile(
                id="gemini-3.5-flash",
                provider="gemini",
                model="gemini-3.5-flash",
                label="Google Gemini 3.5 Flash",
                badge="ONLINE",
                description="Natural tone · Recommended",
                supported_languages=gemini_langs,
            )
        )
        profiles.append(
            TranslationProfile(
                id="gemini-2.0-flash",
                provider="gemini",
                model="gemini-2.0-flash",
                label="Google Gemini 2.0 Flash",
                badge="ONLINE",
                description="High speed · Saves quota",
                supported_languages=gemini_langs,
            )
        )

    groq_key = (
        settings.groq_api_key.get_secret_value().strip()
        if settings.groq_api_key is not None
        else ""
    )
    if groq_key:
        from app.providers.translation.openai_compatible import (
            GROQ_GPT_OSS_20B,
            GROQ_GPT_OSS_120B,
            GROQ_QWEN_MODEL,
        )

        groq_langs = _languages_for_provider("groq")
        profiles.append(
            TranslationProfile(
                id="groq-qwen",
                provider="groq",
                model=GROQ_QWEN_MODEL,
                label="Groq (Qwen 27B / Chinese-Vietnamese Specialist)",
                badge="ONLINE",
                description="Specialized for literary Asian stories · Fast",
                supported_languages=groq_langs,
            )
        )
        profiles.append(
            TranslationProfile(
                id="groq-gpt-oss-120b",
                provider="groq",
                model=GROQ_GPT_OSS_120B,
                label="Groq (GPT-OSS 120B)",
                badge="ONLINE",
                description="High capability · Natural flow",
                supported_languages=groq_langs,
            )
        )
        profiles.append(
            TranslationProfile(
                id="groq-gpt-oss-20b",
                provider="groq",
                model=GROQ_GPT_OSS_20B,
                label="Groq (GPT-OSS 20B)",
                badge="ONLINE",
                description="Fast · Higher daily limit",
                supported_languages=groq_langs,
            )
        )

    openrouter_key = (
        settings.openrouter_api_key.get_secret_value().strip()
        if settings.openrouter_api_key is not None
        else ""
    )
    if openrouter_key:
        from app.providers.translation.openai_compatible import OPENROUTER_DEEPSEEK_V4_FLASH

        openrouter_langs = _languages_for_provider("openrouter")
        profiles.append(
            TranslationProfile(
                id="openrouter-deepseek-v4-flash",
                provider="openrouter",
                model=OPENROUTER_DEEPSEEK_V4_FLASH,
                label="OpenRouter (DeepSeek V4 Flash)",
                badge="ONLINE",
                description="Fast · Reasoning off · Default when OpenRouter is selected",
                supported_languages=openrouter_langs,
            )
        )
        profiles.append(
            TranslationProfile(
                id="openrouter-auto",
                provider="openrouter",
                model="openrouter/auto",
                label="OpenRouter (Auto / Best Available)",
                badge="ONLINE",
                description="Auto-routes; served model can vary and may be paid",
                supported_languages=openrouter_langs,
            )
        )

    # The API image has no NLLB packages, but the worker that translates does.
    if default_provider == "nllb" or _nllb_available():
        model_id = settings.nllb_model_id
        is_distilled_600m = "600M" in model_id or "600m" in model_id
        profile_id = "nllb-600m" if is_distilled_600m else f"nllb-{model_id.split('/')[-1]}"
        label = "NLLB-200 (CPU Offline)" if is_distilled_600m else f"NLLB-200 ({model_id})"
        profiles.append(
            TranslationProfile(
                id=profile_id,
                provider="nllb",
                model=model_id,
                label=label,
                badge="OFFLINE",
                description="Runs locally on CPU · Private",
                supported_languages=_languages_for_provider("nllb"),
            )
        )

    if name == "ollama" or default_provider == "ollama":
        profiles.append(
            TranslationProfile(
                id="ollama-gemma",
                provider="ollama",
                model=settings.ollama_translation_model,
                label="Ollama TranslateGemma",
                badge="LOCAL",
                description="Local open source model",
                supported_languages=_languages_for_provider("ollama"),
            )
        )

    # Ensure configured default model is always present in profiles
    matched_idx: int | None = None
    for idx, p in enumerate(profiles):
        if p.provider == default_provider and p.model == default_model:
            matched_idx = idx
            break

    if matched_idx is None:
        slug = default_model.split("/")[-1].replace(":", "-")
        default_id = slug if slug.startswith(default_provider) else f"{default_provider}-{slug}"
        badge = "ONLINE" if default_provider in ("gemini", "groq", "openrouter") else "LOCAL"
        configured_profile = TranslationProfile(
            id=default_id,
            provider=default_provider,
            model=default_model,
            label=f"{default_provider.capitalize()} ({default_model})",
            badge=badge,
            description="Configured server default model",
            supported_languages=_languages_for_provider(default_provider),
        )
        profiles.insert(0, configured_profile)
        matched_idx = 0

    if default_provider == "gemini" and not gemini_key:
        logger.warning(
            "configured_default_provider_gemini_missing_api_key",
            extra={"provider": "gemini", "model": default_model},
        )
    elif default_provider == "groq" and not groq_key:
        logger.warning(
            "configured_default_provider_groq_missing_api_key",
            extra={"provider": "groq", "model": default_model},
        )
    elif default_provider == "openrouter" and not openrouter_key:
        logger.warning(
            "configured_default_provider_openrouter_missing_api_key",
            extra={"provider": "openrouter", "model": default_model},
        )

    return [replace(p, is_default=(i == matched_idx)) for i, p in enumerate(profiles)]


def build_capabilities_service(
    settings: Settings, *, tts_engines: dict[str, TTSProvider | None] | None = None
) -> CapabilitiesService:
    translation = build_translation_provider(settings)
    engines = tts_engines if tts_engines is not None else build_tts_engines(settings)
    default_engine = settings.tts_provider.strip().lower()
    profiles = build_available_translation_profiles(settings)
    return CapabilitiesService(
        translation=translation,
        tts=engines.get(default_engine) or build_tts_provider(settings),
        tts_engines=engines,
        default_tts_engine=default_engine,
        translation_profiles=profiles,
        estimate_defaults={
            "chars_per_second": float(settings.estimate_chars_per_second),
            "preview_wpm": float(settings.tts_preview_wpm),
        },
    )


class _UnusedTTS:
    """Stand-in for translate-only jobs. Synthesize is never called."""

    def voices_for(self, language: str) -> list[object]:
        del language
        return []

    def languages(self) -> set[str]:
        return set()

    def all_voices(self) -> list[object]:
        return []

    async def synthesize(self, text: str, language: str, voice: str, settings: object) -> object:
        del text, language, voice, settings
        raise ProviderConfigurationError("subtitle jobs do not synthesize audio")


def build_orchestrator(
    settings: Settings,
    *,
    for_mode: JobMode | None = None,
    translation_provider: TranslationProvider | None = None,
    normalizer_settings: Settings | None = None,
) -> PipelineOrchestrator:
    """``normalizer_settings`` are the live (unpinned) settings of a job that opted in."""
    filesystem, store, _queue = _infrastructure(settings)
    del filesystem
    if translation_provider is not None:
        translation = translation_provider
    elif for_mode == JobMode.NARRATE:
        translation = NullTranslationProvider()
    else:
        translation = build_translation_provider(settings)
    # Translate-only never speaks, so a missing TTS key must not block the job.
    tts = _UnusedTTS() if for_mode is JobMode.SUBTITLE else build_tts_provider(settings)
    return PipelineOrchestrator(
        translation=translation,
        tts=tts,
        narration=build_narration_processor(),
        detector=build_language_detector(settings),
        audio=build_audio_processor(settings),
        jobs=store,
        artifact_cache=build_artifact_cache(settings, normalizer_settings=normalizer_settings),
        checkpoint_storage_factory=CheckpointFilesystem,
        chapter_manifest_factory=FilesystemChapterManifest,
        max_chars=settings.chunk_max_chars,
        retry_policy=RetryPolicy(
            max_attempts=settings.retry_max_attempts,
            backoff_seconds=settings.retry_backoff_seconds,
            rate_limit_max_attempts=settings.retry_rate_limit_max_attempts,
            rate_limit_backoff_seconds=settings.retry_rate_limit_backoff_seconds,
        ),
        translation_concurrency=settings.chunk_translation_concurrency,
        tts_concurrency=settings.chunk_tts_concurrency,
        chapter_pause_ms=settings.narrate_chapter_pause_ms,
        max_stalled_runs=settings.max_stalled_runs,
        max_job_runs=settings.max_job_runs,
        continue_past_failed_chapters=settings.chapter_failure_mode == "continue",
        prune_chunk_audio=settings.prune_chunk_audio,
        stop_requested=stopping.requested,
        # Built only for jobs that opted in, so a missing LLM key never fails other jobs.
        text_normalizer=(
            build_text_normalizer(normalizer_settings) if normalizer_settings is not None else None
        ),
    )


def build_job_store(settings: Settings) -> DualWriteJobStore:
    _filesystem, store, _queue = _infrastructure(settings)
    return store


def build_source_storage(settings: Settings) -> FilesystemJobStorage:
    filesystem, _store, _queue = _infrastructure(settings)
    return filesystem


def build_translation_provider(settings: Settings) -> TranslationProvider:
    name = settings.translation_provider.strip().lower()
    if name == "fake":
        return FakeTranslationProvider()
    if name == "nllb":
        from app.providers.translation.nllb import NllbTranslationProvider

        return NllbTranslationProvider(model_id=settings.nllb_model_id)
    if name == "ollama":
        from app.providers.translation.ollama import OllamaTranslationProvider

        return OllamaTranslationProvider(
            base_url=settings.ollama_base_url,
            model=settings.ollama_translation_model,
            timeout_seconds=settings.ollama_http_timeout_seconds,
        )
    if name == "gemini":
        api_key = (
            settings.gemini_api_key.get_secret_value().strip()
            if settings.gemini_api_key is not None
            else ""
        )
        if not api_key:
            raise ProviderConfigurationError(
                "GEMINI_API_KEY is required when TRANSLATION_PROVIDER=gemini"
            )
        from app.providers.translation.gemini import GeminiTranslationProvider

        return GeminiTranslationProvider(
            api_key=api_key,
            model=settings.gemini_translation_model,
            base_url=settings.gemini_base_url,
            timeout_seconds=settings.gemini_http_timeout_seconds,
        )
    if name == "groq":
        api_key = (
            settings.groq_api_key.get_secret_value().strip()
            if settings.groq_api_key is not None
            else ""
        )
        if not api_key:
            raise ProviderConfigurationError(
                "GROQ_API_KEY is required when TRANSLATION_PROVIDER=groq"
            )
        from app.providers.translation.openai_compatible import GroqTranslationProvider

        return GroqTranslationProvider(
            api_key=api_key,
            model=settings.groq_translation_model,
            base_url=settings.groq_base_url,
            timeout_seconds=settings.groq_http_timeout_seconds,
        )
    if name == "openrouter":
        api_key = (
            settings.openrouter_api_key.get_secret_value().strip()
            if settings.openrouter_api_key is not None
            else ""
        )
        if not api_key:
            raise ProviderConfigurationError(
                "OPENROUTER_API_KEY is required when TRANSLATION_PROVIDER=openrouter"
            )
        from app.providers.translation.openai_compatible import OpenRouterTranslationProvider

        return OpenRouterTranslationProvider(
            api_key=api_key,
            model=settings.openrouter_translation_model,
            base_url=settings.openrouter_base_url,
            timeout_seconds=settings.openrouter_http_timeout_seconds,
        )
    raise UnknownProviderError(f"unknown TRANSLATION_PROVIDER: {settings.translation_provider}")


def build_language_detector(settings: Settings) -> LanguageDetector:
    from app.providers.language_detection.cpu import CpuLanguageDetector

    return CpuLanguageDetector(min_confidence=settings.language_detect_min_confidence)


def enabled_tts_engines(settings: Settings) -> list[str]:
    """Default engine first, then ``TTS_ENGINES_ENABLED`` (lowercased, deduped)."""
    names = [settings.tts_provider, *settings.tts_engines_enabled.split(",")]
    return list(dict.fromkeys(n.strip().lower() for n in names if n.strip()))


def build_tts_engines(settings: Settings) -> dict[str, TTSProvider | None]:
    engines: dict[str, TTSProvider | None] = {}
    for name in enabled_tts_engines(settings):
        try:
            engines[name] = build_tts_provider(settings.model_copy(update={"tts_provider": name}))
        except ProviderConfigurationError:
            engines[name] = None
    return engines


def settings_for_tts_pin(settings: Settings, job: Job) -> Settings:
    if job.mode is JobMode.SUBTITLE or job.tts_engine is None:
        return settings
    return settings.model_copy(update={"tts_provider": job.tts_engine})


def build_tts_provider(settings: Settings) -> TTSProvider:
    name = settings.tts_provider.strip().lower()
    if name == "fake":
        return FakeTTSProvider(output_dir=_tts_tmp_dir(settings.storage_path))
    if name == "edge":
        from app.providers.tts.edge import EdgeTTSProvider

        return EdgeTTSProvider(
            output_dir=_tts_tmp_dir(settings.storage_path),
            default_voice_by_language=parse_tts_default_voice_by_language(
                settings.tts_default_voice_by_language
            ),
            max_chars=settings.edge_tts_max_chars,
            timeout_seconds=settings.edge_tts_timeout_seconds,
            max_concurrency=settings.edge_tts_max_concurrency,
        )
    if name == "fish":
        from app.providers.tts.fish import FishTTSProvider, parse_fish_voices

        key = settings.fish_audio_api_key
        # A missing key must not fail the build: capabilities reports it via check_available().
        return FishTTSProvider(
            output_dir=_tts_tmp_dir(settings.storage_path),
            api_key=key.get_secret_value() if key else None,
            base_url=settings.fish_audio_base_url,
            model=settings.fish_audio_model,
            voices=parse_fish_voices(settings.fish_audio_voices),
            timeout_seconds=settings.fish_audio_http_timeout_seconds,
            max_concurrency=settings.fish_audio_max_concurrency,
        )
    if name == "vieneu":
        from app.providers.tts.vieneu import VieneuTTSProvider

        return VieneuTTSProvider(
            output_dir=_tts_tmp_dir(settings.storage_path),
            base_url=settings.vieneu_base_url,
            model=settings.vieneu_model,
            timeout_seconds=settings.vieneu_http_timeout_seconds,
            max_concurrency=settings.vieneu_max_concurrency,
        )
    raise UnknownProviderError(f"unknown TTS_PROVIDER: {settings.tts_provider}")


def build_narration_processor() -> NarrationProcessor:
    return ConservativeNarrationProcessor()


def build_audio_processor(settings: Settings) -> AudioProcessor:
    # Fake TTS emits non-media bytes; Edge (and later real TTS) needs FFmpeg normalize/merge.
    if settings.tts_provider.strip().lower() == "fake":
        return FakeAudioProcessor()
    return FFmpegAudioProcessor(
        encode_timeout_ceiling_seconds=float(settings.effective_job_run_budget_seconds),
    )


def _text_normalizer_settings(settings: Settings) -> Settings | None:
    if not settings.text_normalization_enabled:
        return None
    return settings.model_copy(update={"translation_provider": settings.text_normalizer_provider})


def build_text_normalizer(settings: Settings) -> TextNormalizer | None:
    """Reuse the chat provider's own settings (key, model, URL) for normalization."""
    normalizer_settings = _text_normalizer_settings(settings)
    if normalizer_settings is None:
        return None
    from app.providers.translation.openai_compatible import OpenAICompatibleTranslationProvider

    provider = build_translation_provider(normalizer_settings)
    if not isinstance(provider, OpenAICompatibleTranslationProvider):
        raise ProviderConfigurationError(
            f"TEXT_NORMALIZER_PROVIDER={settings.text_normalizer_provider} cannot normalize text"
        )
    return provider


def build_artifact_cache(
    settings: Settings, *, normalizer_settings: Settings | None = None
) -> PipelineArtifactCache:
    blobs = FilesystemArtifactCache(_cache_root(settings))
    return PipelineArtifactCache(
        IndexedArtifactCache(blobs, build_cache_index(settings)),
        cache_identity_from_settings(settings, normalizer_settings=normalizer_settings),
    )


def build_cache_index(settings: Settings) -> RedisCacheIndex:
    # Short timeouts: the index is optional, so a stuck Redis must not hold up a chunk.
    client = Redis.from_url(
        str(settings.redis_url),
        decode_responses=True,
        socket_connect_timeout=2,
        socket_timeout=5,
    )
    return RedisCacheIndex(client, ttl_seconds=settings.cache_ttl_days * _DAY_SECONDS)


def build_cache_retention(settings: Settings) -> CacheRetention:
    return CacheRetention(
        _cache_root(settings),
        build_cache_index(settings),
        ttl_seconds=settings.cache_ttl_days * _DAY_SECONDS,
        max_bytes=settings.cache_max_bytes,
    )


def clean_cache_if_due(settings: Settings) -> None:
    """Call after work that can grow the cache, so no scheduler is needed.

    That work is already done and stored. Nothing here may turn it into a failure.
    """
    try:
        build_cache_retention(settings).run_if_due()
    except Exception:
        logger.exception("cache_cleanup_failed", extra={"job_id": None, "chunk_id": None})


def delete_expired_jobs(settings: Settings) -> None:
    """Off unless ``JOB_TTL_DAYS`` is set. Like the cache cleanup, it never raises."""
    if settings.job_ttl_days == 0:
        return
    try:
        service = build_job_service(settings)
        asyncio.run(service.delete_expired(settings.job_ttl_days * _DAY_SECONDS))
    except Exception:
        logger.exception("job_cleanup_failed", extra={"job_id": None, "chunk_id": None})


def build_queue_monitor(settings: Settings) -> QueueMonitor:
    client = _redis_client(settings, timeout_seconds=1)
    return QueueMonitor(
        [Queue(name, connection=client) for name in (RQ_QUEUE_NAME, RQ_EXPORT_QUEUE_NAME)]
    )


def _cache_root(settings: Settings) -> Path:
    return settings.storage_path / "cache"


def translation_pin_from_settings(settings: Settings) -> tuple[str, str]:
    """Lab choice copied onto new stories. Not read from the create request."""
    name = settings.translation_provider.strip().lower()
    if name == "nllb":
        return name, settings.nllb_model_id
    if name == "ollama":
        return name, settings.ollama_translation_model
    if name == "gemini":
        return name, settings.gemini_translation_model
    if name == "groq":
        from app.providers.translation.openai_compatible import canonical_groq_model

        return name, canonical_groq_model(settings.groq_translation_model)
    if name == "openrouter":
        return name, settings.openrouter_translation_model
    if name == "fake":
        return "fake", "fake"
    raise UnknownProviderError(f"unknown TRANSLATION_PROVIDER: {settings.translation_provider}")


def settings_for_translation_pin(settings: Settings, job: Job) -> Settings:
    """Use the story pin when both fields are present. Otherwise keep live settings."""
    provider = job.translation_provider
    model = job.translation_model
    if provider is None or model is None:
        return settings
    if provider == "nllb":
        return settings.model_copy(update={"translation_provider": "nllb", "nllb_model_id": model})
    if provider == "ollama":
        return settings.model_copy(
            update={"translation_provider": "ollama", "ollama_translation_model": model}
        )
    if provider == "gemini":
        return settings.model_copy(
            update={"translation_provider": "gemini", "gemini_translation_model": model}
        )
    if provider == "groq":
        from app.providers.translation.openai_compatible import canonical_groq_model

        return settings.model_copy(
            update={
                "translation_provider": "groq",
                "groq_translation_model": canonical_groq_model(model),
            }
        )
    if provider == "openrouter":
        return settings.model_copy(
            update={"translation_provider": "openrouter", "openrouter_translation_model": model}
        )
    if provider == "fake":
        return settings.model_copy(update={"translation_provider": "fake"})
    raise UnknownProviderError(f"unknown translation pin: {provider}")


def tts_model_identity(settings: Settings) -> str:
    """Engine-specific TTS cache model id; unknown names keep the provider name."""
    tts = settings.tts_provider.strip().lower()
    if tts == "fish":
        return settings.fish_audio_model
    if tts == "vieneu":
        return f"{settings.vieneu_model}:{settings.vieneu_precision}"
    return tts


def _translate_prompt_version(provider: str) -> int:
    """1 for providers that send no prompt."""
    if provider == "gemini":
        from app.providers.translation import gemini as module
    elif provider in ("groq", "openrouter"):
        from app.providers.translation import openai_compatible as module
    elif provider == "ollama":
        from app.providers.translation import ollama as module
    else:
        return 1
    return module.TRANSLATE_PROMPT_VERSION


def cache_identity_from_settings(
    settings: Settings, *, normalizer_settings: Settings | None = None
) -> CacheIdentity:
    """Translation keys follow ``settings`` (the job pin); normalizer keys follow
    ``normalizer_settings`` (live settings) so a translation pin never changes them."""
    translation = settings.translation_provider.strip().lower()
    tts = settings.tts_provider.strip().lower()
    if translation == "nllb":
        translation_model = settings.nllb_model_id
    elif translation == "ollama":
        translation_model = settings.ollama_translation_model
    elif translation == "gemini":
        translation_model = settings.gemini_translation_model
    elif translation == "groq":
        from app.providers.translation.openai_compatible import canonical_groq_model

        translation_model = canonical_groq_model(settings.groq_translation_model)
    elif translation == "openrouter":
        # Cache key is the configured id. ``openrouter/auto`` stays that literal
        # while OpenRouter may route each request to a different model, so a hit
        # can replay another model's translation. The served model is logged on
        # the response and is not part of this key.
        translation_model = settings.openrouter_translation_model
    else:
        translation_model = "fake"
    prompt_version = _translate_prompt_version(translation)
    if prompt_version > 1:
        # Version 1 has no suffix, so translations cached before versions existed stay valid.
        translation_model = f"{translation_model}#prompt-v{prompt_version}"
    normalizer_source = _text_normalizer_settings(normalizer_settings or settings)
    normalizer_provider, normalizer_model = (
        translation_pin_from_settings(normalizer_source)
        if normalizer_source is not None
        else ("", "")
    )
    if normalizer_source is not None:
        from app.providers.translation.openai_compatible import NORMALIZE_PROMPT_VERSION

        # Prompt changes must not replay outputs cached under the old prompt.
        normalizer_model = f"{normalizer_model}#prompt-v{NORMALIZE_PROMPT_VERSION}"
    return CacheIdentity(
        translation_provider=translation,
        translation_model=translation_model,
        tts_provider=tts,
        tts_model=tts_model_identity(settings),
        normalizer_provider=normalizer_provider,
        normalizer_model=normalizer_model,
    )


def _redis_client(settings: Settings, *, timeout_seconds: float, **options: bool) -> Redis:
    """Never waits for ever: a Redis that accepts connections but does not answer would
    otherwise hold every status poll until the API has no threads left.

    One retry, because a pooled connection is stale after Redis restarts.
    """
    return Redis.from_url(
        str(settings.redis_url),
        socket_connect_timeout=timeout_seconds,
        socket_timeout=timeout_seconds,
        retry=Retry(NoBackoff(), 1),
        **options,
    )


def _infrastructure(
    settings: Settings,
) -> tuple[FilesystemJobStorage, DualWriteJobStore, RQJobQueue]:
    cache_client = _redis_client(settings, timeout_seconds=1, decode_responses=True)
    queue_client = _redis_client(settings, timeout_seconds=5)
    filesystem = FilesystemJobStorage(settings.storage_path)
    store = DualWriteJobStore(filesystem, RedisJobCache(cache_client))
    timeout = settings.rq_job_timeout_seconds
    queue = RQJobQueue(
        Queue(RQ_QUEUE_NAME, connection=queue_client, default_timeout=timeout),
        job_timeout=timeout,
        m4b_timeout=settings.m4b_build_timeout_seconds,
        exports=Queue(RQ_EXPORT_QUEUE_NAME, connection=queue_client, default_timeout=timeout),
    )
    return filesystem, store, queue


def _tts_tmp_dir(storage_path: Path) -> Path:
    return storage_path / ".provider-tmp" / "tts"
