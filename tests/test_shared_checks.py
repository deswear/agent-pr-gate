"""Checks shared with callers that run the gate as a library: data age, removed assertions, versions, failure category."""

import inspect
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from unittest import mock

import agent_pr_gate
from agent_pr_gate import build_secret_scrubbed_env, force_rmtree, validate_pr
from agent_pr_gate.cli import main
from agent_pr_gate.data_age import check_data_stamps
from agent_pr_gate.false_alarms import record_rejection, set_verdict, summarize
from agent_pr_gate.gate import ValidationResult, failure_category
from tests.test_validator_adversarial import _commit_pr_branch, _create_base_repo, _git

NOW = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)
JS_TEST = "test('add', () => {\n  assert.equal(add(2, 3), 5);\n  assert.equal(add(0, 0), 0);\n});\n"


class DataAgeTests(unittest.TestCase):
    def test_fresh_stamps_in_three_formats_pass(self) -> None:
        stamps = {"iso": "2026-01-02T11:30:00Z", "seconds": NOW.timestamp() - 60, "ms": (NOW.timestamp() - 60) * 1000}
        self.assertTrue(check_data_stamps(stamps, 3600, now=NOW)["fresh"])

    def test_old_future_and_unreadable_stamps_are_named(self) -> None:
        stamps = {
            "old": (NOW - timedelta(hours=2)).isoformat(),
            "future": (NOW + timedelta(hours=1)).isoformat(),
            "text": "yesterday",
            "flag": True,
            "nan": float("nan"),
        }
        result = check_data_stamps(stamps, 3600, now=NOW)
        self.assertFalse(result["fresh"])
        self.assertEqual(result["stale"], ["old"])
        self.assertEqual(result["invalid"], ["future", "text", "flag", "nan"])

    def test_empty_stamps_are_not_fresh(self) -> None:
        self.assertFalse(check_data_stamps({}, 3600, now=NOW)["fresh"])


class SharedGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agent_pr_gate_test_"))
        self.repo = _create_base_repo(self.tmp)
        self.test_cmd = [sys.executable, "-B", "-c", "pass"]

    def tearDown(self) -> None:
        force_rmtree(self.tmp)

    def _docs_pr(self) -> None:
        _commit_pr_branch(self.repo, "pr", lambda r: (r / "README.md").write_text("hello\n", encoding="utf-8"))

    def _js_pr(self, new_test: str) -> None:
        (self.repo / "add.js").write_text("export const add = (a, b) => a + b;\n", encoding="utf-8")
        (self.repo / "add.test.js").write_text(JS_TEST, encoding="utf-8")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-m", "add js")

        def edit(r: Path) -> None:
            (r / "add.js").write_text("export const add = (a, b) => b + a;\n", encoding="utf-8")
            (r / "add.test.js").write_text(new_test, encoding="utf-8")

        _commit_pr_branch(self.repo, "pr", edit)

    def _run(self, **options) -> ValidationResult:
        options = {"flaky_runs": 1, "enable_mutation": False, "check_base_test_regression": False, **options}
        return validate_pr(self.repo, "main", "pr", self.test_cmd, **options)

    def test_stale_data_blocks_only_when_the_caller_passes_stamps(self) -> None:
        self._docs_pr()
        self.assertEqual(self._run().reasons, [])
        old = self._run(data_stamps={"prices": "2020-01-01T00:00:00Z"})
        self.assertEqual(old.reasons, ["stale_data"])
        self.assertEqual(old.checks["data_age"]["stale"], ["prices"])

    def test_assertion_replaced_together_with_code_is_a_warning_in_other_languages(self) -> None:
        self._js_pr(JS_TEST.replace("5", "6"))
        result = self._run()
        self.assertEqual(result.checks["assertions_changed_with_code"], ["add.test.js"])
        self.assertTrue(any("add.test.js" in text for text in result.checks["warnings"]))
        self.assertNotIn("assertion_changed_with_code", result.reasons)

    def test_assertion_replaced_together_with_code_can_block(self) -> None:
        self._js_pr(JS_TEST.replace("5", "6"))
        result = self._run(block_changed_assertions=True)
        self.assertIn("assertion_changed_with_code", result.reasons)

    def test_a_moved_assertion_is_not_a_changed_one(self) -> None:
        lines = JS_TEST.splitlines()
        self._js_pr("\n".join([lines[0], lines[2], lines[1], lines[3]]) + "\n")
        self.assertNotIn("assertions_changed_with_code", self._run(block_changed_assertions=True).checks)

    def test_report_names_the_gate_version(self) -> None:
        self._docs_pr()
        self.assertEqual(self._run().checks["receipt"]["gate_version"], agent_pr_gate.__version__)

    def test_cli_passes_the_stamp_file(self) -> None:
        self._docs_pr()
        stamps = self.tmp / "stamps.json"
        stamps.write_text(json.dumps({"prices": "2020-01-01T00:00:00Z"}), encoding="utf-8")
        report = self.tmp / "report.json"
        args = ["validate", "--repo", str(self.repo), "--base", "main", "--head", "pr", "--test-cmd", "git --version", "--no-mutation"]
        with redirect_stdout(StringIO()):
            self.assertEqual(main([*args, "--flaky-runs", "1", "--data-stamps", str(stamps), "--json-out", str(report)]), 1)
        self.assertEqual(json.loads(report.read_text(encoding="utf-8"))["reasons"], ["stale_data"])

    def test_cli_refuses_a_stamp_file_that_is_not_an_object(self) -> None:
        self._docs_pr()
        stamps = self.tmp / "stamps.json"
        stamps.write_text("[]", encoding="utf-8")
        with redirect_stderr(StringIO()):
            code = main(["validate", "--repo", str(self.repo), "--base", "main", "--head", "pr", "--test-cmd", "git --version", "--data-stamps", str(stamps)])
        self.assertEqual(code, 2)


