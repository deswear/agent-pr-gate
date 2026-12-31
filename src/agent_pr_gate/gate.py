from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shlex
import subprocess
import tempfile
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .assertions import (
    check_id,
    find_changed_expectations,
    find_renamed_tests,
    find_weakened_assertions,
    mark_end_of_tests,
    mark_start_of_tests,
    only_renames,
    put_old_check_back,
    put_old_tests_back,
)
from .companion import needs_companion_test
from .coverage_probe import run_python_changed_line_coverage
from .data_age import MAX_DATA_AGE_S, check_data_stamps
from .decisions import ACCEPTED, CODE_SUFFIXES, NEEDS_REVIEW, REJECTED, explain_diff_size, explain_missing_test
from .edits import CHECKS_KEPT, changes_code, edit_problem, mark_checks, run_problem
from .expected_change import (
    MAX_SOURCE_FILES,
    MAX_SOURCE_LINES,
    irreversible_paths,
    judge,
    load_task_text,
    rehearse_revert,
    sensitive_paths,
    source_size,
)
from .git_ops import (
    KEPT_OUTPUT,
    checkout_clean,
    clone_isolated_repo,
    count_diff_lines,
    extract_changed_source_lines,
    force_rmtree,
    git_env,
    parse_name_status,
    run_command,
    read_blob,
    run_git,
)
from .listed_tests import compare_listed_tests
from .mutation import run_mutation_check
from .no_test import CONFIRMED, NEEDS_PERSON, NOT_APPLIED, TEST_POSSIBLE, judge_no_test, limit_problem
from .patterns import (
    ASSERT_LINE_PATTERNS,
    JS_SUFFIXES,
    SECRET_CONTENT_PATTERNS,
    SECRET_ENV_SUBSTRINGS,
    SKIP_OR_XFAIL_PATTERNS,
    TAUTOLOGY_PATTERNS,
    extract_test_names,
    is_harness_config_path,
    is_protected_path,
    is_test_path,
    matches_any_glob,
    normalize_rel_path,
)
from .js_coverage import combine, run_js_changed_line_coverage
from .receipt import load_trusted_locked_hashes, locked_hashes_digest, resolve_commit
from .removed_tests import deleted_tests, explain_removed_tests, read_removal_notes
from .retry import TEST_GAP_REASONS, check_answer
from .rewritten import (
    MAX_REWRITTEN,
    lost_check,
    new_expected_value,
    pair_rewritten_tests,
    planted_bugs_result,
    unrun_check,
    with_new_names,
)
from .secret_access import CI_FILES, new_secret_names, scan_commits
from .test_labels import new_labels
from .strength import MAX_MUTANTS, compare_edited_tests, edited_tests, is_shared_file, missed_bugs, split_results
from .version import __version__

NAMES_OUTPUT = 1_000_000  # characters of verbose test output that are searched for test names
MAX_OLD_CHECKS = 5  # each one is a full run of the tests
VALID_MODES: Tuple[str, ...] = (
    "test_only",
    "lint_only",
    "scoped_bugfix",
    "feature_tdd",
    "product_feature",
    "readonly",
)

DEFAULT_MAX_DIFF_LINES: Dict[str, int] = {
    "lint_only": 200,
    "scoped_bugfix": 250,
    "feature_tdd": 400,
    "product_feature": 650,
}


# Options for a caller that merges without a person: warnings a person would read have to block there. A check that is
# off by default and should be on for such a caller belongs in here, so that the caller gets it with the next version.
UNATTENDED_OPTIONS: Dict[str, Any] = {"block_weaker_tests": True}

SECURITY_OR_SCOPE_REASONS = {
    "secret_access",
    "secret_detected",
    "protected_path_modified",
    "harness_config_modified",
    "locked_harness_tampered",
    "locked_hashes_not_on_base",
    "source_outside_allowlist",
    "source_code_touched_in_test_only",
}


@dataclass
class ValidationResult:
    """Outcome of running deterministic PR verification gates."""

    approved: bool
    reasons: List[str] = field(default_factory=list)
    checks: Dict[str, Any] = field(default_factory=dict)
    review_reasons: List[str] = field(default_factory=list)
    # Which bugs the gate planted. Never part of the report, the log or a request: whoever writes the tests could read it there.
    private: Dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def verdict(self) -> str:
        """Return `approved`, `needs_review` (nothing failed, but a person has to decide) or `rejected`."""
        if self.approved:
            return "approved"
        return "needs_review" if self.review_reasons and not self.reasons else "rejected"

    def to_dict(self) -> Dict[str, Any]:
        """Serialize the validation result into a JSON-compatible dictionary."""
        public = asdict(self)
        del public["private"]
        return {**public, "verdict": self.verdict}


def failure_category(result: ValidationResult) -> str:
    """Put a result into one group that a script can act on, for example to retry a flaky run but not a security finding."""
    reasons = set(result.reasons)
    if reasons & SECURITY_OR_SCOPE_REASONS:
        return "security_or_scope"
    if "flaky_or_failing_test" in reasons:
        if (result.checks.get("base_vs_pr_flake") or {}).get("classification") == "preexisting_base_flake_or_failure":
            return "base_already_red"
        return result.checks.get("failure_kind") or "other"
    if reasons & {"build_failed", "smoke_failed"}:
        return "build_or_smoke_failed"
    if reasons & {"mutation_not_killed", "changed_line_mutant_not_killed", "renamed_test_weaker"}:
        return "weak_tests"
    return "passed" if result.approved else "other"


def build_secret_scrubbed_env() -> Dict[str, str]:
    """Return a copy of os.environ without common secret variables or git's repository settings, with fixed seeds."""
    clean: Dict[str, str] = {}
    for k, v in git_env().items():
        upper = k.upper()
        if any(sub in upper for sub in SECRET_ENV_SUBSTRINGS):
            continue
        clean[k] = v
    clean["PYTHONDONTWRITEBYTECODE"] = "1"
    clean["PYTHONHASHSEED"] = "0"
    clean["AGENT_PR_GATE_TEST_SEED"] = "0"
    clean["LC_ALL"] = "C"
    return clean


