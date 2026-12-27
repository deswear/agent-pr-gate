"""Find the new version of a test whose name and code both changed, and say what its checks lost.

A test that is gone is a deleted test. If a new test in the same class looks like it, the gate compares the two like any
edited test, instead of rejecting the PR for the name.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from difflib import SequenceMatcher
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from . import assertions, edits
from .assertions import _functions, find_changed_expectations, find_renamed_tests, find_weakened_assertions, parse_quietly

MIN_SIMILARITY = 0.5
MAX_REWRITTEN = 5  # each one needs test runs of its own


def _is_test(name: str) -> bool:
    return name.rpartition(".")[2].startswith("test")


def _words(function: ast.AST) -> List[str]:
    return re.findall(r"\w+|[^\w\s]", "\n".join(ast.unparse(statement) for statement in function.body))  # type: ignore[attr-defined]


def _checked(function: ast.AST) -> Set[str]:
    """Return what a test checks: the compared expressions and the text of its other checks."""
    subjects = {subject for check in assertions._checks(function) for subject in check.subjects}
    return subjects | set(edits._texts(function))


def _literals(function: ast.AST) -> Counter:
    """Return the values that stand in a test, without its docstring."""
    body = function.body[ast.get_docstring(function) is not None :]  # type: ignore
    decorators = getattr(function, "decorator_list", [])
    return Counter(repr(n.value) for part in [*decorators, *body] for n in ast.walk(part) if isinstance(n, ast.Constant))


def pair_rewritten_tests(base: Optional[bytes], head: Optional[bytes]) -> List[Tuple[str, str]]:
    """Return (old name, new name) of tests that got a new name and new code, the most similar pairs first.

    Both have to be in the same class and check the same expression at least once. A pair only says what to compare: the new
    test still has to keep every check and every input of the old one.
    """
    if base is None or head is None:
        return []
    try:
        old, new = _functions(base), _functions(head)
        same = find_renamed_tests(base, head)
        gone = [name for name in old if _is_test(name) and name not in new and name not in dict(same)]
        added = [name for name in new if _is_test(name) and name not in old and name not in dict(same).values()]
        found: List[Tuple[float, str, str]] = []
        for before in gone:
            for after in added:
                if before.rpartition(".")[0] != after.rpartition(".")[0] or not _checked(old[before]) & _checked(new[after]):
                    continue
                matcher = SequenceMatcher(None, _words(old[before]), _words(new[after]), autojunk=False)
                # The two quick numbers are upper limits, and much cheaper in a file with many new tests.
                if min(matcher.real_quick_ratio(), matcher.quick_ratio()) >= MIN_SIMILARITY and matcher.ratio() >= MIN_SIMILARITY:
                    found.append((-matcher.ratio(), before, after))
    except (SyntaxError, ValueError, RecursionError):
        return []
    pairs: List[Tuple[str, str]] = []
    for _score, before, after in sorted(found):
        if not any(before == pair[0] or after == pair[1] for pair in pairs):  # one new test stands for one old test
            pairs.append((before, after))
    return pairs


def with_new_names(base: bytes, pairs: Sequence[Tuple[str, str]]) -> Optional[bytes]:
    """Return the old file with the new test names, so that both versions can be compared by name."""
    try:
        functions, lines = _functions(base), base.decode("utf-8").splitlines(keepends=True)
        for before, after in pairs:
            at = functions[before].lineno - 1  # type: ignore[attr-defined]
            old_name, new_name = before.rpartition(".")[2], after.rpartition(".")[2]
            lines[at] = re.sub(rf"\bdef(\s+){re.escape(old_name)}\b", rf"def\g<1>{new_name}", lines[at], count=1)
        renamed = "".join(lines).encode("utf-8")
        return renamed if {after for _before, after in pairs} <= _functions(renamed).keys() else None
    except (KeyError, SyntaxError, ValueError, RecursionError):
        return None


def lost_check(old: bytes, new: bytes, name: str) -> Optional[str]:
    """Return which protection of the old test is not in the new one, or None. `old` already has the new names."""
    before, after = _functions(old), _functions(new)
    if edits._skips(new) - edits._skips(old):
        return "a skip was added to the file"
    for item in find_weakened_assertions(old, new):
        if item["test"] == name:
            return f"a check is weaker: `{item['before']}` became `{item['after']}`"
    for item in find_changed_expectations(old, new):
        if item["test"] == name and item["kind"] != "expected_value":
            return f"an old check is gone: `{item['before']}`"
    compared = {check.text for check in assertions._checks(before[name])}
    kept = edits._texts(after[name])
    for text in edits._texts(before[name]) - kept:
        if text not in compared or text in kept:  # the others may have another wording, and were compared above
            return f"an old check is gone: `{text}`"

    expected = {value for item in find_changed_expectations(old, new) if item["test"] == name for value in item["old_expected"]}
    for value in _literals(before[name]) - _literals(after[name]):
        if value not in expected:
            return f"a value of the old test is gone: `{value[:60]}`"  # another input can be an easier one, or another test

    def helpers(functions: Mapping[str, ast.AST]) -> Counter:
        return sum((edits._texts(function) for name, function in functions.items() if not _is_test(name)), Counter())

    if helpers(before) - helpers(after):
        return "a helper in the file checks less than before"
    return None


def new_expected_value(old: bytes, new: bytes, name: str) -> bool:
    """Tell whether the new test expects another value than the old one."""
    return any(item["test"] == name for item in find_changed_expectations(old, new))


def unrun_check(old_ran: Set[str], new_ran: Set[str], old_labels: Mapping[str, str], new_labels: Mapping[str, str]) -> Optional[str]:
    """Return which check of the new test did not run although the old one ran, or None."""
    for label, meaning in new_labels.items():
        if label not in new_ran and label in old_ran:
            return meaning
        if label not in new_ran and label not in old_labels:
            return meaning.replace("no longer runs", "never runs")
    return None


def planted_bugs_result(result: Optional[Mapping[str, Any]]) -> Tuple[str, str]:
    """Return (status, why) of the comparison with planted bugs."""
    if result and result["lost_count"]:
        return "failed", "it catches fewer planted bugs than the old test"
    if not result or not result["caught_by_old"]:
        return "not_measured", "planted bugs could not show that it protects as much"
    return "passed", "it kept every check and caught the planted bugs that the old test caught"
