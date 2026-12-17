"""Retrieval configuration settings"""

from pydantic import Field
from pydantic_settings import BaseSettings


class RetrievalConfig(BaseSettings):
    """Retrieval configuration settings"""

    RETRIEVAL_POSTGRES_FTS_CANDIDATE_LIMIT: int = Field(
        default=2000,
        ge=1,
        description=(
            "Maximum rows the Postgres FTS prefilter returns per BM25 channel "
            "before Python BM25 reranking. Larger values trade memory for recall."
        ),
    )
    FINE_READ_COVERAGE_THRESHOLD: float = Field(
        default=2 / 3,
        ge=0,
        lt=1,
        description=(
            "Share of a coarse chapter's pages, or of a sheet group's sheets, "
            "that reads must have returned before Fine starts for it. Fine "
            "starts once the share is above this value."
        ),
    )
