import pytest

from core import config, llm
from core.errors import LLMError


def test_chat_goes_to_the_orchestrate_agent(monkeypatch):
    seen = []

    def fake(messages, max_tokens, temperature):
        seen.append((messages, max_tokens, temperature))
        return {"content": "from agent"}

    monkeypatch.setattr("core.llm_orchestrate.chat", fake)
    msgs = [{"role": "user", "content": "x"}]
    assert llm.chat(msgs, max_tokens=5, temperature=0.1)["content"] == "from agent"
    assert seen == [(msgs, 5, 0.1)]


def test_configured_follows_the_orchestrate_settings(monkeypatch):
    for name in ("ORCHESTRATE_API_KEY", "ORCHESTRATE_URL", "ORCHESTRATE_AGENT_ID"):
        monkeypatch.setattr(config, name, "x")
    assert llm.configured() is True
    monkeypatch.setattr(config, "ORCHESTRATE_AGENT_ID", "")
    assert llm.configured() is False


def test_chat_without_settings_fails_clearly(monkeypatch):
    monkeypatch.setattr(config, "ORCHESTRATE_API_KEY", "")
    with pytest.raises(LLMError, match="ORCHESTRATE_API_KEY"):
        llm.chat([{"role": "user", "content": "x"}])


def test_no_other_backend_exists():
    import importlib.util
    assert importlib.util.find_spec("core.llm_bob") is None
    assert not hasattr(llm, "_http_chat") and not hasattr(config, "LLM_BACKEND")
