from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.local_parse.errors import LocalParseError
from app.local_parse.progress import LocalProgress
from app.local_parse.published import (
    PUBLISHED_DIR,
    load_published,
    publish_revision,
    published_map_unit_inputs,
    save_published,
)
from app.local_parse.result_files import PAGE_VECTORS_MODEL_FILE, RECORDLESS_PAGE_VECTOR_MODEL
from app.local_parse.result_folder import (
    commit_folder,
    copy_result,
    source_digest,
    start_work,
    write_progress,
)
from app.local_parse.search import search_local_documents
from app.local_parse.search_index import SEARCH_INDEX_FILE, load_search_index, run_index
from shared.services.ai import embedding
from shared.services.ai.embedding import multimodal_client, resolve_embedding_dim, resolve_embedding_model
from shared.services.jobs.progressive_ingestion import initialize_baseline_state
from shared.services.retrieval.map_units import MapUnitStatistics, iterate_map_units
from shared.services.retrieval.scoring.knowhere_hybrid import MAP_UNIT_INDEX_FORMAT_VERSION
from shared.services.retrieval.search.map_unit_discovery import map_unit_discovery
from shared.services.retrieval.search.path_ranking import rank_candidates_by_path
from shared.services.retrieval.settings import INTERNAL_RECALL_K_MULTIPLIER


def _make_result(
    tmp_path: Path,
    *,
    name: str,
    chunks: list[dict[str, Any]],
    source_bytes: bytes = b"source content",
) -> tuple[Path, Path]:
    source = tmp_path / name
    source.write_bytes(source_bytes)
    result = tmp_path / f"{name}.result"
    document = publish_revision(
        source_file_name=name,
        job_metadata={"source_file_name": name},
        chunks=chunks,
        section_summaries={},
        top_summary="",
    )
    save_published(result, document)
    write_progress(
        result,
        LocalProgress(
            track="chunk",
            source_sha256=source_digest(source),
            progressive=initialize_baseline_state(snapshot=None, missing_pages=[]),
        ).with_levels(),
    )
    return source, result


def _chunk(
    chunk_id: str,
    path: str,
    content: str,
    *,
    page: int | None = None,
    chunk_type: str = "text",
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    merged_metadata: dict[str, Any] = dict(metadata or {})
    if page is not None:
        merged_metadata["page_nums"] = [page]
    return {
        "chunk_id": chunk_id,
        "type": chunk_type,
        "content": content,
        "path": path,
        "metadata": merged_metadata,
    }


# What a search that did not run the page-image channel reports of it.
_NO_PAGE_IMAGES = {"visual": "not_run", "visual_other_model": []}


class _FakeExecuteResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)


