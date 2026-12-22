"""One position per word or character, including literal punctuation and spaces."""


class GrepMapping:
    VERSION: str = "grep-v1"
    TOKENIZER_VERSION: str = "word-tokens-v1"
    COMPATIBILITY_VERSION: str = "ascii-cjk-pg-lower-v1"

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
            "needsVerification": {"type": "boolean"},
            "words": {"type": "text", "analyzer": "whitespace", "norms": False},
            "characters": {"type": "text", "analyzer": "literal", "norms": False},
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
