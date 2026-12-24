"""One section a content search is narrowed to, as every search backend receives it."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class SectionTarget:
    document_id: str
    # ``None`` means the whole document.
    section_path: str | None
    # The page rows the section's titles stand for (``title_pages``). Nothing lies
    # under a page row, so these match exactly.
    page_paths: frozenset[str] = frozenset()
    # Whether everything under ``section_path`` is searched with it.
    with_descendants: bool = True


def section_targets_sql(
    targets: Sequence[SectionTarget] | None, *, document_column: str
) -> tuple[str, dict[str, Any]]:
    """Restrict rows joined to ``ds`` to ``targets``. Empty when no target names a path.

    A named path is that section, with everything under it when the target
    says so (``path = X OR path LIKE 'X / %'``), not a substring match.
    """
    if not targets or not any(target.section_path for target in targets):
        return "", {}
    parts: list[str] = []
    params: dict[str, Any] = {}
    for index, target in enumerate(targets):
        doc_key = f"_sec_doc_{index}"
        params[doc_key] = target.document_id
        if not target.section_path:
            parts.append(f"({document_column} = :{doc_key})")
            continue
        path_key = f"_sec_path_{index}"
        params[path_key] = target.section_path
        paths = f"ds.section_path = :{path_key}"
        if target.with_descendants:
            like_key = f"_sec_pathlike_{index}"
            params[like_key] = f"{target.section_path} / %"
            paths += f" OR ds.section_path LIKE :{like_key}"
        if target.page_paths:
            pages_key = f"_sec_pages_{index}"
            params[pages_key] = sorted(target.page_paths)
            paths += f" OR ds.section_path = ANY(:{pages_key})"
        parts.append(f"({document_column} = :{doc_key} AND ({paths}))")
    return f"AND ({' OR '.join(parts)})", params
