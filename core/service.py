"""Service layer shared by the Flask UI and the MCP server.

Flow: submit_log (parse, no LLM) -> analyse_failure (KB first, LLM only on a miss) ->
generate_patch -> [rerun log: uploaded, or produced by a GitHub Actions run on a fix branch] ->
draft/create PR or issue (human approval required).
"""
import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from core import config, extract, github, kb, llm, locator, parsers, patcher, projects, reviewer, store
from core.classifier import classify
from core.errors import AppError, GitHubError, LLMError, PatchError

MAX_ATTEMPTS = 2
MAX_CI_STARTS = 3          # CI runs dispatched per case, including abandoned ones
SOURCES = ("upload", "github_actions")
RERUN_BRANCH_PREFIX = "log-analyser/"     # fix branches pushed by start_ci_rerun
META_KEYS = ("run_url", "run_number", "workflow", "branch", "sha", "artifact", "repo")


# ── projects (thin wrappers so the web and MCP layers share one entry point) ──

def list_projects() -> list[dict]:
    return projects.list_projects()


def add_project(name: str, path: str = "", log_format: str = "auto", github_repo: str = "",
                domain_hint: str = "", ci_workflow: str = "", ci_artifact: str = "") -> dict:
    return projects.add(name, path, log_format, github_repo, domain_hint, ci_workflow, ci_artifact)


def remove_project(name: str) -> None:
    projects.remove(name)


def refresh_project(name: str) -> dict:
    return projects.refresh(name)


# ── runs ─────────────────────────────────────────────────────────────

def _run_view(run: dict) -> dict:
    tests = [{k: v for k, v in t.items() if k != "log"} for t in run["tests"]]
    return {**run, "tests": tests}


def _clean_meta(meta: dict | None) -> dict:
    """Keep only known keys, as short strings; run_url must be http(s) (it is rendered as a link)."""
    out = {k: str(meta[k])[:200] for k in META_KEYS if meta and meta.get(k)}
    if not out.get("run_url", "https://").lower().startswith(("http://", "https://")):
        del out["run_url"]
    return out


def _stamped(name: str, created: str) -> str:
    """'pytest-output.log' -> 'pytest-output_2026-11-21_07-22-42.log' (created is UTC ISO)."""
    stem, ext = os.path.splitext(name)
    return f"{stem}_{created[:19].replace('T', '_').replace(':', '-')}{ext}"


def _rerun_case_of(branch: str) -> str:
    """Id of the case whose CI rerun used *branch* (current or an earlier, deleted one), else ''."""
    for case in store.list_all("cases"):
        if branch == (case.get("ci") or {}).get("branch") or branch in case.get("ci_old_branches", []):
            return case["id"]
    return ""


def submit_log(project: str, log_text: str, name: str = "log", source: str = "upload",
               meta: dict | None = None) -> dict:
    """Parse a log into per-test results. Deterministic; never calls the LLM.

    source is "upload" (a person) or "github_actions" (the CI job). CI logs get the UTC
    date/time added to their name so repeated runs of the same file stay distinguishable.
    A CI log from a log-analyser/* fix branch is tagged origin="ci_rerun" (and linked to its case
    as rerun_of): it belongs to a patch verification, so it must not be analysed as a new failure.
    """
    if source not in SOURCES:
        raise AppError("Unknown log source.")
    clean_meta = _clean_meta(meta)
    if not project and source == "github_actions":
        project = projects.match_repo(clean_meta.get("repo", ""))
    proj = projects.get(project) if project else {}
    if not isinstance(log_text, str):
        raise AppError("The log must be text.")
    if not log_text.strip():
        raise AppError("The log is empty.")
    if len(log_text) > config.MAX_LOG_CHARS:
        raise AppError("The log is too large.")
    parsed = parsers.parse(log_text, proj.get("log_format", "auto"), name)
    for test in parsed["tests"]:
        test["case_id"] = None
    created = store.now()
    if source == "github_actions":
        name = _stamped(name[:90], created)
    run = {"id": store.new_id(), "project": project, "name": name[:120], "created": created,
           "format": parsed["format"], "counts": parsed["counts"], "tests": parsed["tests"],
           "source": source, "meta": clean_meta, "origin": "ci", "rerun_of": ""}
    if source == "github_actions" and clean_meta.get("branch", "").startswith(RERUN_BRANCH_PREFIX):
        run["origin"], run["rerun_of"] = "ci_rerun", _rerun_case_of(clean_meta["branch"])
    elif source == "upload":
        run["origin"] = "upload"
    store.save("runs", run)
    return _run_view(run)


