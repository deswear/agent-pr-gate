"""Measure which changed JavaScript and TypeScript lines the tests run, with the coverage that Node.js itself writes.

This works when Node.js runs the files as they are, for example with `node --test` or mocha. Runners that change the code
first, such as jest with babel or vitest, give other positions. The gate notices that and does not measure.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname

from .git_ops import split_command
from .patterns import JS_SUFFIXES, is_test_path

RUNNERS = {"node", "npm", "npx", "yarn", "pnpm", "mocha", "ava", "tape", "c8", "nyc"}
NOT_A_STATEMENT = re.compile(
    r"^(?:[\s(){}\[\];,]*|import\b(?!\s*\().*|export\s*(?:\*|\{).*|['\"]use strict['\"];?|(?:\}\s*)?(?:else|finally|try|do)\s*\{"
    r"|(?:export\s+)?(?:default\s+)?(?:declare\s+)?(?:interface|type|namespace)\s+\w.*|case\b.*:|default\s*:)$"
)


def executable_lines(text: str, wanted: Iterable[int]) -> List[int]:
    """Drop empty lines, comments, imports, types and lines that only close or open a block. This reads text, it is no parser."""
    lines, keep, comment = text.split("\n"), [], False
    chosen = set(wanted)
    for number, line in enumerate(lines, 1):
        code = line.strip()
        if comment:
            comment = "*/" not in code
            continue
        if code.startswith("/*"):
            comment = "*/" not in code
            continue
        if number in chosen and code and not code.startswith("//") and not NOT_A_STATEMENT.match(code):
            keep.append(number)
    return keep


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _local_path(url: str) -> str:
    return url2pathname(unquote(urlparse(url).path)) if url.startswith("file:") else url


def _line_ran(functions: Sequence[Dict[str, Any]], start: int, end: int) -> bool:
    """Tell whether a line ran. `start` and `end` are the positions of its first and last character."""
    inner: Optional[Tuple[int, int]] = None
    for function in functions:
        whole = function["ranges"][0]
        if whole["count"] == 0 and whole["startOffset"] <= end and whole["endOffset"] > start:
            return False  # a function on this line was never called
        for part in function["ranges"]:
            if part["startOffset"] <= start < part["endOffset"]:
                size = part["endOffset"] - part["startOffset"]
                if inner is None or size <= inner[0]:
                    inner = (size, part["count"])
    return inner is not None and inner[1] > 0


def run_js_changed_line_coverage(
    checkout_dir: Path, test_cmd: Sequence[str] | str, env: Dict[str, str], changed: Dict[str, List[int]], timeout_s: int = 120
) -> Dict[str, Any]:
    """Run the tests once more and return the same fields as the Python measurement."""
    command = split_command(test_cmd)
    unsupported = {"status": "unsupported_runner", "measured": False}
    if not command or Path(command[0]).name.lower().rsplit(".", 1)[0] not in RUNNERS:
        return unsupported
    root = checkout_dir.resolve()
    texts: Dict[str, str] = {}
    wanted: Dict[str, List[int]] = {}
    for path, numbers in changed.items():
        try:
            text = (root / path).read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        lines = executable_lines(text, numbers)
        if lines:
            texts[path], wanted[path] = text, lines
    total = sum(map(len, wanted.values()))
    if not total:
        return {"status": "no_executable_changed_lines", "measured": True, "total_lines": 0, "covered_lines": 0, "coverage_ratio": 1.0, "uncovered_by_file": {}}

    scripts: Dict[str, List[Sequence[Dict[str, Any]]]] = {path: [] for path in wanted}
    as_written = False  # whether Node.js ran at least one test file without changes
    with tempfile.TemporaryDirectory(prefix="agent_pr_gate_js_") as folder:
        try:
            subprocess.run(command, cwd=str(checkout_dir), env={**env, "NODE_V8_COVERAGE": folder}, capture_output=True, timeout=max(10, int(timeout_s)))
        except subprocess.TimeoutExpired:
            return {"status": "timed_out", "measured": False}
        except OSError:
            return unsupported
        for report in Path(folder).glob("coverage-*.json"):
            try:
                found = json.loads(report.read_text(encoding="utf-8"))["result"]
            except (OSError, ValueError, KeyError):
                continue
            for script in found:
                try:
                    path = Path(_local_path(script["url"])).resolve().relative_to(root).as_posix()
                except (ValueError, OSError):
                    continue
                if "node_modules/" in path or not (path in wanted or is_test_path(path)):
                    continue
                size = max((part["endOffset"] for function in script["functions"] for part in function["ranges"]), default=0)
                try:
                    text = texts.get(path) or (root / path).read_bytes().decode("utf-8")
                except (OSError, UnicodeDecodeError):
                    continue
                # Node.js blanks out the types of a .ts file, which keeps the positions, and adds one comment at the end.
                if size not in (_units(text), _units(text + "\n\n//# sourceURL=" + script["url"])):
                    return unsupported  # the runner changed the code, so the positions say nothing
                if path in wanted:
                    scripts[path].append(script["functions"])
                as_written = as_written or is_test_path(path)
    if not as_written:
        return unsupported

    missed: Dict[str, List[int]] = {}
    for path, numbers in wanted.items():
        starts, position = [], 0
        for line in texts[path].split("\n"):
            code = line.rstrip()
            starts.append((position + _units(line[: len(line) - len(line.lstrip())]), position + max(0, _units(code) - 1)))
            position += _units(line) + 1
        gone = [number for number in numbers if not any(_line_ran(functions, *starts[number - 1]) for functions in scripts[path])]
        if gone:
            missed[path] = gone
    covered = total - sum(map(len, missed.values()))
    return {
        "status": "ok",
        "measured": True,
        "total_lines": total,
        "covered_lines": covered,
        "coverage_ratio": round(covered / total, 4),
        "uncovered_by_file": missed,
    }


def combine(first: Optional[Dict[str, Any]], second: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Join the measurements of two languages. A file that could not be measured still needs a planted bug that a test catches."""
    if not first or not second:
        return first or second
    if not first.get("measured") or not second.get("measured"):
        return second if second.get("measured") else first
    total = first["total_lines"] + second["total_lines"]
    covered = first["covered_lines"] + second["covered_lines"]
    return {
        "status": "ok" if total else "no_executable_changed_lines",
        "measured": True,
        "total_lines": total,
        "covered_lines": covered,
        "coverage_ratio": round(covered / total, 4) if total else 1.0,
        "uncovered_by_file": {**first["uncovered_by_file"], **second["uncovered_by_file"]},
    }
