import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
ENV_EXAMPLE = REPO_ROOT / ".env.example"
COMPOSE = REPO_ROOT / "docker-compose.yml"

# Settings + Vite names already used by Compose. HF_HOME is Compose-only (comment).
REQUIRED_ENV_NAMES = (
    "REDIS_URL",
    "STORAGE_PATH",
    "OUTPUT_BITRATE_KBPS",
    "MAX_UPLOAD_BYTES",
    "TRANSLATION_PROVIDER",
    "TTS_PROVIDER",
    "TTS_DEFAULT_VOICE_BY_LANGUAGE",
    "WORKER_CONCURRENCY",
    "NLLB_MODEL_ID",
    "OLLAMA_BASE_URL",
    "OLLAMA_TRANSLATION_MODEL",
    "OLLAMA_HTTP_TIMEOUT_SECONDS",
    "LANGUAGE_DETECT_MIN_CONFIDENCE",
    "LANGUAGE_CONFIRM_THRESHOLD",
    "TTS_PREVIEW_RATE_PER_MINUTE",
    "ESTIMATE_CHARS_PER_SECOND",
    "ESTIMATE_TRANSLATION_EXPANSION",
    "NARRATE_CHAPTER_PAUSE_MS",
    "CHAPTER_FAILURE_MODE",
    "M4B_BITRATE_KBPS",
    "M4B_BUILD_TIMEOUT_SECONDS",
    "TEXT_NORMALIZER_PROVIDER",
    "RETRY_MAX_ATTEMPTS",
    "RETRY_BACKOFF_SECONDS",
    "MAX_RECOVERY_ATTEMPTS",
    "RQ_JOB_TIMEOUT_SECONDS",
    "JOB_RUN_BUDGET_SECONDS",
    "MAX_STALLED_RUNS",
    "MAX_JOB_RUNS",
    "VITE_API_BASE_URL",
    "VITE_DEFAULT_SOURCE_LANGUAGE",
    "VITE_DEFAULT_TARGET_LANGUAGE",
)

WORKER_REDIS_PROBE = "import os, redis; redis.Redis.from_url(os.environ['REDIS_URL']).ping()"


def test_env_example_lists_locked_names() -> None:
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    for name in REQUIRED_ENV_NAMES:
        assert name in text, name
    assert "HF_HOME" in text
    assert "CACHE_PATH" not in text
    assert "TTS_PREVIEW_RATE_PER_MINUTE=30" in text


