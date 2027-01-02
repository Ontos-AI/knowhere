from __future__ import annotations

import os

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

import pytest

from shared.services.retrieval.document_scope import DocumentScope
from shared.services.retrieval.hydration.evidence_compose import (
    compose_evidence_parts,
    group_evidence_units,
)
from shared.services.retrieval.hydration.result_assembly import assemble_retrieval_results
from shared.services.retrieval.hydration.table_grid import grid_to_html

_CLIENT_EVIDENCE_BUDGET = 8_000


def _build_synthetic_catalog_html(
    *,
    total_rows: int = 1_000,
    target_supplier: str = "Meridian-Delta",
    supplier_rows: int = 20,
    unique_row_index: int = 995,
    unique_product: str = "HeliosCryo-995",
    unique_requirement: str = "Cryogenic seal rated -196C with dual helium leak test",
    document_tag: str = "rev-a",
) -> str:
    headers = ["Region", "Supplier", "Product", "Description", "Requirements"]
    # Spread the target supplier across 20 nonadjacent rows throughout the table.
    stride = max(2, total_rows // (supplier_rows + 1))
    supplier_indices = {stride * (i + 1) for i in range(supplier_rows)}
    rows: list[list[str]] = [headers]
    for idx in range(total_rows):
        region = ("EMEA", "APAC", "AMER", "LATAM")[idx % 4]
        if idx == unique_row_index:
            supplier = "Polaris-Unique"
            product = unique_product
            description = (
                f"Precision cryogenic manifold {unique_product} ({document_tag}) "
                "用于低温工业流体控制 / 高信頼性ステンレス仕様 "
                + ("standard catalog technical specification text " * 4)
            )
            requirements = unique_requirement
        elif idx in supplier_indices:
            supplier = target_supplier
            product = f"MDValve-{idx:04d}"
            description = (
                f"Industrial flow assembly {product} from {target_supplier} ({document_tag}) "
                "耐圧バルブ仕様 / 工業用配管コンポーネント "
                + ("extended multilingual catalog description block " * 5)
            )
            requirements = f"ISO-9001 pressure class PN{10 + (idx % 5) * 10}, batch cert required"
        else:
            supplier = f"Vendor-{(idx % 40):02d}"
            product = f"StdPart-{idx:04d}"
            description = (
                f"General hardware component {product} ({document_tag}) "
                "汎用産業部品 / 常规工业组件 "
                + ("general catalog filler description paragraph " * 5)
            )
            requirements = f"Standard QA check level {(idx % 3) + 1}"
        rows.append([region, supplier, product, description, requirements])
    return grid_to_html(rows)


def _client_visible_text(evidence: list[dict[str, object]], budget: int = _CLIENT_EVIDENCE_BUDGET) -> str:
    """Simulate a caller that omits any single evidence part exceeding `budget` chars."""
    kept: list[str] = []
    remaining = budget
    for part in evidence:
        if part.get("type") != "text":
            continue
        text = str(part.get("text") or "")
        if len(text) > budget or len(text) > remaining:
            continue
        kept.append(text)
        remaining -= len(text)
    return "\n".join(kept)


@pytest.mark.asyncio
async def test_classic_single_product_lookup_near_end_fits_client_budget() -> None:
    html = _build_synthetic_catalog_html()
    rows = [
        {
            "document_id": "doc_catalog",
            "job_result_id": "rev_1",
            "source_file_name": "catalog_1000.csv",
            "section_path": "Root",
            "chunk_id": "table_catalog_1",
            "chunk_type": "table",
            "sort_order": 1,
            "content": html,
        }
    ]
    assembled = await assemble_retrieval_results(
        rows=rows,
        exclude_document_ids=[],
        exclude_sections=[],
        query="What are the requirements for HeliosCryo-995?",
        include_images=False,
    )
    evidence = group_evidence_units(
        [
            {
                "document_id": row["document_id"],
                "source_file_name": row["source_file_name"],
                "section_path": row["section_path"],
                "sort_order": row["sort_order"],
                "parts": row["composed"],
                "kind": "read",
            }
            for row in assembled
            if row["composed"]
        ]
    )

    visible = _client_visible_text(evidence, budget=_CLIENT_EVIDENCE_BUDGET)
    assert len(visible) <= _CLIENT_EVIDENCE_BUDGET
    assert "HeliosCryo-995" in visible
    assert "Cryogenic seal rated -196C with dual helium leak test" in visible
    assert "Polaris-Unique" in visible
    assert "<th>Region</th>" in visible
    assert "<th>Requirements</th>" in visible
    assert "doc_catalog" in visible
    assert "table_catalog_1" in visible
    assert "catalog_1000.csv" in visible


@pytest.mark.asyncio
async def test_classic_supplier_lookup_returns_bounded_rows_and_signals_partial_coverage() -> None:
    html = _build_synthetic_catalog_html(supplier_rows=20)
    rows = [
        {
            "document_id": "doc_catalog",
            "job_result_id": "rev_1",
            "source_file_name": "catalog_1000.csv",
            "section_path": "Root",
            "chunk_id": "table_catalog_1",
            "chunk_type": "table",
            "sort_order": 1,
            "content": html,
        }
    ]
    assembled = await assemble_retrieval_results(
        rows=rows,
        exclude_document_ids=[],
        exclude_sections=[],
        query="List all products supplied by Meridian-Delta",
        include_images=False,
    )
    evidence = group_evidence_units(
        [
            {
                "document_id": row["document_id"],
                "source_file_name": row["source_file_name"],
                "section_path": row["section_path"],
                "sort_order": row["sort_order"],
                "parts": row["composed"],
                "kind": "read",
            }
            for row in assembled
            if row["composed"]
        ]
    )

    visible = _client_visible_text(evidence, budget=_CLIENT_EVIDENCE_BUDGET)
    assert len(visible) <= _CLIENT_EVIDENCE_BUDGET
    assert "<th>Supplier</th>" in visible
    assert "<th>Product</th>" in visible
    assert "Meridian-Delta" in visible
    assert "MDValve-" in visible
    # Complete rows only: every emitted <tr> must be closed cleanly.
    assert visible.count("<tr>") == visible.count("</tr>")
    # With 20 long descriptions, fewer than 20 fit in 8,000 chars: must signal partial coverage
    # and explain how to narrow or retrieve remaining rows.
    assert "partial coverage" in visible.lower()
    assert "of 20 matching rows" in visible
    assert "1000 total rows" in visible
    assert "doc_catalog" in visible
    assert "table_catalog_1" in visible
    assert "use_agentic=true" in visible or "narrow" in visible.lower()


def test_small_table_keeps_exact_html_unchanged_even_with_query() -> None:
    small_html = (
        "<table>"
        "<tr><th>Region</th><th>Product</th></tr>"
        "<tr><td>EMEA</td><td>Widget-1</td></tr>"
        "<tr><td>APAC</td><td>Widget-2</td></tr>"
        "</table>"
    )
    parts = compose_evidence_parts(
        {
            "document_id": "doc_small",
            "chunk_id": "table_small",
            "chunk_type": "table",
            "content": small_html,
        },
        {},
        query="Widget-1",
    )
    assert parts == [{"type": "text", "text": f"\n{small_html}\n"}]


def test_large_table_with_no_matching_rows_returns_bounded_zero_match_notice() -> None:
    html = _build_synthetic_catalog_html(total_rows=100)
    parts = compose_evidence_parts(
        {
            "document_id": "doc_catalog",
            "chunk_id": "table_100",
            "chunk_type": "table",
            "content": html,
        },
        {},
        query="CompletelyMissingQuantumTokenXYZ",
    )
    text = "".join(part["text"] for part in parts if part["type"] == "text")
    assert len(text) < 1_000
    assert "0 of 100" in text
    assert "Region" in text and "Requirements" in text
    assert "doc_catalog" in text and "table_100" in text
    assert "StdPart-0000" not in text


@pytest.mark.asyncio
async def test_document_scope_and_revision_isolation_for_large_tables() -> None:
    rev1_html = _build_synthetic_catalog_html(
        total_rows=80,
        unique_row_index=75,
        unique_product="HeliosCryo-75",
        unique_requirement="OLD-REVISION-SPEC-ONLY",
        document_tag="rev-1",
    )
    rev2_html = _build_synthetic_catalog_html(
        total_rows=80,
        unique_row_index=75,
        unique_product="HeliosCryo-75",
        unique_requirement="NEW-REVISION-SPEC-ONLY",
        document_tag="rev-2",
    )
    restricted_html = _build_synthetic_catalog_html(
        total_rows=80,
        unique_row_index=75,
        unique_product="HeliosCryo-75",
        unique_requirement="FORBIDDEN-DOC-SPEC",
        document_tag="doc-forbidden",
    )

    rows = [
        {
            "document_id": "doc_allowed",
            "job_result_id": "rev_2",
            "source_file_name": "allowed.csv",
            "section_path": "Root",
            "chunk_id": "table_1",
            "chunk_type": "table",
            "sort_order": 1,
            "content": rev2_html,
        },
        {
            "document_id": "doc_forbidden",
            "job_result_id": "rev_9",
            "source_file_name": "secret.csv",
            "section_path": "Root",
            "chunk_id": "table_1",
            "chunk_type": "table",
            "sort_order": 2,
            "content": restricted_html,
        },
    ]

    assembled_rev1 = await assemble_retrieval_results(
        rows=[
            {
                "document_id": "doc_allowed",
                "job_result_id": "rev_1",
                "source_file_name": "allowed.csv",
                "section_path": "Root",
                "chunk_id": "table_1",
                "chunk_type": "table",
                "sort_order": 1,
                "content": rev1_html,
            }
        ],
        exclude_document_ids=[],
        exclude_sections=[],
        document_scope=DocumentScope(include=frozenset({"doc_allowed"})),
        query="HeliosCryo-75 requirements",
    )
    assembled_rev2 = await assemble_retrieval_results(
        rows=rows,
        exclude_document_ids=["doc_forbidden"],
        exclude_sections=[],
        document_scope=DocumentScope(include=frozenset({"doc_allowed"})),
        query="HeliosCryo-75 requirements",
    )

    rev1_text = "".join(p["text"] for p in assembled_rev1[0]["composed"] if p["type"] == "text")
    rev2_text = "".join(p["text"] for p in assembled_rev2[0]["composed"] if p["type"] == "text")
    assert len(assembled_rev2) == 1
    assert assembled_rev2[0]["document_id"] == "doc_allowed"
    assert "OLD-REVISION-SPEC-ONLY" in rev1_text
    assert "NEW-REVISION-SPEC-ONLY" not in rev1_text
    assert "NEW-REVISION-SPEC-ONLY" in rev2_text
    assert "OLD-REVISION-SPEC-ONLY" not in rev2_text
    assert "FORBIDDEN-DOC-SPEC" not in rev2_text


def test_embedded_large_table_in_text_chunk_is_also_bounded() -> None:
    html = _build_synthetic_catalog_html(
        total_rows=80,
        unique_row_index=75,
        unique_product="HeliosCryo-75",
        unique_requirement="Embedded cryogenic requirement",
    )
    parts = compose_evidence_parts(
        {
            "document_id": "doc_catalog",
            "chunk_id": "text_1",
            "chunk_type": "text",
            "content": "See catalog [tables/catalog.html] for details.",
            "chunk_metadata": {
                "connect_to": [
                    {
                        "target": "table_1",
                        "relation": "embeds",
                        "ref": "[tables/catalog.html]",
                    }
                ]
            },
        },
        {
            "table_1": {
                "document_id": "doc_catalog",
                "chunk_id": "table_1",
                "chunk_type": "table",
                "content": html,
            }
        },
        query="HeliosCryo-75",
    )
    text = "".join(part["text"] for part in parts if part["type"] == "text")
    assert len(text) < _CLIENT_EVIDENCE_BUDGET
    assert "HeliosCryo-75" in text
    assert "Embedded cryogenic requirement" in text
    assert "[tables/" not in text


def test_multilingual_cjk_query_matches_row_near_end_of_large_table() -> None:
    html = _build_synthetic_catalog_html(total_rows=100, unique_row_index=95)
    parts = compose_evidence_parts(
        {
            "document_id": "doc_catalog",
            "chunk_id": "table_cjk",
            "chunk_type": "table",
            "content": html,
        },
        {},
        query="低温工业流体控制",
    )
    text = "".join(part["text"] for part in parts if part["type"] == "text")
    assert len(text) < _CLIENT_EVIDENCE_BUDGET
    assert "HeliosCryo-995" in text
    assert "低温工业流体控制" in text


def test_oversized_single_matching_row_is_bounded_and_preserves_match() -> None:
    huge_desc = ("prefix filler " * 400) + "TargetMarker-999" + (" suffix filler" * 400)
    rows = [["Region", "Product", "Description"]]
    for idx in range(60):
        rows.append(["EMEA", f"Part-{idx}", "short text"])
    rows.append(["APAC", "TargetMarker-999", huge_desc])
    parts = compose_evidence_parts(
        {
            "document_id": "doc_bigrow",
            "chunk_id": "table_bigrow",
            "chunk_type": "table",
            "content": grid_to_html(rows),
        },
        {},
        query="TargetMarker-999",
    )
    text = "".join(part["text"] for part in parts if part["type"] == "text")
    assert len(text) <= _CLIENT_EVIDENCE_BUDGET
    assert "TargetMarker-999" in text
    assert "<th>Region</th>" in text


def test_flattened_header_metadata_is_preserved_for_large_table_excerpt() -> None:
    body_rows = "".join(
        f'<tr><th scope="row">Row-{idx}</th><td>{idx}</td><td>Val-{idx}</td></tr>'
        for idx in range(60)
    )
    table_html = (
        "<table>"
        "<thead>"
        '<tr><th>Item</th><th colspan="2">2024</th></tr>'
        "<tr><th>Item</th><th>Q1</th><th>Q2</th></tr>"
        "</thead>"
        f"<tbody>{body_rows}</tbody>"
        "</table>"
    )
    parts = compose_evidence_parts(
        {
            "document_id": "doc_flat",
            "chunk_id": "table_flat",
            "chunk_type": "table",
            "content": table_html,
            "chunk_metadata": {
                "header_row_count": 2,
                "row_header_col_count": 1,
                "column_headers": ["Item", "2024-->Q1", "2024-->Q2"],
            },
        },
        {},
        query="Row-55",
    )
    text = "".join(part["text"] for part in parts if part["type"] == "text")
    assert "<th>2024--&gt;Q1</th>" in text
    assert "<th>2024--&gt;Q2</th>" in text
    assert "Val-55" in text


@pytest.mark.asyncio
async def test_queried_tables_takes_precedence_over_classic_query_projection() -> None:
    html = _build_synthetic_catalog_html(total_rows=100, unique_row_index=95)
    prequeried = "<table><tr><th>Product</th></tr><tr><td>AgentSelected-1</td></tr></table>"
    assembled = await assemble_retrieval_results(
        rows=[
            {
                "document_id": "doc_agent",
                "job_result_id": "rev_1",
                "source_file_name": "catalog.csv",
                "section_path": "Root",
                "chunk_id": "table_agent_1",
                "chunk_type": "table",
                "sort_order": 1,
                "content": html,
            }
        ],
        exclude_document_ids=[],
        exclude_sections=[],
        queried_tables={("doc_agent", "table_agent_1"): prequeried},
        query="HeliosCryo-995 requirements",
        include_images=False,
    )
    text = "".join(p["text"] for p in assembled[0]["composed"] if p["type"] == "text")
    assert "AgentSelected-1" in text
    assert "HeliosCryo-995" not in text
    assert "Table excerpt:" not in text

