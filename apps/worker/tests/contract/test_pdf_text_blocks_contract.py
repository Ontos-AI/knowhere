"""The text scan reads the same text blocks PyMuPDF's ``dict`` output holds."""

from __future__ import annotations

from typing import Any

import pymupdf

from app.services.document_agent.pdf_text import _pymupdf_text_blocks


def _dict_text_blocks(page: Any, *, flags: int) -> list[list[list[dict[str, Any]]]]:
    return [
        [line["spans"] for line in block["lines"]]
        for block in page.get_text("dict", flags=flags)["blocks"]
        if block["type"] == 0
    ]


def _page_with_image_between_words() -> pymupdf.Document:
    doc = pymupdf.open()
    page = doc.new_page(width=300, height=400)
    image = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 64, 64), False)
    image.set_rect(image.irect, (128,))
    page.insert_text((20, 100), "Left words", fontsize=10)
    page.insert_image(pymupdf.Rect(90, 85, 150, 105), pixmap=image)
    page.insert_text((155, 100), "right words", fontsize=10)
    return doc


def test_text_blocks_match_dict_output_and_keep_image_segmentation() -> None:
    page = _page_with_image_between_words()[0]
    with_images = _dict_text_blocks(page, flags=pymupdf.TEXTFLAGS_DICT)
    without_images = _dict_text_blocks(
        page, flags=pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES
    )

    # The image splits the words into two blocks only while images take part
    # in segmentation, so equality below also proves they still do.
    assert with_images != without_images
    assert _pymupdf_text_blocks(page) == with_images