def get_run(run_id: str) -> dict:
    return _run_view(store.load("runs", run_id))


def list_runs(project: str = "") -> list[dict]:
    """Run summaries, newest first. `analysed` = failed tests that already have a case."""
    runs = store.list_all("runs")
    return [{**{k: r[k] for k in ("id", "project", "name", "created", "format", "counts")},
             "source": r.get("source", "upload"), "meta": r.get("meta", {}),
             "origin": r.get("origin", "upload"), "rerun_of": r.get("rerun_of", ""),
             "analysed": sum(1 for t in r["tests"] if t.get("case_id"))}
            for r in runs if not project or r["project"] == project]


# ── cases ────────────────────────────────────────────────────────────

def _root(case: dict):
    if not case.get("project"):
        return None
    try:
        root = projects.root_of(projects.get(case["project"]))
    except AppError:
        return None
    return root if root.is_dir() else None


def capabilities(case: dict) -> dict:
    cls = case.get("classification") or {}
    root = _root(case)
    target = cls.get("target_file") or ""
    target_ok = bool(root and target) and _is_file(root, target)
    confident = not cls.get("needs_info", True)
    rerun = case.get("rerun") or {}
    proj = _project_or_empty(case)
    repo = projects.github_repo_of(proj)
    return {
        "mode": "repo" if root else "generic",
        "can_patch": bool(target_ok and confident),
        "can_issue": bool((cls.get("category") == "product_bug" and confident)
                          or rerun.get("status") == "failed"),
        "can_rerun": bool(case.get("patch")),
        "can_ci_rerun": bool(case.get("patch") and proj.get("ci_workflow") and github.configured(repo)
                             and rerun.get("status") not in ("running", "passed")
                             and case.get("ci_starts", 0) < MAX_CI_STARTS),
        "review_required": config.REQUIRE_PATCH_REVIEW,
        "github_configured": github.configured(repo),
        "github_repo": repo,
    }


def _resolve_target_file(root, rel: str) -> str:
    """Return the repo-relative path for *rel*, falling back to the locator index.

    The LLM sometimes emits a bare package path ("com/ocs/quota/Foo.java") or just
    a filename ("Foo.java") instead of the full repo-relative path.  Resolve it the
    same way stack-trace frames are resolved so patch generation works in all cases.
    """
    # Direct hit — most common path
    try:
        path = (root / rel).resolve()
        path.relative_to(root.resolve())
        if path.is_file():
            return rel
    except (ValueError, OSError):
        pass
    # Fallback through the locator's file-name index
    resolved = locator.resolve(rel, root)
    if resolved and resolved.is_file():
        return resolved.relative_to(root).as_posix()
    return rel  # return as-is; patcher will raise a clear error


def _is_file(root, rel: str) -> bool:
    resolved_rel = _resolve_target_file(root, rel)
    try:
        path = (root / resolved_rel).resolve()
        path.relative_to(root.resolve())
        return path.is_file()
    except (ValueError, OSError):
        return False


def _project_or_empty(case: dict) -> dict:
    try:
        return projects.get(case["project"])
    except AppError:
        return {}


def _public(case: dict) -> dict:
    out = {k: v for k, v in case.items() if k not in ("excerpt", "patch", "kb_hints")}
    out["kb_hints"] = [{k: h[k] for k in ("id", "problem", "status", "score")} for h in case.get("kb_hints", [])]
    if case.get("patch"):
        out["patch"] = {"file": case["patch"]["file"], "diff": case["patch"]["diff"],
                        "from_kb": bool(case["patch"].get("from_kb")),
                        "warnings": case["patch"].get("warnings", [])}
    out["capabilities"] = capabilities(case)
    return out


