"""Path and content rankings fuse by equal-weight reciprocal rank (1 / rank)."""

from __future__ import annotations

import pytest

from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.searchplan import NativeSearchPlan
from shared.services.retrieval.lexical.unit import LexicalUnit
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


def _channel(*unit_ids: str, unpublished: str | None = None) -> dict[str, object]:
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
                    "buildId": "unpublished" if unit_id == unpublished else "build",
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


def test_native_fusion_projects_only_winners_after_scoring_both_channels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    validated: list[object] = []
    validate = LexicalUnit.model_validate

    def project(value: object) -> LexicalUnit:
        validated.append(value)
        return validate(value)

    monkeypatch.setattr(LexicalUnit, "model_validate", staticmethod(project))
    hits = NativeSearchPlan.fuseChannels(
        (_channel("z", "both", "tail"), _channel("a", "both", "other")),
        buildIds=("build",),
        limit=2,
    )

    assert [(hit.unit.unitId, hit.pathRank, hit.contentRank) for hit in hits] == [
        ("a", None, 0), ("both", 1, 1),
    ]
    assert [hit.score for hit in hits] == [1.0, 1.0]
    assert len(validated) <= len(hits)


def test_native_fusion_rejects_an_out_of_scope_hit_below_the_cutoff() -> None:
    channel = _channel("winner", "tail", unpublished="tail")
    with pytest.raises(LexicalIndexError, match="published build scope"):
        NativeSearchPlan.fuseChannels(
            (channel, _channel("winner")), buildIds=("build",), limit=1
        )
