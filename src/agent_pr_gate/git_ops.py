from __future__ import annotations

import os
import re
import shlex
import shutil
import stat
import subprocess
import unicodedata
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from .patterns import is_protected_path, is_test_path, normalize_rel_path

# Variables that tell git which repository, index or object store to use. A git hook sets some of them, and they win
# over `git -C`. Without this, a step meant for the temporary copy can act on the caller's repository.
GIT_REPO_ENV = frozenset(
    {
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_DIR",
        "GIT_GRAFT_FILE",
        "GIT_IMPLICIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_NAMESPACE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_PREFIX",
        "GIT_REPLACE_REF_BASE",
        "GIT_SHALLOW_FILE",
        "GIT_WORK_TREE",
    }
)


def git_env() -> Dict[str, str]:
    """Return a copy of os.environ in which git finds the repository from the folder it is given."""
    return {k: v for k, v in os.environ.items() if k.upper() not in GIT_REPO_ENV}


def force_rmtree(path: Path) -> None:
    """Windows-safe recursive directory removal handling read-only git pack/index files."""
    if not path.exists():
        return

    def _on_error(func: Any, p: str, _exc_info: Any) -> None:
        os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
        func(p)

    try:
        shutil.rmtree(path, onexc=_on_error)  # Python 3.12+
    except TypeError:
        shutil.rmtree(path, onerror=_on_error)


def run_git(repo_path: Path, args: Sequence[str]) -> str:
    """Run a git command inside repo_path and return stdout.

    Git writes a path such as `dağıtım.yml` as `"da\\304\\237..."` by default, which then matches no path rule.
    """
    proc = subprocess.run(
        ["git", "-c", "core.quotePath=false", "-C", str(repo_path), *args],
        capture_output=True,
        env=git_env(),
        check=True,
    )
    return proc.stdout.decode("utf-8", errors="replace")  # text mode would turn a carriage return into a new line


def has_unsafe_name(path: str) -> bool:
    """Return True for a name that the path rules could read differently from git, such as one with a line break in it."""
    return path != normalize_rel_path(path) or any(unicodedata.category(ch) in ("Cc", "Zl", "Zp") or ch == "\ufffd" for ch in path)


def split_diff(diff: str) -> Iterator[Tuple[str, str]]:
    """Yield (new path, line) for each line in the hunks of a diff, and for each "@@" line. The path is "" for a deleted file.

    Changed text can look like a header, for example an added line "++ b/notes.md", so a header counts only outside a hunk.
    """
    path, in_hunk = "", False
    for line in diff.split("\n"):
        line = line.removesuffix("\r")
        if line.startswith("diff --git "):
            path, in_hunk = "", False
        elif line.startswith("@@"):
            yield path, line
        elif in_hunk:
            for part in line[1:].split("\r"):  # Python and JavaScript start a new line here too
                yield path, line[:1] + part
        elif line.startswith("+++ "):
            target = line[4:].removesuffix("\t")
            if target.startswith('"'):  # git quotes a name that has a quote in it
                target = target[1:-1].replace('\\"', '"')
            path, in_hunk = "" if target == "/dev/null" else target.removeprefix("b/"), True


def read_blob(repo_path: Path, commit: str, rel: str) -> Optional[bytes]:
    """Return a file's raw bytes at a commit, or None when it does not exist there."""
    proc = subprocess.run(["git", "-C", str(repo_path), "cat-file", "blob", f"{commit}:{rel}"], capture_output=True, env=git_env())
    return proc.stdout if proc.returncode == 0 else None


def parse_name_status(raw: str) -> List[Tuple[str, str, Optional[str]]]:
    """Parse `git diff --name-status -z` output into (status, path_a, path_b) tuples."""
    items: List[Tuple[str, str, Optional[str]]] = []
    fields = iter(raw.split("\0"))
    for status in fields:
        if status:
            path_a = next(fields)
            path_b = next(fields) if status.startswith(("R", "C")) else None
            items.append((status, path_a, path_b))
    return items


def count_diff_lines(raw_numstat: str) -> int:
    """Sum added and deleted lines from `git diff --numstat` output."""
    total = 0
    for line in raw_numstat.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        for col in (parts[0], parts[1]):
            if col.isdigit():
                total += int(col)
    return total


