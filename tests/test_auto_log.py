from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agent_pr_gate import force_rmtree
from agent_pr_gate.auto_log import create_log, may_merge, read_log, record_merge, record_revert, reopen
from agent_pr_gate.cli import main as cli_main

from tests.test_receipt import _git

START = datetime(2027, 1, 1, tzinfo=timezone.utc)


def _at(hours: float) -> datetime:
    return START + timedelta(hours=hours)


def _report(*files: str, automatic: bool = True, approved: bool = True) -> dict:
    mark = {"automatic_change": {"kind": "expected_result", "files": list(files)}} if automatic else {}
    return {"approved": approved, "checks": {"changed_files": list(files), **mark}}


class AutoLogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agent_pr_gate_auto_"))
        self.log = self.tmp / "log.json"
        create_log(self.log)

    def tearDown(self) -> None:
        force_rmtree(self.tmp)

    def _ask(self, hours: float, *files: str, **kwargs) -> str:
        return may_merge(read_log(self.log), _report(*files, **kwargs), now=_at(hours))["action"]

    def test_same_file_waits_until_the_cooldown_ends(self) -> None:
        self.assertTrue(record_merge(self.log, _report("a.py", "tests/test_a.py"), "c1", _at(0)))
        self.assertEqual(self._ask(1, "a.py"), "wait")
        self.assertEqual(self._ask(1, "a.py", automatic=False), "wait")
        self.assertEqual(self._ask(1, "b.py"), "merge")
        self.assertEqual(self._ask(48, "a.py"), "merge")

    def test_reverted_change_no_longer_holds_its_files(self) -> None:
        record_merge(self.log, _report("a.py"), "c1", _at(0))
        record_revert(self.log, "c1", _at(1))
        self.assertEqual(self._ask(2, "a.py"), "merge")

    def test_switch_closes_after_repeated_reverts_and_only_reopen_opens_it(self) -> None:
        for number in (1, 2):
            record_merge(self.log, _report(f"{number}.py"), f"c{number}", _at(number))
            record_revert(self.log, f"c{number}", _at(number + 10))
        self.assertEqual(self._ask(20, "z.py"), "stop")
        self.assertEqual(self._ask(9000, "z.py"), "stop")
        self.assertEqual(self._ask(20, "z.py", automatic=False), "merge")
        reopen(self.log, _at(21))
        self.assertEqual(self._ask(22, "z.py"), "merge")

    def test_reverts_far_apart_do_not_close_the_switch(self) -> None:
        for number, hours in ((1, 0), (2, 200)):
            record_merge(self.log, _report(f"{number}.py"), f"c{number}", _at(hours))
            record_revert(self.log, f"c{number}", _at(hours + 1))
        self.assertEqual(self._ask(300, "z.py"), "merge")

    def test_log_cannot_be_reset_or_misused(self) -> None:
        with self.assertRaises(FileExistsError):
            create_log(self.log)
        self.assertFalse(record_merge(self.log, _report("a.py", automatic=False), "c1"))
        with self.assertRaises(ValueError):
            record_merge(self.log, _report("a.py", approved=False), "c1")
        with self.assertRaises(ValueError):
            record_revert(self.log, "never-merged")
        record_merge(self.log, _report("a.py"), "c1")
        record_revert(self.log, "c1")
        with self.assertRaises(ValueError):
            record_revert(self.log, "c1")
        self.assertEqual(self._ask(0, "a.py", approved=False), "stop")
        for broken in ("", "{}", '[{"kind": "merged"}]', '[{"kind": "other", "at": "2027-01-01T00:00:00+00:00"}]'):
            self.log.write_text(broken, encoding="utf-8")
            with self.assertRaises(ValueError):
                read_log(self.log)

    def test_cli(self) -> None:
        report = self.tmp / "report.json"
        report.write_text(json.dumps(_report("a.py")), encoding="utf-8")
        log = ["--log", str(self.log)]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli_main(["auto-log", "init", *log]), 2)
            self.assertEqual(cli_main(["auto-log", "check", *log, "--report", str(report)]), 0)
            self.assertEqual(cli_main(["auto-log", "merged", *log, "--report", str(report), "--commit", "c1"]), 0)
            self.assertEqual(cli_main(["auto-log", "check", *log, "--report", str(report)]), 1)
            self.assertEqual(cli_main(["auto-log", "reverted", *log, "--commit", "c1"]), 0)
            self.assertEqual(cli_main(["auto-log", "reverted", *log]), 2)
            self.assertEqual(cli_main(["auto-log", "check", "--log", str(self.tmp / "none.json"), "--report", str(report)]), 2)

    def test_revert_check_on_the_current_branch(self) -> None:
        repo = self.tmp / "repo"
        repo.mkdir()
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.email", "test@example.local")
        _git(repo, "config", "user.name", "Test User")

        def commit(**files: str) -> str:
            for name, text in files.items():
                (repo / f"{name}.py").write_text(text, encoding="utf-8", newline="\n")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "change")
            return _git(repo, "rev-parse", "HEAD")

        def check(sha: str) -> int:
            cmd = f'"{sys.executable}" -B user.py'
            with contextlib.redirect_stdout(io.StringIO()):
                return cli_main(["revert-check", "--repo", str(repo), "--commit", sha, "--test-cmd", cmd])

        commit(calc="VALUE = 7\n", user="import calc\nassert calc.VALUE\n")
        changed = commit(calc="VALUE = 8\n")
        commit(other="X = 1\n")
        self.assertEqual(check(changed), 0)
        commit(user="import calc\nassert calc.VALUE == 8\n")
        self.assertEqual(check(changed), 1)  # reverts cleanly, but newer code depends on it
        commit(calc="VALUE = 9\n", user="import calc\nassert calc.VALUE\n")
        self.assertEqual(check(changed), 1)  # a later change of the same line
        self.assertEqual((repo / "calc.py").read_text(encoding="utf-8"), "VALUE = 9\n")


if __name__ == "__main__":
    unittest.main()
