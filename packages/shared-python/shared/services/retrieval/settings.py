from __future__ import annotations

from shared.services.chunks.asset_descriptor import PAGE_MEDIA_KINDS

INTERNAL_RECALL_K_MULTIPLIER = 2
DEFAULT_TOP_K = 10

# Agent-visible tool-observation text budget (characters). Used by
# agent tool-loop harness caps (``ToolBudget.max_chars``).
EVIDENCE_TEXT_CHAR_BUDGET = 15_000

# Maximum character budget for a single classic-retrieval large-table excerpt
# (rendered HTML plus coverage note) so callers with tighter per-part evidence
# budgets (e.g. 8,000 characters) receive complete, query-relevant rows.
CLASSIC_TABLE_EVIDENCE_CHAR_BUDGET = 7_000

# Explore-phase table policy (user-specified). A table is large when either
# axis meets this size; the same number caps query_table SELECT rows.
LARGE_TABLE_AXIS = 50
QUERY_TABLE_NAME = "t"

VALID_CHUNK_TYPES: set[str] = {"text", "image", "table", "page"}
ASSET_CHUNK_TYPES: set[str] = {"image", "table"}
# Chunks parked at the document Root and placed by the body chunk that embeds
# them. Video/audio are not chunk_types filter values.
HOSTED_ASSET_CHUNK_TYPES: frozenset[str] = frozenset(ASSET_CHUNK_TYPES | PAGE_MEDIA_KINDS)


def normalize_chunk_type(raw: object) -> str:
    return str(raw or '').strip().split('\n', 1)[0].lower()


def normalize_chunk_types(chunk_types: list[str] | set[str] | None) -> set[str] | None:
    """Normalize user-provided chunk_types to a validated set.

    Returns None when all types are allowed (input is None or contains all valid types).
    """
    if chunk_types is None:
        return None
    normalized = {t.strip().lower() for t in chunk_types} & VALID_CHUNK_TYPES
    if not normalized or normalized == VALID_CHUNK_TYPES:
        return None
    return normalized


def resolve_disabled_asset_types(chunk_types: set[str] | None) -> set[str]:
    """Derive which asset types should be disabled from the user's allowed chunk_types.

    Returns the set of asset types (image/table) that the user did NOT include.
    """
    if chunk_types is None:
        return set()
    return ASSET_CHUNK_TYPES - chunk_types
