from __future__ import annotations

import os

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

from app.services.document_parser.formats.text.parser import divide_long_contents


def test_divide_long_contents_returns_empty_for_empty_input() -> None:
    sublists, count = divide_long_contents([], max_threshold=100, min_threshold=20)
    assert sublists == []
    assert count == 0


def test_divide_long_contents_does_not_emit_empty_leading_sublist_for_oversized_first_item() -> None:
    oversized = "a" * 250
    sublists, count = divide_long_contents(
        [oversized], max_threshold=100, min_threshold=20
    )
    assert sublists == [[oversized]]
    assert count == 1


def test_divide_long_contents_splits_multiple_oversized_items_without_empty_parts() -> None:
    first = "a" * 150
    second = "b" * 150
    sublists, count = divide_long_contents(
        [first, second], max_threshold=100, min_threshold=20
    )
    assert sublists == [[first], [second]]
    assert count == 2


def test_divide_long_contents_merges_short_trailing_sublist() -> None:
    first = "a" * 80
    second = "b" * 80
    tail = "c" * 10
    sublists, count = divide_long_contents(
        [first, second, tail], max_threshold=100, min_threshold=20
    )
    assert sublists == [[first], [second, tail]]
    assert count == 2
