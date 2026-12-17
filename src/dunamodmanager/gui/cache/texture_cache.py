"""In-memory Texture cache for GTK 4 / libadwaita UI rendering."""

import hashlib
import logging
from collections import OrderedDict
from pathlib import Path
from typing import Callable, Literal

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gdk, GdkPixbuf, GLib

from dunamodmanager.core.config import config, trim_memory
from dunamodmanager.core.events import GameCoverArtUpdated, event_bus
from dunamodmanager.core.image_cache import fetch_cover_image_async
from dunamodmanager.core.image_normalizer import (
    normalize_image_from_bytes,
    normalize_image_from_file,
)
from dunamodmanager.core.plugins.assets import get_game_cover_bytes, get_steam_card_artwork
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.image_helpers import pixbuf_to_texture

logger = logging.getLogger(__name__)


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
    In-memory LRU cache for Gdk.Texture / Paintable objects.
    Prevents repeated disk reading and image decoding on the main UI thread.
    """

    def __init__(self, max_items: int = 150) -> None:
        self.max_items = max_items
        self._cache: OrderedDict[str, Gdk.Texture] = OrderedDict()
        self._unsubscribe = None
        self.connect_events()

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

    def get(self, key: str) -> Gdk.Texture | None:
        """Get cached texture if available."""
        if key in self._cache:
            self._cache.move_to_end(key)
            return self._cache[key]
        return None

    def put(self, key: str, texture: Gdk.Texture) -> None:
        """Store texture in cache with LRU eviction."""
        if key in self._cache:
            del self._cache[key]
        self._cache[key] = texture
        self._cache.move_to_end(key)
        effective_max = (
            max(15, self.max_items // 5)
            if getattr(config, "aggressive_cache_eviction", False)
            else self.max_items
        )
        while len(self._cache) > effective_max:
            self._cache.popitem(last=False)

    def evict_aggressive(self) -> int:
        """Evict textures down to minimal footprint and trim memory."""
        evicted = 0
        target = 15
        while len(self._cache) > target:
            self._cache.popitem(last=False)
            evicted += 1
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
    ) -> None:
        """
        Asynchronously load and scale an image, decoding bytes in a background thread
        and delivering the Gdk.Texture safely to the GTK main loop callback.
        """
        p = Path(image_path)

        def _identify() -> str:
            stat = p.stat()
            return f"{p.resolve()}_{stat.st_mtime_ns}_{stat.st_size}_{max_w}_{max_h}"

        def _identified(cache_key: str) -> None:
            texture = self.get(cache_key)
            if texture is not None:
                callback(texture)
                return
            run_in_background(
                lambda: _worker(cache_key),
                on_success=_on_success,
                on_error=lambda _: callback(None),
            )

        def _worker(cache_key: str) -> tuple[str, GdkPixbuf.Pixbuf] | None:
            try:
                scaled_pix = normalize_and_scale_pixbuf(p, target_w=max_w * 2, target_h=max_h * 2)
                if scaled_pix:
                    return cache_key, scaled_pix
                return None
            except Exception as e:
                logger.debug("Background texture decode failed for %s: %s", p, e)
                return None

        def _on_success(result: tuple[str, GdkPixbuf.Pixbuf] | None) -> None:
            if result is None:
                callback(None)
                return
            cache_key, pixbuf = result
            try:
                texture = self.get(cache_key) or pixbuf_to_texture(pixbuf)
                if texture:
                    self.put(cache_key, texture)
                    callback(texture)
                else:
                    callback(None)
            except Exception as e:
                logger.debug("Texture creation from bytes failed: %s", e)
                callback(None)

        run_in_background(_identify, on_success=_identified, on_error=lambda _: callback(None))

    def load_game_cover_async(
        self,
        plugin: BaseGamePlugin,
        callback: Callable[[Gdk.Texture | None], None],
        max_w: int = 346,
        max_h: int = 194,
        fit: Literal["contain", "cover"] = "contain",
    ) -> None:
        """Resolve and decode a game thumbnail safely across replacement/reset."""

        def identify() -> tuple[str, bytes, Literal["contain", "cover"]] | None:
            data = get_steam_card_artwork(plugin)
            image_fit = "cover" if data else fit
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
            return key, data, image_fit

        def identified(result: tuple[str, bytes, Literal["contain", "cover"]] | None) -> None:
            if result is None:
                callback(None)
                return
            key, data, image_fit = result
            texture = self.get(key)
            if texture is not None:
                callback(texture)
                return

            def decode() -> tuple[str, GdkPixbuf.Pixbuf] | None:
                pixbuf = normalize_image_from_bytes(
                    data, target_w=max_w * 2, target_h=max_h * 2, fit=image_fit
                )
                return (key, pixbuf) if pixbuf else None

            run_in_background(decode, loaded, lambda _error: callback(None))

        def loaded(result: tuple[str, GdkPixbuf.Pixbuf] | None) -> None:
            if result is None:
                callback(None)
                return
            key, pixbuf = result
            texture = self.get(key) or pixbuf_to_texture(pixbuf)
            if texture:
                self.put(key, texture)
            callback(texture)

        run_in_background(identify, identified, lambda _error: callback(None))

    def load_cover_async(
        self,
        mod_uid: str,
        picture_url: str | None,
        callback: Callable[[Path | None, Gdk.Texture | None], None],
        max_w: int = 346,
        max_h: int = 194,
    ) -> None:
        """Resolve a parent cover and decode it without disk I/O on GTK."""

        def resolved(path: Path | None) -> None:
            if path is None:
                callback(None, None)
                return
            self.load_scaled_async(path, lambda texture: callback(path, texture), max_w, max_h)

        fetch_cover_image_async(
            mod_uid,
            picture_url,
            resolved,
            dispatcher=lambda callback, result: GLib.idle_add(callback, result),
        )

    def clear(self) -> None:
        """Clear all cached textures."""
        self._cache.clear()


texture_cache = TextureCache()
