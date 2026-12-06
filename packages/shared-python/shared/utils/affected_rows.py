"""Row count of an executed UPDATE or DELETE statement."""

from __future__ import annotations

from typing import Any

from sqlalchemy.engine import CursorResult, Result


def count_affected_rows(result: Result[Any]) -> int:
    """Return how many rows an UPDATE or DELETE statement matched.

    Since SQLAlchemy 2.0.44, ``Session.execute()`` is typed to return
    ``Result`` for every statement, because some ORM bulk statements do not
    produce a ``CursorResult``. A single UPDATE or DELETE with WHERE criteria
    does, so the narrowing below holds; the check makes a statement that does
    not fail loudly instead of reading a missing attribute.
    """
    if not isinstance(result, CursorResult):
        raise TypeError(
            "Expected a CursorResult from an UPDATE or DELETE statement, "
            f"got {type(result).__name__}"
        )
    return result.rowcount
