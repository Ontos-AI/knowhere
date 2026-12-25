"""A wrong contents-list judgement must not remove text from stored documents."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from time import perf_counter
from typing import Any

import pytest
from sqlalchemy import text

from support.worker_parse_contract import WorkerParseContract

_CHUNK_FINAL_TASK_NAME: str = "app.core.tasks.enrichment_tasks.run_chunk_final_enrichment"
_SECTION_TITLES: tuple[str, ...] = ("背景说明", "执行情况", "后续安排", "费用明细", "会议纪要")

# Section sizes and ranges of the documents whose text was judged a contents list.
_TEXT_PARAGRAPH_COUNTS: tuple[int, ...] = (4, 4, 4, 3, 4, 2, 2, 2)
_TEXT_JUDGED_RANGE: tuple[int, int] = (0, 30)
_MARKDOWN_PARAGRAPH_COUNTS: tuple[int, ...] = (3, 4, 4, 4, 5, 2, 3, 4, 5, 2, 4, 4)
_MARKDOWN_JUDGED_RANGES: tuple[tuple[int, int], ...] = ((1, 47), (1, 44))

JudgeRange = Callable[[tuple[int, int]], None]


@pytest.fixture
def judge_range(
    worker_contract_environment: None, monkeypatch: pytest.MonkeyPatch
) -> JudgeRange:
    """Replace the model at its client: it returns the given contents range."""
    from shared.services.ai.openai_compatible_client_sync import (
        OpenAICompatibleClientSync,
    )

    judged: list[tuple[int, int]] = []

    def complete(
        _client: object, messages: object, *_arguments: object, **_options: object
    ) -> tuple[str, dict[str, int]]:
        return _answer_prompt(json.dumps(messages, ensure_ascii=False), judged[-1]), {}

    monkeypatch.setattr(OpenAICompatibleClientSync, "chat_completion_with_usage", complete)
    return judged.append


def _answer_prompt(prompt: str, judged_range: tuple[int, int]) -> str:
    if "end positions of the table of contents" in prompt:
        start, end = judged_range
        return json.dumps({"toc_start": start, "toc_end": end, "confidence": "medium"})
    rows: list[tuple[int, str]] = [
        (int(row_id), title.strip())
        for row_id, title in re.findall(r"\| *(\d+) *\| *([^|]+?) *\|", prompt)
    ]
    if "This is a Table of Contents (TOC), NOT body text" in prompt:
        return json.dumps(
            [{"id": row_id, "level": _get_chapter_level(title)} for row_id, title in rows]
        )
    if "CONFIRMED Structure: Table of Contents" not in prompt:
        return "[]"
    # Assign levels only to headings that the contents list names.
    listed: list[tuple[str, int]] = [
        (title.strip(), int(level))
        for title, level in re.findall(r"\| *\d+ *\| *([^|]+?) *\| *(\d) *\|", prompt)
    ]
    return json.dumps(
        [
            {"id": row_id, "level": level}
            for row_id, candidate in rows
            for title, level in listed
            if candidate != title and candidate in title
        ]
    )


def _get_chapter_level(title: str) -> int:
    return 2 if "节" in title else 1


def _build_paragraph(section: int, position: int) -> str:
    sentence: str = f"第{section}部分第{position}段记录了本季度项目的进展，并说明了后续的人员和预算安排。"
    return sentence * 5


def _build_sections(paragraph_counts: Sequence[int], heading_mark: str) -> list[str]:
    lines: list[str] = []
    for section, paragraph_count in enumerate(paragraph_counts, start=1):
        title: str = _SECTION_TITLES[section % len(_SECTION_TITLES)]
        lines.append(f"{heading_mark}第{section}节 {title}")
        lines += [_build_paragraph(section, index) for index in range(paragraph_count)]
    return lines


def _create_job(
    tmp_path: Path,
    file_name: str,
    lines: Sequence[str],
    *,
    ingestion_mode: str = "full",
    smart_title_parse: bool = False,
) -> tuple[WorkerParseContract, str, str]:
    contract = WorkerParseContract.create()
    source: Path = tmp_path / file_name
    source.write_text("\n".join(lines) + "\n", encoding="utf-8")
    job: dict[str, Any] = contract.create_file_job(
        source_file_name=file_name,
        extra_metadata={
            "parse_track": "chunk",
            "ingestion_mode": ingestion_mode,
            "parsing_params": {
                "doc_type": "auto",
                "smart_title_parse": smart_title_parse,
                "summary_image": False,
                "summary_table": False,
                "summary_txt": False,
            },
        },
    )
    contract.upload_source_file(local_file_path=source, s3_key=job["s3_key"])
    return contract, job["job_id"], job["user_id"]


def _parse_document(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    file_name: str,
    lines: Sequence[str],
    **job_options: Any,
) -> tuple[WorkerParseContract, dict[str, Any]]:
    contract, job_id, user_id = _create_job(tmp_path, file_name, lines, **job_options)
    contract.use_workspace_root(monkeypatch, tmp_path)
    contract.use_billing(monkeypatch, is_enabled=False)
    task = contract.enqueue_parse_task(job_id=job_id, user_id=user_id)
    assert task.successful(), task.traceback
    return contract, contract.observe_successful_job(job_id)


def _list_missing_lines(
    lines: Sequence[str], chunks: Sequence[Mapping[str, Any]]
) -> list[str]:
    """Return source lines stored neither as text nor as a section heading."""
    stored: str = "\n".join(
        f"{chunk['source_chunk_path']}\n{chunk['content'] or ''}" for chunk in chunks
    )
    return [line for line in lines if line.lstrip("# ").strip() not in stored]


def _list_text_lines(chunks: Sequence[Mapping[str, Any]]) -> list[str]:
    return [line for chunk in chunks for line in str(chunk["content"] or "").splitlines()]


def _find_section_path(chunks: Sequence[Mapping[str, Any]], content: str) -> str:
    return next(
        str(chunk["source_chunk_path"])
        for chunk in chunks
        if content in str(chunk["content"])
    )


@pytest.mark.parametrize(
    ("file_name", "lines", "judged"),
    [
        ("report.txt", _build_sections(_TEXT_PARAGRAPH_COUNTS, ""), _TEXT_JUDGED_RANGE),
        *(
            (
                "report.md",
                ["# 工作文件", *_build_sections(_MARKDOWN_PARAGRAPH_COUNTS, "## ")],
                judged,
            )
            for judged in _MARKDOWN_JUDGED_RANGES
        ),
    ],
    ids=["txt", "markdown-47", "markdown-44"],
)
def test_body_judged_as_contents_list_is_stored_whole(
    judge_range: JudgeRange,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    file_name: str,
    lines: list[str],
    judged: tuple[int, int],
) -> None:
    judge_range(judged)

    _, observed = _parse_document(monkeypatch, tmp_path, file_name, lines)

    chunks: Sequence[Mapping[str, Any]] = observed["document_chunks"]
    assert _list_missing_lines(lines, chunks) == []
    assert "第2节" in _find_section_path(chunks, _build_paragraph(2, 0))


def test_html_body_judged_as_contents_list_is_stored_whole(
    judge_range: JudgeRange, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    lines: list[str] = _build_sections(_MARKDOWN_PARAGRAPH_COUNTS, "")
    markup: list[str] = [
        f"<h2>{line}</h2>" if len(line) < 20 else f"<p>{line}</p>" for line in lines
    ]
    judge_range((0, 30))

    _, observed = _parse_document(
        monkeypatch,
        tmp_path,
        "report.html",
        ["<html><body>", *markup, "</body></html>"],
    )

    assert _list_missing_lines(lines, observed["document_chunks"]) == []


def test_an_overlong_line_in_a_judged_range_does_not_stall_the_worker(
    judge_range: JudgeRange, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Reading a line as an entry takes more than linear time, so its length is limited."""
    padded: str = f"开始{' ' * 100_000}结束"
    lines: list[str] = _build_sections(_TEXT_PARAGRAPH_COUNTS, "")
    lines.insert(2, padded)
    judge_range(_TEXT_JUDGED_RANGE)

    started: float = perf_counter()
    _, observed = _parse_document(monkeypatch, tmp_path, "report.txt", lines)

    # Reading this line as an entry takes about two minutes each time.
    assert perf_counter() - started < 60
    kept: list[str] = [line for line in lines if line != padded]
    assert _list_missing_lines(kept, observed["document_chunks"]) == []


