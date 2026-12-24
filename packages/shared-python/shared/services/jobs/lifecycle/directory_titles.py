"""The chapter tree of a document located on request, kept as its section records.

The tree is found once, when the document is ingested, and its shape never
changes after that: a title gains its pages when someone asks for them. Each
title is a section record without rows of its own until its chapter is
refined; the record carries the title's pages and the Fine unit that holds
them.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, TypeGuard
from uuid import uuid4

from sqlalchemy import ColumnElement, select
from sqlalchemy.orm import Session, noload

from shared.core.config import app_config
from shared.models.database.job_result import JobResult
from shared.services.retrieval.corpus_storage import CorpusStorage
from shared.services.retrieval.publication_models import DocumentPublicationScope

DIRECTORY_TITLE_KEY = "directory_title"
# The one locate running on a revision, in its ``document_metadata``.
_LOCATE_CLAIM_KEY = "directory_locate_claim"
SECTION_PATH_SEP = " / "


@dataclass(frozen=True)
class DirectoryTitle:
    """One title of the tree."""

    # The tree's own name for the title, which a locate request is answered by.
    path: str
    # The titles from the top of the tree down to this one.
    parts: tuple[str, ...]
    title: str
    # None until the title is located; the end also waits for the title the range ends at.
    page_start: int | None
    page_end: int | None
    # The Fine unit that holds the title's own pages, once their range is settled.
    scope_id: str | None
    # Without a page and no longer searched: a locate request that names it finds nothing.
    searched_out: bool = False

    @property
    def section_path(self) -> str:
        return SECTION_PATH_SEP.join(self.parts)


def is_directory_title(section_metadata: object) -> TypeGuard[dict[str, Any]]:
    return isinstance(section_metadata, dict) and isinstance(
        section_metadata.get(DIRECTORY_TITLE_KEY), dict
    )


def is_directory_title_section(section: type[Any]) -> ColumnElement[bool]:
    """The section records that are titles of the tree; ``section`` is a storage's section model."""
    return section.section_metadata[DIRECTORY_TITLE_KEY]["path"].as_string().is_not(None)


def directory_title_pages(section_metadata: object) -> list[int]:
    """The pages a title of the tree is known to cover: its range, or its first page alone."""
    if not is_directory_title(section_metadata):
        return []
    assert isinstance(section_metadata, dict)
    title: dict[str, object] = section_metadata[DIRECTORY_TITLE_KEY]
    start, end = title.get("page_start"), title.get("page_end")
    if not isinstance(start, int):
        return []
    return list(range(start, end + 1)) if isinstance(end, int) else [start]


def directory_title_range_open(section_metadata: object) -> bool:
    """Whether a title of the tree has its first page while its range still waits for its end."""
    if not is_directory_title(section_metadata):
        return False
    assert isinstance(section_metadata, dict)
    title: dict[str, object] = section_metadata[DIRECTORY_TITLE_KEY]
    return isinstance(title.get("page_start"), int) and not isinstance(
        title.get("page_end"), int
    )


def directory_title_searched_out(section_metadata: object) -> bool:
    """Whether a title of the tree has no page and is no longer searched."""
    if not is_directory_title(section_metadata):
        return False
    assert isinstance(section_metadata, dict)
    return section_metadata[DIRECTORY_TITLE_KEY].get("searched_out") is True


def directory_title_pages_label(section_metadata: object) -> str | None:
    """How a title's pages read in a section listing; None for a section outside the tree."""
    if not is_directory_title(section_metadata):
        return None
    assert isinstance(section_metadata, dict)
    title: dict[str, object] = section_metadata[DIRECTORY_TITLE_KEY]
    start, end = title.get("page_start"), title.get("page_end")
    if not isinstance(start, int):
        return "unlocated"
    if not isinstance(end, int):
        return f"from {start}"
    return str(start) if start == end else f"{start}-{end}"


def read_directory_title_scopes(
    db: Session, *, scope: DocumentPublicationScope
) -> dict[str, str]:
    """Tree path to the Fine unit recorded for the title, for the titles that have one."""
    recorded: dict[str, str] = {}
    for record in read_directory_title_records(db, scope=scope, section_ids=None):
        scope_id: object = record.get("scope_id")
        if isinstance(scope_id, str):
            recorded[str(record["path"])] = scope_id
    return recorded


def read_directory_title_paths(
    db: Session, *, scope: DocumentPublicationScope, section_ids: Collection[str]
) -> set[str]:
    """The tree paths of the sections ``section_ids`` that are titles of the tree."""
    return {
        str(record["path"])
        for record in read_directory_title_records(db, scope=scope, section_ids=section_ids)
    }