class UnattendedOptionsTests(unittest.TestCase):
    def test_every_option_exists_and_is_off_by_default(self) -> None:
        parameters = inspect.signature(validate_pr).parameters
        self.assertTrue(agent_pr_gate.UNATTENDED_OPTIONS)
        for name, value in agent_pr_gate.UNATTENDED_OPTIONS.items():
            self.assertNotEqual(parameters[name].default, value)


class FailureCategoryTests(unittest.TestCase):
    def test_categories(self) -> None:
        base_red = {"base_vs_pr_flake": {"classification": "preexisting_base_flake_or_failure"}, "failure_kind": "deterministic_fail"}
        cases = [
            ("passed", [], {}),
            ("security_or_scope", ["secret_access", "flaky_or_failing_test"], {}),
            ("base_already_red", ["flaky_or_failing_test"], base_red),
            ("flaky_intermittent", ["flaky_or_failing_test"], {"failure_kind": "flaky_intermittent"}),
            ("deterministic_fail", ["flaky_or_failing_test"], {"failure_kind": "deterministic_fail"}),
            ("weak_tests", ["mutation_not_killed"], {}),
            ("weak_tests", ["renamed_test_weaker"], {}),
            ("build_or_smoke_failed", ["smoke_failed"], {}),
            ("other", ["empty_diff"], {}),
        ]
        for expected, reasons, checks in cases:
            with self.subTest(expected):
                self.assertEqual(failure_category(ValidationResult(not reasons, reasons, checks)), expected)


class ScrubbedEnvTests(unittest.TestCase):
    def test_more_provider_variables_are_removed(self) -> None:
        with mock.patch.dict(os.environ, {"GROK_SESSION": "a", "XAI_SESSION": "b", "BINANCE_ID": "c", "PLAIN": "d"}):
            env = build_secret_scrubbed_env()
        self.assertEqual([name for name in ("GROK_SESSION", "XAI_SESSION", "BINANCE_ID", "PLAIN") if name in env], ["PLAIN"])


class FalseAlarmTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.log = Path(self.dir.name) / "alarms.jsonl"

    def tearDown(self) -> None:
        self.dir.cleanup()

    def _report(self, *reasons: str, head: str = "h1") -> dict:
        return {"approved": not reasons, "reasons": list(reasons), "checks": {"receipt": {"base_sha": "b", "head_sha": head}, "total_diff_lines": 4}}

    def test_rate_counts_only_rejections_a_person_judged(self) -> None:
        record_rejection(self.log, self._report("assert_relaxed", "test_deleted"), "repo#1")
        record_rejection(self.log, self._report("assert_relaxed", head="h2"), "repo#2")
        record_rejection(self.log, self._report("assert_relaxed", head="h3"), "repo#3")
        set_verdict(self.log, "repo#1", false_alarm=True)
        set_verdict(self.log, "repo#2", false_alarm=False)
        summary = summarize(self.log)
        self.assertEqual((summary["rejections"], summary["judged"], summary["false_alarms"]), (3, 2, 1))
        self.assertEqual(summary["false_alarm_rate"], 0.5)
        self.assertEqual(summary["per_reason"]["assert_relaxed"], {"rejections": 3, "judged": 2, "false_alarms": 1})
        self.assertEqual(summary["per_reason"]["test_deleted"], {"rejections": 1, "judged": 1, "false_alarms": 1})

    def test_no_rate_without_a_judged_rejection(self) -> None:
        record_rejection(self.log, self._report("assert_relaxed"), "repo#1")
        self.assertIsNone(summarize(self.log)["false_alarm_rate"])

    def test_approved_and_repeated_reports_are_not_logged(self) -> None:
        self.assertFalse(record_rejection(self.log, self._report(), "repo#1"))
        self.assertTrue(record_rejection(self.log, self._report("assert_relaxed"), "repo#1"))
        self.assertFalse(record_rejection(self.log, self._report("assert_relaxed"), "repo#1"))
        self.assertEqual(summarize(self.log)["rejections"], 1)

    def test_a_later_verdict_replaces_the_earlier_one(self) -> None:
        record_rejection(self.log, self._report("assert_relaxed"), "repo#1")
        set_verdict(self.log, "repo#1", false_alarm=True)
        set_verdict(self.log, "repo#1", false_alarm=False)
        self.assertEqual(summarize(self.log)["false_alarms"], 0)

    def test_verdict_for_an_unknown_item_and_a_broken_log_are_errors(self) -> None:
        record_rejection(self.log, self._report("assert_relaxed"), "repo#1")
        with self.assertRaises(ValueError):
            set_verdict(self.log, "repo#9", false_alarm=True)
        self.log.write_text("not json\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            summarize(self.log)

    def test_cli(self) -> None:
        report = Path(self.dir.name) / "report.json"
        report.write_text(json.dumps(self._report("assert_relaxed")), encoding="utf-8")
        base = ["--log", str(self.log)]
        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(["false-alarms", "record", *base, "--item", "repo#1", "--report", str(report)]), 0)
            self.assertEqual(main(["false-alarms", "wrong", *base, "--item", "repo#1"]), 0)
            out.truncate(0), out.seek(0)
            self.assertEqual(main(["false-alarms", "summary", *base]), 0)
        self.assertEqual(json.loads(out.getvalue())["false_alarms"], 1)
        with redirect_stderr(StringIO()):
            self.assertEqual(main(["false-alarms", "wrong", *base, "--item", "none"]), 2)
            self.assertEqual(main(["false-alarms", "record", *base]), 2)


if __name__ == "__main__":
    unittest.main()