def _classify(case: dict) -> None:
    backend = llm.active_backend()               # captured before the call: the UI may switch mid-analysis
    case["classification"] = classify(case)
    case["llm"] = {"backend": backend, "model": llm.model_of(backend)}
    cls = case["classification"]
    case["history"].append({"at": store.now(), "category": cls["category"],
                            "confidence": cls["confidence"], "source": case["source"],
                            "info_count": len(case["info"]), "backend": backend})


def _replay_from_kb(case: dict, root, entry: dict) -> bool:
    """Apply a verified KB fix to the current code. True on success (no LLM call)."""
    try:
        case["patch"] = patcher.replay(root, entry["patch_file"], entry["patch_blocks"])
    except AppError:
        return False                       # code changed since the fix was recorded
    case["patch_error"] = None
    case["review"] = _build_review(case, case["patch"], auto=True)   # kb: approved, no LLM call
    case["classification"] = {
        "category": entry["category"] or "test_bug", "confidence": 1.0, "needs_info": False,
        "summary": entry["problem"], "root_cause": entry["problem"], "evidence": [],
        "waiting_on": "", "suspected_component": "", "error_signature": case["signature"],
        "issue_title": "", "fix_suggestion": entry["fix_text"], "target_file": entry["patch_file"],
        "missing_info": [], "tokens": 0}
    case["source"] = "kb"
    case["kb_entry"] = entry["id"]
    kb.touch(entry["id"], case.get("project", ""))
    case["history"].append({"at": store.now(), "category": case["classification"]["category"],
                            "confidence": 1.0, "source": "kb", "info_count": 0})
    return True


def analyse_failure(run_id: str, test_id: str) -> dict:
    """Analyse one failed test. Skipped/passed tests are rejected on purpose."""
    run = store.load("runs", run_id)
    if run.get("origin") == "ci_rerun":
        of = f" of case {run['rerun_of']}" if run.get("rerun_of") else ""
        raise AppError(f"This log is a CI rerun{of} (branch {run['meta'].get('branch', '')}), not a new "
                       "failure. Its result is handled by that case; upload the log yourself to analyse it anyway.")
    test = next((t for t in run["tests"] if t["id"] == test_id), None)
    if not test:
        raise AppError("Test not found in this run.")
    if test["status"] != "failed":
        raise AppError(f"Only failed tests are analysed (this test is {test['status']}).")
    if test.get("case_id"):
        return get_case(test["case_id"])

    proj = projects.get(run["project"]) if run["project"] else {}
    root = projects.root_of(proj) if proj else None
    root = root if (root and root.is_dir()) else None
    log = test["log"] or test["reason"] or test["name"]
    frames, sources = locator.collect_sources(log, root)
    signature = kb.signature_of(log)
    hints = kb.search(run["project"], signature)
    case = {
        "id": store.new_id(), "project": run["project"], "run_id": run_id, "test_id": test_id,
        "name": test["name"], "created": store.now(), "format": run["format"],
        "domain_hint": proj.get("domain_hint", ""), "excerpt": extract.clip(log),
        "signature": signature, "frames": frames, "sources": sources, "kb_hints": hints,
        "kb_entry": None, "source": "llm", "info": [], "classification": None, "patch": None,
        "issue_draft": None, "pr_draft": None, "published": [], "history": [], "rerun": None}

    entry = kb.reusable(hints)
    if not (entry and root and _replay_from_kb(case, root, entry)):
        _classify(case)
    store.save("cases", case)

    def link(fresh: dict) -> None:         # re-read under lock: parallel analyses share the run file
        for t in fresh["tests"]:
            if t["id"] == test_id:
                t["case_id"] = case["id"]

    store.update("runs", run_id, link)
    return _public(case)


def analyse_run(run_id: str, workers: int = 0) -> dict:
    """Analyse every failed test of a run, `workers` at a time (default config.ANALYSE_WORKERS, max 20).

    KB hits and already-analysed tests return without an LLM call. One failing test never aborts the
    others; its error is reported in `errors`. Results keep the order of the run's tests.
    """
    failed = [t for t in store.load("runs", run_id)["tests"] if t["status"] == "failed"]
    workers = max(1, min(workers if workers > 0 else config.ANALYSE_WORKERS, 20, len(failed) or 1))

    def one(test: dict) -> tuple[dict, dict | None, str]:
        try:
            return test, analyse_failure(run_id, test["id"]), ""
        except AppError as exc:
            return test, None, str(exc)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        outcomes = list(pool.map(one, failed))

    results, errors = [], []
    for test, case, error in outcomes:
        if case is None:
            errors.append({"test_id": test["id"], "error": error})
            continue
        cls = case.get("classification") or {}
        results.append({"test_id": test["id"], "case_id": case["id"], "category": cls.get("category"),
                        "confidence": cls.get("confidence"), "needs_info": cls.get("needs_info", False),
                        "summary": cls.get("summary", "")})
    return {"run_id": run_id, "total_failed": len(failed), "analysed": len(results),
            "workers": workers, "results": results, "errors": errors}


