import multiprocessing
import os
from unittest.mock import patch

import pytest

from hse_lms_harvest import file_cache
from hse_lms_harvest.file_cache import (
    FileCache,
    FileMetadata,
    cache_entry_matches,
    metadata_from_headers,
)


def test_metadata_from_headers_is_case_insensitive() -> None:
    metadata = metadata_from_headers(
        {
            "Content-Type": "application/pdf",
            "CONTENT-LENGTH": "42",
            "ETag": '"abc"',
            "Last-Modified": "Tue, 12 May 2026 10:00:00 GMT",
        }
    )

    assert metadata.content_type == "application/pdf"
    assert metadata.content_length == 42
    assert metadata.etag == '"abc"'


def test_cache_entry_matches_by_etag() -> None:
    entry: dict[str, object] = {
        "etag": '"abc"',
        "content_length": 100,
        "content_type": "application/pdf",
    }

    assert cache_entry_matches(entry, FileMetadata(etag='"abc"', content_length=200))
    assert not cache_entry_matches(entry, FileMetadata(etag='"changed"', content_length=100))


def test_file_cache_store_validate_and_materialize(tmp_path) -> None:
    cache = FileCache(tmp_path / "cache")
    source_url = "https://edu.hse.ru/pluginfile.php/1/report.pdf"
    metadata = FileMetadata(content_type="application/pdf", content_length=7, etag='"v1"')

    cache.store(source_url, b"content", ".pdf", metadata)
    entry = cache.get_validated(source_url, FileMetadata(content_length=99, etag='"v1"'))
    assert entry is not None

    materialized = cache.materialize(entry, tmp_path / "dump" / "files" / "report.pdf")

    assert materialized is not None
    assert materialized.read_bytes() == b"content"


def test_stores_from_independent_caches_preserve_existing_entries(tmp_path) -> None:
    root = tmp_path / "cache"
    first_url = "https://edu.hse.ru/pluginfile.php/1/first.pdf"
    second_url = "https://edu.hse.ru/pluginfile.php/1/second.pdf"
    old_meta = FileMetadata(content_type="application/pdf", etag='"old"')
    new_meta = FileMetadata(content_type="application/pdf", etag='"new"')
    first = FileCache(root)
    second = FileCache(root)

    first.store(first_url, b"one", ".pdf", old_meta)
    second.store(second_url, b"two", ".pdf", new_meta)
    first.store(first_url, b"updated", ".pdf", new_meta)

    reopened = FileCache(root)
    first_entry = reopened.get_validated(first_url, new_meta)
    second_entry = reopened.get_validated(second_url, new_meta)
    assert first_entry is not None and second_entry is not None
    assert reopened.get_validated(first_url, old_meta) is None
    assert reopened.entry_path(first_entry).read_bytes() == b"updated"
    assert reopened.entry_path(second_entry).read_bytes() == b"two"


def store_with_paused_index(root, ready, resume) -> None:
    publish = file_cache._write_cache_file

    def pause_index(path, content):
        if path.name == "index.json":
            ready.set()
            assert resume.wait(10)
        publish(path, content)

    with patch.object(file_cache, "_write_cache_file", pause_index):
        FileCache(root).store(
            "https://example.test/first.pdf", b"shared", ".pdf", FileMetadata(etag='"v1"')
        )


def try_exclusive_lock(path) -> None:
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_index_publication_holds_a_lock_visible_to_another_process(tmp_path) -> None:
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    resume = ctx.Event()
    writer = ctx.Process(target=store_with_paused_index, args=(tmp_path, ready, resume))
    writer.start()
    lock_path = tmp_path / "index.lock"
    try:
        assert ready.wait(10), f"writer did not reach index publication: {writer.exitcode}"
        with pytest.raises(OSError):
            try_exclusive_lock(lock_path)
    finally:
        resume.set()
        writer.join(10)
        if writer.is_alive():
            writer.terminate()
            writer.join(5)
    assert writer.exitcode == 0
    try_exclusive_lock(lock_path)
    cache = FileCache(tmp_path)
    entry = cache.get_validated("https://example.test/first.pdf", FileMetadata(etag='"v1"'))
    assert entry is not None
    assert cache.entry_path(entry).read_bytes() == b"shared"
