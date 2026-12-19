"""One text match at a time per process.

Matching is pure Python: several threads would only take turns on one core
while each holds its own texts in memory. A caller therefore loads a batch and
matches it inside the slot, and gives the slot up between batches, so a small
search waits for at most one batch of each search ahead of it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import ClassVar, TypeVar
from weakref import WeakKeyDictionary

_Batch = TypeVar("_Batch")


class MatchSlot:
    # asyncio locks belong to one event loop; the API process runs one.
    _locks: ClassVar[WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]] = (
        WeakKeyDictionary()
    )

    @classmethod
    async def run(
        cls, load: Callable[[], Awaitable[_Batch]], match: Callable[[_Batch], None]
    ) -> None:
        """Wait for the slot (first come, first served), ``load`` a batch, then
        ``match`` it in a worker thread.

        A thread cannot be stopped. When the caller is cancelled during the
        match, the slot stays taken until that thread has finished.
        """
        lock = cls._locks.setdefault(asyncio.get_running_loop(), asyncio.Lock())
        await lock.acquire()
        try:
            batch = await load()
            matching = asyncio.ensure_future(asyncio.to_thread(match, batch))
        except BaseException:
            lock.release()
            raise
        matching.add_done_callback(lambda done: _release(lock, done))
        await asyncio.shield(matching)


def _release(lock: asyncio.Lock, matching: asyncio.Future[None]) -> None:
    lock.release()
    # Read the error of a match nobody waits for, so asyncio does not report it.
    if not matching.cancelled():
        matching.exception()
