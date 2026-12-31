from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .auto_log import (
    COOLDOWN_HOURS,
    MAX_REVERTS,
    REVERT_WINDOW_HOURS,
    create_log,
    may_merge,
    read_log,
    record_merge,
    record_revert,
    reopen,
    revert_check,
)
from .data_age import MAX_DATA_AGE_S
from .expected_change import MAX_SOURCE_LINES, load_task_text, referee_request
from .false_alarms import record_rejection, set_verdict, summarize
from .git_ops import clone_isolated_repo, force_rmtree
from .gate import build_secret_scrubbed_env, VALID_MODES, ValidationResult, snapshot_harness_hashes, validate_pr
from .no_test import no_test_request
from .receipt import load_trusted_locked_hashes, locked_hashes_digest, resolve_commit, verify_report
from .retry import DEFAULT_MAX_ATTEMPTS, next_step
from .signature import read_key, sign, signature_problem
from .test_labels import MEANING
from .version import __version__

MAX_NAMES_SHOWN = 10
MAX_REASON_SHOWN = 300


def _diff_lines(sign: str, code: str) -> List[str]:
    """Render code from the PR inside a fenced block that the code itself cannot close."""
    return [f"  {sign} {line}" for line in code[:300].splitlines()]


def _line_list(by_file: Dict[str, List[int]]) -> str:
    return "; ".join(f"{path}: {', '.join(map(str, lines))}" for path, lines in by_file.items())


def _render_decisions(decisions: Sequence[Dict[str, Any]]) -> List[str]:
    """Render why a large diff or a missing test was accepted, rejected or sent to a person."""
    lines: List[str] = []
    for item in decisions:
        title = "Large diff" if item["topic"] == "diff_size" else "No new test"
        lines += ["", f"### {title}: {item['outcome'].replace('_', ' ')}", "", item["why"][0].upper() + item["why"][1:] + "."]
        if item["topic"] == "diff_size":
            lines += ["", "| File | Changed lines | Moved | Kind |", "| --- | --- | --- | --- |"]
            for entry in item["files"][:20]:
                path = entry["path"].replace("|", "\\|")
                lines.append(f"| `{path}` | {entry['lines']} | {entry.get('moved_lines', 0)} | {entry['kind'].replace('_', ' ')} |")
            if len(item["files"]) > 20:
                lines += ["", f"{len(item['files']) - 20} smaller files are listed in the JSON report."]
            continue
        lines.append("")
        if item["lines_not_run_by_tests"]:
            lines.append(f"- Lines no test runs: `{_line_list(item['lines_not_run_by_tests'])}`")
        if item["lines_run_but_not_checked"]:
            lines.append(f"- Lines that can break without a test failing: `{_line_list(item['lines_run_but_not_checked'])}`")
        if item["files_without_proof"]:
            lines.append(f"- Files where the gate could not test a deliberate break: `{', '.join(item['files_without_proof'])}`")
    return lines


STRENGTH_STATUS = {
    "unsupported_runner": "not compared, the test command does not start with `python -m`",
    "old_test_fails_on_new_code": "not compared, the old test fails on the new code",
    "no_target_function_found": "not compared, no project function called by the test was found",
    "nothing_to_break": "not compared, the called functions have no line the gate can break",
    "new_test_file_fails_alone": "not compared, the new test file fails when it runs alone",
    "out_of_time": "compared until the time ran out",
}


def _render_strength(files: Sequence[Dict[str, Any]]) -> List[str]:
    """Render whether edited tests still catch what the old versions caught."""
    lines: List[str] = ["", "### Edited tests: old and new version against the same bugs", ""] if files else []
    for item in files:
        count = f"{item['caught_by_old']} of {item['mutants_tested']} deliberate bugs caught by the old test, {item['lost_count']} of them by no test now"
        status = STRENGTH_STATUS.get(item["status"])
        parts = [part for part in (status, count if item["mutants_tested"] else None) if part]
        lines.append(f"- `{item['path']}`: {'; '.join(parts)}")
        if item["lost_count"]:
            lines.append(f"  - Checked less than before: `{', '.join(item['functions_checked_less'])}`")
    return lines


def _expectation_text(item: Dict[str, Any]) -> str:
    if item["kind"] == "expected_value":
        return f"expected {', '.join(item['old_expected']) or 'another value'}, now {', '.join(item['new_expected']) or 'something else'}"
    return "the old check is gone" if item["kind"] == "check_gone" else "a row of the test table is gone or changed"


def _locked_change_status(change: Dict[str, Any]) -> str:
    return "matches the lock" if change["head_matches_lock"] else "does not match the lock"


def _shown_names(names: Sequence[str]) -> str:
    shown = ", ".join("`" + name.replace("`", "'") + "`" for name in names[:MAX_NAMES_SHOWN])
    return shown + (f" and {len(names) - MAX_NAMES_SHOWN} more" if len(names) > MAX_NAMES_SHOWN else "")


