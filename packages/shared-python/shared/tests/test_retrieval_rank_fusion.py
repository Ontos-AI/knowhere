"""Path and content rankings fuse by equal-weight reciprocal rank (1 / rank)."""

from __future__ import annotations

import pytest

from shared.services.retrieval.lexical.searchplan import NativeSearchPlan
from shared.services.retrieval.scoring.knowhere_hybrid import (
    PersistedBm25Stats,
    PersistedScoreCorpus,
    PersistedScoreUnit,
    score_persisted_corpus_many,
)


def _unit(unit_id: str, *, path: int, content: int) -> PersistedScoreUnit:
    return PersistedScoreUnit(
        unit_id=unit_id,
        path_length=4,
        content_length=4,
        path_frequencies={"chart": path} if path else {},
        content_frequencies={"chart": content} if content else {},
    )


def _stats(document_frequency: int) -> PersistedBm25Stats:
    return PersistedBm25Stats(
        document_count=5,
        total_length=20,
        document_frequency={"chart": document_frequency},
        average_idf=1.0,
    )


def test_persisted_scorer_weights_path_and_content_equally() -> None:
    corpus = PersistedScoreCorpus(
        units=[
            _unit("both", path=2, content=2),
            _unit("path-only", path=1, content=0),
            _unit("content-only", path=0, content=1),
            _unit("neither", path=0, content=0),
        ],
        path_stats=_stats(2),
        content_stats=_stats(2),
    )

    scores = score_persisted_corpus_many(corpus, ["chart"])["chart"]

    assert scores == {"both": 2.0, "path-only": 0.5, "content-only": 0.5, "neither": 0.0}


def _channel(*unit_ids: str) -> dict[str, object]:
    return {
        "timed_out": False,
        "_shards": {"failed": 0},
        "hits": {"hits": [
            {
                "_id": unit_id,
                "_score": 1.0,
                "_source": {
                    "documentId": "doc",
                    "revisionId": "revision",
                    "unitId": unit_id,
                    "sectionId": f"section-{unit_id}",
                    "buildId": "build",
                },
            }
            for unit_id in unit_ids
        ]},
    }


def test_native_channels_weight_path_and_content_equally() -> None:
    hits = NativeSearchPlan.fuseChannels(
        (_channel("both", "path-only"), _channel("both", "content-only")),
        buildIds=("build",),
        limit=10,
    )

    scores = {hit.unit.unitId: hit.score for hit in hits}
    assert scores == pytest.approx({"both": 2.0, "path-only": 0.5, "content-only": 0.5})
    assert hits[0].unit.unitId == "both"
