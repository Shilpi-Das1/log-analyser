# Log Analyser v2 - Flow and Architecture

Share this file with the team. The diagrams render on GitHub, GitLab and in VS Code (Mermaid).
Items marked **(later)** are designed but not built yet.

## 1. End-to-end flow

```mermaid
flowchart TD
    A["Upload log file<br/>choose Project"] --> B["Log parser (no LLM)<br/>pytest, JUnit XML, Maven, Go, generic"]
    B --> C{"Result per test"}
    C -->|Passed| P["Report only"]
    C -->|Skipped| S["Report only<br/>never analysed"]
    C -->|"Failed or parse error"| PA["Analyse failed tests in parallel<br/>UI: up to 5 selected<br/>MCP analyse_all_failures: ANALYSE_WORKERS, max 20<br/>one failure never aborts the others"]
    PA --> D["Analyse one failure"]

    D --> E{"Project KB<br/>verified fix, similarity ≥ 0.8?"}
    E -->|Yes| F["Replay stored fix blocks on current code<br/>no LLM call"]
    E -->|No| G["LLM analysis via llm.chat()<br/>Orchestrate agent log_analysis_engine<br/>category, evidence, confidence<br/>source lookup from project repo"]
    G --> H{"Confident?"}
    H -->|No| I["Ask user for more info<br/>re-analyse with the answers<br/>(soft cap: 3 rounds, hard cap: 5 rounds)"]
    I -->|"rounds < soft cap (3)"| G
    I -->|"rounds = soft cap (3)"| CAP["⚠ Warn user<br/>Continue 1 more round?<br/>or Draft Issue"]
    CAP -->|"force_continue=true"| G
    CAP -->|"Draft Issue"| N
    I -->|"rounds = hard cap (5)"| N
    H -->|Yes| J{"Category"}
    J -->|"code fix possible<br/>repo mode"| K["Generate patch<br/>OLD/NEW blocks, diff built locally"]
    J -->|"product_bug"| N
    J -->|"env_infra, other"| W["Show diagnosis<br/>optionally save to project KB as suggested"]
    F --> L
    K --> L{"Rerun with the patch"}

    L -->|"Upload the rerun log"| M
    L -->|"Run patch in CI<br/>human approval first<br/>GitHub Actions on a log-analyser/fix-* branch<br/>Jenkins (later)"| CI["Dispatch workflow, poll the run<br/>download the log artifact<br/>timeout or unreadable log: back to pending"]
    CI --> M["submit_rerun<br/>parse the rerun log"]
    M --> Q{"Test passes now?"}
    Q -->|Yes| R["Draft pull request<br/>human approval, then GitHub API<br/>opened from the tested CI branch"]
    Q -->|"No, attempts left (max 2)"| T["Re-analyse<br/>previous analysis + new log<br/>CI branch deleted"]
    T --> G
    Q -->|"No, attempts exhausted (2)"| N["Draft issue<br/>auto-drafted, human approval, then GitHub API<br/>evidence + fix attempts"]

    R --> U["Project KB: problem + fix<br/>status = verified"]
    N --> V["Project KB: problem<br/>status = open_issue"]
```

## 2. Architecture

### 2.1 Layers and components

```mermaid
flowchart TB
    subgraph Clients["Clients"]
        UI["Web UI<br/>3 tabs, LLM backend selector in the header"]
        AG["MCP clients<br/>Bob, other agents<br/>watsonx Orchestrate (later)"]
    end

    subgraph Entry["Entry points - one process each, same code"]
        FL["app.py<br/>Flask JSON API + SPA"]
        MC["mcp_server.py<br/>17 MCP tools"]
    end

    subgraph Core["core/ - log-analyser-v2 container"]
        SV["service.py<br/>all orchestration<br/>the only layer web and MCP call"]
        PR["analyse_run<br/>thread pool, ANALYSE_WORKERS"]
        REG["projects.py<br/>registry, projects.json"]
        PAR["parsers.py + extract.py<br/>deterministic, no LLM"]
        LOC["locator.py<br/>stack frames to repo files"]
        CLS["classifier.py<br/>confidence gate, needs-info loop"]
        PAT["patcher.py<br/>exact-match blocks + difflib"]
        KB[("kb.py<br/>SQLite + FTS5")]
        GH["github.py<br/>approval gate, dry-run, CI rerun"]
        ST[("store.py<br/>runs and cases, JSON<br/>per-object lock files")]
        ROUTER["llm.py<br/>llm.chat()"]
        ORCH["llm_orchestrate.py<br/>IAM token cached, refreshed on 401"]
    end

    subgraph External["External"]
        OAGENT["watsonx Orchestrate<br/>agent log_analysis_engine"]
        GHB["GitHub<br/>issues, PRs, Actions"]
        JK["Jenkins (later)"]
        REPOS[("Project repos<br/>read-only under PROJECTS_ROOT")]
    end

    UI --> FL
    AG --> MC
    FL --> SV
    MC --> SV
    SV --> PR
    PR --> SV
    SV --> REG
    SV --> PAR
    SV --> LOC --> REPOS
    SV --> CLS
    SV --> PAT --> REPOS
    CLS --> KB
    SV --> KB
    SV --> GH --> GHB
    SV --> ST
    SV -.-> JK
    CLS --> ROUTER
    PAT --> ROUTER
    ROUTER --> ORCH --> OAGENT
```