def _render_removed_tests(checks: Dict[str, Any]) -> List[str]:
    """Render the tests that are gone: first those without a note, then those the author named, then notes that fit nothing."""
    removed = checks.get("removed_tests", [])
    silent = [item["test"] for item in removed if not item["declared"]]
    noted = [item for item in removed if item["declared"]]
    lines = [f"- **Gone without a note:** {_shown_names(silent)}"] if silent else []
    if noted:
        lines.append("- **Removed on purpose, says the author (nobody confirmed it):**")
        for item in noted[:MAX_NAMES_SHOWN]:
            reason = _shown_names([item["reason"][:MAX_REASON_SHOWN]]) if item["reason"] else "no reason given"
            lines.append(f"  - {_shown_names([item['test']])}: {reason}")
        if len(noted) > MAX_NAMES_SHOWN:
            lines.append(f"  - and {len(noted) - MAX_NAMES_SHOWN} more, listed in the JSON report")
    for note in checks.get("removal_notes_without_match", [])[:MAX_NAMES_SHOWN]:
        lines.append(f"- **Note without a missing test:** {_shown_names([note['name']])}, {note['problem']}")
    return lines


def render_markdown_summary(result: ValidationResult) -> str:
    """Render a concise Markdown summary suitable for GitHub Actions step summaries."""
    status = result.verdict.upper().replace("_", " ")
    lines: List[str] = [
        f"## agent-pr-gate: {status}",
        "",
        f"- **Mode:** `{result.checks.get('mode', 'unknown')}`",
        f"- **Changed files:** `{len(result.checks.get('changed_files', []))}`",
        f"- **Diff lines:** `{result.checks.get('total_diff_lines', 0)}`",
    ]
    receipt = result.checks.get("receipt")
    if isinstance(receipt, dict):
        lines.append(f"- **Gate version:** `{receipt.get('gate_version')}`")
        lines.append(f"- **Base commit:** `{receipt.get('base_sha')}`")
        lines.append(f"- **Head commit:** `{receipt.get('head_sha')}`")
    if result.reasons:
        lines.append(f"- **Rejection reasons:** {', '.join(f'`{r}`' for r in result.reasons)}")
    else:
        lines.append("- **Rejection reasons:** none")
    if result.review_reasons:
        lines.append(f"- **A person has to decide on:** {', '.join(f'`{r}`' for r in result.review_reasons)}")

    if "no_test_needed" in result.checks:
        lines.append("- **Companion test:** not needed, only docs, comments or version strings changed")

    flaky = result.checks.get("flaky_runs")
    if flaky is not None:
        lines.append(f"- **Test runs (`flaky_runs`):** `{flaky}` ({result.checks.get('failure_kind', '')})")

    newly_skipped = result.checks.get("newly_skipped_tests")
    if newly_skipped:
        lines.append(f"- **Skipped now, but not before:** {_shown_names(newly_skipped)}")
    no_longer_listed = result.checks.get("no_longer_listed_tests")
    if no_longer_listed:
        lines.append(f"- **Ran before, not in the test run any more:** {_shown_names(no_longer_listed)}")
    if result.checks.get("test_names_known") is False:
        lines.append("- **Tests that stopped running:** unknown, the test output does not name every test (`-v` in unittest or pytest does)")

    lines += _render_removed_tests(result.checks)

    base_cmp = result.checks.get("base_vs_pr_flake")
    if isinstance(base_cmp, dict):
        lines.append(
            f"- **Base vs PR comparison:** `{base_cmp.get('classification')}` "
            f"(base={base_cmp.get('base_runs')}, head={base_cmp.get('head_runs')})"
        )

    cov = result.checks.get("changed_line_coverage")
    if isinstance(cov, dict) and cov.get("measured"):
        lines.append(
            f"- **Changed-line coverage:** `{cov.get('covered_lines', 0)}/{cov.get('total_lines', 0)}` "
            f"(`{cov.get('coverage_ratio', 1.0):.1%}`)"
        )

    if "base_revert_rc" in result.checks:
        lines.append(f"- **Base-revert proof exit code:** `{result.checks['base_revert_rc']}`")
        failures = result.checks.get("base_revert_failures") or {}
        for label, names in (("Fails", failures.get("failed")), ("Does not load", failures.get("not_loaded"))):
            if names:
                lines.append(f"  - {label} without the change: {_shown_names(names)}")
        if failures.get("complete") and not failures["failed"]:
            lines.append("  - No test ran and failed without the change, so this check alone does not show what the tests verify")

    mut = result.checks.get("mutation")
    if isinstance(mut, dict):
        lines.append(
            f"- **Mutation testing:** `{mut.get('mutants_killed', 0)}/{mut.get('mutants_tested', 0)}` killed "
            f"(changed-line `{mut.get('changed_line_mutants_killed', 0)}/{mut.get('changed_line_mutants_tested', 0)}`)"
        )

    for path, names in result.checks.get("new_secrets_in_ci", {}).items():
        lines.append(f"- **New secrets in `{path}`:** {', '.join(f'`{name}`' for name in names)}")

    for item in result.checks.get("connections", []):
        lines.append(f"- **Connects to another machine:** `{item['path']}` to `{item['to']}` while the tests ran")
    for item in result.checks.get("test_labels", []):
        lines.append(f"- **New in test `{item['path']}`:** {MEANING[item['label']]} ({', '.join(f'`{use}`' for use in item['uses'])})")
    lines += [f"- **Warning:** {text}" for text in result.checks.get("warnings", [])]
    lines += _render_strength(result.checks.get("test_strength", []))

    secret_access = result.checks.get("secret_access")
    if secret_access:
        lines += ["", "### Takes credentials", "", "This PR needs a person, not a second attempt." if "changed_line_coverage" in result.checks else "None of the PR's code was run. This PR needs a person, not a second attempt.", ""]
        lines += [f"- `{item['path']}` in commit `{item['commit'][:12]}`: {item['why']}" for item in secret_access]

    no_test = result.checks.get("no_test")
    if no_test:
        lines += ["", f"### No test possible: {no_test['outcome'].replace('_', ' ')}", "", no_test["why"]]

    rewritten = result.checks.get("rewritten_tests")
    if rewritten:
        lines += ["", "### Tests with a new name and new code", ""]
        lines += [f"- `{i['path']}`: `{i['before']}` became `{i['after']}`. {i['status'].replace('_', ' ')}: {i['why']}" for i in rewritten]

    weakened = result.checks.get("weakened_assertions")
    if weakened:
        lines += ["", "### Assertions that check less than before", ""]
        for item in weakened:
            old = {"passes": "the old check still passes", "fails": "the old check fails"}.get(
                item.get("old_check_on_new_code", ""), "the old check was not run"
            )
            lines.append(f"- `{item['path']}:{item['line']}` in `{item['test']}`: {item['why']}; {old} on the new code")
            lines += ["  ```diff", *_diff_lines("-", item["before"]), *_diff_lines("+", item["after"]), "  ```"]

    expectations = result.checks.get("changed_expectations")
    if expectations:
        rulings = {r["id"]: r for r in (result.checks.get("expected_change") or {}).get("rulings", [])}
        lines += ["", "### The expected result changed", ""]
        for item in expectations:
            lines.append(f"- `{item['path']}:{item['line']}` in `{item['test']}`: {_expectation_text(item)}")
            after = _diff_lines("+", item["after"]) if item["after"] else []
            lines += ["  ```diff", *_diff_lines("-", item["before"]), *after, "  ```"]
            if item.get("old_test_on_new_code") == "passes":
                lines.append("  - The old test still passes on the new code.")
            elif item.get("old_test_on_new_code") == "not_run":
                lines.append("  - The test command never ran this test to its end, so nothing shows whether the result changed.")
            answer = rulings.get(item["id"])
            if answer and answer["problem"]:
                lines.append(f"  - Not confirmed: {answer['problem']}")
            elif answer:
                lines.append(f"  - Confirmed by `{answer['model'] or 'unnamed model'}` with this part of the task: {json.dumps(answer['quote'], ensure_ascii=False)}")
    rehearsal = (result.checks.get("expected_change") or {}).get("revert_rehearsal")
    if rehearsal:
        lines.append(f"- **Revert rehearsal:** {'passed' if rehearsal['ok'] else rehearsal['problem']}")

    lines += _render_decisions(result.checks.get("decisions", []))

    changes = result.checks.get("locked_file_changes")
    if changes:
        lines += ["", "### Locked files that changed", ""]
        for change in changes:
            lines += [
                f"- `{change['path']}` ({_locked_change_status(change)})",
                f"  - Old (base): `{change['base_sha256'] or 'missing'}`",
                f"  - New (head): `{change['head_sha256'] or 'missing'}`",
                f"  - Locked: `{change['locked_sha256']}`",
                f"  - Diff: `{change['diff_command']}`",
            ]

    return "\n".join(lines) + "\n"