def get_case(case_id: str) -> dict:
    return _public(store.load("cases", case_id))


def provide_info(case_id: str, answer: str, question: str = "",
                 force_continue: bool = False) -> dict:
    """Accept additional context and re-analyse.

    Round limits (configurable via MAX_INFO_ROUNDS / MAX_INFO_ROUNDS_HARD in .env):
    - Soft cap (MAX_INFO_ROUNDS): warns the caller; blocked unless force_continue=True.
    - Hard cap (MAX_INFO_ROUNDS_HARD): auto-drafts an issue and returns; cannot be overridden.
    """
    answer = (answer or "").strip()
    if not answer:
        raise AppError("Provide some information (text, log lines or command output).")
    case = store.load("cases", case_id)
    rounds = len(case.get("info", []))

    # Hard cap — no override; auto-draft issue and surface exhausted flag.
    if rounds >= config.MAX_INFO_ROUNDS_HARD:
        store.save("cases", case)
        try:
            draft_issue(case_id)
            case = store.load("cases", case_id)
        except AppError:
            pass   # can_issue may be False; best-effort draft
        result = _public(case)
        result["analysis_exhausted"] = True
        return result

    # Soft cap — blocked unless the caller explicitly opts in.
    if rounds >= config.MAX_INFO_ROUNDS and not force_continue:
        raise AppError(
            f"Max analysis rounds ({config.MAX_INFO_ROUNDS}) reached. "
            "Call provide_info again with force_continue=true to add one more round, "
            "or draft an issue."
        )

    case["info"].append({"question": question[:300], "text": answer[:config.MAX_INFO_CHARS], "at": store.now()})
    root = _root(case)
    _, extra = locator.collect_sources(answer, root)
    known = {(s["file"], s["focus_line"]) for s in case["sources"]}
    case["sources"] += [s for s in extra if (s["file"], s["focus_line"]) not in known]
    case["patch"] = case["issue_draft"] = case["pr_draft"] = None
    case["review"] = case["patch_error"] = None
    case["source"] = "llm"
    _classify(case)
    store.save("cases", case)
    result = _public(case)
    # Warn when this round hit or exceeded the soft cap (so the caller knows next call needs
    # force_continue=True or they should draft an issue).
    result["analysis_capped"] = (len(case["info"]) >= config.MAX_INFO_ROUNDS)
    return result


def generate_patch(case_id: str, notes: str = "") -> dict:
    case = store.load("cases", case_id)
    if not capabilities(case)["can_patch"]:
        raise AppError("Patch generation needs a confident diagnosis and a target file inside the "
                       "project repository (generic mode has no patch generation).")
    if (case.get("rerun") or {}).get("status") == "running":
        raise AppError("A CI rerun is in progress for this patch; wait for it to finish.")
    _drop_ci_branch(case)                  # a new patch invalidates any earlier fix branch
    root = _root(case)
    # Normalise target_file: LLM may return a short package path or bare filename
    target = _resolve_target_file(root, case["classification"]["target_file"])
    try:
        patch = patcher.generate(root, target, case["classification"], notes)
    except PatchError as exc:              # keep the reason on the case so the UI can show why there is no patch
        failure = {"reason": str(exc), "at": store.now()}
        store.update("cases", case_id, lambda fresh: fresh.update(patch_error=failure))
        raise
    case["patch"] = patch
    case["patch_error"] = None
    case["review"] = _build_review(case, patch, auto=True)     # every new patch is reviewed, no button needed
    case["pr_draft"] = None
    attempts = (case.get("rerun") or {}).get("attempts", 0)
    case["rerun"] = {"status": "pending", "attempts": attempts} if attempts else None
    store.save("cases", case)
    return _public(case)


