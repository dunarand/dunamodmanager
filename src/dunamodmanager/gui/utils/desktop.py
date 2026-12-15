"""Desktop integration utilities for launching URLs, file managers, and game processes."""

import logging
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)


def open_url(url: str) -> None:
    """Open an absolute HTTP(S) URL; local paths use open_path instead.

    Remote descriptions may supply these URLs. Other protocols must be handled
    by a dedicated application handler, never by the desktop fallback.
    """
    if not url or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url):
        return
    try:
        parsed = urlsplit(url)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            return
        # Accessing port also rejects malformed/non-numeric/out-of-range ports.
        _ = parsed.port
    except ValueError:
        return
    try:
        subprocess.Popen(["xdg-open", url])
    except Exception as e:
        logger.error(f"Failed to open URL '{url}': {e}")


def open_path(path: Path | str) -> None:
    """Open a file or directory with its default application using xdg-open."""
    if not path:
        return
    p = str(path)
    try:
        subprocess.Popen(["xdg-open", p])
    except Exception as e:
        logger.error(f"Failed to open path '{p}': {e}")


def _reveal_via_dbus_async(p: Path) -> None:
    """Invoke org.freedesktop.FileManager1.ShowItems asynchronously, falling back to open_path."""
    from gi.repository import Gio, GLib  # type: ignore[attr-defined]

    from dunamodmanager.gui.utils.async_helpers import run_in_background

    def _prepare_target() -> tuple[str | None, Path]:
        target_dir = p.parent if p.is_file() else p
        try:
            return p.resolve().as_uri(), target_dir
        except (OSError, RuntimeError) as e:
            logger.debug("Could not resolve file manager target %s: %s", p, e)
            return None, target_dir

    def _on_target_ready(target: tuple[str | None, Path]) -> None:
        uri, target_dir = target
        if uri is None:
            open_path(target_dir)
            return

        def _on_call_done(connection: Gio.DBusConnection, res: Gio.AsyncResult) -> None:
            try:
                connection.call_finish(res)
            except Exception as e:
                logger.debug("DBus ShowItems failed: %s, falling back to xdg-open", e)
                open_path(target_dir)

        def _on_bus_ready(_source: object, res: Gio.AsyncResult) -> None:
            try:
                bus = Gio.bus_get_finish(res)
                bus.call(
                    "org.freedesktop.FileManager1",
                    "/org/freedesktop/FileManager1",
                    "org.freedesktop.FileManager1",
                    "ShowItems",
                    GLib.Variant("(ass)", ([uri], "")),
                    None,
                    Gio.DBusCallFlags.NONE,
                    -1,
                    None,
                    _on_call_done,
                )
            except Exception as e:
                logger.debug("DBus session bus failed: %s, falling back to xdg-open", e)
                open_path(target_dir)

        try:
            Gio.bus_get(Gio.BusType.SESSION, None, _on_bus_ready)
        except Exception as e:
            logger.debug("DBus request setup failed: %s, falling back to xdg-open", e)
            open_path(target_dir)

    def _on_target_error(_error: Exception) -> None:
        open_path(p)

    run_in_background(_prepare_target, _on_target_ready, _on_target_error)


def reveal_in_file_manager(path: Path | str, parent: Any = None) -> None:
    """Highlight a file in the user's file manager without blocking the GTK main loop."""
    if not path:
        return
    p = Path(path)

    def _fallback() -> None:
        try:
            _reveal_via_dbus_async(p)
        except Exception as e:
            logger.debug("Async DBus fallback setup failed: %s", e)
            open_path(p)

    try:
        import gi

        gi.require_version("Gtk", "4.0")
        from gi.repository import Gio, GLib, Gtk  # type: ignore[attr-defined]

        launcher = Gtk.FileLauncher.new(Gio.File.new_for_path(str(p)))
        parent_win = parent if isinstance(parent, Gtk.Window) else None

        def _on_launch_done(source: Gtk.FileLauncher, res: Gio.AsyncResult) -> None:
            try:
                source.open_containing_folder_finish(res)
            except Exception as err:
                if isinstance(err, GLib.Error) and (
                    err.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED)
                    or err.matches(Gtk.dialog_error_quark(), Gtk.DialogError.CANCELLED)
                    or err.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED)
                ):
                    return
                logger.debug(
                    "Gtk.FileLauncher.open_containing_folder failed: %s, trying async DBus", err
                )
                _fallback()

        launcher.open_containing_folder(parent_win, None, _on_launch_done)
        return
    except Exception as e:
        logger.debug("Gtk.FileLauncher unavailable: %s, trying async DBus", e)

    _fallback()


show_in_file_manager = reveal_in_file_manager


def launch_game_process(command: Sequence[str]) -> subprocess.Popen[bytes] | None:
    """Launch a game executable command asynchronously."""
    if not command:
        logger.warning("Attempted to launch empty game command.")
        return None
    try:
        cmd_list = list(command)
        proc = subprocess.Popen(cmd_list)
        logger.info(f"Launched process: {' '.join(cmd_list)} (PID: {proc.pid})")
        return proc
    except Exception as e:
        logger.error(f"Failed to launch game process {' '.join(command)}: {e}")
        return None