def _compose_without_comments(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def test_compose_is_cpu_only_with_worker_redis_healthcheck() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    body = _compose_without_comments(text)
    assert "runtime: nvidia" not in body
    assert "gpus:" not in body
    assert WORKER_REDIS_PROBE in text
    assert "interval: 10s" in text
    assert "OLLAMA_BASE_URL" in text
    assert "OLLAMA_TRANSLATION_MODEL" in text
    assert "OLLAMA_HTTP_TIMEOUT_SECONDS" in text
    assert body.count("host.docker.internal:host-gateway") == 2
    assert body.count("OLLAMA_BASE_URL: ${OLLAMA_BASE_URL:-http://host.docker.internal:11434}") == 1


def _assignment_value(text: str, name: str) -> str:
    prefix = f"{name}="
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(prefix):
            return stripped.removeprefix(prefix).strip()
    raise AssertionError(f"{name} is missing from .env.example")


def _nginx_client_max_body_bytes(text: str) -> int:
    match = re.search(r"client_max_body_size\s+(\d+)([kmgKMG])?;", text)
    assert match is not None, text
    value = int(match.group(1))
    unit = (match.group(2) or "").lower()
    if unit == "k":
        return value * 1024
    if unit == "m":
        return value * 1024 * 1024
    if unit == "g":
        return value * 1024 * 1024 * 1024
    return value


def test_max_upload_bytes_defaults_match_settings() -> None:
    from app.config.settings import Settings

    expected = str(Settings.model_fields["max_upload_bytes"].default)
    assert expected == "52428800"
    env_value = _assignment_value(ENV_EXAMPLE.read_text(encoding="utf-8"), "MAX_UPLOAD_BYTES")
    assert env_value == expected
    compose = _compose_without_comments(COMPOSE.read_text(encoding="utf-8"))
    assert f"MAX_UPLOAD_BYTES: ${{MAX_UPLOAD_BYTES:-{expected}}}" in compose
    nginx = (REPO_ROOT / "frontend" / "nginx.conf").read_text(encoding="utf-8")
    nginx_limit = _nginx_client_max_body_bytes(nginx)
    assert nginx_limit >= int(expected)
    assert "client_max_body_size 0" not in nginx


def test_compose_worker_wires_max_recovery_attempts() -> None:
    body = _compose_without_comments(COMPOSE.read_text(encoding="utf-8"))
    assert body.count("MAX_RECOVERY_ATTEMPTS: ${MAX_RECOVERY_ATTEMPTS:-3}") == 1
    assert body.count("JOB_RUN_BUDGET_SECONDS: ${JOB_RUN_BUDGET_SECONDS:-}") == 1
    assert body.count("MAX_STALLED_RUNS: ${MAX_STALLED_RUNS:-3}") == 1
    assert body.count("MAX_JOB_RUNS: ${MAX_JOB_RUNS:-500}") == 1
    assert body.count("M4B_BUILD_TIMEOUT_SECONDS: ${M4B_BUILD_TIMEOUT_SECONDS:-14400}") == 1


def test_log_level_is_documented_and_wired() -> None:
    from app.config.settings import Settings

    env = ENV_EXAMPLE.read_text(encoding="utf-8")
    body = _compose_without_comments(COMPOSE.read_text(encoding="utf-8"))
    assert _assignment_value(env, "LOG_LEVEL") == Settings.model_fields["log_level"].default
    assert body.count("LOG_LEVEL: ${LOG_LEVEL:-INFO}") == 1


def _services(body: str) -> dict[str, str]:
    tail = body.split("\nservices:\n")[1]
    return dict(re.findall(r"^  ([\w-]+):\n((?:    .*\n|\n)+)", tail, flags=re.MULTILINE))


def test_every_setting_reaches_the_containers() -> None:
    """A setting that Compose does not pass on is silently ignored in ``.env``."""
    from app.config.settings import Settings

    body = _compose_without_comments(COMPOSE.read_text(encoding="utf-8"))
    shared = body.split("x-app-env: &app-env\n")[1].split("\nx-")[0]
    wired = dict(re.findall(r"^  (\w+): (.*)$", shared, flags=re.MULTILINE))
    # Set per service, or read by no code.
    expected = {name.upper() for name in Settings.model_fields} - {
        "WORKER_QUEUES",
        "ESTIMATE_TRANSLATION_EXPANSION",
    }
    assert set(wired) == expected
    assert all(f"${{{name}:-" in value for name, value in wired.items())
    services = _services(body)
    for name in ("api", "worker", "worker-exports"):
        assert "<<: *app-env\n" in services[name], name


def test_exports_have_their_own_worker() -> None:
    services = _services(_compose_without_comments(COMPOSE.read_text(encoding="utf-8")))
    assert "WORKER_QUEUES: jobs\n" in services["worker"]
    assert "WORKER_QUEUES: exports\n" in services["worker-exports"]


def test_lost_work_is_found_again_without_a_manual_restart() -> None:
    env = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert _assignment_value(env, "RECONCILE_INTERVAL_SECONDS") == "60"
    body = _compose_without_comments(COMPOSE.read_text(encoding="utf-8"))
    assert body.count("RECONCILE_INTERVAL_SECONDS: ${RECONCILE_INTERVAL_SECONDS:-60}") == 1
    services = _services(body)
    for name in ("redis", "api", "frontend"):
        assert "    restart: unless-stopped\n" in services[name], name
    shared_worker = body.split("x-worker: &worker\n")[1].split("\nservices:")[0]
    assert "  restart: unless-stopped\n" in shared_worker
    for name in ("worker", "worker-exports"):
        assert "    <<: *worker\n" in services[name], name
    # The queue survives a Redis restart.
    assert 'command: ["redis-server", "--appendonly", "yes"]' in services["redis"]
    assert "- redis-data:/data" in services["redis"]
    assert "\n  redis-data:\n" in body


def test_cache_retention_is_documented_and_wired() -> None:
    env = ENV_EXAMPLE.read_text(encoding="utf-8")
    body = _compose_without_comments(COMPOSE.read_text(encoding="utf-8"))
    assert _assignment_value(env, "PRUNE_CHUNK_AUDIO") == "true"
    assert _assignment_value(env, "CACHE_TTL_DAYS") == "14"
    assert _assignment_value(env, "CACHE_MAX_BYTES") == "10737418240"
    assert body.count("PRUNE_CHUNK_AUDIO: ${PRUNE_CHUNK_AUDIO:-true}") == 1
    assert body.count("CACHE_TTL_DAYS: ${CACHE_TTL_DAYS:-14}") == 1
    assert body.count("CACHE_MAX_BYTES: ${CACHE_MAX_BYTES:-10737418240}") == 1
