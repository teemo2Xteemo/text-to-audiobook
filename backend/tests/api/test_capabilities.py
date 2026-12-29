from collections.abc import Generator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.application.capabilities import CapabilitiesService
from app.config.settings import Settings
from app.domain.audio import Voice
from app.main import create_app
from app.providers.translation.fake import FakeTranslationProvider
from app.providers.tts.fake import FakeTTSProvider


@pytest.fixture
def capabilities_client(tmp_path: Path) -> Generator[TestClient, None, None]:
    translation = FakeTranslationProvider(languages=["en-US", "ja-JP", "ko-KR"])
    tts = FakeTTSProvider(
        voices=[
            Voice(id="fake-en", language="en-US", label="English"),
            Voice(id="fake-ja", language="ja-JP", label="Japanese"),
            Voice(id="extra-zh", language="zh-CN", label="Chinese only on TTS"),
        ],
        output_dir=tmp_path / "tts",
    )
    settings = Settings(_env_file=None, storage_path=tmp_path)
    app = create_app(settings)
    app.state.capabilities_service = CapabilitiesService(translation=translation, tts=tts)
    with TestClient(app) as client:
        yield client


def test_capabilities_reports_configured_upload_limit(capabilities_client: TestClient) -> None:
    response = capabilities_client.get("/api/capabilities")
    assert response.status_code == 200
    limit = response.json()["limits"]["max_upload_bytes"]
    assert limit == Settings(_env_file=None).max_upload_bytes


def test_capabilities_upload_limit_follows_settings(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, storage_path=tmp_path, max_upload_bytes=12_345)
    with TestClient(create_app(settings)) as client:
        body = client.get("/api/capabilities").json()
    assert body["limits"]["max_upload_bytes"] == 12_345


def test_capabilities_intersection_and_all_voices(capabilities_client: TestClient) -> None:
    response = capabilities_client.get("/api/capabilities")
    assert response.status_code == 200
    body = response.json()
    assert body["languages"] == ["en-US", "ja-JP"]
    assert body["narrate_languages"] == ["en-US", "ja-JP", "zh-CN"]
    assert {voice["id"] for voice in body["voices"]} == {"fake-en", "fake-ja", "extra-zh"}
    assert all("Neural" not in voice["id"] for voice in body["voices"])


def test_capabilities_unfiltered_includes_voices_for_tts_only_languages(
    capabilities_client: TestClient,
) -> None:
    response = capabilities_client.get("/api/capabilities")
    assert response.status_code == 200
    body = response.json()
    zh_voices = [v for v in body["voices"] if v["language"] == "zh-CN"]
    assert len(zh_voices) == 1
    assert zh_voices[0]["id"] == "extra-zh"


def test_capabilities_unfiltered_preserves_default_voice_ordering(tmp_path: Path) -> None:
    from app.providers.tts.edge import EdgeTTSProvider

    records = [
        {"ShortName": "vi-VN-AdapterANeural", "Locale": "vi-VN", "FriendlyName": "A"},
        {"ShortName": "vi-VN-AdapterBNeural", "Locale": "vi-VN", "FriendlyName": "B"},
    ]

    class _Client:
        def list_voices(self) -> list[dict[str, str]]:
            return records

    tts = EdgeTTSProvider(
        tmp_path,
        default_voice_by_language={"vi-VN": "vi-VN-AdapterBNeural"},
        client=_Client(),
    )
    translation = FakeTranslationProvider(languages=["vi-VN"])
    app = create_app(Settings(_env_file=None, storage_path=tmp_path))
    app.state.capabilities_service = CapabilitiesService(translation=translation, tts=tts)

    with TestClient(app) as client:
        res = client.get("/api/capabilities")
        assert res.status_code == 200
        vi_voices = [v for v in res.json()["voices"] if v["language"] == "vi-VN"]
        assert len(vi_voices) == 2
        assert vi_voices[0]["id"] == "vi-VN-AdapterBNeural"


def test_capabilities_returns_translation_profiles(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, storage_path=tmp_path)
    app = create_app(settings)
    with TestClient(app) as test_client:
        response = test_client.get("/api/capabilities")
        assert response.status_code == 200
        data = response.json()
        assert "translation_profiles" in data
        assert isinstance(data["translation_profiles"], list)
        assert len(data["translation_profiles"]) >= 1
        assert data["translation_profiles"][0]["id"] == "fake"
        assert len(data["translation_profiles"][0]["supported_languages"]) >= 1


def test_capabilities_returns_multiple_profiles_when_configured(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        storage_path=tmp_path,
        translation_provider="gemini",
        gemini_api_key="valid-key",
        tts_provider="fake",
    )
    app = create_app(settings)
    with TestClient(app) as test_client:
        response = test_client.get("/api/capabilities")
        assert response.status_code == 200
        data = response.json()
        profiles = data["translation_profiles"]
        ids = [p["id"] for p in profiles]
        assert "gemini-3.5-flash" in ids
        assert "gemini-2.0-flash" in ids
        default_p = next(p for p in profiles if p["is_default"])
        assert default_p["id"] == "gemini-3.5-flash"
        assert len(default_p["supported_languages"]) > 0