def _render_text_summary(result: ValidationResult) -> str:
    status = result.verdict.upper().replace("_", " ")
    parts = [f"agent-pr-gate: {status} (mode={result.checks.get('mode', 'unknown')})"]
    if result.reasons:
        parts.append("reasons: " + ", ".join(result.reasons))
    if result.review_reasons:
        parts.append("needs review: " + ", ".join(result.review_reasons))
    for item in result.checks.get("decisions", []):
        parts.append(f"{item['topic']}: {item['outcome']}, {item['why']}")
    for item in result.checks.get("changed_expectations", []):
        parts.append(f"expected result changed: {item['path']}:{item['line']} {item['test']}, {_expectation_text(item)}")
    if "no_test" in result.checks:
        parts.append(f"no test possible: {result.checks['no_test']['outcome']}, {result.checks['no_test']['why']}")
    for item in result.checks.get("rewritten_tests", []):
        parts.append(f"renamed and edited test: {item['path']} {item['before']} -> {item['after']}, {item['status']}, {item['why']}")
    for item in result.checks.get("secret_access", []):
        parts.append(f"takes credentials: {item['path']} in commit {item['commit'][:12]}, {item['why']}")
    for path, names in result.checks.get("new_secrets_in_ci", {}).items():
        parts.append(f"new secrets in {path}: {', '.join(names)}")
    for item in result.checks.get("connections", []):
        parts.append(f"connects to another machine: {item['path']} to {item['to']}")
    for item in result.checks.get("test_labels", []):
        parts.append(f"new in test {item['path']}: {MEANING[item['label']]} ({', '.join(item['uses'])})")
    parts += [f"warning: {text}" for text in result.checks.get("warnings", [])]
    for item in result.checks.get("test_strength", []):
        parts.append(f"edited test: {item['path']} {item['status']}, {item['lost_count']} bugs no longer caught")
    if "flaky_runs" in result.checks:
        parts.append(f"flaky_runs: {result.checks['flaky_runs']}")
    for change in result.checks.get("locked_file_changes", []):
        old, new = (change[key][:12] if change[key] else "missing" for key in ("base_sha256", "head_sha256"))
        parts.append(f"locked file: {change['path']} {old} -> {new} ({_locked_change_status(change)})")
        parts.append(f"  {change['diff_command']}")
    cov = result.checks.get("changed_line_coverage")
    if isinstance(cov, dict) and cov.get("measured"):
        parts.append(
            f"changed_line_coverage: {cov.get('covered_lines', 0)}/{cov.get('total_lines', 0)} ({cov.get('coverage_ratio', 1.0):.1%})"
        )
    mut = result.checks.get("mutation")
    if isinstance(mut, dict):
        parts.append(f"mutation: {mut.get('mutants_killed', 0)}/{mut.get('mutants_tested', 0)} killed")
    return "\n".join(parts) + "\n"


