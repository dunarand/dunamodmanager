"""Unit tests for low-memory cache eviction policies and object lifetimes."""

import os
import time
from pathlib import Path

from dunamodmanager.core.cache import (
    DiskCache,
    MemoryCache,
)


def test_memory_cache_lifetime_and_eviction():
    # Cache with max_lifetime_sec in the past (-1.0)
    cache = MemoryCache(max_items=100, default_ttl_sec=10.0, max_lifetime_sec=-1.0)
    cache.set("k1", "data1")
    # Even though default_ttl_sec is 10s, max_lifetime_sec has expired immediately
    assert cache.get("k1") is None


def test_memory_cache_evict_expired():
    cache = MemoryCache(max_items=10, default_ttl_sec=10.0)
    cache.set("a", "1", ttl_sec=-1.0)
    cache.set("b", "2", ttl_sec=-1.0)
    evicted = cache.evict_expired()
    assert evicted == 2
    assert cache.get("a") is None
    assert cache.get("b") is None


def test_memory_cache_byte_limit_eviction():
    # Cache with small byte limit: 400 bytes
    cache = MemoryCache(max_items=100, max_memory_bytes=400)
    item_str = "x" * 100  # ~248 bytes
    cache.set("first", item_str)
    assert cache.get("first") is not None

    # Adding a second item exceeds 400 bytes, forcing LRU eviction of 'first'
    cache.set("second", item_str)
    assert cache.get("second") is not None
    assert cache.get("first") is None


def test_memory_cache_aggressive_eviction():
    cache = MemoryCache(max_items=20, default_ttl_sec=3600.0)
    for i in range(20):
        cache.set(f"k_{i}", f"val_{i}")

    assert [cache.get(f"k_{i}") for i in range(20)] == [f"val_{i}" for i in range(20)]

    evicted = cache.evict_aggressive()
    assert evicted == 15
    assert all(cache.get(f"k_{i}") is None for i in range(15))
    assert [cache.get(f"k_{i}") for i in range(15, 20)] == [f"val_{i}" for i in range(15, 20)]


def test_disk_cache_prune_older_than(tmp_path: Path):
    cache = DiskCache(base_dir=tmp_path / "disk_cache", max_size_bytes=100000)
    p1 = cache.put("ns", "file1", b"content1")
    p2 = cache.put("ns", "file2", b"content2")

    # Artificially age file1
    past_mtime = time.time() - 500
    os.utime(p1, (past_mtime, past_mtime))

    pruned = cache.prune_older_than(max_age_seconds=100)
    assert pruned == 1
    assert not p1.exists()
    assert p2.exists()


def test_disk_cache_prune_to_max_size(tmp_path: Path):
    cache = DiskCache(base_dir=tmp_path / "disk_cache_size", max_size_bytes=10000)
    p1 = cache.put("ns", "f1", b"x" * 1000)
    # Age p1 older than p2
    os.utime(p1, (time.time() - 100, time.time() - 100))
    cache.put("ns", "f2", b"y" * 1000)

    assert cache.get_total_size() >= 2000
    evicted = cache.prune_to_max_size(1500)
    assert evicted >= 1
    assert cache.get_total_size() <= 1500


def test_disk_cache_aggressive_eviction(tmp_path: Path):
    cache = DiskCache(base_dir=tmp_path / "disk_cache_aggr", max_size_bytes=5000)
    p = cache.put("ns", "old_file", b"old_content")
    # Age file by 4 days
    os.utime(p, (time.time() - 4 * 86400, time.time() - 4 * 86400))

    pruned = cache.evict_aggressive()
    assert pruned >= 1
    assert not p.exists()


