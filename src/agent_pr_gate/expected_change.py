"""Decide without a person whether a PR may change what an existing test expects.

A second agent, the referee, answers what the result should be. It sees the task and the old test, never the
new code or the new test. This module writes the question and checks the answer. It calls no model.
"""

from __future__ import annotations

import ast
import hashlib
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .assertions import check_id, function_source
from .git_ops import git_env, read_blob, run_command, run_git
from .patterns import is_test_path, matches_any_glob
from .receipt import _git_succeeds, _path_in_repo

MAX_SOURCE_LINES = 60
MAX_SOURCE_FILES = 3
MIN_QUOTE_WORDS = 3
SENSITIVE_WORDS = frozenset(
    "acl auth authentication authorization billing checkout credential credentials delete deletion invoice invoices "
    "login money oauth password passwords pay payment payments payout permission permissions purge refund refunds "
    "role roles secret secrets wallet".split()
)
IRREVERSIBLE_WORDS = frozenset("migration migrations migrate alembic flyway liquibase".split())
IRREVERSIBLE_SUFFIXES = (".sql", ".prisma")
IRREVERSIBLE_NAMES = frozenset({"schema.rb", "schema.graphql"})
REFEREE_INSTRUCTIONS = [
    "For each question, say which value the check should expect once the task is done.",
    "Use only the task text and the old test. Do not look at the repository, the new code or the new test.",
    "Copy into `quote` the words of the task that say so, exactly as they are written.",
    "Write `expected` as a Python literal in a string, for example \"8\" or \"'done'\".",
    "If the task does not say it, set `expected` to null. Do not guess.",
]


def _words(path: str) -> set:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", path)
    return {word.lower() for word in re.split(r"[^A-Za-z0-9]+", spaced) if word}


def sensitive_paths(paths: Sequence[str], globs: Optional[Sequence[str]] = None) -> List[str]:
    """Return the paths where an expected result may not change without a person. `globs` replaces the word list."""
    if globs is None:
        return [p for p in paths if _words(p) & SENSITIVE_WORDS]
    return [p for p in paths if matches_any_glob(p, globs)]


def irreversible_paths(paths: Sequence[str]) -> List[str]:
    """Return paths whose effect stays after the commit is reverted, such as database migrations."""
    return [
        p
        for p in paths
        if _words(p) & IRREVERSIBLE_WORDS
        or p.lower().endswith(IRREVERSIBLE_SUFFIXES)
        or p.rsplit("/", 1)[-1].lower() in IRREVERSIBLE_NAMES
    ]


def load_task_text(repo: Path, task_file: Path | str, base_sha: str, head_sha: str) -> str:
    """Read the task from a place the PR cannot edit: the base commit when it is tracked, else the file itself."""
    path = Path(task_file)
    rel = _path_in_repo(repo, path)
    if rel is not None:
        base = read_blob(repo, base_sha, rel)
        if base is not None:
            return base.decode("utf-8")
        if _git_succeeds(repo, "cat-file", "-e", f"{head_sha}:{rel}"):
            raise ValueError("the PR itself adds the task file; keep the task where the PR cannot write")
    return path.read_text(encoding="utf-8")


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def referee_request(repo: Path, report: Mapping[str, Any], task: str) -> Dict[str, Any]:
    """Write the question for the referee. Everything in it comes from the task and the base commit."""
    checks = report.get("checks") or {}
    base_sha = (checks.get("receipt") or {}).get("base_sha")
    if not base_sha:
        raise ValueError("the report has no base commit")
    questions = [
        {
            "id": check_id(item["path"], item["test"], item["before"]),
            "test": item["test"],
            "old_check": item["before"],
            "old_test": function_source(read_blob(repo, base_sha, item["base_path"]), item.get("base_test", item["test"])),
        }
        for item in checks.get("changed_expectations") or []
        if item["kind"] == "expected_value" and item["exact"] and item.get("open")
    ]
    if not questions:
        raise ValueError("the report has no changed expected value to ask about")
    return {
        "base_sha": base_sha,
        "task_sha256": _digest(task),
        "task": task,
        "questions": questions,
        "instructions": REFEREE_INSTRUCTIONS,
        "answer_format": {
            "base_sha": base_sha,
            "task_sha256": _digest(task),
            "model": "<your model name>",
            "rulings": [{"id": "<question id>", "expected": "<literal or null>", "quote": "<words from the task>"}],
        },
    }


def _same_value(left: str, right: str) -> bool:
    try:
        a, b = ast.literal_eval(left), ast.literal_eval(right)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return False
    return type(a) is type(b) and repr(a) == repr(b)


