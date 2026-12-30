from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config.settings import Settings, parse_tts_default_voice_by_language


def test_settings_defaults_without_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("STORAGE_PATH", raising=False)
    monkeypatch.delenv("OUTPUT_BITRATE_KBPS", raising=False)
    monkeypatch.delenv("MAX_UPLOAD_BYTES", raising=False)
    monkeypatch.delenv("TRANSLATION_PROVIDER", raising=False)
    monkeypatch.delenv("TTS_PROVIDER", raising=False)
    monkeypatch.delenv("WORKER_CONCURRENCY", raising=False)
    monkeypatch.delenv("NLLB_MODEL_ID", raising=False)
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    monkeypatch.delenv("OLLAMA_TRANSLATION_MODEL", raising=False)
    monkeypatch.delenv("OLLAMA_HTTP_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("LANGUAGE_DETECT_MIN_CONFIDENCE", raising=False)
    monkeypatch.delenv("LANGUAGE_CONFIRM_THRESHOLD", raising=False)
    monkeypatch.delenv("TTS_PREVIEW_RATE_PER_MINUTE", raising=False)
    monkeypatch.delenv("ESTIMATE_CHARS_PER_SECOND", raising=False)
    monkeypatch.delenv("ESTIMATE_TRANSLATION_EXPANSION", raising=False)
    monkeypatch.delenv("TTS_DEFAULT_VOICE_BY_LANGUAGE", raising=False)
    monkeypatch.delenv("RETRY_MAX_ATTEMPTS", raising=False)
    monkeypatch.delenv("RETRY_BACKOFF_SECONDS", raising=False)
    monkeypatch.delenv("RQ_JOB_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("JOB_RUN_BUDGET_SECONDS", raising=False)
    monkeypatch.delenv("MAX_STALLED_RUNS", raising=False)
    monkeypatch.delenv("MAX_JOB_RUNS", raising=False)
    monkeypatch.delenv("CHUNK_TRANSLATION_CONCURRENCY", raising=False)
    monkeypatch.delenv("CHUNK_TTS_CONCURRENCY", raising=False)
    settings = Settings(_env_file=None)
    assert settings.redis_url == "redis://localhost:6379/0"
    assert settings.storage_path == Path("storage")
    assert settings.output_bitrate_kbps == 128
    assert settings.max_upload_bytes == 52_428_800
    assert settings.translation_provider == "fake"
    assert settings.tts_provider == "fake"
    assert settings.worker_concurrency == 1
    assert settings.nllb_model_id == "facebook/nllb-200-distilled-600M"
    assert settings.ollama_base_url == "http://127.0.0.1:11434"
    assert settings.ollama_translation_model == "translategemma:4b"
    assert settings.ollama_http_timeout_seconds == 120.0
    assert settings.language_detect_min_confidence == 0.5
    assert settings.language_confirm_threshold == 0.70
    assert settings.tts_preview_wpm == 150.0
    assert settings.tts_preview_rate_per_minute == 30
    assert settings.tts_preview_timeout_seconds == 15.0
    assert settings.estimate_chars_per_second == 15.0
    assert settings.estimate_translation_expansion == 1.2
    assert settings.estimate_process_time_ratio == 0.15
    assert settings.tts_default_voice_by_language == ""
    assert settings.retry_max_attempts == 3
    assert settings.retry_backoff_seconds == 1.0
    assert settings.rq_job_timeout_seconds == 1800
    assert settings.job_run_budget_seconds is None
    assert settings.effective_job_run_budget_seconds == 1680
    assert settings.max_stalled_runs == 3
    assert settings.max_job_runs == 500
    assert settings.gemini_api_key is None
    assert settings.gemini_translation_model == "gemini-3.5-flash"
    assert settings.gemini_base_url == "https://generativelanguage.googleapis.com"
    assert settings.gemini_http_timeout_seconds == 60.0
    assert settings.groq_api_key is None
    assert settings.groq_translation_model == "qwen/qwen3.8-27b"
    assert settings.groq_base_url == "https://api.groq.com/openai/v1"
    assert settings.groq_http_timeout_seconds == 60.0
    assert settings.openrouter_api_key is None
    assert settings.openrouter_translation_model == "deepseek/deepseek-v4-flash"
    assert settings.openrouter_base_url == "https://openrouter.ai/api/v1"
    assert settings.openrouter_http_timeout_seconds == 60.0
    assert settings.chunk_translation_concurrency == 2
    assert settings.chunk_tts_concurrency == 2
    assert settings.chunk_max_chars == 1200
    assert settings.edge_tts_max_chars == 500
    assert settings.edge_tts_timeout_seconds == 90.0


def test_settings_read_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("REDIS_URL", "redis://example:6379/1")
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path))
    monkeypatch.setenv("OUTPUT_BITRATE_KBPS", "96")
    monkeypatch.setenv("MAX_UPLOAD_BYTES", "1000")
    monkeypatch.setenv("TRANSLATION_PROVIDER", "fake")
    monkeypatch.setenv("TTS_PROVIDER", "fake")
    monkeypatch.setenv("WORKER_CONCURRENCY", "2")
    monkeypatch.setenv("NLLB_MODEL_ID", "facebook/nllb-200-distilled-1.3B")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://host.docker.internal:11434")
    monkeypatch.setenv("OLLAMA_TRANSLATION_MODEL", "translategemma:12b")
    monkeypatch.setenv("OLLAMA_HTTP_TIMEOUT_SECONDS", "90")
    monkeypatch.setenv("LANGUAGE_DETECT_MIN_CONFIDENCE", "0.7")
    monkeypatch.setenv("LANGUAGE_CONFIRM_THRESHOLD", "0.85")
    monkeypatch.setenv("TTS_PREVIEW_RATE_PER_MINUTE", "180")
    monkeypatch.setenv("ESTIMATE_CHARS_PER_SECOND", "20.0")
    monkeypatch.setenv("ESTIMATE_TRANSLATION_EXPANSION", "1.5")
    monkeypatch.setenv(
        "TTS_DEFAULT_VOICE_BY_LANGUAGE",
        "ja-JP=ja-JP-AdapterANeural,en-US=en-US-AdapterANeural",
    )
    monkeypatch.setenv("RETRY_MAX_ATTEMPTS", "5")
    monkeypatch.setenv("RETRY_BACKOFF_SECONDS", "0.5")
    monkeypatch.setenv("RQ_JOB_TIMEOUT_SECONDS", "3600")
    monkeypatch.setenv("JOB_RUN_BUDGET_SECONDS", "900")
    monkeypatch.setenv("MAX_STALLED_RUNS", "4")
    monkeypatch.setenv("MAX_JOB_RUNS", "40")
    monkeypatch.setenv("CHUNK_TRANSLATION_CONCURRENCY", "4")
    monkeypatch.setenv("CHUNK_TTS_CONCURRENCY", "3")
    monkeypatch.setenv("CHUNK_MAX_CHARS", "1500")
    monkeypatch.setenv("EDGE_TTS_MAX_CHARS", "450")
    monkeypatch.setenv("EDGE_TTS_TIMEOUT_SECONDS", "120.0")
    settings = Settings(_env_file=None)
    assert settings.redis_url == "redis://example:6379/1"
    assert settings.storage_path == tmp_path
    assert settings.output_bitrate_kbps == 96
    assert settings.max_upload_bytes == 1000
    assert settings.translation_provider == "fake"
    assert settings.tts_provider == "fake"
    assert settings.worker_concurrency == 2
    assert settings.nllb_model_id == "facebook/nllb-200-distilled-1.3B"
    assert settings.ollama_base_url == "http://host.docker.internal:11434"
    assert settings.ollama_translation_model == "translategemma:12b"
    assert settings.ollama_http_timeout_seconds == 90.0
    assert settings.language_detect_min_confidence == 0.7
    assert settings.language_confirm_threshold == 0.85
    assert settings.tts_preview_rate_per_minute == 180
    assert settings.estimate_chars_per_second == 20.0
    assert settings.estimate_translation_expansion == 1.5
    assert settings.tts_default_voice_by_language == (
        "ja-JP=ja-JP-AdapterANeural,en-US=en-US-AdapterANeural"
    )
    assert parse_tts_default_voice_by_language(settings.tts_default_voice_by_language) == {
        "ja-JP": "ja-JP-AdapterANeural",
        "en-US": "en-US-AdapterANeural",
    }
    assert settings.retry_max_attempts == 5
    assert settings.retry_backoff_seconds == 0.5
    assert settings.rq_job_timeout_seconds == 3600
    assert settings.job_run_budget_seconds == 900
    assert settings.effective_job_run_budget_seconds == 900
    assert settings.max_stalled_runs == 4
    assert settings.max_job_runs == 40
    assert settings.chunk_translation_concurrency == 4
    assert settings.chunk_tts_concurrency == 3
    assert settings.chunk_max_chars == 1500
    assert settings.edge_tts_max_chars == 450
    assert settings.edge_tts_timeout_seconds == 120.0


