from types import SimpleNamespace

from agents import OpenAIChatCompletionsModel

from hub.core import llm


def _settings(**kw):
    base = dict(
        llm_provider="gemini", gemini_api_key="g", gemini_model="gemini-flash-latest",
        gemini_small_model="gemini-flash-lite-latest", openai_api_key="",
        openai_model="gpt-x", openai_small_model="gpt-x-mini",
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_gemini_uses_chat_completions_model(monkeypatch):
    monkeypatch.setattr(llm, "get_settings", lambda: _settings())
    llm._gemini_client.cache_clear()
    m = llm.main_model()
    assert isinstance(m, OpenAIChatCompletionsModel)
    assert m.model == "gemini-flash-latest"
    assert str(llm._gemini_client().base_url).startswith(llm.GEMINI_BASE_URL)
    assert llm.small_model().model == "gemini-flash-lite-latest"
    assert llm.provider_ready()


def test_openai_uses_model_names(monkeypatch):
    monkeypatch.setattr(llm, "get_settings", lambda: _settings(llm_provider="openai", openai_api_key=""))
    assert llm.main_model() == "gpt-x"
    assert llm.small_model() == "gpt-x-mini"
    assert not llm.provider_ready()
