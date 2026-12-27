"""Decide whether a PR that only edits tests, without a new assertion line, left their checks alone."""

from __future__ import annotations

import ast
import json
from collections import Counter
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .assertions import _functions, find_changed_expectations, find_renamed_tests, find_weakened_assertions, parse_quietly
from .strength import edited_tests, is_shared_file

ERROR_CHECKS = {"raises", "warns", "deprecated_call", "fail"}
HELPER_PREFIXES = ("check", "expect", "verify")
SKIPS = {"skip", "skipif", "skipunless", "skiptest", "importorskip", "xfail", "expectedfailure"}
CHECKS_KEPT = "every edited test ran to its end and kept its checks"


def _name(node: ast.AST) -> str:
    return (node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")).lower()


def _checks(node: ast.AST, helpers: bool = True) -> List[ast.AST]:
    """Return the asserts and the calls that can fail a test. `helpers` adds calls that only look like one by name."""

    def is_check(part: ast.AST) -> bool:
        if isinstance(part, ast.Assert):
            return True
        name = _name(part.func).lstrip("_") if isinstance(part, ast.Call) else ""
        return name in ERROR_CHECKS or name.startswith("assert") or helpers and name.startswith(HELPER_PREFIXES)

    return [part for part in ast.walk(node) if is_check(part)]


def _texts(node: ast.AST) -> Counter:
    return Counter(ast.unparse(part) for part in _checks(node))


def _skips(source: bytes) -> Counter:
    return Counter(_name(n) for n in ast.walk(parse_quietly(source)) if isinstance(n, (ast.Name, ast.Attribute)) and _name(n) in SKIPS)


def changes_code(old: bytes, new: bytes) -> bool:
    """Tell whether an edit changes more than comments and layout."""
    return ast.dump(parse_quietly(old)) != ast.dump(parse_quietly(new))


def edit_problem(files: Sequence[Mapping[str, Any]]) -> Optional[str]:
    """Return why these edits cannot count as harmless, or None. Each file has `path`, `old` and `new` bytes."""
    for item in files:
        path, old, new = item["path"], item["old"], item["new"]
        if not path.endswith(".py") or old is None or new is None:
            return f"the gate can only compare Python test files that already existed, not {path}"
        try:
            old_tree, new_tree = parse_quietly(old), parse_quietly(new)
            if not changes_code(old, new):
                continue  # comments or layout
            before, after = _functions(old), _functions(new)
            if _skips(new) - _skips(old):
                return f"a skip was added in {path}"
            renamed = dict(find_renamed_tests(old, new))
            for name, function in after.items():
                is_new = name not in before and name not in renamed.values()
                if is_new and name.rsplit(".", 1)[-1].startswith("test") and not _checks(function, helpers=False):
                    return f"a new test has no check: {name} in {path}"
            pairs = [(before[name], after.get(renamed.get(name, name))) for name in before]
            gone = any(function is None or _texts(was) - _texts(function) for was, function in pairs)
            if gone or _texts(old_tree) - _texts(new_tree) or find_weakened_assertions(old, new) or find_changed_expectations(old, new):
                return f"a check changed or is gone in {path}"
            if not edited_tests(old, new) and not is_shared_file(path):  # those are measured through the tests that use them
                return f"no test of its own shows what the edit in {path} does"
        except (SyntaxError, ValueError, RecursionError):
            return f"{path} cannot be read as Python"
    return None


def mark_checks(
    old: bytes, new: bytes, use_old: bool, marker: str, prefix: str, only: Optional[str] = None
) -> Optional[Tuple[bytes, Dict[str, str]]]:
    """Make the edited tests write to the file `marker` before each check and at their end.

    Returns the marked old or new file and {label: what it stands for}, or None if a line cannot be marked. A check has the
    same label in both versions. `only` limits this to one test that has the same name in both.
    """
    renamed = dict(find_renamed_tests(old, new))
    source = old if use_old else new
    functions = _functions(source)
    names = {name: name if use_old else renamed.get(name, name) for name in edited_tests(old, new)}
    if only is not None:
        names = {only: only}
    elif not use_old:
        known = {*_functions(old), *renamed.values()}
        names.update({name: name for name in functions if name not in known and name.rsplit(".", 1)[-1].startswith("test")})
    lines = source.decode("utf-8").splitlines(keepends=True)
    labels: Dict[str, str] = {}
    inserts: List[Tuple[int, int, str, str]] = []  # line index, order at that index, indent, label

    def add(statement: ast.stmt, at_end: bool, label: str) -> bool:
        first = min([statement.lineno, *(d.lineno for d in getattr(statement, "decorator_list", []))])
        text = lines[first - 1]
        indent = text[: len(text) - len(text.lstrip())]
        if len(indent.encode("utf-8")) != statement.col_offset:
            return False  # another statement stands on the same line
        inserts.append((statement.end_lineno or first, 0, indent, label) if at_end else (first - 1, 1, indent, label))
        return True

    for original, name in names.items():
        function = functions[name]
        label = json.dumps([prefix, original, "end"])
        labels[label] = f"{name} did not run to the end"
        if not add(function.body[-1], True, label):  # type: ignore[attr-defined]
            return None
        owner = {}
        for statement in ast.walk(function):  # outer statements come first, so the innermost one stays
            if isinstance(statement, ast.stmt):
                owner.update({id(part): statement for part in ast.walk(statement)})
        seen: Counter = Counter()
        for check in _checks(function):
            text = ast.unparse(check)
            seen[text] += 1
            label = json.dumps([prefix, original, text, seen[text]])
            labels[label] = f"{name} no longer runs `{text}`"
            if owner[id(check)] is function or not add(owner[id(check)], False, label):
                return None
    for index, _order, indent, label in sorted(inserts, key=lambda entry: entry[:2], reverse=True):
        if index == len(lines) and lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines.insert(index, f"{indent}with open({marker!r}, 'a', encoding='utf-8') as _marker: _marker.write({label + chr(10)!r})\n")
    marked = "".join(lines).encode("utf-8")
    try:
        parse_quietly(marked)
    except (SyntaxError, ValueError, RecursionError):
        return None
    return marked, labels


def run_problem(old_ran: Set[str], new_ran: Set[str], new_labels: Mapping[str, str]) -> Optional[str]:
    """Return which test or check stopped running, or None."""
    for label, meaning in new_labels.items():
        if label not in new_ran and (json.loads(label)[-1] == "end" or label in old_ran):
            return meaning
    return None
