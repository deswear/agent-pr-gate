"""Find assertions in existing Python tests that were replaced by a weaker check of the same expression."""

from __future__ import annotations

import ast
import warnings
from collections import Counter
from typing import Any, Dict, Iterator, List, NamedTuple, Optional, Tuple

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
    if isinstance(expr, (ast.BoolOp, ast.UnaryOp, ast.Compare)):
        return None
    return PRESENCE, _subjects(expr), ()


def _checks(function: ast.AST) -> Iterator[Check]:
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
            yield Check(found[0], found[1], found[2], ast.unparse(node), node.lineno)


def _functions(source: bytes) -> Dict[str, ast.AST]:
    out: Dict[str, ast.AST] = {}

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                out[prefix + child.name] = child
            elif isinstance(child, ast.ClassDef):
                visit(child, f"{prefix}{child.name}.")

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # odd escapes in the checked code are not our output
        visit(ast.parse(source), "")
    return out


def _is_wider(old: Check, new: Check) -> bool:
    before, after = dict(old.tolerance), dict(new.tolerance)
    return any(
        after[key] > before[key] if key in WIDER_WHEN_LARGER else after[key] < before[key]
        for key in before.keys() & after.keys()
    )


def find_weakened_assertions(base: Optional[bytes], head: Optional[bytes]) -> List[Dict[str, Any]]:
    """Compare each test function that exists in both versions and list checks that became weaker."""
    if base is None or head is None:
        return []
    try:
        old_functions, new_functions = _functions(base), _functions(head)
    except (SyntaxError, ValueError, RecursionError):
        return []
    weakened: List[Dict[str, Any]] = []
    for name in old_functions.keys() & new_functions.keys():
        old_checks, new_checks = list(_checks(old_functions[name])), list(_checks(new_functions[name]))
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
