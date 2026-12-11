"""Compute archive and artifact digests without blocking a gevent worker."""

from hashlib import sha256
from pathlib import Path

from gevent import get_hub
from gevent.monkey import is_module_patched


def calculate_file_checksum(file_path: str | Path) -> str:
    """Read each file in bounded blocks, using a native thread in the worker."""
    if is_module_patched("threading"):
        return get_hub().threadpool.apply(_read_checksum, (file_path,))
    return _read_checksum(file_path)


def _read_checksum(file_path: str | Path) -> str:
    checksum = sha256()
    with open(file_path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            checksum.update(block)
    return checksum.hexdigest()