def test_memory_cache_resolves_config_limit_dynamically_and_evicts_lazily(monkeypatch):
    from dunamodmanager.core.config import config

    cache = MemoryCache(max_items=100, default_ttl_sec=3600.0)
    monkeypatch.setattr(config, "aggressive_cache_eviction", False)
    monkeypatch.setattr(config, "cache_memory_limit_mb", 2)
    assert cache.max_memory_bytes == 2 * 1024 * 1024

    # Clamp non-positive configured limits to 1 MiB
    monkeypatch.setattr(config, "cache_memory_limit_mb", 0)
    assert cache.max_memory_bytes == 1 * 1024 * 1024
    monkeypatch.setattr(config, "cache_memory_limit_mb", -5)
    assert cache.max_memory_bytes == 1 * 1024 * 1024

    # Lowering config limit evicts older entries lazily on next write
    monkeypatch.setattr(config, "cache_memory_limit_mb", 3)
    chunk = b"x" * (600 * 1024)
    cache.set("k1", chunk)
    cache.set("k2", chunk)
    assert cache.get("k1") is not None
    assert cache.get("k2") is not None

    monkeypatch.setattr(config, "cache_memory_limit_mb", 1)
    # Still present until next write (lazy eviction)
    assert cache.get("k1") is not None
    cache.set("k3", chunk)
    assert cache.get("k3") is not None
    assert cache.get("k1") is None

    # Explicit override stays pinned regardless of config changes
    pinned = MemoryCache(max_items=100, max_memory_bytes=4096)
    monkeypatch.setattr(config, "cache_memory_limit_mb", 64)
    assert pinned.max_memory_bytes == 4096

    # Non-finite float limits fall back to the 128 MiB default without raising
    monkeypatch.setattr(config, "cache_memory_limit_mb", float("nan"))
    assert cache.max_memory_bytes == 128 * 1024 * 1024
    monkeypatch.setattr(config, "cache_memory_limit_mb", float("inf"))
    assert cache.max_memory_bytes == 128 * 1024 * 1024

    # Aggressive mode never inflates a small/pinned byte or item cap
    monkeypatch.setattr(config, "aggressive_cache_eviction", True)
    small_pinned = MemoryCache(max_items=2, max_memory_bytes=400)
    small_pinned.set("a", "x" * 100)
    small_pinned.set("b", "x" * 100)
    assert small_pinned.get("b") is not None
    assert small_pinned.get("a") is None


def test_disk_cache_resolves_config_limit_dynamically(tmp_path: Path, monkeypatch):
    from dunamodmanager.core.config import config

    cache = DiskCache(base_dir=tmp_path / "dynamic_disk_cache")
    monkeypatch.setattr(config, "aggressive_cache_eviction", False)
    monkeypatch.setattr(config, "cache_disk_limit_mb", 250)
    assert cache.max_size_bytes == 250 * 1024 * 1024

    # Runtime reload updates max_size_bytes dynamically
    monkeypatch.setattr(config, "cache_disk_limit_mb", 120)
    assert cache.max_size_bytes == 120 * 1024 * 1024

    # Aggressive mode halves the dynamically resolved limit (min 50 MiB, never above configured)
    monkeypatch.setattr(config, "aggressive_cache_eviction", True)
    assert cache.max_size_bytes == 60 * 1024 * 1024
    monkeypatch.setattr(config, "cache_disk_limit_mb", 10)
    assert cache.max_size_bytes == 10 * 1024 * 1024

    # Non-positive configured values clamp to 1 MiB and non-finite floats fall back to 500 MiB
    monkeypatch.setattr(config, "aggressive_cache_eviction", False)
    monkeypatch.setattr(config, "cache_disk_limit_mb", 0)
    assert cache.max_size_bytes == 1 * 1024 * 1024
    monkeypatch.setattr(config, "cache_disk_limit_mb", float("nan"))
    assert cache.max_size_bytes == 500 * 1024 * 1024
    monkeypatch.setattr(config, "cache_disk_limit_mb", float("inf"))
    assert cache.max_size_bytes == 500 * 1024 * 1024

    # Explicit override stays pinned and is never inflated by aggressive mode
    pinned = DiskCache(base_dir=tmp_path / "pinned_disk_cache", max_size_bytes=8192)
    monkeypatch.setattr(config, "cache_disk_limit_mb", 999)
    assert pinned.max_size_bytes == 8192
    monkeypatch.setattr(config, "aggressive_cache_eviction", True)
    assert pinned.max_size_bytes == 8192


def _fixture_uid(label):
    from uuid import NAMESPACE_URL, uuid5

    return str(uuid5(NAMESPACE_URL, "dmm-test:" + label))


def _mod_identity(database, game_domain, provider_id):
    """Allocate fixture parents through the real identity registry."""
    from dunamodmanager.core.db.repositories.mod_identities_repo import ModIdentitiesRepository
    from dunamodmanager.core.models.enums import ModSourceType
    from dunamodmanager.core.models.mod_identity import ProviderModReference

    connection = getattr(database, "conn_mgr", database)
    return (
        ModIdentitiesRepository(connection)
        .get_or_create(ProviderModReference(game_domain, ModSourceType.NEXUS, provider_id))
        .mod_uid
    )
