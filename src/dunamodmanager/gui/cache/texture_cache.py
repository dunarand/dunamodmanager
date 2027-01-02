"""In-memory Texture cache for GTK 4 / libadwaita UI rendering."""

import hashlib
import logging
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Callable, Literal

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gdk, GdkPixbuf

from dunamodmanager.core.config import trim_memory
from dunamodmanager.core.events import GameCoverArtUpdated, event_bus
from dunamodmanager.core.image_cache import (
    get_cover_revision,
    mark_cover_validated,
    resolve_cover_image,
)
from dunamodmanager.core.image_normalizer import (
    normalize_image_from_bytes,
    normalize_image_from_file,
)
from dunamodmanager.core.models.mod_identity import normalize_mod_uid
from dunamodmanager.core.plugins.assets import get_game_cover_bytes, get_steam_card_artwork
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.gui.utils.async_helpers import BackgroundTaskHandle, run_in_background
from dunamodmanager.gui.utils.image_helpers import pixbuf_to_texture

logger = logging.getLogger(__name__)

DEFAULT_MAX_TEXTURE_ITEMS = 8
DEFAULT_MAX_TEXTURE_BYTES = 4 * 1024 * 1024


def _estimate_texture_bytes(texture: Gdk.Texture) -> int:
    """Estimate uncompressed RGBA byte footprint of a Gdk.Texture."""
    try:
        width = texture.get_width()
        height = texture.get_height()
        if isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0:
            return width * height * 4
    except AttributeError, TypeError, ValueError:
        return 0
    return 0


def normalize_and_scale_pixbuf(
    image_path: Path | str,
    target_w: int = 692,
    target_h: int = 388,
) -> GdkPixbuf.Pixbuf | None:
    """Normalize and scale an image using contain transform with transparent padding."""
    return normalize_image_from_file(image_path, target_w=target_w, target_h=target_h)


def create_scaled_texture_from_bytes(
    data: bytes,
    target_w: int = 160,
    target_h: int = 90,
) -> Gdk.Texture | None:
    """Normalize and scale raw image bytes into an exact Gdk.Texture with transparent padding."""
    pixbuf = normalize_image_from_bytes(data, target_w=target_w, target_h=target_h)
    if not pixbuf:
        return None
    return pixbuf_to_texture(pixbuf)