### 2.2 Layer responsibilities

| Layer | Files | Rule |
|---|---|---|
| Clients | Web UI, MCP clients | Never talk to `core/` internals; only the entry points |
| Entry points | `app.py`, `mcp_server.py` | Map `AppError` to HTTP 4xx or `{"error": ...}`; no business logic |
| Orchestration | `core/service.py` | Single place that sequences parse, analyse, patch, rerun, publish |
| Domain | parsers, locator, classifier, patcher, kb | Pure logic; the LLM is only reached through the router |
| LLM entry point | `core/llm.py` | Every LLM call goes through `llm.chat()` |
| LLM backend | `llm_orchestrate.py` | The only backend: POSTs to the Orchestrate agent; returns `{content, prompt_tokens, completion_tokens, elapsed_s}`; thread-safe |
| Persistence | `store.py`, `kb.py`, `projects.py` | JSON/SQLite under `DATA_DIR`; read-modify-write of runs and cases goes through `store.update` |
| Integrations | `github.py` | All GitHub calls; publishes only when `approved is True` |

### 2.3 Parallel analysis

```mermaid
sequenceDiagram
    participant C as UI or MCP client
    participant S as service.analyse_run
    participant W as Worker threads (N)
    participant L as LLM router
    participant R as Run file (store.update)
    C->>S: analyse_all_failures(run_id, batch_size)
    S->>W: one task per failed test (N = batch_size or ANALYSE_WORKERS, max 20)
    par test 1
        W->>W: KB lookup, replay on hit (no LLM)
        W->>L: classify on a miss
        W->>R: link case_id (lock, re-read, write)
    and test 2 ... N
        W->>L: classify
        W->>R: link case_id (lock, re-read, write)
    end
    W-->>S: results in test order, errors collected
    S-->>C: {total_failed, analysed, workers, results, errors}
```

Keep `ANALYSE_WORKERS` within the LLM plan's rate limit (watsonx.ai Lite: 2 requests/s; Essentials and Standard: 8).

## 3. Project registry entry

| Field | Example |
|---|---|
| `name` | `ocs-ci`, `payments-java` |
| `path` | sub-folder of `PROJECTS_ROOT` containing the repo (missing folder = generic mode) |
| `log_format` | `auto`, `pytest`, `junit`, `go`, `maven`, `generic` |
| `github_repo` | `org/repo` for issues and PRs (falls back to `GITHUB_REPO`) |
| `domain_hint` | free text added to the classifier prompt |
| `ci_workflow`, `ci_artifact` | GitHub Actions workflow and artifact name used by "Run patch in CI" |
| Jenkins job and parameters **(later)** | job name; parameters for branch and test selector |

## 4. Re-analysis loop

```mermaid
sequenceDiagram
    participant U as User or agent
    participant S as Log Analyser
    participant L as LLM (Bob or watsonx.ai)
    participant G as GitHub
    U->>S: submit_log(project, log)
    S->>S: Parse per-test results
    U->>S: analyse_failure(test) or analyse_all_failures(run)
    S->>S: Project KB lookup (miss)
    S->>L: Classify with log + source
    L-->>S: Low confidence + questions
    S-->>U: Ask for more info (round 1 of 3)
    U->>S: provide_info(answer)
    S->>L: Re-classify with the answer
    L-->>S: Still needs info (round 2, 3 …)
    Note over S,U: Soft cap hit (round = MAX_INFO_ROUNDS, default 3)
    S-->>U: ⚠ Max rounds reached — continue or draft issue?
    alt User continues (force_continue=true)
        U->>S: provide_info(answer, force_continue=true)
        S->>L: Re-classify
        L-->>S: Diagnosis or still needs info
        Note over S: Hard cap (MAX_INFO_ROUNDS_HARD, default 5) — auto-draft issue
    else User drafts issue
        S-->>U: Draft issue (auto-generated)
    end
    Note over U,S: Happy path after confident diagnosis
    U->>S: generate_patch
    S->>L: Request OLD/NEW blocks
    L-->>S: Blocks (validated against the file)
    alt Rerun log uploaded
        U->>S: submit_rerun(log)
    else Run patch in CI (approved=true after a human agreed)
        U->>S: start_ci_rerun(case_id, approved=true)
        S->>G: Push log-analyser/fix-* branch, dispatch workflow
        U->>S: check_ci_rerun(case_id) until finished
        S->>G: Find run, download log artifact
        S->>S: submit_rerun(artifact log)
    end
    alt Test passes
        S->>S: Project KB entry = verified
        S-->>U: Draft pull request
        U->>S: create_pull_request(approved=true)
        S->>G: Open PR from the tested branch (or via contents API)
    else Test still fails (attempt 1 of 2)
        S->>G: Delete the fix branch
        S->>L: Re-analyse with new log + previous analysis
    else Attempts exhausted (2 of 2)
        S->>S: Auto-draft issue
        S-->>U: Draft issue (attempts exhausted)
        U->>S: create_issue(approved=true)
        S->>G: Create issue
    end
```