class _CloudPostgresTablesSession:
    """In-memory stand-in for PostgreSQL tables read by ``map_unit_discovery``."""

    def __init__(self, documents: list[tuple[str, Path]]) -> None:
        self.info: dict[str, Any] = {"retrieval_postgresql_snapshot": True}
        self.unit_rows: list[dict[str, Any]] = []
        self.token_rows: list[tuple[str, str, str, bytes, int]] = []
        self.index_rows: list[tuple[Any, ...]] = []
        self.chunk_rows: list[dict[str, Any]] = []
        self.revision_pins: dict[str, str] = {}

        for doc_id, result_path in documents:
            rev_id = f"rev-{doc_id}"
            self.revision_pins[doc_id] = rev_id
            published = load_published(result_path)
            sections, chunks = published_map_unit_inputs(published)
            stats = MapUnitStatistics()
            token_count = 0
            for unit in iterate_map_units(document_id=doc_id, sections=sections, chunks=chunks):
                stats.add(unit)
                map_unit_id = f"{doc_id}::{unit.unit_id}"
                self.unit_rows.append(
                    {
                        "map_unit_id": map_unit_id,
                        "document_id": doc_id,
                        "job_result_id": rev_id,
                        "section_id": unit.section_id,
                        "path_token_count": unit.path_token_count,
                        "content_token_count": unit.content_token_count,
                        "section_path": unit.section_id,
                    }
                )
                for channel, freqs in (
                    ("path", unit.path_frequencies),
                    ("content", unit.content_frequencies),
                ):
                    for token, freq in freqs.items():
                        token_count += 1
                        self.token_rows.append(
                            (map_unit_id, channel, token, sha256(token.encode("utf-8")).digest(), int(freq))
                        )
            self.index_rows.append(
                (
                    stats.path.average_idf(stats.unit_count),
                    stats.content.average_idf(stats.unit_count),
                    stats.unit_count,
                    MAP_UNIT_INDEX_FORMAT_VERSION,
                    stats.path.document_count,
                    stats.path.total_length,
                    stats.content.document_count,
                    stats.content.total_length,
                    token_count,
                )
            )
            for chunk in chunks:
                self.chunk_rows.append(
                    {
                        "chunk_id": chunk.chunk_id,
                        "document_id": doc_id,
                        "section_id": chunk.section_id,
                        "chunk_type": chunk.chunk_type,
                        "content": chunk.content,
                        "source_chunk_path": chunk.source_chunk_path,
                        "file_path": chunk.file_path,
                        "chunk_metadata": chunk.metadata,
                        "job_result_id": rev_id,
                        "sort_order": chunk.sort_order,
                        "section_path": chunk.section_id,
                        "source_file_name": published.source_file_name,
                        "job_id": f"job-{doc_id}",
                        "result_raw_prefix": None,
                    }
                )

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _FakeExecuteResult:
        sql = str(statement)
        bound = params or {}
        if "SELECT DISTINCT scoped_units.*" in sql:
            hashes = set(bound.get("token_hashes") or ())
            channels = set(bound.get("channels") or ())
            matching_ids = {
                unit_id
                for unit_id, channel, _token, token_hash, _freq in self.token_rows
                if channel in channels and token_hash in hashes
            }
            return _FakeExecuteResult(
                [SimpleNamespace(_mapping=row) for row in self.unit_rows if row["map_unit_id"] in matching_ids]
            )
        if "SELECT matching_tokens.map_unit_id, matching_tokens.channel" in sql:
            hashes = set(bound.get("token_hashes") or ())
            channels = set(bound.get("channels") or ())
            return _FakeExecuteResult(
                [
                    (unit_id, channel, token, freq)
                    for unit_id, channel, token, token_hash, freq in self.token_rows
                    if channel in channels and token_hash in hashes
                ]
            )
        if "FROM document_map_unit_indexes" in sql:
            return _FakeExecuteResult(self.index_rows)
        if "FROM document_chunks" in sql:
            doc_ids = set(bound.get("document_ids") or ())
            section_ids = set(bound.get("section_ids") or ())
            matched = [
                SimpleNamespace(_mapping=row)
                for row in self.chunk_rows
                if row["document_id"] in doc_ids and row["section_id"] in section_ids
            ]
            matched.sort(key=lambda item: (item._mapping["sort_order"], item._mapping["chunk_id"]))
            return _FakeExecuteResult(matched)
        raise AssertionError(f"Unexpected SQL in fake cloud session: {sql}")


def _run_cloud_map_unit_ranking(
    documents: list[tuple[str, Path]], *, query: str, limit: int, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[str, str]]:
    """Run the production cloud ``map_unit_discovery`` + ``rank_candidates_by_path`` path."""
    from shared.core.config import settings

    monkeypatch.setattr(settings, "KNOWHERE_LEXICAL_BACKEND", "postgresql")
    session = _CloudPostgresTablesSession(documents)
    discovery = asyncio.run(
        map_unit_discovery(
            session,  # type: ignore[arg-type]
            user_id="test-user",
            namespace="default",
            query=query,
            top_k=limit * INTERNAL_RECALL_K_MULTIPLIER,
            exclude_document_ids=[],
            exclude_sections=[],
            revision_pins=session.revision_pins,
            publish_index_readiness=False,
        )
    )
    assert discovery.status == "discovery_done"
    fused_rows = list(discovery.payload.get("fused_rows") or ())
    ranked = rank_candidates_by_path(fused_rows, [], limit)
    return [(str(row["document_id"]), str(row["section_path"])) for row in ranked]


