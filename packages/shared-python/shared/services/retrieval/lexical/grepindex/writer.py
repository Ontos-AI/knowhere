"""Worker publication of immutable candidates in an admitted private grep index."""

from collections.abc import Callable

from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
from shared.services.retrieval.lexical.grepindex.bulk import GrepBulk
from shared.services.retrieval.lexical.grepindex.identity import GrepIdentity
from shared.services.retrieval.lexical.grepindex.response import SearchResponse
from shared.services.retrieval.lexical.grepindex.verification import BuildVerification
from shared.services.retrieval.lexical.grepindex.build import GrepBuild


class GrepWriter:
    def __init__(self, native: OpenSearchLexicalIndex, *, indexUuid: str,
                 maximumBulkBytes: int = 4 * 1024 * 1024) -> None:
        self._native: OpenSearchLexicalIndex = native
        self._bulk: GrepBulk = GrepBulk(native.indexName, indexUuid, maximumBulkBytes)

    def writeBuild(self, build: GrepBuild, *,
                   beforeBatch: Callable[[], None] | None = None) -> None:
        self._bulk.checkIdentity(self._native.getIndexUuid())
        for batch in self._bulk.createRequests(build):
            if beforeBatch is not None:
                beforeBatch()
            response: object = self._native._request(
                "POST", f"/{self._native.indexName}/_bulk?refresh=false", textBody=batch.textBody,
            )
            self._bulk.checkItems(batch, response)
        SearchResponse.checkShards(self._native._request("POST", f"/{self._native.indexName}/_refresh"))
        self.verifyBuild(build)

    def verifyBuild(self, build: GrepBuild) -> None:
        check: BuildVerification = BuildVerification.forGrep(
            self._native.indexName, build, maximumBytes=self._bulk.maximumBytes,
        )
        for page in check.getPages():
            check.checkPage(page, self._native._request("POST", check.path, payload=page.request))
        name = self._native.indexName
        configuration = self._native._request("GET", GrepIdentity.getAnalysisPath(name))
        self._bulk.checkIdentity(GrepIdentity.getVerifiedUuid(name, configuration))

    def deleteBuild(self, buildId: str) -> bool:
        self._bulk.checkIdentity(self._native.getIndexUuid())
        response: object = self._native._request(
            "POST", f"/{self._native.indexName}/_delete_by_query?refresh=true",
            payload=self._bulk.getDeleteQuery(buildId),
        )
        if not self._bulk.isDeleted(response):
            return False
        remaining: object = self._native._request(
            "POST", f"/{self._native.indexName}/_search?allow_partial_search_results=false",
            payload=self._bulk.getRemainingQuery(buildId),
        )
        return self._bulk.verifyDeletion(remaining, self._native.getIndexUuid())
