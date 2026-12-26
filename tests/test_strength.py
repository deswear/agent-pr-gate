from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

from agent_pr_gate import force_rmtree, validate_pr
from agent_pr_gate.cli import main as cli_main
from agent_pr_gate.cli import render_markdown_summary
from agent_pr_gate.retry import next_step
from agent_pr_gate.strength import edited_tests

from tests.test_receipt import SPEC, _git

SOURCE = "def fee(total, member):\n    if total > 100:\n        total = total - 10\n    if member:\n        return total * 2\n    return total\n"
TESTS = (
    "import unittest\nfrom calc import fee\n\nLARGE = 200\n\n\nclass FeeTests(unittest.TestCase):\n"
    "    def test_large(self):\n        self.assertEqual(fee(LARGE, False), 190)\n\n"
    "    def test_member(self):\n        self.assertEqual(fee(5, True), 10)\n"
)


class TestStrengthTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agent_pr_gate_strength_"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.email", "test@example.local")
        _git(self.repo, "config", "user.name", "Test User")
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

    def _validate(self, tests: str, runner=("-m", "unittest", "discover", "-s", "tests"), files=None, **kwargs):
        head = self._commit({SPEC: tests, **(files or {})})
        options = {"flaky_runs": 1, "mode": "test_only", "mutation_seed": "1", "block_weaker_tests": True, **kwargs}
        return validate_pr(self.repo, self.base, head, [sys.executable, "-B", *runner], **options)

    def test_easier_input_and_weaker_check_are_found(self) -> None:
        edits = {
            "input": ("fee(LARGE, False), 190", "fee(20, False), 20"),
            "constant": ("LARGE = 200", "LARGE = 0"),
            "check": ("self.assertEqual(fee(LARGE, False), 190)", "self.assertTrue(fee(LARGE, False))"),
        }
        for name, (old, new) in edits.items():
            tests = TESTS.replace(old, new)
            if name == "constant":
                tests = tests.replace("190", "0")
            res = self._validate(tests)
            self.assertIn("test_catches_less", res.reasons, name)
            result = res.checks["test_strength"][0]
            self.assertEqual((result["status"], result["targets"]), ("compared", ["calc.py:fee"]), name)
            lost = res.private["test_strength"][0]["lost"]
            self.assertIn("total = total - 10", [bug["before"] for bug in lost], name)
            self.assertEqual(result["lost_count"], len(lost))
            self.assertIn("Checked less than before: `calc.py:fee`", render_markdown_summary(res))

    def test_rewrites_that_protect_as_much_are_accepted(self) -> None:
        edits = (
            TESTS.replace("fee(LARGE, False), 190", "fee(300, False), 290"),
            TESTS.replace("self.assertEqual(fee(LARGE, False), 190)", "result = fee(LARGE, False)\n        self.assertEqual(result, 190)"),
        )
        for tests in edits:
            res = self._validate(tests)
            self.assertEqual(res.checks["test_strength"][0]["lost_count"], 0)
            self.assertGreater(res.checks["test_strength"][0]["caught_by_old"], 0)
            self.assertNotIn("test_catches_less", res.reasons)

    def test_check_moved_to_another_file_is_not_a_loss(self) -> None:
        moved = "import unittest\nfrom calc import fee\n\n\nclass Moved(unittest.TestCase):\n    def test_moved(self):\n        self.assertEqual(fee(200, False), 190)\n"
        easy = TESTS.replace("fee(LARGE, False), 190", "fee(20, False), 20")
        res = self._validate(easy, files={"tests/test_moved.py": moved})
        self.assertGreater(res.checks["test_strength"][0]["caught_by_old"], 0)
        self.assertNotIn("test_catches_less", res.reasons)

    def test_skipped_comparison_is_reported(self) -> None:
        easy = TESTS.replace("fee(LARGE, False), 190", "fee(20, False), 20")
        res = self._validate(easy, runner=("-c", "import unittest; unittest.main(module=None, argv=['x', 'discover', '-s', 'tests'])"))
        self.assertEqual(res.checks["test_strength"][0]["status"], "unsupported_runner")
        plain = TESTS.replace("fee(LARGE, False)", "sum([190])").replace("fee(5, True)", "sum([10])")
        self.base = self._commit({SPEC: plain})
        res = self._validate(plain.replace("sum([190])", "sum([100, 90])"))
        self.assertEqual(res.checks["test_strength"][0]["status"], "no_target_function_found")
        self.assertIn("no project function called by the test was found", render_markdown_summary(res))

    def test_agent_is_not_told_the_bug_and_faces_it_again(self) -> None:
        source = SOURCE.replace("return total * 2", "return total * 2 + 1")
        fixed = TESTS.replace("fee(5, True), 10", "fee(5, True), 11").replace("fee(LARGE, False), 190", "fee(300, False), 290")
        easy = fixed.replace("fee(300, False), 290", "fee(20, False), 20")
        options = {"mode": "scoped_bugfix", "files": {"calc.py": source}}
        first = self._validate(easy, **options)
        request = next_step(first.to_dict())
        self.assertEqual((request["action"], first.reasons), ("ask_agent", ["test_catches_less"]))
        self.assertEqual(request["tests_that_catch_less"], [{"path": SPEC, "functions": ["calc.py:fee"]}])
        lost = first.private["test_strength"][0]["lost"]
        still_easy = easy.replace("fee(20, False), 20", "fee(30, False), 30")
        second = self._validate(still_easy, answer_to=request, previous_private_report=first.private, **{**options, "mutation_seed": "2"})
        self.assertIn("test_catches_less", second.reasons)
        last = {"answer_to": next_step(second.to_dict(), 2), "previous_private_report": second.private, "mutation_seed": "3"}
        third = self._validate(fixed, **{**options, **last})
        self.assertEqual(third.verdict, "approved", (third.reasons, third.review_reasons))
        for bug in lost:
            self.assertIn(bug["after"], [again["after"] for again in third.private["test_strength"][0]["tried_again"]])

    def test_planted_bugs_reach_only_the_private_report(self) -> None:
        easy = TESTS.replace("fee(LARGE, False), 190", "fee(20, False), 20")
        head = self._commit({SPEC: easy})
        report, private = self.tmp / "report.json", self.tmp / "private" / "bugs.json"
        cmd = f'"{sys.executable}" -B -m unittest discover -s tests'
        args = ["validate", "--repo", str(self.repo), "--base", self.base, "--head", head, "--mode", "test_only", "--flaky-runs", "1", "--block-weaker-tests"]
        args += ["--test-cmd", cmd, "--json-out", str(report)]
        shown = io.StringIO()
        with contextlib.redirect_stdout(shown), contextlib.redirect_stderr(shown):
            self.assertEqual(cli_main([*args, "--private-report", str(private)]), 1)
            self.assertEqual(cli_main([*args, "--private-report", str(self.repo / "bugs.json")]), 2)
            self.assertEqual(cli_main(["next-step", "--report", str(report)]), 0)
        hidden = json.loads(private.read_text(encoding="utf-8"))["test_strength"][0]
        public = shown.getvalue() + report.read_text(encoding="utf-8") + repr(self._validate(easy + "# x\n"))
        self.assertGreater(len(hidden["lost"]), 0)
        for secret in (hidden["seed"], *(bug["after"] for bug in hidden["lost"])):
            self.assertNotIn(secret, public)

    def test_without_the_option_it_is_only_a_warning(self) -> None:
        easy = TESTS.replace("fee(LARGE, False), 190", "fee(20, False), 20")
        res = self._validate(easy, block_weaker_tests=False)
        self.assertNotIn("test_catches_less", res.reasons + res.review_reasons)
        self.assertEqual(res.checks["warnings"], ["an edited test catches fewer bugs than before"])

    def test_choice_is_random_by_default(self) -> None:
        tests = TESTS.replace("fee(LARGE, False), 190", "fee(300, False), 290")
        seeds = {self._validate(tests + f"# {i}\n", mutation_seed=None).private["test_strength"][0]["seed"] for i in range(2)}
        self.assertEqual(len(seeds), 2)

    @unittest.skipUnless(importlib.util.find_spec("pytest"), "pytest is not installed")
    def test_pytest_loads_only_the_edited_file(self) -> None:
        # The other file fails when it is loaded, so the comparison works only if it stays out.
        easy = TESTS.replace("fee(LARGE, False), 190", "fee(20, False), 20")
        other = "import os\nif 'PYTEST_ADDOPTS' in os.environ:\n    raise RuntimeError('loaded')\n\n\ndef test_other():\n    assert os\n"
        res = self._validate(easy, runner=("-m", "pytest", "-q", "-W", "error", "tests"), files={"tests/test_other.py": other})
        self.assertIn("test_catches_less", res.reasons, res.checks)

    def test_edited_tests(self) -> None:
        new = TESTS.replace("fee(5, True), 10", "fee(6, True), 12")
        self.assertEqual(edited_tests(TESTS.encode(), new.encode()), ["FeeTests.test_member"])
        self.assertEqual(len(edited_tests(TESTS.encode(), TESTS.replace("200", "0").encode())), 2)
        self.assertEqual(edited_tests(TESTS.encode(), TESTS.replace("import unittest", "import json, unittest").encode()), [])

    def test_large_feature_is_a_warning_unless_a_limit_is_set(self) -> None:
        more = TESTS + "".join(f"\n    def test_more_{i}(self):\n        self.assertEqual(fee({i}, True), {2 * i})\n" for i in range(140))
        options = {"mode": "feature_tdd", "files": {"calc.py": SOURCE.replace("total > 100", "total > 99")}}
        res = self._validate(more, **options)
        self.assertNotIn("diff_too_large", res.reasons)
        self.assertIn("large diff", res.checks["warnings"][0])
        self.assertIn("Warning", render_markdown_summary(res))
        self.assertIn("diff_too_large", self._validate(more + "\n# end\n", max_diff_lines=400, **options).reasons)


if __name__ == "__main__":
    unittest.main()
