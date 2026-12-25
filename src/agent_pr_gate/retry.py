"""Hand a missing test back to the agent that wrote the change, and check its answer. No model is called here."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Mapping

from .git_ops import parse_name_status, run_git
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
REQUIREMENTS = [
    "Change test files only. The source code must stay exactly as it is in source_sha.",
    "The new test must fail when the changed source files are put back to base_sha, and pass on the new code.",
    "The tests must run every line in lines_not_run_by_tests.",
    "A test must fail when a line in lines_run_but_not_checked is broken.",
    "Do not delete, skip or weaken existing tests.",
    "If the change does not alter behaviour, no such test exists. Say so and leave it to a person.",
]


def next_step(report: Mapping[str, Any], attempt: int = 1, max_attempts: int = DEFAULT_MAX_ATTEMPTS) -> Dict[str, Any]:
    """Turn a report into one action: `none`, `add_test` (a request for the agent) or `ask_human`."""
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
    other = [reason for reason in open_reasons if reason not in TEST_GAP_REASONS]
    if other or not open_reasons:
        return {**result, "why": f"a new test cannot settle: {', '.join(other) or 'unknown reason'}"}
    coverage = checks.get("changed_line_coverage") or {}
    if coverage.get("status") in UNMEASURABLE:
        return {**result, "why": "the gate cannot measure which changed lines the tests run"}
    if attempt > max_attempts:
        return {**result, "why": f"the test is still missing after {max_attempts} attempts"}
    gap = next((d for d in checks.get("decisions") or [] if d.get("topic") == "missing_test"), {})
    return {
        "action": "add_test",
        "why": gap.get("why") or "the tests do not prove the change",
        "attempt": attempt,
        "max_attempts": max_attempts,
        "base_sha": receipt["base_sha"],
        "source_sha": receipt["head_sha"],
        "open_reasons": open_reasons,
        "lines_not_run_by_tests": gap.get("lines_not_run_by_tests") or coverage.get("uncovered_by_file") or {},
        "lines_run_but_not_checked": gap.get("lines_run_but_not_checked") or {},
        "files_without_proof": gap.get("files_without_proof") or [],
        "requirements": REQUIREMENTS,
    }


def check_answer(repo: Path, request: Mapping[str, Any], base_sha: str, head_sha: str) -> Dict[str, Any]:
    """Check that an answer to an `add_test` request is for the same change and touches only tests."""
    source_sha = request.get("source_sha")
    if request.get("action") != "add_test" or not isinstance(source_sha, str) or not isinstance(request.get("base_sha"), str):
        raise ValueError("not an add_test request")
    problems: List[str] = []
    outside: List[str] = []
    if request["base_sha"] != base_sha:
        problems.append("request_base_mismatch")
    changed = parse_name_status(run_git(repo, ["diff", "--name-status", source_sha, head_sha, "--"]))
    for _status, path_a, path_b in changed:
        outside.extend(p for p in (path_a, path_b) if p and not is_test_path(p))
    if outside:
        problems.append("request_source_changed")
    return {"problems": problems, "source_sha": source_sha, "non_test_files_changed": sorted(set(outside))}
