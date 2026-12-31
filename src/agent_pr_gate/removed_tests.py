"""List the tests that are gone after a change, and match them with the notes in which the author names and explains them.

A note is a line in a commit message of the PR: `Removes-test: tests/test_a.py::T::test_old - the format is gone`.
It is only a claim of the author. This informs, it does not change a decision.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .assertions import _functions
from .git_ops import run_git
from .patterns import extract_test_names

NOTE = re.compile(r"^Removes-test:[ \t]*(?:\"([^\"\n]+)\"|(\S+))[ \t]*[-:–—]*[ \t]*(.*(?:\n[ \t]+\S.*)*)", re.I | re.M)


def parse_removal_notes(message: str) -> List[Tuple[str, str]]:
    """Return (test name, reason) for each note in a commit message. The reason is empty when the author gave none."""
    return [(quoted or plain.rstrip(":,;").strip("`"), " ".join(reason.split())) for quoted, plain, reason in NOTE.findall(message)]


def read_removal_notes(repo: Path, base_sha: str, head_sha: str) -> List[Tuple[str, str, str]]:
    """Return (test name, reason, commit) from the commits of the PR, newest first."""
    log = run_git(repo, ["log", "--format=%x00%H%n%B", f"{base_sha}..{head_sha}"])
    parts = [part.partition("\n") for part in log.split("\0")[1:]]
    return [(name, reason, commit) for commit, _, message in parts for name, reason in parse_removal_notes(message)]


def _tests(path: str, source: Optional[bytes]) -> List[str]:
    if source is None:
        return []
    if path.endswith(".py"):
        try:
            names = [name for name in _functions(source) if name.rpartition(".")[2].startswith("test")]
            return [name.replace(".", "::") for name in names]
        except (SyntaxError, ValueError, RecursionError):
            pass
    return [name for line in source.decode("utf-8", errors="replace").splitlines() for name in extract_test_names(line)]


def deleted_tests(files: Sequence[Tuple[str, Optional[bytes], Optional[bytes]]]) -> List[str]:
    """Return the tests that no changed file has any more. `files` holds (old path, old content, new content)."""
    gone: List[Tuple[str, str]] = []
    added: List[str] = []
    for path, old, new in files:
        before, after = _tests(path, old), _tests(path, new)
        gone += [(path, name) for name in dict.fromkeys(before) if name not in after]
        added += [name for name in dict.fromkeys(after) if name not in before]
    found: List[str] = []
    for path, name in gone:
        if name in added:  # moved to another file; one new test stands for one old test
            added.remove(name)
        else:
            found.append(f"{path}::{name}")
    return found


def _parts(test: str) -> List[str]:
    """Split a name, without the row of a test table, so that unittest and pytest names can be compared."""
    bare = re.sub(r"^([^\[]+)\[.*\]$", r"\1", test)
    return [part for part in re.split(r"::|[./]", re.sub(r"\.py(?=::|$)", "", bare)) if part]


def _ends_with(long: List[str], short: List[str]) -> bool:
    return bool(short) and long[-len(short) :] == short


def explain_removed_tests(
    deleted: Sequence[str], not_in_run: Sequence[str], notes: Sequence[Tuple[str, str, str]]
) -> Tuple[List[Dict[str, Any]], List[Dict[str, str]]]:
    """Return the tests that are gone, each with its note if it has one, and the notes that fit no such test."""
    # The runner can start in a subfolder, so its name for a deleted test can be shorter than the path.
    left_out = [name for name in not_in_run if not any(_ends_with(_parts(test), _parts(name)) for test in deleted)]
    removed: List[Dict[str, Any]] = [
        {"test": test, "how": how, "declared": False, "reason": "", "commit": None}
        for how, tests in (("deleted", deleted), ("not_in_run", left_out))
        for test in tests
    ]
    unmatched: List[Dict[str, str]] = []
    for name, reason, commit in notes:
        wanted = _parts(name)
        fits = [item for item in removed if _parts(item["test"]) == wanted] or [
            item for item in removed if _ends_with(_parts(item["test"]), wanted) or _ends_with(wanted, _parts(item["test"]))
        ]
        if len({tuple(_parts(item["test"])) for item in fits}) == 1:
            for item in fits:
                if not item["declared"]:  # the newest note counts
                    item.update(declared=True, reason=reason, commit=commit)
        else:
            problem = "fits more than one missing test, so it explains none of them" if fits else "the gate does not see that this test is gone"
            unmatched.append({"name": name, "reason": reason, "commit": commit, "problem": problem})
    return removed, unmatched