def read_directory_title_records(
    db: Session, *, scope: DocumentPublicationScope, section_ids: Collection[str] | None
) -> list[dict[str, object]]:
    """What the tree records for its titles among ``section_ids``; for all its titles when None."""
    storage: CorpusStorage = CorpusStorage.resolve_namespace(scope.namespace)
    statement = select(storage.DocumentSection.section_metadata).where(
        storage.DocumentSection.document_id == scope.document_id,
        storage.DocumentSection.job_result_id == scope.job_result_id,
    )
    if section_ids is not None:
        statement = statement.where(storage.DocumentSection.section_id.in_(section_ids))
    return [
        section_metadata[DIRECTORY_TITLE_KEY]
        for section_metadata in db.scalars(statement)
        if is_directory_title(section_metadata)
    ]


def write_directory_titles(
    db: Session, *, scope: DocumentPublicationScope, titles: Sequence[DirectoryTitle]
) -> None:
    """Record ``titles`` on the revision's sections, creating the sections the tree adds.

    ``titles`` is in reading order, a title after the titles above it. Two
    titles with one path share a section, which records the first.
    """
    storage: CorpusStorage = CorpusStorage.resolve_namespace(scope.namespace)
    sections = {
        section.section_path: section
        for section in db.scalars(
            select(storage.DocumentSection).where(
                storage.DocumentSection.document_id == scope.document_id,
                storage.DocumentSection.job_result_id == scope.job_result_id,
            )
        )
    }
    written: set[str] = set()
    for title in titles:
        path: str = title.section_path
        if path in written:
            continue
        written.add(path)
        record: dict[str, object] = {
            "path": title.path,
            "page_start": title.page_start,
            "page_end": title.page_end,
            "scope_id": title.scope_id,
            "searched_out": title.searched_out,
        }
        section = sections.get(path)
        if section is not None:
            section.section_metadata = {
                **dict(section.section_metadata or {}),
                DIRECTORY_TITLE_KEY: record,
            }
            continue
        parent = sections.get(SECTION_PATH_SEP.join(title.parts[:-1]))
        section = storage.DocumentSection(
            section_id=f"sec_{uuid4().hex[:12]}",
            user_id=scope.user_id,
            namespace=scope.namespace,
            document_id=scope.document_id,
            job_result_id=scope.job_result_id,
            parent_section_id=parent.section_id if parent is not None else None,
            section_path=path,
            section_title=title.title,
            section_level=len(title.parts),
            section_metadata={DIRECTORY_TITLE_KEY: record},
            sort_order=len(sections),
        )
        db.add(section)
        sections[path] = section
    db.flush()


def directory_locate_running(metadata: Mapping[str, object] | None, *, now: datetime) -> bool:
    """Whether a locate holds the revision.

    A claim older than the Celery hard time limit belongs to a task that was
    killed without releasing it.
    """
    claim: object = (metadata or {}).get(_LOCATE_CLAIM_KEY)
    if not isinstance(claim, dict):
        return False
    claimed_at = datetime.fromisoformat(str(claim["claimed_at"]))
    return now - claimed_at < timedelta(seconds=app_config.TASK_TIME_LIMIT_SECONDS)


def holds_directory_locate_claim(
    metadata: Mapping[str, object] | None, *, claim_generation: str
) -> bool:
    claim: object = (metadata or {}).get(_LOCATE_CLAIM_KEY)
    return isinstance(claim, dict) and claim.get("generation") == claim_generation


def take_directory_locate_claim(db: Session, *, job_result_id: str, now: datetime) -> str | None:
    """Claim the revision's locate for the caller; None while another locate holds it."""
    job_result = _lock_revision(db, job_result_id=job_result_id)
    if job_result is None or directory_locate_running(job_result.document_metadata, now=now):
        return None
    claim_generation = str(uuid4())
    job_result.document_metadata = {
        **dict(job_result.document_metadata or {}),
        _LOCATE_CLAIM_KEY: {"generation": claim_generation, "claimed_at": now.isoformat()},
    }
    return claim_generation


def release_directory_locate_claim(
    db: Session, *, job_result_id: str, claim_generation: str
) -> None:
    """Give the claim up when the caller still holds it."""
    job_result = _lock_revision(db, job_result_id=job_result_id)
    if job_result is not None and holds_directory_locate_claim(
        job_result.document_metadata, claim_generation=claim_generation
    ):
        job_result.document_metadata = without_directory_locate_claim(
            job_result.document_metadata
        )


def _lock_revision(db: Session, *, job_result_id: str) -> JobResult | None:
    return db.execute(
        select(JobResult)
        .options(noload("*"))
        .where(JobResult.id == job_result_id)
        .with_for_update(of=JobResult)
    ).scalar_one_or_none()


def without_directory_locate_claim(metadata: Mapping[str, object] | None) -> dict[str, object]:
    return {key: value for key, value in (metadata or {}).items() if key != _LOCATE_CLAIM_KEY}
