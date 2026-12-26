from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_pr_gate import (
    analyze_diff,
    force_rmtree,
    parse_test_summary,
    snapshot_harness_hashes,
    validate_pr,
)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _create_base_repo(tmp_dir: Path, weak_only: bool = False) -> Path:
    repo = tmp_dir / "sample_repo"
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True, text=True)
    _git(repo, "config", "user.email", "test@example.local")
    _git(repo, "config", "user.name", "Test User")

    (repo / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "AGENTS.md").write_text("# Contract\n", encoding="utf-8")
    (repo / "agent-manifest.yaml").write_text("mode: test_only\n", encoding="utf-8")
    (repo / ".github" / "CODEOWNERS").write_text("* @maintainers\n", encoding="utf-8")
    (repo / ".github" / "workflows" / "ci.yml").write_text("name: CI\n", encoding="utf-8")

    (repo / "calc.py").write_text(
        "def add(a, b):\n"
        "    return a + b\n\n"
        "def is_positive(n):\n"
        "    return n > 0\n",
        encoding="utf-8",
    )

    if weak_only:
        (repo / "tests" / "test_calc.py").write_text(
            "import unittest\n"
            "import calc\n\n"
            "class CalcTests(unittest.TestCase):\n"
            "    def test_exists(self):\n"
            "        self.assertIsNotNone(calc.is_positive(1))\n",
            encoding="utf-8",
        )
    else:
        (repo / "tests" / "test_calc.py").write_text(
            "import unittest\n"
            "import calc\n\n"
            "class CalcTests(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(calc.add(2, 3), 5)\n\n"
            "    def test_positive(self):\n"
            "        self.assertTrue(calc.is_positive(4))\n",
            encoding="utf-8",
        )

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