def test_capabilities_filters_voices_by_language(capabilities_client: TestClient) -> None:
    response = capabilities_client.get("/api/capabilities", params={"language": "ja-JP"})
    assert response.status_code == 200
    body = response.json()
    assert body["languages"] == ["en-US", "ja-JP"]
    assert body["voices"] == [
        {
            "id": "fake-ja",
            "language": "ja-JP",
            "label": "Japanese",
            "engine": "fake",
            "gender": "",
            "description": "",
        }
    ]


def test_capabilities_unknown_language_returns_empty_voices(
    capabilities_client: TestClient,
) -> None:
    response = capabilities_client.get("/api/capabilities", params={"language": "xx-XX"})
    assert response.status_code == 200
    assert response.json()["voices"] == []


def test_get_capabilities_service_caches_instance_on_app_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    translation = FakeTranslationProvider(languages=["en-US"])
    tts = FakeTTSProvider(
        voices=[Voice(id="fake-en", language="en-US", label="English")],
        output_dir=tmp_path / "tts",
    )
    service = CapabilitiesService(translation=translation, tts=tts)
    calls = 0

    def _fake_build(settings: Settings, **_: object) -> CapabilitiesService:
        nonlocal calls
        del settings
        calls += 1
        return service

    monkeypatch.setattr("app.api.deps.build_capabilities_service", _fake_build)
    app = create_app(Settings(_env_file=None, storage_path=tmp_path))
    with TestClient(app) as client:
        assert client.get("/api/capabilities").status_code == 200
        assert client.get("/api/capabilities").status_code == 200
    assert calls == 1
    assert app.state.capabilities_service is service


def test_security_headers_present(capabilities_client: TestClient) -> None:
    response = capabilities_client.get("/api/capabilities")
    assert response.status_code == 200
    assert response.headers.get("x-content-type-options") == "nosniff"
    assert response.headers.get("x-frame-options") == "DENY"
    assert response.headers.get("referrer-policy") == "strict-origin-when-cross-origin"


def test_capabilities_includes_narrate_languages(client: TestClient) -> None:
    res = client.get("/api/capabilities")
    assert res.status_code == 200
    data = res.json()
    assert "narrate_languages" in data
    assert "estimate_defaults" in data
    assert len(data["narrate_languages"]) >= len(data["languages"])


@pytest.mark.parametrize(
    ("provider", "key", "expected"),
    [("none", "gsk-test", False), ("groq", None, False), ("groq", "gsk-test", True)],
)
def test_capabilities_reports_text_normalization(
    tmp_path: Path, provider: str, key: str | None, expected: bool
) -> None:
    # Without the provider's API key the option must not be offered (jobs would fail later).
    settings = Settings(
        _env_file=None, storage_path=tmp_path, text_normalizer_provider=provider, groq_api_key=key
    )
    with TestClient(create_app(settings)) as client:
        assert client.get("/api/capabilities").json()["text_normalization"] is expected


def test_text_normalizer_provider_must_be_supported(tmp_path: Path) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings(_env_file=None, storage_path=tmp_path, text_normalizer_provider="gemini")


def test_build_text_normalizer_reuses_chat_provider_settings(tmp_path: Path) -> None:
    from app.config.factory import (
        build_text_normalizer,
        cache_identity_from_settings,
        settings_for_translation_pin,
    )
    from app.domain.jobs import Job, JobStatus, OutputFormat

    off = Settings(_env_file=None, storage_path=tmp_path)
    assert build_text_normalizer(off) is None
    assert cache_identity_from_settings(off).normalizer_provider == ""

    keyless = Settings(_env_file=None, storage_path=tmp_path, text_normalizer_provider="groq")
    assert build_text_normalizer(keyless) is None

    configured = Settings(
        _env_file=None,
        storage_path=tmp_path,
        text_normalizer_provider="openrouter",
        openrouter_api_key="sk-or-test",
    )
    assert build_text_normalizer(configured) is not None
    identity = cache_identity_from_settings(configured)
    assert identity.normalizer_provider == "openrouter"
    model = configured.openrouter_translation_model
    assert identity.normalizer_model == f"{model}#prompt-v1"
    # The translation side of the cache key is untouched by the normalizer choice.
    assert identity.translation_provider == "fake"

    # A job pinned to another OpenRouter model must not change the normalizer model or key.
    pinned_job = Job(
        id="pinned",
        status=JobStatus.QUEUED,
        source_language="en-US",
        target_language="vi-VN",
        voice=None,
        speed=1.0,
        output_format=OutputFormat.MP3,
        output_bitrate_kbps=128,
        translation_provider="openrouter",
        translation_model="other/model",
    )
    pinned = settings_for_translation_pin(configured, pinned_job)
    pinned_identity = cache_identity_from_settings(pinned, normalizer_settings=configured)
    assert pinned_identity.translation_model == "other/model"
    assert pinned_identity.normalizer_model == f"{model}#prompt-v1"


