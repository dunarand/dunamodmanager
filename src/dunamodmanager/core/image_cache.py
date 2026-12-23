"""Parent-UUID cover storage. All filesystem entry points belong in workers."""

import logging
import os
import shutil
import tempfile
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urljoin, urlparse

import requests

from dunamodmanager.core.config import config
from dunamodmanager.core.models.mod_identity import normalize_mod_uid
from dunamodmanager.core.utils.fs import atomic_write_bytes

logger = logging.getLogger(__name__)
COVER_EXTENSIONS = (".jpg", ".png", ".jpeg", ".webp")
_FORMAT_EXTENSIONS = {
    "png": ".png",
    "jpeg": ".jpg",
    "webp": ".webp",
}
MAX_COVER_BYTES = 10 * 1024 * 1024
MAX_COVER_DIMENSION = 8192
MAX_COVER_PIXELS = 32 * 1024 * 1024
MAX_COVER_REDIRECTS = 5
_lock = threading.RLock()
_revisions: dict[str, int] = {}
_cover_executor: ThreadPoolExecutor | None = None
_cover_condition = threading.Condition()
_cover_futures: set[Future[None]] = set()
_validated_covers: OrderedDict[Path, tuple[int, int]] = OrderedDict()


def _cover_finished(future: Future[None]) -> None:
    with _cover_condition:
        _cover_futures.discard(future)
        _cover_condition.notify_all()


def shutdown_cover_executor(timeout: float = 5.0) -> bool:
    """Cancel queued covers and wait up to timeout seconds for active covers."""
    global _cover_executor
    with _cover_condition:
        executor, _cover_executor = _cover_executor, None
        pending = _cover_futures.copy()
    if executor is not None:
        executor.shutdown(wait=False, cancel_futures=True)
    with _cover_condition:
        return _cover_condition.wait_for(
            lambda: pending.isdisjoint(_cover_futures), timeout=timeout
        )


def _remember_validated_cover(path: Path) -> None:
    info = path.stat()
    _validated_covers[path] = (info.st_mtime_ns, info.st_size)
    _validated_covers.move_to_end(path)
    while len(_validated_covers) > 2048:
        _validated_covers.popitem(last=False)


def _read_bounded_image(path: Path) -> bytes:
    with path.open("rb") as source:
        data = source.read(MAX_COVER_BYTES + 1)
    if len(data) > MAX_COVER_BYTES:
        raise ValueError("Cover image exceeds byte limit")
    return data


def sanitize_remote_cover_url(url: Any) -> str | None:
    """Keep only HTTP(S) cover URLs supplied by remote provider APIs."""
    if not isinstance(url, str):
        return None
    candidate = url.strip()
    if not candidate:
        return None
    parsed = urlparse(candidate)
    if parsed.scheme in ("http", "https") and parsed.hostname:
        return candidate
    return None


