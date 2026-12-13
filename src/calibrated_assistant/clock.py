"""Today's date for every model request.

The model's own sense of "now" is its training cutoff. Without the real date it calls 2025 "the future" and
reasons about "this year" wrongly. Every system prompt therefore starts with one line that states today's date in
the owner's time zone (OTHMAN_TZ, default Asia/Jerusalem), computed fresh at call time.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_TZ = "Asia/Jerusalem"
MARKER = "TODAY'S DATE:"


def zone(name: str | None = None) -> tuple[tzinfo, str]:
    """The owner's time zone and its name. An unknown name falls back to UTC (never crashes a request)."""
    name = name or os.environ.get("OTHMAN_TZ") or DEFAULT_TZ
    try:
        return ZoneInfo(name), name
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc, "UTC"


def today(now: datetime | None = None, tz: str | None = None) -> datetime:
    """Now in the owner's time zone. A naive `now` is read as UTC."""
    z, _ = zone(tz)
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(z)


def date_line(now: datetime | None = None, tz: str | None = None) -> str:
    _, name = zone(tz)
    d = today(now, tz)
    return (f"{MARKER} {d:%A} {d.day} {d:%B %Y} ({d:%Y-%m-%d}, {name}). This is the real current date: use it for "
            "anything about today, this year, ages, deadlines or how long ago something happened.")


def with_date(system: str, now: datetime | None = None, tz: str | None = None) -> str:
    """The system prompt with today's date line in front (added once, never twice)."""
    system = system or ""
    if system.startswith(MARKER):
        return system
    return date_line(now, tz) + "\n\n" + system
