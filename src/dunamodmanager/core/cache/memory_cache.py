"""Thread-safe in-memory LRU cache with TTL, object lifetimes, and memory eviction."""

import logging
import math
import sys
import threading
import time
from collections import OrderedDict
from typing import Any, NamedTuple, TypeVar

from dunamodmanager.core.config import config

logger = logging.getLogger(__name__)

T = TypeVar("T")


def _estimate_size(value: Any, _seen: set[int] | None = None) -> int:
    """Recursively estimate memory footprint in bytes of common cached data."""
    if value is None:
        return 16
    if isinstance(value, (bytes, bytearray)):
        return len(value)
    if isinstance(value, str):
        return len(value) * 2 + 48
    if isinstance(value, (int, float, bool)):
        return 32
    if isinstance(value, (list, tuple, set, dict)):
        if _seen is None:
            _seen = set()
        obj_id = id(value)
        if obj_id in _seen:
            return 0
        _seen.add(obj_id)
        if isinstance(value, dict):
            return 64 + sum(
                _estimate_size(k, _seen) + _estimate_size(v, _seen) for k, v in value.items()
            )
        return 64 + sum(_estimate_size(v, _seen) for v in value)
    return sys.getsizeof(value, 64)


class CacheEntry(NamedTuple):
    value: Any
    expire_at: float | None
    created_at: float
    size_bytes: int


