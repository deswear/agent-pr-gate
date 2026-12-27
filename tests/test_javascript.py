"""JavaScript and TypeScript: file names, and which changed lines the tests run."""

import os
import shutil
import subprocess
import unittest

from agent_pr_gate import force_rmtree
from agent_pr_gate.gate import validate_pr
from agent_pr_gate.js_coverage import combine, executable_lines, run_js_changed_line_coverage
from agent_pr_gate.patterns import is_test_path
from tests import test_renamed_tests as renames
from tests.test_validator_adversarial import _commit_pr_branch, _git

NODE = shutil.which("node")
SOURCE = "function price(x) {\n  if (x > 10) {\n    return x * 2;\n  }\n  return x + 1;\n}\nmodule.exports = { price };\n"
TEST = (
    "const test = require('node:test');\nconst assert = require('node:assert');\nconst { price } = require('../price.js');\n"
    "test('high', () => { assert.strictEqual(price(20), 40); });\n"
)


class NameTests(unittest.TestCase):
    def test_test_files(self) -> None:
        for path in ("src/Button.test.tsx", "src/a.spec.jsx", "a.test.cjs", "src/a.test.cts", "src/a.test.js", "e2e/a.spec.mts"):
            self.assertTrue(is_test_path(path), path)
        for path in ("src/Button.tsx", "src/latest.js", "src/contest.jsx"):
            self.assertFalse(is_test_path(path), path)

    def test_lines_without_a_statement_of_their_own_do_not_count(self) -> None:
        text = "import a from 'a';\n\n// note\n/* one\n two */\nconst b = 1;\n}\n});\n} else {\nexport { b };\ninterface C {\n  d();\n"
        self.assertEqual(executable_lines(text, range(1, 12)), [6])


