"""Progress of one bounded maintenance pass over due rows."""

from dataclasses import dataclass


@dataclass(frozen=True)
class CleanupBatch:
    """How many due rows one pass claimed, and how many of those it finished.

    A sweep keeps calling a pass while it still claims rows; claimed rows move
    their next due time forward, so a pass never claims the same row twice.
    ``cleanedNamespaceIds`` names the namespace indexes that lost records, because
    a cleanup may have emptied them.
    """

    claimed: int
    succeeded: int
    cleanedNamespaceIds: frozenset[str] = frozenset()

    def __add__(self, other: "CleanupBatch") -> "CleanupBatch":
        return CleanupBatch(claimed=self.claimed + other.claimed, succeeded=self.succeeded + other.succeeded,
            cleanedNamespaceIds=self.cleanedNamespaceIds | other.cleanedNamespaceIds)
