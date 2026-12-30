from shared.services.retrieval.lexical.error import LexicalIndexError


class BuildMismatch(LexicalIndexError):
    """A complete native response proves that a stored build differs from its source."""
