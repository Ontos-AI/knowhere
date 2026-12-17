from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

# Publication scope of a whole-document republish: the coarse structure stage.
ALL_SCOPES_ID = "*"
# Publication scope of a whole-file track's single final parse.
WHOLE_DOCUMENT_SCOPE_ID = "whole-document"


@dataclass(frozen=True)
class ExistingDocumentScope:
    document_id: str
    namespace: str


@dataclass(frozen=True)
class PublishedDocumentState:
    user_id: str
    namespace: str
    document_id: str | None
    skipped_all_duplicate: bool = False
    manifest_payload: dict[str, Any] | None = None
    previous_namespace: str | None = None


@dataclass(frozen=True)
class DocumentPublicationScope:
    user_id: str
    namespace: str
    document_id: str
    job_result_id: str
    source_file_name: str | None
    row_identity_seed: UUID | None = None
    prepare_pg_tokens: bool = True
