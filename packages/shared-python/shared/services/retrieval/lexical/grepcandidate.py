"""Freeze both contributions before preparing the durable publication receipt."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from uuid import uuid4

from shared.services.retrieval.lexical.grepindex.build import GrepBuild
from shared.services.retrieval.lexical.grepindex.compiler import GrepCompiler
from shared.services.retrieval.lexical.grepindex.row import GrepRow
from shared.services.retrieval.lexical.grepindex.version import GrepRowVersion
from shared.services.retrieval.lexical.grepinput import GrepSource
from shared.services.retrieval.lexical.unit import LexicalUnit


@dataclass(frozen=True)
class GrepCandidate:
    source: GrepSource
    versions: tuple[GrepRowVersion, ...]
    build: GrepBuild
    bm25Hash: str
    bm25Count: int

    @classmethod
    def compile(cls, source: GrepSource, rows: tuple[GrepRow, ...],
                units: tuple[LexicalUnit, ...]) -> GrepCandidate:
        build: GrepBuild = GrepCompiler.compileBuild(
            scope=source.scope, documentId=source.documentId, revisionId=source.revisionId,
            buildId=str(uuid4()), rows=rows,
        )
        digest = sha256()
        for unit in sorted(units, key=lambda item: item.unitId):
            digest.update(unit.model_dump_json().encode())
            digest.update(b"\n")
        versions: tuple[GrepRowVersion, ...] = tuple(GrepRowVersion.capture(row) for row in rows)
        return cls(source, versions, build, digest.hexdigest(), len(units))