def test_parse_tts_default_voice_by_language_skips_malformed() -> None:
    parsed = parse_tts_default_voice_by_language(
        "ja-JP=ja-JP-AdapterANeural,not-a-pair,en-US=, =skip"
    )
    assert parsed == {"ja-JP": "ja-JP-AdapterANeural"}
    assert parse_tts_default_voice_by_language("") == {}
    assert parse_tts_default_voice_by_language(None) == {}


def test_job_run_budget_clamps_to_stay_under_the_worker_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.config.settings import resolve_job_run_budget_seconds

    monkeypatch.delenv("JOB_RUN_BUDGET_SECONDS", raising=False)
    assert resolve_job_run_budget_seconds(1800, None) == 1680
    assert resolve_job_run_budget_seconds(1800, 900) == 900
    assert resolve_job_run_budget_seconds(1800, 5000) == 1680
    assert resolve_job_run_budget_seconds(30, None) == 25
    assert resolve_job_run_budget_seconds(30, 0.05) == 0.05
    unset = Settings(_env_file=None, job_run_budget_seconds="")
    assert unset.job_run_budget_seconds is None
    assert unset.effective_job_run_budget_seconds == 1680


def test_max_upload_bytes_must_be_at_least_one() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, max_upload_bytes=0)


def test_ollama_http_timeout_must_be_positive() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, ollama_http_timeout_seconds=0)


