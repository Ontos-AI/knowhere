"""Match a frozen BM25 publication receipt while streaming restored units."""

from hashlib import sha256

from shared.services.retrieval.lexical.unit import LexicalUnit


class Bm25Digest:
    def __init__(self) -> None:
        self._digest = sha256()

    def addUnit(self, unit: LexicalUnit) -> None:
        """Supply units in ascending unit ID order, as in native verification."""
        self._digest.update(unit.model_dump_json().encode())
        self._digest.update(b"\n")

    def getHash(self) -> str:
        return self._digest.hexdigest()

    @classmethod
    def hashUnits(cls, units: tuple[LexicalUnit, ...]) -> str:
        digest: Bm25Digest = cls()
        for unit in sorted(units, key=lambda item: item.unitId):
            digest.addUnit(unit)
        return digest.getHash()
