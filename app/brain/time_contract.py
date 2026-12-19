"""Shared strict UTC timestamp validation."""

import re
from datetime import datetime

from app.brain.errors import ContractError

UTC_TIME_PATTERN = re.compile(
    r"\A\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z\Z"
)


def check_utc_time(value: object, *, record: str, field: str) -> str:
    """Require YYYY-MM-DDTHH:MM:SS.mmmZ and a real UTC date and time."""
    if not isinstance(value, str):
        raise ContractError(
            record, field,
            f"must be text, got {type(value).__name__} {value!r}.",
        )
    if not UTC_TIME_PATTERN.match(value):
        raise ContractError(
            record, field,
            f"must be UTC in the form YYYY-MM-DDTHH:MM:SS.mmmZ, got {value!r}.",
        )
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ")
    except ValueError:
        raise ContractError(
            record, field, f"is not a real date and time: {value!r}."
        ) from None
    return value
