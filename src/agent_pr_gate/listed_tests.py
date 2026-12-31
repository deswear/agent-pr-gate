"""Compare by name which tests ran before and after a change, from the verbose output (`-v`) of unittest or pytest."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Sequence, Tuple

SKIPPED = {"skipped", "expected failure", "SKIPPED", "XFAIL"}


def parse_listed_tests(output: str) -> Dict[str, bool]:
    """Return every test that the output names, and whether it ran (True) or was skipped or expected to fail (False)."""
    text = output or ""
    listed: Dict[str, bool] = {}
    for name, where, status in re.findall(
        r"^(\S+) \(([^)\n]+)\)(?:\n[^\n]*?)? \.\.\. (ok$|FAIL$|ERROR$|unexpected success$|skipped\b|expected failure$)", text, re.M
    ):
        # before Python 3.11 the brackets hold only the class
        listed[where if where.endswith(f".{name}") else f"{where}.{name}"] = status not in SKIPPED
    for name, status in re.findall(r"^(\S+?::.+?) (PASSED|FAILED|ERROR|XPASS|SKIPPED|XFAIL)\b", text, re.M):
        listed[name] = status not in SKIPPED
    return listed


def parse_skipped_tests(output: str) -> List[str]:
    """Name the skipped and expected-to-fail tests in the verbose output."""
    return [name for name, ran in parse_listed_tests(output).items() if not ran]


def new_name(test: str, moved: Dict[str, str], renamed: Sequence[Tuple[str, str, str]]) -> str:
    """Return the name that a base test should have after the change.

    `moved` maps old to new test files, `renamed` holds (old file, old test, new test) such as ("tests/test_a.py", "T.test_a", "T.test_b").
    """
    if "::" in test:
        path, _, rest = test.partition("::")
        bare, bracket, row = rest.partition("[")
        for old_path, before, after in renamed:
            if path == old_path and bare == before.replace(".", "::"):
                bare = after.replace(".", "::")
                break
        return f"{moved.get(path, path)}::{bare}{bracket}{row}"
    for old_path in dict.fromkeys([*(path for path, _, _ in renamed), *moved]):
        parts = old_path.removesuffix(".py").split("/")
        for cut in range(len(parts)):  # the module name starts at the folder that the runner started from
            module = ".".join(parts[cut:])
            if not test.startswith(f"{module}."):
                continue
            rest = test[len(module) + 1 :]
            rest = next((after for path, before, after in renamed if path == old_path and rest == before), rest)
            new_module = ".".join(moved.get(old_path, old_path).removesuffix(".py").split("/")[cut:])
            return f"{new_module}.{rest}"
    return test


def compare_listed_tests(
    base_output: str,
    head_output: str,
    base_summary: Dict[str, Any],
    head_summary: Dict[str, Any],
    moved: Dict[str, str],
    renamed: Sequence[Tuple[str, str, str]],
) -> Dict[str, List[str]]:
    """Name the tests that are skipped now but were not before, and those that ran before and are not listed any more.

    Equal counts can hide both. A key is missing when an output does not name as many tests as the runner counted,
    because then nothing is known.
    """
    base, head = parse_listed_tests(base_output), parse_listed_tests(head_output)
    follow = {name: new_name(name, moved, renamed) for name in base}
    found: Dict[str, List[str]] = {}
    was_skipped = {follow[name] for name, ran in base.items() if not ran}
    now_skipped = [name for name, ran in head.items() if not ran]
    if list(base.values()).count(False) == base_summary["skipped"] and len(now_skipped) == head_summary["skipped"]:
        found["newly_skipped_tests"] = [name for name in now_skipped if name not in was_skipped]
    if len(base) == base_summary["total"] and len(head) == head_summary["total"]:
        found["no_longer_listed_tests"] = [name for name, ran in base.items() if ran and name not in head and follow[name] not in head]
    return found
