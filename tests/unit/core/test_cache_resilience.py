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


def test_disk_cache_replaces_sibling_extensions_and_cleans_zero_byte_files(
    tmp_path: Path,
) -> None:
    cache = DiskCache(base_dir=tmp_path / "cache", max_size_bytes=1024)
    old_path = cache.put("ns", "item", b"OLD_JPG_BYTES", ".jpg")
    new_path = cache.put("ns", "item", b"NEW_PNG_BYTES", ".png")

    assert not old_path.exists()
    assert new_path.exists()
    assert cache.get("ns", "item") == b"NEW_PNG_BYTES"
    assert cache.get_total_size() == len(b"NEW_PNG_BYTES")
    assert cache.delete("ns", "item") is True
    assert cache.get("ns", "item") is None
    assert cache.get_total_size() == 0

    with pytest.raises(ValueError, match="empty"):
        cache.put("ns", "empty_key", b"")

    empty_file = tmp_path / "cache" / "ns" / "empty_key.png"
    empty_file.parent.mkdir(parents=True, exist_ok=True)
    empty_file.write_bytes(b"")
    assert cache.get("ns", "empty_key") is None
    assert cache.delete("ns", "empty_key") is True
    assert not empty_file.exists()


def test_disk_cache_rejects_oversized_entry_and_protects_new_entry_above_watermark(
    tmp_path: Path,
) -> None:
    cache = DiskCache(base_dir=tmp_path / "cache", max_size_bytes=100)
    existing = cache.put("ns", "existing", b"x" * 20)

    with pytest.raises(ValueError, match="maximum"):
        cache.put("ns", "oversized", b"A" * 150)

    assert existing.read_bytes() == b"x" * 20
    assert not (tmp_path / "cache" / "ns" / "oversized").exists()
    assert cache.get_total_size() == 20

    # Entry within max_size_bytes but above 85% watermark must not self-evict.
    large = cache.put("ns", "near_cap", b"B" * 90)
    assert large.exists()
    assert large.read_bytes() == b"B" * 90
    assert not existing.exists()
    assert cache.get_total_size() == 90


def test_disk_cache_rescans_when_external_process_changes_directory(tmp_path: Path) -> None:
    cache = DiskCache(base_dir=tmp_path / "cache", max_size_bytes=200)
    first = cache.put("ns", "first", b"A" * 50)
    ns_dir = first.parent
    original_mtime_ns = ns_dir.stat().st_mtime_ns
    assert cache.get_total_size() == 50

    external = ns_dir / "external"
    external.write_bytes(b"E" * 180)
    # Advance directory mtime deterministically for filesystems with coarse timestamp ticks.
    bumped_ns = original_mtime_ns + 1_000_000_000
    os.utime(ns_dir, ns=(bumped_ns, bumped_ns))
    os.utime(first, (1, 1))
    os.utime(external, (2, 2))

    assert cache.get_total_size() == 230
    second = cache.put("ns", "second", b"B" * 10)
    assert second.exists()
    assert cache.get_total_size() <= 200
    assert not first.exists()


def test_memory_cache_handles_cyclic_containers_and_oversized_puts() -> None:
    from dunamodmanager.core.cache.memory_cache import MemoryCache

    cyclic_cache = MemoryCache(max_items=10, max_memory_bytes=200)
    cyclic: dict[str, object] = {}
    cyclic["self"] = cyclic
    cyclic_cache.set("cyc", cyclic)
    assert cyclic_cache.get("cyc") is cyclic

    cache = MemoryCache(max_items=10, max_memory_bytes=100)
    cache.set("small", b"ok")
    cache.set("huge", b"X" * 200)
    assert cache.get("small") == b"ok"
    assert cache.get("huge") is None

    disabled = MemoryCache(max_items=0, max_memory_bytes=1024)
    disabled.set("k", b"value")
    assert disabled.get("k") is None


def test_memory_cache_oversized_replacement_evicts_stale_entry_and_updates_bytes() -> None:
    from dunamodmanager.core.cache.memory_cache import MemoryCache

    cache = MemoryCache(max_items=10, max_memory_bytes=100)
    cache.set("k", b"small")
    assert cache.get("k") == b"small"
    assert cache._current_bytes == 5

    cache.set("k", b"X" * 200)
    assert cache.get("k") is None
    assert "k" not in cache._store
    assert cache._current_bytes == 0

    zero_cap = MemoryCache(max_items=10, max_memory_bytes=100)
    zero_cap.set("k", b"small")
    assert zero_cap._current_bytes == 5
    zero_cap.max_items = 0
    zero_cap.set("k", b"tiny")
    assert zero_cap.get("k") is None
    assert zero_cap._current_bytes == 0