def test_local_search_matches_cloud_map_unit_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, bid = _make_result(
        tmp_path,
        name="bid.pdf",
        chunks=[
            _chunk("c1", "bid.pdf/第一章/投标函", "本工程投标报价总金额为壹仟万元整，工程量清单见附表。", page=1),
            _chunk("c2", "bid.pdf/第二章/施工组织", "施工现场安全文明措施与进度计划安排。", page=4),
        ],
    )
    _, pricing = _make_result(
        tmp_path,
        name="pricing.xlsx",
        chunks=[
            _chunk("p1", "pricing.xlsx/造价汇总", "工程量清单计价汇总表与分部分项工程报价明细。", page=2),
            _chunk("p2", "pricing.xlsx/材料表", "钢筋水泥混凝土材料单价清单。", page=3),
        ],
    )
    docs = [("doc-bid", bid), ("doc-pricing", pricing)]
    query = "投标报价 工程量清单"

    local = search_local_documents(query=query, limit=6, documents=docs)
    expected = _run_cloud_map_unit_ranking(docs, query=query, limit=6, monkeypatch=monkeypatch)

    assert local["unindexed"] == []
    assert local["unreadable"] == []
    assert [(hit["id"], hit["section_path"]) for hit in local["hits"]] == expected
    assert local["hits"][0]["id"] == "doc-bid"
    assert local["hits"][0]["page"] == 1
    assert local["hits"][0]["pages"] == [1]
    assert local["hits"][0]["rank"] == 1


def test_small_local_corpus_finds_exact_matches_and_skips_unrelated_queries(tmp_path: Path) -> None:
    # Single-section library (N = 1): raw BM25Okapi IDF is negative.
    _, one_section = _make_result(
        tmp_path,
        name="single.md",
        chunks=[_chunk("s1", "single.md/报价规则", "含税报价统一按百分之十三税率核算。", page=1)],
    )
    hit_single = search_local_documents(query="税率核算", limit=6, documents=[("single", one_section)])
    assert [hit["id"] for hit in hit_single["hits"]] == ["single"]
    assert search_local_documents(query="完全不存在的词", limit=6, documents=[("single", one_section)])["hits"] == []

    # Two-section library (N = 2): raw BM25Okapi IDF is 0 or negative even with > limit chunks.
    _, two_sections = _make_result(
        tmp_path,
        name="two.md",
        chunks=[
            _chunk("t1", "two.md/预算说明", "差旅住宿费报销标准与发票要求。"),
            _chunk("t2", "two.md/审批流程", "超过五千元需要部门总监复核签字。"),
        ],
    )
    hit_two = search_local_documents(query="差旅住宿费", limit=6, documents=[("two", two_sections)])
    assert len(hit_two["hits"]) == 1
    assert hit_two["hits"][0]["section_path"] == "预算说明"
    assert search_local_documents(query="不相关问题", limit=6, documents=[("two", two_sections)])["hits"] == []


