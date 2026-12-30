from __future__ import annotations

import ast
import asyncio
import os
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from app.application.capabilities import CapabilitiesService
from app.domain.audio import TTSSettings
from app.domain.errors import DomainError, ErrorType
from app.providers.translation.nllb import NllbTranslationProvider
from app.providers.tts.edge import EdgeTTSProvider, speed_to_edge_rate

EDGE_PATH = Path(__file__).resolve().parents[2] / "app" / "providers" / "tts" / "edge.py"

_VI_A = "vi-VN-AdapterANeural"
_VI_B = "vi-VN-AdapterBNeural"
_JA = "ja-JP-AdapterANeural"
_EN = "en-US-AdapterANeural"

_RECORDS = (
    {"ShortName": _VI_A, "Locale": "vi-VN", "FriendlyName": "Adapter A"},
    {"ShortName": _VI_B, "Locale": "vi-VN", "FriendlyName": "Adapter B"},
    {"ShortName": _JA, "Locale": "ja-JP", "FriendlyName": "Adapter JA"},
    {"ShortName": _EN, "Locale": "en-US", "FriendlyName": "Adapter EN"},
)


class FakeEdgeClient:
    def __init__(self, records: Sequence[Mapping[str, Any]] | None = None) -> None:
        self.records = list(records) if records is not None else list(_RECORDS)
        self.synthesize_calls: list[tuple[str, str, str, Path]] = []
        self.list_fail: Exception | None = None
        self.synthesize_fail: Exception | None = None

    def list_voices(self) -> Sequence[Mapping[str, Any]]:
        if self.list_fail is not None:
            raise self.list_fail
        return list(self.records)

    async def synthesize(self, text: str, voice: str, rate: str, output_path: Path) -> None:
        self.synthesize_calls.append((text, voice, rate, output_path))
        if self.synthesize_fail is not None:
            raise self.synthesize_fail
        output_path.write_bytes(b"ID3FAKE")


def _provider(
    tmp_path: Path,
    *,
    defaults: Mapping[str, str] | None = None,
    client: FakeEdgeClient | None = None,
) -> tuple[EdgeTTSProvider, FakeEdgeClient]:
    fake = client or FakeEdgeClient()
    provider = EdgeTTSProvider(
        tmp_path,
        default_voice_by_language=defaults,
        client=fake,
    )
    return provider, fake


@pytest.mark.parametrize(
    ("extra", "gender", "description"),
    [
        (
            {"Gender": "Female", "VoiceTag": {"VoicePersonalities": ["Friendly", "Positive"]}},
            "female",
            "Friendly, Positive",
        ),
        ({"Gender": "Male", "VoiceTag": {}}, "male", ""),
        ({"Gender": "Robot", "VoiceTag": {"VoicePersonalities": "Calm"}}, "", ""),
        ({"Gender": None, "VoiceTag": None}, "", ""),
        ({}, "", ""),
    ],
)
def test_voice_carries_what_the_provider_says_about_it(
    tmp_path: Path, extra: dict[str, Any], gender: str, description: str
) -> None:
    client = FakeEdgeClient([{"ShortName": _VI_A, "Locale": "vi-VN", **extra}])
    provider, _client = _provider(tmp_path, client=client)
    [voice] = provider.voices_for("vi-VN")
    assert (voice.gender, voice.description) == (gender, description)


def test_voices_for_demo_and_another_language_differ(tmp_path: Path) -> None:
    provider, _client = _provider(tmp_path)
    vi_ids = {voice.id for voice in provider.voices_for("vi-VN")}
    ja_ids = {voice.id for voice in provider.voices_for("ja-JP")}
    assert vi_ids == {_VI_A, _VI_B}
    assert ja_ids == {_JA}
    assert vi_ids.isdisjoint(ja_ids)


def test_languages_returns_distinct_locales(tmp_path: Path) -> None:
    provider, _client = _provider(tmp_path)
    assert provider.languages() == {"vi-VN", "ja-JP", "en-US"}


def test_voices_for_unknown_language_is_empty(tmp_path: Path) -> None:
    provider, _client = _provider(tmp_path)
    assert list(provider.voices_for("xx-XX")) == []


