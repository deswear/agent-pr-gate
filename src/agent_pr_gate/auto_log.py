"""Keep automatic changes of an expected result reversible after the merge.

The log is one JSON file that the merging system writes. A merged change blocks new changes to the same files for a
while, so it can still be reverted alone. Repeated reverts close the automatic path until a person opens it again.
"""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .git_ops import git_env, run_command

COOLDOWN_HOURS = 48.0
MAX_REVERTS = 2
REVERT_WINDOW_HOURS = 168.0
KINDS = ("merged", "reverted", "reopened")


def _time(text: str) -> datetime:
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError(f"the log has a time without a time zone: {text}")
    return parsed


def create_log(path: Path) -> None:
    """Create an empty log. An existing one is never replaced, because that would open a closed switch."""
    with open(path, "x", encoding="utf-8") as handle:
        handle.write("[]\n")


def read_log(path: Path) -> List[Dict[str, Any]]:
    """Read and check the log. A missing or broken log is an error, never an empty log."""
    events = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(events, list):
        raise ValueError("the log must be a JSON list")
    for event in events:
        if not isinstance(event, dict) or event.get("kind") not in KINDS:
            raise ValueError("the log has an unknown event")
        _time(str(event.get("at")))
        if event["kind"] != "reopened" and not isinstance(event.get("commit"), str):
            raise ValueError("the log has an event without a commit")
        if event["kind"] == "merged" and not isinstance(event.get("files"), list):
            raise ValueError("the log has a merge without files")
    return events


def _append(path: Path, event: Dict[str, Any], now: Optional[datetime]) -> None:
    events = [*read_log(path), {**event, "at": (now or datetime.now(timezone.utc)).isoformat()}]
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(events, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def record_merge(path: Path, report: Mapping[str, Any], commit: str, now: Optional[datetime] = None) -> bool:
    """Log the merge of an approved report. Returns False when it is not an automatic change of an expected result."""
    if report.get("approved") is not True:
        raise ValueError("the report is not approved")
    mark = (report.get("checks") or {}).get("automatic_change")
    if not mark:
        return False
    if any(event.get("commit") == commit for event in read_log(path)):
        raise ValueError("this commit is already in the log")
    _append(path, {"kind": "merged", "commit": commit, "files": mark["files"]}, now)
    return True


def record_revert(path: Path, commit: str, now: Optional[datetime] = None) -> None:
    """Log that a merged automatic change was reverted. `commit` is the merged commit, not the revert."""
    events = read_log(path)
    if not any(event["kind"] == "merged" and event["commit"] == commit for event in events):
        raise ValueError("this commit is not in the log as an automatic change")
    if any(event["kind"] == "reverted" and event["commit"] == commit for event in events):
        raise ValueError("this commit is already logged as reverted")
    _append(path, {"kind": "reverted", "commit": commit}, now)


def reopen(path: Path, now: Optional[datetime] = None) -> None:
    """Open the automatic path again. Only a person should call this."""
    _append(path, {"kind": "reopened"}, now)


def _switch_closed(events: Sequence[Mapping[str, Any]], max_reverts: int, window_hours: float) -> bool:
    closed, times = False, []  # type: ignore[var-annotated]
    for event in events:  # the order in the log counts, not the clock
        if event["kind"] == "reopened":
            closed, times = False, []
        elif event["kind"] == "reverted":
            times.append(_time(event["at"]))
            last = times[-max_reverts:]
            if len(last) == max_reverts and max(last) - min(last) <= timedelta(hours=window_hours):
                closed = True  # it stays closed, however much time passes
    return closed


def may_merge(
    events: Sequence[Mapping[str, Any]],
    report: Mapping[str, Any],
    cooldown_hours: float = COOLDOWN_HOURS,
    max_reverts: int = MAX_REVERTS,
    window_hours: float = REVERT_WINDOW_HOURS,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Tell whether an approved PR may be merged now. `action` is `merge`, `wait` or `stop`."""
    if max_reverts < 1 or cooldown_hours < 0 or window_hours <= 0:
        raise ValueError("the limits must be positive")
    if report.get("approved") is not True:
        return {"action": "stop", "why": "the report is not approved"}
    checks = report.get("checks") or {}
    mark = checks.get("automatic_change")
    if mark and _switch_closed(events, max_reverts, window_hours):
        return {"action": "stop", "why": "too many automatic changes were reverted; a person has to reopen this path"}
    touched = {*(checks.get("changed_files") or []), *(mark["files"] if mark else [])}
    reverted = {event["commit"] for event in events if event["kind"] == "reverted"}
    current = now or datetime.now(timezone.utc)
    waits = []
    for event in events:
        if event["kind"] != "merged" or event["commit"] in reverted:
            continue
        until = _time(event["at"]) + timedelta(hours=cooldown_hours)
        shared = sorted(touched & set(event["files"]))
        if shared and until > current:
            waits.append((until, event["commit"], shared))
    if waits:
        until, commit, shared = max(waits)
        return {
            "action": "wait",
            "why": f"{', '.join(shared)} changed automatically in {commit}, which must stay easy to revert",
            "until": until.isoformat(),
        }
    return {"action": "merge", "why": "no automatic change of the same files is waiting"}


def revert_check(
    checkout_dir: Path, commit: str, tip: str, test_cmd: Sequence[str] | str, env: Dict[str, str], timeout_s: int
) -> Dict[str, Any]:
    """Revert `commit` on top of `tip` in a copy and run the tests there."""

    def git(*args: str) -> subprocess.CompletedProcess:
        identity = ["-c", "user.name=agent-pr-gate", "-c", "user.email=agent-pr-gate@localhost", "-c", "commit.gpgsign=false"]
        return subprocess.run(
            ["git", "-C", str(checkout_dir), *identity, *args],
            capture_output=True,
            env=git_env(),
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    if git("merge-base", "--is-ancestor", commit, tip).returncode != 0:
        return {"ok": False, "problem": "the commit is not part of this branch"}
    if git("checkout", "--force", "--quiet", "--detach", tip).returncode != 0:
        return {"ok": False, "problem": "the branch cannot be checked out"}
    parents = git("rev-list", "--parents", "-n", "1", commit).stdout.split()
    done = git("revert", "--no-edit", *(["-m", "1"] if len(parents) > 2 else []), commit)
    if done.returncode != 0:
        return {"ok": False, "problem": "later changes block a clean revert", "output": (done.stdout + done.stderr)[-500:]}
    git("clean", "-fdq")
    try:
        rc, out = run_command(test_cmd, checkout_dir, env, timeout_s=timeout_s)
    except subprocess.TimeoutExpired:
        return {"ok": False, "problem": "the tests ran out of time after the revert"}
    if rc != 0:
        return {"ok": False, "problem": "the tests fail after the revert", "output": out[-500:]}
    return {"ok": True, "problem": None}
