"""MCP tools: functions are called directly, plus a real in-memory protocol round-trip."""
import asyncio

import pytest

import mcp_server
from core import config
from tests.conftest import PYTEST_FAIL, PYTEST_PASS, cls, fake_llm

OLD = "    return s * (1 - d) * (1 - d)"
PATCH_REPLY = f"<<<OLD\n{OLD}\n|||\n    return s * (1 - d)\n>>>NEW"
TEST_ID = "tests/test_a.py::test_boom"

EXPECTED_TOOLS = {
    "list_projects", "add_project", "submit_log", "get_run", "analyse_failure", "analyse_all_failures", "provide_info",
    "get_case", "generate_patch", "review_patch", "submit_rerun", "start_ci_rerun", "check_ci_rerun", "draft_issue",
    "create_issue",
    "draft_pull_request", "create_pull_request", "kb_search"}


def test_agent_workflow_through_tool_functions(monkeypatch):
    fake_llm(monkeypatch, [cls(), PATCH_REPLY, {"verdict": "approve", "reasons": ["ok"]}])
    assert mcp_server.add_project("shop", "shop", "pytest", "o/shop")["name"] == "shop"
    assert mcp_server.list_projects()[0]["name"] == "shop"

    run = mcp_server.submit_log("shop", PYTEST_FAIL, "ci")
    assert mcp_server.get_run(run["id"])["counts"]["failed"] == 1
    case = mcp_server.analyse_failure(run["id"], TEST_ID)
    assert mcp_server.get_case(case["id"])["id"] == case["id"]
    assert mcp_server.generate_patch(case["id"], "n")["patch"]["diff"]
    assert mcp_server.review_patch(case["id"])["review"]["verdict"] == "approve"
    assert mcp_server.submit_rerun(case["id"], PYTEST_PASS)["rerun"]["status"] == "passed"
    assert mcp_server.draft_pull_request(case["id"])["pr_draft"]

    assert "error" in mcp_server.create_pull_request(case["id"])           # approval defaults to False
    assert mcp_server.create_pull_request(case["id"], True)["published"]["dry_run"] is True
    assert mcp_server.kb_search("shop")[0]["status"] == "verified"


def test_issue_and_info_tools(monkeypatch):
    fake_llm(monkeypatch, [cls(), cls()])
    mcp_server.add_project("shop", "shop", "pytest", "o/shop")
    run = mcp_server.submit_log("shop", PYTEST_FAIL)
    case = mcp_server.analyse_failure(run["id"], TEST_ID)
    assert mcp_server.provide_info(case["id"], "details", "q")["info"]
    assert mcp_server.draft_issue(case["id"])["issue_draft"]
    assert "error" in mcp_server.create_issue(case["id"])
    assert mcp_server.create_issue(case["id"], True)["published"]["dry_run"] is True


def test_errors_become_error_payloads_not_exceptions():
    assert "error" in mcp_server.submit_log("ghost", "x")
    assert "error" in mcp_server.get_case("0123456789")
    assert "error" in mcp_server.analyse_failure("0123456789", "t")
    assert "error" in mcp_server.review_patch("0123456789")


def test_all_tools_registered_over_protocol():
    from mcp import Client

    async def go():
        async with Client(mcp_server.mcp) as client:
            listed = await client.list_tools()
            return {t.name for t in listed.tools}

    assert asyncio.run(go()) == EXPECTED_TOOLS


def test_main_selects_transport(monkeypatch):
    import uvicorn
    seen, served = [], []
    monkeypatch.setattr(mcp_server.mcp, "run", lambda *a, **k: seen.append((a, k)))
    monkeypatch.setattr(uvicorn, "run", lambda app, **k: served.append((app, k)))
    monkeypatch.setattr(config, "MCP_AUTH_TOKEN", "secret")
    monkeypatch.setattr("sys.argv", ["mcp_server.py", "stdio"])
    mcp_server.main()
    monkeypatch.setattr("sys.argv", ["mcp_server.py", "streamable-http"])
    monkeypatch.setenv("MCP_PORT", "9123")
    mcp_server.main()
    assert seen == [(("stdio",), {})]
    assert isinstance(served[0][0], mcp_server.BearerAuth) and served[0][1]["port"] == 9123


# ── bearer auth on the HTTP endpoint ─────────────────────────────────

def _call(app, headers, scope_type="http"):
    """Drive an ASGI app once; returns the status it sent (None if it sent nothing)."""
    sent = []

    async def receive():
        return {"type": "http.request"}

    async def send(message):
        sent.append(message)

    asyncio.run(app({"type": scope_type, "headers": headers}, receive, send))
    return (sent[0]["status"] if sent else None)


def test_bearer_auth_accepts_only_the_right_token():
    ran = []

    async def inner(scope, receive, send):
        ran.append(scope["type"])
        await send({"type": "http.response.start", "status": 200, "headers": []})

    app = mcp_server.BearerAuth(inner, "secret")
    assert _call(app, [(b"authorization", b"Bearer secret")]) == 200
    assert _call(app, [(b"authorization", b"bearer secret")]) == 200            # scheme is case-insensitive
    for headers in ([], [(b"authorization", b"Bearer wrong")], [(b"authorization", b"Basic secret")],
                    [(b"authorization", b"secret")]):
        assert _call(app, headers) == 401
    assert ran == ["http", "http"]                                              # rejected calls never reach the app
    assert _call(app, [], scope_type="lifespan") == 200 and ran[-1] == "lifespan"     # non-HTTP scopes pass through


def test_http_app_requires_a_token_unless_explicitly_allowed(monkeypatch):
    monkeypatch.setattr(config, "MCP_AUTH_TOKEN", "")
    monkeypatch.delenv("MCP_ALLOW_NO_AUTH", raising=False)
    with pytest.raises(SystemExit, match="MCP_AUTH_TOKEN"):
        mcp_server.http_app("127.0.0.1")
    monkeypatch.setenv("MCP_ALLOW_NO_AUTH", "true")
    assert not isinstance(mcp_server.http_app("127.0.0.1"), mcp_server.BearerAuth)
    monkeypatch.setattr(config, "MCP_AUTH_TOKEN", "secret")
    assert isinstance(mcp_server.http_app("127.0.0.1"), mcp_server.BearerAuth)
