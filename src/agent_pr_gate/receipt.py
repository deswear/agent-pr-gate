from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .git_ops import git_env, run_git
from .patterns import normalize_rel_path


def resolve_commit(repo: Path, ref: str) -> str:
    """Resolve a git ref to its full commit SHA."""
    return run_git(repo, ["rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"]).strip()


def locked_hashes_digest(locked_hashes: Optional[Mapping[str, str]]) -> Optional[str]:
    """Return a stable SHA-256 over a locked path->hash map, or None when nothing is locked."""
    if not locked_hashes:
        return None
    canonical = json.dumps(dict(locked_hashes), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def parse_locked_hashes(raw: str) -> Dict[str, str]:
    """Parse and validate the JSON written by `snapshot-hashes`."""
    data = json.loads(raw)
    if not isinstance(data, dict) or not all(isinstance(v, str) for v in data.values()):
        raise ValueError("locked hashes JSON must be an object mapping file paths to SHA-256 strings")
    return data


def _path_in_repo(repo: Path, lock_file: Path) -> Optional[str]:
    """Return lock_file relative to the git top level, or None when it lives outside the repository.

    The file itself is never resolved, so a PR cannot swap it for a symlink to escape this check.
    """
    prefix = run_git(repo, ["rev-parse", "--show-prefix"]).strip()
    abs_file = os.path.abspath(lock_file)
    real_parent = os.path.join(os.path.realpath(os.path.dirname(abs_file)), os.path.basename(abs_file))
    for root, target in ((os.path.abspath(repo), abs_file), (os.path.realpath(repo), real_parent)):
        try:
            rel = os.path.relpath(target, root)
        except ValueError:  # different drive on Windows
            continue
        rel = normalize_rel_path(os.path.normpath(os.path.join(prefix, rel)))
        if rel != ".." and not rel.startswith("../"):
            return rel
    return None


def _git_succeeds(repo: Path, *args: str) -> bool:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, env=git_env()).returncode == 0


def load_trusted_locked_hashes(
    repo: Path, lock_file: Path | str, base_sha: str, head_sha: str
) -> Tuple[Optional[Dict[str, str]], str, Optional[str]]:
    """Load locked hashes from a place the PR cannot edit.

    Returns (hashes, source, path_in_repo). `source` is `base_commit`, `external_file`, or
    `untrusted` (hashes is None) when the file is tracked in the PR but missing from the base commit.
    """
    path = Path(lock_file)
    rel = _path_in_repo(repo, path)
    if rel is not None:
        if _git_succeeds(repo, "cat-file", "-e", f"{base_sha}:{rel}"):
            return parse_locked_hashes(run_git(repo, ["show", f"{base_sha}:{rel}"])), "base_commit", rel
        if _git_succeeds(repo, "cat-file", "-e", f"{head_sha}:{rel}") or _git_succeeds(
            repo, "ls-files", "--error-unmatch", "--", f":(top,literal){rel}"
        ):
            return None, "untrusted", rel
    return parse_locked_hashes(path.read_text(encoding="utf-8")), "external_file", rel


def verify_report(
    report: Mapping[str, Any],
    base_sha: str,
    head_sha: str,
    expected_locked_digest: Optional[str] = None,
    check_locked_digest: bool = False,
) -> List[str]:
    """Return the reasons a saved report is not valid evidence for this base and head (empty when it is)."""
    problems: List[str] = []
    if report.get("approved") is not True:
        problems.append("report_not_approved")
    checks = report.get("checks")
    receipt = checks.get("receipt") if isinstance(checks, dict) else None
    if not isinstance(receipt, dict):
        return problems + ["receipt_missing"]
    if receipt.get("base_sha") != base_sha:
        problems.append("base_sha_mismatch")
    if receipt.get("head_sha") != head_sha:
        problems.append("head_sha_mismatch")
    if check_locked_digest and receipt.get("locked_hashes_sha256") != expected_locked_digest:
        problems.append("locked_hashes_mismatch")
    return problems
