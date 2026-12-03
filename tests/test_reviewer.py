"""Patch review: deterministic checks, the second LLM opinion, and the gate in service."""
import pytest

from core import config, reviewer, service, store
from core.errors import AppError, LLMError
from tests.conftest import PYTEST_FAIL, cls, fake_llm

OLD = "    return s * (1 - d) * (1 - d)"
PATCH_REPLY = f"<<<OLD\n{OLD}\n|||\n    return s * (1 - d)\n>>>NEW"
TEST_ID = "tests/test_a.py::test_boom"
APPROVE = {"verdict": "approve", "reasons": ["fixes the double discount"]}
REJECT = {"verdict": "reject", "reasons": ["hides the symptom"]}


def _patched(monkeypatch, project, review_reply=None):
    """A case with a generated patch and NO review yet (generate_patch runs rules-only, as in conftest);
    the fake LLM then answers the explicit review_patch call."""
    fake_llm(monkeypatch, [cls(), PATCH_REPLY, review_reply or APPROVE])
    run = service.submit_log("shop", PYTEST_FAIL, "ci.log")
    case = service.analyse_failure(run["id"], TEST_ID)
    service.generate_patch(case["id"])
    store.update("cases", case["id"], lambda c: c.update(review=None))
    return case["id"]


def _patch(file="shop/pricing.py", old="x = 1", new="x = 2", diff=None):
    diff = diff if diff is not None else f"--- a/{file}\n+++ b/{file}\n-{old}\n+{new}\n"
    return {"file": file, "diff": diff, "blocks": [[old, new]], "warnings": []}


# â”€â”€ reviewer.check â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

def test_check_passes_a_small_real_fix(isolated):
    blocking, warnings = reviewer.check(isolated, _patch(), cls())
    assert blocking == [] and warnings == []


def test_check_rejects_target_outside_repo_or_missing(isolated):
    blocking, _ = reviewer.check(isolated, _patch(file="../escape.py"), cls())
    assert any("outside" in b for b in blocking)
    blocking, _ = reviewer.check(isolated, _patch(file="shop/nope.py"), cls())
    assert any("not found" in b for b in blocking)


def test_check_rejects_skipped_test_and_removed_assertion(isolated):
    skipped = reviewer.check(isolated, _patch(old="def test_a():", new="@pytest.mark.skip\ndef test_a():"), cls())[0]
    assert any("disables or skips" in b for b in skipped)
    removed = reviewer.check(isolated, _patch(old="assert x == 1", new="pass"), cls())[0]
    assert any("removes an assertion" in b for b in removed)


def test_check_keeps_patcher_warnings(isolated):
    patch = _patch(old="assert x == 1", new="assert x == 2")
    patch["warnings"] = ["already there"]
    _, warnings = reviewer.check(isolated, patch, cls())
    assert warnings[0] == "already there" and len(warnings) == 2          # + the expected-value warning


def test_check_rejects_oversized_diff(isolated, monkeypatch):
    monkeypatch.setattr(config, "MAX_REVIEW_CHANGED_LINES", 1)
    blocking, _ = reviewer.check(isolated, _patch(), cls())
    assert any("changes 2 lines" in b for b in blocking)
    assert reviewer.changed_lines("--- a\n+++ b\n context\n-x\n+y\n") == 2


def test_check_rejects_bare_timeout_bump_unless_cause_known(isolated):
    patch = _patch(old="timeout = 30", new="timeout = 60")
    assert any("timeout" in b for b in reviewer.check(isolated, patch, cls(waiting_on=""))[0])
    assert reviewer.check(isolated, patch, cls(waiting_on="the db to finish migrating"))[0] == []


# â”€â”€ reviewer.llm_review â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

def test_llm_review_parses_verdict(monkeypatch):
    calls = fake_llm(monkeypatch, [REJECT])
    out = reviewer.llm_review(cls(), _patch(), ["careful"])
    assert out["verdict"] == "reject" and out["reasons"] == ["hides the symptom"] and out["checked_by"] == "rules+llm"
    assert out["tokens"] == 2 and "careful" in calls[0][1]["content"]
    assert "Automatic warnings" not in fake_and_prompt(monkeypatch, [APPROVE])


def fake_and_prompt(monkeypatch, replies):
    calls = fake_llm(monkeypatch, replies)
    reviewer.llm_review(cls(), _patch(), [])
    return calls[0][1]["content"]


@pytest.mark.parametrize("reply", ["not json at all", {"verdict": "maybe"}, {"reasons": []}])
def test_llm_review_unusable_reply_raises(monkeypatch, reply):
    fake_llm(monkeypatch, [reply])
    with pytest.raises(LLMError):
        reviewer.llm_review(cls(), _patch(), [])


# â”€â”€ service.review_patch â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

def test_review_patch_approves_and_stores_verdict(project, monkeypatch):
    cid = _patched(monkeypatch, project)
    out = service.review_patch(cid)
    assert out["review"]["verdict"] == "approve" and out["review"]["checked_by"] == "rules+llm"
    assert out["review"]["patch_hash"] and service.get_case(cid)["review"]["verdict"] == "approve"