@unittest.skipUnless(NODE, "needs Node.js")
class CoverageTests(unittest.TestCase):
    setUp = renames.RenamedTestsTests.setUp

    def tearDown(self) -> None:
        force_rmtree(self.tmp)

    def _files(self, **files: str) -> None:
        for name, text in files.items():
            path = self.tmp / name.replace("__", "/").replace("_js", ".js").replace("_ts", ".ts")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

    def _measure(self, lines, name: str = "price.js", cmd=("node", "--test", "test/")):
        return run_js_changed_line_coverage(self.tmp, list(cmd), dict(os.environ), {name: lines}, 60)

    def test_which_lines_ran(self) -> None:
        self._files(price_js=SOURCE, test__price_test_js=TEST)
        os.rename(self.tmp / "test" / "price_test.js", self.tmp / "test" / "price.test.js")
        res = self._measure([2, 3, 5], cmd=("node", "--test", "test/price.test.js"))
        self.assertEqual((res["status"], res["covered_lines"], res["total_lines"]), ("ok", 2, 3), res)
        self.assertEqual(res["uncovered_by_file"], {"price.js": [5]})

    def test_a_function_that_never_ran_on_one_line(self) -> None:
        self._files(price_js=SOURCE + "const twice = (x) => x * 2; // é ü 😀\nconst after = 1;\n", test__a_js=TEST)
        res = self._measure([8, 9], cmd=("node", "--test", "test/a.js"))
        self.assertEqual(res["uncovered_by_file"], {"price.js": [8]})

    def test_a_file_that_no_test_loads(self) -> None:
        self._files(price_js=SOURCE, other_js="exports.a = 1;\n", test__a_js=TEST)
        res = self._measure([1], "other.js", ("node", "--test", "test/a.js"))
        self.assertEqual((res["status"], res["covered_lines"]), ("ok", 0))

    @unittest.skipUnless(NODE and tuple(map(int, subprocess.check_output([NODE, "--version"], text=True)[1:].split(".")[:2])) >= (22, 18), "needs a newer Node.js")
    def test_typescript_that_node_runs_itself(self) -> None:
        source = "export function price(x: number): number {\n  if (x > 10) {\n    return x * 2;\n  }\n  return x + 1;\n}\n"
        test = "import test from 'node:test';\nimport assert from 'node:assert';\nimport { price } from '../price.mts';\ntest('low', () => { assert.strictEqual(price(1), 2); });\n"
        (self.tmp / "test").mkdir()
        (self.tmp / "price.mts").write_text(source, encoding="utf-8")
        (self.tmp / "test" / "a.test.mts").write_text(test, encoding="utf-8")
        res = self._measure([2, 3, 5], "price.mts", ("node", "--test", "test/a.test.mts"))
        self.assertEqual((res["status"], res.get("uncovered_by_file")), ("ok", {"price.mts": [3]}))

    def test_a_runner_that_changes_the_code_is_not_measured(self) -> None:
        runner = (
            "const vm = require('vm'), fs = require('fs'), path = require('path');\n"
            "for (const f of ['price.js', 'test/a.js']) { const file = path.resolve(f);\n"
            "new vm.Script('/* changed */ (function (require, module) {' + fs.readFileSync(file, 'utf8') + '\\n})', { filename: file }).runInThisContext(); }\n"
        )
        self._files(price_js=SOURCE, test__a_js=TEST, run_js=runner)
        res = self._measure([3], cmd=("node", "run.js"))
        self.assertEqual((res["status"], res["measured"]), ("unsupported_runner", False))

    def test_other_commands_are_not_measured(self) -> None:
        self._files(price_js=SOURCE)
        self.assertEqual(self._measure([3], cmd=self.test_cmd)["status"], "unsupported_runner")

    def _check(self, source: str, test: str = TEST, new_test: str = ""):
        repo = self.tmp / "repo"
        repo.mkdir()
        _git(repo, "init", "-qb", "main")
        for key, value in (("user.email", "test@example.local"), ("user.name", "Test User"), ("core.autocrlf", "false")):
            _git(repo, "config", key, value)
        (repo / "test").mkdir()
        (repo / "price.js").write_text(SOURCE, encoding="utf-8")
        (repo / "test" / "price.test.js").write_text(test, encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "base")

        def change(r) -> None:
            (r / "price.js").write_text(source, encoding="utf-8")
            (r / "test" / "price.test.js").write_text(test + new_test, encoding="utf-8")

        _commit_pr_branch(repo, "pr", change)
        return validate_pr(repo, "main", "pr", mode="scoped_bugfix", test_cmd=["node", "--test", "test/price.test.js"], flaky_runs=1)

    def test_a_change_that_the_tests_check_needs_no_person(self) -> None:
        res = self._check(SOURCE.replace("x * 2", "2 * x"))
        self.assertEqual((res.verdict, res.reasons, res.review_reasons), ("approved", [], []))

    def test_a_change_that_no_test_runs_goes_back_for_a_test(self) -> None:
        res = self._check(SOURCE.replace("x + 1", "x + 3"))
        self.assertIn("missing_companion_test", res.reasons)
        self.assertNotIn("changed_line_coverage_low", res.reasons)

    def test_with_a_new_test_unrun_lines_are_only_a_warning(self) -> None:
        source = SOURCE.replace("x * 2", "x * 3").replace("x + 1", "x + 3 + 0 * 1")
        test = TEST.replace("40", "60")
        res = self._check(source, new_test="test('more', () => { assert.strictEqual(price(30), 90); });\n", test=test)
        self.assertNotIn("changed_line_coverage_low", res.reasons)
        self.assertTrue(any("price.js" in text for text in res.checks["warnings"]))


class CombineTests(unittest.TestCase):
    ONE = {"status": "ok", "measured": True, "total_lines": 4, "covered_lines": 3, "coverage_ratio": 0.75, "uncovered_by_file": {"a.py": [1]}}

    def test_two_languages(self) -> None:
        both = combine(self.ONE, {**self.ONE, "covered_lines": 4, "uncovered_by_file": {}})
        self.assertEqual((both["total_lines"], both["covered_lines"], both["coverage_ratio"]), (8, 7, 0.875))
        self.assertEqual(combine(None, self.ONE), self.ONE)
        failed = {"status": "unsupported_runner", "measured": False}
        self.assertEqual((combine(self.ONE, failed), combine(failed, self.ONE), combine(failed, failed)), (self.ONE, self.ONE, failed))


if __name__ == "__main__":
    unittest.main()