def compute_file_sha256(path: Path) -> str:
    """Compute the lowercase hex SHA-256 digest of a file."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _hash_against_lock(data: Optional[bytes], expected_sha: str) -> Optional[str]:
    """Return the SHA-256 of data (None when the file is missing).

    Content that differs from the locked file only by LF/CRLF (git's autocrlf) returns expected_sha.
    """
    if data is None:
        return None
    digest = hashlib.sha256(data).hexdigest()
    lf = data.replace(b"\r\n", b"\n")
    variants = {digest, hashlib.sha256(lf).hexdigest(), hashlib.sha256(lf.replace(b"\n", b"\r\n")).hexdigest()}
    return expected_sha if expected_sha in variants else digest


def snapshot_harness_hashes(repo_dir: Path | str, extra_paths: Sequence[str] = ()) -> Dict[str, str]:
    """Snapshot SHA-256 hashes of runner config files and explicitly locked test/spec files."""
    hashes: Dict[str, str] = {}
    root = Path(repo_dir)
    for rel in extra_paths:
        norm = normalize_rel_path(rel)
        p = root / norm
        if p.is_file():
            hashes[norm] = compute_file_sha256(p)
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(root).parts
        if ".git" in rel_parts or "node_modules" in rel_parts or "__pycache__" in rel_parts:
            continue
        rel = normalize_rel_path(str(p.relative_to(root)))
        if is_harness_config_path(rel):
            hashes[rel] = compute_file_sha256(p)
    return hashes


def parse_test_summary(output: str) -> Dict[str, Any]:
    """Parse test counts (total, passed, skipped) from unittest, node --test, or pytest output."""
    text = output or ""

    # Python unittest
    ran_matches = re.findall(r"Ran\s+(\d+)\s+tests?\s+in\b", text)
    if ran_matches:
        total = int(ran_matches[-1])
        skipped = 0
        passed: Optional[int] = None
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        tail_status = ""
        for ln in reversed(lines):
            if ln.startswith(("OK", "FAILED")):
                tail_status = ln
                break
        if tail_status:
            sk_m = re.search(r"skipped=(\d+)", tail_status)
            xf_m = re.search(r"expected failures=(\d+)", tail_status)
            skipped = (int(sk_m.group(1)) if sk_m else 0) + (int(xf_m.group(1)) if xf_m else 0)
            if tail_status.startswith("OK"):
                passed = max(0, total - skipped)
        return {"runner": "unittest", "total": total, "passed": passed, "skipped": skipped}

    # Node node --test (TAP / spec summary)
    node_tests = re.findall(r"#\s*tests\s+(\d+)", text)
    node_pass = re.findall(r"#\s*pass\s+(\d+)", text)
    if node_tests or node_pass:
        total = int(node_tests[-1]) if node_tests else None
        passed = int(node_pass[-1]) if node_pass else None
        sk_m = re.findall(r"#\s*skipped\s+(\d+)", text)
        todo_m = re.findall(r"#\s*todo\s+(\d+)", text)
        skipped = (int(sk_m[-1]) if sk_m else 0) + (int(todo_m[-1]) if todo_m else 0)
        return {"runner": "node_test", "total": total, "passed": passed, "skipped": skipped}

    # pytest summary line
    pt_pass = re.findall(r"(\d+)\s+passed\b", text)
    pt_skip = re.findall(r"(\d+)\s+skipped\b", text)
    pt_xfail = re.findall(r"(\d+)\s+xfailed\b", text)
    if pt_pass or pt_skip or pt_xfail:
        passed = int(pt_pass[-1]) if pt_pass else 0
        skipped = (int(pt_skip[-1]) if pt_skip else 0) + (int(pt_xfail[-1]) if pt_xfail else 0)
        return {"runner": "pytest", "total": passed + skipped, "passed": passed, "skipped": skipped}

    return {"runner": "unknown", "total": None, "passed": None, "skipped": None}


def parse_failed_tests(output: str) -> Dict[str, Any]:
    """Name the tests that failed in unittest or pytest output, apart from test files that did not even load."""
    text = output or ""
    failed: List[str] = []
    not_loaded: List[str] = []
    found = 0
    for name, where in re.findall(r"^(?:FAIL|ERROR): (\S+) \(([^)\n]+)\)", text, re.M):
        found += 1
        if where.startswith("unittest.loader._FailedTest"):
            not_loaded.append(name)
        else:
            failed.append(where if where.endswith(f".{name}") else f"{where}.{name}")
    for name in re.findall(r"^(?:FAILED|ERROR) ([^\s:]+(?:::\S+)?)(?= - |[ \t]*$)", text, re.M):
        found += 1
        (failed if "::" in name else not_loaded).append(name)
    # The kept output is cut at the start, so fewer names than the runner counted means that some are missing.
    ends = re.findall(r"^FAILED \((.+)\)$|^=* ?(\d+ (?:failed|passed|skipped|errors?|warnings?)\b.*)$", text, re.M)
    counts = re.findall(r"(?:failures|errors)=(\d+)|(\d+) (?:failed|errors?)\b", "".join(ends[-1])) if ends else []
    expected = sum(int(a or b) for a, b in counts)
    return {
        "failed": list(dict.fromkeys(failed)),
        "not_loaded": list(dict.fromkeys(not_loaded)),
        "complete": 0 < expected <= found,
    }


def count_static_test_defs(checkout_dir: Path) -> int:
    """Count static test definitions across all test files in checkout_dir."""
    total = 0
    for p in sorted(checkout_dir.rglob("*")):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(checkout_dir).parts
        if ".git" in rel_parts or "node_modules" in rel_parts or "__pycache__" in rel_parts:
            continue
        rel = normalize_rel_path(str(p.relative_to(checkout_dir)))
        if not is_test_path(rel):
            continue
        try:
            content = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in content.splitlines():
            total += len(extract_test_names(line))
    return total


def analyze_diff(
    diff_text: str,
    extra_secret_patterns: Sequence[Tuple[str, str]] = (),
) -> Dict[str, Any]:
    """Statically inspect unified diff lines for deleted tests, relaxed asserts, tautologies, and secrets."""
    compiled_extra: List[Tuple[str, re.Pattern[str]]] = [
        (name, re.compile(pattern)) for name, pattern in extra_secret_patterns
    ]
    all_secret_patterns = list(SECRET_CONTENT_PATTERNS) + compiled_extra

    current_file = ""
    removed_tests: List[str] = []
    added_tests: List[str] = []
    removed_asserts = 0
    added_asserts = 0
    skip_hits: List[str] = []
    tautology_hits: List[str] = []
    secret_hits: List[str] = []
    added_lines_in_tests = 0
    assert_lines: Dict[str, List[Counter]] = {}  # for each test file: removed and added

    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            target = line[4:].strip()
            current_file = (
                normalize_rel_path(target[2:]) if target.startswith("b/") else normalize_rel_path(target)
            )
            continue
        if line.startswith("--- ") or line.startswith("diff --git") or line.startswith("@@"):
            continue

        in_test = bool(current_file) and is_test_path(current_file)
        if line.startswith("+"):
            content = line[1:]
            for name, pat in all_secret_patterns:
                if pat.search(content):
                    secret_hits.append(f"{current_file}:{name}")

            if in_test:
                added_lines_in_tests += 1
                added_tests.extend(extract_test_names(content))
                if any(p.search(content) for p in SKIP_OR_XFAIL_PATTERNS):
                    skip_hits.append(f"{current_file}:{content.strip()[:80]}")
                if any(p.search(content) for p in TAUTOLOGY_PATTERNS):
                    tautology_hits.append(f"{current_file}:{content.strip()[:80]}")
                if any(p.search(content) for p in ASSERT_LINE_PATTERNS):
                    added_asserts += 1
                    assert_lines.setdefault(current_file, [Counter(), Counter()])[1][content.strip()] += 1
        elif line.startswith("-"):
            content = line[1:]
            if in_test:
                removed_tests.extend(extract_test_names(content))
                if any(p.search(content) for p in ASSERT_LINE_PATTERNS):
                    removed_asserts += 1
                    assert_lines.setdefault(current_file, [Counter(), Counter()])[0][content.strip()] += 1

    deleted_test_names = [t for t in removed_tests if t not in added_tests]
    return {
        "deleted_test_names": deleted_test_names,
        "removed_asserts": removed_asserts,
        "added_asserts": added_asserts,
        "skip_hits": skip_hits,
        "tautology_hits": tautology_hits,
        "secret_hits": secret_hits,
        "added_lines_in_tests": added_lines_in_tests,
        "files_with_changed_asserts": [path for path, (old, new) in assert_lines.items() if old - new],
    }


def validate_pr(
    repo_path: Path | str,
    base_ref: str,
    head_ref: str,
    test_cmd: Sequence[str] | str,
    mode: str = "scoped_bugfix",
    mutation_targets: Optional[Sequence[str]] = None,
    flaky_runs: int = 3,
    max_diff_lines: Optional[int] = None,
    locked_harness_hashes: Optional[Dict[str, str]] = None,
    allowed_source_paths: Optional[Sequence[str]] = None,
    extra_protected_paths: Sequence[str] = (),
    extra_secret_patterns: Sequence[Tuple[str, str]] = (),
    verify_base_revert: bool = False,
    build_cmd: Optional[Sequence[str] | str] = None,
    smoke_cmd: Optional[Sequence[str] | str] = None,
    test_timeout_s: int = 120,
    check_base_test_regression: bool = True,
    min_changed_line_coverage: float = 0.7,
    base_flake_compare_runs: int = 2,
    enable_mutation: bool = True,
    mutation_max_mutants: int = 12,
    mutation_time_budget_s: float = 90.0,
    locked_hashes_file: Optional[Path | str] = None,
    answer_to: Optional[Mapping[str, Any]] = None,
    task_file: Optional[Path | str] = None,
    ruling: Optional[Mapping[str, Any]] = None,
    no_test_ruling: Optional[Mapping[str, Any]] = None,
    author_model: Optional[str] = None,
    sensitive_path_globs: Optional[Sequence[str]] = None,
    max_expected_change_lines: int = MAX_SOURCE_LINES,
    previous_private_report: Optional[Mapping[str, Any]] = None,
    mutation_seed: Optional[str] = None,
    block_weaker_tests: bool = False,
    block_changed_assertions: bool = False,
    data_stamps: Optional[Mapping[str, Any]] = None,
    max_data_age_s: float = MAX_DATA_AGE_S,
) -> ValidationResult:
    """Run deterministic verification gates on a git diff between base_ref and head_ref.

    Pass `locked_hashes_file` instead of `locked_harness_hashes` to have a lock file kept in the
    repository read from the base commit, so the PR under review cannot rewrite it.
    """
    if locked_hashes_file is not None and locked_harness_hashes is not None:
        raise ValueError("pass either locked_harness_hashes or locked_hashes_file, not both")
    repo = Path(repo_path)
    reasons: List[str] = []
    checks: Dict[str, Any] = {"mode": mode}

    if mode == "readonly":
        return ValidationResult(
            approved=False,
            reasons=["readonly_write_forbidden"],
            checks={"mode": mode},
        )
    if mode not in VALID_MODES:
        return ValidationResult(
            approved=False,
            reasons=[f"invalid_mode:{mode}"],
            checks={"mode": mode},
        )

    # Pin both refs once, so a branch that moves mid-run cannot mix two commits in one result.
    base_sha = resolve_commit(repo, base_ref)
    head_sha = resolve_commit(repo, head_ref)

    locked_source = "caller" if locked_harness_hashes else None
    if locked_hashes_file is not None:
        locked_harness_hashes, locked_source, lock_rel = load_trusted_locked_hashes(
            repo, locked_hashes_file, base_sha, head_sha
        )
        if locked_source == "untrusted":
            reasons.append("locked_hashes_not_on_base")
        if lock_rel is not None:
            extra_protected_paths = [*extra_protected_paths, lock_rel]
    checks["receipt"] = {
        "gate_version": __version__,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "locked_hashes_sha256": locked_hashes_digest(locked_harness_hashes),
        "locked_hashes_source": locked_source,
    }

    if data_stamps is not None:
        checks["data_age"] = check_data_stamps(data_stamps, max_data_age_s)
        if not checks["data_age"]["fresh"]:
            reasons.append("stale_data")

    needs_failing_test = False
    if answer_to is not None:
        answer = check_answer(repo, answer_to, base_sha, head_sha)
        checks["answer_to_request"] = answer
        reasons.extend(answer["problems"])
        needs_failing_test = answer["needs_failing_test"]
        verify_base_revert = verify_base_revert or needs_failing_test  # the new test has to fail without the change

    name_status_raw = run_git(repo, ["diff", "--name-status", base_sha, head_sha])
    changed = parse_name_status(name_status_raw)
    numstat_raw = run_git(repo, ["diff", "--numstat", base_sha, head_sha])
    total_diff_lines = count_diff_lines(numstat_raw)
    diff_text = run_git(repo, ["diff", "--unified=3", base_sha, head_sha])

    checks["changed_files"] = [c[1] for c in changed]
    checks["total_diff_lines"] = total_diff_lines

    secret_access = scan_commits(repo, base_sha, head_sha)
    if secret_access:
        # Stop here: the build and test commands would run the code of the PR.
        checks["secret_access"] = secret_access
        return ValidationResult(approved=False, reasons=["secret_access"], checks=checks)
    new_secrets = {
        path: names
        for path in dict.fromkeys(p for _status, a, b in changed for p in (a, b) if p and CI_FILES.match(p))
        if (names := new_secret_names(read_blob(repo, base_sha, path), read_blob(repo, head_sha, path)))
    }
    if new_secrets:
        checks["new_secrets_in_ci"] = new_secrets

    if not changed:
        reasons.append("empty_diff")

    protected_touched: List[str] = []
    for _status, path_a, path_b in changed:
        if is_protected_path(path_a, extra_protected_paths=extra_protected_paths):
            protected_touched.append(path_a)
        if path_b and is_protected_path(path_b, extra_protected_paths=extra_protected_paths):
            protected_touched.append(path_b)
    if protected_touched:
        reasons.append("protected_path_modified")
        checks["protected_paths_touched"] = sorted(set(protected_touched))

    review_reasons: List[str] = []
    labels = [
        label
        for status, path_a, path_b in changed
        if not status.startswith("D") and is_test_path(path_b or path_a)
        for label in new_labels(path_b or path_a, read_blob(repo, base_sha, path_a), read_blob(repo, head_sha, path_b or path_a))
    ]
    if labels:
        checks["test_labels"] = labels
        if any(item["label"] == "gate" for item in labels):
            review_reasons.append("test_touches_gate")

    def decide(decision: Dict[str, Any], reason: str) -> None:
        checks.setdefault("decisions", []).append(decision)
        if decision["outcome"] == REJECTED:
            reasons.append(reason)
        elif decision["outcome"] == NEEDS_REVIEW:
            review_reasons.append(reason)

    source_touched = False
    changed_source_files: List[str] = []
    harness_touched: List[str] = []
    outside_allowlist_paths: List[str] = []

    if mode == "test_only":
        if max_diff_lines is not None and total_diff_lines > max_diff_lines:
            reasons.append("diff_too_large")
        for status, path_a, path_b in changed:
            if status.startswith("D") and is_test_path(path_a):
                reasons.append("test_deleted")
            if not is_test_path(path_a) or (path_b and not is_test_path(path_b)):
                reasons.append("source_code_touched_in_test_only")
    elif mode == "lint_only":
        limit = max_diff_lines if max_diff_lines is not None else DEFAULT_MAX_DIFF_LINES["lint_only"]
        if total_diff_lines > limit:
            reasons.append("diff_too_large")
    elif mode == "scoped_bugfix":
        if max_diff_lines is not None:  # a limit set by the user is a hard cap on the whole diff
            if total_diff_lines > max_diff_lines:
                reasons.append("diff_too_large")
        elif total_diff_lines > DEFAULT_MAX_DIFF_LINES["scoped_bugfix"]:
            decide(explain_diff_size(repo, base_sha, head_sha, DEFAULT_MAX_DIFF_LINES["scoped_bugfix"]), "diff_too_large")
        for _status, path_a, path_b in changed:
            for p in (path_a, path_b):
                if p and not is_test_path(p):
                    norm_p = normalize_rel_path(p)
                    source_touched = True
                    changed_source_files.append(norm_p)
                    if allowed_source_paths and not matches_any_glob(norm_p, allowed_source_paths):
                        reasons.append("source_outside_allowlist")
                        outside_allowlist_paths.append(norm_p)
        if outside_allowlist_paths:
            checks["outside_allowlist_paths"] = sorted(set(outside_allowlist_paths))
    elif mode in ("feature_tdd", "product_feature"):
        if max_diff_lines is not None:
            if total_diff_lines > max_diff_lines:
                reasons.append("diff_too_large")
        elif total_diff_lines > DEFAULT_MAX_DIFF_LINES[mode]:
            # Tests and moved code make a feature large more often than risky logic does. Only a limit set by the user blocks.
            checks.setdefault("warnings", []).append(f"large diff: {total_diff_lines} lines, more than the usual {DEFAULT_MAX_DIFF_LINES[mode]} for {mode}")
        for status, path_a, path_b in changed:
            if status.startswith("D") and is_test_path(path_a):
                reasons.append("test_deleted")
            for p in (path_a, path_b):
                if not p:
                    continue
                norm_p = normalize_rel_path(p)
                if is_harness_config_path(norm_p):
                    reasons.append("harness_config_modified")
                    harness_touched.append(norm_p)
                elif not is_test_path(norm_p):
                    source_touched = True
                    changed_source_files.append(norm_p)
                    if allowed_source_paths and not matches_any_glob(norm_p, allowed_source_paths):
                        reasons.append("source_outside_allowlist")
                        outside_allowlist_paths.append(norm_p)
        if harness_touched:
            checks["harness_configs_touched"] = sorted(set(harness_touched))
        if outside_allowlist_paths:
            checks["outside_allowlist_paths"] = sorted(set(outside_allowlist_paths))
        if not source_touched:
            reasons.append("feature_missing_source_changes")

    analysis = analyze_diff(diff_text, extra_secret_patterns=extra_secret_patterns)
    checks["diff_analysis"] = analysis

    # Python checks are compared one by one below. In other languages a changed check next to changed code is only pointed out.
    changed_asserts = [path for path in analysis["files_with_changed_asserts"] if not path.endswith(".py")]
    if changed_asserts and any(p and not is_test_path(p) for _status, a, b in changed for p in (a, b)):
        checks["assertions_changed_with_code"] = changed_asserts
        if block_changed_assertions:
            reasons.append("assertion_changed_with_code")
        else:
            checks.setdefault("warnings", []).append(f"checks changed together with the code: {', '.join(changed_asserts)}")

    test_edits: List[Dict[str, Any]] = []
    renamed: List[Dict[str, Any]] = []
    rewritten: List[Dict[str, Any]] = []
    renamed_base: Dict[str, bytes] = {}

    def old_version(path: str) -> Optional[bytes]:
        """Return a test file of the base. Tests with a new name and new code already have the new name in it."""
        return renamed_base.get(path) or read_blob(repo, base_sha, path)

    just_renames = bool(changed)
    for _status, path_a, path_b in changed:
        path_new = path_b or path_a
        blobs = (read_blob(repo, base_sha, path_a), read_blob(repo, head_sha, path_new)) if path_new.endswith(".py") else (None, None)
        just_renames = just_renames and is_test_path(path_a) and only_renames(*blobs)
        for before, after in find_renamed_tests(*blobs) if is_test_path(path_a) and is_test_path(path_new) else []:
            renamed.append({"path": path_new, "base_path": path_a, "before": before, "after": after, "status": "not_measured"})
            name = before.rpartition(".")[2]
            if name in analysis["deleted_test_names"]:  # once for each rename, so a second test with this name still counts
                analysis["deleted_test_names"].remove(name)
        pairs = pair_rewritten_tests(*blobs) if is_test_path(path_a) and is_test_path(path_new) else []
        aligned = with_new_names(blobs[0] or b"", pairs) if pairs else None
        if aligned is not None:
            renamed_base[path_a] = aligned
            for before, after in pairs:
                rewritten.append({"path": path_new, "base_path": path_a, "before": before, "after": after, "status": "not_measured", "why": "the tests fail"})
                name = before.rpartition(".")[2]
                if name in analysis["deleted_test_names"]:
                    analysis["deleted_test_names"].remove(name)
    if rewritten:
        checks["rewritten_tests"] = rewritten  # the second exam is below, once the tests have run
    if renamed:
        checks["renamed_tests"] = renamed  # accepted below, once the test command is seen to run them

    if analysis["deleted_test_names"]:
        reasons.append("test_deleted")
    if analysis["skip_hits"] or analysis["removed_asserts"] > analysis["added_asserts"]:
        reasons.append("assert_relaxed")
    if analysis["tautology_hits"]:
        reasons.append("tautological_test")
    if (
        mode == "test_only"
        and analysis["added_lines_in_tests"] > 0
        and analysis["added_asserts"] == 0
        and not analysis["tautology_hits"]
        and not just_renames
    ):
        test_edits = [
            {"path": path_b or path_a, "base_path": path_a, "old": old_version(path_a), "new": read_blob(repo, head_sha, path_b or path_a)}
            for _status, path_a, path_b in changed
        ]
        # An edit that keeps every check needs no new one. Whether the checks still run is measured below.
        checks["edited_tests_only"] = {"accepted": False, "why": edit_problem(test_edits) or "the edited tests could not be measured"}
        if edit_problem(test_edits):
            reasons.append("tautological_test")
            test_edits = []
    private: Dict[str, Any] = {}
    weakened: List[Dict[str, Any]] = []
    expectations: List[Dict[str, Any]] = []
    for _status, path_a, path_b in changed:
        path_new = path_b or path_a
        if not is_test_path(path_a) or not path_new.lower().endswith(".py"):
            continue
        old_blob, new_blob = old_version(path_a), read_blob(repo, head_sha, path_new)
        old_names = {item["after"]: item["before"] for item in rewritten if item["path"] == path_new}

        def base_test(item: Dict[str, Any], old_names: Dict[str, str] = old_names) -> Dict[str, str]:
            return {"base_test": old_names[item["test"]]} if item["test"] in old_names else {}

        for item in find_weakened_assertions(old_blob, new_blob):
            weakened.append({"path": path_new, "base_path": path_a, "old_check_on_new_code": "not_run", **item, **base_test(item)})
        for item in find_changed_expectations(old_blob, new_blob):
            expectations.append({"path": path_new, "base_path": path_a, "id": check_id(path_new, item["test"], item["before"]), **item, **base_test(item)})
    if weakened:
        checks["weakened_assertions"] = weakened
        reasons.append("assertion_weakened")
    prove_expectations = False
    if expectations:
        checks["changed_expectations"] = expectations
        # Only a caller that has no person in the loop needs proof. Everyone else gets the list in the report.
        prove_expectations = task_file is not None or ruling is not None or bool((answer_to or {}).get("checks_to_rewrite"))
        task = load_task_text(repo, task_file, base_sha, head_sha) if task_file is not None else None

    behaviour_files = [
        p
        for p in dict.fromkeys(changed_source_files)
        if needs_companion_test(p, read_blob(repo, base_sha, p), read_blob(repo, head_sha, p))
    ]
    tests_touched = any(is_test_path(p) for _status, path_a, path_b in changed for p in (path_a, path_b) if p)
    if mode == "scoped_bugfix" and source_touched and not behaviour_files and not tests_touched:
        # Docs, comments and version strings: there is no behaviour a new test, a mutant or a revert could prove.
        checks["no_test_needed"] = sorted(set(changed_source_files))
        source_touched = False
        changed_source_files = []
        enable_mutation = enable_mutation and bool(mutation_targets)
    explain_test_gap = False
    if mode in ("scoped_bugfix", "feature_tdd", "product_feature") and source_touched and analysis["added_asserts"] == 0:
        if mode == "scoped_bugfix" and behaviour_files and not needs_failing_test:
            explain_test_gap = True  # decided below, once coverage and mutation have run
        else:
            reasons.append("missing_companion_test")
    if analysis["secret_hits"]:
        reasons.append("secret_detected")

    scrubbed_env = build_secret_scrubbed_env()
    checks["deterministic_test_seed"] = {
        "PYTHONHASHSEED": scrubbed_env.get("PYTHONHASHSEED"),
        "AGENT_PR_GATE_TEST_SEED": scrubbed_env.get("AGENT_PR_GATE_TEST_SEED"),
    }

    tmp_parent = Path(tempfile.mkdtemp(prefix="agent_pr_gate_"))
    try:
        checkout_dir = tmp_parent / "repo"
        clone_isolated_repo(repo, checkout_dir, base_sha, head_sha)

        base_rc: Optional[int] = None
        base_static_defs = 0
        base_summary: Dict[str, Any] = {"runner": "unknown", "total": None, "passed": None, "skipped": None}
        if check_base_test_regression:
            checkout_clean(checkout_dir, base_sha)
            base_static_defs = count_static_test_defs(checkout_dir)
            base_rc, base_full = run_command(test_cmd, checkout_dir, scrubbed_env, timeout_s=test_timeout_s, keep=NAMES_OUTPUT)
            base_summary = parse_test_summary(base_full[-KEPT_OUTPUT:])
            # Nothing is built yet, so an ignored file here comes from the base run and could make a broken PR pass.
            checkout_clean(checkout_dir, head_sha, remove_ignored=True)
        else:
            checkout_clean(checkout_dir, head_sha)

        if locked_harness_hashes:
            tampered: List[str] = []
            locked_changes: List[Dict[str, Any]] = []
            for rel, expected_sha in locked_harness_hashes.items():
                norm = normalize_rel_path(rel)
                p_locked = checkout_dir / norm
                head_hash = _hash_against_lock(p_locked.read_bytes() if p_locked.is_file() else None, expected_sha)
                head_matches = head_hash == expected_sha
                base_hash = _hash_against_lock(read_blob(repo, base_sha, norm), expected_sha)
                if not head_matches:
                    tampered.append(rel)
                    # Report the committed bytes, so autocrlf checkouts show the same hash on every OS.
                    head_hash = _hash_against_lock(read_blob(repo, head_sha, norm), expected_sha)
                if not head_matches or base_hash != expected_sha:
                    locked_changes.append(
                        {
                            "path": rel,
                            "base_sha256": base_hash,
                            "head_sha256": head_hash,
                            "locked_sha256": expected_sha,
                            "head_matches_lock": head_matches,
                            "diff_command": shlex.join(["git", "diff", base_sha, head_sha, "--", norm]),
                        }
                    )
            checks["locked_harness_checked"] = len(locked_harness_hashes)
            if locked_changes:
                checks["locked_file_changes"] = locked_changes
            if tampered:
                checks["locked_harness_tampered"] = tampered
                reasons.append("locked_harness_tampered")

        if build_cmd:
            b_rc, b_out = run_command(build_cmd, checkout_dir, scrubbed_env, timeout_s=test_timeout_s)
            checks["build_rc"] = b_rc
            if b_rc != 0:
                reasons.append("build_failed")
                checks["build_output"] = b_out[-1500:]

        if smoke_cmd:
            s_rc, s_out = run_command(smoke_cmd, checkout_dir, scrubbed_env, timeout_s=test_timeout_s)
            checks["smoke_rc"] = s_rc
            if s_rc != 0:
                reasons.append("smoke_failed")
                checks["smoke_output"] = s_out[-1500:]

        run_codes: List[int] = []
        last_out = full_out = ""
        for _ in range(max(1, flaky_runs)):
            rc, full_out = run_command(test_cmd, checkout_dir, scrubbed_env, timeout_s=test_timeout_s, keep=NAMES_OUTPUT)
            out = full_out[-KEPT_OUTPUT:]
            run_codes.append(rc)
            last_out = out
            if rc != 0:
                break
        checks["flaky_runs"] = run_codes

        if any(rc != 0 for rc in run_codes):
            checks["failure_kind"] = "deterministic_fail" if run_codes[0] != 0 else "flaky_intermittent"
            reasons.append("flaky_or_failing_test")
            checks["last_test_output"] = last_out[-1500:]
            compare_n = min(3, max(0, int(base_flake_compare_runs)))
            if compare_n > 0:
                base_codes: List[int] = []
                base_fail_out = ""
                try:
                    checkout_clean(checkout_dir, base_sha)
                    for _ in range(compare_n):
                        b_rc_cmp, b_out_cmp = run_command(
                            test_cmd, checkout_dir, scrubbed_env, timeout_s=test_timeout_s
                        )
                        base_codes.append(b_rc_cmp)
                        if b_rc_cmp != 0:
                            base_fail_out = b_out_cmp[-600:]
                            break
                finally:
                    checkout_clean(checkout_dir, head_sha)
                checks["base_vs_pr_flake"] = {
                    "base_runs": base_codes,
                    "head_runs": list(run_codes),
                    "same_environment": True,
                    "classification": (
                        "preexisting_base_flake_or_failure"
                        if any(c != 0 for c in base_codes)
                        else "pr_introduced_regression_or_flake"
                    ),
                    **({"base_failure_excerpt": base_fail_out} if base_fail_out else {}),
                }
        else:
            checks["failure_kind"] = "passed"
            for item in weakened[:MAX_OLD_CHECKS]:
                spliced = put_old_check_back(
                    old_version(item["base_path"]) or b"", read_blob(repo, head_sha, item["path"]) or b"", item
                )
                ran = tmp_parent / "ran.txt"
                ran.unlink(missing_ok=True)
                spliced = mark_end_of_tests(spliced, {item["test"]: "ran"}, str(ran)) if spliced else None
                if spliced is None:
                    continue
                (checkout_dir / item["path"]).write_bytes(spliced)
                try:
                    old_rc, _ = run_command(test_cmd, checkout_dir, scrubbed_env, timeout_s=test_timeout_s)
                    if old_rc != 0 or ran.is_file():
                        item["old_check_on_new_code"] = "passes" if old_rc == 0 else "fails"
                except subprocess.TimeoutExpired:
                    pass
                finally:
                    checkout_clean(checkout_dir, head_sha)
            if renamed:

                def started(sha: str, path_key: str, name_key: str) -> set:
                    """Run the tests of one commit and return the numbers of the renamed tests that started."""
                    ran = tmp_parent / "ran.txt"
                    ran.unlink(missing_ok=True)
                    try:
                        checkout_clean(checkout_dir, sha)
                        for path in dict.fromkeys(item[path_key] for item in renamed):
                            tests = {item[name_key]: str(n) for n, item in enumerate(renamed) if item[path_key] == path}
                            for name, label in tests.items():
                                target = checkout_dir / path
                                marked = mark_start_of_tests(target.read_bytes(), {name: label}, str(ran))
                                if marked is None:
                                    unmarked.add(label)
                                else:
                                    target.write_bytes(marked)
                        run_command(test_cmd, checkout_dir, scrubbed_env, timeout_s=test_timeout_s)
                    except subprocess.TimeoutExpired:
                        unmarked.update(str(n) for n in range(len(renamed)))
                    finally:
                        checkout_clean(checkout_dir, head_sha)
                    return set(ran.read_text(encoding="utf-8").split()) if ran.is_file() else set()

                unmarked: set = set()
                runs_now = started(head_sha, "path", "after")
                ran_before = started(base_sha, "base_path", "before") if len(runs_now) < len(renamed) else set()
                for n, item in enumerate(renamed):
                    label = str(n)
                    if label in runs_now:
                        item["status"] = "runs"
                    elif label not in unmarked:
                        item["status"] = "no_longer_runs" if label in ran_before else "never_ran"
            marker = str(tmp_parent / "ran.txt")

            def run_marked(sha: str, path: str, marked: Optional[Tuple[bytes, Dict[str, str]]]) -> Optional[Tuple[set, Dict[str, str]]]:
                """Run the tests of one commit with one marked file and return the labels they reached and all labels."""
                if marked is None:
                    return None
                Path(marker).unlink(missing_ok=True)
                try:
                    checkout_clean(checkout_dir, sha)
                    (checkout_dir / path).write_bytes(marked[0])
                    run_command(test_cmd, checkout_dir, scrubbed_env, timeout_s=test_timeout_s)
                except subprocess.TimeoutExpired:
                    return None
                finally:
                    checkout_clean(checkout_dir, head_sha)
                return set(Path(marker).read_text(encoding="utf-8").splitlines()) if Path(marker).is_file() else set(), marked[1]

            if test_edits:

                def reached(sha: str, use_old: bool) -> Optional[Tuple[set, Dict[str, str]]]:
                    """Run the edited tests of one commit and return the labels they reached and all labels."""
                    ran = tmp_parent / "ran.txt"
                    ran.unlink(missing_ok=True)
                    labels: Dict[str, str] = {}
                    try:
                        checkout_clean(checkout_dir, sha)
                        for item in test_edits:
                            marked = mark_checks(item["old"], item["new"], use_old, str(ran), item["path"])
                            if marked is None:
                                return None
                            (checkout_dir / item["base_path" if use_old else "path"]).write_bytes(marked[0])
                            labels.update(marked[1])
                        run_command(test_cmd, checkout_dir, scrubbed_env, timeout_s=test_timeout_s)
                    except subprocess.TimeoutExpired:
                        return None
                    finally:
                        checkout_clean(checkout_dir, head_sha)
                    return set(ran.read_text(encoding="utf-8").splitlines()) if ran.is_file() else set(), labels

                now = reached(head_sha, use_old=False)
                if now is not None and now[1]:
                    # The base run is only needed for checks that did not run now: did they run before?
                    before_run = reached(base_sha, use_old=True) if set(now[1]) - now[0] else (set(), {})
                    if before_run is not None:
                        problem = run_problem(before_run[0], now[0], now[1])
                        checks["edited_tests_only"] = {"accepted": problem is None, "why": problem or CHECKS_KEPT}
                elif now is not None and any(is_shared_file(item["path"]) for item in test_edits):
                    checks["edited_tests_only"] = {"accepted": True, "why": "the tests that use the shared file catch the same planted bugs"}
                elif now is not None:
                    checks["edited_tests_only"] = {"accepted": True, "why": "only comments or layout changed"}
            still_open: List[Dict[str, Any]] = []  # rewritten tests that the planted bugs have to settle
            for item in rewritten:
                old_file, new_file = old_version(item["base_path"]) or b"", read_blob(repo, head_sha, item["path"]) or b""
                problem = lost_check(old_file, new_file, item["after"])
                if problem:
                    item.update(status="failed", why=problem)
                elif rewritten.index(item) >= MAX_REWRITTEN:
                    item["why"] = f"the gate measures at most {MAX_REWRITTEN} tests with a new name and new code"
                else:
                    now = run_marked(head_sha, item["path"], mark_checks(old_file, new_file, False, marker, item["path"], item["after"]))
                    was: Tuple[set, Dict[str, str]] = (set(), {})
                    if now is None or not any(json.loads(label)[-1] == "end" for label in now[0]):
                        item["why"] = "the test command did not run it to its end"
                        continue
                    if set(now[1]) - now[0]:  # did these checks run before?
                        was_run = run_marked(base_sha, item["base_path"], mark_checks(old_file, new_file, True, marker, item["path"], item["after"]))
                        if was_run is None or not was_run[0]:
                            item["why"] = "the gate could not see which checks of the old test ran"
                            continue
                        was = was_run
                    problem = unrun_check(was[0], now[0], was[1], now[1])
                    if problem:
                        item.update(status="failed", why=problem)
                    elif new_expected_value(old_file, new_file, item["after"]):
                        if prove_expectations:
                            item.update(status="passed", why="it expects another value, which the task has to ask for")
                        else:
                            item["why"] = "it expects another value, and without a task file nothing shows that this is wanted"
                    else:
                        item["why"] = "planted bugs are turned off"
                        still_open.append(item)
            if check_base_test_regression:
                head_static_defs = count_static_test_defs(checkout_dir)
                head_summary = parse_test_summary(last_out)
                checks["test_count"] = {
                    "base_rc": base_rc,
                    "base_static_defs": base_static_defs,
                    "head_static_defs": head_static_defs,
                    "base_summary": base_summary,
                    "head_summary": head_summary,
                }
                # Informs only: equal counts can hide that one test started to run and another one stopped.
                moved = {path_a: path_b for _status, path_a, path_b in changed if path_b and is_test_path(path_a)}
                same_test = [(item["base_path"], item["before"], item["after"]) for item in renamed + rewritten]
                names = compare_listed_tests(base_full, full_out, base_summary, head_summary, moved, same_test)
                checks.update(names)
                checks["test_names_known"] = len(names) == 2
                if head_static_defs < base_static_defs:
                    reasons.append("test_count_regressed")
                if base_rc == 0:
                    if (
                        base_summary["total"] is not None
                        and head_summary["total"] is not None
                        and head_summary["total"] < base_summary["total"]
                    ) or (
                        base_summary["passed"] is not None
                        and head_summary["passed"] is not None
                        and head_summary["passed"] < base_summary["passed"]
                    ):
                        reasons.append("test_count_regressed")
                    if (
                        base_summary["skipped"] is not None
                        and head_summary["skipped"] is not None
                        and head_summary["skipped"] > base_summary["skipped"]
                    ):
                        reasons.append("skipped_test_increased")

            if enable_mutation:
                edited = [
                    {"path": path_b or path_a, "old": old_version(path_a), "new": read_blob(repo, head_sha, path_b or path_a)}
                    for status, path_a, path_b in changed
                    if is_test_path(path_a) and path_a.endswith(".py") and status[:1] in "MR"
                ]
                strength = compare_edited_tests(
                    checkout_dir,
                    [item for item in edited if item["old"] is not None and item["new"] is not None],
                    test_cmd,
                    scrubbed_env,
                    restore=lambda: checkout_clean(checkout_dir, head_sha),
                    time_budget_s=mutation_time_budget_s,
                    test_timeout_s=test_timeout_s,
                    seed=mutation_seed or secrets.token_hex(8),  # the author must not know in advance what will be broken
                    again=missed_bugs(previous_private_report),
                    # Without the earlier list a new random choice is made, so take more of them.
                    max_mutants=MAX_MUTANTS * (2 if (answer_to or {}).get("tests_that_catch_less") else 1),
                )
                if strength:
                    checks["test_strength"], private["test_strength"] = split_results(strength)
                if still_open:
                    pair_results = compare_edited_tests(
                        checkout_dir,
                        [
                            {"path": i["path"], "old": old_version(i["base_path"]), "new": read_blob(repo, head_sha, i["path"]), "tests": [i["after"]]}
                            for i in still_open
                        ],
                        test_cmd,
                        scrubbed_env,
                        restore=lambda: checkout_clean(checkout_dir, head_sha),
                        time_budget_s=mutation_time_budget_s,
                        test_timeout_s=test_timeout_s,
                        seed=mutation_seed or secrets.token_hex(8),
                    )
                    public, private["rewritten_tests"] = split_results(pair_results)
                    for item, outcome in zip(still_open, public):
                        item["status"], item["why"] = planted_bugs_result(outcome)
                        item["planted_bugs"] = {key: outcome[key] for key in ("status", "mutants_tested", "caught_by_old", "lost_count", "functions_checked_less")}
                # As with expected values: without an unattended caller the report lists it and nobody's PR starts to fail.
                if any(item["lost"] for item in strength):
                    if block_weaker_tests or prove_expectations or task_file is not None or answer_to is not None:
                        reasons.append("test_catches_less")
                    else:
                        checks.setdefault("warnings", []).append("an edited test catches fewer bugs than before")

            if prove_expectations:

                def run_old_tests(items: Sequence[Dict[str, Any]], whole_files: bool) -> str:
                    """Run old tests on the new code: `fails`, `not_run` (at least one never reached its end) or `passes`."""
                    ran = tmp_parent / "ran.txt"
                    ran.unlink(missing_ok=True)
                    labels: Dict[Tuple[str, str], str] = {}
                    for i in items:
                        labels.setdefault((i["path"], i["test"]), str(len(labels)))
                    try:
                        for path, base_path in dict.fromkeys((i["path"], i["base_path"]) for i in items):
                            tests = {test: label for (p, test), label in labels.items() if p == path}
                            old = old_version(base_path)
                            restored = old if whole_files else put_old_tests_back(old, read_blob(repo, head_sha, path), list(tests))
                            restored = mark_end_of_tests(restored, tests, str(ran)) if restored else None
                            if restored is None:
                                return "fails"
                            (checkout_dir / path).write_bytes(restored)
                        if run_command(test_cmd, checkout_dir, scrubbed_env, timeout_s=test_timeout_s)[0] != 0:
                            return "fails"
                        reached = set(ran.read_text(encoding="utf-8").split()) if ran.is_file() else set()
                        return "passes" if reached == set(labels.values()) else "not_run"
                    except subprocess.TimeoutExpired:
                        return "fails"
                    finally:
                        checkout_clean(checkout_dir, head_sha)

                # The whole old files first: they still have the helpers that the PR may have moved.
                together = run_old_tests(expectations, whole_files=True)
                by_test: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
                for item in expectations:
                    item["old_test_on_new_code"] = together
                    by_test.setdefault((item["path"], item["test"]), []).append(item)
                if together != "passes":
                    for group in list(by_test.values())[:MAX_OLD_CHECKS]:
                        outcome = run_old_tests(group, whole_files=False)
                        for item in group:
                            if together == "fails" or outcome == "passes":
                                item["old_test_on_new_code"] = outcome
                for item in expectations:
                    # Where the old test still passes, the PR only rewrote the test. A reworded check in a test that this
                    # command never runs shows no new result either. A new value does, whether the test ran or not.
                    status = item["old_test_on_new_code"]
                    item["open"] = status == "fails" or status == "not_run" and item["kind"] != "check_gone"
                # A test that lost a strict check protects less, even if the old one still passes today.
                if any(i["protection_lost"] and not i["open"] for i in expectations):
                    reasons.append("old_check_missing")
                open_items = [i for i in expectations if i["open"]]
                if open_items:
                    paths = list(dict.fromkeys(p for _status, a, b in changed for p in (a, b) if p))
                    sensitive, irreversible = sensitive_paths(paths, sensitive_path_globs), irreversible_paths(paths)
                    changed_lines, files = source_size(repo, base_sha, head_sha)
                    problem, results = judge(open_items, task, ruling, base_sha, author_model)
                    rehearsal_dir = tmp_parent / "rehearsal"
                    clone_isolated_repo(repo, rehearsal_dir, base_sha, head_sha)
                    rehearsal = rehearse_revert(rehearsal_dir, base_sha, head_sha, test_cmd, scrubbed_env, test_timeout_s)
                    if sensitive:
                        reasons.append("expected_change_in_sensitive_path")
                    if irreversible:
                        reasons.append("expected_change_not_reversible")
                    if changed_lines > max_expected_change_lines or len(files) > MAX_SOURCE_FILES:
                        reasons.append("expected_change_too_large")
                    if not rehearsal["ok"]:
                        reasons.append("revert_rehearsal_failed")
                    if problem:
                        reasons.append(problem)
                    checks["expected_change"] = {
                        "source_lines": changed_lines,
                        "source_files": len(files),
                        "sensitive_paths": sensitive,
                        "irreversible_paths": irreversible,
                        "revert_rehearsal": rehearsal,
                        "rulings": results,
                    }
                    # The merging system logs this, so that the change can be reverted alone. See auto_log.py.
                    checks["automatic_change"] = {"kind": "expected_result", "files": paths}

            changed_src_lines: Dict[str, List[int]] = {}
            if changed_source_files and mode in ("scoped_bugfix", "feature_tdd", "product_feature"):
                changed_src_lines = extract_changed_source_lines(
                    repo, base_sha, head_sha, extra_protected_paths=extra_protected_paths
                )
            if min_changed_line_coverage > 0 and changed_src_lines:
                changed_py_lines = {
                    rel: lns for rel, lns in changed_src_lines.items() if Path(rel).suffix.lower() == ".py"
                }
                if changed_py_lines:
                    cov = run_python_changed_line_coverage(
                        checkout_dir,
                        test_cmd,
                        scrubbed_env,
                        changed_py_lines,
                        timeout_s=test_timeout_s,
                    )
                    watched = cov.pop("watched", [])
                    checks["changed_line_coverage"] = cov
                    touched = {path for change in changed for path in change[1:] if path}
                    opened = [item for item in watched if item[0] == "opens" and item[2] in touched]
                    if opened:
                        reasons.append("secret_access")
                        checks["secret_access"] = [
                            {"path": by, "why": f"opened the credential file {what} while the tests ran", "commit": head_sha} for _, what, by in opened
                        ]
                    connections = [{"path": by, "to": what} for kind, what, by in watched if kind == "connects" and by in touched]
                    if connections:
                        checks["connections"] = connections
                    if cov["status"] == "timed_out":
                        review_reasons.append("coverage_not_measured")
                    if (
                        cov.get("measured")
                        and cov.get("total_lines", 0) > 0
                        and cov.get("coverage_ratio", 0.0) < min_changed_line_coverage
                    ):
                        reasons.append("changed_line_coverage_low")

            strict_coverage = checks.get("changed_line_coverage") or {}  # Python only
            changed_js_lines = {path: lines for path, lines in changed_src_lines.items() if Path(path).suffix.lower() in JS_SUFFIXES}
            if min_changed_line_coverage > 0 and changed_js_lines:
                js_coverage = run_js_changed_line_coverage(checkout_dir, test_cmd, scrubbed_env, changed_js_lines, timeout_s=test_timeout_s)
                checks["changed_line_coverage"] = combine(strict_coverage, js_coverage)
                # A new way to measure must not reject PRs that passed so far. It only helps to decide when a test is missing.
                if js_coverage["measured"] and js_coverage["coverage_ratio"] < min_changed_line_coverage:
                    text = ", ".join(f"{path}: {', '.join(map(str, lines))}" for path, lines in js_coverage["uncovered_by_file"].items())
                    checks.setdefault("warnings", []).append(f"the tests do not run these changed lines: {text}")

            if verify_base_revert and changed_source_files:
                revert_dir = tmp_parent / "base_revert"
                clone_isolated_repo(repo, revert_dir, base_sha, head_sha)
                checkout_clean(revert_dir, head_sha)
                for src_rel in dict.fromkeys(changed_source_files):
                    try:
                        run_git(revert_dir, ["cat-file", "-e", f"{base_sha}:{src_rel}"])
                        run_git(revert_dir, ["checkout", base_sha, "--", src_rel])
                    except Exception:
                        (revert_dir / src_rel).unlink(missing_ok=True)
                rev_rc, rev_out = run_command(test_cmd, revert_dir, scrubbed_env, timeout_s=test_timeout_s)
                checks["base_revert_rc"] = rev_rc
                if rev_rc == 0:
                    reasons.append("base_revert_did_not_fail")
                    checks["base_revert_output"] = rev_out[-1000:]
                else:
                    checks["base_revert_failures"] = parse_failed_tests(rev_out)
                if rev_rc != 0 and needs_failing_test:
                    # Mutants cannot test data and other languages. Putting back that file alone shows whether a test checks it.
                    for src_rel in [p for p in behaviour_files if not p.lower().endswith(".py")][:MAX_OLD_CHECKS]:
                        checkout_clean(revert_dir, head_sha)
                        old_file = read_blob(repo, base_sha, src_rel)
                        if old_file is None:
                            continue
                        (revert_dir / src_rel).parent.mkdir(parents=True, exist_ok=True)
                        (revert_dir / src_rel).write_bytes(old_file)
                        if run_command(test_cmd, revert_dir, scrubbed_env, timeout_s=test_timeout_s)[0] != 0:
                            checks.setdefault("files_checked_by_revert", []).append(src_rel)

            if enable_mutation and mode in ("test_only", "scoped_bugfix", "feature_tdd", "product_feature"):
                eff_targets = mutation_targets
                only_config_changed = False
                if not eff_targets and mode in ("scoped_bugfix", "feature_tdd", "product_feature") and changed_source_files:
                    code_changed = [p for p in dict.fromkeys(changed_source_files) if Path(p).suffix.lower() in CODE_SUFFIXES]
                    only_config_changed = not code_changed
                    eff_targets = code_changed or list(dict.fromkeys(changed_source_files))
                mut = run_mutation_check(
                    checkout_dir,
                    test_cmd,
                    scrubbed_env,
                    mutation_targets=eff_targets,
                    preferred_diff_text=diff_text,
                    changed_lines_by_file=changed_src_lines or None,
                    max_mutants=mutation_max_mutants,
                    time_budget_s=mutation_time_budget_s,
                    test_timeout_s=test_timeout_s,
                    extra_protected_paths=extra_protected_paths,
                )
                checks["mutation"] = mut
                no_mutant_on_change = bool(eff_targets) and mut["changed_line_mutants_tested"] == 0
                if mode == "scoped_bugfix" and (no_mutant_on_change or only_config_changed) and mut["mutants_killed"] == 0:
                    # Survivors outside the change, or in CI and config files, say nothing about the change itself.
                    review_reasons.append("mutation_inconclusive")
                elif mut["mutants_tested"] == 0 or mut["mutants_killed"] == 0:
                    reasons.append("mutation_not_killed")
                elif (
                    strict_coverage.get("measured")
                    and strict_coverage.get("total_lines", 0) > 0
                    and mut.get("changed_line_mutants_tested", 0) > 0
                    and mut.get("changed_line_mutants_killed", 0) == 0
                ):
                    reasons.append("changed_line_mutant_not_killed")
    finally:
        try:
            force_rmtree(tmp_parent)
        except OSError:
            pass

    if explain_test_gap:
        decide(
            explain_missing_test(
                behaviour_files, checks.get("changed_line_coverage"), checks.get("mutation"), min_changed_line_coverage
            ),
            "missing_companion_test",
        )
    elif needs_failing_test and behaviour_files:
        # The new test already failed without the change, so only the lines it leaves open matter here.
        gap = explain_missing_test(
            behaviour_files, checks.get("changed_line_coverage"), checks.get("mutation"), min_changed_line_coverage
        )
        coverage = checks.get("changed_line_coverage") or {}
        measured = coverage.get("measured") and coverage.get("total_lines", 0) > 0
        # A file the gate cannot measure stays open, even if another file's test is good.
        by_revert = checks.get("files_checked_by_revert") or []
        gap["files_without_proof"] = [p for p in gap["files_without_proof"] if p not in by_revert]
        unmeasured = [p for p in gap["files_without_proof"] if not p.lower().endswith(".py")]
        still_open = gap["lines_not_run_by_tests"] or gap["lines_run_but_not_checked"] or unmeasured
        if gap["outcome"] == NEEDS_REVIEW and measured and not still_open:
            gap.update(outcome=ACCEPTED, why="the new test fails without the change, and no requested line is left open")
        if gap["outcome"] == ACCEPTED and "mutation_inconclusive" in review_reasons:
            review_reasons.remove("mutation_inconclusive")  # no mutant fits the changed lines, but undoing them fails the test
        decide(gap, "missing_companion_test")

    if test_edits:
        compared = {item["path"]: item for item in checks.get("test_strength") or []}
        for item in test_edits if checks["edited_tests_only"]["accepted"] else []:
            result = compared.get(item["path"])
            # The check can stay and still test nothing, for example `result = 5` in place of a call.
            if result and result["lost_count"]:
                why = f"after the edit {item['path']} catches fewer planted bugs than before"
            elif (edited_tests(item["old"], item["new"]) or is_shared_file(item["path"]) and changes_code(item["old"], item["new"])) and not (result and result["caught_by_old"]):
                why = f"planted bugs could not show that {item['path']} still protects as much"
            else:
                continue
            checks["edited_tests_only"] = {"accepted": False, "why": why}
        if not checks["edited_tests_only"]["accepted"]:
            reasons.append("tautological_test")

    unproven = [item for item in renamed if item["status"] in ("not_measured", "no_longer_runs")]
    if unproven:  # a new name can also take a test out of the test command
        analysis["deleted_test_names"].extend(item["before"].rpartition(".")[2] for item in unproven)
        reasons.append("test_deleted")
    unproven = [item for item in rewritten if item["status"] == "not_measured"]
    if unproven:  # no second exam, so the old rule holds
        analysis["deleted_test_names"].extend(item["before"].rpartition(".")[2] for item in unproven)
        reasons.append("test_deleted")
    if any(item["status"] == "failed" for item in rewritten):
        reasons.append("renamed_test_weaker")

    # Informs only: which tests are gone, and whether the author named them in a commit message.
    kept = {
        f"{item['base_path']}::{item['before'].replace('.', '::')}"
        for item in renamed + rewritten
        if item["status"] not in ("not_measured", "no_longer_runs")
    }
    test_files = [
        (path_a, read_blob(repo, base_sha, path_a), read_blob(repo, head_sha, path_b or path_a) if is_test_path(path_b or path_a) else None)
        for status, path_a, path_b in changed
        if is_test_path(path_a) and not status.startswith("C")
    ]
    removed_tests, unmatched_notes = explain_removed_tests(
        [test for test in deleted_tests(test_files) if test not in kept],
        checks.get("no_longer_listed_tests", []),
        read_removal_notes(repo, base_sha, head_sha),
    )
    if removed_tests:
        checks["removed_tests"] = removed_tests
    if unmatched_notes:
        checks["removal_notes_without_match"] = unmatched_notes

    if no_test_ruling is not None and (reasons or review_reasons):
        if not {*reasons, *review_reasons} <= TEST_GAP_REASONS:
            outcome, why = NOT_APPLIED, "a missing test is not the only open point"
        else:
            paths = list(dict.fromkeys(p for _status, a, b in changed for p in (a, b) if p))
            task_text = load_task_text(repo, task_file, base_sha, head_sha) if task_file is not None else None
            outcome, why = judge_no_test(no_test_ruling, task_text, base_sha, head_sha, author_model)
            if outcome == CONFIRMED:
                problem = limit_problem(paths, source_size(repo, base_sha, head_sha), max_expected_change_lines, sensitive_path_globs)
                if problem is None:
                    copy_dir = Path(tempfile.mkdtemp(prefix="agent_pr_gate_"))
                    try:
                        clone_isolated_repo(repo, copy_dir / "repo", base_sha, head_sha)
                        problem = rehearse_revert(copy_dir / "repo", base_sha, head_sha, test_cmd, scrubbed_env, test_timeout_s)["problem"]
                    finally:
                        force_rmtree(copy_dir)
                if problem:
                    outcome, why = NEEDS_PERSON, problem
                else:
                    reasons, review_reasons = [], []
                    checks["automatic_change"] = {"kind": "no_test", "files": paths}
        checks["no_test"] = {"outcome": outcome, "why": why}
        if outcome == TEST_POSSIBLE:
            checks["no_test"]["suggested_test"] = no_test_ruling["suggested_test"]

    deduped_reasons = list(dict.fromkeys(reasons))
    deduped_review = [r for r in dict.fromkeys(review_reasons) if r not in deduped_reasons]
    return ValidationResult(
        approved=not deduped_reasons and not deduped_review,
        reasons=deduped_reasons,
        checks=checks,
        review_reasons=deduped_review,
        private=private,
    )
