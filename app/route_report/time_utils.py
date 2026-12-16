"""Strict UTC timestamp helpers for persisted and API time values."""
from __future__ import annotations

import re
from datetime import datetime, timezone

UTC_MILLIS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")


def format_utc_millis(value: datetime) -> str:
    """Format an aware datetime as UTC with exactly three millisecond digits."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("A timezone-aware datetime is required; local time is not assumed.")
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_utc_millis(value: str) -> datetime:
    """Parse only the agreed UTC representation; reject offsets and naive values."""
    if not isinstance(value, str) or not UTC_MILLIS_RE.fullmatch(value):
        raise ValueError("Timestamp must use YYYY-MM-DDTHH:MM:SS.mmmZ format.")
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise ValueError("Timestamp is not a valid UTC date and time.") from exc


def validate_utc_millis(value: str | None) -> str | None:
    if value is not None:
        parse_utc_millis(value)
    return value
