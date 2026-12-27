from __future__ import annotations

import ast
import json
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .git_ops import split_command

_PY_DIFF_COV_HARNESS = r"""
import json, os, runpy, sys

mod_name = sys.argv[1]
target_rels = json.loads(sys.argv[2])
mod_args = sys.argv[3:]
cwd = os.getcwd()
norm_to_rel = {}
for rel in target_rels:
    abs_p = os.path.normcase(os.path.realpath(os.path.join(cwd, rel)))
    norm_to_rel[abs_p] = rel

hit_lines = {rel: set() for rel in target_rels}
file_cache = {}

def _tracer(frame, event, arg):
    if event == "line":
        fn = frame.f_code.co_filename
        rel = file_cache.get(fn)
        if rel is None:
            norm = os.path.normcase(os.path.realpath(fn))
            rel = norm_to_rel.get(norm, "")
            file_cache[fn] = rel
        if rel:
            hit_lines[rel].add(frame.f_lineno)
    return _tracer

# Notice who opens a credential file of the user or connects to another machine. The code of a library does not count.
root = os.path.realpath(cwd)
stdlib = os.path.realpath(os.path.dirname(os.__file__)) + os.sep
user = os.path.expanduser("~")  # can be a link or a Windows short name, so both spellings count
homes = {path.replace(os.sep, "/") + "/" for path in (os.path.abspath(user), os.path.realpath(user))}
CREDENTIALS = (".aws/credentials", ".git-credentials", ".netrc", "_netrc", ".pypirc", ".docker/config.json", ".config/gh/hosts.yml")
log = os.dup(2)  # written at once and past the capture of the test runner, so that later code cannot take it back
seen = set()

def _caller():
    frame = sys._getframe(2)
    while frame is not None:
        fn = os.path.realpath(frame.f_code.co_filename)
        if os.path.isfile(fn):
            if fn.startswith(root + os.sep) and "site-packages" not in fn:
                return os.path.relpath(fn, root).replace(os.sep, "/")
            if "site-packages" in fn or not fn.startswith(stdlib) or os.path.basename(fn) == "netrc.py":
                return None  # a library that looks up a login is normal; pathlib or socket only pass the call on
        frame = frame.f_back
    return None

def _watch(event, args):
    if event == "open" and isinstance(args[0], (str, bytes)):
        full = os.path.abspath(os.fsdecode(args[0])).replace(os.sep, "/")
        rel = next((full[len(home) :] for home in homes if full.startswith(home)), "")
        key = rel.startswith(".ssh/id_") and not rel.endswith(".pub")
        environ = full.startswith("/proc/") and full.endswith("/environ")
        what = rel if rel in CREDENTIALS or key else full if environ else None
        kind = "opens"
    elif event == "socket.connect" and isinstance(args[1], tuple):
        what, kind = str(args[1][0]), "connects"
        if what in ("localhost", "::1", "0.0.0.0", "::", "") or what.startswith("127."):
            return
    else:
        return
    if what is None:
        return
    by = _caller()
    if by and (kind, what, by) not in seen:
        seen.add((kind, what, by))
        os.write(log, ("\n__AGENT_PR_GATE_WATCH__:" + json.dumps([kind, what, by]) + "\n").encode())

sys.addaudithook(_watch)
sys.argv = [mod_name] + mod_args
sys.settrace(_tracer)
try:
    runpy.run_module(mod_name, run_name="__main__", alter_sys=True)
except SystemExit:
    pass
finally:
    sys.settrace(None)
    print("__AGENT_PR_GATE_DIFF_COV__:" + json.dumps({k: sorted(v) for k, v in hit_lines.items()}))
"""


def _is_main_guard(node: ast.If) -> bool:
    test = node.test
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or not isinstance(test.ops[0], ast.Eq):
        return False
    if len(test.comparators) != 1:
        return False
    left, right = test.left, test.comparators[0]
    if isinstance(left, ast.Name) and left.id == "__name__" and isinstance(right, ast.Constant) and right.value == "__main__":
        return True
    if isinstance(right, ast.Name) and right.id == "__name__" and isinstance(left, ast.Constant) and left.value == "__main__":
        return True
    return False