def _patch_hash(patch: dict) -> str:
    return hashlib.sha256(patch["diff"].encode("utf-8")).hexdigest()[:16]


def _build_review(case: dict, patch: dict, auto: bool) -> dict:
    """Review `patch`: rules first, then (if enabled) a second LLM opinion.

    `auto` is generate_patch's own review: the LLM opinion follows PATCH_REVIEW_LLM and an LLM failure
    becomes verdict "unavailable" instead of failing patch generation. The review_patch tool is not
    auto: it always asks the LLM and lets an LLMError through.
    Verdicts: approve | reject | unavailable. Every one carries plain-language reasons for the UI.
    """
    if patch.get("from_kb"):
        review = {"verdict": "approve", "reasons": ["Replayed from a verified knowledge-base fix."],
                  "checks": [], "warnings": patch.get("warnings", []), "checked_by": "kb", "tokens": 0}
    else:
        blocking, warnings = reviewer.check(_root(case), patch, case["classification"])
        if blocking:
            review = {"verdict": "reject", "reasons": blocking, "checks": [], "warnings": warnings,
                      "checked_by": "rules", "tokens": 0}
        else:
            checks = reviewer.passed_checks(patch)
            if not auto or config.PATCH_REVIEW_LLM:
                try:
                    review = reviewer.llm_review(case["classification"], patch, warnings)
                except LLMError as exc:
                    if not auto:
                        raise
                    review = {"verdict": "unavailable", "warnings": warnings, "checked_by": "rules", "tokens": 0,
                              "reasons": [f"The rule checks passed, but the LLM reviewer could not run: {exc}"]}
            else:
                review = {"verdict": "approve", "warnings": warnings, "checked_by": "rules", "tokens": 0,
                          "reasons": ["All rule checks passed. The LLM opinion is switched off (PATCH_REVIEW_LLM=false)."]}
            review["checks"] = checks
    review.update(at=store.now(), patch_hash=_patch_hash(patch))
    return review


def review_patch(case_id: str) -> dict:
    """Independent review of the case's current patch: rules first, then a second LLM opinion.

    generate_patch already reviews every new patch; this re-runs the full review (for example after
    an "unavailable" verdict). The verdict is stored on the case together with a hash of the diff, so it
    only counts for this exact patch. With REQUIRE_PATCH_REVIEW, start_ci_rerun and create_pr refuse
    without an approval. A fix replayed from the verified knowledge base is approved without a review.
    """
    case = store.load("cases", case_id)
    patch = case.get("patch")
    if not patch:
        raise AppError("Generate a patch before reviewing it.")
    if _root(case) is None:
        raise AppError("A patch review needs the project repository.")
    review = _build_review(case, patch, auto=False)

    def _store(fresh: dict) -> None:
        if fresh.get("patch") and _patch_hash(fresh["patch"]) == review["patch_hash"]:
            fresh["review"] = review
        else:
            raise AppError("The patch changed while it was being reviewed; review it again.")

    return _public(store.update("cases", case_id, _store))


def _require_review(case: dict, action: str) -> None:
    """Gate for actions that run or publish a patch (only when REQUIRE_PATCH_REVIEW is on)."""
    patch = case.get("patch") or {}
    if not config.REQUIRE_PATCH_REVIEW or patch.get("from_kb"):
        return
    review = case.get("review") or {}
    if review.get("patch_hash") != _patch_hash(patch):
        raise AppError(f"Review the patch (review_patch) before {action}.")
    if review.get("verdict") == "unavailable":
        raise AppError(f"The patch review could not complete; call review_patch again before {action}. "
                       f"{'; '.join(review.get('reasons', []))}")
    if review.get("verdict") != "approve":
        raise AppError(f"The patch review rejected this patch; regenerate it before {action}. "
                       f"Reasons: {'; '.join(review.get('reasons', []))}")


# ── rerun (uploaded log, or a GitHub Actions run that feeds the same function) ──

