"""conftest.py and helper files are compared through the tests that use them."""

import os
import unittest

from agent_pr_gate.gate import validate_pr
from agent_pr_gate.strength import compare_edited_tests, tests_that_use
from tests import test_renamed_tests as renames
from tests.test_validator_adversarial import _commit_pr_branch, _create_base_repo, _git

HELPER = "import calc\n\ndef same_sum(a, b, wanted):\n    total = calc.add(a, b)\n    assert total == wanted\n"
TEST = "import unittest\nfrom tests.helpers import same_sum\n\nclass CalcTests(unittest.TestCase):\n    def test_add(self):\n        same_sum(2, 3, 5)\n"
BLIND = HELPER.replace("calc.add(a, b)", "wanted")
SAME = HELPER.replace("total = calc.add(a, b)", "first, second = a, b\n    total = calc.add(first, second)")


class SharedTestFilesTests(unittest.TestCase):
    setUp = renames.RenamedTestsTests.setUp
    tearDown = renames.RenamedTestsTests.tearDown

    def _check(self, helper: str, **options):
        repo = _create_base_repo(self.tmp)
        (repo / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (repo / "tests" / "helpers.py").write_text(HELPER, encoding="utf-8")
        (repo / "tests" / "test_calc.py").write_text(TEST, encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "helper")
        _commit_pr_branch(repo, "pr", lambda r: (r / "tests" / "helpers.py").write_text(helper, encoding="utf-8"))
        cmd = [*self.test_cmd, "-t", "."]
        return validate_pr(repo, "main", "pr", **{"mode": "test_only", "test_cmd": cmd, **options})

    def test_a_helper_that_checks_the_same_is_accepted(self) -> None:
        res = self._check(SAME)
        self.assertEqual(res.reasons, [])
        self.assertTrue(res.approved)
        self.assertGreater(res.checks["test_strength"][0]["caught_by_old"], 0)
        self.assertEqual(res.checks["test_strength"][0]["used_by"], ["tests/test_calc.py"])

    def test_a_helper_that_tests_nothing_any_more_is_found(self) -> None:
        res = self._check(BLIND)
        self.assertIn("tautological_test", res.reasons)
        self.assertGreater(res.checks["test_strength"][0]["lost_count"], 0)

    def test_a_comment_in_a_helper_is_accepted(self) -> None:
        res = self._check(HELPER.replace("def same", "# Used by the tests.\ndef same"))
        self.assertNotIn("tautological_test", res.reasons)

    def test_the_unattended_path_rejects_it(self) -> None:
        res = self._check(BLIND, mode="scoped_bugfix", block_weaker_tests=True)
        self.assertIn("test_catches_less", res.reasons)

    def test_a_helper_that_no_test_uses_is_not_accepted(self) -> None:
        res = self._check(SAME, enable_mutation=False)
        self.assertIn("tautological_test", res.reasons)

    def test_one_broken_test_does_not_stop_the_comparison(self) -> None:
        broken = TEST.replace("same_sum(2, 3, 5)", "same_sum(2, 3, 6)")
        files = [{"path": "tests/helpers.py", "old": HELPER.encode(), "new": BLIND.encode()}]
        for path, text in {"calc.py": "def add(a, b):\n    return a + b\n", "tests/__init__.py": "", "tests/helpers.py": BLIND, "tests/test_calc.py": TEST, "tests/test_broken.py": broken}.items():
            (self.tmp / path).parent.mkdir(parents=True, exist_ok=True)
            (self.tmp / path).write_text(text, encoding="utf-8")
        found = compare_edited_tests(self.tmp, files, [*self.test_cmd, "-t", "."], dict(os.environ), lambda: None, "seed")[0]
        self.assertEqual(found["status"], "compared")
        self.assertEqual(found["used_by"], ["tests/test_calc.py"])
        self.assertEqual(found["left_out"], ["tests/test_broken.py"])
        self.assertTrue(found["lost"])

    def test_which_tests_use_a_file(self) -> None:
        files = {
            "tests/conftest.py": "from tests.tools import make\n",
            "tests/tools.py": "def make(): pass\n",
            "tests/a/conftest.py": "",
            "tests/a/test_one.py": "",
            "tests/test_two.py": "import tests.other as other\n",
            "tests/other.py": "from . import tools\n",
            "tests/data/broken.py": "def (",
            "tests/mocks/__init__.py": "from .config import Config\n",
            "tests/mocks/config.py": "class Config: pass\n",
            "tests/unit/test_three.py": "from ..mocks import Config\n",
        }
        for path, text in files.items():
            (self.tmp / path).parent.mkdir(parents=True, exist_ok=True)
            (self.tmp / path).write_text(text, encoding="utf-8")
        everyone = ["tests/a/test_one.py", "tests/test_two.py", "tests/unit/test_three.py"]
        self.assertEqual(tests_that_use(self.tmp, "tests/mocks/config.py"), ["tests/unit/test_three.py"])
        self.assertEqual(tests_that_use(self.tmp, "tests/a/conftest.py"), ["tests/a/test_one.py"])
        self.assertEqual(tests_that_use(self.tmp, "tests/conftest.py"), everyone)
        self.assertEqual(tests_that_use(self.tmp, "tests/tools.py"), everyone)
        self.assertEqual(tests_that_use(self.tmp, "tests/other.py"), ["tests/test_two.py"])


if __name__ == "__main__":
    unittest.main()