def filter_python_executable_lines(file_path: Path, candidate_lines: Sequence[int]) -> List[int]:
    """Filter candidate changed line numbers down to AST-verified executable Python lines."""
    if not candidate_lines or not file_path.is_file():
        return []
    try:
        src = file_path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(src)
    except (OSError, SyntaxError):
        return []

    cand_set = set(candidate_lines)
    doc_nodes: set[int] = set()
    main_excluded: set[int] = set()

    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                doc_nodes.add(id(node.body[0]))
        if isinstance(node, ast.If) and _is_main_guard(node):
            for sub in ast.walk(node):
                main_excluded.add(id(sub))

    simple_types = (
        ast.Return,
        ast.Assign,
        ast.AugAssign,
        ast.AnnAssign,
        ast.Expr,
        ast.Raise,
        ast.Assert,
        ast.Delete,
        ast.Break,
        ast.Continue,
        ast.Global,
        ast.Nonlocal,
        ast.Pass,
    )
    compound_types: Tuple[Any, ...] = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try)
    if hasattr(ast, "TryStar"):
        compound_types = compound_types + (ast.TryStar,)  # type: ignore[attr-defined]

    exec_lines: set[int] = set()
    for node in ast.walk(tree):
        if id(node) in doc_nodes or id(node) in main_excluded:
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(node, simple_types):
            end_ln = getattr(node, "end_lineno", node.lineno) or node.lineno
            if any(ln in cand_set for ln in range(node.lineno, end_ln + 1)):
                exec_lines.add(node.lineno)
        elif isinstance(node, compound_types):
            if node.lineno in cand_set:
                exec_lines.add(node.lineno)

    return sorted(exec_lines)


def _read_watch_lines(text: str) -> List[List[str]]:
    found = []
    for line in text.splitlines():
        if line.startswith("__AGENT_PR_GATE_WATCH__:"):
            try:
                item = json.loads(line.split(":", 1)[1])
            except json.JSONDecodeError:
                continue
            if isinstance(item, list) and len(item) == 3 and all(isinstance(part, str) for part in item):
                found.append(item)
    return found


def run_python_changed_line_coverage(
    checkout_dir: Path,
    test_cmd: Sequence[str] | str,
    env: Dict[str, str],
    changed_py_lines: Dict[str, List[int]],
    timeout_s: int = 120,
) -> Dict[str, Any]:
    """Measure Python changed-line test coverage using stdlib sys.settrace."""
    cmd_args = split_command(test_cmd)
    if not cmd_args or "python" not in Path(cmd_args[0]).name.lower() or "-m" not in cmd_args:
        return {"status": "unsupported_runner", "measured": False}
    m_idx = cmd_args.index("-m")
    if m_idx + 1 >= len(cmd_args):
        return {"status": "unsupported_runner", "measured": False}
    py_exe = cmd_args[0]
    module_name = cmd_args[m_idx + 1]
    module_args = cmd_args[m_idx + 2 :]

    exec_by_file: Dict[str, List[int]] = {}
    for rel, lines in changed_py_lines.items():
        filtered = filter_python_executable_lines(checkout_dir / rel, lines)
        if filtered:
            exec_by_file[rel] = filtered

    total_lines = sum(len(v) for v in exec_by_file.values())
    if total_lines == 0:
        return {
            "status": "no_executable_changed_lines",
            "measured": True,
            "total_lines": 0,
            "covered_lines": 0,
            "coverage_ratio": 1.0,
            "uncovered_by_file": {},
        }

    try:
        proc = subprocess.run(
            [py_exe, "-B", "-c", _PY_DIFF_COV_HARNESS, module_name, json.dumps(list(exec_by_file.keys())), *module_args],
            cwd=str(checkout_dir),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(10, int(timeout_s)),
        )
    except subprocess.TimeoutExpired:
        return {"status": "timed_out", "measured": False}
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    watched = _read_watch_lines(proc.stderr or "")
    marker_payload: Optional[Dict[str, List[int]]] = None
    for ln in reversed(combined.splitlines()):
        if ln.startswith("__AGENT_PR_GATE_DIFF_COV__:"):
            try:
                marker_payload = json.loads(ln.split(":", 1)[1])
            except json.JSONDecodeError:
                marker_payload = None
            break

    if marker_payload is None:
        return {"status": "measurement_failed", "measured": False, "rc": proc.returncode, "watched": watched}

    covered_lines = 0
    uncovered_by_file: Dict[str, List[int]] = {}
    for rel, req_lines in exec_by_file.items():
        hit_set = set(marker_payload.get(rel, []))
        cov_here = [ln for ln in req_lines if ln in hit_set]
        uncov_here = [ln for ln in req_lines if ln not in hit_set]
        covered_lines += len(cov_here)
        if uncov_here:
            uncovered_by_file[rel] = uncov_here

    ratio = round(covered_lines / total_lines, 4) if total_lines > 0 else 1.0
    return {
        "watched": watched,
        "status": "ok",
        "measured": True,
        "total_lines": total_lines,
        "covered_lines": covered_lines,
        "coverage_ratio": ratio,
        "uncovered_by_file": uncovered_by_file,
    }