def test_section_titles_with_slashes_and_duplicate_overrides(tmp_path: Path) -> None:
    _, result = _make_result(
        tmp_path,
        name="handbook.pdf",
        chunks=[
            _chunk(
                "h1",
                "handbook.pdf/第一章/收入 ∕ 成本/总则",
                "第一部分总则说明收入与成本归集口径。",
                page=1,
            ),
            _chunk(
                "h2",
                "handbook.pdf/第一章/收入 ∕ 成本/总则 (2)",
                "第二部分重名总则补充说明费用分摊原则。",
                page=2,
                metadata={"section_title_overrides": {"总则 (2)": "总则"}},
            ),
            _chunk(
                "h3",
                "handbook.pdf/第二章/附则",
                "附则说明生效日期与解释权归属。",
                page=3,
            ),
        ],
    )
    sections, _chunks = published_map_unit_inputs(load_published(result))
    by_path = {section.section_path: section for section in sections}

    slash_section = by_path["第一章 / 收入 / 成本"]
    assert slash_section.section_title == "收入 / 成本"
    assert slash_section.parent_section_id == "第一章"
    assert slash_section.section_level == 2

    duplicate_section = by_path["第一章 / 收入 / 成本 / 总则 (2)"]
    assert duplicate_section.section_title == "总则"
    assert duplicate_section.parent_section_id == "第一章 / 收入 / 成本"
    assert duplicate_section.section_level == 3

    found = search_local_documents(query="费用分摊原则", limit=6, documents=[("hb", result)])
    assert len(found["hits"]) == 1
    assert found["hits"][0]["section_path"] == "第一章 / 收入 / 成本 / 总则 (2)"


def test_index_stage_backfills_missing_and_outdated_index_and_checks_source(tmp_path: Path) -> None:
    source, result = _make_result(
        tmp_path,
        name="notes.md",
        chunks=[
            _chunk("n1", "notes.md/项目复盘", "季度复盘记录了检索延迟与索引体积优化方案。"),
            _chunk("n2", "notes.md/团队分工", "下周例会讨论排期与测试环境维护。"),
            _chunk("n3", "notes.md/风险清单", "依赖版本升级前需要完成兼容性检查。"),
        ],
    )
    index_path = result / PUBLISHED_DIR / SEARCH_INDEX_FILE
    assert load_search_index(result / PUBLISHED_DIR) is not None

    # Missing index -> reported as unindexed, then backfilled by run_index.
    index_path.unlink()
    before = search_local_documents(query="检索延迟", limit=5, documents=[("notes", result)])
    assert before == {**_NO_PAGE_IMAGES, "hits": [], "unindexed": ["notes"], "unreadable": []}

    run_index(source=source, result=result)
    after = search_local_documents(query="检索延迟", limit=5, documents=[("notes", result)])
    assert after["unindexed"] == []
    assert len(after["hits"]) == 1
    assert after["hits"][0]["id"] == "notes"

    # Outdated format_version -> reported as unindexed, then rebuilt by run_index.
    index_path.write_text(json.dumps({"format_version": MAP_UNIT_INDEX_FORMAT_VERSION - 1}), encoding="utf-8")
    outdated = search_local_documents(query="检索延迟", limit=5, documents=[("notes", result)])
    assert outdated == {**_NO_PAGE_IMAGES, "hits": [], "unindexed": ["notes"], "unreadable": []}

    run_index(source=source, result=result)
    rebuilt = load_search_index(result / PUBLISHED_DIR)
    assert rebuilt is not None
    assert rebuilt["format_version"] == MAP_UNIT_INDEX_FORMAT_VERSION

    # Idempotent when current.
    run_index(source=source, result=result)

    # Refuses when source changed.
    source.write_bytes(b"changed bytes")
    with pytest.raises(LocalParseError) as exc_info:
        run_index(source=source, result=result)
    assert exc_info.value.code == "file_changed"


