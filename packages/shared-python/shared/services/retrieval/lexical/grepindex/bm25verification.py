"""Search-visible verification without changing the previous release's mapping."""

from shared.services.retrieval.lexical.asyncnative import AsyncOpenSearchLexicalIndex
from shared.services.retrieval.lexical.grepindex.verification import BuildVerification
from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
from shared.services.retrieval.lexical.unit import LexicalUnit


def verifyBm25Build(native: OpenSearchLexicalIndex, *, buildId: str, units: tuple[LexicalUnit, ...]) -> None:
    check: BuildVerification = BuildVerification.forBm25(native.indexName, buildId, units)
    for page in check.getPages():
        check.checkPage(page, native._request("POST", check.path, payload=page.request))


async def verifyBm25BuildAsync(native: AsyncOpenSearchLexicalIndex, *, buildId: str,
                              units: tuple[LexicalUnit, ...]) -> None:
    check: BuildVerification = BuildVerification.forBm25(native.indexName, buildId, units)
    for page in check.getPages():
        check.checkPage(page, await native._request("POST", check.path, payload=page.request))