class TextureCache:
    """
    Byte-budgeted in-memory LRU cache for Gdk.Texture / Paintable objects.
    Prevents repeated disk reading and image decoding on the main UI thread
    while keeping uncompressed texture RAM tightly bounded.
    """

    def __init__(
        self,
        max_items: int = DEFAULT_MAX_TEXTURE_ITEMS,
        max_bytes: int = DEFAULT_MAX_TEXTURE_BYTES,
    ) -> None:
        self.max_items = max(1, int(max_items))
        self.max_bytes = max(1, int(max_bytes))
        self._lock = threading.Lock()
        self._cache: OrderedDict[str, Gdk.Texture] = OrderedDict()
        self._entry_bytes: dict[str, int] = {}
        self._total_bytes: int = 0
        # Maps normalized mod_uid -> (revision, path, cache_key, max_w, max_h)
        self._cover_index: dict[str, tuple[int, Path, str, int, int]] = {}
        self._key_to_uids: dict[str, set[str]] = {}
        self._unsubscribe = None
        self.connect_events()

    @property
    def total_bytes(self) -> int:
        """Return estimated uncompressed byte usage of all cached textures."""
        with self._lock:
            return self._total_bytes

    def connect_events(self) -> None:
        """Connect once per GUI lifetime, including reopening after teardown."""
        if self._unsubscribe is None:
            self._unsubscribe = event_bus.subscribe(
                GameCoverArtUpdated, self._on_game_cover_updated, dispatch_to_ui=True
            )

    def close(self) -> None:
        """Release the GUI's global listener and cached textures."""
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        self.clear()

    def _on_game_cover_updated(self, event: GameCoverArtUpdated) -> None:
        logger.debug("Game cover art updated for %s; clearing texture cache", event.domain_name)
        self.clear()

    def _remove_key_locked(self, key: str) -> None:
        self._cache.pop(key, None)
        removed_bytes = self._entry_bytes.pop(key, 0)
        self._total_bytes = max(0, self._total_bytes - removed_bytes)
        uids = self._key_to_uids.pop(key, None)
        if uids:
            for uid in uids:
                entry = self._cover_index.get(uid)
                if entry is not None and entry[2] == key:
                    self._cover_index.pop(uid, None)

    def _pop_lru_locked(self) -> None:
        key, _ = self._cache.popitem(last=False)
        removed_bytes = self._entry_bytes.pop(key, 0)
        self._total_bytes = max(0, self._total_bytes - removed_bytes)
        uids = self._key_to_uids.pop(key, None)
        if uids:
            for uid in uids:
                entry = self._cover_index.get(uid)
                if entry is not None and entry[2] == key:
                    self._cover_index.pop(uid, None)

    def get(self, key: str) -> Gdk.Texture | None:
        """Get cached texture if available."""
        with self._lock:
            texture = self._cache.get(key)
            if texture is not None:
                self._cache.move_to_end(key)
            return texture

    def put(self, key: str, texture: Gdk.Texture) -> None:
        """Store texture in cache with item-count and byte-budget LRU eviction."""
        size_bytes = _estimate_texture_bytes(texture)
        with self._lock:
            if key in self._cache:
                self._remove_key_locked(key)
            self._cache[key] = texture
            self._entry_bytes[key] = size_bytes
            self._total_bytes += size_bytes
            self._cache.move_to_end(key)
            while len(self._cache) > self.max_items or (
                self._total_bytes > self.max_bytes and len(self._cache) > 1
            ):
                self._pop_lru_locked()

    def _index_cover(
        self,
        norm_uid: str,
        revision: int,
        path: Path,
        cache_key: str,
        max_w: int,
        max_h: int,
    ) -> None:
        with self._lock:
            if cache_key not in self._cache:
                return
            existing = self._cover_index.get(norm_uid)
            if existing is not None:
                old_rev, _, old_key, old_w, old_h = existing
                # Keep higher-resolution cached cover for the same revision
                if (
                    old_rev == revision
                    and old_key in self._cache
                    and (old_w >= max_w and old_h >= max_h)
                    and (old_w > max_w or old_h > max_h)
                ):
                    return
                if old_key != cache_key:
                    old_uids = self._key_to_uids.get(old_key)
                    if old_uids is not None:
                        old_uids.discard(norm_uid)
                        if not old_uids:
                            self._key_to_uids.pop(old_key, None)
            self._cover_index[norm_uid] = (revision, path, cache_key, max_w, max_h)
            self._key_to_uids.setdefault(cache_key, set()).add(norm_uid)

    def get_cached_cover(self, mod_uid: str) -> tuple[Path, Gdk.Texture, int, int] | None:
        """Return ``(path, texture, max_w, max_h)`` on an in-memory hit with zero disk I/O."""
        try:
            norm_uid = normalize_mod_uid(mod_uid)
        except TypeError, ValueError:
            return None
        current_rev = get_cover_revision(norm_uid)
        with self._lock:
            entry = self._cover_index.get(norm_uid)
            if entry is None:
                return None
            rev, path, cache_key, max_w, max_h = entry
            if rev != current_rev:
                self._cover_index.pop(norm_uid, None)
                uids = self._key_to_uids.get(cache_key)
                if uids is not None:
                    uids.discard(norm_uid)
                    if not uids:
                        self._key_to_uids.pop(cache_key, None)
                return None
            texture = self._cache.get(cache_key)
            if texture is None:
                self._cover_index.pop(norm_uid, None)
                return None
            self._cache.move_to_end(cache_key)
            return path, texture, max_w, max_h

    def evict_aggressive(self, *, trim: bool = True) -> int:
        """Evict textures down to minimal footprint and optionally trim memory."""
        evicted = 0
        target_items = min(4, self.max_items)
        target_bytes = self.max_bytes // 4
        with self._lock:
            while len(self._cache) > target_items or (
                self._total_bytes > target_bytes and len(self._cache) > 1
            ):
                self._pop_lru_locked()
                evicted += 1
        if trim:
            trim_memory()
        return evicted

    def load_scaled_sync(
        self,
        image_path: Path | str,
        max_w: int = 346,
        max_h: int = 194,
    ) -> Gdk.Texture | None:
        """Synchronously load and scale an image into a Gdk.Texture with caching."""
        p = Path(image_path)
        if not p.is_file() or p.stat().st_size == 0:
            return None

        cache_key = f"{p.resolve()}_{max_w}_{max_h}"
        cached = self.get(cache_key)
        if cached is not None:
            return cached

        try:
            scaled_pix = normalize_and_scale_pixbuf(p, target_w=max_w * 2, target_h=max_h * 2)
            if not scaled_pix:
                scaled_pix = GdkPixbuf.Pixbuf.new_from_file_at_scale(
                    str(p), max_w * 2, max_h * 2, True
                )
            if scaled_pix:
                texture = pixbuf_to_texture(scaled_pix)
                if texture:
                    self.put(cache_key, texture)
                    return texture
            return None
        except Exception as e:
            logger.debug("Failed to decode texture from %s: %s", p, e)
            return None

    def load_scaled_async(
        self,
        image_path: Path | str,
        callback: Callable[[Gdk.Texture | None], None],
        max_w: int = 346,
        max_h: int = 194,
    ) -> BackgroundTaskHandle:
        """
        Asynchronously stat, check cache, and decode an image in a single background
        worker hop, delivering the Gdk.Texture safely to the GTK main loop callback.
        """
        p = Path(image_path)

        def _worker() -> tuple[str, GdkPixbuf.Pixbuf | None, Gdk.Texture | None] | None:
            try:
                stat = p.stat()
                cache_key = f"{p.resolve()}_{stat.st_mtime_ns}_{stat.st_size}_{max_w}_{max_h}"
                cached_tex = self.get(cache_key)
                if cached_tex is not None:
                    return cache_key, None, cached_tex
                scaled_pix = normalize_and_scale_pixbuf(p, target_w=max_w * 2, target_h=max_h * 2)
                if scaled_pix:
                    return cache_key, scaled_pix, None
                return None
            except Exception as e:
                logger.debug("Background texture decode failed for %s: %s", p, e)
                return None

        def _on_success(
            result: tuple[str, GdkPixbuf.Pixbuf | None, Gdk.Texture | None] | None,
        ) -> None:
            if result is None:
                callback(None)
                return
            cache_key, pixbuf, cached_tex = result
            try:
                texture = cached_tex if cached_tex is not None else self.get(cache_key)
                if texture is None and pixbuf is not None:
                    texture = pixbuf_to_texture(pixbuf)
                    if texture is not None:
                        self.put(cache_key, texture)
                callback(texture)
            except Exception as e:
                logger.debug("Texture creation from bytes failed: %s", e)
                callback(None)

        return run_in_background(
            _worker,
            on_success=_on_success,
            on_error=lambda _: callback(None),
        )

    def load_game_cover_async(
        self,
        plugin: BaseGamePlugin,
        callback: Callable[[Gdk.Texture | None], None],
        max_w: int = 346,
        max_h: int = 194,
        fit: Literal["contain", "cover"] = "contain",
    ) -> BackgroundTaskHandle:
        """Resolve and decode a game thumbnail in a single worker hop."""

        def _worker() -> tuple[str, GdkPixbuf.Pixbuf | None, Gdk.Texture | None] | None:
            data = get_steam_card_artwork(plugin)
            image_fit: Literal["contain", "cover"] = "cover" if data else fit
            if not data:
                data = (
                    get_game_cover_bytes(plugin, original=True)
                    if fit == "cover"
                    else get_game_cover_bytes(plugin)
                )
            if not data:
                return None
            suffix = f":{image_fit}" if image_fit != "contain" else ""
            key = f"game:{hashlib.sha256(data).hexdigest()}:{max_w}:{max_h}{suffix}"
            cached_tex = self.get(key)
            if cached_tex is not None:
                return key, None, cached_tex
            pixbuf = normalize_image_from_bytes(
                data, target_w=max_w * 2, target_h=max_h * 2, fit=image_fit
            )
            return (key, pixbuf, None) if pixbuf else None

        def _loaded(
            result: tuple[str, GdkPixbuf.Pixbuf | None, Gdk.Texture | None] | None,
        ) -> None:
            if result is None:
                callback(None)
                return
            key, pixbuf, cached_tex = result
            texture = cached_tex if cached_tex is not None else self.get(key)
            if texture is None and pixbuf is not None:
                texture = pixbuf_to_texture(pixbuf)
                if texture is not None:
                    self.put(key, texture)
            callback(texture)

        return run_in_background(_worker, _loaded, lambda _error: callback(None))

    def load_cover_async(
        self,
        mod_uid: str,
        picture_url: str | None,
        callback: Callable[[Path | None, Gdk.Texture | None], None],
        max_w: int = 346,
        max_h: int = 194,
    ) -> BackgroundTaskHandle | None:
        """Resolve and decode a cover in one worker hop, or return immediately on hit."""
        try:
            norm_uid = normalize_mod_uid(mod_uid)
        except TypeError, ValueError:
            callback(None, None)
            return None

        cached = self.get_cached_cover(norm_uid)
        if cached is not None:
            cached_path, cached_tex, cached_w, cached_h = cached
            if cached_w >= max_w and cached_h >= max_h:
                callback(cached_path, cached_tex)
                return None

        def _worker() -> tuple[int, Path, str, GdkPixbuf.Pixbuf | None, Gdk.Texture | None] | None:
            revision, path = resolve_cover_image(norm_uid, picture_url, validate_cached=False)
            if path is None:
                return None
            try:
                stat = path.stat()
            except FileNotFoundError:
                if get_cover_revision(norm_uid) == revision:
                    return None
                revision, path = resolve_cover_image(norm_uid, picture_url, validate_cached=False)
                if path is None:
                    return None
                try:
                    stat = path.stat()
                except OSError:
                    return None
            except OSError:
                return None
            stat_key = (stat.st_mtime_ns, stat.st_size)
            cache_key = f"{path.resolve()}_{stat.st_mtime_ns}_{stat.st_size}_{max_w}_{max_h}"
            cached_tex = self.get(cache_key)
            if cached_tex is not None:
                return revision, path, cache_key, None, cached_tex

            pixbuf = normalize_and_scale_pixbuf(path, target_w=max_w * 2, target_h=max_h * 2)
            if pixbuf is not None:
                mark_cover_validated(path, stat_key)
                return revision, path, cache_key, pixbuf, None

            # Cached file failed decode (corrupt/truncated): fall back to validated heal path.
            revision, healed_path = resolve_cover_image(norm_uid, picture_url, validate_cached=True)
            if healed_path is None:
                return None
            try:
                stat = healed_path.stat()
            except OSError:
                return None
            cache_key = f"{healed_path.resolve()}_{stat.st_mtime_ns}_{stat.st_size}_{max_w}_{max_h}"
            cached_tex = self.get(cache_key)
            if cached_tex is not None:
                return revision, healed_path, cache_key, None, cached_tex
            pixbuf = normalize_and_scale_pixbuf(healed_path, target_w=max_w * 2, target_h=max_h * 2)
            if pixbuf is None:
                return None
            return revision, healed_path, cache_key, pixbuf, None

        def _on_success(
            result: tuple[int, Path, str, GdkPixbuf.Pixbuf | None, Gdk.Texture | None] | None,
        ) -> None:
            if result is None:
                callback(None, None)
                return
            revision, path, cache_key, pixbuf, cached_tex = result
            if get_cover_revision(norm_uid) != revision:
                callback(None, None)
                return
            try:
                texture = cached_tex if cached_tex is not None else self.get(cache_key)
                if texture is None and pixbuf is not None:
                    texture = pixbuf_to_texture(pixbuf)
                    if texture is not None:
                        self.put(cache_key, texture)
                if texture is not None:
                    self._index_cover(norm_uid, revision, path, cache_key, max_w, max_h)
                    callback(path, texture)
                else:
                    callback(None, None)
            except Exception as e:
                logger.debug("Cover texture creation failed: %s", e)
                callback(None, None)

        return run_in_background(
            _worker,
            on_success=_on_success,
            on_error=lambda _: callback(None, None),
            cover=True,
        )

    def clear(self) -> None:
        """Clear all cached textures and cover lookup indices."""
        with self._lock:
            self._cache.clear()
            self._entry_bytes.clear()
            self._total_bytes = 0
            self._cover_index.clear()
            self._key_to_uids.clear()


texture_cache = TextureCache()
