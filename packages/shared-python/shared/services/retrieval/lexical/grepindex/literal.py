"""Unicode default case folding for literal positions and original snippet spans."""


class GrepLiteral:
    @staticmethod
    def normalize(text: str) -> str:
        return text.casefold()

    @classmethod
    def locate(cls, text: str, normalized: str, term: str) -> tuple[int, int] | None:
        needle: str = cls.normalize(term)
        start: int = normalized.find(needle)
        if start < 0 or not needle:
            return None
        end: int = start + len(needle)
        if len(text) == len(normalized):
            return start, end

        # A single code point can contribute several positions, e.g. ß -> ss.
        # Recover only the first span, without building a per-character array.
        offset: int = 0
        first: int | None = None
        for i, character in enumerate(text):
            offset += len(cls.normalize(character))
            if first is None and offset > start:
                first = i
            if offset >= end and first is not None:
                return first, i + 1
        return None
