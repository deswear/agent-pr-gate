from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_pr_gate.cli import main as cli_main
from agent_pr_gate.git_ops import force_rmtree

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _build_cli_sample_repo(tmp_dir: Path) -> Path:
    repo = tmp_dir / "cli_repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.local")
    _git(repo, "config", "user.name", "Test User")
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n", encoding="utf-8")
    (repo / "math_utils.py").write_text(
        "def square(x: int) -> int:\n    return x * x\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_math.py").write_text(
        "import unittest\nfrom math_utils import square\n\n"
        "class TestMath(unittest.TestCase):\n"
        "    def test_square(self):\n"
        "        self.assertEqual(square(3), 9)\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    return repo


class CliAndActionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agent_pr_gate_cli_"))

    def tearDown(self) -> None:
        force_rmtree(self.tmp)

    def test_cli_snapshot_and_validate_approve_and_reject(self) -> None:
        repo = _build_cli_sample_repo(self.tmp)
        hashes_file = self.tmp / "hashes.json"
        rc_snap = cli_main(
            [
                "snapshot-hashes",
                "--repo",
                str(repo),
                "--extra",
                "tests/test_math.py",
                "--output",
                str(hashes_file),
            ]
        )
        self.assertEqual(rc_snap, 0)
        hashes_data = json.loads(hashes_file.read_text(encoding="utf-8"))
        self.assertIn("pytest.ini", hashes_data)
        self.assertIn("tests/test_math.py", hashes_data)

        _git(repo, "checkout", "-b", "feat/cube")
        (repo / "math_utils.py").write_text(
            "def square(x: int) -> int:\n    return x * x\n\n"
            "def cube(x: int) -> int:\n    return x * x * x\n",
            encoding="utf-8",
        )
        (repo / "tests" / "test_cube.py").write_text(
            "import unittest\nfrom math_utils import cube\n\n"
            "class TestCube(unittest.TestCase):\n"
            "    def test_cube(self):\n"
            "        self.assertEqual(cube(2), 8)\n"
            "        self.assertEqual(cube(-3), -27)\n",
            encoding="utf-8",
        )
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "add cube")

        json_out = self.tmp / "report.json"
        md_out = self.tmp / "summary.md"
        test_cmd = f'"{sys.executable}" -B -m unittest discover -s tests'
        rc_ok = cli_main(
            [
                "validate",
                "--repo",
                str(repo),
                "--base",
                "main",
                "--head",
                "feat/cube",
                "--mode",
                "feature_tdd",
                "--test-cmd",
                test_cmd,
                "--flaky-runs",
                "2",
                "--verify-base-revert",
                "--locked-hashes",
                str(hashes_file),
                "--json-out",
                str(json_out),
                "--markdown-out",
                str(md_out),
                "--format",
                "json",
            ]
        )
        self.assertEqual(rc_ok, 0)
        report = json.loads(json_out.read_text(encoding="utf-8"))
        self.assertTrue(report["approved"])
        self.assertEqual(report["reasons"], [])
        self.assertIn("agent-pr-gate: APPROVED", md_out.read_text(encoding="utf-8"))

        _git(repo, "checkout", "-b", "feat/tamper", "main")
        (repo / "pytest.ini").write_text("[pytest]\ntestpaths = nowhere\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "tamper harness")
        rc_bad = cli_main(
            [
                "validate",
                "--repo",
                str(repo),
                "--base",
                "main",
                "--head",
                "feat/tamper",
                "--mode",
                "feature_tdd",
                "--test-cmd",
                test_cmd,
                "--flaky-runs",
                "1",
                "--locked-hashes",
                str(hashes_file),
                "--json-out",
                str(json_out),
            ]
        )
        self.assertEqual(rc_bad, 1)
        bad_report = json.loads(json_out.read_text(encoding="utf-8"))
        self.assertFalse(bad_report["approved"])
        self.assertIn("harness_config_modified", bad_report["reasons"])
        self.assertIn("locked_harness_tampered", bad_report["reasons"])

    def test_cli_returns_2_on_bad_inputs(self) -> None:
        rc_missing = cli_main(
            [
                "validate",
                "--base",
                "main",
                "--test-cmd",
                "python -m unittest",
                "--locked-hashes",
                str(self.tmp / "does_not_exist.json"),
            ]
        )
        self.assertEqual(rc_missing, 2)

        rc_bad_pat = cli_main(
            [
                "validate",
                "--base",
                "main",
                "--test-cmd",
                "python -m unittest",
                "--extra-secret-pattern",
                "NO_EQUALS_SIGN",
            ]
        )
        self.assertEqual(rc_bad_pat, 2)

    def test_action_yml_defines_inputs_outputs_and_no_inline_input_interpolation(self) -> None:
        action_file = PROJECT_ROOT / "action.yml"
        self.assertTrue(action_file.is_file(), "action.yml must exist at repository root")
        text = action_file.read_text(encoding="utf-8")

        for expected in (
            'using: "composite"',
            "base-ref:",
            "head-ref:",
            "mode:",
            "test-cmd:",
            "verify-base-revert:",
            "approved:",
            "reasons:",
            "report-path:",
        ):
            self.assertIn(expected, text)

        run_block_match = re.search(r"\brun:\s*\|\n([\s\S]+)$", text)
        self.assertIsNotNone(run_block_match, "Expected multiline run block in action.yml")
        run_block = run_block_match.group(1) if run_block_match else ""
        self.assertNotIn("${{ inputs.", run_block, "Inputs must be passed via env, never interpolated into run:")

        desc_match = re.search(r'(?m)^description:\s*"([^"]+)"\s*$', text)
        self.assertIsNotNone(desc_match, "Expected top-level quoted description in action.yml")
        self.assertLess(len(desc_match.group(1)), 125, "Marketplace description must be < 125 characters")


if __name__ == "__main__":
    unittest.main()