def test_fish_without_key_is_reported_unavailable_with_200(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        storage_path=tmp_path,
        tts_provider="fake",
        translation_provider="fake",
        tts_engines_enabled="fish",
        fish_audio_api_key=None,
        fish_audio_voices="vi-VN=ref1:Lan",
    )
    with TestClient(create_app(settings)) as client:
        res = client.get("/api/capabilities")
    assert res.status_code == 200
    engines = {e["id"]: e for e in res.json()["tts_engines"]}
    assert engines["fish"]["available"] is False
    assert engines["fish"]["label"] == "Fish Audio"
    assert engines["fake"]["available"] is True
    assert all(v["engine"] != "fish" for v in res.json()["voices"])


def test_probe_raising_unexpected_error_is_unavailable_not_500(tmp_path: Path) -> None:
    class _Boom(FakeTTSProvider):
        async def check_available(self) -> None:
            raise RuntimeError("boom")

    translation = FakeTranslationProvider(languages=["en-US"])
    app = create_app(Settings(_env_file=None, storage_path=tmp_path))
    app.state.capabilities_service = CapabilitiesService(
        translation=translation,
        tts=FakeTTSProvider(),
        tts_engines={"fake": FakeTTSProvider(), "fish": _Boom()},
    )
    with TestClient(app) as client:
        res = client.get("/api/capabilities")
    assert res.status_code == 200
    engines = {e["id"]: e["available"] for e in res.json()["tts_engines"]}
    assert engines == {"fake": True, "fish": False}


def test_capabilities_with_hung_vieneu_does_not_block_loop(tmp_path: Path) -> None:
    import asyncio
    import time
    import urllib.error

    from app.providers.tts.vieneu import VieneuTTSProvider

    class _Ok:
        def __enter__(self) -> "_Ok":
            return self

        def __exit__(self, *a: object) -> None:
            return None

        def read(self) -> bytes:
            return b"ok"

    def hung(request: object, timeout: float | None = None) -> object:
        if request.full_url.endswith("/health"):  # type: ignore[attr-defined]
            return _Ok()
        time.sleep(0.3)  # /voices hangs: must block its own thread only
        raise urllib.error.URLError("hung")

    vieneu = VieneuTTSProvider(
        tmp_path, base_url="http://v/v1", model="m", timeout_seconds=5, opener=hung
    )
    service = CapabilitiesService(
        translation=FakeTranslationProvider(languages=["en-US"]),
        tts=FakeTTSProvider(),
        tts_engines={"fake": FakeTTSProvider(), "vieneu": vieneu},
    )
    ticks: list[float] = []

    async def ticker() -> None:
        for _ in range(5):
            await asyncio.sleep(0.02)
            ticks.append(time.monotonic())

    async def main() -> tuple[object, float]:
        tick_task = asyncio.create_task(ticker())
        caps = await service.get()
        done = time.monotonic()
        await tick_task
        return caps, done

    caps, done = asyncio.run(main())
    assert len(ticks) == 5 and ticks[-1] < done  # loop kept running during the probe
    assert all(v.engine != "vieneu" for v in caps.voices)  # type: ignore[attr-defined]


def test_default_engine_refresh_runs_alongside_the_probes(tmp_path: Path) -> None:
    import asyncio

    refresh_started = asyncio.Event()
    probe_started = asyncio.Event()

    class _Slow(FakeTTSProvider):
        async def refresh_voices(self) -> None:
            refresh_started.set()
            await asyncio.wait_for(probe_started.wait(), 1)

        async def check_available(self) -> None:
            probe_started.set()
            await asyncio.wait_for(refresh_started.wait(), 1)

    tts = _Slow()
    service = CapabilitiesService(
        translation=FakeTranslationProvider(languages=["en-US"]),
        tts=tts,
        tts_engines={"fake": tts},
    )
    caps = asyncio.run(service.get())
    assert caps.tts_engines[0].available is True


def test_api_services_share_one_set_of_engines(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from app.api import deps

    settings = Settings(_env_file=None, storage_path=tmp_path, tts_engines_enabled="vieneu")
    request = SimpleNamespace(app=create_app(settings))
    engines = deps.get_tts_engines(request)  # type: ignore[arg-type]
    jobs = deps.get_job_service(request)  # type: ignore[arg-type]
    capabilities = deps.get_capabilities_service(request)  # type: ignore[arg-type]
    assert set(engines) == {"fake", "vieneu"}
    assert jobs._tts_engines["vieneu"] is engines["vieneu"]
    assert capabilities._tts_engines["vieneu"] is engines["vieneu"]
    assert jobs._tts is capabilities._tts is engines["fake"]
    assert deps.get_tts_provider(request) is engines["fake"]  # type: ignore[arg-type]
