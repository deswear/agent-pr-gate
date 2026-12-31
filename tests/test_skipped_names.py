from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_pr_gate import force_rmtree, validate_pr
from agent_pr_gate.cli import render_markdown_summary
from agent_pr_gate.gate import parse_skipped_tests

SOURCE = "FAST = {fast}\nSLOW = {slow}\n\n\ndef total(xs):\n    return sum(xs)\n"
TESTS = """import unittest

import calc


class T(unittest.TestCase):
    def test_fast(self):
        if not calc.FAST:
            self.skipTest("fast is off")
        self.assertEqual(calc.total([1, 2]), 3)

    def test_slow(self):
        if not calc.SLOW:
            self.skipTest("slow is off")
        self.assertEqual(calc.total([4, 5]), 9)
"""
NEW_TEST = "\n    def test_modes(self):\n        self.assertEqual((calc.FAST, calc.SLOW), (False, True))\n"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


class ParseSkippedTestsTests(unittest.TestCase):
    def test_unittest_output(self) -> None:
        out = (
            "test_a (tests.test_x.T.test_a) ... ok\n"
            "test_b (tests.test_x.T.test_b) ... skipped 'no network'\n"
            "test_c (tests.test_x.T)\nWhat it checks. ... skipped 'later'\n"
            "test_d (tests.test_x.T.test_d) ... expected failure\n"
            "Ran 4 tests in 0.001s\n\nOK (skipped=2, expected failures=1)\n"
        )
        self.assertEqual(parse_skipped_tests(out), ["tests.test_x.T.test_b", "tests.test_x.T.test_c", "tests.test_x.T.test_d"])

    def test_pytest_output(self) -> None:
        out = (
            "tests/test_x.py::test_a PASSED                 [ 25%]\n"
            "tests/test_x.py::test_b[a b] SKIPPED (no net)  [ 50%]\n"
            "tests/test_x.py::T::test_c XFAIL               [ 75%]\n"
            "SKIPPED [1] tests/test_x.py:3: no net\n=== 1 passed, 1 skipped, 1 xfailed in 0.01s ===\n"
        )
        self.assertEqual(parse_skipped_tests(out), ["tests/test_x.py::test_b[a b]", "tests/test_x.py::T::test_c"])

    def test_quiet_output_names_nothing(self) -> None:
        self.assertEqual(parse_skipped_tests("s.\nRan 2 tests in 0.001s\n\nOK (skipped=1)\n"), [])


class SkippedNamesReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = Path(tempfile.mkdtemp(prefix="agent_pr_gate_skips_"))
        self.addCleanup(force_rmtree, self.repo)
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.email", "test@example.local")
        _git(self.repo, "config", "user.name", "Test User")
        base = self._commit(fast=True, slow=False, tests=TESTS)
        self.refs = (base, self._commit(fast=False, slow=True, tests=TESTS + NEW_TEST))

    def _commit(self, fast: bool, slow: bool, tests: str) -> str:
        (self.repo / "tests").mkdir(exist_ok=True)
        (self.repo / "tests" / "__init__.py").touch()
        (self.repo / "calc.py").write_text(SOURCE.format(fast=fast, slow=slow), encoding="utf-8")
        (self.repo / "tests" / "test_calc.py").write_text(tests, encoding="utf-8")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-m", "change")
        return _git(self.repo, "rev-parse", "HEAD")

    def _validate(self, *flags: str):
        cmd = [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-t", ".", *flags]
        return validate_pr(self.repo, *self.refs, cmd, flaky_runs=1, enable_mutation=False)

    def test_names_a_test_that_stopped_running_while_the_count_stayed_the_same(self) -> None:
        res = self._validate("-v")
        counts = res.checks["test_count"]
        self.assertEqual((counts["base_summary"]["skipped"], counts["head_summary"]["skipped"]), (1, 1))
        self.assertEqual(res.checks["newly_skipped_tests"], ["tests.test_calc.T.test_fast"])
        self.assertIn("**Skipped now, but not before:** `tests.test_calc.T.test_fast`", render_markdown_summary(res))
        self.assertEqual(res.reasons, [])  # informs only

    def test_says_nothing_when_the_output_has_no_names(self) -> None:
        res = self._validate()
        self.assertNotIn("newly_skipped_tests", res.checks)
        self.assertNotIn("Skipped now", render_markdown_summary(res))


if __name__ == "__main__":
    unittest.main()
