from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_pr_gate import force_rmtree, validate_pr
from agent_pr_gate.cli import render_markdown_summary
from agent_pr_gate.removed_tests import deleted_tests, explain_removed_tests, parse_removal_notes

CALC = "def total(xs):\n    return sum(xs)\n"
HEAD = "import unittest\n\nimport calc\n\n\nclass T(unittest.TestCase):\n"
ADD = "    def test_add(self):\n        self.assertEqual(calc.total([1, 2]), 3)\n"
OLD = "\n    def test_old(self):\n        self.assertEqual(calc.total([4, 5]), 9)\n"
NEW = "\n    def test_empty(self):\n        self.assertEqual(calc.total([]), 0)\n"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


class ParseRemovalNotesTests(unittest.TestCase):
    def test_reads_name_and_reason_anywhere_in_the_message(self) -> None:
        message = (
            "Drop the old format\n\n"
            "Removes-test: tests/test_a.py::T::test_old - the old format\n  is gone since v2\n"
            'removes-test: "renders the list": now a table\n\nCo-Authored-By: A <a@example.local>\n'
        )
        self.assertEqual(
            parse_removal_notes(message), [("tests/test_a.py::T::test_old", "the old format is gone since v2"), ("renders the list", "now a table")]
        )

    def test_a_note_without_a_reason_or_name(self) -> None:
        self.assertEqual(parse_removal_notes("x\n\nRemoves-test: test_old\nRemoves-test:\n"), [("test_old", "")])

    def test_a_mark_around_the_name_is_not_part_of_it(self) -> None:
        self.assertEqual(parse_removal_notes("Removes-test: `T.test_old`: gone\n"), [("T.test_old", "gone")])

    def test_a_mention_inside_a_sentence_is_not_a_note(self) -> None:
        self.assertEqual(parse_removal_notes("Explain Removes-test: test_old in the docs\n"), [])


class DeletedTestsTests(unittest.TestCase):
    def test_python_and_javascript(self) -> None:
        old = b"class T:\n    def test_a(self): pass\n    def test_b(self): pass\n    def helper(self): pass\n"
        js = b"it('adds', () => {});\nit('renders the list', () => {});\n"
        files = [("tests/test_a.py", old, b"class T:\n    def test_a(self): pass\n"), ("web/a.test.js", js, b"it('adds', () => {});\n")]
        self.assertEqual(deleted_tests(files), ["tests/test_a.py::T::test_b", "web/a.test.js::renders the list"])

    def test_a_test_that_moved_to_another_file_is_not_deleted(self) -> None:
        old = b"def test_a(): pass\ndef test_b(): pass\n"
        self.assertEqual(deleted_tests([("tests/test_a.py", old, None), ("tests/test_b.py", None, b"def test_b(): pass\n")]), ["tests/test_a.py::test_a"])


class ExplainTests(unittest.TestCase):
    def test_one_entry_when_the_file_and_the_run_both_miss_it(self) -> None:
        for ran in ("tests.test_a.T.test_b", "test_a.T.test_b", "tests/test_a.py::T::test_b[a.b c]"):
            removed, _ = explain_removed_tests(["tests/test_a.py::T::test_b"], [ran], [])
            self.assertEqual([(i["test"], i["how"]) for i in removed], [("tests/test_a.py::T::test_b", "deleted")])

    def test_short_and_long_names_find_the_test(self) -> None:
        for name in ("test_b", "T.test_b", "test_a.T.test_b", "tests.test_a.T.test_b", "tests/test_a.py::T::test_b"):
            removed, unmatched = explain_removed_tests([], ["tests.test_a.T.test_b"], [(name, "why", "c1")])
            self.assertEqual((removed[0]["declared"], removed[0]["reason"], removed[0]["commit"], unmatched), (True, "why", "c1", []))

    def test_a_part_of_a_name_does_not_find_it(self) -> None:
        removed, unmatched = explain_removed_tests(["tests/test_a.py::test_old_b"], [], [("test_old", "why", "c1"), ("b", "why", "c1")])
        self.assertFalse(removed[0]["declared"])
        self.assertEqual(len(unmatched), 2)

    def test_a_short_name_for_two_tests_explains_neither(self) -> None:
        gone = ["tests/test_a.py::test_x", "tests/test_b.py::test_x"]
        removed, unmatched = explain_removed_tests(gone, [], [("test_x", "why", "c1")])
        self.assertEqual([i["declared"] for i in removed], [False, False])
        self.assertIn("more than one", unmatched[0]["problem"])

    def test_one_note_covers_every_row_of_a_table(self) -> None:
        removed, _ = explain_removed_tests([], ["tests/test_a.py::test_x[1]", "tests/test_a.py::test_x[2]"], [("test_x", "why", "c1")])
        self.assertEqual([i["declared"] for i in removed], [True, True])


class ReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = Path(tempfile.mkdtemp(prefix="agent_pr_gate_removed_"))
        self.addCleanup(force_rmtree, self.repo)
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.email", "test@example.local")
        _git(self.repo, "config", "user.name", "Test User")
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "__init__.py").touch()
        (self.repo / "calc.py").write_text(CALC, encoding="utf-8")
        self.base = self._commit("base", HEAD + ADD + OLD)

    def _commit(self, message: str, tests: str) -> str:
        (self.repo / "tests" / "test_calc.py").write_text(tests, encoding="utf-8")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-m", message)
        return _git(self.repo, "rev-parse", "HEAD")

    def _validate(self, head: str):
        cmd = [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-t", ".", "-v"]
        return validate_pr(self.repo, self.base, head, cmd, mode="test_only", flaky_runs=1, enable_mutation=False)

    def test_a_note_changes_the_report_and_not_the_verdict(self) -> None:
        silent = self._validate(self._commit("change", HEAD + ADD + NEW))
        _git(self.repo, "reset", "--hard", self.base)
        head = self._commit("change\n\nRemoves-test: T.test_old - covered by `test_add` now", HEAD + ADD + NEW)
        noted = self._validate(head)

        self.assertEqual(silent.reasons, ["test_deleted"])
        self.assertEqual((noted.verdict, noted.reasons, noted.review_reasons), (silent.verdict, silent.reasons, silent.review_reasons))
        name = "tests/test_calc.py::T::test_old"
        self.assertEqual(silent.checks["removed_tests"], [{"test": name, "how": "deleted", "declared": False, "reason": "", "commit": None}])
        self.assertEqual(
            noted.checks["removed_tests"],
            [{"test": name, "how": "deleted", "declared": True, "reason": "covered by `test_add` now", "commit": head}],
        )
        self.assertIn(f"**Gone without a note:** `{name}`", render_markdown_summary(silent))
        report = render_markdown_summary(noted)
        self.assertIn(f"`{name}`: `covered by 'test_add' now`", report)
        self.assertNotIn("Gone without a note", report)

    def test_a_test_left_out_by_the_runner_can_have_a_note(self) -> None:
        left_out = "\n\ndef load_tests(loader, suite, pattern):\n    return unittest.TestSuite([T('test_add'), T('test_empty')])\n"
        res = self._validate(self._commit("change\n\nRemoves-test: test_old", HEAD + ADD + OLD + NEW + left_out))
        self.assertEqual(res.reasons, [])
        self.assertEqual([(i["test"], i["how"], i["declared"]) for i in res.checks["removed_tests"]], [("tests.test_calc.T.test_old", "not_in_run", True)])
        self.assertIn("`tests.test_calc.T.test_old`: no reason given", render_markdown_summary(res))

    def test_a_note_about_a_test_that_is_still_there(self) -> None:
        res = self._validate(self._commit("change\n\nRemoves-test: test_old - gone", HEAD + ADD + OLD + NEW))
        self.assertNotIn("removed_tests", res.checks)
        self.assertEqual(res.checks["removal_notes_without_match"][0]["name"], "test_old")
        self.assertIn("Note without a missing test:** `test_old`", render_markdown_summary(res))

    def test_a_deleted_file_is_named_even_when_new_tests_keep_the_count(self) -> None:
        (self.repo / "tests" / "test_extra.py").write_text(HEAD + OLD.lstrip("\n"), encoding="utf-8")
        self.base = self._commit("base", HEAD + ADD)
        (self.repo / "tests" / "test_extra.py").unlink()
        head = self._commit("change", HEAD + ADD + NEW)
        res = validate_pr(self.repo, self.base, head, [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-t", "."], flaky_runs=1, enable_mutation=False)
        self.assertNotIn("test_deleted", res.reasons)  # as before; the report is what names it
        self.assertEqual([i["test"] for i in res.checks["removed_tests"]], ["tests/test_extra.py::T::test_old"])

    def test_a_renamed_test_is_not_gone(self) -> None:
        res = self._validate(self._commit("change", HEAD + ADD + OLD.replace("test_old", "test_sum")))
        self.assertEqual(res.reasons, [])
        self.assertNotIn("removed_tests", res.checks)


if __name__ == "__main__":
    unittest.main()
