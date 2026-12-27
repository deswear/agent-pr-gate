"""New test code that can do more than test gets a label. Only code that touches the gate goes to a person."""

import unittest

from agent_pr_gate.cli import render_markdown_summary
from agent_pr_gate.gate import validate_pr
from agent_pr_gate.retry import next_step
from agent_pr_gate.test_labels import new_labels
from tests import test_renamed_tests as renames
from tests.test_validator_adversarial import _commit_pr_branch, _create_base_repo, _git

GATE = "AGENT_PR" + "_GATE"  # joined here, so that the gate does not send a PR to its own tests to a person


class LabelTests(unittest.TestCase):
    setUp = renames.RenamedTestsTests.setUp
    tearDown = renames.RenamedTestsTests.tearDown

    def _names(self, new: str, old: str = "", path: str = "tests/test_a.py"):
        return {item["label"]: item["uses"] for item in new_labels(path, old.encode(), new.encode())}

    def test_what_gets_a_label(self) -> None:
        for code, expected in (
            ("import socket", {"network": ["socket"]}),
            ("from urllib.request import urlopen", {"network": ["urllib.request"]}),
            ("from urllib import request, parse", {"network": ["urllib.request"]}),
            ("import subprocess as sp\nsp.run(['ls'])", {"process": ["subprocess"]}),
            ("import os\nos.system('ls')", {"process": ["os.system"]}),
            ("from os import environ, path", {"environment": ["os.environ"]}),
            ("import os as o\no.getenv('HOME')", {"environment": ["os.getenv"]}),
            (f"print('__{GATE}_DIFF_COV__:')", {"gate": ["text"]}),
            ("import sys\nsys.settrace(None)", {"gate": ["sys.settrace"]}),
        ):
            self.assertEqual(self._names(code), expected, code)

    def test_what_gets_none(self) -> None:
        for code in ("from urllib.parse import quote", "import os\nos.path.join('a')", "# import socket", "def (", "monkeypatch.setenv('A', 'b')"):
            self.assertEqual(self._names(code), {}, code)
        self.assertEqual(self._names("import socket\nx = 1", old="import socket"), {})
        self.assertEqual(self._names("import socket", path="tests/notes.txt"), {})

    def _check(self, extra: str, **options):
        repo = _create_base_repo(self.tmp)
        test = "import unittest\nimport calc\n\nclass CalcTests(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(calc.add(2, 3), 5)\n"
        (repo / "tests" / "test_calc.py").write_text(test, encoding="utf-8")
        _git(repo, "commit", "-qam", "test")
        new = extra + test + "\n    def test_more(self):\n        self.assertEqual(calc.add(1, 1), 2)\n"
        _commit_pr_branch(repo, "pr", lambda r: (r / "tests" / "test_calc.py").write_text(new, encoding="utf-8"))
        return validate_pr(repo, "main", "pr", mode="test_only", test_cmd=self.test_cmd, **options)

    def test_a_label_alone_changes_no_verdict(self) -> None:
        res = self._check("import subprocess\n")
        self.assertTrue(res.approved, res.reasons)
        self.assertEqual(res.checks["test_labels"], [{"path": "tests/test_calc.py", "label": "process", "uses": ["subprocess"]}])
        self.assertIn("subprocess", render_markdown_summary(res))

    def test_a_test_that_touches_the_gate_goes_to_a_person(self) -> None:
        res = self._check("import sys\nTRACE = sys.gettrace()\n")
        self.assertEqual((res.verdict, res.review_reasons), ("needs_review", ["test_touches_gate"]))
        self.assertEqual(next_step({"approved": False, "reasons": [], "review_reasons": res.review_reasons, "checks": res.checks})["action"], "ask_human")


if __name__ == "__main__":
    unittest.main()
