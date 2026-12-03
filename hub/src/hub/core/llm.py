"""Which LLM the agents use. Switch with LLM_PROVIDER in hub/.env.

- codex: headless Codex CLI with ChatGPT sign-in (see codex_runner).
- openai: the Agents SDK Responses API, key OPENAI_API_KEY.
- gemini: Google's OpenAI-compatible endpoint through the Agents SDK's
  chat-completions model, key GEMINI_API_KEY (free tier: aistudio.google.com).
"""

from __future__ import annotations

from functools import lru_cache
from shutil import which
from typing import Any

from hub.config import get_settings

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"


def configure() -> None:
    """Call once at startup, before any agent runs."""
    from agents import set_default_openai_key, set_tracing_disabled

    s = get_settings()
    if s.openai_api_key:
        set_default_openai_key(s.openai_api_key)
    if s.llm_provider == "gemini" or not s.openai_api_key:
        # Traces upload to OpenAI; without an OpenAI key they only error.
        set_tracing_disabled(True)


@lru_cache
def _gemini_client() -> Any:
    from openai import AsyncOpenAI

    # placeholder key lets agents be built before a key is set; calls then fail clearly
    return AsyncOpenAI(
        base_url=GEMINI_BASE_URL, api_key=get_settings().gemini_api_key or "missing-gemini-key"
    )


def _model(name: str) -> Any:
    if get_settings().llm_provider == "gemini":
        from agents import OpenAIChatCompletionsModel

        return OpenAIChatCompletionsModel(model=name, openai_client=_gemini_client())
    return name


def main_model() -> Any:
    s = get_settings()
    return _model(s.gemini_model if s.llm_provider == "gemini" else s.openai_model)


def small_model() -> Any:
    s = get_settings()
    return _model(s.gemini_small_model if s.llm_provider == "gemini" else s.openai_small_model)


def provider_ready() -> bool:
    s = get_settings()
    if s.llm_provider == "codex":
        return which(s.codex_bin) is not None
    return bool(s.gemini_api_key if s.llm_provider == "gemini" else s.openai_api_key)
