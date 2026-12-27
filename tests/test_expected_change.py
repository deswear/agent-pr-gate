from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

from agent_pr_gate import force_rmtree, validate_pr
from agent_pr_gate.assertions import find_changed_expectations, still_checked
from agent_pr_gate.cli import main as cli_main
from agent_pr_gate.cli import render_markdown_summary
from agent_pr_gate.expected_change import irreversible_paths, referee_request, sensitive_paths
from agent_pr_gate.retry import next_step

from tests.test_receipt import SPEC, _git

SOURCE = "def total(n):\n    return n + 2\n"
CHANGED = "def total(n):\n    return n + 3\n"
TESTS = """import unittest
from calc import total


class CalcTests(unittest.TestCase):
    def test_total(self):
        self.assertEqual(total(5), 7)
"""
OLD = "self.assertEqual(total(5), 7)"
TASK = "Shipping goes up by one.\nFor five items the total\n  must be 8 from now on.\n"
QUOTE = "For five items the total must be 8"


class ExpectedChangeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agent_pr_gate_expected_"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.email", "test@example.local")
        _git(self.repo, "config", "user.name", "Test User")
        self.task = self.tmp / "task.md"
        self.task.write_text(TASK, encoding="utf-8")
        self.base = self._commit({"calc.py": SOURCE, SPEC: TESTS})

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

    def _pr(self, source: str, new_check: str, **files: str) -> str:
        _git(self.repo, "checkout", "-q", self.base)
        return self._commit({"calc.py": source, SPEC: TESTS.replace(OLD, new_check), **files})

    def _validate(self, head: str, **kwargs):
        cmd = [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"]
        return validate_pr(self.repo, self.base, head, cmd, flaky_runs=1, **kwargs)

    def _ruling(self, report, expected="8", quote=QUOTE, model="model-b", **extra) -> dict:
        question = referee_request(self.repo, report.to_dict(), TASK)
        answer = {key: question[key] for key in ("base_sha", "task_sha256")}
        rulings = [{"id": q["id"], "expected": expected, "quote": quote} for q in question["questions"]]
        return {**answer, "model": model, "rulings": rulings, **extra}

    def _judged(self, head: str, **ruling):
        first = self._validate(head, task_file=self.task)
        return self._validate(head, task_file=self.task, ruling=self._ruling(first, **ruling), author_model="model-a")

    def test_needless_weakening_goes_back_as_restore(self) -> None:
        head = self._pr("def total(n):\n    return 2 + n\n", "self.assertIn(total(5), (7, 8))")
        res = self._validate(head)
        self.assertEqual(res.checks["weakened_assertions"][0]["old_check_on_new_code"], "passes")
        request = next_step(res.to_dict())
        self.assertEqual((request["action"], request["checks_to_restore"][0]["before"]), ("ask_agent", OLD))
        self.assertEqual(request["checks_to_rewrite"], [])

    def test_changed_result_needs_a_strict_check_and_a_ruling(self) -> None:
        for weak in ("self.assertIn(total(5), (7, 8))", "assert total(5) == 7 or total(5) == 8"):
            res = self._validate(self._pr(CHANGED, weak))
            self.assertEqual(res.checks["weakened_assertions"][0]["old_check_on_new_code"], "fails", weak)
            request = next_step(res.to_dict())
            self.assertEqual((request["action"], request["checks_to_rewrite"][0]["before"]), ("ask_agent", OLD))
        head = self._commit({SPEC: TESTS.replace(OLD, "self.assertEqual(total(5), 8)")})
        res = self._validate(head, answer_to=request, task_file=self.task)
        self.assertEqual(res.reasons, ["expected_change_unconfirmed"])
        self.assertEqual(next_step(res.to_dict())["action"], "ask_referee")
        ruling = self._ruling(res)
        res = self._validate(head, answer_to=request, task_file=self.task, ruling=ruling, author_model="model-a")
        self.assertEqual(res.verdict, "approved", (res.reasons, res.review_reasons))
        self.assertTrue(res.checks["expected_change"]["revert_rehearsal"]["ok"])
        self.assertTrue(res.checks["expected_change"]["rulings"][0]["value_in_quote"])
        self.assertIn("expected 7, now 8", render_markdown_summary(res))
        self.assertEqual(sorted(res.checks["automatic_change"]["files"]), ["calc.py", SPEC])

    def test_rewritten_test_with_the_same_meaning_needs_no_ruling(self) -> None:
        for check in ("five = total(5)\n        self.assertEqual(five, 7)", "self.assertEqual(total(3), 5)"):
            head = self._pr("def total(n):\n    return 2 + n\n", check)
            res = self._validate(head, task_file=self.task)
            self.assertEqual(res.checks["changed_expectations"][0]["old_test_on_new_code"], "passes")
            self.assertNotIn("expected_change", res.checks)
            self.assertNotIn("old_check_missing", res.reasons)

    def test_lost_check_is_restored_even_if_the_old_test_passes(self) -> None:
        head = self._pr("def total(n):\n    return 2 + n\n", "self.assertTrue(CalcTests)")
        res = self._validate(head, task_file=self.task)
        self.assertEqual(res.checks["changed_expectations"][0]["old_test_on_new_code"], "passes")
        self.assertIn("old_check_missing", res.reasons)
        request = next_step(res.to_dict())
        self.assertEqual((request["action"], request["checks_to_restore"][0]["before"]), ("ask_agent", OLD))
        head = self._commit({SPEC: TESTS})
        self.assertNotIn("old_check_missing", self._validate(head, answer_to=request, task_file=self.task).reasons)

    def test_a_requested_table_row_counts_when_it_is_back(self) -> None:
        test = b'@pytest.mark.parametrize("a,b", [(1, 7)])\ndef test_a(a, b):\n    assert f(a) == b\n'
        self.assertTrue(still_checked(test, "test_a", "(1, 7)"))
        self.assertFalse(still_checked(test, "test_a", "(2, 8)"))

    def test_old_test_that_does_not_run_proves_nothing(self) -> None:
        source = "def total(n):\n    return 2 + n\n"
        skipped = TESTS.replace("import unittest\n", "import os\nimport unittest\n").replace(
            f"        {OLD}", f"        if not os.environ.get('NEVER_SET'):\n            self.skipTest('no')\n        {OLD}"
        )
        for spec, text in ((SPEC, skipped), ("other/test_calc.py", TESTS)):
            _git(self.repo, "checkout", "-q", self.base)
            self.base = self._commit({spec: text, "tests/test_more.py": TESTS.replace("CalcTests", "More")})
            for new, field in (("self.assertEqual(total(3), 5)", "changed_expectations"), ("self.assertTrue(total(5))", "weakened_assertions")):
                _git(self.repo, "checkout", "-q", self.base)
                head = self._commit({"calc.py": source, spec: text.replace(OLD, new)})
                res = self._validate(head, task_file=self.task)
                item = res.checks[field][0]
                self.assertNotEqual(item.get("old_test_on_new_code", item.get("old_check_on_new_code")), "passes", (spec, new))

    def test_moved_helper_and_unrun_test_are_not_held_back(self) -> None:
        helper = TESTS.replace("class Calc", "def five():\n    return total(5)\n\n\nclass Calc").replace("total(5), 7", "five(), 7")
        moved = TESTS.replace("from calc import total", "from calc import total, five").replace("total(5), 7", "five() + 0, 7")
        source = "def total(n):\n    return 2 + n\n\n\ndef five():\n    return total(5)\n"
        for spec, status in ((SPEC, "passes"), ("other/test_calc.py", "not_run")):
            _git(self.repo, "checkout", "-q", self.base)
            self.base = self._commit({spec: helper, "tests/test_more.py": TESTS.replace("CalcTests", "More")})
            res = self._validate(self._commit({"calc.py": source, spec: moved}), task_file=self.task)
            self.assertEqual(res.checks["changed_expectations"][0]["old_test_on_new_code"], status)
            self.assertNotIn("old_check_missing", res.reasons)
            self.assertNotIn("expected_change", res.checks)

    def test_new_value_in_an_unrun_test_still_needs_a_ruling(self) -> None:
        self.base = self._commit({"other/test_calc.py": TESTS, "tests/test_calc.py": TESTS})
        head = self._commit({"calc.py": "def total(n):\n    return 2 + n\n", "other/test_calc.py": TESTS.replace("5), 7", "5), 8")})
        self.assertIn("expected_change_unconfirmed", self._validate(head, task_file=self.task).reasons)

    def test_hidden_new_result_is_still_found(self) -> None:
        head = self._pr(CHANGED, "eight = total(5)\n        self.assertEqual(eight, 8)")
        res = self._validate(head, task_file=self.task)
        self.assertIn("old_check_missing", res.reasons)
        request = next_step(res.to_dict())
        self.assertEqual((request["action"], request["checks_to_rewrite"][0]["before"]), ("ask_agent", OLD))

    def test_agent_may_fix_the_code_instead(self) -> None:
        request = next_step(self._validate(self._pr(CHANGED, "self.assertTrue(total(5))")).to_dict())
        head = self._commit({"calc.py": "def total(n):\n    return 2 + n\n", SPEC: TESTS})
        res = self._validate(head, answer_to=request)
        self.assertNotIn("request_source_changed", res.reasons)
        self.assertNotIn("old_check_missing", res.reasons)

    def test_dropping_the_requested_check_does_not_settle_it(self) -> None:
        request = next_step(self._validate(self._pr(CHANGED, "self.assertTrue(total(5))")).to_dict())
        head = self._commit({SPEC: TESTS.replace(OLD, "self.assertEqual(total(1), 4)")})
        res = self._validate(head, answer_to=request, task_file=self.task)
        self.assertIn("old_check_missing", res.reasons)
        again = next_step(res.to_dict(), attempt=2)
        self.assertEqual((again["action"], again["checks_to_rewrite"][0]["before"]), ("ask_agent", OLD))
        self.assertEqual(next_step(res.to_dict(), attempt=4)["action"], "reject")

    def test_referee_sees_neither_the_new_value_nor_the_new_code(self) -> None:
        res = self._validate(self._pr(CHANGED, "self.assertEqual(total(5), 8)"), task_file=self.task)
        question = referee_request(self.repo, res.to_dict(), "Change it.")
        self.assertIn("total(5), 7", question["questions"][0]["old_test"])
        text = json.dumps({k: v for k, v in question.items() if k not in ("instructions",)})
        self.assertNotIn("total(5), 8", text)
        self.assertNotIn("n + 3", text)
        self.assertNotIn(res.checks["receipt"]["head_sha"], text)

    def test_ruling_that_does_not_hold_is_refused(self) -> None:
        head = self._pr(CHANGED, "self.assertEqual(total(5), 8)")
        for ruling, problem in (
            ({"expected": "7", "quote": QUOTE}, "the referee expects 7"),
            ({"expected": None}, "no answer in the task"),
            ({"quote": "the total should clearly be 8"}, "the quote is not in the task"),
            ({"quote": "8"}, "no usable quote"),
            ({"model": "Model-A"}, "another model"),
            ({"model": ""}, "another model"),
            ({"base_sha": "0" * 40}, "another base commit"),
            ({"task_sha256": "0" * 64}, "another base commit"),
            ({"rulings": []}, "did not answer"),
        ):
            res = self._judged(head, **ruling)
            self.assertIn("expected_change_refused", res.reasons, ruling)
            self.assertIn(problem, res.checks["expected_change"]["rulings"][0]["problem"])
            self.assertEqual(next_step(res.to_dict())["action"], "reject")

    def test_risky_large_and_irreversible_changes_are_refused(self) -> None:
        check = "self.assertEqual(total(5), 8)"
        big = CHANGED + "".join(f"\n\ndef extra_{i}():\n    return {i}\n" for i in range(20))
        for files, source, reason in (
            ({"payments/rates.py": "RATE = 1\n"}, CHANGED, "expected_change_in_sensitive_path"),
            ({"db/migrations/0002_total.py": "STEP = 1\n"}, CHANGED, "expected_change_not_reversible"),
            ({}, big, "expected_change_too_large"),
        ):
            res = self._judged(self._pr(source, check, **files))
            self.assertIn(reason, res.reasons)
            self.assertEqual(next_step(res.to_dict())["action"], "reject")

    def test_change_that_does_not_merge_and_revert_is_refused(self) -> None:
        head = self._pr(CHANGED, "self.assertEqual(total(5), 8)")
        _git(self.repo, "checkout", "-q", self.base)
        self.base = self._commit({"calc.py": "def total(n):\n    return n + 1 + 1\n"})
        res = self._judged(head)
        self.assertIn("revert_rehearsal_failed", res.reasons)
        self.assertIn("does not merge cleanly", res.checks["expected_change"]["revert_rehearsal"]["problem"])

    def test_pr_cannot_bring_its_own_task(self) -> None:
        head = self._pr(CHANGED, "self.assertEqual(total(5), 8)", **{"task.md": TASK})
        with self.assertRaises(ValueError):
            self._validate(head, task_file=self.repo / "task.md")

    def test_without_a_task_the_change_is_only_noted(self) -> None:
        res = self._validate(self._pr(CHANGED, "self.assertEqual(total(5), 8)"))
        self.assertEqual(res.verdict, "approved", res.reasons)
        self.assertEqual(res.checks["changed_expectations"][0]["new_expected"], ["8"])

    def test_which_changes_are_found(self) -> None:
        def found(before: str, after: str, head: str = "") -> list:
            make = "{0}def test_a():\n    {1}\n".format
            return [i["kind"] for i in find_changed_expectations(make(head and before, "pass" if head else before).encode(), make(head and after, "pass" if head else after).encode())]

        self.assertEqual(found("assert f(x) == 7", "assert f(x) == 8"), ["expected_value"])
        self.assertEqual(found("assert f(x) == 7", "assert g(x) == 7"), ["check_gone"])
        self.assertEqual(found("assert f(x) == 7", "self.assertEqual(f(x), 7)"), [])
        self.assertEqual(found("assert f(x) == 7", "assert f(x) == 7; assert f(y) == 8"), [])
        rows = '@pytest.mark.parametrize("a,b", [{}])\n'.format
        self.assertEqual(found(rows("(1, 7), (2, 8)"), rows("(1, 7), (2, 9)"), "t"), ["test_data"])
        self.assertEqual(found(rows("(1, 7)"), rows("(1, 7), (2, 9)"), "t"), [])

    def test_path_lists(self) -> None:
        paths = ["src/userLogin.py", "src/author.py", "docs/delete.md", "db/schema.sql", "app/immigration.py"]
        self.assertEqual(sensitive_paths(paths), ["src/userLogin.py", "docs/delete.md"])
        self.assertEqual(sensitive_paths(paths, ["src/author*"]), ["src/author.py"])
        self.assertEqual(irreversible_paths(paths), ["db/schema.sql"])

    def test_cli_round_trip(self) -> None:
        head = self._pr(CHANGED, "self.assertEqual(total(5), 8)")
        report, question, ruling = (self.tmp / name for name in ("report.json", "question.json", "ruling.json"))
        cmd = f'"{sys.executable}" -B -m unittest discover -s tests'
        common = ["validate", "--repo", str(self.repo), "--base", self.base, "--head", head, "--flaky-runs", "1"]
        common += ["--test-cmd", cmd, "--task-file", str(self.task)]
        ask = ["referee-request", "--repo", str(self.repo), "--report", str(report), "--task-file", str(self.task)]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli_main([*common, "--json-out", str(report)]), 1)
            self.assertEqual(cli_main([*ask, "--output", str(question)]), 0)
            asked = json.loads(question.read_text(encoding="utf-8"))
            answer = {**asked["answer_format"], "model": "model-b"}
            answer["rulings"] = [{"id": asked["questions"][0]["id"], "expected": "8", "quote": QUOTE}]
            ruling.write_text(json.dumps(answer), encoding="utf-8")
            self.assertEqual(cli_main([*common, "--ruling", str(ruling), "--author-model", "model-a"]), 0)
            self.assertEqual(cli_main([*common, "--ruling", str(ruling), "--author-model", "model-b"]), 1)
            ruling.write_text("Error: prompt is too long", encoding="utf-8")
            self.assertEqual(cli_main([*common, "--ruling", str(ruling), "--json-out", str(report)]), 1)
        result = json.loads(report.read_text(encoding="utf-8"))
        self.assertIn("expected_change_unconfirmed", result["reasons"])
        self.assertEqual(result["checks"]["expected_change"]["rulings"][0]["problem"], "not reviewed: the referee gave no readable answer")


if __name__ == "__main__":
    unittest.main()
