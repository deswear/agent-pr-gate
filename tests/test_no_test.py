"""An agent may say that no honest test exists. A second model looks at it, and doubt goes to a person."""

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from agent_pr_gate.cli import main
from agent_pr_gate.gate import validate_pr
from agent_pr_gate.no_test import no_test_request
from agent_pr_gate.retry import next_step
from tests import test_renamed_tests as renames
from tests.test_validator_adversarial import _commit_pr_branch, _create_base_repo, force_rmtree

TASK = "Print a short banner when the program starts."
REASON = "The banner is only text for people. A test would copy the same text."


class NoTestTests(unittest.TestCase):
    setUp = renames.RenamedTestsTests.setUp

    def tearDown(self) -> None:
        force_rmtree(self.tmp)

    def _pr(self, path: str = "calc.py", lines: int = 1, extra=None) -> None:
        self.repo = _create_base_repo(self.tmp)
        self.task = self.tmp / "task.md"
        self.task.write_text(TASK, encoding="utf-8")

        def edit(r: Path) -> None:
            old = (r / path).read_text(encoding="utf-8") if (r / path).exists() else ""
            body = "".join(f"    print('Adding numbers {n}')\n" for n in range(lines))
            (r / path).write_text(old + "\ndef banner():\n" + body, encoding="utf-8")
            if extra:
                extra(r)

        _commit_pr_branch(self.repo, "pr", edit)
        self.first = self._validate()

    def _validate(self, **options):
        return validate_pr(self.repo, "main", "pr", test_cmd=self.test_cmd, task_file=self.task, **options)

    def _ruling(self, **answer):
        question = no_test_request(self.repo, self.first.to_dict(), TASK, REASON)
        return {**question["answer_format"], "model": "model-b", "suggested_test": None, **answer}

    def test_the_question_holds_the_change_and_the_reason(self) -> None:
        self._pr()
        question = no_test_request(self.repo, self.first.to_dict(), TASK, REASON)
        self.assertIn("+    print('Adding numbers 0')", question["source_diff"])
        self.assertEqual((question["task"], question["author_reason"]), (TASK, REASON))

    def test_the_question_shows_the_code_around_the_change(self) -> None:
        self._pr()
        files = no_test_request(self.repo, self.first.to_dict(), TASK, REASON)["source_files"]
        self.assertEqual([f["path"] for f in files], ["calc.py"])
        self.assertIn("def add(a, b):", files[0]["text"])
        self.assertIn("def banner():", files[0]["text"])

    def test_of_a_long_file_only_the_lines_around_the_change_are_shown(self) -> None:
        self._pr("long.py", extra=lambda r: (r / "long.py").write_text("".join(f"line_{n} = {n}\n" for n in range(4000)) + "last = 1\n", encoding="utf-8"))
        base = subprocess.run(["git", "-C", str(self.repo), "rev-parse", "pr"], capture_output=True, text=True, check=True).stdout.strip()

        def edit(r: Path) -> None:
            text = (r / "long.py").read_text(encoding="utf-8")
            (r / "long.py").write_text(text.replace("line_2000 = 2000", "changed_line = 1"), encoding="utf-8")

        subprocess.run(["git", "-C", str(self.repo), "checkout", "-q", "pr"], check=True)
        edit(self.repo)
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qam", "x"], check=True)
        head = subprocess.run(["git", "-C", str(self.repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        report = {"reasons": ["missing_companion_test"], "checks": {"receipt": {"base_sha": base, "head_sha": head}}}
        file = no_test_request(self.repo, report, TASK, REASON)["source_files"][0]
        self.assertTrue(file["partial"])
        for line in ("line_1999 ", "changed_line", "line_2001 "):
            self.assertIn(line, file["text"])
        self.assertNotIn("line_5 ", file["text"])
        self.assertLess(len(file["text"]), 10_000)

    def test_code_with_a_secret_is_not_given_to_a_model(self) -> None:
        key = "sk-" + "a1" * 12
        self._pr(extra=lambda r: (r / "extra.py").write_text(f"KEY = '{key}'\n", encoding="utf-8"))
        report = {"reasons": ["missing_companion_test"], "checks": self.first.to_dict()["checks"]}
        with self.assertRaisesRegex(ValueError, "secret in extra.py") as caught:
            no_test_request(self.repo, report, TASK, REASON)
        self.assertNotIn(key, str(caught.exception))

    def test_deleted_and_binary_files_are_named(self) -> None:
        self._pr(extra=lambda r: (r / "table.dat").write_bytes(b"\x00\x01"))
        report = {"reasons": ["missing_companion_test"], "checks": self.first.to_dict()["checks"]}
        self.assertEqual(no_test_request(self.repo, report, TASK, REASON)["files_not_shown"], ["table.dat"])

    def test_a_change_too_big_for_one_question_is_not_asked(self) -> None:
        self._pr(lines=1500)
        report = {"reasons": ["missing_companion_test"], "checks": self.first.to_dict()["checks"]}
        with self.assertRaisesRegex(ValueError, "too big"):
            no_test_request(self.repo, report, TASK, REASON)

    def test_an_unreadable_answer_means_not_reviewed(self) -> None:
        self._pr()
        answer, out = self.tmp / "answer.json", self.tmp / "out.json"
        common = ["validate", "--repo", str(self.repo), "--base", "main", "--head", "pr", "--test-cmd", subprocess.list2cmdline(self.test_cmd), "--task-file", str(self.task)]
        for text in ("", "Error: prompt is too long", '{"test_possible": fal', "[]", "{}"):
            answer.write_text(text, encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                code = main([*common, "--no-test-ruling", str(answer), "--json-out", str(out)])
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertNotEqual(code, 0, text)
            self.assertFalse(report["approved"], text)
            self.assertEqual(report["checks"]["no_test"], {"outcome": "needs_person", "why": "not reviewed: the second model gave no readable answer"})
            self.assertEqual(next_step(report)["action"], "ask_human")

    def test_the_agent_is_told_that_it_may_say_so(self) -> None:
        self._pr()
        self.assertIn("no-test-request", " ".join(next_step(self.first.to_dict())["requirements"]))

    def test_the_second_model_agrees(self) -> None:
        self._pr()
        self.assertFalse(self.first.approved)
        res = self._validate(no_test_ruling=self._ruling(test_possible=False, why="It only prints fixed text for people."), author_model="model-a")
        self.assertEqual(res.reasons + res.review_reasons, [])
        self.assertEqual(res.checks["no_test"]["outcome"], "confirmed")
        self.assertEqual(res.checks["automatic_change"], {"kind": "no_test", "files": ["calc.py"]})

    def test_the_second_model_knows_a_test(self) -> None:
        self._pr()
        res = self._validate(no_test_ruling=self._ruling(test_possible=True, why="The output can be read.", suggested_test="Capture stdout and compare it."))
        self.assertFalse(res.approved)
        step = next_step(res.to_dict(), attempt=2)
        self.assertEqual(step["action"], "ask_agent")
        self.assertEqual(step["suggested_test"], "Capture stdout and compare it.")
        self.assertEqual(next_step(res.to_dict(), attempt=4)["action"], "reject")

    def test_doubt_goes_to_a_person(self) -> None:
        self._pr()
        good = self._ruling(test_possible=False, why="It only prints fixed text for people.")
        for change, author in (
            ({"test_possible": None}, None),
            ({"test_possible": "false"}, None),
            ({"why": "ok"}, None),
            ({"head_sha": good["base_sha"]}, None),
            ({"task_sha256": "0"}, None),
            ({"test_possible": True}, None),
            ({}, "model-b"),
        ):
            with self.subTest(change=change, author=author):
                res = self._validate(no_test_ruling={**good, **change}, author_model=author)
                self.assertFalse(res.approved)
                self.assertEqual(next_step(res.to_dict())["action"], "ask_human")

    def test_a_large_or_sensitive_change_goes_to_a_person(self) -> None:
        for path, lines in (("payments.py", 1), ("calc.py", 70), ("db/migrations/one.py", 1)):
            with self.subTest(path):
                self.tmp = Path(tempfile.mkdtemp(prefix="agent_pr_gate_test_"))
                (self.tmp / "sample_repo" / Path(path).parent).mkdir(parents=True, exist_ok=True)
                self._pr(path, lines)
                res = self._validate(no_test_ruling=self._ruling(test_possible=False, why="It only prints fixed text for people."))
                self.assertFalse(res.approved)
                self.assertEqual(res.checks["no_test"]["outcome"], "needs_person")
                self.assertEqual(next_step(res.to_dict())["action"], "ask_human")

    def test_it_settles_nothing_else(self) -> None:
        self._pr(extra=lambda r: (r / "tests" / "test_calc.py").write_text("import unittest\n", encoding="utf-8"))
        with self.assertRaises(ValueError):
            no_test_request(self.repo, self.first.to_dict(), TASK, REASON)
        receipt = self.first.checks["receipt"]
        ruling = {"base_sha": receipt["base_sha"], "head_sha": receipt["head_sha"], "model": "b", "test_possible": False, "why": "It only prints fixed text."}
        res = self._validate(no_test_ruling=ruling)
        self.assertIn("test_deleted", res.reasons)
        self.assertEqual(res.checks["no_test"]["outcome"], "not_applied")

    def test_the_commands(self) -> None:
        self._pr()
        paths = {name: str(self.tmp / name) for name in ("report.json", "reason.txt", "question.json", "ruling.json")}
        Path(paths["report.json"]).write_text(json.dumps(self.first.to_dict()), encoding="utf-8")
        Path(paths["reason.txt"]).write_text(REASON, encoding="utf-8")
        ask = ["no-test-request", "--repo", str(self.repo), "--report", paths["report.json"], "--task-file", str(self.task)]
        self.assertEqual(main([*ask, "--reason-file", paths["reason.txt"], "--output", paths["question.json"]]), 0)
        answer = json.loads(Path(paths["question.json"]).read_text(encoding="utf-8"))["answer_format"]
        answer.update(model="model-b", test_possible=False, why="It only prints fixed text for people.", suggested_test=None)
        Path(paths["ruling.json"]).write_text(json.dumps(answer), encoding="utf-8")
        run = ["validate", "--repo", str(self.repo), "--base", "main", "--head", "pr", "--test-cmd", subprocess.list2cmdline(self.test_cmd)]
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = main([*run, "--task-file", str(self.task), "--no-test-ruling", paths["ruling.json"], "--author-model", "model-a"])
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("no test possible: confirmed", out.getvalue())

    def test_an_approved_pr_needs_no_question(self) -> None:
        self._pr()
        with self.assertRaises(ValueError):
            no_test_request(self.repo, {**self.first.to_dict(), "approved": True}, TASK, REASON)


if __name__ == "__main__":
    unittest.main()
