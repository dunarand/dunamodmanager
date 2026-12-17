"""Unit tests for centralized disk and memory caches."""

from pathlib import Path

from dunamodmanager.core.cache.disk_cache import DiskCache
from dunamodmanager.core.cache.memory_cache import MemoryCache


def test_memory_cache():
    cache = MemoryCache(max_items=3, default_ttl_sec=60.0)
    cache.set("k1", "v1")
    cache.set("k2", "v2")
    assert cache.get("k1") == "v1"
    assert cache.get("k2") == "v2"
    assert cache.get("missing", "default") == "default"

    # Invalidate prefix
    cache.set("user_1", "a")
    cache.set("user_2", "b")
    cache.set("other", "c")
    deleted = cache.invalidate_prefix("user_")
    assert deleted == 2
    assert cache.get("user_1") is None
    assert cache.get("other") == "c"

    # Eviction on max_items
    cache.set("a", 1)
    cache.set("b", 2)
    cache.set("c", 3)
    cache.set("d", 4)  # Over capacity
    assert len(cache._store) <= 3

    # Expiration
    cache.set("short_lived", "data", ttl_sec=-1.0)
    assert cache.get("short_lived") is None


def test_disk_cache(tmp_path: Path):
    cache = DiskCache(base_dir=tmp_path / "cache", max_size_bytes=1000)
    dest = cache.put("images", "test_img", b"image_bytes", extension=".jpg")
    assert dest.exists()
    assert cache.get("images", "test_img") == b"image_bytes"
    assert cache.get_path("images", "test_img") is not None

    # Deletion
    assert cache.delete("images", "test_img") is True
    assert cache.get("images", "test_img") is None

    # Namespace clear
    cache.put("mods", "m1", b"mod_bytes")
    cache.put("mods", "m2", b"mod_bytes_2")
    cache.clear("mods")
    assert cache.get("mods", "m1") is None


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