def _parse_secret_patterns(raw_items: Sequence[str]) -> List[Tuple[str, str]]:
    parsed: List[Tuple[str, str]] = []
    for item in raw_items:
        if "=" not in item:
            raise ValueError(f"Invalid --extra-secret-pattern '{item}'; expected NAME=REGEX")
        name, regex = item.split("=", 1)
        name = name.strip()
        if not name or not regex:
            raise ValueError(f"Invalid --extra-secret-pattern '{item}'; expected non-empty NAME=REGEX")
        parsed.append((name, regex))
    return parsed


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="agent-pr-gate",
        description="Deterministic verification gates for AI-authored pull requests.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    subparsers = parser.add_subparsers(dest="command", required=True)

    snap = subparsers.add_parser(
        "snapshot-hashes",
        help="Snapshot SHA-256 hashes of runner config files and locked test/spec files.",
    )
    snap.add_argument("--repo", default=".", help="Path to git repository (default: .)")
    snap.add_argument("--extra", action="append", default=[], help="Extra file path to lock (repeatable)")
    snap.add_argument("--output", help="Write JSON hash map to file instead of stdout")

    val = subparsers.add_parser(
        "validate",
        help="Run deterministic PR verification gates between base and head git refs.",
    )
    val.add_argument("--repo", default=".", help="Path to git repository (default: .)")
    val.add_argument("--base", required=True, help="Base git ref or commit SHA")
    val.add_argument("--head", default="HEAD", help="Head git ref or commit SHA (default: HEAD)")
    val.add_argument(
        "--mode",
        default="scoped_bugfix",
        choices=list(VALID_MODES),
        help="PR validation mode (default: scoped_bugfix)",
    )
    val.add_argument("--test-cmd", required=True, help="Test command to run in isolated checkout")
    val.add_argument("--build-cmd", default=None, help="Optional build command to run before tests")
    val.add_argument("--smoke-cmd", default=None, help="Optional smoke command to run before tests")
    val.add_argument("--flaky-runs", type=int, default=3, help="Number of consecutive test passes required (default: 3)")
    val.add_argument(
        "--base-flake-compare-runs",
        type=int,
        default=2,
        help="Runs on base ref in same environment when PR tests fail (default: 2)",
    )
    val.add_argument(
        "--min-changed-line-coverage",
        type=float,
        default=0.7,
        help="Minimum Python changed-line coverage ratio in [0.0, 1.0] (default: 0.7)",
    )
    val.add_argument(
        "--verify-base-revert",
        action="store_true",
        help="Verify tests fail when changed source files are reverted to base",
    )
    val.add_argument(
        "--no-base-test-regression",
        action="store_true",
        help="Skip comparing test counts and skips against base ref",
    )
    val.add_argument("--no-mutation", action="store_true", help="Disable bounded mutation testing")
    val.add_argument("--mutation-target", action="append", default=[], help="Explicit mutation target file (repeatable)")
    val.add_argument("--mutation-max-mutants", type=int, default=12, help="Maximum mutants to evaluate (default: 12)")
    val.add_argument(
        "--mutation-time-budget",
        type=float,
        default=90.0,
        help="Mutation testing time budget in seconds (default: 90.0)",
    )
    val.add_argument("--locked-hashes", default=None, help="JSON file of locked path->sha256 hashes; read from the base commit when it is tracked in the repo")
    val.add_argument(
        "--allowed-source-path",
        action="append",
        default=[],
        help="Allowed source path glob (repeatable)",
    )
    val.add_argument(
        "--extra-protected-path",
        action="append",
        default=[],
        help="Additional protected path glob (repeatable)",
    )
    val.add_argument(
        "--extra-secret-pattern",
        action="append",
        default=[],
        help="Additional secret regex as NAME=REGEX (repeatable)",
    )
    val.add_argument("--block-weaker-tests", action="store_true", help="Reject an edited test that catches fewer bugs than before; always on with --task-file and --answer-to")
    val.add_argument("--block-changed-assertions", action="store_true", help="Reject changed checks in tests of other languages than Python when the PR also changes code")
    val.add_argument("--data-stamps", default=None, help="JSON object of name->time of the data the run used; old, future or unreadable times reject")
    val.add_argument("--max-data-age", type=float, default=MAX_DATA_AGE_S, help=f"Oldest allowed data in seconds (default: {MAX_DATA_AGE_S:g})")
    val.add_argument("--private-report", default=None, help="Also write which bugs were planted to this file, for the maintainer only; outside the repository")
    val.add_argument("--previous-private-report", default=None, help="Private report of the attempt before; the bugs it lists are tried again")
    val.add_argument("--mutation-seed", default=None, help="Repeat the choice of a private report (default: random; a known seed lets the author predict the bugs)")
    val.add_argument("--answer-to", default=None, help="Request JSON from next-step that this head answers; keep it where the PR author cannot write")
    val.add_argument("--task-file", default=None, help="Text of the task. With it, a changed expected value needs a ruling instead of a note in the report")
    val.add_argument("--ruling", default=None, help="Answer of the referee to referee-request, as JSON")
    val.add_argument("--no-test-ruling", default=None, help="Answer of the second model to no-test-request, as JSON")
    val.add_argument("--author-model", default=None, help="Model that wrote the PR; a ruling by the same model is refused")
    val.add_argument(
        "--sensitive-path",
        action="append",
        default=None,
        help="Path glob where an expected value may not change without a person (repeatable, replaces the built-in word list)",
    )
    val.add_argument(
        "--max-expected-change-lines",
        type=int,
        default=MAX_SOURCE_LINES,
        help=f"Most changed source lines in a PR that changes an expected value (default: {MAX_SOURCE_LINES})",
    )
    val.add_argument("--max-diff-lines", type=int, default=None, help="Override mode diff line budget")
    val.add_argument("--test-timeout", type=int, default=120, help="Per-command timeout in seconds (default: 120)")
    val.add_argument("--json-out", default=None, help="Write full JSON result to file")
    val.add_argument("--markdown-out", default=None, help="Write Markdown summary to file")
    val.add_argument(
        "--format",
        choices=["text", "json", "markdown"],
        default="text",
        help="Stdout output format (default: text)",
    )

    ver = subparsers.add_parser(
        "verify-report",
        help="Check that a saved JSON report was produced for exactly this base and head commit.",
    )
    ver.add_argument("--report", required=True, help="JSON report written by validate --json-out")
    ver.add_argument("--repo", default=".", help="Path to git repository (default: .)")
    ver.add_argument("--base", required=True, help="Base git ref or commit SHA the report must match")
    ver.add_argument("--head", default="HEAD", help="Head git ref or commit SHA the report must match (default: HEAD)")
    ver.add_argument("--locked-hashes", default=None, help="Also require the report to have used this lock file")
    ver.add_argument("--key-file", default=None, help="Also require a valid signature by this key, see sign-report")
    ver.add_argument("--signature", default=None, help="Signature file (default: the report path plus .sig)")

    sig = subparsers.add_parser("sign-report", help="Sign a saved report, so that verify-report --key-file finds later changes.")
    sig.add_argument("--report", required=True, help="JSON report written by validate --json-out")
    sig.add_argument("--repo", default=".", help="Path to git repository; the key must be outside of it (default: .)")
    sig.add_argument("--key-file", required=True, help="File with a secret of at least 32 bytes that the code of the PR cannot read")
    sig.add_argument("--signature", default=None, help="Where to write the signature (default: the report path plus .sig)")

    nxt = subparsers.add_parser(
        "next-step",
        help="Turn a report into the next action: none, ask_agent, ask_referee, reject or ask_human.",
    )
    nxt.add_argument("--report", required=True, help="JSON report written by validate --json-out")
    nxt.add_argument("--attempt", type=int, default=1, help="Which request this would be, counted by the caller (default: 1)")
    nxt.add_argument("--max-attempts", type=int, default=DEFAULT_MAX_ATTEMPTS, help="Requests before the PR is rejected (default: 3)")
    nxt.add_argument("--output", default=None, help="Write the JSON to a file instead of stdout")

    ref = subparsers.add_parser("referee-request", help="Write the question for a second agent that has not seen the new code or test.")
    ref.add_argument("--repo", default=".", help="Path to git repository (default: .)")
    ref.add_argument("--report", required=True, help="JSON report written by validate --json-out")
    ref.add_argument("--task-file", required=True, help="Text of the task, the same file as for validate")
    ref.add_argument("--output", default=None, help="Write the JSON to a file instead of stdout")

    none = subparsers.add_parser("no-test-request", help="Ask a second model whether the author is right that no honest test exists.")
    none.add_argument("--repo", default=".", help="Path to git repository (default: .)")
    none.add_argument("--report", required=True, help="JSON report written by validate --json-out")
    none.add_argument("--task-file", required=True, help="Text of the task, the same file as for validate")
    none.add_argument("--reason-file", required=True, help="Text file with the reason that the author gave")
    none.add_argument("--output", default=None, help="Write the JSON to a file instead of stdout")

    log = subparsers.add_parser(
        "auto-log", help="Keep automatic changes of an expected result easy to revert: cooldown per file and a switch."
    )
    log.add_argument("action", choices=["init", "check", "merged", "reverted", "reopen"])
    log.add_argument("--log", required=True, help="JSON log, kept where agents cannot write")
    log.add_argument("--report", default=None, help="Approved JSON report (check and merged)")
    log.add_argument("--commit", default=None, help="Commit on the main branch that merged the PR (merged and reverted)")
    log.add_argument("--cooldown-hours", type=float, default=COOLDOWN_HOURS, help=f"default: {COOLDOWN_HOURS:g}")
    log.add_argument("--max-reverts", type=int, default=MAX_REVERTS, help=f"Reverts that close the automatic path (default: {MAX_REVERTS})")
    log.add_argument("--window-hours", type=float, default=REVERT_WINDOW_HOURS, help=f"Time in which they count (default: {REVERT_WINDOW_HOURS:g})")

    alarms = subparsers.add_parser("false-alarms", help="Count how often a rejection was wrong, for each reason.")
    alarms.add_argument("action", choices=["record", "wrong", "right", "summary"], help="wrong and right are the verdict of a person")
    alarms.add_argument("--log", required=True, help="JSON Lines log, kept where agents cannot write")
    alarms.add_argument("--item", default=None, help="Name of the PR, for example repo#12 (all but summary)")
    alarms.add_argument("--report", default=None, help="JSON report written by validate --json-out (record)")

    rev = subparsers.add_parser("revert-check", help="Revert a merged commit on the current branch in a copy and run the tests.")
    rev.add_argument("--repo", default=".", help="Path to git repository (default: .)")
    rev.add_argument("--commit", required=True, help="Merged commit to revert")
    rev.add_argument("--onto", default="HEAD", help="Current state of the branch (default: HEAD)")
    rev.add_argument("--test-cmd", required=True, help="Test command to run after the revert")
    rev.add_argument("--test-timeout", type=int, default=120, help="Timeout in seconds (default: 120)")

    return parser


