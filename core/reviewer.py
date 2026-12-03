"""Independent review of a generated patch, before it is run in CI or published.

Two stages. `check()` is deterministic and can only reject (patch target outside the repo, a skipped
test or removed assertion, an oversized diff, a bare timeout bump). `llm_review()` is a second, separately
prompted LLM call that judges whether the change fixes the diagnosed cause or only hides the symptom.
The verdict is advisory for the human but is enforced by `service` (see REQUIRE_PATCH_REVIEW).
"""
import re
from pathlib import Path

from core import config, llm, patcher
from core.classifier import _extract_json
from core.errors import LLMError, PatchError

_NUM_RE = re.compile(r"\d+(?:\.\d+)?")
_WAIT_RE = re.compile(r"timeout|sleep|wait|delay|retr(?:y|ies)", re.IGNORECASE)
_SYSTEM = ("You are a strict code reviewer. You did not write this patch. Judge only from the evidence given. "
           "Reply with ONLY a JSON object: {\"verdict\": \"approve\" | \"reject\", \"reasons\": [short strings]}.")


def changed_lines(diff: str) -> int:
    return sum(1 for line in diff.splitlines()
               if line.startswith(("+", "-")) and not line.startswith(("+++", "---")))


def passed_checks(patch: dict) -> list[str]:
    """Plain-language list of the rule checks a patch passed (call only when check() found nothing blocking)."""
    return ["The target file is inside the project repository.",
            "No test is skipped or disabled and no assertion is removed.",
            f"The diff changes {changed_lines(patch['diff'])} lines (limit {config.MAX_REVIEW_CHANGED_LINES}).",
            "It is not a bare timeout or wait change."]


def check(root: Path, patch: dict, classification: dict) -> tuple[list[str], list[str]]:
    """Return (blocking, warnings). Any blocking reason means the patch is rejected without an LLM call."""
    blocking: list[str] = []
    warnings = list(patch.get("warnings", []))
    try:
        patcher.resolve_target(root, patch["file"])
    except PatchError as exc:
        blocking.append(str(exc))
    blocks = [(old, new) for old, new in patch.get("blocks", [])]
    hard, soft = patcher.review(blocks)
    blocking += [f"Patch {reason}." for reason in hard]
    warnings += [w for w in soft if w not in warnings]
    size = changed_lines(patch["diff"])
    if size > config.MAX_REVIEW_CHANGED_LINES:
        blocking.append(f"The diff changes {size} lines (limit {config.MAX_REVIEW_CHANGED_LINES}); "
                        "a fix for one failing test should be smaller.")
    if not str(classification.get("waiting_on") or "").strip():
        for old, new in blocks:
            if old != new and _WAIT_RE.search(new) and _NUM_RE.sub("#", old) == _NUM_RE.sub("#", new):
                blocking.append("It only changes a timeout/wait number and no cause was identified; "
                                "a timeout is a symptom, not a diagnosis.")
                break
    return blocking, warnings


def llm_review(classification: dict, patch: dict, warnings: list[str]) -> dict:
    """Second-opinion LLM review. An unusable reply raises LLMError so the gate stays closed."""
    prompt = (
        f"Diagnosis\nCategory: {classification.get('category', '')}\n"
        f"Root cause: {classification.get('root_cause', '')}\n"
        f"Intended fix: {classification.get('fix_suggestion', '')}\n\n"
        f"Patch for {patch['file']}\n```diff\n{patch['diff'][:6000]}\n```\n\n"
        + (f"Automatic warnings: {'; '.join(warnings)}\n\n" if warnings else "")
        + "Reject when the change does not address the root cause above, only hides the symptom (swallowed "
          "errors, bumped timeouts, edited expected values), weakens or removes a test, or touches unrelated "
          "code. Otherwise approve. Give 1-4 short reasons.")
    result = llm.chat([{"role": "system", "content": _SYSTEM}, {"role": "user", "content": prompt}],
                      max_tokens=800, temperature=0.1)
    try:
        data = _extract_json(result["content"])
    except ValueError as exc:
        raise LLMError(f"The reviewer did not return valid JSON: {exc}") from exc
    verdict = str(data.get("verdict", "")).strip().lower()
    if verdict not in ("approve", "reject"):
        raise LLMError("The reviewer did not return an approve/reject verdict.")
    reasons = [str(r) for r in (data.get("reasons") or [])][:4]
    return {"verdict": verdict, "reasons": reasons, "warnings": warnings, "checked_by": "rules+llm",
            "tokens": result["prompt_tokens"] + result["completion_tokens"]}
