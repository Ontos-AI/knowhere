"""Classify internal input failures and later explicit retry eligibility."""

import httpx


class LexicalIndexError(RuntimeError):
    INPUT_TOO_LARGE: str = "INDEXING_INPUT_TOO_LARGE"

    @staticmethod
    def isUnavailableStatus(status: int) -> bool:
        return status in (401, 403, 404, 408, 409, 429, 500, 502, 503, 504)

    def __init__(self, message: str, *, isRetryable: bool = False,
                 hasUnknownOutcome: bool = False, isIndexUnsettled: bool = False,
                 isAdmissionTimeout: bool = False, isIndexClosed: bool = False,
                 isIndexMissing: bool = False, isTimeout: bool = False, isSizeLimit: bool = False) -> None:
        super().__init__(message)
        self.isRetryable: bool = isRetryable
        self.hasUnknownOutcome: bool = hasUnknownOutcome
        self.isIndexUnsettled: bool = isIndexUnsettled
        self.isAdmissionTimeout: bool = isAdmissionTimeout
        self.isIndexClosed: bool = isIndexClosed
        self.isIndexMissing: bool = isIndexMissing
        self.isTimeout: bool = isTimeout
        self.isSizeLimit: bool = isSizeLimit

    @property
    def isTransportTimeout(self) -> bool:
        return isinstance(self.__cause__, httpx.TimeoutException)

    @classmethod
    def createAdmissionTimeout(cls) -> "LexicalIndexError":
        return cls("Native index admission timed out", isRetryable=True, isAdmissionTimeout=True)

    def getIndexingFailureCode(self) -> str:
        if self.isTimeout:
            return "DEADLINE_EXCEEDED"
        if self.isRetryable:
            return "UNAVAILABLE"
        return self.INPUT_TOO_LARGE if self.isSizeLimit else "INTERNAL_ERROR"

    @classmethod
    def fromHttpResponse(cls, response: httpx.Response) -> "LexicalIndexError":
        kind: object = None
        try:
            payload: object = response.json()
            details: object = payload.get("error") if isinstance(payload, dict) else None
            kind = details.get("type") if isinstance(details, dict) else None
        except ValueError:
            pass
        isClosed: bool = kind == "index_closed_exception"
        return cls(f"Native lexical operation failed with HTTP {response.status_code}",
            isRetryable=isClosed or cls.isUnavailableStatus(response.status_code),
            isIndexClosed=isClosed, isIndexMissing=kind == "index_not_found_exception")
