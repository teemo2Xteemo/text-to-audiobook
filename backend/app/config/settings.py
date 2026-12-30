import logging
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)


def resolve_job_run_budget_seconds(timeout_seconds: int, configured: float | None) -> float:
    """Budget for one cooperative run.

    Unset: ``timeout - 120`` with a floor of 60 when the RQ timeout is longer than
    a minute. A timeout of 60s or less uses ``timeout - 5`` (at least 1s, and still
    below the timeout). An explicit value is kept when it is already below the
    timeout; otherwise it is clamped to that same limit.
    """
    timeout = float(timeout_seconds)
    if timeout <= 60:
        limit = max(1.0, timeout - 5.0)
    else:
        limit = max(60.0, timeout - 120.0)
    if limit >= timeout:
        limit = timeout / 2 if timeout <= 1 else timeout - 1.0
    if configured is None or configured >= timeout:
        return limit
    return configured


def parse_tts_default_voice_by_language(value: object) -> dict[str, str]:
    """Parse ``bcp47=voiceId`` comma pairs (or a mapping) into a language→voice map."""
    if value is None:
        return {}
    if isinstance(value, dict):
        parsed: dict[str, str] = {}
        for key, voice in value.items():
            language = str(key).strip()
            voice_id = str(voice).strip()
            if language and voice_id:
                parsed[language] = voice_id
        return parsed
    if isinstance(value, str):
        parsed = {}
        for fragment in value.split(","):
            item = fragment.strip()
            if not item or "=" not in item:
                continue
            language, _, voice_id = item.partition("=")
            language = language.strip()
            voice_id = voice_id.strip()
            if language and voice_id:
                parsed[language] = voice_id
        return parsed
    raise TypeError("TTS_DEFAULT_VOICE_BY_LANGUAGE must be a string or mapping")


# OpenAI-compatible chat providers that implement TextNormalizer; "none" disables it.
TEXT_NORMALIZER_PROVIDERS = frozenset({"none", "groq", "openrouter"})


WORKER_QUEUES = frozenset({"jobs", "exports"})