def test_voices_for_indexes_by_language(tmp_path: Path) -> None:
    provider, _client = _provider(tmp_path)
    assert getattr(provider, "_voices_by_language", None) is None
    voices_vi = provider.voices_for("vi-VN")
    assert len(voices_vi) == 2
    indexed = getattr(provider, "_voices_by_language", None)
    assert indexed is not None
    assert "vi-VN" in indexed
    assert "ja-JP" in indexed


def test_default_voice_is_reordered_first(tmp_path: Path) -> None:
    provider, _client = _provider(tmp_path, defaults={"vi-VN": _VI_B})
    ids = [voice.id for voice in provider.voices_for("vi-VN")]
    assert ids[0] == _VI_B
    assert ids == [_VI_B, _VI_A]


def test_unknown_default_voice_keeps_listed_order(tmp_path: Path) -> None:
    provider, _client = _provider(tmp_path, defaults={"vi-VN": "vi-VN-MissingNeural"})
    ids = [voice.id for voice in provider.voices_for("vi-VN")]
    assert ids == [_VI_A, _VI_B]


def test_synthesize_writes_artifact(tmp_path: Path) -> None:
    provider, client = _provider(tmp_path)
    artifact = asyncio.run(provider.synthesize("hello", "ja-JP", _JA, settings=TTSSettings()))
    assert artifact.path.is_file()
    assert artifact.path.read_bytes() == b"ID3FAKE"
    assert client.synthesize_calls[0][1] == _JA
    assert client.synthesize_calls[0][2] == "+0%"


def test_synthesize_maps_speed_to_edge_rate(tmp_path: Path) -> None:
    provider, client = _provider(tmp_path)
    asyncio.run(provider.synthesize("hello", "en-US", _EN, settings=TTSSettings(speed=0.5)))
    asyncio.run(provider.synthesize("hello", "en-US", _EN, settings=TTSSettings(speed=2.0)))
    assert client.synthesize_calls[0][2] == "-50%"
    assert client.synthesize_calls[1][2] == "+100%"


def test_voice_language_mismatch_is_unsupported(tmp_path: Path) -> None:
    provider, client = _provider(tmp_path)
    with pytest.raises(DomainError) as exc:
        asyncio.run(provider.synthesize("hello", "ja-JP", _VI_A, settings=TTSSettings()))
    assert exc.value.error_type is ErrorType.UNSUPPORTED_LANGUAGE
    assert client.synthesize_calls == []


def test_sdk_error_is_tts_failed(tmp_path: Path) -> None:
    client = FakeEdgeClient()
    client.synthesize_fail = RuntimeError("backend exploded")
    provider, _ = _provider(tmp_path, client=client)
    with pytest.raises(DomainError) as exc:
        asyncio.run(provider.synthesize("hello", "en-US", _EN, settings=TTSSettings()))
    assert exc.value.error_type is ErrorType.TTS_FAILED


def test_rate_limit_maps_to_provider_rate_limit(tmp_path: Path) -> None:
    class Limited(Exception):
        status = 429

    client = FakeEdgeClient()
    provider, _ = _provider(tmp_path, client=client)
    client.synthesize_fail = Limited("slow down")
    with pytest.raises(DomainError) as exc:
        asyncio.run(provider.synthesize("hello", "en-US", _EN, settings=TTSSettings()))
    assert exc.value.error_type is ErrorType.PROVIDER_RATE_LIMIT


def test_timeout_maps_to_timeout(tmp_path: Path) -> None:
    client = FakeEdgeClient()
    provider, _ = _provider(tmp_path, client=client)
    client.synthesize_fail = TimeoutError("late")
    with pytest.raises(DomainError) as exc:
        asyncio.run(provider.synthesize("hello", "en-US", _EN, settings=TTSSettings()))
    assert exc.value.error_type is ErrorType.TIMEOUT


def test_nllb_edge_capabilities_are_not_a_single_pair(tmp_path: Path) -> None:
    translation = NllbTranslationProvider(model_id="test-model")
    provider, _client = _provider(tmp_path)
    languages = asyncio.run(
        CapabilitiesService(translation=translation, tts=provider).get()
    ).languages
    assert "vi-VN" in languages
    assert "ja-JP" in languages
    assert "en-US" in languages