class MemoryCache:
    """
    Thread-safe in-memory cache with LRU eviction, TTL expiration,
    object lifetime limits, memory usage estimation, and aggressive eviction.
    """

    def __init__(
        self,
        max_items: int = 1000,
        default_ttl_sec: float | None = 300.0,
        max_memory_bytes: int | None = None,
        max_lifetime_sec: float | None = 3600.0,  # 1 hour max lifetime
    ) -> None:
        self.max_items = max_items
        self.default_ttl_sec = default_ttl_sec
        self._explicit_max_memory_bytes: int | None = max_memory_bytes
        self.max_lifetime_sec = max_lifetime_sec
        self._store: OrderedDict[str, CacheEntry] = OrderedDict()
        self._current_bytes: int = 0
        self._lock = threading.RLock()

    @property
    def max_memory_bytes(self) -> int:
        """Dynamic max memory limit, resolving from config unless explicitly overridden."""
        with self._lock:
            if self._explicit_max_memory_bytes is not None:
                return self._explicit_max_memory_bytes
            raw_limit = getattr(config, "cache_memory_limit_mb", 128)
            if (
                isinstance(raw_limit, bool)
                or not isinstance(raw_limit, (int, float))
                or not math.isfinite(raw_limit)
            ):
                limit_mb = 128
            else:
                limit_mb = max(1, int(raw_limit))
            return limit_mb * 1024 * 1024

    @max_memory_bytes.setter
    def max_memory_bytes(self, value: int | None) -> None:
        with self._lock:
            self._explicit_max_memory_bytes = value

    def _is_expired(self, entry: CacheEntry, now: float) -> bool:
        if entry.expire_at is not None and now > entry.expire_at:
            return True
        if self.max_lifetime_sec is not None and (now - entry.created_at) > self.max_lifetime_sec:
            return True
        return False

    def get(self, key: str, default: Any = None) -> Any:
        """Retrieve value by key if present and not expired."""
        with self._lock:
            if key not in self._store:
                return default

            entry = self._store[key]
            now = time.monotonic()
            if self._is_expired(entry, now):
                del self._store[key]
                self._current_bytes = max(0, self._current_bytes - entry.size_bytes)
                return default

            self._store.move_to_end(key)
            return entry.value

    def set(self, key: str, value: Any, ttl_sec: float | None = None) -> None:
        """Store value with optional custom TTL in seconds and enforce memory limits."""
        with self._lock:
            now = time.monotonic()
            # If aggressive cache eviction is enabled in user settings, halve TTL and item limits
            is_aggressive = getattr(config, "aggressive_cache_eviction", False)
            effective_ttl = ttl_sec if ttl_sec is not None else self.default_ttl_sec
            if is_aggressive and effective_ttl is not None:
                effective_ttl = min(effective_ttl, 60.0)

            effective_max_items = (
                min(self.max_items, max(100, self.max_items // 4))
                if is_aggressive
                else self.max_items
            )
            limit_bytes = self.max_memory_bytes
            effective_max_bytes = (
                min(limit_bytes, max(16 * 1024 * 1024, limit_bytes // 4))
                if is_aggressive
                else limit_bytes
            )

            size_bytes = _estimate_size(value)
            if effective_max_items <= 0 or size_bytes > effective_max_bytes:
                if key in self._store:
                    old_entry = self._store.pop(key)
                    self._current_bytes = max(0, self._current_bytes - old_entry.size_bytes)
                return

            expire_at = (now + effective_ttl) if effective_ttl is not None else None

            if key in self._store:
                old_entry = self._store.pop(key)
                self._current_bytes = max(0, self._current_bytes - old_entry.size_bytes)

            self._store[key] = CacheEntry(
                value=value,
                expire_at=expire_at,
                created_at=now,
                size_bytes=size_bytes,
            )
            self._current_bytes += size_bytes
            self._store.move_to_end(key)

            # Enforce count and byte limits via LRU eviction
            while len(self._store) > effective_max_items or (
                self._current_bytes > effective_max_bytes and self._store
            ):
                _, evicted = self._store.popitem(last=False)
                self._current_bytes = max(0, self._current_bytes - evicted.size_bytes)

    def delete(self, key: str) -> bool:
        """Remove a specific key."""
        with self._lock:
            if key in self._store:
                entry = self._store.pop(key)
                self._current_bytes = max(0, self._current_bytes - entry.size_bytes)
                return True
            return False

    def invalidate_prefix(self, prefix: str) -> int:
        """Invalidate all keys matching the given prefix."""
        with self._lock:
            to_delete = [k for k in self._store if k.startswith(prefix)]
            for k in to_delete:
                entry = self._store.pop(k)
                self._current_bytes = max(0, self._current_bytes - entry.size_bytes)
            return len(to_delete)

    def evict_expired(self) -> int:
        """Scan and purge expired items from the cache."""
        with self._lock:
            now = time.monotonic()
            expired_keys = [k for k, entry in self._store.items() if self._is_expired(entry, now)]
            for k in expired_keys:
                entry = self._store.pop(k)
                self._current_bytes = max(0, self._current_bytes - entry.size_bytes)
            return len(expired_keys)

    def evict_to_target(
        self,
        target_items: int | None = None,
        target_bytes: int | None = None,
    ) -> int:
        """Evict oldest entries until below both target count and byte thresholds."""
        with self._lock:
            evicted_count = 0
            while self._store and (
                (target_items is not None and len(self._store) > target_items)
                or (target_bytes is not None and self._current_bytes > target_bytes)
            ):
                _, evicted = self._store.popitem(last=False)
                self._current_bytes = max(0, self._current_bytes - evicted.size_bytes)
                evicted_count += 1
            return evicted_count

    def evict_aggressive(self) -> int:
        """
        Aggressively evict expired items, old items, and shrink cache capacity to 25%.
        """
        with self._lock:
            evicted = self.evict_expired()
            now = time.monotonic()
            # Evict anything older than 5 minutes (300s) regardless of remaining TTL
            old_keys = [k for k, entry in self._store.items() if (now - entry.created_at) > 300.0]
            for k in old_keys:
                entry = self._store.pop(k)
                self._current_bytes = max(0, self._current_bytes - entry.size_bytes)
                evicted += 1

            # Shrink to 25% capacity
            target_items = max(1, self.max_items // 4)
            target_bytes = max(1024, self.max_memory_bytes // 4)
            evicted += self.evict_to_target(target_items, target_bytes)
            logger.info("MemoryCache aggressive eviction completed: evicted %d items", evicted)
            return evicted

    def clear(self) -> None:
        """Clear all entries."""
        with self._lock:
            self._store.clear()
            self._current_bytes = 0


memory_cache = MemoryCache()
