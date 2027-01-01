from __future__ import annotations

from typing import Any

from shared.core.retrieval_timing import measure_stage
from shared.services.ai.embedding import resolve_embedding_model
from shared.services.retrieval.hydration.assets import enrich_rows_with_retrieval_asset_url
from shared.services.retrieval.hydration.row_utils import (
    PUBLIC_RESULT_FIELDS,
    PUBLIC_SOURCE_FIELDS,
)


def to_public_source(row: dict[str, Any]) -> dict[str, Any]:
    return {field: row[field] for field in PUBLIC_SOURCE_FIELDS if field in row}


async def enrich_referenced_chunks_with_asset_url(refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return await enrich_rows_with_retrieval_asset_url(
        refs,
        log_context='referenced chunk',
    )


@measure_stage("projection")
async def project_public_retrieval_response(
    response: dict[str, Any], *, include_page_asset_urls: bool = True
) -> dict[str, Any]:
    public_response = {
        'namespace': response.get('namespace'),
        'query': response.get('query'),
        'router_used': response.get('router_used'),
        'evidence': response.get('evidence') or [],
        'evidence_text': response.get('evidence_text') or '',
        'answer_text': '',
        'referenced_chunks': response.get('referenced_chunks') or [],
        'results': [],
    }

    if response.get('stop_reason') is not None:
        public_response['stop_reason'] = response['stop_reason']
    if response.get('failure_reason') is not None:
        public_response['failure_reason'] = response['failure_reason']
    if response.get('decision_trace') is not None:
        public_response['decision_trace'] = response['decision_trace']
    if response.get('router_decision') is not None:
        public_response['router_decision'] = response['router_decision']

    projected_rows = await enrich_rows_with_retrieval_asset_url(
        response.get('results', []),
        log_context='retrieval result',
        include_page_asset_urls=include_page_asset_urls,
    )
    public_results: list[dict[str, Any]] = []
    for row in projected_rows:
        public_row: dict[str, Any] = {}
        for field in PUBLIC_RESULT_FIELDS:
            if field in row:
                public_row[field] = row[field]
        metadata = row.get('metadata')
        if not isinstance(metadata, dict):
            metadata = row.get('chunk_metadata')
        if isinstance(metadata, dict):
            public_row['metadata'] = metadata
        public_row['source'] = to_public_source(row)
        public_results.append(public_row)

    public_response['results'] = public_results
    if any('page_similarity' in row for row in public_results):
        # Names the embedding model that produced every ``page_similarity``.
        public_response['page_embedding_model'] = resolve_embedding_model()
    return public_response