def test_index_updates_with_scope_publish_and_survives_interrupted_stage(tmp_path: Path) -> None:
    _, result = _make_result(
        tmp_path,
        name="report.pdf",
        chunks=[
            _chunk("r1", "report.pdf/第一章", "初版内容提到旧关键词海豚。"),
            _chunk("r0", "report.pdf/第二章", "附录说明与参考资料列表。"),
            _chunk("r3", "report.pdf/第三章", "结语总结本阶段观察结果。"),
        ],
    )
    assert len(search_local_documents(query="海豚", limit=5, documents=[("r", result)])["hits"]) == 1

    # Simulate a stage killed before commit_folder: previous index stays intact.
    work = start_work(result)
    new_result = work / "result"
    copy_result(result, new_result)
    published = load_published(result)
    updated = publish_revision(
        source_file_name=published.source_file_name,
        job_metadata=published.job_metadata,
        chunks=[
            _chunk("r2", "report.pdf/第一章", "新版内容改成了鲸鱼。"),
            _chunk("r0", "report.pdf/第二章", "附录说明与参考资料列表。"),
            _chunk("r3", "report.pdf/第三章", "结语总结本阶段观察结果。"),
        ],
        section_summaries={},
        top_summary=published.top_summary,
    )
    save_published(new_result, updated)
    # Not committed yet -> old index still serves "海豚".
    assert len(search_local_documents(query="海豚", limit=5, documents=[("r", result)])["hits"]) == 1
    assert search_local_documents(query="鲸鱼", limit=5, documents=[("r", result)])["hits"] == []

    # After commit -> new index serves "鲸鱼", not "海豚".
    commit_folder(new_result, result)
    assert search_local_documents(query="海豚", limit=5, documents=[("r", result)])["hits"] == []
    assert len(search_local_documents(query="鲸鱼", limit=5, documents=[("r", result)])["hits"]) == 1


