"""Discovery text identifiers must be copyable into ``corpus.read``.

Locks the live outline/assets/grep observation shape: every identifier the
model can see in ``ToolResult.text`` is passed as-is to ``read``. File paths
are not chunk ids.
"""

from __future__ import annotations

import os
import re
from contextlib import asynccontextmanager
from datetime import datetime

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from shared.models.database.document import Document, DocumentChunk, DocumentSection
from shared.models.database.job import Job
from shared.models.database.job_result import JobResult
from shared.services.retrieval.agent_explore.evidence_pool import EvidencePool
from shared.services.retrieval.agent_tools.registry import ToolContext, ToolResult
from shared.services.retrieval.agent_tools.tools.assets import assets
from shared.services.retrieval.agent_tools.tools.grep import grep
from shared.services.retrieval.agent_tools.tools.outline import outline
from shared.services.retrieval.agent_tools.tools.read import read
from shared.services.retrieval.agent_tools.tools.recall import recall
from shared.services.retrieval.search.map_unit_discovery import DiscoveryResult

USER_ID = "user_discovery"
NAMESPACE = "default"
DOC_ID = "doc_a"
REV_ID = "jr_a"
JOB_ID = "job_a"
FILE_NAME = "guide.pdf"
PATH_INTRO = f"{FILE_NAME} / Intro"
PATH_ROOT = f"{FILE_NAME} / Root"
CHUNK_INTRO = "chunk_intro"
CHUNK_TABLE = "chunk_table"
TABLE_FILE = "tables/dose.html"
REPORT_PATHS: tuple[str, ...] = (
    "Appendix / Report（第311页）",
    "Appendix / Report（第311页，第2处）",
    "Appendix / Report（第314页）",
    "Appendix / Report（第317页）",
)


class _AsyncSessionAdapter:
    def __init__(self, session: Session) -> None:
        self._session = session

    async def execute(self, statement):  # noqa: ANN001
        return self._session.execute(statement)

    async def commit(self) -> None:
        self._session.commit()


class _GrepRows:
    def all(self) -> list[tuple[object, ...]]:
        return [("row_table", CHUNK_TABLE, DOC_ID, "table", 16, PATH_ROOT, FILE_NAME)]


class _GrepTexts:
    def all(self) -> list[tuple[object, ...]]:
        return [("row_table", "dose table 30 mg")]


class _EmptyHostRows:
    def all(self) -> list[tuple[object, ...]]:
        return []


class _RecordingDb:
    def __init__(self, results: object) -> None:
        self.results = list(results) if isinstance(results, list) else [results]
        self._index = 0

    async def execute(self, statement):  # noqa: ANN001
        result = self.results[min(self._index, len(self.results) - 1)]
        self._index += 1
        return result

    async def commit(self) -> None:
        pass


@asynccontextmanager
async def _unused_db_factory():
    raise AssertionError("discovery/read contract should not open a second session")
    yield  # pragma: no cover


def _seed_session(session: Session) -> None:
    now = datetime(2026, 1, 1)
    session.add_all(
        [
            JobResult(
                id=REV_ID,
                job_id=JOB_ID,
                delivery_mode="inline",
                created_at=now,
                updated_at=now,
            ),
            Document(
                document_id=DOC_ID,
                user_id=USER_ID,
                namespace=NAMESPACE,
                status="active",
                current_job_result_id=REV_ID,
                source_file_name=FILE_NAME,
                parse_track="chunk",
                created_at=now,
                updated_at=now,
            ),
            DocumentSection(
                section_id="sec_root",
                user_id=USER_ID,
                namespace=NAMESPACE,
                document_id=DOC_ID,
                job_result_id=REV_ID,
                section_path=PATH_ROOT,
                section_title="Root",
                section_level=1,
                sort_order=0,
                created_at=now,
            ),
            DocumentSection(
                section_id="sec_intro",
                user_id=USER_ID,
                namespace=NAMESPACE,
                document_id=DOC_ID,
                job_result_id=REV_ID,
                section_path=PATH_INTRO,
                section_title="Intro",
                section_level=2,
                sort_order=1,
                created_at=now,
            ),
            DocumentChunk(
                id="row_intro",
                chunk_id=CHUNK_INTRO,
                user_id=USER_ID,
                namespace=NAMESPACE,
                document_id=DOC_ID,
                job_result_id=REV_ID,
                section_id="sec_intro",
                chunk_type="text",
                content="intro body 30 mg mention",
                source_chunk_path=CHUNK_INTRO,
                sort_order=0,
                created_at=now,
            ),
            DocumentChunk(
                id="row_table",
                chunk_id=CHUNK_TABLE,
                user_id=USER_ID,
                namespace=NAMESPACE,
                document_id=DOC_ID,
                job_result_id=REV_ID,
                section_id="sec_root",
                chunk_type="table",
                content="<table><tr><td>30 mg</td></tr></table>",
                file_path=TABLE_FILE,
                source_chunk_path=TABLE_FILE,
                chunk_metadata={"summary": "dose table"},
                sort_order=1,
                created_at=now,
            ),
        ]
    )
    session.commit()