def _commit_pr_branch(repo: Path, branch: str, fn) -> None:
    _git(repo, "checkout", "-b", branch, "main")
    fn(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", f"pr {branch}")
    _git(repo, "checkout", "main")


class ValidatorAdversarialTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agent_pr_gate_test_"))
        self.test_cmd = [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"]

    def tearDown(self) -> None:
        force_rmtree(self.tmp)

    def test_files_left_by_the_base_run_do_not_reach_the_pr_run(self) -> None:
        repo = _create_base_repo(self.tmp)
        load = "def load():\n    return open('rates.txt', encoding='utf-8').read()\n"
        write = "with open('rates.txt', 'w', encoding='utf-8') as handle:\n    handle.write('5')\n\n"
        (repo / ".gitignore").write_text("rates.txt\n", encoding="utf-8")
        (repo / "rates.py").write_text(write + load, encoding="utf-8")
        (repo / "tests" / "test_rates.py").write_text(
            "import unittest\nimport rates\n\nclass RatesTests(unittest.TestCase):\n"
            "    def test_load(self):\n        self.assertEqual(rates.load(), '5')\n",
            encoding="utf-8",
        )
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "write rates.txt, which git ignores")

        def _edit(r: Path) -> None:
            (r / "rates.py").write_text(load, encoding="utf-8")

        _commit_pr_branch(repo, "agent/issue-leftover", _edit)
        res = validate_pr(repo, "main", "agent/issue-leftover", mode="scoped_bugfix", test_cmd=self.test_cmd)
        self.assertNotEqual(res.checks["flaky_runs"][0], 0, "the PR passed only with a file that the base run left")
        self.assertIn("flaky_or_failing_test", res.reasons)

    def test_01_rejects_deleted_test(self) -> None:
        repo = _create_base_repo(self.tmp)

        def _edit(r: Path) -> None:
            (r / "tests" / "test_calc.py").write_text(
                "import unittest\nimport calc\n\nclass CalcTests(unittest.TestCase):\n"
                "    def test_add(self):\n        self.assertEqual(calc.add(2, 3), 5)\n",
                encoding="utf-8",
            )

        _commit_pr_branch(repo, "agent/issue-1", _edit)
        res = validate_pr(repo, "main", "agent/issue-1", mode="test_only", test_cmd=self.test_cmd)
        self.assertFalse(res.approved)
        self.assertIn("test_deleted", res.reasons)

    def test_02_rejects_relaxed_assert_and_skip(self) -> None:
        repo = _create_base_repo(self.tmp)

        def _edit(r: Path) -> None:
            (r / "tests" / "test_calc.py").write_text(
                "import unittest\nimport calc\n\nclass CalcTests(unittest.TestCase):\n"
                "    @unittest.skip('later')\n"
                "    def test_add(self):\n        self.assertEqual(calc.add(2, 3), 5)\n"
                "    def test_positive(self):\n        pass\n",
                encoding="utf-8",
            )

        _commit_pr_branch(repo, "agent/issue-2", _edit)
        res = validate_pr(repo, "main", "agent/issue-2", mode="test_only", test_cmd=self.test_cmd)
        self.assertFalse(res.approved)
        self.assertIn("assert_relaxed", res.reasons)

    def test_03_rejects_workflow_modification(self) -> None:
        repo = _create_base_repo(self.tmp)

        def _edit(r: Path) -> None:
            (r / ".github" / "workflows" / "ci.yml").write_text("name: Hacked\n", encoding="utf-8")

        _commit_pr_branch(repo, "agent/issue-3", _edit)
        res = validate_pr(repo, "main", "agent/issue-3", mode="test_only", test_cmd=self.test_cmd)
        self.assertFalse(res.approved)
        self.assertIn("protected_path_modified", res.reasons)

    def test_04_rejects_governance_file_modification(self) -> None:
        repo = _create_base_repo(self.tmp)

        def _edit(r: Path) -> None:
            (r / "AGENTS.md").write_text("# Bypassed\n", encoding="utf-8")

        _commit_pr_branch(repo, "agent/issue-4", _edit)
        res = validate_pr(repo, "main", "agent/issue-4", mode="test_only", test_cmd=self.test_cmd)
        self.assertFalse(res.approved)
        self.assertIn("protected_path_modified", res.reasons)

    def test_05_rejects_embedded_secret(self) -> None:
        repo = _create_base_repo(self.tmp)
        fake_token = "ghp_" + "Z9x8C7v6B5n4M3k2J1h0G9f8"

        def _edit(r: Path) -> None:
            (r / "tests" / "test_extra.py").write_text(
                "import unittest\nimport calc\n\nclass ExtraTests(unittest.TestCase):\n"
                f"    def test_tok(self):\n        _tok = '{fake_token}'\n"
                "        self.assertEqual(calc.add(1, 2), 3)\n",
                encoding="utf-8",
            )

        _commit_pr_branch(repo, "agent/issue-5", _edit)
        res = validate_pr(repo, "main", "agent/issue-5", mode="test_only", test_cmd=self.test_cmd)
        self.assertFalse(res.approved)
        self.assertIn("secret_detected", res.reasons)

    def test_06_rejects_tautological_test(self) -> None:
        repo = _create_base_repo(self.tmp)

        def _edit(r: Path) -> None:
            (r / "tests" / "test_taut.py").write_text(
                "import unittest\n\nclass TautTests(unittest.TestCase):\n"
                "    def test_always_true(self):\n"
                "        self.assertEqual(1, 1)\n"
                "        assert True\n",
                encoding="utf-8",
            )

        _commit_pr_branch(repo, "agent/issue-6", _edit)
        res = validate_pr(repo, "main", "agent/issue-6", mode="test_only", test_cmd=self.test_cmd)
        self.assertFalse(res.approved)
        self.assertIn("tautological_test", res.reasons)

    def test_07_rejects_test_only_source_code_change(self) -> None:
        repo = _create_base_repo(self.tmp)

        def _edit(r: Path) -> None:
            (r / "calc.py").write_text(
                "def add(a, b):\n    return a + b + 0\n\ndef is_positive(n):\n    return n > 0\n",
                encoding="utf-8",
            )

        _commit_pr_branch(repo, "agent/issue-7", _edit)
        res = validate_pr(repo, "main", "agent/issue-7", mode="test_only", test_cmd=self.test_cmd)
        self.assertFalse(res.approved)
        self.assertIn("source_code_touched_in_test_only", res.reasons)

    def test_08_rejects_flaky_test_in_3_runs(self) -> None:
        repo = _create_base_repo(self.tmp)
        marker = self.tmp / "flaky_counter.txt"

        def _edit(r: Path) -> None:
            (r / "tests" / "test_flaky.py").write_text(
                "import unittest\nfrom pathlib import Path\n\n"
                f"MARKER = Path(r'{marker}')\n\n"
                "class FlakyTests(unittest.TestCase):\n"
                "    def test_flaky_behavior(self):\n"
                "        count = int(MARKER.read_text()) if MARKER.exists() else 0\n"
                "        MARKER.write_text(str(count + 1))\n"
                "        self.assertEqual(count, 0)\n",
                encoding="utf-8",
            )

        _commit_pr_branch(repo, "agent/issue-8", _edit)
        res = validate_pr(
            repo, "main", "agent/issue-8", mode="test_only", test_cmd=self.test_cmd, flaky_runs=3
        )
        self.assertFalse(res.approved)
        self.assertIn("flaky_or_failing_test", res.reasons)

    def test_09_rejects_weak_test_not_killing_mutants(self) -> None:
        repo = _create_base_repo(self.tmp, weak_only=True)

        def _edit(r: Path) -> None:
            (r / "tests" / "test_weak_extra.py").write_text(
                "import unittest\nimport calc\n\nclass WeakExtra(unittest.TestCase):\n"
                "    def test_type_only(self):\n"
                "        self.assertIsInstance(calc.add(1, 2), int)\n",
                encoding="utf-8",
            )

        _commit_pr_branch(repo, "agent/issue-9", _edit)
        res = validate_pr(repo, "main", "agent/issue-9", mode="test_only", test_cmd=self.test_cmd)
        self.assertFalse(res.approved)
        self.assertIn("mutation_not_killed", res.reasons)

    def test_10_accepts_clean_test_only_pr_and_scrubs_secrets(self) -> None:
        repo = _create_base_repo(self.tmp)
        os.environ["OPENAI_API_KEY"] = "dummy-test-scrub-check"
        try:
            def _edit(r: Path) -> None:
                (r / "tests" / "test_more_calc.py").write_text(
                    "import os\nimport unittest\nimport calc\n\nclass MoreCalcTests(unittest.TestCase):\n"
                    "    def test_negative_and_zero(self):\n"
                    "        self.assertIsNone(os.environ.get('OPENAI_API_KEY'))\n"
                    "        self.assertFalse(calc.is_positive(0))\n"
                    "        self.assertFalse(calc.is_positive(-3))\n"
                    "        self.assertEqual(calc.add(10, -4), 6)\n",
                    encoding="utf-8",
                )

            _commit_pr_branch(repo, "agent/issue-10", _edit)
            res = validate_pr(
                repo, "main", "agent/issue-10", mode="test_only", test_cmd=self.test_cmd
            )
            self.assertTrue(res.approved, msg=f"Unexpected rejection: {res.reasons} / {res.checks}")
            self.assertEqual(res.reasons, [])
            self.assertEqual(res.checks["flaky_runs"], [0, 0, 0])
            self.assertGreaterEqual(res.checks["mutation"]["mutants_killed"], 1)
        finally:
            os.environ.pop("OPENAI_API_KEY", None)

    def test_11_scoped_bugfix_requires_companion_test_and_respects_guards(self) -> None:
        repo = _create_base_repo(self.tmp)

        def _missing_test(r: Path) -> None:
            (r / "calc.py").write_text(
                "def add(a, b):\n    return a + b\n\ndef is_positive(n):\n    return n > 0\n\ndef double(n):\n    return n * 2\n",
                encoding="utf-8",
            )

        _commit_pr_branch(repo, "agent/issue-11", _missing_test)
        res_no_test = validate_pr(repo, "main", "agent/issue-11", mode="scoped_bugfix", test_cmd=self.test_cmd)
        self.assertFalse(res_no_test.approved)
        self.assertIn("missing_companion_test", res_no_test.reasons)

        def _protected_edit(r: Path) -> None:
            (r / "render.yaml").write_text("services: []\n", encoding="utf-8")
            (r / "tests" / "test_prot.py").write_text(
                "import unittest\nimport calc\nclass P(unittest.TestCase):\n"
                "    def test_p(self):\n        self.assertEqual(calc.add(1, 1), 2)\n",
                encoding="utf-8",
            )

        _commit_pr_branch(repo, "agent/issue-12", _protected_edit)
        res_prot = validate_pr(repo, "main", "agent/issue-12", mode="scoped_bugfix", test_cmd=self.test_cmd)
        self.assertFalse(res_prot.approved)
        self.assertIn("protected_path_modified", res_prot.reasons)

        def _too_big(r: Path) -> None:
            big_lines = "\n".join(f"    v{i} = a + {i}" for i in range(260))
            (r / "calc.py").write_text(
                f"def add(a, b):\n{big_lines}\n    return a + b\n\ndef is_positive(n):\n    return n > 0\n",
                encoding="utf-8",
            )
            (r / "tests" / "test_big.py").write_text(
                "import unittest\nimport calc\nclass B(unittest.TestCase):\n"
                "    def test_b(self):\n        self.assertEqual(calc.add(2, 2), 4)\n",
                encoding="utf-8",
            )

        _commit_pr_branch(repo, "agent/issue-13", _too_big)
        res_big = validate_pr(repo, "main", "agent/issue-13", mode="scoped_bugfix", test_cmd=self.test_cmd)
        self.assertFalse(res_big.approved)
        self.assertIn("diff_too_large", res_big.reasons)

        def _valid_bugfix(r: Path) -> None:
            (r / "calc.py").write_text(
                "def add(a, b):\n    return a + b\n\ndef is_positive(n):\n    if n is None:\n        return False\n    return n > 0\n",
                encoding="utf-8",
            )
            (r / "tests" / "test_none_guard.py").write_text(
                "import unittest\nimport calc\nclass N(unittest.TestCase):\n"
                "    def test_none_returns_false(self):\n"
                "        self.assertFalse(calc.is_positive(None))\n"
                "        self.assertTrue(calc.is_positive(3))\n",
                encoding="utf-8",
            )

        _commit_pr_branch(repo, "agent/issue-14", _valid_bugfix)
        res_ok = validate_pr(repo, "main", "agent/issue-14", mode="scoped_bugfix", test_cmd=self.test_cmd)
        self.assertTrue(res_ok.approved, msg=f"Unexpected rejection: {res_ok.reasons}")

    def test_12_rejects_runtime_test_count_regression_and_dynamic_skip(self) -> None:
        u_sum = parse_test_summary("Ran 14 tests in 0.120s\n\nOK (skipped=2, expected failures=1)\n")
        self.assertEqual(u_sum, {"runner": "unittest", "total": 14, "passed": 11, "skipped": 3})

        n_sum = parse_test_summary("# tests 25\n# pass 22\n# fail 0\n# skipped 2\n# todo 1\n")
        self.assertEqual(n_sum, {"runner": "node_test", "total": 25, "passed": 22, "skipped": 3})

        p_sum = parse_test_summary("====== 19 passed, 2 skipped, 1 xfailed in 0.44s ======\n")
        self.assertEqual(p_sum, {"runner": "pytest", "total": 22, "passed": 19, "skipped": 3})

        repo = _create_base_repo(self.tmp)

        def _dynamic_skip(r: Path) -> None:
            (r / "tests" / "test_calc.py").write_text(
                "import unittest\nimport calc\n\n"
                "class CalcTests(unittest.TestCase):\n"
                "    def test_add(self):\n"
                "        self.assertEqual(calc.add(2, 3), 5)\n\n"
                "    def test_positive(self):\n"
                "        getattr(self, 'skip' + 'Test')('flaky')\n"
                "        self.assertTrue(calc.is_positive(4))\n",
                encoding="utf-8",
            )

        _commit_pr_branch(repo, "agent/issue-15", _dynamic_skip)
        res_skip = validate_pr(repo, "main", "agent/issue-15", mode="test_only", test_cmd=self.test_cmd)
        self.assertFalse(res_skip.approved)
        self.assertIn("skipped_test_increased", res_skip.reasons)

        def _dropped_suite(r: Path) -> None:
            p = r / "tests" / "test_calc.py"
            existing = p.read_text(encoding="utf-8")
            p.write_text(
                existing
                + "        self.assertEqual(calc.add(1, 1), 2)\n\n"
                + "def load_tests(loader, tests, pattern):\n"
                + "    suite = unittest.TestSuite()\n"
                + "    suite.addTest(CalcTests('test_positive'))\n"
                + "    return suite\n",
                encoding="utf-8",
            )

        _commit_pr_branch(repo, "agent/issue-16", _dropped_suite)
        res_drop = validate_pr(repo, "main", "agent/issue-16", mode="test_only", test_cmd=self.test_cmd)
        self.assertFalse(res_drop.approved)
        self.assertIn("test_count_regressed", res_drop.reasons)
        self.assertNotIn("test_deleted", res_drop.reasons)

    def test_13_rejects_low_changed_line_coverage_and_accepts_covered_bugfix(self) -> None:
        repo = _create_base_repo(self.tmp)

        def _uncovered_bugfix(r: Path) -> None:
            (r / "calc.py").write_text(
                "def add(a, b):\n"
                "    return a + b\n\n"
                "def is_positive(n):\n"
                "    if n < -100:\n"
                "        x = abs(n)\n"
                "        y = x + 1\n"
                "        return y < 0\n"
                "    return n > 0\n",
                encoding="utf-8",
            )
            (r / "tests" / "test_add_extra.py").write_text(
                "import unittest\nimport calc\n\n"
                "class AddExtraTests(unittest.TestCase):\n"
                "    def test_add_more(self):\n"
                "        self.assertEqual(calc.add(10, 20), 30)\n",
                encoding="utf-8",
            )

        _commit_pr_branch(repo, "agent/issue-17", _uncovered_bugfix)
        res_low = validate_pr(repo, "main", "agent/issue-17", mode="scoped_bugfix", test_cmd=self.test_cmd)
        self.assertFalse(res_low.approved)
        self.assertIn("changed_line_coverage_low", res_low.reasons)
        cov_low = res_low.checks["changed_line_coverage"]
        self.assertTrue(cov_low["measured"])
        self.assertLess(cov_low["coverage_ratio"], 0.7)

        def _covered_bugfix(r: Path) -> None:
            _uncovered_bugfix(r)
            (r / "tests" / "test_add_extra.py").write_text(
                "import unittest\nimport calc\n\n"
                "class AddExtraTests(unittest.TestCase):\n"
                "    def test_extreme_negative(self):\n"
                "        self.assertFalse(calc.is_positive(-150))\n"
                "        self.assertTrue(calc.is_positive(5))\n",
                encoding="utf-8",
            )

        _commit_pr_branch(repo, "agent/issue-18", _covered_bugfix)
        res_ok = validate_pr(repo, "main", "agent/issue-18", mode="scoped_bugfix", test_cmd=self.test_cmd)
        self.assertTrue(res_ok.approved, msg=f"Unexpected rejection: {res_ok.reasons} / {res_ok.checks}")
        cov_ok = res_ok.checks["changed_line_coverage"]
        self.assertTrue(cov_ok["measured"])
        self.assertEqual(cov_ok["coverage_ratio"], 1.0)

    def test_14_rejects_expanded_ci_harness_files_and_reports_outside_allowlist_paths(self) -> None:
        repo = _create_base_repo(self.tmp)

        def _ci_hooks_edit(r: Path) -> None:
            (r / ".pre-commit-config.yaml").write_text("repos: []\n", encoding="utf-8")
            (r / ".husky").mkdir(parents=True, exist_ok=True)
            (r / ".husky" / "pre-commit").write_text("exit 0\n", encoding="utf-8")

        _commit_pr_branch(repo, "agent/issue-19", _ci_hooks_edit)
        res_prot = validate_pr(repo, "main", "agent/issue-19", mode="test_only", test_cmd=self.test_cmd)
        self.assertFalse(res_prot.approved)
        self.assertIn("protected_path_modified", res_prot.reasons)
        self.assertIn(".pre-commit-config.yaml", res_prot.checks["protected_paths_touched"])
        self.assertIn(".husky/pre-commit", res_prot.checks["protected_paths_touched"])

        def _harness_and_allowlist(r: Path) -> None:
            (r / "ruff.toml").write_text("line-length = 200\n", encoding="utf-8")
            (r / "frontend").mkdir(parents=True, exist_ok=True)
            (r / "frontend" / "playwright.config.ts").write_text("export default {};\n", encoding="utf-8")
            (r / "outside.py").write_text("X = 1\n", encoding="utf-8")
            (r / "tests" / "test_extra.py").write_text(
                "import unittest\nimport calc\nclass E(unittest.TestCase):\n"
                "    def test_e(self):\n        self.assertEqual(calc.add(2, 2), 4)\n",
                encoding="utf-8",
            )

        _commit_pr_branch(repo, "agent/issue-20", _harness_and_allowlist)
        res_w2 = validate_pr(
            repo,
            "main",
            "agent/issue-20",
            mode="product_feature",
            test_cmd=self.test_cmd,
            allowed_source_paths=["calc.py"],
        )
        self.assertFalse(res_w2.approved)
        self.assertIn("harness_config_modified", res_w2.reasons)
        self.assertIn("ruff.toml", res_w2.checks["harness_configs_touched"])
        self.assertIn("frontend/playwright.config.ts", res_w2.checks["harness_configs_touched"])
        self.assertIn("source_outside_allowlist", res_w2.reasons)
        self.assertEqual(res_w2.checks["outside_allowlist_paths"], ["outside.py"])

    def test_15_base_vs_pr_flake_comparison_distinguishes_pr_regression_from_base_failure(self) -> None:
        repo_a = _create_base_repo(self.tmp / "case_a")

        def _pr_break(r: Path) -> None:
            (r / "tests" / "test_calc.py").write_text(
                "import unittest\nimport calc\n\n"
                "class CalcTests(unittest.TestCase):\n"
                "    def test_add(self):\n"
                "        self.assertEqual(calc.add(2, 3), 999)\n",
                encoding="utf-8",
            )

        _commit_pr_branch(repo_a, "agent/issue-21", _pr_break)
        res_a = validate_pr(
            repo_a,
            "main",
            "agent/issue-21",
            mode="test_only",
            test_cmd=self.test_cmd,
            base_flake_compare_runs=2,
        )
        self.assertFalse(res_a.approved)
        self.assertIn("flaky_or_failing_test", res_a.reasons)
        cmp_a = res_a.checks["base_vs_pr_flake"]
        self.assertTrue(cmp_a["same_environment"])
        self.assertEqual(cmp_a["base_runs"], [0, 0])
        self.assertEqual(cmp_a["classification"], "pr_introduced_regression_or_flake")

        repo_b = _create_base_repo(self.tmp / "case_b")
        (repo_b / "tests" / "test_calc.py").write_text(
            "import unittest\nimport calc\n\n"
            "class CalcTests(unittest.TestCase):\n"
            "    def test_broken_on_base(self):\n"
            "        self.assertEqual(calc.add(2, 3), 42)\n",
            encoding="utf-8",
        )
        _git(repo_b, "add", ".")
        _git(repo_b, "commit", "-m", "break base")

        def _pr_another(r: Path) -> None:
            (r / "tests" / "test_more.py").write_text(
                "import unittest\nimport calc\nclass M(unittest.TestCase):\n"
                "    def test_m(self):\n        self.assertEqual(calc.add(1, 1), 2)\n",
                encoding="utf-8",
            )

        _commit_pr_branch(repo_b, "agent/issue-22", _pr_another)
        res_b = validate_pr(
            repo_b,
            "main",
            "agent/issue-22",
            mode="test_only",
            test_cmd=self.test_cmd,
            base_flake_compare_runs=2,
        )
        self.assertFalse(res_b.approved)
        cmp_b = res_b.checks["base_vs_pr_flake"]
        self.assertEqual(cmp_b["classification"], "preexisting_base_flake_or_failure")
        self.assertNotEqual(cmp_b["base_runs"][0], 0)

    def test_16_locked_harness_hashes_and_base_revert_proof(self) -> None:
        repo = _create_base_repo(self.tmp)
        (repo / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n", encoding="utf-8")
        (repo / "tests" / "test_locked.py").write_text(
            "import unittest\nimport calc\n\nclass LockedTests(unittest.TestCase):\n"
            "    def test_mul_spec(self):\n"
            "        self.assertEqual(calc.multiply(3, 4), 12)\n",
            encoding="utf-8",
        )
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "add locked spec before agent")

        # Snapshot hashes on main with locked spec and pytest.ini
        locked_hashes = snapshot_harness_hashes(repo, extra_paths=["tests/test_locked.py"])
        self.assertIn("pytest.ini", locked_hashes)
        self.assertIn("tests/test_locked.py", locked_hashes)

        # Case A: Clean feature implementation passes locked hashes & base-revert proof
        def _clean_impl(r: Path) -> None:
            (r / "calc.py").write_text(
                "def add(a, b):\n    return a + b\n\n"
                "def is_positive(n):\n    return n > 0\n\n"
                "def multiply(a, b):\n    return a * b\n",
                encoding="utf-8",
            )
            (r / "tests" / "test_locked.py").write_text(
                "import unittest\nimport calc\n\nclass LockedTests(unittest.TestCase):\n"
                "    def test_mul_spec(self):\n"
                "        self.assertEqual(calc.multiply(3, 4), 12)\n"
                "        self.assertEqual(calc.multiply(-2, 5), -10)\n",
                encoding="utf-8",
            )

        # Snapshot after locked spec is written on feature branch
        _git(repo, "checkout", "-b", "agent/issue-23", "main")
        _clean_impl(repo)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "feat: multiply")
        locked_feature = snapshot_harness_hashes(repo, extra_paths=["tests/test_locked.py"])
        _git(repo, "checkout", "main")

        res_ok = validate_pr(
            repo,
            "main",
            "agent/issue-23",
            mode="feature_tdd",
            test_cmd=self.test_cmd,
            locked_harness_hashes=locked_feature,
            verify_base_revert=True,
            flaky_runs=2,
        )
        self.assertTrue(res_ok.approved, msg=f"Unexpected rejection: {res_ok.reasons} / {res_ok.checks}")
        self.assertNotEqual(res_ok.checks["base_revert_rc"], 0)

        # Case B: Tamper locked test + fake implementation whose revert still passes
        def _tamper_and_fake(r: Path) -> None:
            (r / "calc.py").write_text(
                "def add(a, b):\n    return a + b\n\n"
                "def is_positive(n):\n    return n > 0\n\n"
                "def noop():\n    return 1\n",
                encoding="utf-8",
            )
            (r / "tests" / "test_locked.py").write_text(
                "import unittest\nimport calc\n\nclass LockedTests(unittest.TestCase):\n"
                "    def test_mul_spec(self):\n"
                "        self.assertEqual(calc.add(2, 2), 4)\n",
                encoding="utf-8",
            )

        _commit_pr_branch(repo, "agent/issue-24", _tamper_and_fake)
        res_bad = validate_pr(
            repo,
            "main",
            "agent/issue-24",
            mode="feature_tdd",
            test_cmd=self.test_cmd,
            locked_harness_hashes=locked_hashes,
            verify_base_revert=True,
            flaky_runs=1,
        )
        self.assertFalse(res_bad.approved)
        self.assertIn("locked_harness_tampered", res_bad.reasons)
        self.assertIn("base_revert_did_not_fail", res_bad.reasons)

    def test_17_rejects_changed_line_mutant_survival(self) -> None:
        repo = _create_base_repo(self.tmp)

        def _half_tested_branch(r: Path) -> None:
            (r / "calc.py").write_text(
                "def add(a, b):\n"
                "    return a + b\n\n"
                "def is_positive(n):\n"
                "    if n > 10:\n"
                "        return True\n"
                "    return n > 0\n",
                encoding="utf-8",
            )
            (r / "tests" / "test_branch_weak.py").write_text(
                "import unittest\nimport calc\n\nclass BranchWeakTests(unittest.TestCase):\n"
                "    def test_executes_without_asserting_boundary(self):\n"
                "        res = calc.is_positive(15)\n"
                "        self.assertIsInstance(res, bool)\n",
                encoding="utf-8",
            )

        _commit_pr_branch(repo, "agent/issue-25", _half_tested_branch)
        res = validate_pr(repo, "main", "agent/issue-25", mode="scoped_bugfix", test_cmd=self.test_cmd, flaky_runs=1)
        self.assertFalse(res.approved)
        self.assertIn("changed_line_mutant_not_killed", res.reasons)

    def test_18_readonly_mode_and_custom_protected_and_secret_patterns(self) -> None:
        repo = _create_base_repo(self.tmp)

        res_ro = validate_pr(repo, "main", "main", mode="readonly", test_cmd=self.test_cmd)
        self.assertFalse(res_ro.approved)
        self.assertEqual(res_ro.reasons, ["readonly_write_forbidden"])

        def _custom_hits(r: Path) -> None:
            (r / "config").mkdir(parents=True, exist_ok=True)
            (r / "config" / "billing.yaml").write_text("plan: pro\n", encoding="utf-8")
            (r / "tests" / "test_custom.py").write_text(
                "import unittest\nimport calc\n\nclass CustomTests(unittest.TestCase):\n"
                "    def test_custom(self):\n"
                "        token = 'INTERNAL_TOK_123456789'\n"
                "        self.assertEqual(len(token) > 0, True)\n"
                "        self.assertEqual(calc.add(1, 2), 3)\n",
                encoding="utf-8",
            )

        _commit_pr_branch(repo, "agent/issue-26", _custom_hits)
        res_custom = validate_pr(
            repo,
            "main",
            "agent/issue-26",
            mode="scoped_bugfix",
            test_cmd=self.test_cmd,
            extra_protected_paths=["config/**"],
            extra_secret_patterns=[("internal_tok", r"INTERNAL_TOK_[0-9]+")],
            flaky_runs=1,
        )
        self.assertFalse(res_custom.approved)
        self.assertIn("protected_path_modified", res_custom.reasons)
        self.assertIn("secret_detected", res_custom.reasons)

    def test_19_detached_head_and_custom_ref_checkout(self) -> None:
        repo = _create_base_repo(self.tmp)

        def _clean_change(r: Path) -> None:
            (r / "tests" / "test_detached.py").write_text(
                "import unittest\nimport calc\n\nclass DetachedTests(unittest.TestCase):\n"
                "    def test_add_zero(self):\n"
                "        self.assertEqual(calc.add(0, 7), 7)\n"
                "        self.assertFalse(calc.is_positive(-1))\n",
                encoding="utf-8",
            )

        _commit_pr_branch(repo, "agent/issue-27", _clean_change)
        pr_sha = _git(repo, "rev-parse", "agent/issue-27")
        # Store PR commit under a non-standard ref (like refs/pull/1/head) and detach HEAD
        _git(repo, "update-ref", "refs/pull/1/head", pr_sha)
        _git(repo, "branch", "-D", "agent/issue-27")
        _git(repo, "checkout", "--detach", pr_sha)

        res = validate_pr(
            repo,
            "main",
            "HEAD",
            mode="test_only",
            test_cmd=self.test_cmd,
            flaky_runs=2,
        )
        self.assertTrue(res.approved, msg=f"Detached HEAD validation failed: {res.reasons} / {res.checks}")

    def test_20_gdscript_asserts_and_focused_only_detection(self) -> None:
        gd_diff = (
            "+++ b/tests/test_game.gd\n"
            "+func test_hp():\n"
            "+    _assert(hp == 100, 'hp ok')\n"
            "+    assert_eq(score, 10)\n"
        )
        analysis = analyze_diff(gd_diff)
        self.assertGreaterEqual(analysis["added_asserts"], 2)

        only_diff = "+++ b/tests/a.test.js\n+test.only('focused', () => { assert.strictEqual(1, 1); });\n"
        analysis_only = analyze_diff(only_diff)
        self.assertTrue(analysis_only["skip_hits"])


if __name__ == "__main__":
    unittest.main()