def test_progressive_document_stays_whole_after_refinement(
    judge_range: JudgeRange, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    lines: list[str] = [
        "# 工作文件",
        *_build_sections(_MARKDOWN_PARAGRAPH_COUNTS, "## "),
    ]
    judge_range(_MARKDOWN_JUDGED_RANGES[0])
    contract, baseline = _parse_document(
        monkeypatch, tmp_path, "report.md", lines, ingestion_mode="progressive"
    )
    assert _list_missing_lines(lines[1:], baseline["document_chunks"]) == []

    _refine_document(contract, str(baseline["result"]["id"]))

    refined: dict[str, Any] = contract.observe_successful_job(
        _get_job_id(contract, str(baseline["result"]["id"]))
    )
    state: dict[str, Any] = refined["result"]["document_metadata"]["progressive"]
    assert state["enhancement"]["status"] == "complete"
    assert _list_missing_lines(lines, refined["document_chunks"]) == []


def _refine_document(contract: WorkerParseContract, job_result_id: str) -> None:
    """Run the task that a retrieval hit queues for a progressive document."""
    import importlib

    from shared.core.celery_app import get_celery_app

    celery_app = get_celery_app()
    celery_app.tasks.pop(_CHUNK_FINAL_TASK_NAME, None)
    importlib.import_module("app.core.tasks.enrichment_tasks")
    task = celery_app.signature(_CHUNK_FINAL_TASK_NAME, args=[job_result_id]).apply_async()
    assert task.successful(), task.traceback
    assert task.result["status"] == "success"


def _get_job_id(contract: WorkerParseContract, job_result_id: str) -> str:
    with contract.engine.connect() as connection:
        return str(
            connection.execute(
                text("SELECT job_id FROM job_results WHERE id = :id"), {"id": job_result_id}
            ).scalar_one()
        )


_BODY: tuple[str, ...] = (
    "第一章 适用范围",
    "第1节 术语定义",
    _build_paragraph(1, 1),
    "第2节 职责分工",
    _build_paragraph(1, 2),
    "第二章 验收流程",
    "第3节 资料移交",
    _build_paragraph(2, 1),
    "第4节 现场检查",
    _build_paragraph(2, 2),
)
_LISTED: tuple[str, ...] = tuple(line for line in _BODY if len(line) < 20)


@pytest.mark.parametrize("file_name", ["manual.txt", "manual.md"])
@pytest.mark.parametrize(
    ("contents_title", "page_separator"),
    [([], " ........ "), (["目录"], " ")],
    ids=["without-keyword", "with-keyword"],
)
def test_contents_list_sets_headings_and_keeps_the_entry_the_body_lacks(
    judge_range: JudgeRange,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    file_name: str,
    contents_title: list[str],
    page_separator: str,
) -> None:
    entries: list[str] = [
        f"{title}{page_separator}{page}" for page, title in enumerate(_LISTED, start=1)
    ]
    unmatched_entry: str = f"附录 验收清单{page_separator}9"
    contents: list[str] = [*contents_title, *entries, unmatched_entry]
    lines: list[str] = [*contents, *_BODY]
    judge_range((0, len(contents) - 1))

    _, observed = _parse_document(
        monkeypatch, tmp_path, file_name, lines, smart_title_parse=True
    )

    chunks: Sequence[Mapping[str, Any]] = observed["document_chunks"]
    assert _list_missing_lines([*_BODY, unmatched_entry], chunks) == []
    assert set(_list_text_lines(chunks)).isdisjoint([*contents_title, *entries])
    assert _find_section_path(chunks, _build_paragraph(2, 2)).endswith(
        "第二章 验收流程/第4节 现场检查"
    )


@pytest.mark.parametrize("contents_title", [[], ["# 目录"]], ids=["untitled", "titled"])
def test_range_past_a_contents_list_keeps_the_body(
    judge_range: JudgeRange,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    contents_title: list[str],
) -> None:
    entries: list[str] = [f"- [{title}](#section-{title})" for title in _LISTED]
    body: list[str] = [f"## {line}" if line in _LISTED else line for line in _BODY]
    lines: list[str] = [*contents_title, *entries, *body]
    judge_range((0, len(lines) - 3))

    _, observed = _parse_document(
        monkeypatch, tmp_path, "manual.md", lines, smart_title_parse=True
    )

    chunks: Sequence[Mapping[str, Any]] = observed["document_chunks"]
    assert _list_missing_lines(_BODY, chunks) == []
    assert set(_list_text_lines(chunks)).isdisjoint(entries)
    assert _find_section_path(chunks, _build_paragraph(1, 1)).endswith(
        "第一章 适用范围/第1节 术语定义"
    )


@pytest.mark.parametrize(
    "opening",
    [["产品销售额 50", "运营总成本 100"], ["第一周", "产品销售额", "运营总成本", "第二周"]],
    ids=["figures", "labels"],
)
def test_lines_named_like_later_sections_are_kept(
    judge_range: JudgeRange,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    opening: list[str],
) -> None:
    lines: list[str] = [
        *opening,
        "产品销售额",
        _build_paragraph(1, 1),
        "运营总成本",
        _build_paragraph(2, 1),
    ]
    judge_range((0, len(opening) - 1))

    _, observed = _parse_document(monkeypatch, tmp_path, "summary.txt", lines)

    chunks: Sequence[Mapping[str, Any]] = observed["document_chunks"]
    assert _list_text_lines(chunks) == lines


def test_contents_list_with_other_wording_than_the_body_is_kept(
    judge_range: JudgeRange, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    lines: list[str] = ["目录", "第一章 总则 1", "第二章 细则 3", *_BODY]
    judge_range((0, 6))

    _, observed = _parse_document(monkeypatch, tmp_path, "manual.txt", lines)

    chunks: Sequence[Mapping[str, Any]] = observed["document_chunks"]
    assert _list_missing_lines(lines, chunks) == []
    assert "第2节" in _find_section_path(chunks, _build_paragraph(1, 2))
