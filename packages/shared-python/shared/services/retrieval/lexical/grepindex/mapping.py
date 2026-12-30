"""Positioned words, characters and overlapping trigrams for exact grep."""


class GrepMapping:
    VERSION: str = "grep-v4"
    TOKENIZER_VERSION: str = "word-tokens-v1"
    COMPATIBILITY_VERSION: str = "unicode-default-casefold-v1"
    TRIGRAM_SIZE: int = 3
    TRIGRAM_FIELD: str = "characters.trigrams"
    TRIGRAM_COUNT_FIELD: str = "characters.trigramCount"

    @classmethod
    def getPhraseField(cls, phrase: str, *, wholeWord: bool) -> str:
        if wholeWord:
            return "words"
        # Case folding can expand one original character into several positions.
        return cls.TRIGRAM_FIELD if len(phrase) >= cls.TRIGRAM_SIZE else "characters"

    @classmethod
    def buildFilters(cls, scope: str) -> list[dict[str, object]]:
        """Select the rows of one namespace that public reads understand.

        Keep more than one clause. OpenSearch counts a lone term query without
        collecting it and then reports ``terminated_early`` for complete buckets.
        """
        return [{"term": {name: value}} for name, value in {"scope": scope, **cls.buildMetadata()}.items()]

    @classmethod
    def buildMetadata(cls) -> dict[str, str]:
        return {
            "version": cls.VERSION,
            "tokenizerVersion": cls.TOKENIZER_VERSION,
            "compatibilityVersion": cls.COMPATIBILITY_VERSION,
        }

    @classmethod
    def buildIndexPayload(cls) -> dict[str, object]:
        properties: dict[str, object] = {
            field: {"type": "keyword"}
            for field in (
                "scope", "documentId", "revisionId", "buildId", "binding",
                "rowId", "chunkId", "chunkType", "sectionId", "digest",
                *cls.buildMetadata(),
            )
        }
        properties.update({
            "sortOrder": {"type": "integer"},
            "textBytes": {"type": "integer"},
            "words": {
                "type": "text", "analyzer": "whitespace", "norms": False, "store": True,
                "fields": {"count": {"type": "token_count", "analyzer": "whitespace", "index": False}},
            },
            "characters": {
                "type": "text", "analyzer": "literal", "norms": False, "store": True,
                "fields": {
                    "count": {"type": "token_count", "analyzer": "literal", "index": False},
                    "trigrams": {
                        "type": "text", "analyzer": "trigram", "index_options": "positions", "norms": False,
                    },
                    "trigramCount": {"type": "token_count", "analyzer": "trigram", "index": False},
                },
            },
        })
        return {
            "settings": {
                "number_of_shards": 1,
                "number_of_replicas": 0,
                "analysis": {
                    "tokenizer": {
                        "character": {"type": "ngram", "min_gram": 1, "max_gram": 1, "token_chars": []},
                        "trigram": {
                            "type": "ngram", "min_gram": cls.TRIGRAM_SIZE, "max_gram": cls.TRIGRAM_SIZE,
                            "token_chars": [],
                        },
                    },
                    "analyzer": {
                        "literal": {"type": "custom", "tokenizer": "character"},
                        "trigram": {"type": "custom", "tokenizer": "trigram"},
                    },
                },
            },
            "mappings": {
                "dynamic": "strict",
                "_meta": cls.buildMetadata(),
                "_source": {"excludes": ["words", "characters"]},
                "properties": properties,
            },
        }
