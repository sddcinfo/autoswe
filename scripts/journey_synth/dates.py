"""Human-readable date formatting for the journey site.

Every timestamp the site shows is pre-formatted HERE, in Python, so the
front-end never has to touch an epoch second or a raw ISO string. The data
contract carries both an ``*Iso`` (machine, for <time datetime> + sorting) and
a ``*Display`` (what a person reads): "Jun 9, 2026, 2:30 PM UTC".

All display strings are rendered in UTC with an explicit "UTC" suffix so a
published, machine-agnostic site is unambiguous without leaking a local zone.
"""
from __future__ import annotations

from datetime import datetime, timezone


def _fmt(dt: datetime, *, date_only: bool = False) -> str:
    dt = dt.astimezone(timezone.utc)
    # %-d / %-I (no zero pad) are POSIX; fall back manually for portability.
    day = dt.day
    if date_only:
        return f"{dt:%b} {day}, {dt:%Y}"
    hour12 = dt.hour % 12 or 12
    return f"{dt:%b} {day}, {dt:%Y}, {hour12}:{dt:%M} {dt:%p} UTC"


def _parse(iso: str | None) -> datetime | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def human(iso: str | None) -> str:
    """ISO timestamp -> "Jun 9, 2026, 2:30 PM UTC" (empty string if unparseable)."""
    dt = _parse(iso)
    return _fmt(dt) if dt else ""


def human_date(iso: str | None) -> str:
    """ISO timestamp -> "Jun 9, 2026" (date only)."""
    dt = _parse(iso)
    return _fmt(dt, date_only=True) if dt else ""


def human_from_unix(ts: float | int | None) -> str:
    """Unix epoch seconds -> human datetime string."""
    if ts is None:
        return ""
    try:
        return _fmt(datetime.fromtimestamp(float(ts), tz=timezone.utc))
    except (ValueError, OSError, TypeError):
        return ""


def iso_from_unix(ts: float | int | None) -> str:
    """Unix epoch seconds -> ISO-8601 (machine field), empty if invalid."""
    if ts is None:
        return ""
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat(timespec="seconds")
    except (ValueError, OSError, TypeError):
        return ""


def human_duration(seconds: float | int | None) -> str:
    """Seconds -> "1h 12m" / "3m 40s" / "45s" (human, never a raw float)."""
    if seconds is None:
        return ""
    try:
        s = int(float(seconds))
    except (ValueError, TypeError):
        return ""
    if s < 0:
        return ""
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {sec}s"
    return f"{sec}s"
