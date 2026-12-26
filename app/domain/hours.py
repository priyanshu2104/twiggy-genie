"""Opening hours, evaluated in India Standard Time."""

from __future__ import annotations

import re
from datetime import datetime, time
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
_HOURS_RE = re.compile(r"^\s*(\d{2}):(\d{2})\s*-\s*(\d{2}):(\d{2})\s*$")


def parse_hours(spec: str) -> tuple[time, time]:
    """Parse ``"10:00-23:00"`` or an overnight window like ``"18:00-02:00"``."""
    m = _HOURS_RE.match(spec)
    if not m:
        raise ValueError(f"Bad open_hours {spec!r}")
    try:
        start = time(int(m[1]), int(m[2]))
        end = time(int(m[3]), int(m[4]))
    except ValueError as exc:
        raise ValueError(f"Bad open_hours {spec!r}") from exc
    if start == end:
        raise ValueError(f"Zero-length open_hours {spec!r}")
    return start, end


def within_hours(open_time: time, close_time: time, at: datetime) -> bool:
    """True if ``at`` (any timezone-aware datetime) falls inside the window, in IST.

    The window is half-open: a restaurant closing at 23:00 is closed at 23:00:00.
    """
    if at.tzinfo is None:
        raise ValueError("datetime must be timezone-aware")
    t = at.astimezone(IST).time()
    if open_time < close_time:
        return open_time <= t < close_time
    return t >= open_time or t < close_time   # overnight window


def is_open_now(listed_open: bool, open_time: time, close_time: time, at: datetime) -> bool:
    """A restaurant takes orders only if the dataset lists it open AND it is within hours in IST."""
    return listed_open and within_hours(open_time, close_time, at)
