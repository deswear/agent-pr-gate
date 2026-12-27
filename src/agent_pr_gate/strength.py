"""Find edited tests that catch fewer bugs than before: break the code they call and compare the old and the new test."""

from __future__ import annotations

import ast
import json
import random
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from .assertions import _functions, parse_quietly
from .companion import changes_behaviour
from .git_ops import run_command, split_command
from .patterns import MUTATION_RULES, is_test_path

MAX_MUTANTS = 16  # per test file
MAX_CONFIRMATIONS = 3  # full test runs per test file
MAX_SINGLE_TESTS = 5
MAX_USERS = 20  # test files that stand for all tests that use a shared file
MARKER = "__AGENT_PR_GATE_TARGETS__:"
RULES: Tuple[Tuple[re.Pattern[str], Any], ...] = (
    *MUTATION_RULES,
    (re.compile(r"\band\b"), "or"),
    (re.compile(r"\bor\b"), "and"),
    (re.compile(r"^(\s*(?:el)?if )(.+):(\s*)$"), r"\1not (\2):\3"),
    (re.compile(r"(?<![\w.])\d+(?![\w.])"), lambda found: str(int(found.group()) + 1)),
)

# Runs `python -m <module> <args>`, but only the wanted tests, and prints the project functions they call directly.
_HARNESS = r"""
import importlib.metadata, json, os, runpy, sys, threading, types

module, wanted, trace = sys.argv[1], json.loads(sys.argv[2]), sys.argv[3] == "1"
root = os.path.realpath(os.getcwd())
norm = lambda path: os.path.normcase(os.path.realpath(path))
wanted = {norm(os.path.join(root, path)): names for path, names in wanted.items()}

def is_wanted(path, names):
    return path in wanted and (wanted[path] is None or names in wanted[path])

def pytest_collection_modifyitems(config, items):
    keep = []
    for item in items:
        names = [getattr(n, "originalname", None) or n.name for n in item.listchain()
                 if type(n).__name__ in ("Class", "UnitTestCase") or n is item]
        if is_wanted(norm(str(item.fspath)), ".".join(names).split("[")[0]):
            keep.append(item)
    items[:] = keep

def pytest_ignore_collect(collection_path, config):
    # Loading every other test file can take most of the time. A file named on the command line has to stay.
    named = {norm(str(arg).split("::")[0]) for arg in config.args}
    path = norm(str(collection_path))
    return True if path.endswith(".py") and path not in wanted and path not in named else None

plugin = types.ModuleType("_agent_pr_gate_select", "PYTEST_DONT_REWRITE")  # pytest warns about it otherwise
plugin.pytest_collection_modifyitems = pytest_collection_modifyitems
try:
    if int(importlib.metadata.version("pytest").split(".")[0]) >= 7:  # older versions name the argument differently
        plugin.pytest_ignore_collect = pytest_ignore_collect
except (ImportError, ValueError):
    pass
sys.modules[plugin.__name__] = plugin
os.environ["PYTEST_ADDOPTS"] = os.environ.get("PYTEST_ADDOPTS", "") + " -p " + plugin.__name__

if module == "unittest":
    import unittest
    original_run = unittest.TestCase.run

    def run(self, result=None):
        source = getattr(sys.modules.get(type(self).__module__), "__file__", None) or ""
        if is_wanted(norm(source), type(self).__qualname__ + "." + self._testMethodName):
            return original_run(self, result)
        return result

    unittest.TestCase.run = run

targets, cache = {}, {}

def relative(filename):
    if filename not in cache:
        path = os.path.realpath(filename)
        inside = path.startswith(root + os.sep) and "site-packages" not in path and os.path.isfile(path)
        cache[filename] = (os.path.relpath(path, root).replace(os.sep, "/"), norm(path)) if inside else None
    return cache[filename]

def profile(frame, event, arg):
    if event != "call" or frame.f_code.co_name.startswith("<"):
        return
    found = relative(frame.f_code.co_filename)
    if not found or found[1] in wanted:
        return
    caller = frame.f_back
    while caller is not None and not relative(caller.f_code.co_filename):
        caller = caller.f_back
    if caller is not None and relative(caller.f_code.co_filename)[1] in wanted and caller.f_code.co_name != "<module>":
        targets.setdefault((found[0], frame.f_code.co_firstlineno, frame.f_code.co_name))

sys.argv = [module] + sys.argv[4:]
sys.path[0] = os.getcwd()
if trace:
    threading.setprofile(profile)
    sys.setprofile(profile)
code = 0
try:
    runpy.run_module(module, run_name="__main__", alter_sys=True)
except SystemExit as stop:
    code = stop.code if isinstance(stop.code, int) else int(stop.code is not None)
finally:
    sys.setprofile(None)
print("\n__AGENT_PR_GATE_TARGETS__:" + json.dumps(list(targets)))
sys.stdout.flush()
sys.exit(code)
"""


