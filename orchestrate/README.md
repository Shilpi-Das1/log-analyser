# watsonx Orchestrate agents

Agent definitions for the log analyser MCP server (see [`../docs/mcp-tools.md`](../docs/mcp-tools.md)
and section 5 of [`../docs/flow-diagram.md`](../docs/flow-diagram.md)).

| File | Agent | Tools / collaborators |
|---|---|---|
| `agents/project_agent.yaml` | `project_agent` | `list_projects`, `add_project` |
| `agents/analysis_agent.yaml` | `analysis_agent` | `submit_log`, `get_run`, `analyse_failure`, `analyse_all_failures`, `provide_info`, `get_case` |
| `agents/fix_agent.yaml` | `fix_agent` | `generate_patch`, `submit_rerun`, `start_ci_rerun`, `check_ci_rerun`, `kb_search` |
| `agents/github_agent.yaml` | `github_agent` | `draft_issue`, `create_issue`, `draft_pull_request`, `create_pull_request` |
| `agents/ci_triage_orchestrator.yaml` | `ci_triage_orchestrator` | the 4 agents above as `collaborators` |
| `agents/log_analysis_engine.yaml` | `log_analysis_engine` | none. The log analyser backend (`core/llm_orchestrate.py`) calls it for every classification and patch |
| `deploy.ps1` | | registers the MCP toolkit and imports all agents |

## Deploy

```powershell
pip install ibm-watsonx-orchestrate
orchestrate env add -n <name> -u <instance-url> --type ibm_iam
orchestrate env activate <name>
$env:MCP_AUTH_TOKEN = "<long random secret>"
python mcp_server.py streamable-http        # :8001/mcp, must be reachable from Orchestrate over HTTPS
.\orchestrate\deploy.ps1 -McpUrl "https://<host>/mcp" -McpToken $env:MCP_AUTH_TOKEN
```

`log_analysis_engine` is what the app itself calls. Deploy it and put its id in `.env`:

```powershell
orchestrate agents import -f orchestrate/agents/log_analysis_engine.yaml
orchestrate agents deploy -n log_analysis_engine
orchestrate agents list -v        # copy its "id" into ORCHESTRATE_AGENT_ID
```

## Check before relying on it

Written against ADK 2.20.0. The CLI flags in `deploy.ps1` and the YAML field names were checked
against that version's `--help` and `agents create --output`. These were not run against a live tenant:

- **Tool references.** The agents use `log_analyser_tools:<tool>`. After `toolkits add`, run
  `orchestrate tools list` and fix the names in the YAMLs if they differ.
- **Model.** `llm: groq/openai/gpt-oss-120b` is a placeholder. Run `orchestrate models list` and
  use a model available in your tenant.
- **Agent style.** `style: react`. Keep it, or choose another style supported by your tenant.

## Security

- Set `MCP_AUTH_TOKEN` on the server: every request to `:8001/mcp` must then carry
  `Authorization: Bearer <token>` (401 otherwise). `deploy.ps1 -McpToken` stores the same token in an
  Orchestrate `bearer` connection. Without the variable the endpoint is open and logs a warning, so
  keep it on a private network.
- Keep `GITHUB_DRY_RUN=true` on the MCP server until the full flow is tested.
- The `approved=true` gate is enforced in the server only as a boolean, so the agent prompt is what
  stops an agent setting it. Keep `create_issue` and `create_pull_request` on `github_agent` only.
- `GITHUB_TOKEN`, `GITHUB_REPO` and `GITHUB_DRY_RUN` are set on the MCP server host (`.env`), not in Orchestrate.

## Known limitation

`submit_log` and `submit_rerun` take the whole log as a tool argument, so the model has to pass it
through. Very large logs may be truncated.
