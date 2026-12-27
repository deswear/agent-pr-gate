"""A test that got a new name and new code sits a second exam: it counts as kept only if it protects as much as before."""

import unittest
from pathlib import Path

from agent_pr_gate.cli import render_markdown_summary
from agent_pr_gate.gate import validate_pr
from agent_pr_gate.retry import next_step
from agent_pr_gate.rewritten import lost_check, pair_rewritten_tests, with_new_names
from tests import test_renamed_tests as renames
from tests.test_validator_adversarial import _git

HEAD, POSITIVE, _method = renames.HEAD, renames.POSITIVE, renames._method
OLD = "        total = calc.add(2, 3)\n        self.assertEqual(total, 5)\n"
KEPT = "        first, second = 2, 3\n        total = calc.add(first, second)\n        self.assertEqual(total, 5)\n"
BASE = HEAD + _method("test_add", OLD) + _method("test_positive", POSITIVE)


def _new(body: str, name: str = "test_sum_of_two", before: str = "") -> str:
    return HEAD + before + _method(name, body) + _method("test_positive", POSITIVE)


class RewrittenTestsTests(unittest.TestCase):
    setUp = renames.RenamedTestsTests.setUp
    tearDown = renames.RenamedTestsTests.tearDown
    _check_pr = renames.RenamedTestsTests._check

    def _check(self, new_test: str, base_test: str = BASE, **options):
        return self._check_pr(new_test, base_test, **options)

    def _failed(self, res, why: str) -> None:
        self.assertFalse(res.approved)
        self.assertIn("renamed_test_weaker", res.reasons)
        self.assertNotIn("test_deleted", res.reasons)
        item = res.checks["rewritten_tests"][0]
        self.assertEqual(item["status"], "failed")
        self.assertIn(why, item["why"])

    def test_new_name_and_new_code_with_the_same_protection(self) -> None:
        res = self._check(_new(KEPT))
        self.assertEqual(res.reasons, [])
        self.assertTrue(res.approved)
        item = res.checks["rewritten_tests"][0]
        self.assertEqual((item["before"], item["after"], item["status"]), ("CalcTests.test_add", "CalcTests.test_sum_of_two", "passed"))
        self.assertGreater(item["planted_bugs"]["caught_by_old"], 0)
        self.assertIn("`CalcTests.test_sum_of_two`", render_markdown_summary(res))

    def test_a_weaker_check_fails(self) -> None:
        self._failed(self._check(_new(KEPT.replace("assertEqual(total, 5)", "assertIsNotNone(total)"))), "weaker")

    def test_a_check_that_is_gone_fails(self) -> None:
        base = BASE.replace("self.assertEqual(total, 5)\n", "self.assertEqual(total, 5)\n        self.assertEqual(calc.add(0, 1), 1)\n")
        more = KEPT + "        self.assertTrue(calc.is_positive(2))\n"
        self._failed(self._check(_new(more), base), "gone")

    def test_an_expected_error_that_is_gone_fails(self) -> None:
        base = BASE.replace("self.assertEqual(total, 5)\n", "self.assertEqual(total, 5)\n        self.assertRaises(TypeError, calc.add, 2)\n")
        self._failed(self._check(_new(KEPT + "        self.assertTrue(calc.is_positive(2))\n"), base), "gone")

    def test_a_check_that_tests_nothing_any_more_fails(self) -> None:
        res = self._check(_new(KEPT.replace("calc.add(first, second)", "first + second")))
        self._failed(res, "planted bugs")
        self.assertNotIn("lost", res.checks["rewritten_tests"][0]["planted_bugs"])

    def test_a_check_that_never_runs_fails(self) -> None:
        hidden = KEPT.replace("        self.assertEqual(total, 5)\n", "        if total != 5:\n            self.assertEqual(total, 5)\n")
        self._failed(self._check(_new(hidden)), "no longer runs")

    def test_a_reworded_check_that_never_runs_fails(self) -> None:
        hidden = KEPT.replace("        self.assertEqual(total, 5)\n", "        if total != 5:\n            self.assertEqual(5, total)\n")
        self._failed(self._check(_new(hidden)), "never runs")

    def test_a_skip_fails(self) -> None:
        self._failed(self._check(_new(KEPT, before="    @unittest.skip('later')\n")), "skip")

    def test_one_of_two_equal_checks_or_values_is_gone(self) -> None:
        check = "        self.assertEqual(calc.add({}, 2), 4)\n"
        old = (HEAD + _method("test_twice", check.format(2) + "        calc.add(1, 1)\n" + check.format(2))).encode()
        for body, why in ((check.format(2) + "        calc.add(1, 1)\n", "check is gone"), (check.format(2) * 2 + "        calc.add(1, 3)\n", "`1`")):
            with self.subTest(why):
                new = (HEAD + _method("test_twice", body)).encode()
                self.assertIn(why, lost_check(old, new, "CalcTests.test_twice") or "")

    def test_another_input_fails(self) -> None:
        body = "        value = {}\n        self.assertTrue(calc.is_positive(value))\n"
        base = BASE + _method("test_large", body.format(900))
        res = self._check(BASE + _method("test_small", "        first = 1\n" + body.format("first")), base)
        self._failed(res, "`900`")

    def test_a_weaker_helper_fails(self) -> None:
        helper = "    def check(self, value, wanted):\n        self.assertEqual(value, wanted)\n\n"
        base = BASE.replace(HEAD, HEAD + helper).replace("self.assertEqual(total, 5)", "self.check(total, 5)")
        new = _new(KEPT).replace(HEAD, HEAD + helper.replace("assertEqual", "assertIsInstance").replace("wanted)\n\n", "int)\n\n"))
        self._failed(self._check(new.replace("self.assertEqual(total, 5)", "self.check(total, 5)"), base), "helper")

    def test_another_expected_value_needs_a_task(self) -> None:
        def source(r: Path) -> None:
            path = r / "calc.py"
            path.write_text(path.read_text(encoding="utf-8").replace("return a + b", "return a + b + 1"), encoding="utf-8")

        new = _new(KEPT.replace("total, 5", "total, 6"))
        res = self._check(new, source=source, mode="scoped_bugfix")
        self.assertIn("test_deleted", res.reasons)
        self.assertEqual(res.checks["rewritten_tests"][0]["status"], "not_measured")

    def test_another_expected_value_goes_to_the_referee(self) -> None:
        def source(r: Path) -> None:
            path = r / "calc.py"
            path.write_text(path.read_text(encoding="utf-8").replace("return a + b", "return a + b + 1"), encoding="utf-8")

        task = self.tmp / "task.md"
        task.write_text("Adding has to count one more: 2 and 3 give 6.", encoding="utf-8")
        res = self._check(_new(KEPT.replace("total, 5", "total, 6")), source=source, mode="scoped_bugfix", task_file=task)
        self.assertNotIn("test_deleted", res.reasons)
        self.assertEqual(next_step(res.to_dict())["action"], "ask_referee")

    def test_a_deleted_test_stays_deleted(self) -> None:
        other = "        self.assertTrue(calc.is_positive(9))\n        self.assertTrue(calc.is_positive(8))\n"
        res = self._check(_new(other, "test_big_numbers"))
        self.assertIn("test_deleted", res.reasons)
        self.assertNotIn("rewritten_tests", res.checks)

    def test_one_new_test_stands_for_one_old_test(self) -> None:
        base = BASE + _method("test_add_again", OLD.replace("total, 5", "total, 2 + 3"))
        res = self._check(_new(KEPT), base)
        self.assertIn("test_deleted", res.reasons)
        self.assertEqual(len(res.checks["rewritten_tests"]), 1)

    def test_no_planted_bugs_no_pass(self) -> None:
        res = self._check(_new(KEPT), enable_mutation=False)
        self.assertIn("test_deleted", res.reasons)

    def test_a_new_name_that_the_command_does_not_run(self) -> None:
        res = self._check(_new(KEPT, "test_slow_sum"), test_cmd=[*self.test_cmd, "-k", "test_add", "-k", "test_positive"])
        self.assertIn("test_deleted", res.reasons)

    def test_failing_goes_back_to_the_agent_and_ends_in_a_rejection(self) -> None:
        report = self._check(_new(KEPT.replace("assertEqual(total, 5)", "assertIsNotNone(total)"))).to_dict()
        step = next_step(report)
        self.assertEqual(step["action"], "ask_agent")
        self.assertEqual(step["renamed_tests_to_fix"][0]["before"], "CalcTests.test_add")
        self.assertEqual(next_step(report, attempt=4)["action"], "reject")

    def test_the_agent_may_go_back_to_the_old_name(self) -> None:
        res = self._check(_new(KEPT.replace("assertEqual(total, 5)", "assertIsNotNone(total)")))
        repo = self.tmp / "sample_repo"
        request = next_step(res.to_dict())
        _git(repo, "checkout", "-q", "pr")
        (repo / "tests" / "test_calc.py").write_text(_new(KEPT, "test_add"), encoding="utf-8")
        _git(repo, "commit", "-qam", "answer")
        again = validate_pr(repo, "main", "pr", mode="test_only", test_cmd=self.test_cmd, answer_to=request)
        self.assertEqual(again.checks["answer_to_request"]["problems"], [])

    def test_pairs_and_names(self) -> None:
        old, new = BASE.encode(), _new(KEPT).encode()
        pairs = pair_rewritten_tests(old, new)
        self.assertEqual(pairs, [("CalcTests.test_add", "CalcTests.test_sum_of_two")])
        self.assertIn(b"def test_sum_of_two(self)", with_new_names(old, pairs))
        self.assertEqual(pair_rewritten_tests(old, old.replace(b"test_add", b"test_x")), [])  # only a new name


if __name__ == "__main__":
    unittest.main()