def test_speed_to_edge_rate() -> None:
    assert speed_to_edge_rate(1.0) == "+0%"
    assert speed_to_edge_rate(0.5) == "-50%"
    assert speed_to_edge_rate(2.0) == "+100%"


def test_edge_module_has_no_top_level_edge_tts_import() -> None:
    tree = ast.parse(EDGE_PATH.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert "edge_tts" not in imported


def test_edge_synthesize_cleans_up_empty_or_failed_temp_file(tmp_path: Path) -> None:
    class _BrokenClient:
        def list_voices(self) -> list[dict[str, str]]:
            return [{"ShortName": _EN, "Locale": "en-US", "FriendlyName": "Adapter EN"}]

        async def synthesize(self, text: str, voice: str, rate: str, output_path: Path) -> None:
            del text, voice, rate
            output_path.write_bytes(b"")

    out_dir = tmp_path / "edge-tmp"
    provider = EdgeTTSProvider(out_dir, client=_BrokenClient())
    with pytest.raises(DomainError) as exc:
        asyncio.run(provider.synthesize("hello", "en-US", _EN, TTSSettings(speed=1.0)))
    assert exc.value.error_type is ErrorType.TTS_FAILED
    assert list(out_dir.glob("*.mp3")) == []


def test_edge_synthesize_cleans_up_temp_file_on_cancelled_error(tmp_path: Path) -> None:
    class _CancelledClient:
        def list_voices(self) -> list[dict[str, str]]:
            return [{"ShortName": _EN, "Locale": "en-US", "FriendlyName": "Adapter EN"}]

        async def synthesize(self, text: str, voice: str, rate: str, output_path: Path) -> None:
            del text, voice, rate
            output_path.write_bytes(b"partial-audio-content")
            raise asyncio.CancelledError()

    out_dir = tmp_path / "edge-tmp-cancelled"
    provider = EdgeTTSProvider(out_dir, client=_CancelledClient())
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(provider.synthesize("hello", "en-US", _EN, TTSSettings(speed=1.0)))
    assert list(out_dir.glob("*.mp3")) == []


def test_sdk_edge_client_timeout_raises_timeout_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.providers.tts.edge import SdkEdgeTtsClient

    class _HangingCommunicate:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def save(self, path: str) -> None:
            await asyncio.sleep(10)

    import sys
    import types

    fake_edge_tts = types.ModuleType("edge_tts")
    fake_edge_tts.Communicate = _HangingCommunicate  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "edge_tts", fake_edge_tts)

    client = SdkEdgeTtsClient(timeout_seconds=0.01)
    with pytest.raises(TimeoutError):
        asyncio.run(client.synthesize("test", "voice", "+0%", tmp_path / "out.mp3"))


def test_sdk_edge_client_splits_large_text_and_concatenates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.providers.tts.edge import SdkEdgeTtsClient

    calls: list[str] = []

    class _RecordingCommunicate:
        def __init__(self, text: str, voice: str, rate: str) -> None:
            self._text = text

        async def save(self, path: str) -> None:
            calls.append(self._text)
            Path(path).write_bytes(f"AUDIO[{self._text}]".encode())

    import sys
    import types

    fake_edge_tts = types.ModuleType("edge_tts")
    fake_edge_tts.Communicate = _RecordingCommunicate  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "edge_tts", fake_edge_tts)

    client = SdkEdgeTtsClient(timeout_seconds=5.0, max_chars=60)
    long_text = (
        "Câu đầu tiên rất dài ở đây. Câu thứ hai tiếp theo ở đây. Câu thứ ba kết thúc ở đây."
    )
    out_path = tmp_path / "out.mp3"
    asyncio.run(client.synthesize(long_text, "vi-VN-NamMinhNeural", "+0%", out_path))

    assert len(calls) > 1
    assert out_path.is_file()
    content = out_path.read_bytes().decode("utf-8")
    for call_text in calls:
        assert f"AUDIO[{call_text}]" in content
    # Ensure temporary part files were cleaned up
    assert list(tmp_path.glob("*.tmp")) == []


