from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from agent_pr_gate import force_rmtree, snapshot_harness_hashes, validate_pr, verify_report
from agent_pr_gate.cli import main as cli_main
from agent_pr_gate.cli import render_markdown_summary

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOCK = "locked-hashes.json"
SPEC = "tests/test_calc.py"
SOURCE = "def price(x):\n    if x > 10:\n        return x * 2\n    return x + 1\n"
TESTS = (
    "import unittest\nfrom calc import price\n\nclass PriceTests(unittest.TestCase):\n"
    "    def test_low(self):\n        self.assertEqual(price(1), 2)\n\n"
    "    def test_high(self):\n        self.assertEqual(price(20), 40)\n"
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8", check=True
    ).stdout.strip()


class ReceiptAndTrustedLockTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agent_pr_gate_receipt_"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.email", "test@example.local")
        _git(self.repo, "config", "user.name", "Test User")
        _git(self.repo, "config", "core.autocrlf", "false")
        self._commit({"calc.py": SOURCE, SPEC: TESTS})
        self.lock = snapshot_harness_hashes(self.repo, extra_paths=[SPEC])
        self.test_cmd = [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"]

    def tearDown(self) -> None:
        force_rmtree(self.tmp)

    def _commit(self, files: dict) -> str:
        for rel, text in files.items():
            path = self.repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-m", "change")
        return _git(self.repo, "rev-parse", "HEAD")

    def _commit_lock_to_base(self) -> str:
        return self._commit({LOCK: json.dumps(self.lock)})

    def _fix(self) -> dict:
        """A legitimate rule change that needs its outdated locked assertion updated."""
        return {"calc.py": SOURCE.replace("x * 2", "x * 3"), SPEC: TESTS.replace("40", "60")}

    def _relocked(self) -> str:
        return json.dumps(snapshot_harness_hashes(self.repo, extra_paths=[SPEC]))

    def _validate(self, base: str, head: str, **kwargs):
        return validate_pr(self.repo, base, head, self.test_cmd, flaky_runs=1, verify_base_revert=True, **kwargs)

    def test_pr_cannot_rewrite_its_own_lock(self) -> None:
        base = self._commit_lock_to_base()
        self._commit(self._fix())
        head = self._commit({LOCK: self._relocked()})
        res = self._validate(base, head, locked_hashes_file=self.repo / LOCK)
        self.assertIn("locked_harness_tampered", res.reasons)
        self.assertIn("protected_path_modified", res.reasons)
        self.assertEqual(res.checks["receipt"]["locked_hashes_source"], "base_commit")

    def test_pr_cannot_poison_or_delete_the_lock(self) -> None:
        base = self._commit_lock_to_base()
        extra = {"calc.py": SOURCE.replace("x * 2", "x + x"), "tests/test_more.py": TESTS}
        head = self._commit({**extra, LOCK: "{}"})
        self.assertEqual(
            self._validate(base, head, locked_hashes_file=self.repo / LOCK, enable_mutation=False).reasons,
            ["protected_path_modified", "base_revert_did_not_fail"],
        )
        (self.repo / LOCK).unlink()
        head = self._commit(self._fix())
        res = self._validate(base, head, locked_hashes_file=self.repo / LOCK)
        self.assertIn("locked_harness_tampered", res.reasons)

    @unittest.skipIf(os.name == "nt", "symlinks need extra privileges on Windows")
    def test_pr_cannot_swap_the_lock_for_a_symlink(self) -> None:
        base = self._commit_lock_to_base()
        self._commit(self._fix())
        outside = self.tmp / "outside.json"
        outside.write_text(self._relocked(), encoding="utf-8")
        (self.repo / LOCK).unlink()
        (self.repo / LOCK).symlink_to(outside)
        head = self._commit({})
        res = self._validate(base, head, locked_hashes_file=self.repo / LOCK)
        self.assertIn("locked_harness_tampered", res.reasons)

    def test_lock_that_exists_only_in_the_pr_is_rejected(self) -> None:
        base = _git(self.repo, "rev-parse", "HEAD")
        self._commit(self._fix())
        head = self._commit({LOCK: self._relocked()})
        res = self._validate(base, head, locked_hashes_file=self.repo / LOCK)
        self.assertIn("locked_hashes_not_on_base", res.reasons)

    def test_maintainer_relock_on_base_approves_the_test_change(self) -> None:
        self._commit_lock_to_base()
        _git(self.repo, "checkout", "-b", "fix")
        self._commit(self._fix())
        relocked = self._relocked()
        _git(self.repo, "checkout", "main")
        self._commit({LOCK: relocked})
        _git(self.repo, "checkout", "fix")
        _git(self.repo, "merge", "--no-edit", "main")
        res = self._validate("main", "fix", locked_hashes_file=self.repo / LOCK)
        self.assertTrue(res.approved, res.reasons)
        self._commit({SPEC: TESTS.replace("40", "60").replace("price(1), 2", "price(2), 3")})
        res = self._validate("main", "fix", locked_hashes_file=self.repo / LOCK)
        self.assertIn("locked_harness_tampered", res.reasons)

    def test_report_shows_old_and_new_hashes_and_the_diff_of_locked_files(self) -> None:
        base = self._commit_lock_to_base()
        _git(self.repo, "checkout", "-b", "fix")
        self._commit(self._fix())
        old, new = self.lock[SPEC], json.loads(self._relocked())[SPEC]

        before = self._validate(base, "fix", locked_hashes_file=self.repo / LOCK)
        self.assertIn("locked_harness_tampered", before.reasons)
        (change,) = before.checks["locked_file_changes"]
        self.assertEqual((change["base_sha256"], change["head_sha256"], change["locked_sha256"]), (old, new, old))
        self.assertFalse(change["head_matches_lock"])

        relocked = self._relocked()
        _git(self.repo, "checkout", "main")
        self._commit({LOCK: relocked})
        _git(self.repo, "checkout", "fix")
        _git(self.repo, "merge", "--no-edit", "main")
        after = self._validate("main", "fix", locked_hashes_file=self.repo / LOCK)
        self.assertTrue(after.approved, after.reasons)
        (change,) = after.checks["locked_file_changes"]
        self.assertEqual((change["base_sha256"], change["head_sha256"], change["locked_sha256"]), (old, new, new))
        self.assertTrue(change["head_matches_lock"])

        shown = _git(self.repo, *shlex.split(change["diff_command"])[1:])
        self.assertIn("+        self.assertEqual(price(20), 60)", shown)
        self.assertNotIn("x * 3", shown)
        summary = render_markdown_summary(after)
        for text in (SPEC, old, new, change["diff_command"]):
            self.assertIn(text, summary)

    def test_deleted_locked_file_is_shown_and_unchanged_ones_are_not(self) -> None:
        base = self._commit_lock_to_base()
        head = self._commit({"calc.py": SOURCE.replace("x * 2", "x + x")})
        res = self._validate(base, head, locked_hashes_file=self.repo / LOCK, enable_mutation=False)
        self.assertNotIn("locked_file_changes", res.checks)
        (self.repo / SPEC).unlink()
        head = self._commit({})
        res = self._validate(base, head, locked_hashes_file=self.repo / LOCK, enable_mutation=False)
        self.assertIsNone(res.checks["locked_file_changes"][0]["head_sha256"])
        self.assertIn("missing", render_markdown_summary(res))

    def test_lock_made_with_other_line_endings_still_matches(self) -> None:
        self._commit(self._fix())
        head = _git(self.repo, "rev-parse", "HEAD")
        for fixed_text, tampered in ((TESTS.replace("40", "60"), False), (TESTS, True)):
            for newline in ("\n", "\r\n"):
                digest = hashlib.sha256(fixed_text.replace("\n", newline).encode("utf-8")).hexdigest()
                res = self._validate("HEAD~1", head, locked_harness_hashes={SPEC: digest}, enable_mutation=False)
                self.assertEqual("locked_harness_tampered" in res.reasons, tampered, res.reasons)

    def test_report_is_stale_once_the_branch_or_lock_changes(self) -> None:
        base = _git(self.repo, "rev-parse", "HEAD")
        self._commit(self._fix())
        lock_file = self.tmp / "lock.json"
        lock_file.write_text(self._relocked(), encoding="utf-8")
        report = self.tmp / "report.json"
        cmd = f'"{sys.executable}" -B -m unittest discover -s tests'
        common = ["--repo", str(self.repo), "--base", base, "--locked-hashes", str(lock_file)]
        verify = ["verify-report", "--report", str(report), *common]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(
                cli_main(["validate", *common, "--test-cmd", cmd, "--flaky-runs", "1", "--json-out", str(report)]), 0
            )
            self.assertEqual(cli_main(verify), 0)
            lock_file.write_text(json.dumps(self.lock), encoding="utf-8")
            self.assertEqual(cli_main(verify), 1)
            self.assertIn("locked_hashes_mismatch", out.getvalue())
            _git(self.repo, "commit", "--amend", "-m", "amended after approval")
            self.assertEqual(cli_main(verify), 1)
            self.assertIn("head_sha_mismatch", out.getvalue())

    def test_verify_report_rejects_unbound_and_rejected_reports(self) -> None:
        self.assertEqual(verify_report({"approved": True, "checks": {}}, "b", "h"), ["receipt_missing"])
        receipt = {"base_sha": "b", "head_sha": "h", "locked_hashes_sha256": None}
        self.assertEqual(verify_report({"approved": True, "checks": {"receipt": receipt}}, "b", "h"), [])
        self.assertEqual(
            verify_report({"approved": False, "checks": {"receipt": receipt}}, "x", "h"),
            ["report_not_approved", "base_sha_mismatch"],
        )

    def test_action_script_reads_the_lock_from_base(self) -> None:
        base = self._commit_lock_to_base()
        self._commit(self._fix())
        head = self._commit({LOCK: self._relocked()})
        text = (PROJECT_ROOT / "action.yml").read_text(encoding="utf-8")
        script = textwrap.dedent(re.search(r"\brun:\s*\|\n([\s\S]+)$", text).group(1))
        report = self.tmp / "action.json"
        env = {
            **os.environ,
            "GITHUB_ACTION_PATH": str(PROJECT_ROOT),
            "INPUT_BASE_REF": base,
            "INPUT_HEAD_REF": head,
            "INPUT_TEST_CMD": f'"{sys.executable}" -B -m unittest discover -s tests',
            "INPUT_LOCKED_HASHES_FILE": LOCK,
            "INPUT_FLAKY_RUNS": "1",
            "INPUT_REPORT_PATH": str(report),
            "INPUT_WRITE_STEP_SUMMARY": "false",
        }
        env.pop("GITHUB_OUTPUT", None)
        proc = subprocess.run([sys.executable, "-c", script], cwd=self.repo, env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("locked_harness_tampered", json.loads(report.read_text(encoding="utf-8"))["reasons"])


if __name__ == "__main__":
    unittest.main()