def extract_changed_source_lines(
    repo: Path,
    base_ref: str,
    head_ref: str,
    extra_protected_paths: Sequence[str] = (),
) -> Dict[str, List[int]]:
    """Map changed non-test, non-protected source files to their added/modified 1-based line numbers."""
    raw = run_git(repo, ["diff", "--unified=0", "--no-color", base_ref, head_ref])
    changed_by_file: Dict[str, List[int]] = {}
    hunk_re = re.compile(r"^@@\s+-\d+(?:,\d+)?\s+\+(\d+)(?:,(\d+))?\s+@@")
    for path, line in split_diff(raw):
        m = hunk_re.match(line)
        if not m or not path or is_test_path(path) or is_protected_path(path, extra_protected_paths=extra_protected_paths):
            continue
        start = int(m.group(1))
        count = int(m.group(2)) if m.group(2) is not None else 1
        if count > 0:
            changed_by_file.setdefault(path, []).extend(range(start, start + count))
    return changed_by_file


def _ensure_commit_present(repo: Path, checkout_dir: Path, sha: str) -> None:
    """Ensure commit `sha` exists in `checkout_dir`, fetching from local `repo` if needed."""
    probe = subprocess.run(
        ["git", "-C", str(checkout_dir), "cat-file", "-e", f"{sha}^{{commit}}"],
        capture_output=True,
        env=git_env(),
        text=True,
    )
    if probe.returncode == 0:
        return
    subprocess.run(
        ["git", "-C", str(checkout_dir), "fetch", "--quiet", "--no-tags", str(repo), sha],
        check=True,
        capture_output=True,
        env=git_env(),
        text=True,
    )


def clone_isolated_repo(repo: Path, checkout_dir: Path, base_sha: str, head_sha: str) -> None:
    """Create an isolated temporary clone of `repo` with both `base_sha` and `head_sha` available."""
    subprocess.run(
        ["git", "clone", "--quiet", "--no-hardlinks", str(repo), str(checkout_dir)],
        check=True,
        capture_output=True,
        env=git_env(),
        text=True,
    )
    orig_remote = subprocess.run(
        ["git", "-C", str(repo), "remote", "get-url", "origin"],
        capture_output=True,
        env=git_env(),
        text=True,
    )
    if orig_remote.returncode == 0 and orig_remote.stdout.strip():
        subprocess.run(
            ["git", "-C", str(checkout_dir), "remote", "set-url", "origin", orig_remote.stdout.strip()],
            capture_output=True,
            env=git_env(),
            text=True,
        )
    _ensure_commit_present(repo, checkout_dir, base_sha)
    _ensure_commit_present(repo, checkout_dir, head_sha)


def checkout_clean(checkout_dir: Path, sha: str, remove_ignored: bool = False) -> None:
    """Force checkout `sha` and remove untracked files/directories inside `checkout_dir`.

    `remove_ignored` also removes files that git ignores. Leave it off after the build command, whose output is
    usually ignored and still needed.
    """
    subprocess.run(
        ["git", "-C", str(checkout_dir), "checkout", "--force", "--quiet", sha],
        check=True,
        capture_output=True,
        env=git_env(),
        text=True,
    )
    subprocess.run(
        ["git", "-C", str(checkout_dir), "clean", "-ffdxq" if remove_ignored else "-fdq"],
        check=True,
        capture_output=True,
        env=git_env(),
        text=True,
    )


def split_command(cmd: Sequence[str] | str) -> List[str]:
    """Split a command string or sequence into argv tokens in a cross-platform way."""
    if not isinstance(cmd, str):
        return list(cmd)
    if os.name == "nt":
        tokens = shlex.split(cmd, posix=False)
        cleaned: List[str] = []
        for tok in tokens:
            if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
                cleaned.append(tok[1:-1])
            else:
                cleaned.append(tok)
        return cleaned
    return shlex.split(cmd, posix=True)


KEPT_OUTPUT = 4000


def run_command(
    cmd: Sequence[str] | str,
    cwd: Path,
    env: Dict[str, str],
    timeout_s: int = 120,
    keep: int = KEPT_OUTPUT,
) -> Tuple[int, str]:
    """Execute a command inside `cwd` with `env` and return (returncode, the last `keep` characters of its output)."""
    cmd_args = split_command(cmd)
    proc = subprocess.run(
        cmd_args,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=max(10, int(timeout_s)),
    )
    output = (proc.stdout or "") + "\n" + (proc.stderr or "")
    return proc.returncode, output[-keep:]
