"""Search completion checks shared by activation, coverage and both readers."""

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from shared.services.retrieval.lexical.error import LexicalIndexError


class _Shards(BaseModel):
    model_config = ConfigDict(strict=True)
    total: int
    successful: int
    failed: int
    skipped: int = 0


class _Total(BaseModel):
    model_config = ConfigDict(strict=True)
    relation: str
    value: int = Field(ge=0)


class _Hit(BaseModel):
    model_config = ConfigDict(strict=True)
    index: str = Field(alias="_index")
    identity: str = Field(alias="_id")
    source: dict[str, object] = Field(alias="_source")
    sort: list[str | int]
    fields: dict[str, list[str | int]] = Field(default_factory=dict)
    matched_queries: list[str] = Field(default_factory=list)


class _Hits(BaseModel):
    model_config = ConfigDict(strict=True)
    total: _Total
    hits: list[_Hit]


class SearchResponse(BaseModel):
    model_config = ConfigDict(strict=True)
    hits: _Hits
    timed_out: bool
    terminated_early: bool = False
    aggregations: dict[str, object] = Field(default_factory=dict)
    pit_id: str | None = Field(default=None, min_length=1)

    @staticmethod
    def checkShards(body: object) -> None:
        try:
            shards: _Shards = _Shards.model_validate(
                body.get("_shards") if isinstance(body, dict) else None
            )
        except ValidationError:
            raise LexicalIndexError("Invalid OpenSearch shard response", isRetryable=True) from None
        # Both mappings have exactly one primary shard.
        if shards.total != 1 or shards.successful != 1 or shards.failed or shards.skipped:
            raise LexicalIndexError("OpenSearch did not cover the expected shard", isRetryable=True)

    @classmethod
    def decode(cls, body: object) -> "SearchResponse":
        cls.checkShards(body)
        try:
            result: SearchResponse = cls.model_validate(body)
        except ValidationError:
            raise LexicalIndexError("Invalid OpenSearch result page", isRetryable=True) from None
        if result.timed_out or result.terminated_early or result.hits.total.relation != "eq":
            raise LexicalIndexError("Incomplete OpenSearch results", isRetryable=True,
                                    isTimeout=result.timed_out)
        return result
