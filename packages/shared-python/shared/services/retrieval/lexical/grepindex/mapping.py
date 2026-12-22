"""One position per word or character, including literal punctuation and spaces."""


class GrepMapping:
    VERSION: str = "grep-v2"
    TOKENIZER_VERSION: str = "word-tokens-v1"
    COMPATIBILITY_VERSION: str = "unicode-default-casefold-v1"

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
                "type": "text", "analyzer": "whitespace", "norms": False,
                "fields": {"count": {"type": "token_count", "analyzer": "whitespace", "index": False}},
            },
            "characters": {
                "type": "text", "analyzer": "literal", "norms": False,
                "fields": {"count": {"type": "token_count", "analyzer": "literal", "index": False}},
            },
        })
        return {
            "settings": {
                "number_of_shards": 1,
                "number_of_replicas": 0,
                "analysis": {
                    "tokenizer": {"character": {
                        "type": "ngram", "min_gram": 1, "max_gram": 1, "token_chars": [],
                    }},
                    "analyzer": {"literal": {"type": "custom", "tokenizer": "character"}},
                },
            },
            "mappings": {
                "dynamic": "strict",
                "_meta": cls.buildMetadata(),
                "_source": {"excludes": ["words", "characters"]},
                "properties": properties,
            },
        }
