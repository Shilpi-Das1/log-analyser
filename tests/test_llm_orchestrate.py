import httpx
import pytest

from core import config, llm_orchestrate
from core.errors import LLMError

AGENT = "agent-1"
MSGS = [{"role": "system", "content": "S"}, {"role": "user", "content": "Q"}]


@pytest.fixture(autouse=True)
def _configured(monkeypatch):
    monkeypatch.setattr(config, "ORCHESTRATE_API_KEY", "apikey")
    monkeypatch.setattr(config, "ORCHESTRATE_URL", "https://wxo.example/instances/abc")
    monkeypatch.setattr(config, "ORCHESTRATE_AGENT_ID", AGENT)
    monkeypatch.setitem(llm_orchestrate._token, "value", "")
    monkeypatch.setitem(llm_orchestrate._token, "expires", 0.0)


def _route(monkeypatch, agent_handler, iam_handler=None):
    """Route httpx.post to MockTransport handlers; returns the list of (url, kwargs) calls."""
    calls = []

    def iam(req):
        return httpx.Response(200, json={"access_token": f"tok{sum(1 for u, _ in calls if 'iam' in u)}", "expires_in": 3600})

    def post(url, **kw):
        calls.append((url, kw))
        handler = (iam_handler or iam) if "iam.cloud.ibm.com" in url else agent_handler
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            return client.post(url, headers=kw.get("headers"), json=kw.get("json"), data=kw.get("data"))

    monkeypatch.setattr(llm_orchestrate.httpx, "post", post)
    return calls


def _ok(req):
    return httpx.Response(200, json={"choices": [{"message": {"content": " hi "}}],
                                     "usage": {"prompt_tokens": 3, "completion_tokens": 4}})


def test_configured_needs_all_three_settings(monkeypatch):
    assert llm_orchestrate.configured() is True
    for name in ("ORCHESTRATE_API_KEY", "ORCHESTRATE_URL", "ORCHESTRATE_AGENT_ID"):
        monkeypatch.setattr(config, name, "")
        assert llm_orchestrate.configured() is False
        monkeypatch.setattr(config, name, "x")


def test_chat_requires_configuration(monkeypatch):
    monkeypatch.setattr(config, "ORCHESTRATE_AGENT_ID", "")
    with pytest.raises(LLMError, match="ORCHESTRATE_AGENT_ID"):
        llm_orchestrate.chat(MSGS)


def test_chat_posts_to_agent_with_bearer_and_returns_usage(monkeypatch):
    calls = _route(monkeypatch, _ok)
    out = llm_orchestrate.chat(MSGS)
    assert out["content"] == "hi" and out["prompt_tokens"] == 3 and out["completion_tokens"] == 4
    url, kw = calls[-1]
    assert url == f"https://wxo.example/instances/abc/v1/orchestrate/{AGENT}/chat/completions"
    assert kw["headers"]["Authorization"] == "Bearer tok1"
    assert kw["json"] == {"stream": False, "messages": [{"role": "user", "content": "S\n\nQ"}]}


def test_url_with_v1_suffix_is_not_doubled(monkeypatch):
    monkeypatch.setattr(config, "ORCHESTRATE_URL", "https://wxo.example/instances/abc/v1/")
    calls = _route(monkeypatch, _ok)
    llm_orchestrate.chat(MSGS)
    assert "/v1/v1" not in calls[-1][0]


def test_token_is_cached_between_calls(monkeypatch):
    calls = _route(monkeypatch, _ok)
    llm_orchestrate.chat(MSGS)
    llm_orchestrate.chat(MSGS)
    assert sum("iam.cloud.ibm.com" in url for url, _ in calls) == 1


def test_401_refreshes_token_and_retries_once(monkeypatch):
    seen = []

    def agent(req):
        seen.append(req.headers["Authorization"])
        return httpx.Response(401, text="expired") if len(seen) == 1 else _ok(req)

    calls = _route(monkeypatch, agent)
    assert llm_orchestrate.chat(MSGS)["content"] == "hi"
    assert len(seen) == 2 and seen[0] != seen[1]
    assert sum("iam.cloud.ibm.com" in url for url, _ in calls) == 2


@pytest.mark.parametrize("handler,match", [
    (lambda r: httpx.Response(500, text="boom"), "API error 500"),
    (lambda r: httpx.Response(401, text="no"), "API error 401"),
    (lambda r: httpx.Response(200, json={"nope": 1}), "Unexpected"),
    (lambda r: httpx.Response(200, text="not json"), "Unexpected"),
    (lambda r: httpx.Response(200, json={"choices": [{"message": {"content": "  "}}]}), "empty reply"),
])
def test_chat_errors(monkeypatch, handler, match):
    _route(monkeypatch, handler)
    with pytest.raises(LLMError, match=match):
        llm_orchestrate.chat(MSGS)


def test_timeout_and_transport_errors(monkeypatch):
    def timeout(req):
        raise httpx.ReadTimeout("slow")

    _route(monkeypatch, timeout)
    with pytest.raises(LLMError, match="timed out"):
        llm_orchestrate.chat(MSGS)

    def refused(req):
        raise httpx.ConnectError("down")

    _route(monkeypatch, refused)
    with pytest.raises(LLMError, match="request failed"):
        llm_orchestrate.chat(MSGS)


@pytest.mark.parametrize("iam_handler,match", [
    (lambda r: httpx.Response(400, text="bad key"), "rejected the API key"),
    (lambda r: httpx.Response(200, json={"oops": 1}), "Could not get an IBM Cloud IAM token"),
    (lambda r: (_ for _ in ()).throw(httpx.ConnectError("down")), "Could not get an IBM Cloud IAM token"),
])
def test_iam_errors(monkeypatch, iam_handler, match):
    _route(monkeypatch, _ok, iam_handler)
    with pytest.raises(LLMError, match=match):
        llm_orchestrate.chat(MSGS)


def test_system_message_is_folded_into_one_user_message(monkeypatch):
    calls = _route(monkeypatch, _ok)
    llm_orchestrate.chat([{"role": "system", "content": "RULES"}, {"role": "user", "content": "Q"}])
    assert calls[-1][1]["json"]["messages"] == [{"role": "user", "content": "RULES\n\nQ"}]


def test_collapse_keeps_prior_turns_as_context():
    out = llm_orchestrate.collapse([{"role": "system", "content": "S"}, {"role": "user", "content": "A"},
                                    {"role": "assistant", "content": "B"}, {"role": "user", "content": "C"}])
    assert len(out) == 1 and out[0]["role"] == "user"
    text = out[0]["content"]
    assert text.startswith("S") and "[USER]\nA" in text and "[ASSISTANT]\nB" in text
    assert text.endswith("=== QUESTION ===\nC")
    assert llm_orchestrate.collapse([]) == [{"role": "user", "content": ""}]