def test_review_patch_rule_rejection_skips_the_llm(project, monkeypatch):
    cid = _patched(monkeypatch, project)
    monkeypatch.setattr(reviewer, "check", lambda *a: (["bad change"], ["w"]))
    monkeypatch.setattr(reviewer, "llm_review", lambda *a: pytest.fail("LLM must not be called"))
    review = service.review_patch(cid)["review"]
    assert review["verdict"] == "reject" and review["reasons"] == ["bad change"] and review["checked_by"] == "rules"


def test_review_patch_needs_a_patch_and_a_repo(project, monkeypatch):
    fake_llm(monkeypatch, [cls()])
    run = service.submit_log("shop", PYTEST_FAIL, "ci.log")
    case = service.analyse_failure(run["id"], TEST_ID)
    with pytest.raises(AppError, match="Generate a patch"):
        service.review_patch(case["id"])
    cid = _patched(monkeypatch, project)
    monkeypatch.setattr(service, "_root", lambda case: None)
    with pytest.raises(AppError, match="needs the project repository"):
        service.review_patch(cid)


def test_review_of_kb_replayed_patch_needs_no_llm(project, monkeypatch):
    cid = _patched(monkeypatch, project)
    store.update("cases", cid, lambda c: c["patch"].update(from_kb=True))
    monkeypatch.setattr(reviewer, "llm_review", lambda *a: pytest.fail("LLM must not be called"))
    review = service.review_patch(cid)["review"]
    assert review["verdict"] == "approve" and review["checked_by"] == "kb"


def test_review_is_dropped_when_the_patch_changes_mid_review(project, monkeypatch):
    cid = _patched(monkeypatch, project)

    def swap_patch_then_approve(*args):
        store.update("cases", cid, lambda c: c["patch"].update(diff="--- a\n+++ b\n-other\n+change\n"))
        return {"verdict": "approve", "reasons": [], "warnings": [], "checked_by": "rules+llm", "tokens": 0}

    monkeypatch.setattr(reviewer, "llm_review", swap_patch_then_approve)
    with pytest.raises(AppError, match="changed while it was being reviewed"):
        service.review_patch(cid)
    assert service.get_case(cid)["review"] is None            # nothing was stored for the swapped patch


# â”€â”€ the gate (REQUIRE_PATCH_REVIEW) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

def test_gate_is_off_by_default(project, monkeypatch):
    cid = _patched(monkeypatch, project)
    service.draft_pr(cid)
    assert service.create_pr(cid, True)["published"]["dry_run"] is True


def test_gate_blocks_until_approved_review(project, monkeypatch):
    monkeypatch.setattr(config, "REQUIRE_PATCH_REVIEW", True)
    cid = _patched(monkeypatch, project)
    service.draft_pr(cid)
    with pytest.raises(AppError, match="Review the patch"):
        service.create_pr(cid, True)
    with pytest.raises(AppError, match="Review the patch"):
        service.start_ci_rerun(cid, True)
    service.review_patch(cid)
    assert service.create_pr(cid, True)["published"]["dry_run"] is True


def test_gate_blocks_a_rejected_patch(project, monkeypatch):
    monkeypatch.setattr(config, "REQUIRE_PATCH_REVIEW", True)
    cid = _patched(monkeypatch, project, REJECT)
    service.review_patch(cid)
    service.draft_pr(cid)
    with pytest.raises(AppError, match="rejected this patch.*hides the symptom"):
        service.create_pr(cid, True)


def test_regenerating_the_patch_replaces_the_review(project, monkeypatch):
    monkeypatch.setattr(config, "REQUIRE_PATCH_REVIEW", True)
    cid = _patched(monkeypatch, project)
    first = service.review_patch(cid)["review"]
    fake_llm(monkeypatch, [f"<<<OLD\n{OLD}\n|||\n    return s * (1 - d)  # fixed\n>>>NEW"])
    review = service.generate_patch(cid)["review"]
    assert review["patch_hash"] != first["patch_hash"] and review["checked_by"] == "rules"   # a fresh review of the new diff


def test_gate_lets_a_kb_replay_through(project, monkeypatch):
    monkeypatch.setattr(config, "REQUIRE_PATCH_REVIEW", True)
    cid = _patched(monkeypatch, project)
    store.update("cases", cid, lambda c: c["patch"].update(from_kb=True))
    service.draft_pr(cid)
    assert service.create_pr(cid, True)["published"]["dry_run"] is True


# â”€â”€ automatic review inside generate_patch (what the UI shows) â”€â”€â”€â”€â”€â”€â”€

def _case_for_patch(monkeypatch, replies):
    fake_llm(monkeypatch, replies)
    run = service.submit_log("shop", PYTEST_FAIL, "ci.log")
    return service.analyse_failure(run["id"], TEST_ID)["id"]


