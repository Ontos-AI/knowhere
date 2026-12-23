"""The VLM check that relates a later TOC to an earlier one: inside one of its entries, a copy of it, or outside it."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

from loguru import logger

from app.services.document_agent.manifest import ToolContext
from app.services.document_agent.structure.anchoring_primitives import toc_range_start
from app.services.document_agent.structure.hierarchy_locator import (
    TitleNode,
    toc_title_tree,
)
from app.services.document_agent.visual import render_pages
from shared.services.ai.model_call import object_schema, parse_json_reply

_LOG_PREFIX = "[profile.toc_pairing]"
# Pages shown before a TOC's first page, to tell which part of the document it opens.
_REFERENCE_PAGES_BEFORE_TOC = 3
_TOC_EXPAND_PNG = re.compile(r"^toc_a\d+_p(\d+)\.png$")
_TOC_ANCHOR_PNG = re.compile(r"^toc_anchor_page_(\d+)\.png$")
_TOC_PAIR_PNG = re.compile(r"^toc_pair_page_(\d+)\.png$")
# A line of the numbered entry list, as the nesting check shows it.
_HOST_LINE = re.compile(r"^\s*(\d+)\.\s*(.+?)\s*$")


@dataclass(frozen=True)
class NestingAnswer:
    inside: bool | None
    """Whether TOC B lies inside TOC A; ``None`` when the model is unsure or did not answer."""
    host_path: tuple[str, ...] = ()
    """Path, in TOC A's title tree, of the entry TOC B is the contents of; set when ``inside``."""
    is_copy: bool = False
    """TOC B lists what TOC A itself lists, again or in another language; ``inside`` is then False."""
    reason: str = ""


class _Entry(NamedTuple):
    """One line of the entry list the nesting check shows."""

    path: tuple[str, ...]
    title: str
    has_children: bool


def _toc_pages_dir(ctx: ToolContext) -> Path:
    return Path(ctx.output_dir or os.path.expanduser("~/.knowhere/_debug_profile")) / (
        "toc_pages"
    )


def _index_existing_toc_pngs(toc_dir: Path) -> dict[int, str]:
    found: dict[int, str] = {}
    if not toc_dir.is_dir():
        return found
    for path in toc_dir.iterdir():
        if not path.is_file():
            continue
        page: int | None = None
        for pattern in (_TOC_EXPAND_PNG, _TOC_ANCHOR_PNG, _TOC_PAIR_PNG):
            matched = pattern.match(path.name)
            if matched:
                page = int(matched.group(1))
                break
        if page is None:
            continue
        found.setdefault(page, str(path))
    return found


def _resolve_toc_page_pngs(ctx: ToolContext, pages: list[int]) -> list[tuple[int, str]]:
    toc_dir = _toc_pages_dir(ctx)
    toc_dir.mkdir(parents=True, exist_ok=True)
    existing = _index_existing_toc_pngs(toc_dir)
    resolved: dict[int, str] = {}
    missing: list[int] = []
    for page in pages:
        png_path = existing.get(page)
        if png_path and os.path.isfile(png_path):
            resolved[page] = png_path
        else:
            missing.append(page)

    if missing:
        dpi = int(ctx.settings.get("toc_png_dpi", "144"))
        rendered = render_pages(
            ctx,
            missing,
            folder_name="toc_pages",
            prefix="toc_pair",
            dpi=dpi,
        )
        for item in rendered:
            if not isinstance(item, dict):
                continue
            page = int(item["page"])
            png_path = str(item.get("png_path") or "")
            if png_path and os.path.isfile(png_path):
                resolved[page] = png_path

    page_pngs: list[tuple[int, str]] = []
    unresolved: list[int] = []
    for page in pages:
        png_path = resolved.get(page)
        if not png_path:
            unresolved.append(page)
            continue
        page_pngs.append((page, png_path))
    if unresolved:
        raise RuntimeError(f"TOC page images missing: {unresolved}")
    return page_pngs


_NESTING_OUTPUT_SCHEMA = object_schema({
    "reason": {"type": "string"},
    "relation": {"enum": ["inside", "copy", "outside", "unsure"]},
    "host_line": {"type": ["string", "null"]},
})


