"""Copy page-memory assets without monopolizing the worker's event loop."""

from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from gevent import get_hub
from gevent.lock import BoundedSemaphore

from shared.services.jobs.parse_checkpoint import check_parse_ownership

_COPY_BYTES = 1024 * 1024
_copies = BoundedSemaphore(2)


def _copy_block(source: BinaryIO, target: BinaryIO) -> bool:
    block = source.read(_COPY_BYTES)
    if not block:
        return False
    target.write(block)
    return True


def copy_page_asset(source: Path, target: Path) -> None:
    """Publish only a complete copy while the caller still owns the parse."""
    check_parse_ownership()
    if source.resolve() == target.resolve():
        return
    pending = target.with_name(f".{uuid4().hex}.part")
    try:
        pool = get_hub().threadpool
        with source.open("rb") as reader, pending.open("xb") as writer:
            while True:
                with _copies:
                    check_parse_ownership()
                    if not pool.apply(_copy_block, (reader, writer)):
                        break
        check_parse_ownership()
        pending.replace(target)
    finally:
        pending.unlink(missing_ok=True)
