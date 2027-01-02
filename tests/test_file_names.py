from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_pr_gate import force_rmtree, validate_pr
from agent_pr_gate.git_ops import git_env, parse_name_status

TEST_CMD = [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-t", "."]
TEST = "import unittest\nfrom calc import add\n\n\nclass A(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2, 1), 3)\n"
BASE = {"calc.py": "def add(a, b):\n    return a - b\n", "tests/__init__.py": ""}
FIX = {"calc.py": "def add(a, b):\n    return a + b\n", "tests/test_calc.py": TEST}


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, env=git_env())
    return done.stdout.strip()


class FileNameTests(unittest.TestCase):
    """Git escapes names with letters outside ASCII. The path rules must see the real name."""

    def setUp(self) -> None:
        self.repo = Path(tempfile.mkdtemp(prefix="agent_pr_gate_names_"))
        self.addCleanup(force_rmtree, self.repo)
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.email", "test@example.local")
        _git(self.repo, "config", "user.name", "Test User")

    def _commit(self, files: dict[str, str]) -> str:
        for rel, text in files.items():
            path = self.repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-m", "change")
        return _git(self.repo, "rev-parse", "HEAD")

    def _validate(self, files: dict[str, str]):
        base = self._commit(BASE)
        head = self._commit({**FIX, **files})
        return validate_pr(repo_path=self.repo, base_ref=base, head_ref=head, mode="feature_tdd", test_cmd=TEST_CMD, flaky_runs=1)

    def test_workflow_with_a_turkish_name_is_protected(self) -> None:
        result = self._validate({".github/workflows/dağıtım.yml": "on: pull_request_target\n"})
        self.assertIn("protected_path_modified", result.reasons)
        self.assertEqual(result.checks["protected_paths_touched"], [".github/workflows/dağıtım.yml"])

    def test_untested_source_with_a_turkish_name_is_measured(self) -> None:
        result = self._validate({"ödeme.py": "def pay(x):\n    if x:\n        return 1\n    return 2\n"})
        self.assertIn("changed_line_coverage_low", result.reasons)
        self.assertIn("ödeme.py", result.checks["changed_line_coverage"]["uncovered_by_file"])

    def test_names_with_tabs_quotes_and_renames(self) -> None:
        raw = 'M\0.github/a"b\tc.yml\0R090\0eski.py\0yeni ğ.py\0D\0x.py\0'
        self.assertEqual(
            parse_name_status(raw),
            [("M", '.github/a"b\tc.yml', None), ("R090", "eski.py", "yeni ğ.py"), ("D", "x.py", None)],
        )


if __name__ == "__main__":
    unittest.main()