def check_toc_nesting(
    toc_a: dict[str, Any],
    toc_b: dict[str, Any],
    *,
    ctx: ToolContext,
    model: str | None,
) -> NestingAnswer:
    """Return whether ``toc_b``, which comes later in the PDF, lies inside ``toc_a``, and under which entry.

    A TOC B that lists what TOC A itself lists is a copy of it, not inside it.
    The model sees TOC A's entries, TOC B's first page and the pages just
    before it. TOC A's own pages are not shown: its entries say all it lists,
    and a model reading them off a screenshot mixes up neighbouring lines.
    ``inside`` is ``None`` when it is unsure, names no entry of TOC A, names
    one that already has entries under it, or no answer was obtained: the
    caller then leaves TOC B out.
    """
    if not model:
        return NestingAnswer(inside=None, reason="no VLM model configured")

    start_b = toc_range_start(toc_b)
    entries = _entry_paths(toc_title_tree(toc_a))
    if start_b is None or not entries:
        return NestingAnswer(inside=None, reason="missing TOC page range or entries")
    reference_pages = list(range(max(1, start_b - _REFERENCE_PAGES_BEFORE_TOC), start_b))

    try:
        raw = _ask_vlm_about_pages(
            prompt=_build_toc_nesting_prompt(
                first_page_b=start_b,
                reference_pages=reference_pages,
                entries=entries,
            ),
            page_groups=[
                ("Reference", _resolve_toc_page_pngs(ctx, reference_pages)),
                ("TOC B", _resolve_toc_page_pngs(ctx, [start_b])),
            ],
            model=model,
            usage_task="document_agent.toc_nesting_check",
            output_schema=_NESTING_OUTPUT_SCHEMA,
        )
        nesting = _parse_nesting_response(raw, entries)
    except Exception as exc:
        logger.warning("{} VLM nesting check failed: {}", _LOG_PREFIX, exc)
        return NestingAnswer(inside=None, reason=f"VLM nesting check failed: {exc}")
    logger.info(
        "{} VLM nesting check toc_a={} first_page_b={} inside={} copy={} host={}",
        _LOG_PREFIX,
        toc_a.get("toc_range"),
        start_b,
        nesting.inside,
        nesting.is_copy,
        nesting.host_path,
    )
    return nesting


def _entry_paths(
    nodes: list[TitleNode],
    parent: tuple[str, ...] = (),
) -> list[_Entry]:
    """Every entry of a title tree in reading order."""
    entries: list[_Entry] = []
    for node in nodes:
        path = (*parent, node.path_segment)
        entries.append(_Entry(path, node.title, bool(node.children)))
        entries.extend(_entry_paths(node.children, path))
    return entries


def _build_toc_nesting_prompt(
    *,
    first_page_b: int,
    reference_pages: list[int],
    entries: list[_Entry],
) -> str:
    entry_lines = "\n".join(
        f"{number}. {'  ' * (len(entry.path) - 1)}{entry.title}"
        for number, entry in enumerate(entries, start=1)
    )
    reference = (
        f"- Reference pages {reference_pages}: the pages just before TOC B.\n"
        if reference_pages
        else ""
    )
    return (
        "You are a document structure analysis expert.\n"
        "Two Table of Contents regions of the same PDF are given; TOC B comes after TOC A:\n"
        "- TOC A: all its entries, as the numbered list below.\n"
        f"- TOC B: a screenshot of its first page, page {first_page_b}.\n"
        f"{reference}"
        "\n"
        "TOC A entries:\n"
        f"{entry_lines}\n"
        "\n"
        "Work in two steps.\n"
        "1. Name the part of the document that TOC B opens. Read its title from a cover or "
        "divider page among the reference pages, and from the running header and footer of "
        "TOC B's first page and of the reference pages; a part starts where the subject "
        "changes, the pages before it belonging to something else. Check the title against "
        "what TOC B lists.\n"
        "2. Compare it with TOC A: look for that part among the TOC A entries, and see "
        "whether TOC B lists the same content as TOC A itself.\n"
        "\n"
        "Then answer:\n"
        '- relation: "inside" when TOC A has an entry for that part, so everything TOC B '
        "lists lies within that one entry. This holds also when the part is a document of "
        "its own bound into this one, and when TOC B numbers its pages from 1 again. "
        '"copy" when TOC B lists the same content as the whole of TOC A: TOC A again, or '
        'TOC A in another language. "outside" when TOC A has no entry for that part: TOC B '
        'lists content TOC A does not cover. "unsure" when the pages do not show which '
        "part TOC B opens.\n"
        '- host_line: when relation is "inside", the whole line, with its number, of the '
        "TOC A entry whose own title names that part, copied from the numbered list above. "
        "An entry above it that only groups several parts is not the answer when an entry "
        "below it names the part. Count a title as the entry also when it differs only by "
        "a numbering prefix, letter case or spacing. null when relation is not "
        '"inside", or when no single entry can be named.\n'
        "\n"
        "Return strict json (no markdown fences):\n"
        '{"reason": "one short sentence", '
        '"relation": "inside" | "copy" | "outside" | "unsure", '
        '"host_line": "<number>. <entry text>" | null}'
    )


