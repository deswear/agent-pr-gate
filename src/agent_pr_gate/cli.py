from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from .gate import VALID_MODES, ValidationResult, snapshot_harness_hashes, validate_pr

__version__ = "0.1.1"


def render_markdown_summary(result: ValidationResult) -> str:
    """Render a concise Markdown summary suitable for GitHub Actions step summaries."""
    status = "APPROVED" if result.approved else "REJECTED"
    lines: List[str] = [
        f"## agent-pr-gate: {status}",
        "",
        f"- **Mode:** `{result.checks.get('mode', 'unknown')}`",
        f"- **Changed files:** `{len(result.checks.get('changed_files', []))}`",
        f"- **Diff lines:** `{result.checks.get('total_diff_lines', 0)}`",
    ]
    if result.reasons:
        lines.append(f"- **Rejection reasons:** {', '.join(f'`{r}`' for r in result.reasons)}")
    else:
        lines.append("- **Rejection reasons:** none")

    flaky = result.checks.get("flaky_runs")
    if flaky is not None:
        lines.append(f"- **Test runs (`flaky_runs`):** `{flaky}` ({result.checks.get('failure_kind', '')})")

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

    mut = result.checks.get("mutation")
    if isinstance(mut, dict):
        lines.append(
            f"- **Mutation testing:** `{mut.get('mutants_killed', 0)}/{mut.get('mutants_tested', 0)}` killed "
            f"(changed-line `{mut.get('changed_line_mutants_killed', 0)}/{mut.get('changed_line_mutants_tested', 0)}`)"
        )

    return "\n".join(lines) + "\n"


def _render_text_summary(result: ValidationResult) -> str:
    status = "APPROVED" if result.approved else "REJECTED"
    parts = [f"agent-pr-gate: {status} (mode={result.checks.get('mode', 'unknown')})"]
    if result.reasons:
        parts.append("reasons: " + ", ".join(result.reasons))
    if "flaky_runs" in result.checks:
        parts.append(f"flaky_runs: {result.checks['flaky_runs']}")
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
    val.add_argument("--locked-hashes", default=None, help="Path to JSON file of locked path->sha256 hashes")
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

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entrypoint returning 0 (approved/ok), 1 (rejected), or 2 (usage/input error)."""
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
        locked_hashes: Optional[Dict[str, str]] = None
        if args.locked_hashes:
            try:
                raw_locked = json.loads(Path(args.locked_hashes).read_text(encoding="utf-8"))
                if not isinstance(raw_locked, dict) or not all(
                    isinstance(k, str) and isinstance(v, str) for k, v in raw_locked.items()
                ):
                    raise ValueError("locked hashes JSON must be an object mapping file paths to SHA-256 strings")
                locked_hashes = raw_locked
            except Exception as exc:
                print(f"Failed to read --locked-hashes: {exc}", file=sys.stderr)
                return 2

        try:
            extra_secrets = _parse_secret_patterns(args.extra_secret_pattern)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2

        try:
            result = validate_pr(
                repo_path=args.repo,
                base_ref=args.base,
                head_ref=args.head,
                test_cmd=args.test_cmd,
                mode=args.mode,
                mutation_targets=args.mutation_target or None,
                flaky_runs=args.flaky_runs,
                max_diff_lines=args.max_diff_lines,
                locked_harness_hashes=locked_hashes,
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

        return 0 if result.approved else 1
