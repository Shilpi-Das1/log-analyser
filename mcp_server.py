"""MCP server exposing the log analyser to agents (Bob, Claude, etc.).

Transports: stdio (default, for local agents) or streamable-http (Docker / remote).
Publishing tools require `approved=true`; agents must show the draft to a human first.
"""
import hmac
import os
import sys

from mcp.server.mcpserver import MCPServer

from core import config, service
from core.errors import AppError

mcp = MCPServer(
    "log-analyser",
    instructions=(
        "Triage failed tests from CI logs. Workflow: list_projects -> submit_log (parses passed/failed/"
        "skipped; no LLM) -> analyse_all_failures (or analyse_failure for a single test; known problems "
        "are answered from the knowledge base without an LLM) -> if needs_info, call provide_info -> "
        "generate_patch for code fixes -> review_patch (independent review; a rejected patch must be "
        "regenerated) -> submit_rerun with the rerun log (or, for a project with a "
        "ci_workflow and after human approval, start_ci_rerun then check_ci_rerun) -> draft_pull_request when "
        "the rerun passed, draft_issue otherwise. SHOW every draft to the user and call create_issue / "
        "create_pull_request with approved=true only after explicit approval."
    ),
)


def _run(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except AppError as exc:
        return {"error": str(exc)}


@mcp.tool()
def list_projects() -> list | dict:
    """List registered projects (name, repo path, log format, GitHub repo)."""
    return _run(service.list_projects)


@mcp.tool()
def add_project(name: str, path: str = "", log_format: str = "auto", github_repo: str = "",
                domain_hint: str = "", ci_workflow: str = "", ci_artifact: str = "") -> dict:
    """Register a project. `path` is a directory under the projects root (defaults to the name).
    `ci_workflow` (e.g. rerun.yml) enables verifying patches in GitHub Actions; `ci_artifact` is the
    artifact name that workflow uploads its test log as (default rerun-log)."""
    return _run(service.add_project, name, path, log_format, github_repo, domain_hint,
                ci_workflow, ci_artifact)


@mcp.tool()
def submit_log(project: str, log_text: str, name: str = "log") -> dict:
    """Parse a log into per-test results (passed/failed/skipped). Returns a run with counts."""
    return _run(service.submit_log, project, log_text, name)


@mcp.tool()
def get_run(run_id: str) -> dict:
    """Return a run and its per-test statuses."""
    return _run(service.get_run, run_id)


@mcp.tool()
def analyse_failure(run_id: str, test_id: str) -> dict:
    """Analyse ONE failed test. Uses the knowledge base first; calls the LLM only on a miss."""
    return _run(service.analyse_failure, run_id, test_id)


@mcp.tool()
def analyse_all_failures(run_id: str, batch_size: int = 0) -> dict:
    """Analyse every failed test in a run in parallel, `batch_size` at a time (0 = server default, max 20).

    Already-cached cases and knowledge-base hits are returned without an LLM call.
    Returns {results: [{test_id, case_id, category, confidence, needs_info}], errors: [{test_id, error}]}.
    Useful for Orchestrate flows and batch triage without manual per-test calls.
    """
    return _run(service.analyse_run, run_id, batch_size)


@mcp.tool()
def provide_info(case_id: str, answer: str, question: str = "",
                 force_continue: bool = False) -> dict:
    """Give extra logs/info for a case (answering a missing_info question) and re-analyse.

    When the soft round cap (MAX_INFO_ROUNDS, default 3) is reached the tool returns an error
    unless force_continue=true is passed. Set it only when the analysis is visibly converging
    and new information is available. The hard cap (MAX_INFO_ROUNDS_HARD, default 5) is absolute
    and cannot be overridden; at that point an issue is auto-drafted and analysis_exhausted=true
    is returned.
    """
    return _run(service.provide_info, case_id, answer, question, force_continue)


@mcp.tool()
def get_case(case_id: str) -> dict:
    """Return the current state of a case."""
    return _run(service.get_case, case_id)


@mcp.tool()
def generate_patch(case_id: str, notes: str = "") -> dict:
    """Generate a unified-diff patch for the diagnosed target file (needs a project repository)."""
    return _run(service.generate_patch, case_id, notes)


@mcp.tool()
def review_patch(case_id: str) -> dict:
    """Independently review the case's current patch (read-only; changes nothing in the repo).
    Rule checks first (skipped test, removed assertion, oversized diff, bare timeout bump), then a second
    LLM opinion on whether the change fixes the diagnosed cause. Returns the case with review =
    {verdict: approve|reject, reasons, warnings}. On reject, call generate_patch again with notes."""
    return _run(service.review_patch, case_id)


@mcp.tool()
def submit_rerun(case_id: str, log_text: str) -> dict:
    """Submit the log of a rerun with the patch applied. Passed -> verified in the knowledge base;
    failed -> automatic re-analysis with the new log."""
    return _run(service.submit_rerun, case_id, log_text)


@mcp.tool()
def start_ci_rerun(case_id: str, approved: bool = False) -> dict:
    """Push the patch to a fix branch and run the project's GitHub Actions workflow on it. Runs
    generated code in CI, so it requires approved=true AFTER a human agreed. Then call
    check_ci_rerun until rerun.status is passed or failed."""
    return _run(service.start_ci_rerun, case_id, approved)


@mcp.tool()
def check_ci_rerun(case_id: str) -> dict:
    """Check a running CI rerun. When the run is done its log is analysed like submit_rerun:
    passed -> verified; failed -> re-analysis. While rerun.status is 'running', call again later."""
    return _run(service.poll_ci_rerun, case_id)


@mcp.tool()
def draft_issue(case_id: str) -> dict:
    """Draft a GitHub issue (product bug, or a fix that failed its rerun). Nothing is published."""
    return _run(service.draft_issue, case_id)


@mcp.tool()
def create_issue(case_id: str, approved: bool = False) -> dict:
    """Publish the drafted issue. Requires approved=true AFTER a human reviewed the draft."""
    return _run(service.create_issue, case_id, approved)


@mcp.tool()
def draft_pull_request(case_id: str) -> dict:
    """Draft a pull request from the generated patch. Nothing is published."""
    return _run(service.draft_pr, case_id)


@mcp.tool()
def create_pull_request(case_id: str, approved: bool = False) -> dict:
    """Open the pull request. Requires approved=true AFTER a human reviewed the draft."""
    return _run(service.create_pr, case_id, approved)


@mcp.tool()
def kb_search(project: str = "") -> list:
    """List knowledge-base entries (problem statement, fix, status), optionally for one project."""
    return _run(service.kb_list, project)


class BearerAuth:
    """ASGI middleware: every HTTP request needs `Authorization: Bearer <MCP_AUTH_TOKEN>`."""

    def __init__(self, app, token: str):
        self.app, self.token = app, token.encode("utf-8")

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = dict(scope["headers"])
            supplied = headers.get(b"authorization", b"")
            scheme, _, value = supplied.partition(b" ")
            if scheme.lower() != b"bearer" or not hmac.compare_digest(value.strip(), self.token):
                body = b'{"error": "unauthorized"}'
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"application/json"),
                                        (b"www-authenticate", b"Bearer"),
                                        (b"content-length", str(len(body)).encode())]})
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


def http_app(host: str):
    """The streamable-http ASGI app behind bearer auth. Refuses to build without MCP_AUTH_TOKEN
    (set MCP_ALLOW_NO_AUTH=true only for a local rehearsal)."""
    app = mcp.streamable_http_app(host=host)
    if config.MCP_AUTH_TOKEN:
        return BearerAuth(app, config.MCP_AUTH_TOKEN)
    if os.environ.get("MCP_ALLOW_NO_AUTH", "").lower() == "true":
        return app
    raise SystemExit("MCP_AUTH_TOKEN is not set: refusing to expose the MCP tools over HTTP without "
                     "authentication. Set it in .env (or MCP_ALLOW_NO_AUTH=true for a local rehearsal).")


def main() -> None:
    transport = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("MCP_TRANSPORT", "stdio")
    if transport == "stdio":
        mcp.run("stdio")
    else:
        import uvicorn
        host = os.environ.get("MCP_HOST", "0.0.0.0")
        uvicorn.run(http_app(host), host=host, port=int(os.environ.get("MCP_PORT", "8001")))


if __name__ == "__main__":
    main()
