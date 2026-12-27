"""A signature shows that a report was not changed after it was signed."""

import contextlib
import io
import json
import unittest
from pathlib import Path

from agent_pr_gate.cli import main as cli_main
from tests import test_receipt as receipt

KEY = "only for this test " * 3  # not a real key


class SignedReportTests(unittest.TestCase):
    def setUp(self) -> None:
        receipt.ReceiptAndTrustedLockTests.setUp(self)
        self.base = self.head = receipt._git(self.repo, "rev-parse", "HEAD")
        self.report, self.key, self.signature = self.tmp / "report.json", self.tmp / "key", self.tmp / "report.json.sig"
        self.key.write_text(KEY + "\n", encoding="utf-8")
        self._write(approved=True)

    tearDown = receipt.ReceiptAndTrustedLockTests.tearDown
    _commit = receipt.ReceiptAndTrustedLockTests._commit

    def _write(self, **values) -> None:
        self.report.write_text(json.dumps({"checks": {"receipt": {"base_sha": self.base, "head_sha": self.head}}, **values}), encoding="utf-8")

    def _run(self, *args: object):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = cli_main([str(arg) for arg in args])
        return code, out.getvalue()

    def _sign(self, key: Path):
        return self._run("sign-report", "--repo", self.repo, "--report", self.report, "--key-file", key)

    def _verify(self, *more: object):
        return self._run("verify-report", "--repo", self.repo, "--report", self.report, "--base", self.base, *more)

    def test_an_unchanged_report_is_valid(self) -> None:
        self.assertEqual(self._sign(self.key)[0], 0)
        code, text = self._verify("--key-file", self.key)
        self.assertEqual(code, 0, text)
        self.assertIn("signature checked", text)
        self.assertNotIn(KEY.strip(), text + self.signature.read_text(encoding="utf-8"))

    def test_a_changed_report_is_refused(self) -> None:
        self._write(approved=False)
        self._sign(self.key)
        self._write(approved=True)
        self.assertEqual(self._verify()[0], 0)  # without the key nobody can tell
        code, text = self._verify("--key-file", self.key)
        self.assertEqual(code, 1)
        self.assertIn("signature_mismatch", text)

    def test_another_key_or_no_signature_is_refused(self) -> None:
        other = self.tmp / "other"
        other.write_text("another text for this test only, not a key", encoding="utf-8")
        self.assertIn("signature_missing", self._verify("--key-file", self.key)[1])
        self._sign(other)
        code, text = self._verify("--key-file", self.key)
        self.assertEqual((code, "signature_mismatch" in text), (1, True))

    def test_a_signature_file_with_other_content_is_refused(self) -> None:
        for content in (b"", b"\xff\xfe", "ü".encode(), b"v1=" + b"0" * 64):
            self.signature.write_bytes(content)
            code, text = self._verify("--key-file", self.key)
            self.assertEqual((code, "signature_mismatch" in text), (1, True), content)

    def test_a_key_in_the_repository_or_a_short_key_is_an_error(self) -> None:
        inside, short = self.repo / "key", self.tmp / "short"
        inside.write_text(KEY, encoding="utf-8")
        short.write_text("too short", encoding="utf-8")
        for key in (inside, short):
            code, text = self._sign(key)
            self.assertEqual(code, 2, text)
            self.assertEqual(self._verify("--key-file", key)[0], 2)
        self.assertFalse(self.signature.exists())


if __name__ == "__main__":
    unittest.main()