def test_search_reports_unreadable_and_runs_via_cli(tmp_path: Path) -> None:
    source, good = _make_result(
        tmp_path,
        name="good.md",
        chunks=[
            _chunk("g1", "good.md/架构设计", "本机检索直接复用云端算分函数。"),
            _chunk("g2", "good.md/测试计划", "边界用例覆盖失败与重试路径。"),
            _chunk("g3", "good.md/发布记录", "版本变更说明与回滚步骤。"),
        ],
    )
    _, corrupt = _make_result(
        tmp_path,
        name="corrupt.md",
        chunks=[_chunk("c1", "corrupt.md/损坏", "内容")],
    )
    (corrupt / PUBLISHED_DIR / SEARCH_INDEX_FILE).write_text("{not json", encoding="utf-8")
    missing = tmp_path / "does-not-exist"

    request_path = tmp_path / "req.json"
    out_path = tmp_path / "out.json"
    request_path.write_text(
        json.dumps(
            {
                "query": "云端算分函数",
                "limit": 6,
                "documents": [
                    {"id": "good", "result": str(good)},
                    {"id": "corrupt", "result": str(corrupt)},
                    {"id": "missing", "result": str(missing)},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    worker_root = Path(__file__).resolve().parents[2]
    proc = subprocess.run(
        [sys.executable, "-m", "app.local_parse", "search", "--request", str(request_path), "--out", str(out_path)],
        cwd=worker_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    payload = json.loads(out_path.read_text(encoding="utf-8"))
    assert [hit["id"] for hit in payload["hits"]] == ["good"]
    assert payload["unindexed"] == []
    assert payload["unreadable"] == ["corrupt", "missing"]

    # CLI index command also succeeds end-to-end.
    (good / PUBLISHED_DIR / SEARCH_INDEX_FILE).unlink()
    proc_index = subprocess.run(
        [sys.executable, "-m", "app.local_parse", "index", "--source", str(source), "--result", str(good)],
        cwd=worker_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_index.returncode == 0, proc_index.stderr + proc_index.stdout
    assert load_search_index(good / PUBLISHED_DIR) is not None


def _page_vector(*, hot: int) -> list[float]:
    vector = [0.0] * resolve_embedding_dim()
    vector[hot] = 1.0
    return vector


def _scan_and_notes(tmp_path: Path) -> list[tuple[str, Path]]:
    """A scanned file whose pages have vectors and no text, beside a file with text."""
    _, scan = _make_result(
        tmp_path,
        name="scan.pdf",
        chunks=[
            _chunk(
                f"s{page}",
                f"scan.pdf/p{page}",
                "",
                page=page,
                chunk_type="page",
                metadata={"enrichment_state": "text", "_page_embedding": _page_vector(hot=page)},
            )
            for page in (1, 2)
        ],
    )
    _, notes = _make_result(
        tmp_path,
        name="notes.md",
        chunks=[
            _chunk("n1", "notes.md/项目复盘", "季度复盘记录了检索延迟与索引体积优化方案。"),
            _chunk("n2", "notes.md/团队分工", "下周例会讨论排期与测试环境维护。"),
            _chunk("n3", "notes.md/风险清单", "依赖版本升级前需要完成兼容性检查。"),
        ],
    )
    return [("scan", scan), ("notes", notes)]


def test_page_images_find_what_keywords_cannot_and_fuse_with_keyword_hits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    documents = _scan_and_notes(tmp_path)
    monkeypatch.setattr(multimodal_client.settings, "VERCEL_KEY", "test-key")
    kept: list[dict[str, Any]] = []

    def embed_query(text: str) -> list[float]:
        # The keyword hits are handed over before the query leaves for embedding.
        assert [hit["id"] for hit in kept[-1]["hits"]] == ["notes"]
        assert kept[-1]["visual"] == "pending"
        return _page_vector(hot=2)

    monkeypatch.setattr(embedding, "embed_query", embed_query)

    keyword_only = search_local_documents(query="检索延迟", limit=6, documents=documents)
    assert [hit["id"] for hit in keyword_only["hits"]] == ["notes"]
    assert keyword_only["visual"] == "not_run"

    fused = search_local_documents(
        query="检索延迟", limit=6, documents=documents, visual=True, keep_keyword_result=kept.append
    )
    assert fused["visual"] == "done"
    assert [(hit["id"], hit["pages"]) for hit in fused["hits"]] == [
        ("notes", []),
        ("scan", [2]),
        ("scan", [1]),
    ]
    assert [hit.get("page_similarity") for hit in fused["hits"]] == [None, 1.0, 0.0]

    # No keyword matches: the page images alone answer.
    visual_only = search_local_documents(query="图里的内容", limit=6, documents=documents, visual=True)
    assert [(hit["id"], hit["page"]) for hit in visual_only["hits"]] == [("scan", 2), ("scan", 1)]


def test_page_image_search_keeps_keyword_hits_when_it_cannot_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    documents = _scan_and_notes(tmp_path)
    scan = documents[0][1]
    monkeypatch.setattr(multimodal_client.settings, "VERCEL_KEY", "test-key")

    def failing(text: str) -> list[float]:
        raise RuntimeError("embedding provider unavailable")

    monkeypatch.setattr(embedding, "embed_query", failing)
    failed = search_local_documents(query="检索延迟", limit=6, documents=documents, visual=True)
    assert [hit["id"] for hit in failed["hits"]] == ["notes"]
    assert failed["visual"] == "failed"

    # Vectors another model made are not compared with this model's query.
    model_file = scan / PUBLISHED_DIR / PAGE_VECTORS_MODEL_FILE
    assert json.loads(model_file.read_text(encoding="utf-8")) == {
        "model": resolve_embedding_model(),
        "dimensions": resolve_embedding_dim(),
    }
    model_file.write_text(
        json.dumps({"model": "another/model", "dimensions": resolve_embedding_dim()}),
        encoding="utf-8",
    )
    skipped = search_local_documents(query="检索延迟", limit=6, documents=documents, visual=True)
    assert [hit["id"] for hit in skipped["hits"]] == ["notes"]
    assert (skipped["visual"], skipped["visual_other_model"]) == ("not_run", ["scan"])

    # A result from before the record existed holds the vectors of the model in use then.
    model_file.unlink()
    assert load_published(scan).page_vector_model == RECORDLESS_PAGE_VECTOR_MODEL
    monkeypatch.setattr(embedding, "embed_query", lambda text: _page_vector(hot=1))
    recordless = search_local_documents(query="图里的内容", limit=6, documents=documents, visual=True)
    assert [(hit["id"], hit["page"]) for hit in recordless["hits"]] == [("scan", 1), ("scan", 2)]