def _install_fake_edge_tts(
    monkeypatch: pytest.MonkeyPatch, communicate: type, no_audio_exc: type | None = None
) -> None:
    import sys
    import types

    fake_edge_tts = types.ModuleType("edge_tts")
    fake_edge_tts.Communicate = communicate  # type: ignore[attr-defined]
    if no_audio_exc is not None:
        fake_exceptions = types.ModuleType("edge_tts.exceptions")
        fake_exceptions.NoAudioReceived = no_audio_exc  # type: ignore[attr-defined]
        fake_edge_tts.exceptions = fake_exceptions  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "edge_tts", fake_edge_tts)


@pytest.mark.parametrize(
    "text",
    [
        "Nhiệt độ -5 độ.",
        "Hắn — kẻ thù — đứng đó.",
        "1990 - 2000",
    ],
)
def test_clean_tts_text_preserves_dashes(text: str) -> None:
    from app.providers.tts.edge import _clean_tts_text

    assert _clean_tts_text(text) == text


def test_clean_tts_text_strips_invisible_chars_and_normalizes_spaces() -> None:
    from app.providers.tts.edge import _clean_tts_text

    assert _clean_tts_text("Xin\u200b chào\u00a0\u00a0bạn.\n\n\nTạm biệt.") == (
        "Xin chào bạn.\nTạm biệt."
    )


def test_sdk_edge_client_raises_after_empty_output_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.providers.tts.edge import SdkEdgeTtsClient

    calls: list[str] = []

    class _EmptyCommunicate:
        def __init__(self, text: str, voice: str, rate: str) -> None:
            self._text = text

        async def save(self, path: str) -> None:
            calls.append(self._text)
            Path(path).write_bytes(b"")

    _install_fake_edge_tts(monkeypatch, _EmptyCommunicate)
    client = SdkEdgeTtsClient(timeout_seconds=5.0, retry_backoff_seconds=0.0)
    out_path = tmp_path / "out.mp3"
    with pytest.raises(DomainError) as exc:
        asyncio.run(client.synthesize("hello", "voice", "+0%", out_path))
    assert exc.value.error_type is ErrorType.TTS_FAILED
    assert len(calls) == 2
    assert not out_path.exists()


def test_sdk_edge_client_fails_whole_synthesis_when_one_segment_is_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.providers.tts.edge import SdkEdgeTtsClient

    class _LastSegmentEmpty:
        def __init__(self, text: str, voice: str, rate: str) -> None:
            self._text = text

        async def save(self, path: str) -> None:
            payload = b"" if "Câu thứ ba" in self._text else b"AUDIO"
            Path(path).write_bytes(payload)

    _install_fake_edge_tts(monkeypatch, _LastSegmentEmpty)
    client = SdkEdgeTtsClient(timeout_seconds=5.0, max_chars=60, retry_backoff_seconds=0.0)
    long_text = (
        "Câu đầu tiên rất dài ở đây. Câu thứ hai tiếp theo ở đây. Câu thứ ba kết thúc ở đây."
    )
    out_path = tmp_path / "out.mp3"
    with pytest.raises(DomainError) as exc:
        asyncio.run(client.synthesize(long_text, "voice", "+0%", out_path))
    assert exc.value.error_type is ErrorType.TTS_FAILED
    assert not out_path.exists()
    assert list(tmp_path.glob("*.tmp")) == []


def test_sdk_edge_client_retries_no_audio_received_then_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.providers.tts.edge import SdkEdgeTtsClient

    class NoAudioReceived(Exception):
        pass

    attempts: list[int] = []

    class _FlakyCommunicate:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def save(self, path: str) -> None:
            attempts.append(1)
            if len(attempts) == 1:
                raise NoAudioReceived()
            Path(path).write_bytes(b"AUDIO")

    _install_fake_edge_tts(monkeypatch, _FlakyCommunicate, no_audio_exc=NoAudioReceived)
    client = SdkEdgeTtsClient(timeout_seconds=5.0, retry_backoff_seconds=0.0)
    out_path = tmp_path / "out.mp3"
    asyncio.run(client.synthesize("hello", "voice", "+0%", out_path))
    assert len(attempts) == 2
    assert out_path.read_bytes() == b"AUDIO"


