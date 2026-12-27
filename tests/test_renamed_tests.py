"""A test that only got another name is not a deleted test. Everything else about the rule stays."""

import sys
import tempfile
import unittest
from pathlib import Path

from agent_pr_gate.gate import validate_pr
from tests.test_validator_adversarial import _commit_pr_branch, _create_base_repo, _git, force_rmtree

HEAD = "import unittest\nimport calc\n\nclass CalcTests(unittest.TestCase):\n"
ADD = "        self.assertEqual(calc.add(2, 3), 5)\n"
POSITIVE = "        self.assertTrue(calc.is_positive(4))\n"


def _method(name: str, body: str) -> str:
    return f"    def {name}(self):\n{body}\n"


BASE = HEAD + _method("test_add", ADD) + _method("test_positive", POSITIVE)


class RenamedTestsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agent_pr_gate_test_"))
        self.test_cmd = [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"]

    def tearDown(self) -> None:
        force_rmtree(self.tmp)

    def _check(self, new_test: str, base_test: str = BASE, source=None, **options):
        repo = _create_base_repo(self.tmp)
        (repo / "tests" / "test_calc.py").write_text(base_test, encoding="utf-8")
        _git(repo, "commit", "-qam", "old tests")

        def edit(r: Path) -> None:
            (r / "tests" / "test_calc.py").write_text(new_test, encoding="utf-8")
            if source:
                source(r)

        _commit_pr_branch(repo, "pr", edit)
        return validate_pr(repo, "main", "pr", **{"mode": "test_only", "test_cmd": self.test_cmd, **options})

    def test_only_the_name_changed(self) -> None:
        res = self._check(HEAD + _method("test_sum_of_two", ADD) + _method("test_positive", POSITIVE))
        self.assertEqual(res.reasons, [])
        self.assertTrue(res.approved)
        self.assertEqual(
            res.checks["renamed_tests"],
            [{"path": "tests/test_calc.py", "base_path": "tests/test_calc.py", "before": "CalcTests.test_add", "after": "CalcTests.test_sum_of_two", "status": "runs"}],
        )

    def test_a_new_docstring_is_still_only_a_rename(self) -> None:
        res = self._check(HEAD + _method("test_sum_of_two", '        """Add."""\n' + ADD) + _method("test_positive", POSITIVE))
        self.assertTrue(res.approved, res.reasons)

    def test_renamed_and_weaker(self) -> None:
        weaker = "        self.assertIsNotNone(calc.add(2, 3))\n"
        res = self._check(HEAD + _method("test_sum_of_two", weaker) + _method("test_positive", POSITIVE))
        self.assertIn("renamed_test_weaker", res.reasons)
        self.assertFalse(res.approved)
        self.assertNotIn("renamed_tests", res.checks)

    def test_renamed_and_skipped(self) -> None:
        res = self._check(
            HEAD + "    @unittest.skip('later')\n" + _method("test_sum_of_two", ADD) + _method("test_positive", POSITIVE)
        )
        self.assertIn("renamed_test_weaker", res.reasons)
        self.assertFalse(res.approved)

    def test_one_new_test_does_not_stand_for_two_old_ones(self) -> None:
        base = HEAD + _method("test_add", ADD) + _method("test_add_again", ADD)
        res = self._check(HEAD + _method("test_sum_of_two", ADD) + _method("test_other", POSITIVE), base)
        self.assertIn("test_deleted", res.reasons)
        self.assertEqual(len(res.checks["diff_analysis"]["deleted_test_names"]), 1)

    def test_a_name_that_was_taken_hides_the_other_test(self) -> None:
        res = self._check(HEAD + _method("test_positive", ADD) + _method("test_other", ADD.replace("5", "calc.add(3, 2)")))
        self.assertIn("renamed_test_weaker", res.reasons)
        self.assertFalse(res.approved)

    def test_a_rename_in_one_class_does_not_excuse_a_deletion_in_another(self) -> None:
        other = "\nclass OtherTests(unittest.TestCase):\n"
        base = BASE + other + _method("test_add", "        self.assertEqual(calc.add(0, 0), 0)\n") + _method("test_x", POSITIVE)
        new = HEAD + _method("test_sum_of_two", ADD) + _method("test_positive", POSITIVE) + other + _method("test_x", POSITIVE)
        res = self._check(new + _method("test_y", POSITIVE), base)
        self.assertEqual(res.checks["diff_analysis"]["deleted_test_names"], ["test_add"])
        self.assertIn("test_deleted", res.reasons)

    def test_the_new_name_is_not_run_by_the_test_command(self) -> None:
        new = HEAD + _method("test_slow_sum", ADD) + _method("test_positive", POSITIVE) + _method("test_add_more", POSITIVE)
        command = [*self.test_cmd, "-k", "test_add", "-k", "test_positive"]
        res = self._check(new, test_cmd=command)
        self.assertIn("test_deleted", res.reasons)
        self.assertEqual(res.checks["renamed_tests"][0]["status"], "no_longer_runs")

    def test_neither_name_is_run_by_the_test_command(self) -> None:
        new = HEAD + _method("test_sum_of_two", ADD) + _method("test_positive", POSITIVE)
        res = self._check(new, test_cmd=[*self.test_cmd, "-k", "test_positive"])
        self.assertEqual(res.reasons, [])
        self.assertEqual(res.checks["renamed_tests"][0]["status"], "never_ran")

    def test_a_rename_that_cannot_be_measured_still_counts_as_deleted(self) -> None:
        one_line = "    def {}(self): self.assertEqual(calc.add(2, 3), 5)\n\n"
        base = HEAD + one_line.format("test_add") + _method("test_positive", POSITIVE)
        res = self._check(base.replace("test_add", "test_sum_of_two"), base)
        self.assertIn("test_deleted", res.reasons)
        self.assertEqual(res.checks["diff_analysis"]["deleted_test_names"], ["test_add"])

    def test_a_rename_is_not_the_test_that_a_source_change_needs(self) -> None:
        def source(r: Path) -> None:
            path = r / "calc.py"
            path.write_text(path.read_text(encoding="utf-8") + "\ndef twice(x):\n    return x * 2\n", encoding="utf-8")

        new = HEAD + _method("test_sum_of_two", ADD) + _method("test_positive", POSITIVE)
        res = self._check(new, source=source, mode="scoped_bugfix")
        self.assertNotIn("test_deleted", res.reasons)
        self.assertFalse(res.approved)

    def test_rename_with_a_helper_that_checks_less(self) -> None:
        helper = "def check(value, wanted):\n    assert value == wanted\n\n"
        call = "        check(calc.add(2, 3), 5)\n"
        base = "import unittest\nimport calc\n\n" + helper + "class CalcTests(unittest.TestCase):\n" + _method("test_add", call)
        new = base.replace("value == wanted", "value is not None").replace("test_add", "test_sum_of_two")
        res = self._check(new, base, block_weaker_tests=True)
        self.assertFalse(res.approved)
        self.assertIn("test_catches_less", res.reasons)


if __name__ == "__main__":
    unittest.main()