At most 3 CI runs are started per case. A CI timeout or an unreadable log returns the case to `pending`, so a log can still be uploaded.

## 5. watsonx Orchestrate — collaborator agents (later)

Not required. The web UI and the MCP server work without it. If you add it, the 17 MCP tools can be
registered in Orchestrate and split across **4 collaborator agents** (Orchestrate's term for
sub-agents), with a supervisor agent that delegates to them. Before connecting, add authentication to
the MCP endpoint and avoid passing whole logs through the model (`submit_log` and `submit_rerun` take
the log text as an argument).

```mermaid
flowchart TD
    OR(["🧠 Orchestrator Agent<br/>(supervisor)<br/>Routes tasks, enforces<br/>human-approval gate"])

    subgraph PA["🔧 Project Agent"]
        PA1["list_projects"]
        PA2["add_project"]
    end

    subgraph AA["🔍 Analysis Agent"]
        AA1["submit_log"]
        AA2["get_run"]
        AA3["analyse_failure"]
        AA4["analyse_all_failures"]
        AA5["provide_info"]
        AA6["get_case"]
    end

    subgraph FA["🩹 Fix Agent"]
        FA1["generate_patch"]
        FA2["submit_rerun"]
        FA3["check_ci_rerun"]
        FA4["kb_search"]
        FA5["start_ci_rerun ⚠️ approved=true"]
    end

    subgraph GA["🐙 GitHub Agent"]
        GA1["draft_issue"]
        GA2["create_issue ⚠️ approved=true"]
        GA3["draft_pull_request"]
        GA4["create_pull_request ⚠️ approved=true"]
    end

    OR -->|"What projects exist?"| PA
    OR -->|"Parse log, analyse failures"| AA
    PA -->|"project name + run_id"| AA
    AA -->|"case_id, can_patch=true"| FA
    AA -->|"product_bug / no fix possible"| GA
    FA -->|"rerun passed → pr_draft"| GA
    FA -->|"rerun failed → issue_draft"| GA
```

### How the hand-offs work

| From | To | Trigger | Data passed |
|---|---|---|---|
| Orchestrator | Project Agent | "list repos" or "add project" | — |
| Orchestrator | Analysis Agent | log text received | project name |
| Project Agent | Analysis Agent | project registered | `project`, `run_id` |
| Analysis Agent | Fix Agent | `can_patch = true`, confident diagnosis | `case_id` |
| Analysis Agent | GitHub Agent | `product_bug` or `env_infra`, no fix possible | `case_id` |
| Fix Agent | GitHub Agent | `rerun.status = "passed"` | `case_id` with patch |
| Fix Agent | GitHub Agent | `rerun.status = "failed"`, attempts exhausted | `case_id` |

> **Safety:** `create_issue`, `create_pull_request` and `start_ci_rerun` require `approved=true`.
> The server rejects calls without it, but the calling agent supplies that value. The orchestrator
> must surface the draft to the user and wait for explicit confirmation before passing `approved=true`.
> A simpler split is two agents: **Triage** (everything that only reads or drafts) and **Publisher**
> (the three approval-gated tools).

---

## 6. Decisions worth explaining in the demo

- The parser is deterministic: pass/fail/skip never depends on the LLM.
- The KB reuses only **verified** fixes (a rerun passed) and replays them with exact-match blocks, so a stale fix fails safely and falls back to the LLM.
- A timeout is a symptom: without a stated awaited operation, confidence is capped and the user is asked questions.
- Nothing is published without `approved=true`; `GITHUB_DRY_RUN` allows rehearsals.
- Repositories are read-only inputs; PRs are created through the GitHub API.
- All LLM work goes to one Orchestrate agent, `log_analysis_engine`; every case records `llm: {backend: orchestrate, model: log_analysis_engine}`.
- Failed tests are analysed in parallel; shared run files are updated under a per-object lock so no `case_id` link is lost.
