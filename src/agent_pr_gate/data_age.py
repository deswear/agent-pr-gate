"""Refuse a result that was computed from old data. Only used when the caller passes the time stamps of its data."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional

MAX_DATA_AGE_S = 3600.0
MAX_CLOCK_SKEW_S = 300.0


def _parse(value: Any) -> Optional[datetime]:
    """Read ISO 8601 text or a Unix time in seconds or milliseconds. A time without a zone counts as UTC."""
    if isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value / 1000.0 if value > 1e12 else value, tz=timezone.utc)
        if isinstance(value, str):
            text = value.strip()
            parsed = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except (OSError, OverflowError, ValueError):
        pass
    return None


def check_data_stamps(stamps: Mapping[str, Any], max_age_s: float = MAX_DATA_AGE_S, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Name the stamps that are too old, in the future or unreadable. No stamps at all is not fresh either."""
    current = now or datetime.now(timezone.utc)
    stale: List[str] = []
    invalid: List[str] = []
    for name, value in stamps.items():
        parsed = _parse(value)
        age = (current - parsed).total_seconds() if parsed else None
        if age is None or age < -MAX_CLOCK_SKEW_S:
            invalid.append(str(name))
        elif age > max_age_s:
            stale.append(str(name))
    return {"fresh": bool(stamps) and not stale and not invalid, "max_age_s": max_age_s, "checked": len(stamps), "stale": stale, "invalid": invalid}