def test_generate_patch_reviews_automatically_with_reasons(project, monkeypatch):
    monkeypatch.setattr(config, "PATCH_REVIEW_LLM", True)
    cid = _case_for_patch(monkeypatch, [cls(), PATCH_REPLY, APPROVE])
    review = service.generate_patch(cid)["review"]
    assert review["verdict"] == "approve" and review["checked_by"] == "rules+llm"
    assert review["reasons"] == ["fixes the double discount"]
    assert any("inside the project repository" in c for c in review["checks"])
    assert service.get_case(cid)["patch_error"] is None


def test_generate_patch_rules_only_when_llm_review_is_off(project, monkeypatch):
    cid = _case_for_patch(monkeypatch, [cls(), PATCH_REPLY])
    review = service.generate_patch(cid)["review"]
    assert review["verdict"] == "approve" and review["checked_by"] == "rules" and review["tokens"] == 0
    assert "PATCH_REVIEW_LLM=false" in review["reasons"][0] and review["checks"]


def test_generate_patch_keeps_a_rejected_patch_with_the_reasons(project, monkeypatch):
    monkeypatch.setattr(config, "MAX_REVIEW_CHANGED_LINES", 1)
    cid = _case_for_patch(monkeypatch, [cls(), PATCH_REPLY])
    case = service.generate_patch(cid)
    assert case["patch"]["diff"] and case["review"]["verdict"] == "reject"
    assert "changes 2 lines" in case["review"]["reasons"][0]


def test_generate_patch_reviewer_outage_does_not_block_the_patch(project, monkeypatch):
    monkeypatch.setattr(config, "PATCH_REVIEW_LLM", True)
    cid = _case_for_patch(monkeypatch, [cls(), PATCH_REPLY, "not json"])
    case = service.generate_patch(cid)
    assert case["patch"]["diff"] and case["review"]["verdict"] == "unavailable"
    assert "could not run" in case["review"]["reasons"][0]
    monkeypatch.setattr(config, "REQUIRE_PATCH_REVIEW", True)
    service.draft_pr(cid)
    with pytest.raises(AppError, match="could not complete"):
        service.create_pr(cid, True)
    fake_llm(monkeypatch, [APPROVE])
    assert service.review_patch(cid)["review"]["verdict"] == "approve"       # the tool re-runs the full review
    assert service.create_pr(cid, True)["published"]["dry_run"] is True


def test_refused_patch_stores_why_and_a_new_patch_clears_it(project, monkeypatch):
    cid = _case_for_patch(monkeypatch, [cls(), "I cannot fix this."])
    with pytest.raises(AppError, match="usable change"):
        service.generate_patch(cid)
    case = service.get_case(cid)
    assert case.get("patch") is None and "usable change" in case["patch_error"]["reason"]
    fake_llm(monkeypatch, [PATCH_REPLY])
    case = service.generate_patch(cid)
    assert case["patch_error"] is None and case["review"]["verdict"] == "approve"


def test_a_new_diagnosis_clears_the_review_and_the_refusal(project, monkeypatch):
    cid = _case_for_patch(monkeypatch, [cls(), PATCH_REPLY, cls(missing_info=[], confidence=0.9)])
    service.generate_patch(cid)
    store.update("cases", cid, lambda c: c.update(patch_error={"reason": "old", "at": ""}))
    service.provide_info(cid, "q", "more output")
    case = service.get_case(cid)
    assert case.get("patch") is None and case["review"] is None and case["patch_error"] is None


def test_failed_rerun_clears_the_review(project, monkeypatch):
    from tests.conftest import PYTEST_FAIL as still_failing
    cid = _case_for_patch(monkeypatch, [cls(), PATCH_REPLY, cls()])
    service.generate_patch(cid)
    case = service.submit_rerun(cid, still_failing)
    assert case.get("patch") is None and case["review"] is None


def test_kb_replayed_patch_comes_with_an_approved_review(project, monkeypatch):
    cid = _case_for_patch(monkeypatch, [cls(), PATCH_REPLY])
    service.generate_patch(cid)
    service.submit_rerun(cid, "tests/test_a.py::test_ok PASSED\ntests/test_a.py::test_boom PASSED\n")   # verified in the KB
    (project_root := service._root(service.get_case(cid))) and None
    (project_root / "shop" / "pricing.py").write_text(
        "def compute_total(cart, d=0):\n    s = 1\n    return s * (1 - d) * (1 - d)\n", encoding="utf-8")    # bug is back
    fake_llm(monkeypatch, [cls()])
    run = service.submit_log("shop", PYTEST_FAIL, "again.log")
    case = service.analyse_failure(run["id"], TEST_ID)
    assert case["patch"]["from_kb"] is True
    assert case["review"]["verdict"] == "approve" and case["review"]["checked_by"] == "kb"


def test_capabilities_expose_whether_a_review_is_required(project, monkeypatch):
    cid = _case_for_patch(monkeypatch, [cls()])
    assert service.get_case(cid)["capabilities"]["review_required"] is False
    monkeypatch.setattr(config, "REQUIRE_PATCH_REVIEW", True)
    assert service.get_case(cid)["capabilities"]["review_required"] is True

