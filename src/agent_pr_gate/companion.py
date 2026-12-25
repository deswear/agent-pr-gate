from __future__ import annotations

import ast
import warnings
from pathlib import PurePosixPath
from typing import Optional

from .patterns import normalize_rel_path

DOC_SUFFIXES = {".md", ".rst", ".adoc"}
DOC_BASENAMES = {"authors", "changelog", "changes", "contributors", "copying", "license", "notice"}
DOC_DIRS = {"doc", "docs"}
DOC_DIR_SUFFIXES = {".gif", ".ipynb", ".jpeg", ".jpg", ".pdf", ".png", ".svg", ".txt", ".webp"}
VERSION_NAMES = {"__version__", "release", "version"}


def is_doc_path(path_str: str) -> bool:
    """Return True for prose files, and for images, notebooks and text files in a top-level docs folder."""
    path = PurePosixPath(normalize_rel_path(path_str).lower())
    if path.suffix in DOC_SUFFIXES or path.stem in DOC_BASENAMES and path.suffix in {"", ".txt"}:
        return True
    return len(path.parts) > 1 and path.parts[0] in DOC_DIRS and path.suffix in DOC_DIR_SUFFIXES


def _behaviour(source: bytes) -> str:
    """Dump a module's syntax tree without docstrings and without the value of a top-level version string."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # odd escapes in the checked code are not our output
        tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                node.body = node.body[1:]
    for stmt in tree.body:
        if (
            isinstance(stmt, ast.Assign)
            and all(isinstance(t, ast.Name) and t.id in VERSION_NAMES for t in stmt.targets)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        ):
            stmt.value.value = ""
    return ast.dump(tree)


def changes_behaviour(original: str, mutated: str) -> bool:
    """Return False for a Python mutant that proves nothing: broken syntax, or only a comment or docstring changed."""
    try:
        before = _behaviour(original.encode("utf-8"))
    except (SyntaxError, ValueError, RecursionError):
        return True
    try:
        return _behaviour(mutated.encode("utf-8")) != before
    except (SyntaxError, ValueError, RecursionError):
        return False


def needs_companion_test(path_str: str, base: Optional[bytes], head: Optional[bytes]) -> bool:
    """Return False when a change cannot alter behaviour: docs, or Python comments, docstrings and version."""
    if is_doc_path(path_str):
        return False
    if not path_str.lower().endswith(".py") or base is None or head is None:
        return True
    try:
        return _behaviour(base) != _behaviour(head)
    except (SyntaxError, ValueError, RecursionError):
        return True