@pytest.fixture(name="discoverySession")
def createDiscoverySession(monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setattr("shared.core.config.settings.KNOWHERE_LEXICAL_BACKEND", "postgresql")
    engine = create_engine("sqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def _disable_fk(dbapi_connection, _connection_record) -> None:  # noqa: ANN001
        dbapi_connection.execute("PRAGMA foreign_keys=OFF")

    Job.__table__.create(engine)
    JobResult.__table__.create(engine)
    Document.__table__.create(engine)
    DocumentSection.__table__.create(engine)
    DocumentChunk.__table__.create(engine)
    session = Session(engine)
    _seed_session(session)
    return session


@pytest.fixture
def discovery_ctx(discoverySession: Session) -> ToolContext:
    return ToolContext(
        db=_AsyncSessionAdapter(discoverySession),  # type: ignore[arg-type]
        user_id=USER_ID,
        namespace=NAMESPACE,
        db_factory=_unused_db_factory,
    )


@pytest.fixture(name="reportContext")
def prepareReportContext(discoverySession: Session, discovery_ctx: ToolContext) -> ToolContext:
    for i, path in enumerate(REPORT_PATHS):
        for title, address, parent in (
            ("Report", path, None),
            ("Notes", f"{path} / Notes", f"Report_{i}"),
        ):
            sectionId: str = f"{title}_{i}"
            order: int = 2 + i * 2 + int(parent is not None)
            discoverySession.add(DocumentSection(
                section_id=sectionId, parent_section_id=parent, user_id=USER_ID, namespace=NAMESPACE,
                document_id=DOC_ID, job_result_id=REV_ID, section_path=address,
                section_title=title, section_level=3 if parent else 2, sort_order=order,
            ))
            discoverySession.add(DocumentChunk(
                id=f"row_{sectionId}", chunk_id=f"body_{sectionId}", user_id=USER_ID, namespace=NAMESPACE,
                document_id=DOC_ID, job_result_id=REV_ID, section_id=sectionId,
                chunk_type="text", content=f"{title} body {i}", term_search_text=f"{title} body {i}",
                source_chunk_path=address, sort_order=order,
            ))
    discoverySession.commit()
    return discovery_ctx


def _read_kwargs(refs: list[dict[str, str]]) -> dict:
    return {
        "refs": refs,
        "mode": "self",
        "include_assets": False,
    }


def _section_paths_from_outline_text(text: str) -> list[str]:
    return re.findall(r"section_path=(.+)$", text, re.MULTILINE)


def _asset_refs_from_text(text: str) -> list[dict[str, str]]:
    return [
        {"document_id": document_id, "chunk_id": chunk_id}
        for document_id, chunk_id in re.findall(
            r"document_id=(\S+)(?: section_path=.+?| \(not in any section\)) chunk_id=(\S+)",
            text,
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("requested", "child"), [
    ("Report", ""),
    ("Appendix / Report", ""),
    ("Notes", " / Notes"),
    ("Report / Notes", " / Notes"),
    ("Appendix / Report / Notes", " / Notes"),
])
async def test_read_lists_each_report_address_for_a_repeated_title(
    reportContext: ToolContext, discoverySession: Session, requested: str, child: str,
) -> None:
    # These are a literal heading, a different revision and a different document.
    for document, revision, path, title in (
        (DOC_ID, REV_ID, "Appendix / Report（第320页）", "Report（第320页）"),
        (DOC_ID, "old_revision", "Appendix / Report（第321页）", "Report"),
        ("another_document", REV_ID, "Appendix / Report（第322页）", "Report"),
    ):
        discoverySession.add(DocumentSection(
            user_id=USER_ID, namespace=NAMESPACE, document_id=document,
            job_result_id=revision, section_path=path, section_title=title,
        ))
    discoverySession.commit()
    result: ToolResult = await read(
        reportContext, _read_kwargs([{"document_id": DOC_ID, "section_path": requested}])
    )
    assert result.refs == []
    assert f"ambiguous section_path {requested!r}: matches 4 sections" in result.text
    for path in REPORT_PATHS:
        assert f"{path}{child}" in result.text


@pytest.mark.asyncio
async def test_unreceived_report_addresses_still_require_discovery(reportContext: ToolContext) -> None:
    reportContext.readable = frozenset({(DOC_ID, REPORT_PATHS[0])})
    result: ToolResult = await read(reportContext, _read_kwargs([
        {"document_id": DOC_ID, "section_path": "Report"},
        {"document_id": DOC_ID, "section_path": REPORT_PATHS[1]},
        {"document_id": DOC_ID, "section_path": "Report（第311页）"},
    ]))
    assert [entry["status"] for entry in result.payload["refs"]] == ["failed", "failed", "ok"]
    assert result.refs == [{"document_id": DOC_ID, "chunk_id": "body_Report_0"}]


async def _returnRankedReports(*args: object, **kwargs: object) -> DiscoveryResult:
    """Stand in for the external ranked search behind recall in this SQLite test."""
    return DiscoveryResult(
        status="discovery_done",
        payload={"fused_rows": [
            {
                "document_id": DOC_ID, "source_file_name": FILE_NAME, "section_path": address,
                "chunk_id": f"body_{title}_{i}", "chunk_type": "text", "score": 1.0,
            }
            for i, path in enumerate(REPORT_PATHS)
            for title, address in (("Report", path), ("Notes", f"{path} / Notes"))
        ]},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["outline", "grep", "recall"])
async def test_discovery_addresses_read_only_their_own_report_or_notes(
    reportContext: ToolContext, tool: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    listed: ToolResult
    if tool == "outline":
        listed = await outline(reportContext, {"scope": [{"document_id": DOC_ID}]})
    elif tool == "grep":
        listed = await grep(reportContext, {"pattern": "body"})
    else:
        monkeypatch.setattr(
            "shared.services.retrieval.agent_tools.tools.recall.hybrid_discovery",
            _returnRankedReports,
        )
        listed = await recall(reportContext, {"query": "body"})
    assert listed.error is None
    paths: list[str] = re.findall(
        r"section_path=(Appendix / .+?)(?: score=\S+)?$", listed.text, re.MULTILINE
    )
    assert paths == [address for path in REPORT_PATHS for address in (path, f"{path} / Notes")]
    pool: EvidencePool = EvidencePool()
    pool.issue(f"corpus.{tool}", listed)
    pool.begin_round()
    reportContext.readable = pool.readable()
    result: ToolResult = await read(
        reportContext,
        _read_kwargs([{"document_id": DOC_ID, "section_path": path} for path in paths]),
    )
    assert result.error is None
    assert [row["content"] for row in result.payload["chunks"]] == [
        "Report body 0", "Notes body 0", "Report body 1", "Notes body 1",
        "Report body 2", "Notes body 2", "Report body 3", "Notes body 3",
    ]


@pytest.mark.asyncio
async def test_outline_visible_section_path_reads(discovery_ctx: ToolContext) -> None:
    listed = await outline(discovery_ctx, {"scope": [{"document_id": DOC_ID}]})
    assert listed.error is None
    paths = _section_paths_from_outline_text(listed.text)
    assert PATH_INTRO in paths
    result = await read(
        discovery_ctx,
        _read_kwargs([{"document_id": DOC_ID, "section_path": PATH_INTRO}]),
    )
    assert result.error is None
    assert [entry["status"] for entry in result.payload["refs"]] == ["ok"]
    assert result.refs == [{"document_id": DOC_ID, "chunk_id": CHUNK_INTRO}]


@pytest.mark.asyncio
async def test_assets_visible_chunk_id_reads(discovery_ctx: ToolContext) -> None:
    listed = await assets(
        discovery_ctx, {"scope": [{"document_id": DOC_ID}], "type": "table"}
    )
    assert listed.error is None
    assert listed.payload["rows"][0]["chunk_id"] == CHUNK_TABLE
    assert listed.payload["rows"][0]["kind"] == "table"
    refs = _asset_refs_from_text(listed.text)
    assert refs == [{"document_id": DOC_ID, "chunk_id": CHUNK_TABLE}]
    result = await read(discovery_ctx, _read_kwargs(refs))
    assert result.error is None
    assert [entry["status"] for entry in result.payload["refs"]] == ["ok"]
    assert result.refs == [{"document_id": DOC_ID, "chunk_id": CHUNK_TABLE}]


@pytest.mark.asyncio
async def test_grep_table_visible_chunk_id_reads(discovery_ctx: ToolContext) -> None:
    grep_ctx = ToolContext(
        db=_RecordingDb([_GrepRows(), _GrepTexts(), _EmptyHostRows()]),  # type: ignore[arg-type]
        user_id=USER_ID,
        namespace=NAMESPACE,
        db_factory=_unused_db_factory,
    )
    listed = await grep(grep_ctx, {"pattern": "30 mg"})
    match = re.search(
        r"document_id=(\S+)(?: section_path=.+?| \(not in any section\)) chunk_id=(\S+)",
        listed.text,
    )
    assert match is not None
    result = await read(
        discovery_ctx,
        _read_kwargs(
            [{"document_id": match.group(1), "chunk_id": match.group(2)}]
        ),
    )
    assert result.error is None
    assert [entry["status"] for entry in result.payload["refs"]] == ["ok"]
    assert result.refs == [{"document_id": DOC_ID, "chunk_id": CHUNK_TABLE}]


@pytest.mark.asyncio
async def test_file_path_is_not_a_readable_chunk_id(
    discovery_ctx: ToolContext,
) -> None:
    result = await read(
        discovery_ctx,
        _read_kwargs([{"document_id": DOC_ID, "chunk_id": TABLE_FILE}]),
    )
    assert result.error is not None
    failed_entry = result.payload["refs"][0]
    assert failed_entry["status"] == "failed"
    assert f"unknown chunk_id: {TABLE_FILE}" in failed_entry["reason"]