class Settings(BaseSettings):
    """Runtime settings loaded from the environment. No secrets belong in source."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    redis_url: str = Field(default="redis://localhost:6379/0")
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    storage_path: Path = Field(default=Path("storage"))
    output_bitrate_kbps: int = Field(default=128)
    max_upload_bytes: int = Field(default=52_428_800, ge=1)
    job_create_rate_per_minute: int = Field(default=30, ge=1)
    translation_provider: str = Field(default="fake")
    tts_provider: str = Field(default="fake")
    # Comma list of extra engines a job may pin; the default engine is always allowed.
    tts_engines_enabled: str = Field(default="")
    # Explicit "Continue with Edge" only. Empty hides the button. Any other value
    # is rejected at startup. Scope off hides it too. chapter offers it for
    # unfinished chapters. Nothing switches engines on its own.
    tts_fallback_engine: Literal["", "edge"] = "edge"
    tts_fallback_scope: Literal["off", "chapter"] = "chapter"
    fish_audio_model: str = Field(default="s2.1-pro-free", min_length=1)
    fish_audio_api_key: SecretStr | None = Field(default=None)
    fish_audio_base_url: str = Field(default="https://api.fish.audio")
    fish_audio_voices: str = Field(default="")
    fish_audio_http_timeout_seconds: float = Field(default=120.0, gt=0)
    fish_audio_max_concurrency: int = Field(default=2, ge=1)
    vieneu_base_url: str = Field(default="http://vieneu:8000/v1")
    vieneu_model: str = Field(default="vieneu-v3-turbo", min_length=1)
    vieneu_http_timeout_seconds: float = Field(default=300.0, gt=0)
    vieneu_max_concurrency: int = Field(default=1, ge=1)
    vieneu_precision: Literal["fp32", "int8"] = Field(default="fp32")
    worker_concurrency: int = Field(default=1, ge=1)
    # Queues this worker serves, first one first. ``exports`` holds the M4B builds.
    worker_queues: str = Field(default="jobs,exports")
    chunk_translation_concurrency: int = Field(default=2, ge=1)
    chunk_tts_concurrency: int = Field(default=2, ge=1)
    chunk_max_chars: int = Field(default=1200, ge=100)
    edge_tts_max_chars: int = Field(default=500, ge=50)
    edge_tts_timeout_seconds: float = Field(default=90.0, gt=0)
    edge_tts_max_concurrency: int = Field(default=2, ge=1)
    nllb_model_id: str = Field(default="facebook/nllb-200-distilled-600M", min_length=1)
    ollama_base_url: str = Field(default="http://127.0.0.1:11434")
    ollama_translation_model: str = Field(default="translategemma:4b", min_length=1)
    ollama_http_timeout_seconds: float = Field(default=120.0, gt=0)
    gemini_api_key: SecretStr | None = Field(default=None)
    gemini_translation_model: str = Field(default="gemini-3.5-flash", min_length=1)
    gemini_base_url: str = Field(default="https://generativelanguage.googleapis.com")
    gemini_http_timeout_seconds: float = Field(default=60.0, gt=0)
    groq_api_key: SecretStr | None = Field(default=None)
    groq_translation_model: str = Field(default="qwen/qwen3.8-27b", min_length=1)
    groq_base_url: str = Field(default="https://api.groq.com/openai/v1")
    groq_http_timeout_seconds: float = Field(default=60.0, gt=0)
    openrouter_api_key: SecretStr | None = Field(default=None)
    openrouter_translation_model: str = Field(default="deepseek/deepseek-v4-flash", min_length=1)
    openrouter_base_url: str = Field(default="https://openrouter.ai/api/v1")
    openrouter_http_timeout_seconds: float = Field(default=60.0, gt=0)
    language_detect_min_confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    language_confirm_threshold: float = Field(default=0.70, ge=0.0, le=1.0)
    tts_preview_wpm: float = Field(default=150.0, gt=0.0)
    tts_preview_rate_per_minute: int = Field(default=30, ge=1)
    tts_preview_timeout_seconds: float = Field(default=15.0, gt=0.0)
    estimate_chars_per_second: float = Field(default=15.0, gt=0.0)
    estimate_translation_expansion: float = Field(default=1.2, gt=0.0)
    estimate_process_time_ratio: float = Field(default=0.15, gt=0.0)
    tts_default_voice_by_language: str = Field(default="")
    narrate_chapter_pause_ms: int = Field(default=1500, ge=0, le=10_000)
    # continue: a failed chapter does not stop the others. abort: the first failure ends the job.
    chapter_failure_mode: Literal["continue", "abort"] = "continue"
    m4b_bitrate_kbps: int = Field(default=64, ge=16, le=320)
    # A long book takes far longer than one pipeline run, so the export has its own limit.
    m4b_build_timeout_seconds: int = Field(default=14_400, ge=60)
    text_normalizer_provider: str = Field(default="none")
    retry_max_attempts: int = Field(default=3, ge=1)
    retry_backoff_seconds: float = Field(default=1.0, ge=0.0)
    retry_rate_limit_max_attempts: int = Field(default=6, ge=1)
    retry_rate_limit_backoff_seconds: float = Field(default=5.0, ge=0.0)
    max_recovery_attempts: int = Field(default=3, ge=1)
    # How often a worker looks for jobs whose queue entry was lost. 0 turns that off.
    reconcile_interval_seconds: int = Field(default=60, ge=0)
    rq_job_timeout_seconds: int = Field(default=1800, ge=1)
    # None: derive a budget strictly below the RQ timeout (timeout - 120, floor 60).
    job_run_budget_seconds: float | None = Field(default=None, gt=0)
    max_stalled_runs: int = Field(default=3, ge=1)
    max_job_runs: int = Field(default=500, ge=1)
    # Delete a completed job's audio/chunk-* files once its outputs are verified.
    prune_chunk_audio: bool = Field(default=True)
    # Shared cache limits. 0 turns that limit off.
    cache_ttl_days: int = Field(default=14, ge=0)
    cache_max_bytes: int = Field(default=10_737_418_240, ge=0)
    # Delete a finished or failed job with its audio after this many days. 0 keeps all.
    job_ttl_days: int = Field(default=0, ge=0)

    @field_validator(
        "tts_fallback_engine", "tts_fallback_scope", "chapter_failure_mode", mode="before"
    )
    @classmethod
    def strip_choice(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("log_level", mode="before")
    @classmethod
    def normalize_log_level(cls, value: object) -> object:
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("job_run_budget_seconds", mode="before")
    @classmethod
    def empty_job_run_budget_is_unset(cls, value: object) -> object:
        if value is None or value == "":
            return None
        return value

    @model_validator(mode="after")
    def warn_when_run_budget_is_clamped(self) -> "Settings":
        configured = self.job_run_budget_seconds
        timeout = self.rq_job_timeout_seconds
        if timeout <= 60 or (configured is not None and configured >= timeout):
            logger.warning(
                "job_run_budget_clamped",
                extra={
                    "chunk_id": None,
                    "job_id": None,
                    "job_run_budget_seconds": self.effective_job_run_budget_seconds,
                    "rq_job_timeout_seconds": timeout,
                },
            )
        return self

    @property
    def effective_job_run_budget_seconds(self) -> float:
        """Seconds of useful work per worker run, always below the RQ timeout."""
        return resolve_job_run_budget_seconds(
            self.rq_job_timeout_seconds,
            self.job_run_budget_seconds,
        )

    @field_validator("worker_queues")
    @classmethod
    def worker_queues_known(cls, value: str) -> str:
        names = [name.strip().lower() for name in value.split(",") if name.strip()]
        if not names or not set(names) <= WORKER_QUEUES:
            raise ValueError(f"WORKER_QUEUES must be a comma list of {sorted(WORKER_QUEUES)}")
        return ",".join(dict.fromkeys(names))

    @property
    def worker_queue_names(self) -> tuple[str, ...]:
        return tuple(self.worker_queues.split(","))

    @property
    def text_normalization_enabled(self) -> bool:
        keys = {"groq": self.groq_api_key, "openrouter": self.openrouter_api_key}
        key = keys.get(self.text_normalizer_provider)
        return key is not None and bool(key.get_secret_value().strip())

    @field_validator("text_normalizer_provider")
    @classmethod
    def text_normalizer_provider_supported(cls, value: str) -> str:
        name = value.strip().lower()
        if name not in TEXT_NORMALIZER_PROVIDERS:
            allowed = sorted(TEXT_NORMALIZER_PROVIDERS)
            raise ValueError(f"TEXT_NORMALIZER_PROVIDER must be one of {allowed}")
        return name

    @field_validator("ollama_base_url")
    @classmethod
    def ollama_base_url_must_be_http(cls, value: str) -> str:
        url = value.strip()
        if not url.lower().startswith(("http://", "https://")):
            raise ValueError("OLLAMA_BASE_URL must be an http or https URL")
        return url

    @field_validator("gemini_base_url")
    @classmethod
    def gemini_base_url_must_be_http(cls, value: str) -> str:
        url = value.strip()
        if not url.lower().startswith(("http://", "https://")):
            raise ValueError("GEMINI_BASE_URL must be an http or https URL")
        return url

    @field_validator("groq_base_url")
    @classmethod
    def groq_base_url_must_be_http(cls, value: str) -> str:
        url = value.strip()
        if not url.lower().startswith(("http://", "https://")):
            raise ValueError("GROQ_BASE_URL must be an http or https URL")
        return url

    @field_validator("openrouter_base_url")
    @classmethod
    def openrouter_base_url_must_be_http(cls, value: str) -> str:
        url = value.strip()
        if not url.lower().startswith(("http://", "https://")):
            raise ValueError("OPENROUTER_BASE_URL must be an http or https URL")
        return url
