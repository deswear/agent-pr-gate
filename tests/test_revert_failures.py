from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_pr_gate import force_rmtree, validate_pr
from agent_pr_gate.cli import render_markdown_summary
from agent_pr_gate.gate import parse_failed_tests

NOT_SHOWN = "No test ran and failed without the change"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


class ParseFailedTestsTests(unittest.TestCase):
    def test_unittest_output(self) -> None:
        out = (
            "ERROR: tests.test_b (unittest.loader._FailedTest.tests.test_b)\nImportError: x\n"
            "FAIL: test_new (tests.test_a.A.test_new)\nFAIL: test_old (tests.test_a.A)\n"
            "Ran 3 tests in 0.001s\n\nFAILED (failures=2, errors=1)\n"
        )
        self.assertEqual(
            parse_failed_tests(out),
            {"failed": ["tests.test_a.A.test_new", "tests.test_a.A.test_old"], "not_loaded": ["tests.test_b"], "complete": True},
        )

    def test_pytest_output(self) -> None:
        out = (
            "FAILED tests/test_a.py::test_new[1-2] - assert 1 == 2\nFAILED tests/test_a.py::A::test_old\n"
            "ERROR tests/test_b.py\n========= 2 failed, 3 passed, 1 error in 0.02s =========\n"
        )
        self.assertEqual(
            parse_failed_tests(out),
            {"failed": ["tests/test_a.py::test_new[1-2]", "tests/test_a.py::A::test_old"], "not_loaded": ["tests/test_b.py"], "complete": True},
        )

    def test_cut_or_unknown_output_is_not_complete(self) -> None:
        cut = "ERROR: test_b (unittest.loader._FailedTest.test_b)\nRan 5 tests in 0.1s\n\nFAILED (failures=2, errors=1)\n"
        self.assertFalse(parse_failed_tests(cut)["complete"])
        self.assertEqual(parse_failed_tests("Segmentation fault"), {"failed": [], "not_loaded": [], "complete": False})


class RevertReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = Path(tempfile.mkdtemp(prefix="agent_pr_gate_revert_"))
        self.addCleanup(force_rmtree, self.repo)
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.email", "test@example.local")
        _git(self.repo, "config", "user.name", "Test User")
        self.base = self._commit({"calc.py": "def add(a, b):\n    return a - b\n", "tests/__init__.py": ""})

    def _commit(self, files: dict) -> str:
        for rel, text in files.items():
            path = self.repo / rel
            path.parent.mkdir(exist_ok=True)
            path.write_text(text, encoding="utf-8")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-m", "change")
        return _git(self.repo, "rev-parse", "HEAD")

    def _report(self, test: str):
        source = "def add(a, b):\n    return a + b\n\n\ndef twice(a):\n    return add(a, a)\n"
        head = self._commit({"calc.py": source, "tests/test_calc.py": test})
        cmd = [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-t", "."]
        res = validate_pr(self.repo, self.base, head, cmd, flaky_runs=1, verify_base_revert=True, enable_mutation=False)
        self.assertNotEqual(res.checks["base_revert_rc"], 0)
        return res, render_markdown_summary(res)

    def test_names_the_test_that_fails_without_the_change(self) -> None:
        res, report = self._report(
            "import unittest\nimport calc\n\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(calc.add(1, 2), 3)\n"
        )
        self.assertEqual(res.checks["base_revert_failures"]["failed"], ["tests.test_calc.T.test_add"])
        self.assertIn("Fails without the change: `tests.test_calc.T.test_add`", report)
        self.assertNotIn(NOT_SHOWN, report)

    def test_says_when_the_new_test_file_only_failed_to_load(self) -> None:
        res, report = self._report(
            "import unittest\nfrom calc import add, twice\n\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertTrue(callable(add))\n"
        )
        self.assertEqual(res.checks["base_revert_failures"]["failed"], [])
        self.assertIn("Does not load without the change: `tests.test_calc`", report)
        self.assertIn(NOT_SHOWN, report)
        self.assertNotIn("base_revert_did_not_fail", res.reasons)  # informs only


if __name__ == "__main__":
    unittest.main()
