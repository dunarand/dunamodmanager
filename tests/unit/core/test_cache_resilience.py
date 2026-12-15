"""Cache reads remain usable when a cache directory or entry is unavailable."""

import errno
import os
from pathlib import Path
from threading import Event
from uuid import uuid4

import pytest

from dunamodmanager.core import image_cache
from dunamodmanager.core.cache.disk_cache import DiskCache


def test_cache_creates_directories_only_when_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_dir = tmp_path / "cache"
    original_mkdir = Path.mkdir

    def read_only(path, *args, **kwargs):
        if path.is_relative_to(base_dir):
            raise PermissionError(errno.EROFS, "cache filesystem is read-only")
        return original_mkdir(path, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(Path, "mkdir", read_only)
        cache = DiskCache(base_dir=base_dir, max_size_bytes=1024)
        assert cache.get("test_namespace", "missing") is None
        assert cache.get_path("test_namespace", "missing") is None
        assert not cache.delete("test_namespace", "missing")
        cache.clear("test_namespace")
        assert cache.get_total_size() == 0
        assert not base_dir.exists()
        with pytest.raises(PermissionError, match="read-only"):
            cache.put("test_namespace", "key", b"payload")

    stored = cache.put("test_namespace", "key", b"payload")
    assert stored == base_dir / "test_namespace" / "key"
    assert cache.get("test_namespace", "key") == b"payload"
    assert cache.get_total_size() == len(b"payload")


def test_disk_cache_rejects_outside_entries_and_namespaces(tmp_path):
    base_dir = tmp_path / "cache"
    namespace = base_dir / "images"
    namespace.mkdir(parents=True)
    external = tmp_path / "external"
    external.mkdir()
    sentinel = external / "entry"
    sentinel.write_bytes(b"untouched")
    os.utime(sentinel, (1, 1))
    (base_dir / "linked").symlink_to(external, target_is_directory=True)
    (namespace / "entry.jpg").symlink_to(sentinel)
    cache = DiskCache(base_dir=base_dir, max_size_bytes=1024)

    for name, key in (
        ("../external", "entry"),
        ("linked", "entry"),
        ("images", "entry.jpg"),
        ("images", str(sentinel)),
        ("images", "../../external/entry"),
    ):
        assert cache.get(name, key) is None
        assert cache.delete(name, key) is False
        with pytest.raises(ValueError):
            cache.put(name, key, b"changed")
    with pytest.raises(ValueError):
        cache.put("images", "entry", b"changed", extension=".jpg")
    for name in ("../external", "linked"):
        with pytest.raises(ValueError):
            cache.clear(name)
    assert cache.get_path("images", "entry") is None
    assert cache.get_total_size() == 0
    assert cache.prune_older_than(0) == 0

    cache.clear()
    assert list(base_dir.iterdir()) == []
    assert sentinel.read_bytes() == b"untouched"
    assert sentinel.stat().st_mtime == 1


def test_disk_cache_rescans_after_partial_clear_and_evicts_survivor(tmp_path, monkeypatch):
    cache = DiskCache(base_dir=tmp_path / "cache", max_size_bytes=10)
    survivor = cache.put("images", "survivor", b"123456")
    removed = cache.put("data", "removed", b"78")
    os.utime(survivor, (1, 1))
    assert cache.get_total_size() == 8

    remove = os.remove

    def deny_one_file(path, *args, **kwargs):
        if Path(path) == survivor:
            raise PermissionError(errno.EACCES, "Cannot remove cache file", path)
        return remove(path, *args, **kwargs)

    with monkeypatch.context() as failed_clear:
        failed_clear.setattr(os, "remove", deny_one_file)
        cache.clear()

    assert survivor.is_file()
    assert not removed.exists()
    assert cache.get_total_size() == 6
    fresh = cache.put("images", "fresh", b"fresh")
    assert not survivor.exists()
    assert fresh.read_bytes() == b"fresh"
    assert cache.get_total_size() == 5


def test_cover_deleted_after_cache_lookup_is_dispatched_as_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod_uid = str(uuid4())
    monkeypatch.setattr(image_cache.config, "image_cache_dir", tmp_path)
    cached = tmp_path / f"{mod_uid}.jpg"
    cached.write_bytes(b"cached content")
    lookup = image_cache.get_cached_cover_path

    def remove_after_lookup(uid):
        result = lookup(uid)
        assert result == cached
        cached.unlink()
        return result

    delivered = []
    monkeypatch.setattr(image_cache, "get_cached_cover_path", remove_after_lookup)
    pending = image_cache.fetch_cover_image_async(
        mod_uid, None, delivered.append, dispatcher=lambda deliver, data: deliver(data)
    )
    pending.result(timeout=5)
    assert delivered == [None]
    assert not cached.exists()


def test_cover_shutdown_waits_for_running_work_and_allows_later_requests():
    entered = Event()
    release = Event()
    delivered = []

    def hold_callback(path):
        entered.set()
        assert release.wait(5)
        delivered.append(path)

    def run_callback(deliver, path):
        return deliver(path)

    pending = image_cache.fetch_cover_image_async(
        str(uuid4()), None, hold_callback, dispatcher=run_callback
    )
    try:
        assert entered.wait(5)
        assert image_cache.shutdown_cover_executor(timeout=0) is False
    finally:
        release.set()
        pending.result(timeout=5)
        assert image_cache.shutdown_cover_executor() is True

    restarted = image_cache.fetch_cover_image_async(
        str(uuid4()), None, delivered.append, dispatcher=run_callback
    )
    try:
        restarted.result(timeout=5)
        assert delivered == [None, None]
    finally:
        assert image_cache.shutdown_cover_executor() is True