def test_sdk_edge_client_does_not_retry_timeouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.providers.tts.edge import SdkEdgeTtsClient

    attempts: list[int] = []

    class _HangingCommunicate:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def save(self, path: str) -> None:
            attempts.append(1)
            await asyncio.sleep(10)

    _install_fake_edge_tts(monkeypatch, _HangingCommunicate)
    client = SdkEdgeTtsClient(timeout_seconds=0.05, retry_backoff_seconds=0.0)
    with pytest.raises(TimeoutError):
        asyncio.run(client.synthesize("hello", "voice", "+0%", tmp_path / "out.mp3"))
    # Timeouts are left to the orchestrator RetryPolicy so worst-case time stays bounded.
    assert len(attempts) == 1


def test_sdk_edge_client_timeout_is_a_deadline_for_all_segments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.providers.tts.edge import SdkEdgeTtsClient

    class _SlowCommunicate:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def save(self, path: str) -> None:
            await asyncio.sleep(0.1)
            Path(path).write_bytes(b"AUDIO")

    _install_fake_edge_tts(monkeypatch, _SlowCommunicate)
    # Each segment fits inside the timeout on its own; together they exceed it.
    client = SdkEdgeTtsClient(timeout_seconds=0.25, max_chars=60, retry_backoff_seconds=0.0)
    long_text = (
        "Câu đầu tiên rất dài ở đây. Câu thứ hai tiếp theo ở đây. Câu thứ ba kết thúc ở đây."
    )
    with pytest.raises(TimeoutError):
        asyncio.run(client.synthesize(long_text, "voice", "+0%", tmp_path / "out.mp3"))
    assert list(tmp_path.glob("*.tmp")) == []


@pytest.mark.integration
def test_edge_live_synthesize_opt_in(tmp_path: Path) -> None:
    if os.environ.get("EDGE_TTS_INTEGRATION") != "1":
        pytest.skip("set EDGE_TTS_INTEGRATION=1 to call live Edge TTS")
    pytest.importorskip("edge_tts")

    provider = EdgeTTSProvider(tmp_path)
    vi_voices = list(provider.voices_for("vi-VN"))
    ja_voices = list(provider.voices_for("ja-JP"))
    assert vi_voices
    assert ja_voices
    assert {voice.id for voice in vi_voices}.isdisjoint({voice.id for voice in ja_voices})
    artifact = asyncio.run(
        provider.synthesize("Hello.", "vi-VN", vi_voices[0].id, settings=TTSSettings())
    )
    assert artifact.path.is_file() and artifact.path.stat().st_size > 0


class _ThreadRecordingClient(FakeEdgeClient):
    def __init__(self) -> None:
        super().__init__()
        self.threads: list[str] = []

    def list_voices(self) -> Sequence[Mapping[str, Any]]:
        self.threads.append(threading.current_thread().name)
        return super().list_voices()


def test_refresh_voices_fetches_the_list_once_and_off_the_event_loop(tmp_path: Path) -> None:
    client = _ThreadRecordingClient()
    provider, _ = _provider(tmp_path, client=client)

    async def _use() -> None:
        await provider.refresh_voices()
        await provider.refresh_voices(backoff_seconds=0)
        assert provider.languages() == {"vi-VN", "ja-JP", "en-US"}

    asyncio.run(_use())
    assert len(client.threads) == 1
    assert client.threads[0] != threading.current_thread().name


def test_failed_refresh_is_reported_without_a_second_fetch(tmp_path: Path) -> None:
    client = _ThreadRecordingClient()
    client.list_fail = TimeoutError()
    provider, _ = _provider(tmp_path, client=client)
    asyncio.run(provider.refresh_voices())
    asyncio.run(provider.refresh_voices())
    with pytest.raises(DomainError) as exc:
        provider.all_voices()
    assert exc.value.error_type is ErrorType.TIMEOUT
    assert len(client.threads) == 1


def test_refresh_without_backoff_sees_a_recovered_service(tmp_path: Path) -> None:
    client = _ThreadRecordingClient()
    client.list_fail = TimeoutError()
    provider, _ = _provider(tmp_path, client=client)
    asyncio.run(provider.refresh_voices())
    client.list_fail = None
    asyncio.run(provider.refresh_voices(backoff_seconds=0))
    assert len(provider.all_voices()) == 4
