"""A changed prompt must not replay translations cached under the old one."""

from __future__ import annotations

import asyncio
import hashlib
from importlib import import_module
from typing import Any

import pytest

from app.config.factory import cache_identity_from_settings
from app.config.settings import Settings

_MODULES = {
    "gemini": "app.providers.translation.gemini",
    "groq": "app.providers.translation.openai_compatible",
    "openrouter": "app.providers.translation.openai_compatible",
    "ollama": "app.providers.translation.ollama",
}


def _model(provider: str) -> str:
    settings = Settings(_env_file=None, translation_provider=provider)
    return cache_identity_from_settings(settings).translation_model


@pytest.mark.parametrize("provider", sorted(_MODULES))
def test_prompt_version_is_part_of_the_cache_identity(
    provider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _model(provider)
    # Version 1 keeps the key it always had, so existing caches stay valid.
    assert "#prompt" not in first
    monkeypatch.setattr(f"{_MODULES[provider]}.TRANSLATE_PROMPT_VERSION", 2)
    assert _model(provider) == f"{first}#prompt-v2"


@pytest.mark.parametrize("provider", ["nllb", "fake"])
def test_providers_without_a_prompt_keep_the_plain_model(provider: str) -> None:
    assert "#" not in _model(provider)


class _Captured(Exception):
    pass


def _sent_prompt(name: str, monkeypatch: pytest.MonkeyPatch) -> str:
    seen: list[str] = []
    if name == "ollama":
        from app.providers.translation.ollama import _translation_prompt

        return _translation_prompt("English", "en", "Korean", "ko", "text")
    if name == "gemini":
        from app.providers.translation.gemini import GeminiTranslationProvider

        class _Http:
            async def generate_content(self, *, payload: dict[str, Any], **_: object) -> object:
                seen.append(payload["systemInstruction"]["parts"][0]["text"])
                raise _Captured

        provider: Any = GeminiTranslationProvider(api_key="k", model="m", http=_Http())  # type: ignore[arg-type]
    else:
        from app.providers.translation.openai_compatible import (
            OpenAICompatibleTranslationProvider,
        )

        provider = OpenAICompatibleTranslationProvider(
            api_key="k", model="m", base_url="https://example.invalid"
        )

        async def _complete(system_prompt: str, *_: object, **__: object) -> str:
            seen.append(system_prompt)
            raise _Captured

        monkeypatch.setattr(provider, "_complete", _complete)
    with pytest.raises(Exception):  # noqa: B017 - only the prompt matters
        asyncio.run(provider.translate("text", "en-US", "ko-KR"))
    return seen[0]


@pytest.mark.parametrize(
    ("name", "version", "digest"),
    [("gemini", 1, "69e7f10a9565"), ("groq", 1, "69e7f10a9565"), ("ollama", 1, "048f253b3ba6")],
)
def test_prompt_text_changes_only_together_with_its_version(
    name: str, version: int, digest: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failing here? Bump TRANSLATE_PROMPT_VERSION in the provider, then update this row."""
    prompt = _sent_prompt(name, monkeypatch)
    assert import_module(_MODULES[name]).TRANSLATE_PROMPT_VERSION == version
    assert hashlib.sha256(prompt.encode()).hexdigest()[:12] == digest