def _has_supported_image_signature(data: bytes) -> bool:
    return (
        data.startswith(b"\x89PNG\r\n\x1a\n")
        or data.startswith(b"\xff\xd8\xff")
        or (len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP")
    )


def is_valid_image(target: Path | bytes | str) -> bool:
    """Inspect format and dimensions before asking the native decoder to allocate pixels."""
    try:
        data = _read_bounded_image(Path(target)) if isinstance(target, (Path, str)) else target
        if not data or len(data) > MAX_COVER_BYTES or not _has_supported_image_signature(data):
            return False
        import gi

        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import GdkPixbuf

        # get_file_info reads image headers without allocating the full pixel buffer.
        with tempfile.NamedTemporaryFile() as image:
            image.write(data)
            image.flush()
            image_format, width, height = GdkPixbuf.Pixbuf.get_file_info(image.name)
            if (
                image_format is None
                or image_format.get_name() not in ("png", "jpeg", "webp")
                or width <= 0
                or height <= 0
                or width > MAX_COVER_DIMENSION
                or height > MAX_COVER_DIMENSION
                or width * height > MAX_COVER_PIXELS
            ):
                return False
            pixbuf = GdkPixbuf.Pixbuf.new_from_file(image.name)
            return (
                pixbuf is not None and pixbuf.get_width() == width and pixbuf.get_height() == height
            )
    except Exception:
        logger.debug("Cover image validation failed", exc_info=True)
        return False


def _detect_image_extension(data: bytes) -> str | None:
    """Inspect validated image header bytes to derive the canonical file extension."""
    try:
        import gi

        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import GdkPixbuf

        with tempfile.NamedTemporaryFile() as image:
            image.write(data)
            image.flush()
            image_format, _, _ = GdkPixbuf.Pixbuf.get_file_info(image.name)
            format_name = image_format.get_name() if image_format is not None else None
            if not format_name:
                return None
            return _FORMAT_EXTENSIONS.get(format_name)
    except Exception:
        logger.debug("Cover image format detection failed", exc_info=True)
        return None


def is_corrupted_image(target: Path | bytes | str) -> bool:
    """Return whether the image is unsupported, oversized, or undecodable."""
    return not is_valid_image(target)


def _fetch_remote_image(url: str) -> tuple[bytes, str]:
    for redirect in range(MAX_COVER_REDIRECTS + 1):
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError("Unsupported cover URL")
        with requests.get(url, timeout=10, stream=True, allow_redirects=False) as response:
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("Location")
                if not location or redirect == MAX_COVER_REDIRECTS:
                    raise ValueError("Invalid cover redirect")
                next_url = urljoin(url, location)
                if parsed.scheme == "https" and urlparse(next_url).scheme != "https":
                    raise ValueError("Insecure cover redirect")
                url = next_url
                continue
            response.raise_for_status()
            chunks = []
            size = 0
            for chunk in response.iter_content(chunk_size=64 * 1024):
                size += len(chunk)
                if size > MAX_COVER_BYTES:
                    raise ValueError("Cover image exceeds byte limit")
                chunks.append(chunk)
            return b"".join(chunks), Path(parsed.path).suffix
    raise ValueError("Too many cover redirects")


def _cover_path(mod_uid: str, ext: str) -> Path:
    root = config.image_cache_dir
    path = root / f"{mod_uid}{ext}"
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("Cover path escapes image cache")
    return path


def get_cached_cover_path(mod_uid: str) -> Path | None:
    """Find a nonempty cover shared by every file/component of a parent."""
    mod_uid = normalize_mod_uid(mod_uid)
    with _lock:
        for ext in COVER_EXTENSIONS:
            path = _cover_path(mod_uid, ext)
            if path.is_file() and path.stat().st_size:
                return path
    return None


def invalidate_cover_image(mod_uid: str) -> int:
    """Remove all cover formats and cancel pending writes for this parent."""
    mod_uid = normalize_mod_uid(mod_uid)
    with _lock:
        _revisions[mod_uid] = _revisions.get(mod_uid, 0) + 1
        paths = [_cover_path(mod_uid, ext) for ext in COVER_EXTENSIONS]
        removed = 0
        for path in paths:
            _validated_covers.pop(path, None)
            if path.is_file():
                path.unlink()
                removed += 1
        return removed


@contextmanager
def _backup_existing_covers(paths: list[Path]) -> Iterator[dict[Path, Path]]:
    existing = [path for path in paths if path.is_file()]
    if not existing:
        yield {}
        return
    with tempfile.TemporaryDirectory(
        prefix=".cover_backup_", dir=config.image_cache_dir
    ) as backup_dir:
        backups: dict[Path, Path] = {}
        backup_root = Path(backup_dir)
        for path in existing:
            backup = backup_root / path.name
            try:
                os.link(path, backup)
            except OSError:
                shutil.copy2(path, backup)
            backups[path] = backup
        yield backups


def _restore_cover_backups(paths: list[Path], backups: dict[Path, Path]) -> None:
    for path in paths:
        backup = backups.get(path)
        if backup is not None:
            os.replace(backup, path)
        else:
            path.unlink(missing_ok=True)


def save_cover_image_bytes(mod_uid: str, data: bytes, suffix: str = ".jpg") -> Path:
    """Atomically replace a parent cover, retaining the old image on write failure."""
    mod_uid = normalize_mod_uid(mod_uid)
    if not data:
        raise ValueError("Cover image is empty")
    if not is_valid_image(data):
        raise ValueError("Cover image is corrupted")
    detected_ext = _detect_image_extension(data)
    ext = detected_ext or (suffix.lower() if suffix.lower() in COVER_EXTENSIONS else ".jpg")
    with _lock:
        paths = {suffix: _cover_path(mod_uid, suffix) for suffix in COVER_EXTENSIONS}
        target = paths[ext]
        with _backup_existing_covers(list(paths.values())) as backups:
            atomic_write_bytes(target, data)
            _revisions[mod_uid] = _revisions.get(mod_uid, 0) + 1
            removed = []
            try:
                for other_ext, path in paths.items():
                    if other_ext != ext and path.is_file():
                        path.unlink()
                        removed.append(path)
            except OSError:
                # A failed format switch must not expose a new cover beside stale art.
                _restore_cover_backups([target, *removed], backups)
                raise

        _remember_validated_cover(target)
        return target


def save_local_cover_image(mod_uid: str, source_image: Path | str) -> Path:
    """Copy a chosen local image into UUID storage; call from a worker."""
    mod_uid = normalize_mod_uid(mod_uid)
    src = Path(source_image)
    return save_cover_image_bytes(mod_uid, _read_bounded_image(src), src.suffix)


@contextmanager
def local_cover_update(mod_uid: str, source_image: Path | str) -> Iterator[Path]:
    """Restore prior cover formats when the owner's metadata save fails."""
    mod_uid = normalize_mod_uid(mod_uid)
    with _lock:
        paths = [_cover_path(mod_uid, ext) for ext in COVER_EXTENSIONS]
        with _backup_existing_covers(paths) as backups:
            try:
                yield save_local_cover_image(mod_uid, source_image)
            except Exception:
                _revisions[mod_uid] = _revisions.get(mod_uid, 0) + 1
                _restore_cover_backups(paths, backups)
                raise


def _dispatch(
    callback: Callable[[Path | None], None],
    result: Path | None,
    dispatcher: Callable[[Callable[[Path | None], bool], Path | None], object] | None,
) -> None:
    def deliver(value: Path | None) -> bool:
        callback(value)
        return False

    if dispatcher is not None:
        dispatcher(deliver, result)
    else:
        from gi.repository import GLib

        GLib.idle_add(deliver, result)


def fetch_cover_image_async(
    mod_uid: str,
    picture_url: str | None,
    callback: Callable[[Path | None], None],
    dispatcher: Callable[[Callable[[Path | None], bool], Path | None], object] | None = None,
) -> Future[None]:
    """Resolve disk/local/remote covers entirely off the GTK thread.

    Local metadata references are accepted only within app-owned cover storage.
    Concurrent replacement or invalidation supersedes a pending fetch.
    Callbacks are always dispatched, including cache hits and missing URLs.
    """
    mod_uid = normalize_mod_uid(mod_uid)

    def _worker() -> None:
        result = None
        resolved_url = picture_url
        try:
            with _lock:
                revision = _revisions.get(mod_uid, 0)
                result = get_cached_cover_path(mod_uid)
            needs_validation = False
            if result is not None:
                with _lock:
                    if _revisions.get(mod_uid, 0) != revision:
                        result = get_cached_cover_path(mod_uid)
                    else:
                        info = result.stat()
                        needs_validation = _validated_covers.get(result) != (
                            info.st_mtime_ns,
                            info.st_size,
                        )
            if result is not None and needs_validation and is_corrupted_image(result):
                logger.warning("Cached cover for mod %s (%s) is invalid", mod_uid, result)
                # Keep legacy artwork on disk if validation or a replacement fails.
                result = None
            elif result is not None and needs_validation:
                with _lock:
                    if _revisions.get(mod_uid, 0) != revision:
                        result = get_cached_cover_path(mod_uid)
                    else:
                        _remember_validated_cover(result)
            if result is None and resolved_url:
                from dunamodmanager.core.dev import dev_harness

                if dev_harness.is_scenario_initializing:
                    dev_harness.wait_for_scenario_runtime()
                    if dev_harness.is_scenario_initializing or dev_harness.scenario_init_error:
                        raise RuntimeError("Scenario runtime unavailable for cover request")
                try:
                    if dev_harness.archive_server_port != 8765:
                        resolved_url = resolved_url.replace(
                            "127.0.0.1:8765", f"127.0.0.1:{dev_harness.archive_server_port}"
                        ).replace("localhost:8765", f"127.0.0.1:{dev_harness.archive_server_port}")
                except Exception as e:
                    logger.debug("Failed normalizing dev archive server port for cover: %s", e)
                parsed = urlparse(resolved_url)
                if parsed.scheme == "file" and parsed.netloc in ("", "localhost"):
                    source = Path(unquote(parsed.path))
                elif not parsed.scheme and Path(resolved_url).is_absolute():
                    source = Path(resolved_url)
                else:
                    source = None
                if source is not None:
                    if not source.resolve().is_relative_to(config.image_cache_dir.resolve()):
                        raise ValueError("Local cover metadata is outside the image cache")
                    data, ext = _read_bounded_image(source), source.suffix
                else:
                    data, ext = _fetch_remote_image(resolved_url)
                with _lock:
                    if _revisions.get(mod_uid, 0) == revision:
                        result = save_cover_image_bytes(mod_uid, data, ext)
                    else:
                        result = get_cached_cover_path(mod_uid)
        except FileNotFoundError:
            result = None
        except Exception:
            result = None
            logger.debug("Failed to resolve cover for mod %s", mod_uid, exc_info=True)
        _dispatch(callback, result, dispatcher)

    global _cover_executor
    with _cover_condition:
        if _cover_executor is None:
            _cover_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="DMM-Cover")
        future = _cover_executor.submit(_worker)
        _cover_futures.add(future)
        future.add_done_callback(_cover_finished)
        return future
