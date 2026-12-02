# Deploys the log-analyser MCP toolkit and the 6 Orchestrate agents.
#
# Prerequisites:
#   pip install ibm-watsonx-orchestrate
#   orchestrate env add -n <name> -u <instance-url> --type ibm_iam   # or mcsp / developer edition
#   orchestrate env activate <name>
#
# Usage:  .\orchestrate\deploy.ps1 -McpUrl "https://<host>/mcp" -McpToken "<same value as MCP_AUTH_TOKEN>"
#         (-McpToken is optional only when the MCP endpoint is not exposed beyond a private network)
param(
    [Parameter(Mandatory = $true)][string]$McpUrl,
    [string]$McpToken = "",
    [string]$ToolkitName = "log_analyser_tools",
    [string]$ConnectionId = "log_analyser_mcp"
)

$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path

function Invoke-Orchestrate {
    & orchestrate @args
    if ($LASTEXITCODE -ne 0) { throw "orchestrate $($args -join ' ') failed ($LASTEXITCODE)" }
}

# 1. Remote MCP toolkit exposing all 17 tools.
#    A toolkit that already exists (e.g. an old stdio one) is removed first so it is re-created as remote.
$connArgs = @()
if ($McpToken) {
    & orchestrate connections add -a $ConnectionId 2>$null
    foreach ($env in "draft", "live") {
        Invoke-Orchestrate connections configure -a $ConnectionId --env $env --type team --kind bearer
        Invoke-Orchestrate connections set-credentials -a $ConnectionId --env $env --token $McpToken
    }
    $connArgs = @("--app-id", $ConnectionId)
}
& orchestrate toolkits remove -n $ToolkitName 2>$null
Invoke-Orchestrate toolkits add --kind mcp --name $ToolkitName `
    --description "CI failure log analyser: parse logs, classify failures, patch, rerun, GitHub issues/PRs" `
    --url $McpUrl --transport streamable_http --tools=* @connArgs

# 2. Confirm the tool names match the "log_analyser_tools:<tool>" references used in the agent YAMLs.
Invoke-Orchestrate tools list

# 3. Collaborators first, supervisor last (it references them). Import creates a draft; deploy makes it live.
foreach ($f in "project_agent", "analysis_agent", "fix_agent", "github_agent", "ci_triage_orchestrator", "log_analysis_engine") {
    Invoke-Orchestrate agents import -f (Join-Path $here "agents\$f.yaml")
    Invoke-Orchestrate agents deploy -n $f
}

Invoke-Orchestrate agents list
Write-Host "Done. Chat with 'ci_triage_orchestrator' (orchestrate chat start)."
