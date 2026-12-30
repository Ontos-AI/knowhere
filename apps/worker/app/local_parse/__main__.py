"""``python -m app.local_parse <stage> --source <file> --result <folder> ...``.

Exit 0 on success. Otherwise stdout carries one JSON line ``{"code",
"message"}`` and the exit status is 1; the log goes to stderr.
"""

from __future__ import annotations

import argparse
import atexit
import json
import os
import sys
from pathlib import Path

# Neither module reads the settings, which are read on import below.
from app.local_parse.errors import LocalParseError
from app.local_parse.folders import work_folder


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.local_parse")
    stages = parser.add_subparsers(dest="stage", required=True)
    baseline = stages.add_parser("baseline", help="Parse a file to its progressive baseline")
    baseline.add_argument("--name", default=None, help="Display name; defaults to the file name")
    directory = stages.add_parser("directory", help="Find the chapter tree of a PDF or presentation")
    locate = stages.add_parser("locate", help="Find the pages of chapters of the tree")
    locate.add_argument(
        "--section",
        action="append",
        default=[],
        help="Section path of a chapter to locate; repeat it. Every chapter when absent",
    )
    vectors = stages.add_parser("vectors", help="Embed the pages a stage left without a vector")
    refine = stages.add_parser("refine", help="Parse one scope in full")
    refine.add_argument("--scope", required=True, help="Scope id; * for a whole Markdown, text or Word file")
    page = stages.add_parser("page", help="Render one page of a PDF or presentation")
    page.add_argument("--page", required=True, type=int)
    page.add_argument("--out", required=True, type=Path, help="PNG file to write")
    index = stages.add_parser("index", help="Build the keyword index of an existing parse result")
    for stage in (baseline, directory, locate, vectors, refine, page, index):
        stage.add_argument("--source", required=True, type=Path)
        stage.add_argument("--result", required=True, type=Path)
    search = stages.add_parser("search", help="Search local parse results by keyword and, when asked, by page image")
    search.add_argument("--request", required=True, type=Path, help="JSON search request file")
    search.add_argument("--out", required=True, type=Path, help="JSON search result file to write")
    args = parser.parse_args(argv)

    result: Path | None = args.result.resolve() if getattr(args, "result", None) is not None else None
    # Settings are read on import: this process is a local parse. A stage
    # that changes the result keeps its temporary files in its work folder;
    # ``page`` and ``search``, which may run beside such a stage, keep them
    # beside their output file.
    os.environ["KNOWHERE_RUNTIME"] = "local"
    temporary = (
        args.out.resolve().parent
        if args.stage in ("page", "search") or result is None
        else work_folder(result) / "tmp"
    )
    os.environ["TMP_PATH"] = str(temporary)
    os.environ["S3_TEMP_PATH"] = str(temporary)

    try:
        _run(args, result)
    except LocalParseError as error:
        _report(error.as_line())
        return 1
    except Exception as error:  # noqa: BLE001 - every failure is reported to Hipo as one line
        from loguru import logger

        logger.exception("Local parse stage {} failed", args.stage)
        _report(_describe(error).as_line())
        return 1
    return 0


def _run(args: argparse.Namespace, result: Path | None) -> None:
    if args.stage == "search":
        from app.local_parse.search import run_search

        run_search(request=args.request.resolve(), out=args.out.resolve())
        return
    assert result is not None
    if args.stage == "baseline":
        from app.local_parse.baseline import run_baseline

        run_baseline(source=args.source, result=result, name=args.name)
    elif args.stage == "directory":
        from app.local_parse.directory import run_directory

        run_directory(source=args.source, result=result)
    elif args.stage == "locate":
        from app.local_parse.directory import run_locate

        run_locate(source=args.source, result=result, section_paths=args.section)
    elif args.stage == "vectors":
        from app.local_parse.page_vectors import run_vectors

        run_vectors(source=args.source, result=result)
    elif args.stage == "refine":
        from app.local_parse.refine import run_refine

        run_refine(source=args.source, result=result, scope_id=args.scope)
    elif args.stage == "index":
        from app.local_parse.search_index import run_index

        run_index(source=args.source, result=result)
    else:
        from app.local_parse.page import run_page

        run_page(source=args.source, result=result, page=args.page, out=args.out.resolve())


def _describe(error: BaseException) -> LocalParseError:
    """The failure of an unexpected error, by the first known cause in its chain."""
    from shared.core.exceptions.domain_exceptions import (
        LibreOfficeServiceException,
        LLMServiceException,
        ValidationException,
    )

    for cause in _chain(error):
        if isinstance(cause, LibreOfficeServiceException) and cause.details.get("operation") == "resolve_binary":
            return LocalParseError(
                "libreoffice_missing", "Install LibreOffice to parse this file on this computer."
            )
        if isinstance(cause, LLMServiceException) and cause.details.get("service") == "local_agent":
            return LocalParseError(
                "agent_unavailable", "Your agent could not answer the parse's requests."
            )
        if isinstance(cause, ValidationException):
            return LocalParseError("refused", cause.user_message)
    return LocalParseError("parse_failed", "This file could not be parsed.")


def _chain(error: BaseException) -> list[BaseException]:
    seen: list[BaseException] = []
    current: BaseException | None = error
    while current is not None and current not in seen:
        seen.append(current)
        original = getattr(current, "original_exception", None)
        current = original if isinstance(original, BaseException) else current.__cause__ or current.__context__
    return seen


def _report(line: dict[str, str]) -> None:
    sys.stdout.write(json.dumps(line, ensure_ascii=False) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    # As the worker does: the parse fans its model calls out over greenlets,
    # which run together only when the standard library yields between them.
    # ``main`` imports the parse after this.
    #
    # The resource tracker is imported first and keeps the plain ``os.close``:
    # from Python 3.12 it closes its helper's pipe and waits for the helper as
    # the process exits, when gevent's ``close`` would never get to run.
    import multiprocessing.resource_tracker  # noqa: F401

    import gevent.monkey

    gevent.monkey.patch_all()
    code = main()
    # The threads of gevent's pools may still be ending while Python takes the
    # interpreter apart, which crashes a stage whose result is already written.
    # So the exit handlers run as usual and the process ends without that step.
    atexit._run_exitfuncs()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)
