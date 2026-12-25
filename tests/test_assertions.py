from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from agent_pr_gate import force_rmtree, validate_pr
from agent_pr_gate.assertions import find_weakened_assertions
from agent_pr_gate.cli import render_markdown_summary

from tests.test_receipt import SOURCE, SPEC, TESTS, _git


def _weakened(before: str, after: str) -> list:
    return find_weakened_assertions(*(f"def test_a(self):\n    {body}\n".encode() for body in (before, after)))


class WeakenedAssertionTests(unittest.TestCase):
    def test_weaker_checks_of_the_same_expression_are_found(self) -> None:
        for before, after in (
            ("self.assertEqual(f(x), 5)", "self.assertTrue(f(x))"),
            ("self.assertEqual(5, f(x))", "self.assertIsNotNone(f(x))"),
            ("assert f(x) == 5", "assert f(x)"),
            ("assert f(x) == 5", "assert f(x) in (5, 6)"),
            ("assert f(x) == 5", "assert f(x) == pytest.approx(5)"),
            ("assert calls == ['a']", "assert 'a' in calls"),
            ("assert len(rows) == 3", "assert rows"),
            ("assert np.isclose(f(x), 4.0, rtol=1e-4)", "assert np.isclose(f(x), 4.0, rtol=1e-3)"),
            ("self.assertAlmostEqual(f(x), 4.0, places=6)", "self.assertAlmostEqual(f(x), 4.0, places=2)"),
        ):
            self.assertEqual(len(_weakened(before, after)), 1, (before, after))

    def test_other_changes_are_not_reported(self) -> None:
        for before, after in (
            ("self.assertEqual(f(x), 5)", "self.assertEqual(f(x), 6)"),
            ("self.assertEqual(f(x), 5)", "assert f(x) == 5"),
            ("self.assertTrue(f(x))", "self.assertEqual(f(x), 5)"),
            ("assert f(x) == 5", "assert f(x) == 5; assert f(x)"),
            ("assert f(x) == 5", "assert g(x)"),
            ("assert len(rows) > 0, 'none'", "assert rows, 'none'"),
            ("assert np.isclose(f(x), 4.0, rtol=1e-3)", "assert np.isclose(f(x), 4.1, rtol=1e-4)"),
        ):
            self.assertEqual(_weakened(before, after), [], (before, after))

    def test_gate_rejects_the_change(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="agent_pr_gate_assertions_"))
        try:
            repo = tmp / "repo"
            (repo / "tests").mkdir(parents=True)
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.email", "test@example.local")
            _git(repo, "config", "user.name", "Test User")

            def commit(source: str, tests: str) -> str:
                (repo / "calc.py").write_text(source, encoding="utf-8", newline="\n")
                (repo / SPEC).write_text(tests, encoding="utf-8", newline="\n")
                _git(repo, "add", "-A")
                _git(repo, "commit", "-m", "change")
                return _git(repo, "rev-parse", "HEAD")

            base = commit(SOURCE, TESTS)
            weak = TESTS.replace("assertEqual(price(20), 40)", "assertTrue(price(20))")
            head = commit(SOURCE.replace("x * 2", "x * 3"), weak)
            cmd = [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"]
            res = validate_pr(repo, base, head, cmd, flaky_runs=1, enable_mutation=False)
        finally:
            force_rmtree(tmp)
        self.assertEqual((res.verdict, res.reasons, res.review_reasons), ("rejected", ["assertion_weakened"], []))
        self.assertEqual(res.checks["weakened_assertions"][0]["old_check_on_new_code"], "fails")
        summary = render_markdown_summary(res)
        self.assertIn("- self.assertEqual(price(20), 40)", summary)
        self.assertIn("+ self.assertTrue(price(20))", summary)


if __name__ == "__main__":
    unittest.main()
