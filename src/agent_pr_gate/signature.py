"""Sign a report, so that a later change to the file shows."""

from __future__ import annotations

import hashlib
import hmac
from pathlib import Path
from typing import Optional

from .receipt import _path_in_repo

MIN_KEY_BYTES = 32
VERSION = "v1="


def read_key(repo: Path, key_file: Path) -> bytes:
    """Read the signing key. A key inside the repository is refused, because code of the PR could read it there."""
    if _path_in_repo(repo, key_file) is not None:
        raise ValueError("the key file must not be inside the repository")
    key = key_file.read_bytes().strip()
    if len(key) < MIN_KEY_BYTES:
        raise ValueError(f"the key must have at least {MIN_KEY_BYTES} bytes")
    return key


def sign(content: bytes, key: bytes) -> str:
    """Return the signature for the exact bytes of a report file."""
    return VERSION + hmac.new(key, b"agent-pr-gate report\0" + content, hashlib.sha256).hexdigest()


def signature_problem(content: bytes, signature_file: Path, key: bytes) -> Optional[str]:
    """Return why a signature does not fit the report, or None when it does."""
    try:
        found = signature_file.read_bytes().strip()
    except FileNotFoundError:
        return "signature_missing"
    return None if hmac.compare_digest(found, sign(content, key).encode("ascii")) else "signature_mismatch"
