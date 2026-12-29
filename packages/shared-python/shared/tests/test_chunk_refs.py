"""Unit tests for shared.utils.chunk_refs."""
from shared.utils.chunk_refs import extract_chunk_ref_spans, is_chunk_ref


def test_is_chunk_ref_rejects_multiple_or_adjacent_placeholders():
    multi = "[images/first.png] [images/second.png]"
    assert len(extract_chunk_ref_spans(multi)) == 2
    assert is_chunk_ref(multi) is False

    adjacent = "[images/first.png][images/second.png]"
    assert len(extract_chunk_ref_spans(adjacent)) == 2
    assert is_chunk_ref(adjacent) is False


def test_is_chunk_ref_accepts_single_and_bracketed_filename():
    assert is_chunk_ref("[images/chart.png]") is True
    assert is_chunk_ref("  [tables/summary.html]  ") is True
    assert is_chunk_ref("[images/figure[1].png]") is True
    assert is_chunk_ref("text [images/chart.png]") is False
