from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from agent_pr_gate import force_rmtree, validate_pr
from agent_pr_gate.cli import render_markdown_summary
from agent_pr_gate.companion import is_doc_path, needs_companion_test

from tests.test_receipt import SOURCE, SPEC, TESTS, _git

BASE = b'"""Old."""\n__version__ = "1.0"\n\n\ndef f(x):\n    """Doc."""\n    return x + 1\n'


class CompanionRuleTests(unittest.TestCase):
    def test_doc_paths(self) -> None:
        for path in ("README.md", "a/b/guide.rst", "LICENSE", "debian/changelog", "docs/img/a.png", "doc/t.ipynb"):
            self.assertTrue(is_doc_path(path), path)
        for path in ("requirements.txt", "docs/app.js", "docs/conf.py", "src/a.png", "license.py", "src/docs/t.ipynb"):
            self.assertFalse(is_doc_path(path), path)

    def test_python_changes_that_cannot_alter_behaviour(self) -> None:
        for old, new in ((b"Old", b"New"), (b"Doc", b"Text"), (b'"1.0"', b'"1.1"'), (b"x + 1", b"x + 1  # why")):
            self.assertFalse(needs_companion_test("a.py", BASE, BASE.replace(old, new)), new)

    def test_everything_else_still_needs_a_test(self) -> None:
        changes = (
            BASE.replace(b"x + 1", b"x + 2"),
            BASE.replace(b'"1.0"', b"load()"),
            BASE + b"\nlimit = 3\n",
            BASE.replace(b"return x + 1", b'version = "9"\n    return x + 1'),
            b"def broken(:\n",
            None,
        )
        for head in changes:
            self.assertTrue(needs_companion_test("a.py", BASE, head), head)
        self.assertTrue(needs_companion_test("a.py", None, BASE))
        self.assertTrue(needs_companion_test("version.js", b"1", b"2"))


class CompanionGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agent_pr_gate_companion_"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.email", "test@example.local")
        _git(self.repo, "config", "user.name", "Test User")
        self.base = self._commit({"calc.py": '__version__ = "1.0"\n' + SOURCE, SPEC: TESTS, "README.md": "old\n"})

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

    def _validate(self, head: str, **kwargs):
        cmd = [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"]
        return validate_pr(self.repo, self.base, head, cmd, flaky_runs=1, verify_base_revert=True, **kwargs)

    def test_release_pr_passes_without_a_new_test(self) -> None:
        head = self._commit({"calc.py": '__version__ = "1.1"\n' + SOURCE, "README.md": "new\n"})
        res = self._validate(head)
        self.assertTrue(res.approved, res.reasons)
        self.assertEqual(res.checks["no_test_needed"], ["README.md", "calc.py"])
        self.assertIn("not needed", render_markdown_summary(res))

    def test_code_hidden_in_a_docs_pr_still_needs_a_test(self) -> None:
        head = self._commit({"calc.py": SOURCE.replace("x * 2", "x + x"), "README.md": "new\n"})
        res = self._validate(head, enable_mutation=False)
        self.assertIn("missing_companion_test", res.review_reasons)
        self.assertNotIn("no_test_needed", res.checks)

    def test_docs_pr_keeps_the_other_guards(self) -> None:
        head = self._commit({"README.md": "new\n" * 300})
        self.assertEqual(self._validate(head, max_diff_lines=250).reasons, ["diff_too_large"])
        head = self._commit({"README.md": "new\n"})
        res = self._validate(head, allowed_source_paths=["src/**"])
        self.assertEqual(res.reasons, ["source_outside_allowlist"])


if __name__ == "__main__":
    unittest.main()