def _drop_ci_branch(case: dict) -> None:
    """Delete the fix branch of an earlier CI rerun (best effort) and forget it."""
    ci = case.pop("ci", None)
    if ci and ci.get("run_url"):
        case["ci_last_run"] = ci["run_url"]       # keep the link so the run can still be found in the UI
    if ci and ci.get("branch"):
        # remembered so a log that still arrives from this branch is recognised as a rerun
        case["ci_old_branches"] = (case.get("ci_old_branches", []) + [ci["branch"]])[-10:]
        github.delete_branch(projects.github_repo_of(_project_or_empty(case)), ci["branch"])


def submit_rerun(case_id: str, log_text: str) -> dict:
    """Feed the log of a rerun with the patch applied. Passed -> verified; failed -> re-analyse."""
    case = store.load("cases", case_id)
    if not case.get("patch"):
        raise AppError("Generate a patch before submitting a rerun log.")
    if (case.get("rerun") or {}).get("status") == "running":
        raise AppError("A CI rerun is in progress for this patch; wait for it to finish.")
    proj = projects.get(case["project"])
    parsed = parsers.parse(log_text, proj.get("log_format", "auto"), case["name"])
    match = next((t for t in parsed["tests"] if t["id"] == case["test_id"]), None)
    if match is None and len(parsed["tests"]) == 1:
        match = parsed["tests"][0]           # single-result logs (generic format)
    if match is None:
        raise AppError("The rerun log does not contain this test.")
    attempts = ((case.get("rerun") or {}).get("attempts", 0)) + 1
    if match["status"] == "passed":
        case["rerun"] = {"status": "passed", "attempts": attempts}
        _save_kb(case, "verified")
    elif match["status"] == "skipped":
        raise AppError("The test was skipped in the rerun, so it proves nothing.")
    else:
        exhausted = attempts >= MAX_ATTEMPTS
        _drop_ci_branch(case)              # the fix did not work: do not leave its branch behind
        case["rerun"] = {"status": "failed", "attempts": attempts, "exhausted": exhausted}
        case["info"].append({"question": "Rerun with the proposed patch failed",
                             "text": match["log"][:config.MAX_INFO_CHARS], "at": store.now()})
        case["patch"] = case["review"] = case["patch_error"] = None
        if exhausted:
            # All patch attempts spent — skip further LLM re-analysis and go straight to issue.
            case["source"] = "llm"
            try:
                store.save("cases", case)
                draft_issue(case_id)
                case = store.load("cases", case_id)
            except AppError:
                pass   # can_issue may be False; fall through without a draft
        else:
            case["source"] = "llm"
            _classify(case)
    store.save("cases", case)
    return _public(case)


def start_ci_rerun(case_id: str, approved: bool) -> dict:
    """Push the patch to a fix branch and run the project's workflow on it (needs approval).

    The workflow must be `workflow_dispatch`-enabled, run only the failing test and upload its log
    as the project's `ci_artifact`. poll_ci_rerun later feeds that log into submit_rerun. With
    GITHUB_DRY_RUN nothing is pushed and the case stays "pending" so a log can be uploaded instead.
    """
    if approved is not True:
        raise AppError("Running the patch in CI requires explicit approval (approved=true).")
    case = store.load("cases", case_id)
    if not case.get("patch"):
        raise AppError("Generate a patch before running it in CI.")
    _require_review(case, "running it in CI")
    caps = capabilities(case)
    if not caps["can_ci_rerun"]:
        raise AppError("A CI rerun is not available: it needs a patch, a project ci_workflow, a configured "
                       "GitHub repository, no run already in progress or passed, and CI runs left for this case.")
    repo, patch, proj = caps["github_repo"], case["patch"], _project_or_empty(case)
    attempts = (case.get("rerun") or {}).get("attempts", 0)
    pushed = github.push_branch(repo, patch["file"], patch["new_content"],
                                f"Verify fix for {case['name']}: {patch['file']}"[:120])
    if pushed["dry_run"]:
        case["rerun"] = {"status": "pending", "attempts": attempts, "dry_run": True,
                         "note": "Dry run: no branch was pushed and no workflow was started. "
                                 "Upload the rerun log instead."}
        store.save("cases", case)
        return _public(case)
    branch = pushed["branch"]
    try:
        github.dispatch_workflow(repo, proj["ci_workflow"], branch,
                                 {"test_id": case["test_id"][:200], "case_id": case["id"]})
    except GitHubError:
        github.delete_branch(repo, branch)
        raise
    case["ci"] = {"branch": branch, "workflow": proj["ci_workflow"], "run_url": ""}
    case["ci_starts"] = case.get("ci_starts", 0) + 1
    case["rerun"] = {"status": "running", "attempts": attempts, "started": store.now()}
    store.save("cases", case)
    return _public(case)