def _read_answer(path: str) -> Dict[str, Any]:
    """Read the answer of a model. An empty one, an error message or cut JSON counts as no answer, never as a yes."""
    try:
        answer = json.loads(Path(path).read_text(encoding="utf-8", errors="replace"))
    except ValueError:
        return {}
    return answer if isinstance(answer, dict) else {}


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entrypoint returning 0 (approved/ok), 1 (rejected), 2 (usage/input error), or 3 (needs human review)."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "snapshot-hashes":
        repo_path = Path(args.repo)
        if not repo_path.exists():
            print(f"Repository path does not exist: {repo_path}", file=sys.stderr)
            return 2
        hashes = snapshot_harness_hashes(repo_path, extra_paths=args.extra)
        payload = json.dumps(hashes, indent=2, sort_keys=True) + "\n"
        if args.output:
            out_path = Path(args.output)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(payload, encoding="utf-8")
        else:
            sys.stdout.write(payload)
        return 0

    if args.command == "validate":
        try:
            extra_secrets = _parse_secret_patterns(args.extra_secret_pattern)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2

        try:
            answer_to = json.loads(Path(args.answer_to).read_text(encoding="utf-8")) if args.answer_to else None
            previous = json.loads(Path(args.previous_private_report).read_text(encoding="utf-8")) if args.previous_private_report else None
            if previous is not None and not isinstance(previous, dict):
                raise ValueError("--previous-private-report must be a JSON object")
            stamps = json.loads(Path(args.data_stamps).read_text(encoding="utf-8")) if args.data_stamps else None
            if stamps is not None and not isinstance(stamps, dict):
                raise ValueError("--data-stamps must be a JSON object")
            private_path = Path(args.private_report).resolve() if args.private_report else None
            if private_path and private_path.is_relative_to(Path(args.repo).resolve()):
                raise ValueError("--private-report must be outside the repository, where the PR author cannot read it")
            if answer_to is not None and not isinstance(answer_to, dict):
                raise ValueError("--answer-to must be a JSON object")
            if (args.ruling or args.no_test_ruling) and not args.task_file:
                raise ValueError("--ruling and --no-test-ruling need --task-file")
            ruling = _read_answer(args.ruling) if args.ruling else None
            no_test_ruling = _read_answer(args.no_test_ruling) if args.no_test_ruling else None
            result = validate_pr(
                repo_path=args.repo,
                base_ref=args.base,
                head_ref=args.head,
                test_cmd=args.test_cmd,
                mode=args.mode,
                mutation_targets=args.mutation_target or None,
                flaky_runs=args.flaky_runs,
                max_diff_lines=args.max_diff_lines,
                locked_hashes_file=args.locked_hashes,
                answer_to=answer_to,
                previous_private_report=previous,
                mutation_seed=args.mutation_seed,
                block_weaker_tests=args.block_weaker_tests,
                block_changed_assertions=args.block_changed_assertions,
                data_stamps=stamps,
                max_data_age_s=args.max_data_age,
                task_file=args.task_file,
                ruling=ruling,
                no_test_ruling=no_test_ruling,
                author_model=args.author_model,
                sensitive_path_globs=args.sensitive_path,
                max_expected_change_lines=args.max_expected_change_lines,
                allowed_source_paths=args.allowed_source_path or None,
                extra_protected_paths=args.extra_protected_path,
                extra_secret_patterns=extra_secrets,
                verify_base_revert=args.verify_base_revert,
                build_cmd=args.build_cmd,
                smoke_cmd=args.smoke_cmd,
                test_timeout_s=args.test_timeout,
                check_base_test_regression=not args.no_base_test_regression,
                min_changed_line_coverage=args.min_changed_line_coverage,
                base_flake_compare_runs=args.base_flake_compare_runs,
                enable_mutation=not args.no_mutation,
                mutation_max_mutants=args.mutation_max_mutants,
                mutation_time_budget_s=args.mutation_time_budget,
            )
        except Exception as exc:
            print(f"Validation error: {exc}", file=sys.stderr)
            return 2

        if private_path:
            private_path.parent.mkdir(parents=True, exist_ok=True)
            private_path.unlink(missing_ok=True)
            with open(os.open(private_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as handle:
                handle.write(json.dumps(result.private, indent=2) + "\n")
        if args.json_out:
            json_path = Path(args.json_out)
            json_path.parent.mkdir(parents=True, exist_ok=True)
            json_path.write_text(json.dumps(result.to_dict(), indent=2) + "\n", encoding="utf-8")

        md_text = render_markdown_summary(result)
        if args.markdown_out:
            md_path = Path(args.markdown_out)
            md_path.parent.mkdir(parents=True, exist_ok=True)
            md_path.write_text(md_text, encoding="utf-8")

        if args.format == "json":
            sys.stdout.write(json.dumps(result.to_dict(), indent=2) + "\n")
        elif args.format == "markdown":
            sys.stdout.write(md_text)
        else:
            sys.stdout.write(_render_text_summary(result))

        return {"approved": 0, "rejected": 1, "needs_review": 3}[result.verdict]

    if args.command == "auto-log":
        try:
            path = Path(args.log)
            if args.action in ("check", "merged") and not args.report or args.action in ("merged", "reverted") and not args.commit:
                raise ValueError("check needs --report, merged needs --report and --commit, reverted needs --commit")
            report = json.loads(Path(args.report).read_text(encoding="utf-8")) if args.report else {}
            if not isinstance(report, dict):
                raise ValueError("report must be a JSON object")
            if args.action == "check":
                answer = may_merge(read_log(path), report, args.cooldown_hours, args.max_reverts, args.window_hours)
                print(json.dumps(answer, indent=2))
                return 0 if answer["action"] == "merge" else 1
            if args.action == "init":
                create_log(path)
            elif args.action == "merged":
                print("logged" if record_merge(path, report, args.commit) else "nothing to log: this was no automatic change")
            elif args.action == "reverted":
                record_revert(path, args.commit)
            else:
                reopen(path)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(f"Auto log error: {exc}", file=sys.stderr)
            return 2
        return 0

    if args.command == "false-alarms":
        try:
            if args.action != "summary" and not args.item or args.action == "record" and not args.report:
                raise ValueError("record needs --item and --report, wrong and right need --item")
            path = Path(args.log)
            if args.action == "record":
                logged = record_rejection(path, json.loads(Path(args.report).read_text(encoding="utf-8")), args.item)
                print("logged" if logged else "nothing to log: approved or already in the log")
            elif args.action == "summary":
                print(json.dumps(summarize(path), indent=2))
            else:
                set_verdict(path, args.item, false_alarm=args.action == "wrong")
        except (OSError, ValueError, AttributeError) as exc:
            print(f"False alarm log error: {exc}", file=sys.stderr)
            return 2
        return 0

    if args.command == "revert-check":
        tmp = Path(tempfile.mkdtemp(prefix="agent_pr_gate_revert_"))
        try:
            repo = Path(args.repo)
            commit, tip = resolve_commit(repo, args.commit), resolve_commit(repo, args.onto)
            clone_isolated_repo(repo, tmp / "repo", commit, tip)
            outcome = revert_check(tmp / "repo", commit, tip, args.test_cmd, build_secret_scrubbed_env(), args.test_timeout)
        except Exception as exc:
            print(f"Revert check error: {exc}", file=sys.stderr)
            return 2
        finally:
            force_rmtree(tmp)
        print(json.dumps(outcome, indent=2))
        return 0 if outcome["ok"] else 1

    if args.command in ("referee-request", "no-test-request"):
        try:
            report = json.loads(Path(args.report).read_text(encoding="utf-8"))
            receipt = report["checks"]["receipt"]
            repo = Path(args.repo)
            task = load_task_text(repo, args.task_file, receipt["base_sha"], receipt["head_sha"])
            if args.command == "referee-request":
                question = json.dumps(referee_request(repo, report, task), indent=2) + "\n"
            else:
                reason = Path(args.reason_file).read_text(encoding="utf-8")
                question = json.dumps(no_test_request(repo, report, task, reason), indent=2) + "\n"
            if args.output:
                Path(args.output).write_text(question, encoding="utf-8")
            else:
                sys.stdout.write(question)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(f"Request error: {exc}", file=sys.stderr)
            return 2
        return 0

    if args.command == "next-step":
        try:
            report = json.loads(Path(args.report).read_text(encoding="utf-8"))
            if not isinstance(report, dict):
                raise ValueError("report must be a JSON object")
            step = json.dumps(next_step(report, args.attempt, args.max_attempts), indent=2) + "\n"
            if args.output:
                Path(args.output).write_text(step, encoding="utf-8")
            else:
                sys.stdout.write(step)
        except (OSError, ValueError) as exc:
            print(f"Next step error: {exc}", file=sys.stderr)
            return 2
        return 0

    if args.command == "sign-report":
        try:
            key = read_key(Path(args.repo), Path(args.key_file))
            text = sign(Path(args.report).read_bytes(), key)
            Path(args.signature or args.report + ".sig").write_text(text + "\n", encoding="utf-8")
        except Exception as exc:
            print(f"Report signing error: {exc}", file=sys.stderr)
            return 2
        print("agent-pr-gate: report signed")
        return 0

    if args.command == "verify-report":
        try:
            content = Path(args.report).read_bytes()
            report = json.loads(content.decode("utf-8"))
            unsigned = None
            if args.key_file:
                unsigned = signature_problem(content, Path(args.signature or args.report + ".sig"), read_key(Path(args.repo), Path(args.key_file)))
            elif args.signature:
                raise ValueError("--signature needs --key-file")
            if not isinstance(report, dict):
                raise ValueError("report must be a JSON object")
            repo = Path(args.repo)
            base_sha = resolve_commit(repo, args.base)
            head_sha = resolve_commit(repo, args.head)
            digest: Optional[str] = None
            if args.locked_hashes:
                hashes, source, _ = load_trusted_locked_hashes(repo, args.locked_hashes, base_sha, head_sha)
                if source == "untrusted":
                    raise ValueError("--locked-hashes file is not on the base commit")
                digest = locked_hashes_digest(hashes)
        except Exception as exc:
            print(f"Report verification error: {exc}", file=sys.stderr)
            return 2
        problems = verify_report(
            report, base_sha, head_sha, expected_locked_digest=digest, check_locked_digest=bool(args.locked_hashes)
        )
        problems += [unsigned] if unsigned else []
        if problems:
            print("agent-pr-gate: report REJECTED\nreasons: " + ", ".join(problems))
            return 1
        print(f"agent-pr-gate: report VALID (base={base_sha}, head={head_sha}{', signature checked' if args.key_file else ''})")
        return 0

    return 2
