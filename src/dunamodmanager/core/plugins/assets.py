"""Game artwork originals and regenerable, small UI derivatives.

All public functions perform blocking I/O and must run outside the GTK main loop.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
import uuid
from _thread import LockType
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlparse

from dunamodmanager.core.config import config
from dunamodmanager.core.image_cache import MAX_COVER_BYTES, MAX_COVER_REDIRECTS, is_valid_image
from dunamodmanager.core.image_normalizer import normalize_and_save_image
from dunamodmanager.core.plugins.artwork_paths import (
    game_artwork_cache_dir,
    game_cover_source_key,
)
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.steam import find_steam_app_artwork
from dunamodmanager.core.utils.atomic_io import (
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
)

if TYPE_CHECKING:
    import requests

logger = logging.getLogger(__name__)

DEFAULT_BANNER_MAX_W = 640
DEFAULT_BANNER_MAX_H = 360
_REMOTE_RETRY_DELAY = 60
_MAX_REMOTE_FAILURES = 256
_cover_locks: dict[str, LockType] = {}
_cover_locks_guard = threading.Lock()
_remote_failures: OrderedDict[tuple[str, str], float] = OrderedDict()


class CoverDownloadError(ValueError):
    """A remote cover could not be downloaded or decoded."""


class CoverTooLargeError(CoverDownloadError):
    """A remote cover exceeded the encoded download limit."""


def _get_requests() -> Any:
    mod = globals().get("requests")
    if mod is None:
        import requests as mod

        globals()["requests"] = mod
    return mod


def _get_cover_session_cls() -> type[Any]:
    cls = globals().get("_CoverSession")
    if cls is None:
        req = _get_requests()

        class _CoverSession(req.Session):
            def get_redirect_target(self, resp: Any) -> None:
                # Even with allow_redirects=False, requests may read the redirect body
                # while preparing Response.next. Inspect and follow redirects ourselves.
                return None

        globals()["_CoverSession"] = _CoverSession
        cls = _CoverSession
    return cls


def _get_user_agent() -> str:
    ua = globals().get("USER_AGENT")
    if ua is None:
        from dunamodmanager.core.constants import USER_AGENT

        ua = USER_AGENT
        globals()["USER_AGENT"] = ua
    return ua


def _download_cover(session: requests.Session, url: str) -> bytes:
    user_agent = _get_user_agent()
    for redirect in range(MAX_COVER_REDIRECTS + 1):
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise CoverDownloadError("Enter a valid HTTP or HTTPS image URL")
        with session.get(
            url, headers={"User-Agent": user_agent}, timeout=10, stream=True, allow_redirects=False
        ) as response:
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("Location")
                if not location or redirect == MAX_COVER_REDIRECTS:
                    raise CoverDownloadError("Invalid cover redirect")
                url = urljoin(url, location)
                if parsed.scheme == "https" and urlparse(url).scheme != "https":
                    raise CoverDownloadError("Insecure cover redirect")
                continue
            if response.status_code != 200:
                response.raise_for_status()
                raise CoverDownloadError(f"Unexpected HTTP status {response.status_code}")
            content_length = response.headers.get("Content-Length", "")
            if (
                isinstance(content_length, str)
                and len(content_length) <= 20
                and content_length.isascii()
                and content_length.isdecimal()
            ):
                size = int(content_length)
                if size > MAX_COVER_BYTES:
                    raise CoverTooLargeError(
                        f"Server reports {size:,} bytes. "
                        f"The download limit is {MAX_COVER_BYTES:,} bytes. "
                        "Use a smaller image."
                    )
            data = bytearray()
            for chunk in response.iter_content(chunk_size=64 * 1024):
                if len(data) + len(chunk) > MAX_COVER_BYTES:
                    raise CoverTooLargeError(
                        f"Image exceeds the {MAX_COVER_BYTES:,}-byte download limit. "
                        "Use a smaller image."
                    )
                data.extend(chunk)
            return bytes(data)
    raise CoverDownloadError("Too many cover redirects")


def _fetch_cover_image(
    plugin: BaseGamePlugin, session: requests.Session, url: str, *, explicit: bool = False
) -> bytes | None:
    key = (str(_cache_dir(plugin)), url)
    with _cover_locks_guard:
        if not explicit and _remote_failures.get(key, 0) > time.monotonic():
            return None
    req = _get_requests()
    try:
        data = _download_cover(session, url)
        if not is_valid_image(data):
            raise CoverDownloadError("Image is unsupported, oversized, or damaged")
    except (req.RequestException, ValueError) as err:
        with _cover_locks_guard:
            _remote_failures[key] = time.monotonic() + _REMOTE_RETRY_DELAY
            _remote_failures.move_to_end(key)
            if len(_remote_failures) > _MAX_REMOTE_FAILURES:
                _remote_failures.popitem(last=False)
        response = getattr(err, "response", None)
        reason = (
            f"HTTP {response.status_code}"
            if isinstance(err, req.RequestException) and response is not None
            else type(err).__name__
            if isinstance(err, req.RequestException)
            else str(err)
        )
        logger.warning("Could not download remote cover for %s: %s", plugin.domain_name, reason)
        if explicit:
            if isinstance(err, CoverDownloadError):
                raise
            raise CoverDownloadError(reason) from err
        return None
    with _cover_locks_guard:
        _remote_failures.pop(key, None)
    return data


def _cover_lock(plugin: BaseGamePlugin) -> LockType:
    # Network misses for one game must not block cache hits for other games.
    key = str(_cache_dir(plugin))
    with _cover_locks_guard:
        return _cover_locks.setdefault(key, threading.Lock())


def normalize_and_save_cover_image(
    source_path: Path | str,
    target_path: Path | str,
    max_w: int = DEFAULT_BANNER_MAX_W,
    max_h: int = DEFAULT_BANNER_MAX_H,
) -> bool:
    """Create a contain-padded UI thumbnail without changing the source."""
    target = Path(target_path)
    return normalize_and_save_image(
        source_path,
        target,
        target_w=max_w,
        target_h=max_h,
        format="png" if target.suffix.lower() == ".png" else "jpeg",
    )


def _source_key(plugin: BaseGamePlugin) -> str:
    return game_cover_source_key(plugin)


def _cache_dir(plugin: BaseGamePlugin) -> Path:
    return game_artwork_cache_dir(plugin, config.image_cache_dir)


def _cached_pair(
    plugin: BaseGamePlugin,
    *,
    allow_previous_source: bool = False,
    require_thumbnail: bool = True,
) -> tuple[Path, Path] | None:
    root = _cache_dir(plugin)
    try:
        metadata = json.loads((root / "current.json").read_text())
        if not isinstance(metadata, dict):
            return None
        source = _source_key(plugin)
        cached_source = metadata.get("source")
        if cached_source != source and not (
            allow_previous_source
            and isinstance(cached_source, str)
            and cached_source.startswith("default:")
            and source.startswith("default:")
        ):
            return None
        generation = metadata.get("generation")
        if not isinstance(generation, str) or len(generation) != 32:
            return None
        if any(c not in "0123456789abcdef" for c in generation):
            return None
        original = root / generation / "original"
        thumbnail = original.with_name("thumbnail.png")
        if not original.is_file() or not original.stat().st_size:
            return None
        if original.stat().st_size != metadata.get("original_size", original.stat().st_size):
            return None
        if (
            require_thumbnail
            and (
                not thumbnail.is_file()
                or not thumbnail.stat().st_size
                or thumbnail.stat().st_size
                != metadata.get("thumbnail_size", thumbnail.stat().st_size)
            )
            and not normalize_and_save_cover_image(original, thumbnail)
        ):
            return None
        if plugin.custom_cover_path and not allow_previous_source:
            source_path = Path(plugin.custom_cover_path)
            if source_path.is_file() and source_path.stat().st_mtime_ns != metadata.get("mtime_ns"):
                return None
        return original, thumbnail
    except (OSError, ValueError, TypeError) as err:
        logger.debug("Game artwork cache unavailable for %s: %s", plugin.domain_name, err)
        return None


def _save_pair(
    plugin: BaseGamePlugin,
    data: bytes,
    mtime_ns: int | None = None,
    persist_settings: Callable[[], object] | None = None,
) -> tuple[Path, Path]:
    """Publish a complete generation atomically; failures preserve the previous pair."""
    root = _cache_dir(plugin)
    generation = uuid.uuid4().hex
    directory = root / generation
    root.mkdir(parents=True, exist_ok=True)
    manifest = root / "current.json"
    previous_manifest = manifest.read_text(errors="replace") if manifest.is_file() else None
    directory.mkdir()
    published = False
    original = directory / "original"
    thumbnail = directory / "thumbnail.png"
    try:
        with original.open("wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if not normalize_and_save_cover_image(original, thumbnail):
            raise ValueError("Invalid game artwork or thumbnail could not be saved")
        with thumbnail.open("rb") as stream:
            os.fsync(stream.fileno())
        atomic_write_json(
            root / "current.json",
            {
                "generation": generation,
                "source": _source_key(plugin),
                "mtime_ns": mtime_ns,
                "original_size": len(data),
                "thumbnail_size": thumbnail.stat().st_size,
            },
        )
        published = True
        if persist_settings is not None:
            persist_settings()
    except Exception:
        # Settings persistence is part of custom-cover publication. Keep the old
        # generation until both settings and the manifest have been committed.
        if published:
            if previous_manifest is None:
                manifest.unlink(missing_ok=True)
            else:
                atomic_write_text(manifest, previous_manifest)
        shutil.rmtree(directory)
        raise
    # Only remove obsolete generations after the new pair is committed.
    try:
        for old in root.iterdir():
            if (
                old.is_dir()
                and old != directory
                and len(old.name) == 32
                and all(c in "0123456789abcdef" for c in old.name)
            ):
                shutil.rmtree(old)
    except OSError as err:
        logger.debug("Could not remove obsolete game artwork: %s", err)
    return original, thumbnail


def get_game_cover_path(
    plugin: BaseGamePlugin,
    download_if_missing: bool = True,
    *,
    original: bool = False,
) -> Path | None:
    """Resolve a small UI thumbnail, or untouched artwork when original=True."""
    with _cover_lock(plugin):
        return _resolve_game_cover_path(plugin, download_if_missing, original=original)


def get_game_cover_bytes(plugin: BaseGamePlugin, *, original: bool = False) -> bytes | None:
    """Read a cover under its cache lock so replacement cannot unlink it mid-read."""
    with _cover_lock(plugin):
        path = _resolve_game_cover_path(plugin, True, original=original)
        return path.read_bytes() if path else None


def _read_steam_card(path: Path) -> bytes | None:
    try:
        with path.open("rb") as stream:
            data = stream.read(MAX_COVER_BYTES + 1)
    except OSError as err:
        logger.debug("Steam card artwork unavailable at %s: %s", path, err)
        return None
    return data if is_valid_image(data) else None


def get_steam_card_artwork(plugin: BaseGamePlugin) -> bytes | None:
    """Find landscape Steam artwork for automatic cards, independently of the original."""
    with _cover_lock(plugin):
        app_id = str(plugin.steam_app_id or "").strip()
        if (
            plugin.custom_cover_path
            or plugin.cover_url
            or not (app_id.isascii() and app_id.isdecimal())
        ):
            return None

        root = _cache_dir(plugin)
        local = find_steam_app_artwork(app_id, card_only=True)
        base = f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{app_id}"
        with _get_cover_session_cls()() as session:
            for name in ("capsule_616x353", "header"):
                if local and (name == "header" or local.stem == name):
                    data = _read_steam_card(local)
                    if data:
                        return data
                    local = None
                cached = root / f"steam-{app_id}-{name}.jpg"
                if not cached.resolve().is_relative_to(root.resolve()):
                    continue
                if data := _read_steam_card(cached):
                    return data
                if data := _fetch_cover_image(plugin, session, f"{base}/{name}.jpg"):
                    try:
                        atomic_write_bytes(cached, data)
                    except OSError as err:
                        logger.warning("Could not cache Steam card artwork %s: %s", cached, err)
                    return data
    return None


def _resolve_game_cover_path(
    plugin: BaseGamePlugin,
    download_if_missing: bool,
    *,
    original: bool,
) -> Path | None:
    plugin = replace(plugin)
    pair = _cached_pair(plugin, require_thumbnail=not original)
    if pair:
        return pair[0 if original else 1]
    sources: list[Path] = []
    if plugin.custom_cover_path:
        sources.append(Path(plugin.custom_cover_path))
    local = find_steam_app_artwork(plugin.steam_app_id, prefer_high_resolution=True)
    if local and not plugin.cover_url:
        sources.append(local)
    for source in sources:
        try:
            if source.is_file():
                pair = _save_pair(plugin, source.read_bytes(), source.stat().st_mtime_ns)
                return pair[0 if original else 1]
        except (OSError, ValueError) as err:
            logger.warning("Could not cache game artwork %s: %s", source, err)
    if download_if_missing:
        urls = [plugin.cover_url] if plugin.cover_url else []
        if plugin.steam_app_id:
            base = f"https://cdn.cloudflare.steamstatic.com/steam/apps/{plugin.steam_app_id}"
            urls.extend(
                f"{base}/{name}.jpg"
                for name in (
                    "library_hero",
                    "library_600x900",
                    "capsule_616x353",
                    "header",
                )
            )
        with _get_cover_session_cls()() as session:
            for url in urls:
                data = _fetch_cover_image(plugin, session, url)
                if data is None:
                    continue
                try:
                    pair = _save_pair(plugin, data)
                    return pair[0 if original else 1]
                except (OSError, ValueError) as err:
                    logger.warning(
                        "Could not cache game artwork for %s: %s", plugin.domain_name, err
                    )
    pair = _cached_pair(plugin, allow_previous_source=True, require_thumbnail=not original)
    if pair:
        return pair[0 if original else 1]
    return None


def set_custom_game_cover(
    plugin: BaseGamePlugin,
    image_path: Path | str,
    *,
    create_only: bool = False,
) -> Path | None:
    """Copy custom artwork and publish its thumbnail before notifying consumers."""
    source = Path(image_path)
    with _cover_lock(plugin):
        previous = plugin.custom_cover_path
        from dunamodmanager.core.plugins.registry import plugin_registry

        try:
            data = source.read_bytes()
            mtime = source.stat().st_mtime_ns
            plugin.custom_cover_path = str(source.resolve())

            def _persist() -> None:
                if create_only:
                    plugin_registry.save_plugin(plugin, app_config=config, create_only=True)
                else:
                    plugin_registry.save_plugin(plugin)

            pair = _save_pair(plugin, data, mtime, _persist)
        except (OSError, ValueError) as err:
            plugin.custom_cover_path = previous
            logger.warning("Could not set custom game artwork %s: %s", source, err)
            return None
        except Exception:
            plugin.custom_cover_path = previous
            raise
    _notify_cover_updated(plugin)
    return pair[1]


def _notify_cover_updated(plugin: BaseGamePlugin) -> None:
    from dunamodmanager.core.events import GameCoverArtUpdated, event_bus

    event_bus.publish(GameCoverArtUpdated(domain_name=plugin.domain_name))


def save_remote_game_cover(plugin: BaseGamePlugin, *, create_only: bool = False) -> None:
    """Install the requested remote cover and save its configuration together."""
    from dunamodmanager.core.plugins.registry import plugin_registry

    if not plugin.cover_url:
        raise CoverDownloadError("Enter an HTTP or HTTPS image URL")
    with _cover_lock(plugin), _get_cover_session_cls()() as session:
        data = _fetch_cover_image(plugin, session, plugin.cover_url, explicit=True)
        assert data is not None

        def _persist() -> None:
            if create_only:
                plugin_registry.save_plugin(plugin, app_config=config, create_only=True)
            else:
                plugin_registry.save_plugin(plugin)

        _save_pair(plugin, data, persist_settings=_persist)
    _notify_cover_updated(plugin)


def _invalidate_game_cover(plugin: BaseGamePlugin) -> None:
    root = _cache_dir(plugin)
    if root.exists():
        shutil.rmtree(root)


def refresh_game_cover(plugin: BaseGamePlugin) -> Path | None:
    """Resolve a changed source, retaining the previous artwork on fetch failure."""
    with _cover_lock(plugin):
        if plugin.cover_url:
            with _cover_locks_guard:
                _remote_failures.pop((str(_cache_dir(plugin)), plugin.cover_url), None)
        result = _resolve_game_cover_path(plugin, True, original=False)
    _notify_cover_updated(plugin)
    return result


def reset_game_cover(plugin: BaseGamePlugin) -> Path | None:
    """Forget custom artwork and resolve both cache variants from default sources."""
    from dunamodmanager.core.plugins.registry import plugin_registry

    with _cover_lock(plugin):
        previous = plugin.custom_cover_path
        plugin.custom_cover_path = None
        try:
            plugin_registry.save_plugin(plugin)
        except Exception:
            plugin.custom_cover_path = previous
            raise
        _invalidate_game_cover(plugin)
    result = get_game_cover_path(plugin)
    _notify_cover_updated(plugin)
    return result


def __getattr__(name: str) -> Any:
    if name == "requests":
        return _get_requests()
    if name == "_CoverSession":
        return _get_cover_session_cls()
    if name == "USER_AGENT":
        return _get_user_agent()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