def _abandon_ci(case: dict, message: str) -> dict:
    """Give up on a CI run: remove its branch and go back to a patch that can be rerun by upload."""
    attempts = (case.get("rerun") or {}).get("attempts", 0)
    _drop_ci_branch(case)
    case["rerun"] = {"status": "pending", "attempts": attempts, "note": message}
    store.save("cases", case)
    return _public(case)


def poll_ci_rerun(case_id: str) -> dict:
    """Check a running CI rerun. When the run has finished, its log goes through submit_rerun."""
    case = store.load("cases", case_id)
    rerun = case.get("rerun") or {}
    if rerun.get("status") != "running":
        return _public(case)
    repo = projects.github_repo_of(_project_or_empty(case))
    ci = case["ci"]
    started = datetime.fromisoformat(rerun["started"])
    expired = (datetime.now(timezone.utc) - started).total_seconds() > config.CI_TIMEOUT_S
    run = github.find_run(repo, ci["workflow"], ci["branch"])
    if run:
        ci["run_url"] = run["url"]
    if not run or run["status"] != "completed":
        if expired:
            return _abandon_ci(case, f"The CI run did not finish within {config.CI_TIMEOUT_S}s and was abandoned.")
        store.save("cases", case)
        return _public(case)
    try:
        log_text = github.download_artifact(repo, run["id"], _project_or_empty(case)["ci_artifact"])
    except GitHubError as exc:
        return _abandon_ci(case, f"The CI run ended ({run['conclusion'] or 'no conclusion'}) but its log "
                                 f"could not be read: {exc}")
    case["rerun"] = {"status": "pending", "attempts": rerun["attempts"]}
    store.save("cases", case)
    try:
        return submit_rerun(case_id, log_text)
    except AppError as exc:
        return _abandon_ci(store.load("cases", case_id), f"The CI log could not be used: {exc}")


# ── knowledge base ───────────────────────────────────────────────────

def _save_kb(case: dict, status: str, link: str = "") -> dict:
    cls = case["classification"]
    patch = case.get("patch") or {}
    if status == "verified" and patch.get("warnings"):
        # A passing rerun does not prove a fix that rewrote an assertion: keep it as a suggestion,
        # which is never replayed automatically.
        status = "suggested"
    return kb.record(case["project"], case["signature"], (cls["summary"] or case["signature"])[:200],
                     cls["category"], cls["fix_suggestion"], status, patch.get("file", ""),
                     patch.get("blocks"), link)


def save_to_kb(case_id: str) -> dict:
    case = store.load("cases", case_id)
    if not case.get("classification") or case["classification"]["needs_info"]:
        raise AppError("Only a confident diagnosis can be saved to the knowledge base.")
    verified = (case.get("rerun") or {}).get("status") == "passed"
    entry = _save_kb(case, "verified" if verified else "suggested")
    return {"entry": entry}


def kb_list(project: str = "") -> list[dict]:
    return kb.list_entries(project)


def kb_delete(entry_id: int, project: str = "") -> None:
    kb.delete(entry_id, project)


# ── issue / PR drafts and publishing ─────────────────────────────────

