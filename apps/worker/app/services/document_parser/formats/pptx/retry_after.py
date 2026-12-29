"""Retry-After parsing for iLoveAPI conversion requests."""

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from math import ceil


def retry_after_seconds(value: str | None, *, now: datetime | None = None) -> int:
    """Parse delay-seconds or an HTTP date, falling back to 60 seconds."""
    if not value:
        return 60
    try:
        return int(value)
    except ValueError:
        pass
    try:
        retry_at = parsedate_to_datetime(value)
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        current = now if now is not None else datetime.now(timezone.utc)
        return max(1, ceil((retry_at - current).total_seconds()))
    except (TypeError, ValueError, OverflowError):
        return 60
