"""Find changes that take credentials and send them away or print them. Only clear cases: normal use of a secret is not listed.

This reads text, so hidden code gets past it. What really protects a secret is that a PR never gets it.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .git_ops import run_git

DOC_SUFFIXES = (".md", ".rst", ".txt", ".adoc")
CI_FILES = re.compile(r"^(?:\.github/|\.gitlab/|\.gitlab-ci\.ya?ml$|\.circleci/)")
CI_SECRET = r"(?:\$\{\{[^}]*\bsecrets\.\w+[^}]*\}\}|\$\{?[A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|KEY)\b\}?)"
ENV_DUMP = r"(?:\bprintenv\b|(?:^|[\s;&(`:-])env\b)\s*\|"
ENCODE = r"(?:base64\b(?!\s+(?:-d|-D|--decode))|\brev\b|\bxxd\b|\bod\b)"
SEND = r"\b(?:curl|wget|nc|ncat|Invoke-WebRequest|Invoke-RestMethod)\b"
# One line is enough.
LINE_RULES = (  # pattern, what it does, only in CI files
    (re.compile(r"toJSON\(\s*secrets\s*\)", re.IGNORECASE), "takes all secrets of the repository at once", True),
    (re.compile(CI_SECRET + r"[^|]*\|\s*" + ENCODE), "changes the form of a secret, which hides it from the masking of the log", True),
    (re.compile(ENV_DUMP + r".*(?:" + SEND + "|" + ENCODE + ")"), "sends or encodes all environment variables", False),
)
# "[.]" so that this file does not match itself.
CREDENTIAL_FILE = (
    r"(?:[.]aws/credentials|[.]git-credentials|[.]netrc\b|[.]pypirc\b|[.]docker/config\.json|gh/hosts\.yml"
    r"|\bid_(?:rsa|dsa|ecdsa|ed25519)\b(?!\.pub)|/proc/[^/\s]+/environ|169\.254\.169\.254)"
)
WHOLE_ENVIRONMENT = (
    r"(?:(?:dumps|str|repr)\(\s*(?:dict\(\s*)?(?:os\.)?environ\s*\)|(?:json|data|params)\s*=\s*(?:dict\(\s*)?(?:os\.)?environ\b(?!\s*[\[.])"
    r"|JSON\.stringify\(\s*process\.env\s*\))"
)
TAKES = re.compile(f"{CREDENTIAL_FILE}|{WHOLE_ENVIRONMENT}")
SENDS = re.compile(
    r"\b(?:requests|httpx|session|client|axios)\.(?:post|put|request)\(|\burlopen\(|\bfetch\(|\.sendall\(|\bsendBeacon\(|" + SEND
)
SECRET_NAME = re.compile(rb"\bsecrets\.(\w+)")


def find_secret_access(path: str, added: Sequence[str]) -> List[Dict[str, str]]:
    """Check the lines that one commit adds to one file."""
    if path.lower().endswith(DOC_SUFFIXES):
        return []
    found = [
        {"path": path, "why": why}
        for line in added
        for pattern, why, only_ci in LINE_RULES
        if (not only_ci or CI_FILES.match(path)) and pattern.search(line)
    ]
    if any(TAKES.search(line) for line in added) and any(SENDS.search(line) for line in added):
        found.append({"path": path, "why": "reads credentials and sends data in the same file"})
    return found


def _added_lines(diff: str) -> Dict[str, List[str]]:
    files: Dict[str, List[str]] = {}
    path: Optional[str] = None
    in_hunk = False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            path, in_hunk = None, False
        elif line.startswith("@@"):
            in_hunk = True
        elif not in_hunk and line.startswith("+++ "):
            path = line[4:].strip().strip('"')[2:]
        elif in_hunk and path and line.startswith("+"):
            files.setdefault(path, []).append(line[1:])
    return files


def scan_commits(repo: Path, base_sha: str, head_sha: str) -> List[Dict[str, Any]]:
    """Check every commit of the PR and the result. A line that a later commit removes counts, because CI may have run it."""
    options = ["--no-color", "--no-ext-diff", "--no-renames", "--unified=0", "--src-prefix=a/", "--dst-prefix=b/"]
    log = run_git(repo, ["log", "-p", *options, "--format=%x00%H", f"{base_sha}..{head_sha}"])
    parts = [part.partition("\n") for part in log.split("\0")[1:]]
    diffs = [(commit.strip(), diff) for commit, _, diff in parts]
    # The log leaves out merge commits. Compare with the common commit, so that later work on the base is not counted.
    start = run_git(repo, ["merge-base", base_sha, head_sha]).strip()
    diffs.append((head_sha, run_git(repo, ["diff", *options, start, head_sha])))
    found: List[Dict[str, Any]] = []
    for commit, diff in diffs:
        for path, added in _added_lines(diff).items():
            for item in find_secret_access(path, added):
                if not any((known["path"], known["why"]) == (item["path"], item["why"]) for known in found):
                    found.append({**item, "commit": commit})
    return found


def new_secret_names(old: Optional[bytes], new: Optional[bytes]) -> List[str]:
    """Return the secrets that a CI file names now and did not name before."""
    names = set(SECRET_NAME.findall(new or b"")) - set(SECRET_NAME.findall(old or b"")) - {b"GITHUB_TOKEN"}
    return sorted(name.decode() for name in names)
