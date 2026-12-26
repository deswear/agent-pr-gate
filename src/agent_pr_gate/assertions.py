"""Find assertions in existing Python tests that were replaced by a weaker check of the same expression."""

from __future__ import annotations

import ast
import copy
import hashlib
import textwrap
import warnings
from collections import Counter
from typing import Any, Dict, Iterator, List, Mapping, NamedTuple, Optional, Sequence, Tuple

PRESENCE, PARTIAL, APPROXIMATE, EXACT = range(4)
STRENGTH_NAMES = {PRESENCE: "any value", PARTIAL: "part of the value", APPROXIMATE: "about the value", EXACT: "exact value"}

EXACT_CALLS = {
    "assertequal", "assertis", "assertdictequal", "assertlistequal", "assertsetequal", "asserttupleequal",
    "assertsequenceequal", "assertmultilineequal", "assertcountequal", "assert_equal", "assert_array_equal",
    "assert_frame_equal", "assert_series_equal",
}  # fmt: skip
APPROXIMATE_CALLS = {"assertalmostequal", "assert_almost_equal", "assert_array_almost_equal", "assert_allclose"}
PARTIAL_CALLS = {
    "assertin", "assertnotequal", "assertgreater", "assertgreaterequal", "assertless", "assertlessequal",
    "assertisinstance", "assertregex",
}  # fmt: skip
CLOSE_CALLS = {"isclose", "allclose"}
WIDER_WHEN_LARGER = {"rtol", "atol", "rel", "abs", "rel_tol", "abs_tol", "delta"}
WIDER_WHEN_SMALLER = {"places", "decimal"}


class Check(NamedTuple):
    strength: int
    subjects: Tuple[str, ...]
    tolerance: Tuple[Tuple[str, float], ...]
    text: str
    line: int
    expected: Tuple[str, ...]
    statement: Optional[ast.stmt]


def _call_name(node: ast.AST) -> str:
    if not isinstance(node, ast.Call):
        return ""
    return (node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")).lower()


def _subjects(*nodes: ast.AST) -> Tuple[str, ...]:
    """Return the compared expressions, leaving out literals, which are the expected values."""
    out: List[str] = []
    for node in nodes:
        try:
            ast.literal_eval(node)
        except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
            if _call_name(node) != "approx":
                out.append(ast.unparse(node))
                if _call_name(node) == "len" and len(node.args) == 1:  # type: ignore[attr-defined]
                    out.append(ast.unparse(node.args[0]))  # type: ignore[attr-defined]
    return tuple(out)


def _expected(node: ast.AST) -> Tuple[str, ...]:
    """Return the literals that an assertion compares with, as Python source."""
    if isinstance(node, ast.Assert):
        node = node.test
    if isinstance(node, ast.Call) and _call_name(node) == "asserttrue" and node.args:
        node = node.args[0]
    if isinstance(node, ast.Compare):
        sides: List[ast.AST] = [node.left, *node.comparators]
    else:
        sides = list(getattr(node, "args", [])[:2])
    out: List[str] = []
    for side in sides:
        if _call_name(side) == "approx" and side.args:  # type: ignore[attr-defined]
            side = side.args[0]  # type: ignore[attr-defined]
        try:
            ast.literal_eval(side)
        except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
            continue
        out.append(ast.unparse(side))
    return tuple(out)


def _tolerance(call: ast.AST) -> Tuple[Tuple[str, float], ...]:
    found = {}
    for keyword in getattr(call, "keywords", []):
        if keyword.arg in WIDER_WHEN_LARGER | WIDER_WHEN_SMALLER:
            value = getattr(keyword.value, "value", None)
            if isinstance(value, (int, float)):
                found[keyword.arg] = float(value)
    return tuple(sorted(found.items()))


def _classify(expr: ast.AST) -> Optional[Tuple[int, Tuple[str, ...], Tuple[Tuple[str, float], ...]]]:
    """Return (strength, compared expressions, tolerance) of a condition that a test asserts."""
    if isinstance(expr, ast.Compare) and len(expr.ops) == 1:
        left, right, op = expr.left, expr.comparators[0], expr.ops[0]
        for side in (left, right):
            if _call_name(side) == "approx":
                return APPROXIMATE, _subjects(left, right), _tolerance(side)
        if isinstance(op, ast.IsNot) and isinstance(right, ast.Constant) and right.value is None:
            return PRESENCE, _subjects(left), ()
        limit = getattr(right, "value", None)
        if _call_name(left) == "len" and (isinstance(op, ast.Gt) and limit == 0 or isinstance(op, ast.GtE) and limit == 1):
            return PRESENCE, _subjects(left), ()  # the same check as `assert x`
        if isinstance(op, (ast.Eq, ast.Is)):
            return EXACT, _subjects(left, right), ()
        return PARTIAL, _subjects(left, right), ()
    name = _call_name(expr)
    if name in CLOSE_CALLS or name == "all" and expr.args and _call_name(expr.args[0]) in CLOSE_CALLS:  # type: ignore[attr-defined]
        call = expr if name in CLOSE_CALLS else expr.args[0]  # type: ignore[attr-defined]
        return APPROXIMATE, _subjects(*call.args[:2]), _tolerance(call)  # type: ignore[attr-defined]
    if name == "isinstance":
        return PARTIAL, _subjects(*expr.args[:1]), ()  # type: ignore[attr-defined]
    if isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.Or):
        parts = [found for found in map(_classify, expr.values) if found]
        subjects = tuple(dict.fromkeys(name for found in parts for name in found[1]))
        return min([PARTIAL, *(found[0] for found in parts)]), subjects, ()  # `x == 7 or x == 8` accepts more than one value
    if isinstance(expr, (ast.BoolOp, ast.UnaryOp, ast.Compare)):
        return None
    return PRESENCE, _subjects(expr), ()


