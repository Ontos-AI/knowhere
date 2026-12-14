from hashlib import sha256
from pathlib import Path

from gevent.monkey import get_original
from pytest import MonkeyPatch

from shared.services.storage import file_checksum


def test_worker_checksum_reads_on_a_native_thread(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    archive: Path = tmp_path / "snapshot.zip"
    contents: bytes = b"snapshot contents" * 100_000
    archive.write_bytes(contents)
    get_thread_id = get_original("_thread", "get_ident")
    event_loop_thread: int = get_thread_id()
    checksum_threads: list[int] = []
    read_checksum = file_checksum._read_checksum

    def observe_thread(file_path: str | Path) -> str:
        checksum_threads.append(get_thread_id())
        return read_checksum(file_path)

    monkeypatch.setattr(file_checksum, "is_module_patched", lambda module: module == "threading")
    monkeypatch.setattr(file_checksum, "_read_checksum", observe_thread)

    assert file_checksum.calculate_file_checksum(archive) == sha256(contents).hexdigest()
    assert len(checksum_threads) == 1
    assert checksum_threads[0] != event_loop_thread
