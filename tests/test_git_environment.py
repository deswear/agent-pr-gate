from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_pr_gate import force_rmtree, validate_pr
from agent_pr_gate.auto_log import revert_check
from agent_pr_gate.expected_change import rehearse_revert
from agent_pr_gate.gate import build_secret_scrubbed_env
from agent_pr_gate.git_ops import GIT_REPO_ENV, git_env

TEST_CMD = [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-t", "."]
TEST = "import unittest\nfrom calc import add\n\n\nclass A(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2, 1), 3)\n"


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, env=git_env())
    return done.stdout.strip()


class InheritedGitEnvironmentTests(unittest.TestCase):
    """A git hook in a linked worktree sets GIT_DIR. The gate must still work on its own copy only."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agent_pr_gate_env_"))
        self.addCleanup(force_rmtree, self.tmp)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.email", "test@example.local")
        _git(self.repo, "config", "user.name", "Test User")
        self.base = self._commit({"calc.py": "def add(a, b):\n    return a - b\n", "tests/__init__.py": ""})
        self.head = self._commit({"calc.py": "def add(a, b):\n    return a + b\n", "tests/test_calc.py": TEST})
        self.other = self.tmp / "other"
        self.other.mkdir()
        _git(self.other, "init", "-b", "main")

    def _commit(self, files: dict) -> str:
        for rel, text in files.items():
            path = self.repo / rel
            path.parent.mkdir(exist_ok=True)
            path.write_text(text, encoding="utf-8")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-m", "change")
        return _git(self.repo, "rev-parse", "HEAD")

    def _state(self) -> tuple:
        return _git(self.repo, "symbolic-ref", "HEAD"), _git(self.repo, "rev-parse", "HEAD"), _git(self.repo, "status", "--porcelain")

    def test_validate_leaves_the_callers_branch_alone(self) -> None:
        before = self._state()
        with mock.patch.dict(os.environ, {"GIT_DIR": str(self.repo / ".git")}):
            res = validate_pr(self.repo, self.base, self.head, TEST_CMD, flaky_runs=1, verify_base_revert=True, enable_mutation=False)
        self.assertEqual(self._state(), before)
        self.assertEqual(res.checks["receipt"]["head_sha"], self.head)
        self.assertNotEqual(res.checks["base_revert_rc"], 0)

    def test_validate_reads_the_repository_it_was_given(self) -> None:
        wrong = {"GIT_DIR": str(self.other / ".git"), "GIT_WORK_TREE": str(self.other), "GIT_INDEX_FILE": str(self.other / "index")}
        with mock.patch.dict(os.environ, wrong):
            res = validate_pr(self.repo, self.base, self.head, TEST_CMD, flaky_runs=1, enable_mutation=False)
        self.assertEqual((res.checks["receipt"]["base_sha"], res.checks["receipt"]["head_sha"]), (self.base, self.head))
        self.assertFalse((self.other / "index").exists())

    def test_revert_steps_stay_in_the_copy(self) -> None:
        third = self._commit({"note.txt": "x\n"})
        before = self._state()
        copy = self.tmp / "copy"
        _git(self.tmp, "clone", "-q", str(self.repo), str(copy))
        with mock.patch.dict(os.environ, {"GIT_DIR": str(self.repo / ".git")}):
            env = build_secret_scrubbed_env()
            checked = revert_check(copy, third, third, TEST_CMD, env, 60)
            rehearsed = rehearse_revert(copy, self.head, third, TEST_CMD, env, 60)
        self.assertEqual((checked["ok"], rehearsed["ok"]), (True, True), (checked, rehearsed))
        self.assertEqual(self._state(), before)

    def test_test_command_does_not_inherit_the_repository(self) -> None:
        with mock.patch.dict(os.environ, {**dict.fromkeys(GIT_REPO_ENV, "x"), "GIT_SSH_COMMAND": "ssh"}):
            env = build_secret_scrubbed_env()
        self.assertEqual(GIT_REPO_ENV & set(env), set())
        self.assertEqual(env["GIT_SSH_COMMAND"], "ssh")


if __name__ == "__main__":
    unittest.main()