def draft_issue(case_id: str, force: bool = False) -> dict:
    """Draft an issue. `force=True` (explicit user override) skips the product_bug/failed-rerun gate.

    Publishing is unaffected: create_issue still needs approved=True.
    """
    case = store.load("cases", case_id)
    if not force and not capabilities(case)["can_issue"]:
        raise AppError("An issue can only be drafted for a confident product_bug or after a failed fix rerun.")
    cls = case["classification"]
    repo = projects.github_repo_of(_project_or_empty(case))
    duplicates = github.search_issues(repo, cls.get("error_signature") or case["signature"])
    evidence = "\n".join(f"- `{e}`" for e in cls["evidence"]) or "- (none captured)"
    answers = "\n".join(f"- {i['question'] or 'Additional info'}" for i in case["info"]) or "- none"
    tried = ""
    if (case.get("rerun") or {}).get("status") == "failed":
        tried = f"\n## Fix attempts\n{case['rerun']['attempts']} automated fix attempt(s) did not make the test pass.\n"
    body = (
        f"## Summary\n{cls['summary']}\n\n## Root cause (suspected)\n{cls['root_cause']}\n\n"
        f"## Evidence\n{evidence}\n\n## Component\n{cls['suspected_component'] or 'unknown'}\n\n"
        f"## Suggested next step\n{cls['fix_suggestion']}\n{tried}\n"
        f"## Failing test\n`{case['test_id']}` (project: {case['project']})\n\n"
        f"## Log excerpt\n```\n{case['excerpt'][:3500]}\n```\n\n"
        f"## Triage details\nConfidence: {cls['confidence']}; clarifications provided:\n{answers}\n\n"
        f"_Drafted by Log Analyser and approved by a human._")
    case["issue_draft"] = {"title": cls["issue_title"] or f"Test failure: {case['name']}: {cls['summary'][:70]}",
                           "body": body, "labels": ["bug", "triage"], "duplicates": duplicates}
    store.save("cases", case)
    return _public(case)


def draft_pr(case_id: str) -> dict:
    case = store.load("cases", case_id)
    if not case.get("patch"):
        raise AppError("Generate a patch first.")
    cls, patch = case["classification"], case["patch"]
    verified = (case.get("rerun") or {}).get("status") == "passed"
    case["pr_draft"] = {
        "title": f"Fix {case['name']}: {cls['summary'][:80]}",
        "body": (f"## Problem\n{cls['summary']}\n\n## Root cause\n{cls['root_cause']}\n\n"
                 f"## Verification\n{'Test passed on a rerun with this change.' if verified else 'NOT yet verified by a rerun.'}\n\n"
                 f"## Change\n`{patch['file']}`\n```diff\n{patch['diff'][:4000]}\n```\n\n"
                 f"_Generated by Log Analyser. Review before merging._"),
        "commit_message": f"Fix {patch['file']}: {cls['summary'][:60]}"}
    store.save("cases", case)
    return _public(case)


def update_draft(case_id: str, kind: str, title: str, body: str) -> dict:
    case = store.load("cases", case_id)
    key = {"issue": "issue_draft", "pr": "pr_draft"}.get(kind)
    if not key or not case.get(key):
        raise AppError("No such draft.")
    if (title or "").strip():
        case[key]["title"] = title.strip()[:250]
    if (body or "").strip():
        case[key]["body"] = body
    store.save("cases", case)
    return _public(case)


def create_issue(case_id: str, approved: bool) -> dict:
    if approved is not True:
        raise AppError("Creating an issue requires explicit approval (approved=true).")
    case = store.load("cases", case_id)
    draft = case.get("issue_draft")
    if not draft:
        raise AppError("Draft the issue first.")
    repo = projects.github_repo_of(_project_or_empty(case))
    result = github.create_issue(repo, draft["title"], draft["body"], draft["labels"])
    case["published"].append({"type": "issue", **result})
    _save_kb(case, "open_issue", result["url"])
    store.save("cases", case)
    return {"published": result, "case": _public(case)}


def create_pr(case_id: str, approved: bool) -> dict:
    if approved is not True:
        raise AppError("Creating a pull request requires explicit approval (approved=true).")
    case = store.load("cases", case_id)
    draft, patch = case.get("pr_draft"), case.get("patch")
    if not draft or not patch:
        raise AppError("Generate a patch and draft the pull request first.")
    _require_review(case, "opening a pull request")
    repo = projects.github_repo_of(_project_or_empty(case))
    branch = (case.get("ci") or {}).get("branch")
    if branch and (case.get("rerun") or {}).get("status") == "passed":
        # The fix branch already exists and its tests passed in CI: open the PR from it.
        result = github.open_pull_request(repo, branch, draft["title"], draft["body"])
    else:
        result = github.create_pull_request(repo, draft["title"], draft["body"], patch["file"],
                                            patch["new_content"], draft["commit_message"])
    case["published"].append({"type": "pull_request", **result})
    store.save("cases", case)
    return {"published": result, "case": _public(case)}