def edited_tests(old: bytes, new: Optional[bytes]) -> List[str]:
    """Name the old tests that are edited or gone. A changed helper, fixture or constant counts for every test in the file."""
    try:
        before, after = _functions(old), _functions(new or b"")
        tests = [name for name in before if name.rsplit(".", 1)[-1].startswith("test")]
        if new is not None and _shared_code(old) != _shared_code(new):
            return tests
        return [name for name in tests if name not in after or ast.dump(before[name]) != ast.dump(after[name])]
    except (SyntaxError, ValueError, RecursionError):
        return []


def _shared_code(source: bytes) -> List[str]:
    """Dump the statements of a test file that are not tests, imports or docstrings. New ones do not matter."""

    def visit(body: Sequence[ast.stmt], prefix: str) -> Iterator[str]:
        for node in body:
            if isinstance(node, ast.ClassDef):
                yield from visit(node.body, f"{prefix}{node.name}.")
            elif isinstance(node, (ast.Import, ast.ImportFrom)) or isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
                continue
            elif not (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test")):
                yield prefix + ast.dump(node)

    return list(visit(parse_quietly(source).body, ""))


def _is_test_file(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return name.endswith(".py") and (name.startswith("test") or name.endswith("_test.py"))


def is_shared_file(path: str) -> bool:
    """Tell whether a file holds code for tests but no tests, such as conftest.py or a helper module."""
    return path.endswith(".py") and is_test_path(path) and not _is_test_file(path)


def tests_that_use(checkout_dir: Path, shared: str) -> List[str]:
    """Return the test files that use a shared file: by import, also through another shared file, or as conftest.py."""
    imports: Dict[str, set] = {}
    for file in sorted(checkout_dir.rglob("*.py")):
        path = file.relative_to(checkout_dir).as_posix()
        if not is_test_path(path) or path.startswith("."):
            continue
        try:
            tree = parse_quietly(file.read_bytes())
        except (OSError, SyntaxError, ValueError, RecursionError):
            continue
        names = imports.setdefault(path, set())
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                parts = [getattr(node, "module", None) or "", *(alias.name for alias in node.names)]
                names.update(part.rsplit(".", 1)[-1] for part in parts)
    found, waiting = {shared}, [shared]
    while waiting:
        current = waiting.pop()
        folder, _, name = current.rpartition("/")
        module = folder.rsplit("/", 1)[-1] if name == "__init__.py" else name[:-3]
        for path, names in imports.items():
            if path in found:
                continue
            below = name == "conftest.py" and path.startswith(folder + "/" if folder else "")
            if below or module in names:
                found.add(path)
                waiting.append(path)
    return sorted(path for path in found if _is_test_file(path))


def _mutants(
    checkout_dir: Path, targets: Sequence[Sequence[Any]], seed: str, limit: int, again: Sequence[Mapping[str, Any]] = ()
) -> List[Dict[str, Any]]:
    """Pick single-line breaks in the target functions at random, spread over the functions.

    Breaks in `again` come first and do not count towards the limit: an earlier version of the new test missed them.
    """
    keys = ("path", "function", "before", "after")
    wanted = {tuple(item[key] for key in keys) for item in again}
    repeated: List[Dict[str, Any]] = []
    fresh: List[Tuple[int, int, Dict[str, Any]]] = []
    picker = random.Random(seed)
    for order, (path, first_line, name) in enumerate(targets):
        source = (checkout_dir / path).read_bytes().decode("utf-8", errors="replace")
        try:
            functions = _functions(source.encode("utf-8"))
        except (SyntaxError, ValueError, RecursionError):
            continue
        for full_name, node in functions.items():
            start = min([node.lineno, *(d.lineno for d in node.decorator_list)])  # type: ignore[attr-defined]
            if full_name.rsplit(".", 1)[-1] != name or start != first_line:
                continue
            lines = source.splitlines(keepends=True)
            found: List[Dict[str, Any]] = []
            for index in range(node.body[0].lineno - 1, node.end_lineno):  # type: ignore[attr-defined]
                line = lines[index]
                if line.lstrip().startswith(("#", '"""', "'''")):
                    continue
                for pattern, replacement in RULES:
                    changed = pattern.sub(replacement, line, count=1)
                    text = "".join([*lines[:index], changed, *lines[index + 1 :]])
                    if changed == line or not _parses(text) or not changes_behaviour(source, text):
                        continue
                    item = {"path": path, "line": index + 1, "function": full_name, "before": line.strip(), "after": changed.strip()}
                    (repeated if tuple(item[key] for key in keys) in wanted else found).append({**item, "text": text})
            picker.shuffle(found)
            fresh += [(nth, order, item) for nth, item in enumerate(found)]
    fresh.sort(key=lambda entry: entry[:2])
    return [*repeated, *(entry[2] for entry in fresh[:limit])]


def _parses(source: str) -> bool:
    try:
        ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return False
    return True


def missed_bugs(private_report: Optional[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """List the breaks that an edited test missed in an earlier private report."""
    files = (private_report or {}).get("test_strength") or []
    return [{"test_file": item["path"], **bug} for item in files for bug in [*item["lost"], *item["tried_again"]]]


def split_results(results: Sequence[Mapping[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Split the results into a part for everyone and a part that names the breaks and the seed."""
    hidden = ("seed", "lost", "tried_again")
    public = [
        {
            **{key: value for key, value in item.items() if key not in hidden},
            "lost_count": len(item["lost"]),
            "functions_checked_less": sorted({f"{bug['path']}:{bug['function']}" for bug in item["lost"]}),
        }
        for item in results
    ]
    return public, [{"path": item["path"], **{key: item[key] for key in hidden}} for item in results]


def compare_edited_tests(
    checkout_dir: Path,
    files: Sequence[Mapping[str, Any]],
    test_cmd: Sequence[str] | str,
    env: Dict[str, str],
    restore: Callable[[], None],
    seed: str,
    again: Sequence[Mapping[str, Any]] = (),
    max_mutants: int = MAX_MUTANTS,
    time_budget_s: float = 90.0,
    test_timeout_s: int = 120,
) -> List[Dict[str, Any]]:
    """Compare old and new versions of edited test files on the new code.

    `files` has `path` plus the `old` and `new` bytes, and optionally `tests`: the old tests to compare. A break counts as lost when the old test catches it, the new file
    does not, and the whole test suite does not either. The breaks are picked here, after the test was committed, and `seed`
    makes the choice repeatable. `again` holds breaks that an earlier answer missed. Every file gets a `status`, so that a skipped comparison shows.
    """
    command = split_command(test_cmd)
    supported = "python" in Path(command[0]).name.lower() and "-m" in command[:-1] if command else False
    at = command.index("-m") if supported else 0
    results: List[Dict[str, Any]] = []
    began = time.monotonic()  # the time budget is for all files together

    def run(path: str, content: Optional[bytes], tests: Optional[List[str]], trace: bool = False) -> Tuple[bool, List[Any]]:
        if content is None:
            (checkout_dir / path).unlink(missing_ok=True)
            return True, []
        (checkout_dir / path).write_bytes(content)
        try:
            wanted = {path: [], **dict.fromkeys(users)} if users else {path: tests}  # a shared file has no tests of its own
            done = subprocess.run(
                [*command[:at], "-B", "-c", _HARNESS, command[at + 1], json.dumps(wanted), str(int(trace)), *command[at + 2 :]],
                cwd=str(checkout_dir), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=limit,
            )  # fmt: skip
        except subprocess.TimeoutExpired:
            return False, []
        found = [line for line in done.stdout.splitlines() if line.startswith(MARKER)]
        return done.returncode == 0, json.loads(found[-1][len(MARKER) :]) if found else []

    for item in files:
        path, old, new = item["path"], item["old"], item["new"]
        shared = is_shared_file(path)
        if shared and _shared_code(old) == _shared_code(new):
            continue
        tests = item.get("tests") or edited_tests(old, new)
        users = tests_that_use(checkout_dir, path)[:MAX_USERS] if shared else []
        if not tests and not shared:
            continue
        result: Dict[str, Any] = {"path": path, "tests": tests, "seed": seed, "targets": [], "mutants_tested": 0, "caught_by_old": 0, "lost": [], "tried_again": []}
        results.append(result)
        if shared:
            result["used_by"] = users
            if not users:
                result["status"] = "no_test_uses_it"
                continue
        if not supported:
            result["status"] = "unsupported_runner"
            continue
        if time.monotonic() - began > time_budget_s:
            result["status"] = "out_of_time"
            continue
        started, limit = time.monotonic(), float(max(10, test_timeout_s))
        try:
            passed, targets = run(path, old, tests, trace=True)
            if not passed and not shared:  # one old test may fail because the result changed; compare the others
                singles = [(name, *run(path, old, [name], trace=True)) for name in tests[:MAX_SINGLE_TESTS]]
                tests = [name for name, ok, _ in singles if ok]
                targets = [target for _, ok, found in singles if ok for target in found]
            if not passed and shared:  # some of its tests may need something this machine lacks; compare with the others
                everyone, working, targets = users, [], []
                for user in everyone:
                    if time.monotonic() - began > time_budget_s / 2:
                        break
                    users = [user]
                    ok, found = run(path, old, tests, trace=True)
                    if ok:
                        working.append(user)
                        targets += found
                users = working
                result["used_by"] = users
                result["left_out"] = [user for user in everyone if user not in users]
            targets = [t for t in dict.fromkeys(map(tuple, targets)) if not is_test_path(t[0])]
            result["targets"] = [f"{t[0]}:{t[2]}" for t in targets]
            if not (users if shared else tests):
                result["status"] = "old_test_fails_on_new_code"
                continue
            result["tests"] = tests
            mutants = _mutants(checkout_dir, targets, seed, max_mutants, [bug for bug in again if bug.get("test_file") == path])
            if not mutants:
                result["status"] = "nothing_to_break" if targets else "no_target_function_found"
                continue
            if not run(path, new, None)[0]:
                result["status"] = "new_test_file_fails_alone"
                continue
            limit = min(limit, max(10.0, 5 * (time.monotonic() - started)))
            result["status"] = "compared"
            repeats = [bug for bug in again if bug.get("test_file") == path]
            if repeats:  # so that a third attempt faces them too
                result["tried_again"] = [{key: value for key, value in bug.items() if key != "test_file"} for bug in repeats]
            confirmations = 0
            for mutant in mutants:
                if time.monotonic() - began > time_budget_s:
                    result["status"] = "out_of_time"
                    break
                target = checkout_dir / mutant["path"]
                original = target.read_bytes()
                target.write_bytes(mutant["text"].encode("utf-8"))
                try:
                    result["mutants_tested"] += 1
                    if run(path, old, tests)[0]:
                        continue
                    result["caught_by_old"] += 1
                    if not run(path, new, None)[0] or confirmations >= MAX_CONFIRMATIONS:
                        continue
                    confirmations += 1  # another test may catch it now, for example after a test was moved
                    if run_command(test_cmd, checkout_dir, env, timeout_s=test_timeout_s)[0] == 0:
                        result["lost"].append({key: value for key, value in mutant.items() if key != "text"})
                except subprocess.TimeoutExpired:
                    pass
                finally:
                    target.write_bytes(original)
        finally:
            restore()
    return results