def _checks(function: ast.AST) -> Iterator[Check]:
    statements = {
        id(part): stmt for stmt in ast.walk(function) if isinstance(stmt, (ast.Assert, ast.Expr)) for part in ast.walk(stmt)
    }
    for node in ast.walk(function):
        found = None
        if isinstance(node, ast.Assert):
            found = _classify(node.test)
        elif isinstance(node, ast.Call):
            name, args = _call_name(node), node.args
            if name == "asserttrue" and args:
                found = _classify(args[0])
            elif name == "assertisnotnone" and args:
                found = PRESENCE, _subjects(args[0]), ()
            elif name in EXACT_CALLS:
                found = EXACT, _subjects(*args[:2]), ()
            elif name in APPROXIMATE_CALLS:
                found = APPROXIMATE, _subjects(*args[:2]), _tolerance(node)
            elif name in PARTIAL_CALLS:
                found = PARTIAL, _subjects(*args[:2]), ()
        if found and found[1]:
            yield Check(found[0], found[1], found[2], ast.unparse(node), node.lineno, _expected(node), statements.get(id(node)))


def parse_quietly(source: bytes | str) -> ast.Module:
    """Parse Python without the warnings about odd escapes: the checked code is not our output."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return ast.parse(source)


def _functions(source: bytes) -> Dict[str, ast.AST]:
    out: Dict[str, ast.AST] = {}

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                out[prefix + child.name] = child
            elif isinstance(child, ast.ClassDef):
                visit(child, f"{prefix}{child.name}.")

    visit(parse_quietly(source), "")
    return out


def _both_versions(base: Optional[bytes], head: Optional[bytes]) -> Iterator[Tuple[str, ast.AST, ast.AST]]:
    """Yield (name, old function, new function) for each function that exists in both versions."""
    if base is None or head is None:
        return
    try:
        old, new = _functions(base), _functions(head)
    except (SyntaxError, ValueError, RecursionError):
        return
    for name in sorted(old.keys() & new.keys()):
        yield name, old[name], new[name]


def _without_name(function: ast.AST) -> str:
    """Dump a test with its decorators and arguments, but without its name and docstring."""
    nameless = copy.copy(function)
    nameless.name = "_"  # type: ignore[attr-defined]
    if ast.get_docstring(function, clean=False) is not None:  # type: ignore[arg-type]
        nameless.body = function.body[1:]  # type: ignore[attr-defined]
    return ast.dump(nameless)


def find_renamed_tests(base: Optional[bytes], head: Optional[bytes]) -> List[Tuple[str, str]]:
    """Return (old name, new name) of the tests that got another name in the same class and nothing else.

    A test whose code changed as well is not in the list, so it still counts as deleted.
    """
    if base is None or head is None:
        return []
    try:
        old, new = _functions(base), _functions(head)
        free: Dict[Tuple[str, str], List[str]] = {}
        for name in new:
            scope, _, bare = name.rpartition(".")
            if name not in old and bare.startswith("test_"):
                free.setdefault((scope, _without_name(new[name])), []).append(name)
        renamed: List[Tuple[str, str]] = []
        for name in old:
            scope, _, bare = name.rpartition(".")
            if name not in new and bare.startswith("test_"):
                same = free.get((scope, _without_name(old[name])))
                if same:  # one new test stands for one old test
                    renamed.append((name, same.pop(0)))
        return renamed
    except (SyntaxError, ValueError, RecursionError):
        return []


def only_renames(base: Optional[bytes], head: Optional[bytes]) -> bool:
    """Tell whether new test names are the only change in a test file."""
    renamed = dict(find_renamed_tests(base, head))
    if not renamed:
        return False

    def shape(source: bytes, names: Mapping[str, str]) -> str:
        tree = parse_quietly(source)

        def visit(node: ast.AST, prefix: str) -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    child.name = names.get(prefix + child.name, prefix + child.name).rpartition(".")[2]
                    if ast.get_docstring(child, clean=False) is not None:
                        child.body = child.body[1:]
                elif isinstance(child, ast.ClassDef):
                    visit(child, f"{prefix}{child.name}.")

        visit(tree, "")
        return ast.dump(tree)

    return shape(base or b"", renamed) == shape(head or b"", {})


def mark_start_of_tests(source: bytes, tests: Mapping[str, str], marker: str) -> Optional[bytes]:
    """Make each test write its label to the file `marker` when it starts, or return None if that is not possible."""
    try:
        for name, label in tests.items():
            first = _functions(source)[name].body[0]  # type: ignore[attr-defined]
            at = min([first.lineno, *(d.lineno for d in getattr(first, "decorator_list", []))])
            lines = source.decode("utf-8").splitlines(keepends=True)
            indent = lines[at - 1][: len(lines[at - 1]) - len(lines[at - 1].lstrip())]
            if len(indent.encode("utf-8")) != first.col_offset:
                return None  # the test stands on one line
            lines.insert(at - 1, f"{indent}with open({marker!r}, 'a', encoding='utf-8') as _marker: _marker.write({label + chr(10)!r})\n")
            source = "".join(lines).encode("utf-8")
            _functions(source)
    except (KeyError, SyntaxError, ValueError, RecursionError):
        return None
    return source


def _is_wider(old: Check, new: Check) -> bool:
    before, after = dict(old.tolerance), dict(new.tolerance)
    return any(
        after[key] > before[key] if key in WIDER_WHEN_LARGER else after[key] < before[key]
        for key in before.keys() & after.keys()
    )


def find_weakened_assertions(base: Optional[bytes], head: Optional[bytes]) -> List[Dict[str, Any]]:
    """Compare each test function that exists in both versions and list checks that became weaker."""
    weakened: List[Dict[str, Any]] = []
    for name, old_function, new_function in _both_versions(base, head):
        old_checks, new_checks = list(_checks(old_function)), list(_checks(new_function))
        kept = Counter(check.text for check in old_checks) & Counter(check.text for check in new_checks)
        removed = [check for check in old_checks if check.text not in kept]
        added = [check for check in new_checks if check.text not in kept]
        for old in removed:
            same = [check for check in new_checks if set(old.subjects) & set(check.subjects)]
            if any(check.strength > old.strength for check in same):
                continue
            if any(check.strength == old.strength and not _is_wider(old, check) for check in same):
                continue  # still checked as strictly, for example with another expected value
            weaker = [check for check in same if check in added]
            if weaker:
                new = max(weaker, key=lambda check: check.strength)
                weakened.append(
                    {
                        "test": name,
                        "line": new.line,
                        "before": old.text,
                        "after": new.text,
                        "why": "wider tolerance"
                        if new.strength == old.strength
                        else f"checked the {STRENGTH_NAMES[old.strength]}, now {STRENGTH_NAMES[new.strength]}",
                    }
                )
    return sorted(weakened, key=lambda item: item["line"])


def check_id(path: str, test: str, before: str) -> str:
    """Name one old check, so that a request, a report and a ruling can refer to it."""
    return hashlib.sha256("\0".join((path, test, before)).encode("utf-8")).hexdigest()[:16]


def _table_rows(function: ast.AST) -> Counter:
    """Return the literal rows in the decorators of a test, for example the cases of `parametrize`."""
    rows: Counter = Counter()
    for decorator in getattr(function, "decorator_list", []):
        for arg in getattr(decorator, "args", []):
            if isinstance(arg, (ast.List, ast.Tuple, ast.Set)):
                rows.update(ast.unparse(row) for row in arg.elts)
    return rows


def find_changed_expectations(base: Optional[bytes], head: Optional[bytes]) -> List[Dict[str, Any]]:
    """List old checks that are as strict as before with another expected value, or that are gone."""
    weakened = {(item["test"], item["before"]) for item in find_weakened_assertions(base, head)}
    out: List[Dict[str, Any]] = []
    for name, old_function, new_function in _both_versions(base, head):
        new_checks = list(_checks(new_function))
        texts = Counter(check.text for check in new_checks)
        for old in _checks(old_function):
            if texts[old.text]:
                texts[old.text] -= 1
                continue
            if (name, old.text) in weakened:
                continue
            same = [check for check in new_checks if check.subjects == old.subjects and check.strength >= old.strength]
            if any(set(old.expected) <= set(check.expected) for check in same):
                continue  # the same check, written in another way
            new = same[0] if same else None
            strict = [sum(c.strength >= old.strength for c in checks) for checks in (_checks(old_function), new_checks)]
            out.append(
                {
                    "kind": "expected_value" if new else "check_gone",
                    "test": name,
                    "line": new.line if new else getattr(new_function, "lineno", 1),
                    "before": old.text,
                    "after": new.text if new else None,
                    "old_expected": list(old.expected),
                    "new_expected": list(new.expected) if new else [],
                    "exact": bool(new and new.strength >= APPROXIMATE),
                    "protection_lost": new is None and strict[1] < strict[0],
                }
            )
        old_rows, new_rows = _table_rows(old_function), _table_rows(new_function)
        for row in (old_rows - new_rows).keys():
            out.append(
                {
                    "kind": "test_data",
                    "test": name,
                    "line": getattr(new_function, "lineno", 1),
                    "before": row,
                    "after": None,
                    "old_expected": [],
                    "new_expected": [],
                    "exact": False,
                    "protection_lost": sum(new_rows.values()) < sum(old_rows.values()),
                }
            )
    return sorted(out, key=lambda item: item["line"])


def put_old_check_back(base: bytes, head: bytes, item: Mapping[str, Any]) -> Optional[bytes]:
    """Return the new test file with one weakened check replaced by the old one, or None if that is not possible."""
    for name, old_function, new_function in _both_versions(base, head):
        if name != item["test"]:
            continue
        old = next((c.statement for c in _checks(old_function) if c.text == item["before"] and c.statement), None)
        new = next((c.statement for c in _checks(new_function) if c.text == item["after"] and c.statement), None)
        if old is None or new is None:
            return None
        lines = head.decode("utf-8").splitlines(keepends=True)
        first, last = new.lineno - 1, new.end_lineno or new.lineno
        indent = lines[first][: len(lines[first]) - len(lines[first].lstrip())]
        if len(indent.encode("utf-8")) != new.col_offset:
            return None  # another statement stands on the same line
        lines[first:last] = [textwrap.indent(ast.unparse(old), indent) + "\n"]
        return "".join(lines).encode("utf-8")
    return None


def put_old_tests_back(base: Optional[bytes], head: Optional[bytes], tests: Sequence[str]) -> Optional[bytes]:
    """Return the new test file with whole test functions replaced by their old versions, or None if that fails."""
    if base is None or head is None:
        return None
    try:
        old_lines = base.decode("utf-8").splitlines(keepends=True)
        for name in dict.fromkeys(tests):
            old, new = _functions(base)[name], _functions(head)[name]
            old_first, new_first = (min([f.lineno, *(d.lineno for d in f.decorator_list)]) - 1 for f in (old, new))  # type: ignore[attr-defined]
            block = textwrap.dedent("".join(old_lines[old_first : old.end_lineno]))  # type: ignore[attr-defined]
            lines = head.decode("utf-8").splitlines(keepends=True)
            indent = " " * new.col_offset  # type: ignore[attr-defined]
            lines[new_first : new.end_lineno] = [textwrap.indent(block, indent).rstrip("\n") + "\n"]  # type: ignore[attr-defined]
            head = "".join(lines).encode("utf-8")
            _functions(head)
    except (KeyError, SyntaxError, ValueError, RecursionError):
        return None
    return head


def mark_end_of_tests(source: bytes, tests: Mapping[str, str], marker: str) -> Optional[bytes]:
    """Make each test write its label to the file `marker` when it reaches its end, so a test that never ran shows."""
    try:
        for name, label in tests.items():
            last = _functions(source)[name].body[-1]  # type: ignore[attr-defined]
            lines = source.decode("utf-8").splitlines(keepends=True)
            first = lines[last.lineno - 1]
            indent = first[: len(first) - len(first.lstrip())]
            if len(indent.encode("utf-8")) != last.col_offset:
                return None  # another statement stands on the same line
            lines[last.end_lineno - 1] = lines[last.end_lineno - 1].rstrip("\r\n") + "\n"
            lines.insert(last.end_lineno, f"{indent}with open({marker!r}, 'a', encoding='utf-8') as _marker: _marker.write({label + chr(10)!r})\n")
            source = "".join(lines).encode("utf-8")
            _functions(source)
    except (KeyError, SyntaxError, ValueError, RecursionError):
        return None
    return source


def still_checked(head: Optional[bytes], test: str, before: str) -> bool:
    """Tell whether a test still checks the expression of an old check, at least as strictly."""
    if head is None:
        return False
    try:
        function = _functions(head).get(test)
        old = next(iter(_checks(ast.parse(before))), None)
    except (SyntaxError, ValueError, RecursionError):
        return False
    if function is None:
        return False
    if old is None:
        return before in _table_rows(function)  # a row of a test table
    return any(
        check.subjects == old.subjects
        and (check.strength > old.strength or check.strength == old.strength and not _is_wider(old, check))
        for check in _checks(function)
    )


def function_source(source: Optional[bytes], test: str) -> str:
    """Return the source of one test function, with its decorators."""
    function = _functions(source or b"").get(test)
    return ast.unparse(function) if function is not None else ""
