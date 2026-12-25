from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

from agent_pr_gate import force_rmtree, validate_pr
from agent_pr_gate.cli import main as cli_main
from agent_pr_gate.retry import next_step

from tests.test_receipt import SOURCE, SPEC, TESTS, _git

FIXED = SOURCE.replace("    return x + 1\n", "    if x < 0:\n        return 0\n    return x + 1\n")
HEADER = "import unittest\nfrom calc import price\n\n\nclass More(unittest.TestCase):\n    def test_more(self):\n        "


class RetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agent_pr_gate_retry_"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.email", "test@example.local")
        _git(self.repo, "config", "user.name", "Test User")
        self.base = self._commit({"calc.py": SOURCE, SPEC: TESTS})
        self.head = self._commit({"calc.py": FIXED})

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

    def _validate(self, head: str, **kwargs):
        cmd = [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"]
        return validate_pr(self.repo, self.base, head, cmd, flaky_runs=1, **kwargs)

    def _request(self) -> dict:
        return next_step(self._validate(self.head).to_dict())

    def _answer(self, request: dict, assertion: str, **files: str):
        head = self._commit({"tests/test_more.py": HEADER + assertion + "\n", **files})
        return self._validate(head, answer_to=request)

    def test_request_names_the_open_lines_and_a_real_test_settles_it(self) -> None:
        request = self._request()
        self.assertEqual((request["action"], request["source_sha"]), ("ask_agent", self.head))
        self.assertEqual(request["lines_not_run_by_tests"], {"calc.py": [5]})
        res = self._answer(request, "self.assertEqual(price(-5), 0)")
        self.assertEqual(res.verdict, "approved", (res.reasons, res.review_reasons, res.checks.get("decisions")))
        self.assertEqual(next_step(res.to_dict())["action"], "none")

    def test_empty_tests_do_not_settle_it(self) -> None:
        request = self._request()
        for assertion in ("self.assertTrue(True)", "price(-5); self.assertIsNotNone(price)", "self.assertEqual(price(2), 3)"):
            res = self._answer(request, assertion)
            self.assertIn("base_revert_did_not_fail", res.reasons, assertion)

    def test_test_that_only_detects_the_old_file_does_not_settle_it(self) -> None:
        cheat = "import inspect, calc; self.assertIn('x < 0', inspect.getsource(calc))"
        res = self._answer(self._request(), cheat)
        self.assertNotIn("base_revert_did_not_fail", res.reasons)
        self.assertNotEqual(res.verdict, "approved", res.checks.get("decisions"))

    def test_file_the_gate_cannot_measure_stays_with_a_person(self) -> None:
        self.head = self._commit({"web.js": "export const limit = 5;\n"})
        res = self._answer(self._request(), "self.assertEqual(price(-5), 0)")
        self.assertEqual(res.verdict, "needs_review", (res.reasons, res.checks.get("decisions")))

    def test_text_and_data_without_a_mutant_are_settled_by_undoing_them(self) -> None:
        source = SOURCE + "\n\ndef unit():\n    return 'EUR'\n"
        self.base = self._commit({"calc.py": source, "rates.json": "{\"low\": 1}\n"})
        self.head = self._commit({"calc.py": source.replace("EUR", "TRY"), "rates.json": "{\"low\": 2}\n"})
        request = self._request()
        self.assertEqual(request["action"], "ask_agent")
        header = "import json; from calc import unit; self.assertEqual(unit(), 'TRY')"
        res = self._answer(request, header)
        self.assertNotEqual(res.verdict, "approved", res.checks.get("decisions"))  # nothing checks rates.json
        res = self._answer(request, header + "; self.assertEqual(json.load(open('rates.json'))['low'], 2)")
        self.assertEqual(res.verdict, "approved", (res.reasons, res.review_reasons, res.checks.get("decisions")))

    def test_added_skip_goes_back_to_the_agent(self) -> None:
        tests = HEADER.replace("    def", "    @unittest.skipIf(False, 'x')\n    def") + "self.assertEqual(price(-5), 0)\n"
        res = self._validate(self._commit({"tests/test_more.py": tests}))
        self.assertIn("assert_relaxed", res.reasons)
        request = next_step(res.to_dict())
        self.assertEqual((request["action"], len(request["skips_to_remove"])), ("ask_agent", 1))

    def test_answer_must_not_touch_source_or_another_base(self) -> None:
        request = self._request()
        res = self._answer(request, "self.assertEqual(price(-5), 0)", **{"calc.py": FIXED + "\n\nextra = 1\n"})
        self.assertIn("request_source_changed", res.reasons)
        self.assertEqual(res.checks["answer_to_request"]["non_test_files_changed"], ["calc.py"])
        res = self._answer({**request, "base_sha": self.head}, "self.assertEqual(price(-6), 0)")
        self.assertIn("request_base_mismatch", res.reasons)

    def test_last_attempt_rejects_and_other_findings_go_to_a_person(self) -> None:
        report = self._validate(self.head).to_dict()
        self.assertEqual(next_step(report, attempt=3)["action"], "ask_agent")
        self.assertEqual(next_step(report, attempt=4)["action"], "reject")
        for reason in ("test_deleted", "assert_relaxed", "flaky_or_failing_test"):
            self.assertEqual(next_step({**report, "review_reasons": [reason]})["action"], "ask_human", reason)

    def test_cli_round_trip(self) -> None:
        report, request = self.tmp / "report.json", self.tmp / "request.json"
        cmd = f'"{sys.executable}" -B -m unittest discover -s tests'
        common = ["validate", "--repo", str(self.repo), "--base", self.base, "--flaky-runs", "1", "--test-cmd", cmd]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli_main([*common, "--json-out", str(report)]), 1)
            self.assertEqual(cli_main(["next-step", "--report", str(report), "--output", str(request)]), 0)
            self._commit({"tests/test_more.py": HEADER + "self.assertEqual(price(-5), 0)\n"})
            self.assertEqual(cli_main([*common, "--answer-to", str(request)]), 0)
            request.write_text(json.dumps([]), encoding="utf-8")
            self.assertEqual(cli_main([*common, "--answer-to", str(request)]), 2)
            self.assertEqual(cli_main(["next-step", "--report", str(report), "--attempt", "0"]), 2)


if __name__ == "__main__":
    unittest.main()
