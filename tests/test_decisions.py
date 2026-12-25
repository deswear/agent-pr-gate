from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

from agent_pr_gate import force_rmtree, validate_pr
from agent_pr_gate.cli import main as cli_main
from agent_pr_gate.cli import render_markdown_summary

from tests.test_receipt import SOURCE, SPEC, TESTS, _git

HELPERS = "".join(f"def helper_{i}(value):\n    return value + {i}\n\n\n" for i in range(60))


class DecisionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agent_pr_gate_decisions_"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.email", "test@example.local")
        _git(self.repo, "config", "user.name", "Test User")
        self.base = self._commit({"calc.py": SOURCE, "helpers.py": HELPERS, SPEC: TESTS, "app.js": "let a = 1;\n"})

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

    def _validate(self, files: dict, **kwargs):
        cmd = [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"]
        return validate_pr(self.repo, self.base, self._commit(files), cmd, flaky_runs=1, **kwargs)

    def _decision(self, result, topic: str) -> dict:
        (found,) = [d for d in result.checks["decisions"] if d["topic"] == topic]
        return found

    # Missing test

    def test_change_that_existing_tests_check_is_accepted_with_the_reason(self) -> None:
        res = self._validate({"calc.py": SOURCE.replace("x * 2", "2 * x")})
        self.assertEqual((res.verdict, res.reasons, res.review_reasons), ("approved", [], []), res.checks)
        self.assertEqual(self._decision(res, "missing_test")["outcome"], "accepted")
        self.assertIn("no test shows what was wrong before", render_markdown_summary(res))

    def test_lines_no_test_runs_are_rejected_and_listed(self) -> None:
        res = self._validate({"calc.py": SOURCE + "\n\ndef half(x):\n    y = x / 2\n    return y\n"})
        self.assertEqual(res.verdict, "rejected")
        self.assertIn("missing_companion_test", res.reasons)
        self.assertEqual(self._decision(res, "missing_test")["lines_not_run_by_tests"], {"calc.py": [8, 9]})
        self.assertIn("calc.py: 8, 9", render_markdown_summary(res))

    def test_lines_that_run_but_are_not_checked_are_not_accepted(self) -> None:
        body = SOURCE.replace("    return x + 1\n", "    limit = x + 5\n    return x + 1\n")
        res = self._validate({"calc.py": body})
        self.assertNotEqual(res.verdict, "approved")
        self.assertEqual(self._decision(res, "missing_test")["lines_run_but_not_checked"], {"calc.py": [4]})

    def test_change_the_gate_cannot_measure_goes_to_a_person(self) -> None:
        for files, options in (
            ({"ci.yml": "retries: 3\nstrict: true\n"}, {"mutation_targets": ["calc.py"]}),
            ({"app.js": "let a = 2;\n"}, {"mutation_targets": ["calc.py"]}),
            ({"calc.py": SOURCE.replace("x * 2", "2 * x"), "app.js": "let a = 3;\n"}, {}),
            ({"calc.py": SOURCE.replace("x * 2", "x + x")}, {"enable_mutation": False}),
        ):
            res = self._validate(files, **options)
            self.assertEqual((res.approved, res.verdict), (False, "needs_review"), (files, res.reasons))
            self.assertEqual(res.review_reasons, ["missing_companion_test"])

    def test_weak_old_tests_elsewhere_in_the_file_are_not_blamed_on_the_change(self) -> None:
        untested = "def label(x):\n    if x > 3:\n        return 'big'\n    return 'small'\n"
        self.base = self._commit({"labels.py": untested})
        res = self._validate({"labels.py": "import os\n" + untested})
        self.assertEqual((res.verdict, res.reasons), ("needs_review", []))
        self.assertEqual(res.review_reasons, ["mutation_inconclusive", "missing_companion_test"])

    def test_docstring_is_not_used_as_a_deliberate_break(self) -> None:
        documented = SOURCE.replace("def price(x):\n", 'def price(x):\n    """Price.\n\n    Doubles when x > 10.\n    """\n')
        res = self._validate({"calc.py": documented.replace("x * 2", "2 * x")})
        self.assertEqual(res.verdict, "approved", res.checks["mutation"])
        self.assertNotIn(4, res.checks["mutation"]["per_file"]["calc.py"]["survived_lines"])

    def test_config_only_change_is_not_blamed_for_surviving_mutants(self) -> None:
        res = self._validate({"ci.yml": "retries: 3\nstrict: true\n"})
        self.assertEqual((res.verdict, res.reasons), ("needs_review", []), res.checks.get("mutation"))

    def test_feature_mode_still_requires_a_new_test(self) -> None:
        res = self._validate({"calc.py": SOURCE.replace("x * 2", "2 * x")}, mode="feature_tdd")
        self.assertIn("missing_companion_test", res.reasons)

    def test_cli_exit_code_for_review(self) -> None:
        self._commit({"app.js": "let a = 2;\n"})
        cmd = f'"{sys.executable}" -B -m unittest discover -s tests'
        args = ["validate", "--repo", str(self.repo), "--base", self.base, "--flaky-runs", "1", "--test-cmd", cmd]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli_main(args)
        self.assertEqual(code, 3, out.getvalue())
        self.assertIn("NEEDS REVIEW", out.getvalue())

    # Large diff

    def _size(self, files: dict) -> dict:
        res = self._validate(files, enable_mutation=False, min_changed_line_coverage=0)
        decision = self._decision(res, "diff_size")
        expected = {"accepted": (False, False), "needs_review": (False, True), "rejected": (True, False)}
        found = ("diff_too_large" in res.reasons, "diff_too_large" in res.review_reasons)
        self.assertEqual(found, expected[decision["outcome"]])
        return decision

    def test_large_tests_and_docs_are_accepted(self) -> None:
        more = TESTS + "".join(f"\n    def test_n{i}(self):\n        self.assertEqual(price({i}), {i + 1})\n" for i in range(10))
        decision = self._size({SPEC: more, "docs/guide.md": "text\n" * 400, "calc.py": SOURCE.replace("x * 2", "2 * x")})
        self.assertEqual(decision["outcome"], "accepted")
        self.assertEqual(decision["files"][0], {"path": "docs/guide.md", "lines": 400, "kind": "docs"})
        self.assertEqual(decision["lines_by_kind"]["code"], 2)

    def test_moved_code_goes_to_a_person(self) -> None:
        decision = self._size({"helpers.py": "", "tools.py": HELPERS.replace("value + 7\n", "value - 7\n")})
        self.assertEqual(decision["outcome"], "needs_review")
        self.assertGreater(decision["lines_by_kind"]["moved_code"], 200)
        self.assertGreaterEqual(decision["lines_by_kind"]["code"], 2)

    def test_generated_label_never_gets_a_large_file_accepted(self) -> None:
        code = "# Generated file, do not edit\n" + "".join(f"value_{i} = {i}\n" for i in range(300))
        self.assertEqual(self._size({"schema.py": code})["outcome"], "needs_review")

    def test_large_new_logic_is_rejected(self) -> None:
        code = "".join(f"def rule_{i}(x):\n    return x * {i}\n\n\n" for i in range(150))
        self.assertEqual(self._size({"rules.py": code})["outcome"], "rejected")


if __name__ == "__main__":
    unittest.main()
