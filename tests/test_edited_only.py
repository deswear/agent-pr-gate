"""A test-only PR that edits a test and keeps its checks is not tautological, as long as the checks still run."""

import sys
import tempfile
import unittest
from pathlib import Path

from agent_pr_gate import force_rmtree, validate_pr
from agent_pr_gate.patterns import is_protected_path
from tests.test_validator_adversarial import _commit_pr_branch, _create_base_repo, _git

BASE = """import unittest
import calc

CASES = [(2, 3, 5), (0, 4, 4)]


def check_sum(a, b, wanted):
    assert calc.add(a, b) == wanted


class CalcTests(unittest.TestCase):
    def test_add(self):
        value = 2
        result = calc.add(value, 3)
        self.assertEqual(result, 5)

    def test_cases(self):
        for a, b, wanted in CASES:
            self.assertEqual(calc.add(a, b), wanted)

    def test_error(self):
        value = None
        with self.assertRaises(TypeError):
            calc.add(value, 1)

    def test_helper(self):
        check_sum(1, 1, 2)
"""


class EditedOnlyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agent_pr_gate_test_"))
        self.test_cmd = [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"]

    def tearDown(self) -> None:
        force_rmtree(self.tmp)

    def _check(self, *replace, files=None, base=BASE, **options):
        repo = _create_base_repo(self.tmp)
        path = repo / "tests" / "test_calc.py"
        path.write_text(base, encoding="utf-8")
        (repo / "tests" / "helpers.py").write_text("LIMIT = 1\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "old tests")
        new = base
        for before, after in replace:
            self.assertIn(before, new)
            new = new.replace(before, after, 1)

        def edit(r: Path) -> None:
            (r / "tests" / "test_calc.py").write_text(new, encoding="utf-8")
            for name, text in (files or {}).items():
                (r / name).write_text(text, encoding="utf-8")

        _commit_pr_branch(repo, "pr", edit)
        return validate_pr(repo, "main", "pr", **{"mode": "test_only", "test_cmd": self.test_cmd, **options})

    def _rejected(self, res, why: str) -> None:
        self.assertFalse(res.approved)
        self.assertIn("tautological_test", res.reasons)
        self.assertIn(why, res.checks["edited_tests_only"]["why"])

    def test_edited_setup_with_the_same_checks(self) -> None:
        res = self._check(("        value = 2\n", "        value = int('2')\n"))
        self.assertEqual(res.reasons, [])
        self.assertTrue(res.approved)
        self.assertEqual(res.checks["edited_tests_only"], {"accepted": True, "why": "every edited test ran to its end and kept its checks"})

    def test_a_comment_changes_nothing(self) -> None:
        res = self._check(("        value = 2\n", "        # two\n        value = 2\n"))
        self.assertEqual(res.reasons, [])

    def test_edited_test_that_the_command_does_not_run(self) -> None:
        res = self._check(("        value = 2\n", "        value = int('2')\n"), test_cmd=[*self.test_cmd, "-k", "test_cases"])
        self._rejected(res, "did not run to the end")

    def test_early_return(self) -> None:
        self._rejected(self._check(("        value = 2\n", "        value = 2\n        return\n")), "did not run to the end")

    def test_check_that_no_longer_runs(self) -> None:
        res = self._check(("CASES = [(2, 3, 5), (0, 4, 4)]", "CASES = []"))
        self._rejected(res, "no longer runs")

    def test_expected_error_no_longer_checked(self) -> None:
        res = self._check(
            ("import calc\n", "import calc\nimport contextlib\n"), ("self.assertRaises(TypeError)", "contextlib.suppress(TypeError)")
        )
        self._rejected(res, "a check changed or is gone")

    def test_expected_value_on_its_own_line(self) -> None:
        # The line with the assertion stays, so counting assertion lines does not see this.
        base = BASE.replace("self.assertEqual(result, 5)", "self.assertEqual(\n            result,\n            5,\n        )")
        res = self._check(("            5,\n", "            result + 0,\n"), base=base)
        self._rejected(res, "a check changed or is gone")

    def test_helper_call_removed(self) -> None:
        self._rejected(self._check(("        check_sum(1, 1, 2)\n", "        calc.add(1, 1)\n")), "a check changed or is gone")

    def test_skip_inside_the_test(self) -> None:
        res = self._check(("        value = 2\n", "        value = 2\n        if value == 3:\n            raise unittest.SkipTest('x')\n"))
        self._rejected(res, "a skip was added")

    def test_skip_decorator(self) -> None:
        res = self._check(("    def test_add(self):", "    @unittest.skipIf(False, 'x')\n    def test_add(self):"))
        self._rejected(res, "a skip was added")

    def test_new_test_without_a_check(self) -> None:
        res = self._check(("    def test_cases(self):", "    def test_new(self):\n        calc.add(1, 2)\n\n    def test_cases(self):"))
        self._rejected(res, "a new test has no check")

    def test_helper_file_without_tests(self) -> None:
        res = self._check(files={"tests/helpers.py": "LIMIT = 2\n"})
        self._rejected(res, "tests/helpers.py")

    def test_new_file_and_other_languages(self) -> None:
        res = self._check(files={"tests/more.py": "LIMIT = 2\n"})
        self._rejected(res, "tests/more.py")

    def test_check_that_no_longer_tests_the_code(self) -> None:
        test = "\n    def test_positive(self):\n        result = calc.is_positive(4)\n        self.assertTrue(result)\n"
        res = self._check(("result = calc.is_positive(4)", "result = True"), base=BASE + test)
        self._rejected(res, "fewer planted bugs")

    def test_edit_that_planted_bugs_cannot_compare(self) -> None:
        res = self._check(("        value = 2\n", "        value = int('2')\n"), enable_mutation=False)
        self._rejected(res, "planted bugs could not show")

    def test_easier_input(self) -> None:
        # Both cases still run, but the one that needs the second argument is gone.
        res = self._check(("CASES = [(2, 3, 5), (0, 4, 4)]", "CASES = [(0, 0, 0), (0, 0, 0)]"), test_cmd=[*self.test_cmd, "-k", "test_cases"])
        self.assertFalse(res.approved)

    def test_gitlab_ci_file_is_protected(self) -> None:
        self.assertTrue(is_protected_path(".gitlab-ci.yml"))
        self.assertFalse(is_protected_path("docs/gitlab-ci.yml"))


if __name__ == "__main__":
    unittest.main()
