"""Hand a missing test back to the agent that wrote the change, and check its answer. No model is called here."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Mapping

from .assertions import still_checked
from .git_ops import parse_name_status, read_blob, run_git
from .patterns import is_test_path

DEFAULT_MAX_ATTEMPTS = 3
# Findings that a better test can settle. Anything else is not the test author's to fix.
TEST_GAP_REASONS = {
    "base_revert_did_not_fail",
    "changed_line_coverage_low",
    "changed_line_mutant_not_killed",
    "missing_companion_test",
    "mutation_inconclusive",
    "mutation_not_killed",
}
UNMEASURABLE = {"measurement_failed", "timed_out", "unsupported_runner"}
CHECK_REASONS = {"assertion_weakened", "old_check_missing", "renamed_test_weaker", "test_catches_less"}
# Doubt keeps the old code and the old tests. Nobody has to wait for a person.
REFUSED_REASONS = {
    "expected_change_in_sensitive_path",
    "expected_change_not_reversible",
    "expected_change_refused",
    "expected_change_too_large",
    "revert_rehearsal_failed",
}
TESTS_ONLY = "Change test files only. The source code must stay exactly as it is in source_sha."
TEST_REQUIREMENTS = [
    "The new test must fail when the changed source files are put back to base_sha, and pass on the new code.",
    "The tests must run every line in lines_not_run_by_tests.",
    "A test must fail when a line in lines_run_but_not_checked is broken.",
    "If no honest test exists, for example because no behaviour changes, write none. Give the reason instead, and your caller asks "
    "a second model with `agent-pr-gate no-test-request`.",
]
RESTORE = "checks_to_restore: the old check still passes on the new code. Put it back exactly as it was."
REWRITE = (
    "checks_to_rewrite: the old check no longer passes. If the task does not ask for another result, the code is wrong: fix it "
    "and put the old check back. If the task asks for it, write a check that is as strict as the old one, with one exact value."
)
CATCHES_LESS = (
    "tests_that_catch_less: after the edit, these tests miss bugs in the named functions that the old version caught. Compare with "
    "the old version at base_sha and cover the same behaviour again, for example with the old input or the old check."
)
RENAMED = (
    "renamed_tests_to_fix: these tests got a new name and new code, and protect less than before. `why` says what is missing. "
    "Compare with the old test at base_sha and bring its checks back, or put the old test back under its old name."
)
SUGGESTED = "suggested_test: a second model says that this test is possible. Write it, or a better one."
NO_SKIPS = "skips_to_remove: remove these skips. A test that does not run proves nothing."
NO_WEAKENING = "Do not delete, skip or weaken existing tests."


def next_step(report: Mapping[str, Any], attempt: int = 1, max_attempts: int = DEFAULT_MAX_ATTEMPTS) -> Dict[str, Any]:
    """Turn a report into one action: `none`, `ask_agent`, `ask_referee`, `reject` or `ask_human`."""
    if attempt < 1 or max_attempts < 1:
        raise ValueError("attempt and max_attempts must be at least 1")
    if report.get("approved") is True:
        return {"action": "none", "why": "the PR is approved"}
    checks = report.get("checks") or {}
    receipt = checks.get("receipt") or {}
    open_reasons = [*(report.get("reasons") or []), *(report.get("review_reasons") or [])]
    result: Dict[str, Any] = {"action": "ask_human", "open_reasons": open_reasons}
    if not receipt.get("base_sha") or not receipt.get("head_sha"):
        raise ValueError("the report has no base and head commit")
    if "secret_access" in open_reasons:
        why = "the PR takes credentials and sends or prints them. It leaves the automatic path: no second attempt, only a person can take it up"
        return {**result, "action": "reject", "why": why}
    refused = [reason for reason in open_reasons if reason in REFUSED_REASONS]
    if refused:
        return {**result, "action": "reject", "why": f"the old code and tests stay: {', '.join(refused)}"}
    known = TEST_GAP_REASONS | CHECK_REASONS | {"expected_change_unconfirmed"}
    diff = checks.get("diff_analysis") or {}
    skips = list(diff.get("skip_hits") or [])
    if skips and diff.get("removed_asserts", 0) <= diff.get("added_asserts", 0):
        known = known | {"assert_relaxed", "skipped_test_increased"}  # the agent can simply take the skip out
    other = [reason for reason in open_reasons if reason not in known]
    if other or not open_reasons:
        return {**result, "why": f"a new test cannot settle: {', '.join(other) or 'unknown reason'}"}
    if open_reasons == ["expected_change_unconfirmed"]:
        return {**result, "action": "ask_referee", "why": "an existing test now expects another result"}
    coverage = checks.get("changed_line_coverage") or {}
    earlier = checks.get("answer_to_request") or {}  # what an earlier request asked for stays asked
    needs_failing_test = any(reason in TEST_GAP_REASONS for reason in open_reasons) or bool(earlier.get("needs_failing_test"))
    if needs_failing_test and coverage.get("status") in UNMEASURABLE:
        return {**result, "why": "the gate cannot measure which changed lines the tests run"}
    no_test = checks.get("no_test") or {}
    if no_test.get("outcome") == "needs_person":
        return {**result, "why": f"nobody could confirm that no honest test exists: {no_test['why']}"}
    if attempt > max_attempts:
        return {**result, "action": "reject", "why": f"not solved after {max_attempts} attempts, so the old code and tests stay"}
    gap = next((d for d in checks.get("decisions") or [] if d.get("topic") == "missing_test"), {})
    weakened = checks.get("weakened_assertions") or []
    fields = ("path", "test", "before", "after", "base_test")
    restore = [{k: w[k] for k in fields if k in w} for w in weakened if w.get("old_check_on_new_code") == "passes"]
    rewrite = [{k: w[k] for k in fields if k in w} for w in weakened if w.get("old_check_on_new_code") != "passes"]
    restore += [
        {k: item[k] for k in fields if k in item}
        for item in checks.get("changed_expectations") or []
        if item["protection_lost"] and item.get("open") is False
    ]
    if "old_check_missing" in open_reasons:
        rewrite += [
            {k: item[k] for k in fields if k in item}
            for item in checks.get("changed_expectations") or []
            if item.get("open")
            and (item["kind"] != "expected_value" or not item["exact"] or len(item["new_expected"]) != 1)
        ]
    asked = {(item["path"], item["test"], item["before"]) for item in [*restore, *rewrite]}
    for target, key in ((restore, "checks_to_restore"), (rewrite, "checks_to_rewrite")):
        target += [i for i in earlier.get(key) or [] if (i["path"], i["test"], i["before"]) not in asked]
    # Only the functions are named. The bugs themselves stay in the private report, so the agent cannot write a test for just those.
    lost = [
        {"path": item["path"], "functions": item["functions_checked_less"]}
        for item in checks.get("test_strength") or []
        if item["lost_count"]
    ]
    renamed = [
        {k: item[k] for k in ("path", "before", "after", "why")}
        for item in checks.get("rewritten_tests") or []
        if item["status"] == "failed"
    ]
    requirements = [
        *([] if rewrite else [TESTS_ONLY]),
        *(TEST_REQUIREMENTS if needs_failing_test else []),
        *([RESTORE] if restore else []),
        *([REWRITE] if rewrite else []),
        *([CATCHES_LESS] if lost else []),
        *([RENAMED] if renamed else []),
        *([SUGGESTED] if no_test.get("suggested_test") else []),
        *([NO_SKIPS] if skips else []),
        NO_WEAKENING,
    ]
    return {
        "action": "ask_agent",
        "why": gap.get("why") if needs_failing_test and gap.get("why") else "the tests do not prove the change",
        "attempt": attempt,
        "max_attempts": max_attempts,
        "base_sha": receipt["base_sha"],
        "source_sha": receipt["head_sha"],
        "open_reasons": open_reasons,
        "needs_failing_test": needs_failing_test,
        "lines_not_run_by_tests": gap.get("lines_not_run_by_tests") or coverage.get("uncovered_by_file") or {},
        "lines_run_but_not_checked": gap.get("lines_run_but_not_checked") or {},
        "files_without_proof": gap.get("files_without_proof") or [],
        "checks_to_restore": restore,
        "checks_to_rewrite": rewrite,
        "tests_that_catch_less": lost,
        "renamed_tests_to_fix": renamed,
        "suggested_test": no_test.get("suggested_test"),
        "skips_to_remove": skips,
        "requirements": requirements,
    }


def check_answer(repo: Path, request: Mapping[str, Any], base_sha: str, head_sha: str) -> Dict[str, Any]:
    """Check that an answer to an `ask_agent` request is for the same change and does what was asked."""
    source_sha = request.get("source_sha")
    if request.get("action") != "ask_agent" or not isinstance(source_sha, str) or not isinstance(request.get("base_sha"), str):
        raise ValueError("not an ask_agent request")
    problems: List[str] = []
    outside: List[str] = []
    if request["base_sha"] != base_sha:
        problems.append("request_base_mismatch")
    changed = parse_name_status(run_git(repo, ["diff", "--name-status", "-z", source_sha, head_sha, "--"]))
    for _status, path_a, path_b in changed:
        outside.extend(p for p in (path_a, path_b) if p and not is_test_path(p))
    if outside and not request.get("checks_to_rewrite"):  # there the code itself may be the mistake
        problems.append("request_source_changed")
    missing = [
        item
        for item in [*(request.get("checks_to_restore") or []), *(request.get("checks_to_rewrite") or [])]
        if not any(
            still_checked(read_blob(repo, head_sha, item["path"]), test, item["before"])
            for test in {item["test"], item.get("base_test", item["test"])}  # the answer may use the old name again
        )
    ]
    if missing:
        problems.append("old_check_missing")
    return {
        "problems": problems,
        "checks_missing": missing,
        "checks_to_restore": request.get("checks_to_restore") or [],
        "checks_to_rewrite": request.get("checks_to_rewrite") or [],
        "needs_failing_test": bool(request.get("needs_failing_test", True)),
        "source_sha": source_sha,
        "non_test_files_changed": sorted(set(outside)),
    }
