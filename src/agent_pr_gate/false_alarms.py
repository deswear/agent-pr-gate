"""Count how often a rejection was wrong, for each reason. A person judges, the gate only counts.

The log is a JSON Lines file of the caller, kept where agents cannot write. Lines are only added, never changed.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping


def _read(path: Path) -> List[Dict[str, Any]]:
    """Read the log. A missing log is empty, a broken line is an error."""
    if not path.exists():
        return []
    events = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        try:
            event = json.loads(line)
            known = event["kind"] == "rejected" and isinstance(event["reasons"], list) or event["kind"] == "judged" and isinstance(event["false_alarm"], bool)
            if not known or not isinstance(event["item"], str):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise ValueError(f"line {number} of the log is not a known event") from None
        events.append(event)
    return events


def _append(path: Path, event: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    event = {**event, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, ensure_ascii=False) + "\n")


def record_rejection(path: Path, report: Mapping[str, Any], item: str) -> bool:
    """Log a report that was not approved. Returns False for an approved report and for one that is already in the log."""
    reasons = [*(report.get("reasons") or []), *(report.get("review_reasons") or [])]
    if report.get("approved") is True or not reasons:
        return False
    checks = report.get("checks") or {}
    head = (checks.get("receipt") or {}).get("head_sha")
    event = {"kind": "rejected", "item": item, "head_sha": head, "reasons": reasons, "diff_lines": checks.get("total_diff_lines")}
    if any(all(old.get(key) == event[key] for key in ("kind", "item", "head_sha", "reasons")) for old in _read(path)):
        return False
    _append(path, event)
    return True


def set_verdict(path: Path, item: str, false_alarm: bool) -> None:
    """Log what a person decided about the rejections of one item. A later verdict replaces an earlier one."""
    if not any(event["kind"] == "rejected" and event["item"] == item for event in _read(path)):
        raise ValueError(f"the log has no rejection of {item}")
    _append(path, {"kind": "judged", "item": item, "false_alarm": false_alarm})


def summarize(path: Path) -> Dict[str, Any]:
    """Count rejected items and false alarms, in total and for each reason. The rate only covers judged items."""
    events = _read(path)
    verdicts = {event["item"]: event["false_alarm"] for event in events if event["kind"] == "judged"}
    reasons: Dict[str, set] = {}
    for event in events:
        if event["kind"] == "rejected":
            reasons.setdefault(event["item"], set()).update(event["reasons"])

    def count(items: List[str]) -> Dict[str, int]:
        judged = [verdicts[item] for item in items if item in verdicts]
        return {"rejections": len(items), "judged": len(judged), "false_alarms": sum(judged)}

    total = count(list(reasons))
    names = sorted({reason for found in reasons.values() for reason in found})
    return {
        **total,
        "false_alarm_rate": round(total["false_alarms"] / total["judged"], 4) if total["judged"] else None,
        "per_reason": {name: count([item for item, found in reasons.items() if name in found]) for name in names},
    }
