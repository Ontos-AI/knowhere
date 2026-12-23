"""Prompts for one-shot coarse document profiling."""

from app.services.document_parser.profiling.domain_taxonomy import DOMAIN_MENU
from shared.services.ai.model_call import object_schema

COARSE_PROFILE_INSTRUCTIONS = (
    "You are a document profile classifier. Use page-feature statistics "
    "and the provided page screenshots to classify the PDF. "
    "Return strict JSON only with keys: is_scanned, domain_ids, category_label, "
    "routing_category, language, header_y, footer_y. "
    "domain_ids is a non-empty JSON array of integers taken from the numbered "
    "IPTC Media Topics list below. Pick every numbered topic that describes what "
    "the document is about; section titles without a number are not selectable. "
    "Pick the Other entry alone, and only when no listed topic fits. "
    "category_label is a concise semantic document type in at most 5 English words. "
    "is_scanned is true when the pages are images of paper pages (scanned or "
    "photographed) rather than digitally produced pages, whatever kind of "
    "document it is. Decide it from the screenshots and the page measurements "
    "together; a clean scan can look like a digital page. raw_text_length counts "
    "the visible characters in the PDF text layer, invisible_text_length the "
    "characters drawn invisibly (as an OCR layer over a scan usually is), and "
    "image_coverage is the share of the page area covered by embedded images; "
    "doc_stats gives their distribution over all pages. A page is scanned when "
    "its screenshot shows clearly more text than its visible text layer holds "
    "and embedded images cover most of the page. A page whose visible text layer "
    "holds the text its screenshot shows is digitally produced, even if it also "
    "carries large images. Pages that show little text, such as covers, photos "
    "or blank pages, tell little either way. Set is_scanned from the pages that "
    "show text: true when most of them are scanned. "
    "routing_category is the page format, independent of is_scanned, and must "
    "be one of atlas, slides, generic: "
    "atlas when pages are primarily drawing/detail sheets rather than prose; "
    "slides when pages are presentation slides (one slide per page, with a "
    "slide title and short points, charts or visuals laid out on the slide); "
    "generic for every other document. "
    "header_y and footer_y are document-level horizontal content-margin lines "
    "as fractions of page height in [0, 1], origin at the top with y increasing "
    "downward. From the sample pages shown: header_y is the lowest header line "
    "you observe (largest y) when any header is present, otherwise null; "
    "footer_y is the highest footer line you observe (smallest y) when any "
    "footer is present, otherwise null. When both are set, require "
    "header_y < footer_y.\n"
    "Domain list:\n" + DOMAIN_MENU
)

COARSE_PROFILE_OUTPUT_SCHEMA = object_schema({
    "is_scanned": {"type": "boolean"},
    "domain_ids": {"type": "array", "items": {"type": "integer"}},
    "category_label": {"type": "string"},
    "routing_category": {"type": "string", "enum": ["atlas", "slides", "generic"]},
    "language": {"type": "string"},
    "header_y": {"type": ["number", "null"]},
    "footer_y": {"type": ["number", "null"]},
})

__all__ = ["COARSE_PROFILE_INSTRUCTIONS", "COARSE_PROFILE_OUTPUT_SCHEMA"]