def _ruling_problem(item: Mapping[str, Any], ruling: Optional[Mapping[str, Any]], task: str) -> Optional[str]:
    if item["kind"] == "check_gone":
        return "the old check is gone, so there is no new value to confirm"
    if item["kind"] == "test_data":
        return "a row of the test table changed, and the gate cannot compare that with a ruling"
    if not item["exact"] or len(item["new_expected"]) != 1:
        return "the new check has no single expected value to compare with a ruling"
    if ruling is None:
        return "the referee did not answer this question"
    expected, quote = ruling.get("expected"), ruling.get("quote")
    if not isinstance(expected, str):
        return "the referee found no answer in the task"
    if not isinstance(quote, str) or len(quote.split()) < MIN_QUOTE_WORDS:
        return "the referee gave no usable quote from the task"
    if " ".join(quote.split()) not in " ".join(task.split()):
        return "the quote is not in the task"
    if not _same_value(expected, item["new_expected"][0]):
        return f"the referee expects {expected}, the new test expects {item['new_expected'][0]}"
    return None


def judge(
    items: Sequence[Mapping[str, Any]],
    task: Optional[str],
    ruling: Optional[Mapping[str, Any]],
    base_sha: str,
    author_model: Optional[str] = None,
) -> Tuple[Optional[str], List[Dict[str, Any]]]:
    """Return (reason or None, one result for each changed check)."""
    no_question = [i for i in items if i["kind"] != "expected_value" or not i["exact"] or len(i["new_expected"]) != 1]
    if no_question:
        return "old_check_missing", [{"id": i["id"], "problem": _ruling_problem(i, None, "")} for i in no_question]
    if task is None or not ruling:
        problem = "no referee has answered yet" if ruling is None else "not reviewed: the referee gave no readable answer"
        return "expected_change_unconfirmed", [{"id": i["id"], "problem": problem} for i in items]
    model = str(ruling.get("model") or "").strip()
    general = None
    if ruling.get("base_sha") != base_sha or ruling.get("task_sha256") != _digest(task):
        general = "the ruling is for another base commit or another task text"
    elif author_model and (not model or model.lower() == author_model.strip().lower()):
        general = "the referee has to be another model than the author"
    rulings = ruling.get("rulings")
    by_id = {r.get("id"): r for r in rulings if isinstance(r, Mapping)} if isinstance(rulings, list) else {}
    results: List[Dict[str, Any]] = []
    for item in items:
        answer = by_id.get(item["id"])
        problem = general or _ruling_problem(item, answer, task)
        entry: Dict[str, Any] = {"id": item["id"], "problem": problem}
        if answer is not None:
            entry.update(expected=answer.get("expected"), quote=answer.get("quote"), model=model or None)
            if problem is None:
                entry["value_in_quote"] = item["new_expected"][0].strip("'\"") in str(answer.get("quote"))
        results.append(entry)
    return ("expected_change_refused" if any(r["problem"] for r in results) else None), results


def source_size(repo: Path, base_sha: str, head_sha: str) -> Tuple[int, List[str]]:
    """Return (changed lines, changed files) outside the tests. Moves count in full."""
    lines, files = 0, []
    for row in run_git(repo, ["diff", "--no-renames", "--numstat", "-z", base_sha, head_sha]).split("\0"):
        if row.count("\t") < 2:
            continue
        added, removed, path = row.split("\t", 2)
        if not is_test_path(path):
            files.append(path)
            lines += 0 if added == "-" else int(added) + int(removed)
    return lines, files


def rehearse_revert(
    checkout_dir: Path, base_sha: str, head_sha: str, test_cmd: Sequence[str] | str, env: Dict[str, str], timeout_s: int
) -> Dict[str, Any]:
    """Merge the PR onto the base in a copy, revert it, and run the old tests on the result."""

    def git(*args: str) -> subprocess.CompletedProcess:
        identity = ["-c", "user.name=agent-pr-gate", "-c", "user.email=agent-pr-gate@localhost", "-c", "commit.gpgsign=false"]
        return subprocess.run(
            ["git", "-C", str(checkout_dir), *identity, *args],
            capture_output=True,
            env=git_env(),
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    steps = (
        ("the base commit cannot be checked out", ("checkout", "--force", "--quiet", "--detach", base_sha)),
        ("the PR does not merge cleanly onto the base", ("merge", "--squash", "--quiet", head_sha)),
        ("the PR does not merge cleanly onto the base", ("commit", "--quiet", "--no-verify", "-m", "rehearsal")),
        ("the change cannot be reverted cleanly", ("revert", "--no-edit", "HEAD")),
    )
    for problem, args in steps:
        done = git(*args)
        if done.returncode != 0:
            return {"ok": False, "problem": problem, "output": (done.stdout + done.stderr)[-500:]}
    if git("rev-parse", "HEAD^{tree}").stdout != git("rev-parse", f"{base_sha}^{{tree}}").stdout:
        return {"ok": False, "problem": "after the revert the files differ from the base"}
    git("clean", "-fdq")
    try:
        rc, out = run_command(test_cmd, checkout_dir, env, timeout_s=timeout_s)
    except subprocess.TimeoutExpired:
        return {"ok": False, "problem": "the old tests ran out of time after the revert"}
    if rc != 0:
        return {"ok": False, "problem": "the old tests fail after the revert", "output": out[-500:]}
    return {"ok": True, "problem": None}
