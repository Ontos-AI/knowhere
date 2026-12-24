"""State every title search of one document shares.

The searches of a document run in many greenlets, each with its own forked
``ToolContext``. They share one time budget, one set of rendered pages and one
limit on concurrent page checks.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, TypeVar

if TYPE_CHECKING:
    from gevent import Greenlet
    from gevent.event import Event
    from gevent.pool import Pool

# Longest time one task spends searching for title starts. A task is killed at
# ``TASK_TIME_LIMIT_SECONDS`` (one hour) and loses all of its work, so searching
# must end early enough to store the pages found. Titles not found by then stay
# unlocated and can be searched in a later task.
TITLE_SEARCH_BUDGET_SECONDS = 30 * 60

# Page checks (one VLM request each) running at once for one document.
TITLE_CHECK_CONCURRENCY = 10

# Result of a title search that ended because the budget was spent.
TIME_BUDGET_SPENT = "time_budget_spent"

PageRenderer = Callable[[list[int]], list[dict[str, Any]]]
CheckResult = TypeVar("CheckResult")


class TitleSearchSession:
    def __init__(self, *, budget_seconds: float = TITLE_SEARCH_BUDGET_SECONDS) -> None:
        self._budget_seconds = budget_seconds
        self._deadline: float | None = None
        self._was_cut_short = False
        self._png_paths: dict[int, str] = {}
        self._rendering: dict[int, Event] = {}
        self._check_pool: Pool | None = None

    def is_out_of_time(self) -> bool:
        """Whether the search budget is spent; ask only before starting more search work.

        The first call starts the clock. A True answer refuses that work, so it
        is recorded for ``was_cut_short``.
        """
        now = time.monotonic()
        if self._deadline is None:
            self._deadline = now + self._budget_seconds
        if now >= self._deadline:
            self._was_cut_short = True
        return self._was_cut_short

    @property
    def was_cut_short(self) -> bool:
        """Whether a search was refused, or ended early, because the budget was spent."""
        return self._was_cut_short

    def load_page_images(
        self, pages: list[int], render: PageRenderer
    ) -> list[dict[str, Any]]:
        """Return ``{"page", "png_path"}`` for ``pages``, rendering each page once.

        A page another greenlet is rendering is waited for, not rendered again.
        Pages ``render`` returns no image for are left out.
        """
        from gevent.event import Event

        unavailable: set[int] = set()
        while missing := [
            page
            for page in pages
            if page not in self._png_paths and page not in unavailable
        ]:
            claimed = [page for page in missing if page not in self._rendering]
            if not claimed:
                self._rendering[missing[0]].wait()
                continue
            finished = Event()
            self._rendering.update(dict.fromkeys(claimed, finished))
            try:
                for item in render(claimed):
                    self._png_paths[int(item["page"])] = str(item["png_path"])
            finally:
                for page in claimed:
                    del self._rendering[page]
                finished.set()
            unavailable.update(claimed)
        return [
            {"page": page, "png_path": self._png_paths[page]}
            for page in pages
            if page in self._png_paths
        ]

    def run_page_checks(
        self, check: Callable[[int], CheckResult], pages: list[int]
    ) -> list[CheckResult]:
        """Run ``check`` on every page at once and return the results in order."""
        if len(pages) == 1:
            return [check(pages[0])]

        import gevent
        from gevent.pool import Pool as GeventPool

        if self._check_pool is None:
            self._check_pool = GeventPool(size=TITLE_CHECK_CONCURRENCY)
        jobs: list[Greenlet] = []
        try:
            for page in pages:
                jobs.append(self._check_pool.spawn(check, page))
            return [job.get() for job in jobs]
        finally:
            gevent.killall(jobs)
