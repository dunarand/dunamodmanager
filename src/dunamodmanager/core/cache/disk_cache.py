"""Partitioned, size-capped disk cache with LRU eviction, lifetime pruning, and atomic writes."""

import logging
import math
import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path

from dunamodmanager.core.config import config
from dunamodmanager.core.utils.fs import atomic_write_bytes

logger = logging.getLogger(__name__)


class DiskCache:
    """
    Disk cache manager partitioned by namespace.
    Supports size capping, LRU eviction, object lifetime pruning, and atomic file writes.
    Thread-safe via RLock.
    """

    def __init__(
        self,
        base_dir: Path | None = None,
        max_size_bytes: int | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._total_size: int | None = None
        self.base_dir = base_dir or (config.cache_dir / "storage")
        self._explicit_max_bytes: int | None = max_size_bytes

    @property
    def max_size_bytes(self) -> int:
        """Dynamic max size resolving from config unless explicitly overridden."""
        with self._lock:
            if self._explicit_max_bytes is not None:
                configured = self._explicit_max_bytes
            else:
                raw_limit = getattr(config, "cache_disk_limit_mb", 500)
                if (
                    isinstance(raw_limit, bool)
                    or not isinstance(raw_limit, (int, float))
                    or not math.isfinite(raw_limit)
                ):
                    limit_mb = 500
                else:
                    limit_mb = max(1, int(raw_limit))
                configured = limit_mb * 1024 * 1024
            is_aggressive = getattr(config, "aggressive_cache_eviction", False)
            if is_aggressive:
                return min(configured, max(50 * 1024 * 1024, configured // 2))
            return configured

    @max_size_bytes.setter
    def max_size_bytes(self, value: int | None) -> None:
        with self._lock:
            self._explicit_max_bytes = value

    def _is_contained(self, path: Path, *, allow_base: bool = False) -> bool:
        try:
            root = self.base_dir.resolve()
            resolved = path.resolve()
            return resolved.is_relative_to(root) and (allow_base or resolved != root)
        except (OSError, RuntimeError, ValueError) as exc:
            logger.debug("Could not resolve cache path %s: %s", path, exc)
            return False

    def _cache_path(self, parent: Path, name: str) -> Path | None:
        relative = Path(name)
        path = parent / relative
        if (
            not relative.parts
            or relative.is_absolute()
            or ".." in relative.parts
            or not self._is_contained(path)
        ):
            return None
        return path

    def get(self, namespace: str, key: str) -> bytes | None:
        """Get cached bytes for key in namespace, touching access timestamp."""
        with self._lock:
            file_path = self.get_path(namespace, key)
            if file_path and file_path.is_file():
                try:
                    # Update mtime for LRU tracking
                    os.utime(file_path, None)
                    return file_path.read_bytes()
                except OSError as e:
                    logger.debug("Failed to read cache key %s in %s: %s", key, namespace, e)
            return None

    def get_path(self, namespace: str, key: str) -> Path | None:
        """Get Path to cached file if it exists and is non-empty."""
        with self._lock:
            ns_dir = self._cache_path(self.base_dir, namespace)
            if ns_dir is None:
                return None
            # Check direct key or with standard extensions
            direct = self._cache_path(ns_dir, key)
            if direct is None:
                return None
            if direct.is_file() and direct.stat().st_size > 0:
                return direct

            for ext in (".jpg", ".jpeg", ".png", ".webp", ".json", ".bin"):
                candidate = self._cache_path(ns_dir, f"{key}{ext}")
                if candidate is not None and candidate.is_file() and candidate.stat().st_size > 0:
                    return candidate
            return None

    def put(self, namespace: str, key: str, data: bytes, extension: str = "") -> Path:
        """Store bytes atomically under namespace/key and enforce size limits."""
        with self._lock:
            ns_dir = self._cache_path(self.base_dir, namespace)
            filename = f"{key}{extension}" if extension and not key.endswith(extension) else key
            dest = self._cache_path(ns_dir, filename) if ns_dir is not None else None
            if dest is None:
                raise ValueError("Cache destination is outside its configured storage")
            old_size = 0
            if dest.is_file():
                try:
                    old_size = dest.stat().st_size
                except OSError as e:
                    logger.debug("Failed stat on old cached file '%s' for size delta: %s", dest, e)
                    old_size = 0
            atomic_write_bytes(dest, data)
            new_size = len(data)
            if self._total_size is not None:
                self._total_size += new_size - old_size
            self._enforce_size_limit()
            return dest

    def delete(self, namespace: str, key: str) -> bool:
        """Remove a cached entry."""
        with self._lock:
            path = self.get_path(namespace, key)
            if path and path.is_file():
                try:
                    size = path.stat().st_size
                    path.unlink(missing_ok=True)
                    if self._total_size is not None:
                        self._total_size = max(0, self._total_size - size)
                    return True
                except OSError as e:
                    logger.debug("Failed to delete cached entry %s: %s", path, e)
            return False

    def clear(self, namespace: str | None = None) -> None:
        """Clear cache for a specific namespace or the entire disk cache."""
        with self._lock:
            target = (
                self.base_dir if namespace is None else self._cache_path(self.base_dir, namespace)
            )
            if target is None:
                raise ValueError("Cache namespace is outside its configured storage")

            failed = False

            def record_error(exc: OSError) -> None:
                nonlocal failed
                failed = True
                logger.debug("Could not clear cache path %s: %s", exc.filename, exc)

            self._total_size = None
            for root, dirs, files in os.walk(target, topdown=False, onerror=record_error):
                if not self._is_contained(Path(root), allow_base=True):
                    failed = True
                    continue
                for file in files:
                    try:
                        os.remove(os.path.join(root, file))
                    except OSError as e:
                        record_error(e)
                for d in dirs:
                    try:
                        path = Path(root) / d
                        if path.is_symlink():
                            path.unlink()
                        else:
                            path.rmdir()
                    except OSError as e:
                        record_error(e)
            if namespace is None and not failed:
                self._total_size = 0

    def get_total_size(self) -> int:
        """Calculate total size in bytes of all cached entries."""
        with self._lock:
            if self._total_size is not None:
                return self._total_size
            total = 0
            for path in self._contained_files():
                try:
                    total += path.stat().st_size
                except OSError as e:
                    logger.debug("Failed getsize for cache file %s: %s", path, e)
            self._total_size = total
            return total

    def prune_older_than(self, max_age_seconds: float) -> int:
        """Remove cached files older than max_age_seconds based on last modification time."""
        with self._lock:
            cutoff = time.time() - max_age_seconds
            pruned_count = 0
            bytes_removed = 0
            for path in self._contained_files():
                try:
                    stat = path.stat()
                    if stat.st_mtime < cutoff:
                        path.unlink()
                        pruned_count += 1
                        bytes_removed += stat.st_size
                except OSError as e:
                    logger.debug("Failed age prune stat/removal for cache file '%s': %s", path, e)
            if self._total_size is not None:
                self._total_size = max(0, self._total_size - bytes_removed)
            if pruned_count > 0:
                logger.info(
                    "DiskCache: pruned %d files older than %.0fs", pruned_count, max_age_seconds
                )
            return pruned_count

    def prune_to_max_size(self, max_bytes: int) -> int:
        """Evict oldest accessed files until total size is at or below max_bytes."""
        with self._lock:
            total_size = self.get_total_size()
            if total_size <= max_bytes:
                return 0

            entries: list[tuple[Path, float, int]] = []
            for path in self._contained_files():
                try:
                    stat = path.stat()
                    entries.append((path, stat.st_mtime, stat.st_size))
                except OSError as e:
                    logger.debug("Failed size prune stat for cache file '%s': %s", path, e)

            entries.sort(key=lambda x: x[1])
            evicted = 0
            bytes_removed = 0
            for path, _, size in entries:
                if not self._is_contained(path):
                    continue
                try:
                    os.remove(path)
                    total_size -= size
                    bytes_removed += size
                    evicted += 1
                    if total_size <= max_bytes:
                        break
                except OSError as e:
                    logger.debug("Failed removing cache file '%s' during size prune: %s", path, e)
                    continue
            if self._total_size is not None:
                self._total_size = max(0, self._total_size - bytes_removed)
            return evicted

    def _contained_files(self) -> Iterator[Path]:
        for root, _, files in os.walk(self.base_dir):
            for file in files:
                path = Path(root) / file
                if self._is_contained(path):
                    yield path

    def _enforce_size_limit(self) -> None:
        """Evict oldest accessed files when total size exceeds max_size_bytes."""
        with self._lock:
            effective_max = self.max_size_bytes
            total_size = self.get_total_size()
            if total_size <= effective_max:
                return

            # Target 85% watermark of current max
            target_watermark = int(effective_max * 0.85)
            self.prune_to_max_size(target_watermark)

    def evict_aggressive(self) -> int:
        """
        Aggressively prune cache files older than 3 days and enforce reduced size cap.
        """
        with self._lock:
            pruned = self.prune_older_than(3 * 86400)
            target = self.max_size_bytes // 2
            pruned += self.prune_to_max_size(target)
            logger.info("DiskCache: aggressive eviction removed %d files", pruned)
            return pruned


disk_cache = DiskCache()
