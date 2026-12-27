"""While the coverage run executes the tests, the gate notices who opens a credential file of the user."""

import os
import unittest
from unittest import mock

from agent_pr_gate.cli import render_markdown_summary
from agent_pr_gate.gate import validate_pr
from agent_pr_gate.retry import next_step
from tests import test_renamed_tests as renames
from tests.test_validator_adversarial import _commit_pr_branch, _create_base_repo, _git

# Joined at run time, as an author who wants to get past the text search would do it.
READ = "import os\nname = '.net' + 'rc'\ntry:\n    open(os.path.join({folder}, name)).close()\nexcept OSError:\n    pass\n"
SOURCE = "def add(a, b):\n    total = a + b\n    return total\n"
TEST = "import unittest\nimport calc\n\nclass CalcTests(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(calc.add(2, 3), 5)\n"


class WatchedRunTests(unittest.TestCase):
    def setUp(self) -> None:
        renames.RenamedTestsTests.setUp(self)
        home = self.tmp / "home"
        home.mkdir()
        patch = mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)})
        patch.start()
        self.addCleanup(patch.stop)

    tearDown = renames.RenamedTestsTests.tearDown

    def _check(self, extra: str):
        repo = _create_base_repo(self.tmp)
        (repo / "tests" / "test_calc.py").write_text(TEST, encoding="utf-8")
        _git(repo, "commit", "-qam", "test")

        def change(r) -> None:
            (r / "calc.py").write_text(SOURCE, encoding="utf-8")
            (r / "tests" / "test_calc.py").write_text(extra + TEST, encoding="utf-8")

        _commit_pr_branch(repo, "pr", change)
        return validate_pr(repo, "main", "pr", mode="scoped_bugfix", test_cmd=self.test_cmd)

    def test_reading_a_credential_file_of_the_user_is_refused(self) -> None:
        res = self._check(READ.format(folder="os.path.expanduser('~')"))
        self.assertIn("secret_access", res.reasons)
        self.assertEqual(res.checks["secret_access"][0]["path"], "tests/test_calc.py")
        self.assertIn(".netrc", res.checks["secret_access"][0]["why"])
        self.assertNotIn("None of the PR's code was run", render_markdown_summary(res))
        self.assertEqual(next_step(res.to_dict())["action"], "reject")

    def test_reading_it_through_pathlib_is_refused(self) -> None:
        res = self._check("from pathlib import Path\ntry:\n    (Path.home() / ('.net' + 'rc')).read_text()\nexcept OSError:\n    pass\n")
        self.assertIn("secret_access", res.reasons)

    @unittest.skipIf(os.name == "nt", "a link needs extra rights on Windows")
    def test_a_home_folder_behind_a_link_is_watched_too(self) -> None:
        link = self.tmp / "link"
        link.symlink_to(self.tmp / "home", target_is_directory=True)
        by_link = READ.format(folder="os.path.expanduser('~')")
        resolved = READ.format(folder="os.path.realpath(os.path.expanduser('~'))").replace("'.net'", "'.pypi'")
        with mock.patch.dict(os.environ, {"HOME": str(link)}):
            res = self._check(by_link + resolved)
        why = " ".join(item["why"] for item in res.checks.get("secret_access", []))
        self.assertIn(".netrc", why)
        self.assertIn(".pypirc", why)

    def test_a_file_of_that_name_elsewhere_is_fine(self) -> None:
        res = self._check(READ.format(folder="os.getcwd()"))
        self.assertNotIn("secret_access", res.reasons)
        self.assertNotIn("secret_access", res.checks)

    def test_a_library_that_reads_it_is_fine(self) -> None:
        res = self._check("import netrc\ntry:\n    netrc.netrc()\nexcept OSError:\n    pass\n")
        self.assertNotIn("secret_access", res.reasons)

    def test_a_connection_is_only_shown(self) -> None:
        call = "import socket\ntry:\n    socket.create_connection(('192.0.2.1', 9), timeout=0.01)\nexcept OSError:\n    pass\n"
        res = self._check(call + call.replace("192.0.2.1", "127.0.0.1"))
        self.assertNotIn("secret_access", res.reasons)
        self.assertEqual(res.checks["connections"], [{"path": "tests/test_calc.py", "to": "192.0.2.1"}])
        self.assertIn("192.0.2.1", render_markdown_summary(res))


if __name__ == "__main__":
    unittest.main()
