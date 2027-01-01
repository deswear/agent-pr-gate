from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_pr_gate import force_rmtree, validate_pr
from agent_pr_gate.cli import render_markdown_summary
from agent_pr_gate.git_ops import git_env

TEST_CMD = [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-t", "."]
TEST = "import unittest\nfrom calc import total\n\n\nclass A(unittest.TestCase):\n    def test_total(self):\n        self.assertEqual(total([1, 2]), 3)\n"
HANGS = "def total(items):\n    print('counting', flush=True)\n    while items:\n        pass\n    return 0\n"


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, env=git_env())
    return done.stdout.strip()


class TimeLimitTests(unittest.TestCase):
    """A change that makes the tests hang gets a report like any other failing change, not a crash."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agent_pr_gate_limit_"))
        self.addCleanup(force_rmtree, self.tmp)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.email", "test@example.local")
        _git(self.repo, "config", "user.name", "Test User")
        self.good = self._commit({"calc.py": "def total(items):\n    return sum(items)\n", "tests/__init__.py": "", "tests/test_calc.py": TEST})

    def _commit(self, files: dict) -> str:
        for rel, text in files.items():
            path = self.repo / rel
            path.parent.mkdir(exist_ok=True)
            path.write_text(text, encoding="utf-8")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-m", "change")
        return _git(self.repo, "rev-parse", "HEAD")

    def _validate(self, base: str, head: str, **options):
        return validate_pr(self.repo, base, head, TEST_CMD, test_timeout_s=10, **{"flaky_runs": 1, **options})

    def test_a_hanging_change_is_rejected_with_a_report(self) -> None:
        res = self._validate(self.good, self._commit({"calc.py": HANGS}), verify_base_revert=True)
        self.assertEqual(res.verdict, "rejected")
        self.assertIn("flaky_or_failing_test", res.reasons)
        self.assertEqual(res.checks["tests_timed_out"], {"run": 1, "limit_s": 10})
        self.assertIn("counting", res.checks["last_test_output"])
        self.assertIn("did not finish within 10 seconds", res.checks["last_test_output"])
        self.assertEqual(res.checks["base_vs_pr_flake"]["classification"], "pr_introduced_regression_or_flake")
        self.assertIn("test run 1 did not finish within 10 seconds", render_markdown_summary(res))

    def test_a_base_that_hangs_too_is_labelled_as_old(self) -> None:
        base = self._commit({"calc.py": HANGS})
        head = self._commit({"calc.py": HANGS + "\n\ndef other():\n    return 1\n"})
        res = self._validate(base, head, check_base_test_regression=False, base_flake_compare_runs=1)
        self.assertEqual(res.verdict, "rejected")
        self.assertEqual(res.checks["base_vs_pr_flake"]["classification"], "preexisting_base_flake_or_failure")
        self.assertIn("did not finish", res.checks["base_vs_pr_flake"]["base_failure_excerpt"])


if __name__ == "__main__":
    unittest.main()