def test_ollama_base_url_rejects_empty_and_non_http() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, ollama_base_url="")
    with pytest.raises(ValidationError):
        Settings(_env_file=None, ollama_base_url="file:///tmp/ollama")
    with pytest.raises(ValidationError):
        Settings(_env_file=None, ollama_base_url="ftp://127.0.0.1:11434")
    settings = Settings(_env_file=None, ollama_base_url="https://ollama.example:11434")
    assert settings.ollama_base_url == "https://ollama.example:11434"


def test_config_module_does_not_export_global_get_settings_singleton() -> None:
    import app.config as config_pkg
    import app.config.settings as settings_mod

    assert not hasattr(settings_mod, "get_settings")
    assert not hasattr(config_pkg, "get_settings")


def test_gemini_base_url_validation() -> None:
    with pytest.raises(ValidationError, match="GEMINI_BASE_URL"):
        Settings(_env_file=None, gemini_base_url="ftp://invalid.com")


def test_gemini_api_key_secret_str() -> None:
    settings = Settings(_env_file=None, gemini_api_key="super-secret-key")
    assert settings.gemini_api_key is not None
    assert settings.gemini_api_key.get_secret_value() == "super-secret-key"
    assert "super-secret-key" not in str(settings.gemini_api_key)


def test_groq_settings_and_validation() -> None:
    with pytest.raises(ValidationError, match="GROQ_BASE_URL"):
        Settings(_env_file=None, groq_base_url="ftp://invalid.com")
    settings = Settings(_env_file=None, groq_api_key="gsk_secret_key")
    assert settings.groq_api_key is not None
    assert settings.groq_api_key.get_secret_value() == "gsk_secret_key"
    assert "gsk_secret_key" not in str(settings.groq_api_key)


def test_tts_fallback_engine_is_edge_or_empty() -> None:
    assert Settings(_env_file=None).tts_fallback_engine == "edge"
    assert Settings(_env_file=None, tts_fallback_engine="").tts_fallback_engine == ""
    assert Settings(_env_file=None, tts_fallback_engine="EDGE").tts_fallback_engine == "edge"
    with pytest.raises(ValidationError):
        Settings(_env_file=None, tts_fallback_engine="vieneu")


def test_openrouter_settings_and_validation() -> None:
    with pytest.raises(ValidationError, match="OPENROUTER_BASE_URL"):
        Settings(_env_file=None, openrouter_base_url="ftp://invalid.com")
    settings = Settings(_env_file=None, openrouter_api_key="sk-or-secret_key")
    assert settings.openrouter_api_key is not None
    assert settings.openrouter_api_key.get_secret_value() == "sk-or-secret_key"
    assert "sk-or-secret_key" not in str(settings.openrouter_api_key)


def test_cache_retention_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("PRUNE_CHUNK_AUDIO", "CACHE_TTL_DAYS", "CACHE_MAX_BYTES"):
        monkeypatch.delenv(name, raising=False)
    settings = Settings(_env_file=None)
    assert settings.prune_chunk_audio is True
    assert settings.cache_ttl_days == 14
    assert settings.cache_max_bytes == 10_737_418_240


@pytest.mark.parametrize("name", ["cache_ttl_days", "cache_max_bytes"])
def test_cache_limits_reject_negative_values(name: str) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **{name: -1})  # type: ignore[arg-type]


def test_log_level_accepts_any_case_and_rejects_unknown_names() -> None:
    assert Settings(_env_file=None, log_level=" debug ").log_level == "DEBUG"
    with pytest.raises(ValidationError):
        Settings(_env_file=None, log_level="chatty")


def test_worker_queues_are_parsed_and_unknown_names_rejected() -> None:
    assert Settings(_env_file=None).worker_queue_names == ("jobs", "exports")
    assert Settings(_env_file=None, worker_queues=" Exports , exports").worker_queue_names == (
        "exports",
    )
    # A typo would leave a worker that serves nothing.
    for value in ("job", "", ","):
        with pytest.raises(ValidationError, match="WORKER_QUEUES"):
            Settings(_env_file=None, worker_queues=value)