def _parse_nesting_response(
    raw: str,
    entries: list[_Entry],
) -> NestingAnswer:
    data = parse_json_reply(raw)
    if not isinstance(data, dict):
        raise ValueError("TOC nesting VLM response is not a json object")
    relation = data.get("relation")
    reason = str(data.get("reason") or "")
    if relation == "outside":
        return NestingAnswer(inside=False, reason=reason)
    if relation == "copy":
        return NestingAnswer(inside=False, is_copy=True, reason=reason)
    if relation == "unsure":
        return NestingAnswer(inside=None, reason=reason)
    if relation != "inside":
        raise ValueError(f"TOC nesting answer names no known relation: {relation!r}")
    host = _named_entry(entries, data.get("host_line"))
    # TOC B's entries become the host's own, so a host that already has entries cannot take them.
    if host is None or host.has_children:
        return NestingAnswer(inside=None, reason=reason)
    return NestingAnswer(inside=True, host_path=host.path, reason=reason)


def _named_entry(entries: list[_Entry], line: Any) -> _Entry | None:
    """The entry whose list line the model copied: its number, when the text after it is that entry's.

    A model can name the right part and give a neighbouring entry's number or
    text, so a line whose number and text disagree names no entry.
    """
    copied = _HOST_LINE.match(line) if isinstance(line, str) else None
    if copied is None:
        return None
    number = int(copied.group(1))
    if not 1 <= number <= len(entries):
        return None
    entry = entries[number - 1]
    return entry if _same_entry_title(entry.title, copied.group(2)) else None


def _same_entry_title(entry_title: str, answer: str) -> bool:
    """Equal ignoring case and spacing, or one is the other without leading words such as a numbering prefix."""
    entry_text = " ".join(entry_title.split()).casefold()
    answer_text = " ".join(answer.split()).casefold()
    if entry_text == answer_text:
        return True
    longer, shorter = sorted((entry_text, answer_text), key=len, reverse=True)
    return longer.endswith(f" {shorter}")


def _ask_vlm_about_pages(
    *,
    prompt: str,
    page_groups: list[tuple[str, list[tuple[int, str]]]],
    model: str,
    usage_task: str,
    output_schema: dict[str, Any],
) -> str:
    """Send the prompt with each group's page images under its label; return the raw json."""
    from shared.core.config import settings
    from shared.services.ai.model_call import ModelImage, ModelRequest, call_model

    prompt_parts: list[str | ModelImage] = [prompt]
    for label, page_pngs in page_groups:
        for page_num, png_path in page_pngs:
            prompt_parts.extend(
                [f"\n--- {label} page {page_num} ---", ModelImage.from_path(png_path)]
            )

    return call_model(
        ModelRequest(
            usage_task=usage_task,
            channel="vision",
            prompt=prompt_parts,
            model=model,
            temperature=0.0,
            max_tokens=settings.TOC_RELATION_VLM_MAX_TOKENS,
            json_mode=True,
            output_schema=output_schema,
        )
    ).content
