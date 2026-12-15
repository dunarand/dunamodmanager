from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Callable

from gi.repository import Gio, GLib

from dunamodmanager.gui.utils.async_helpers import run_in_background

logger = logging.getLogger(__name__)


class StagingWatcher:
    """Recursively monitors a staging directory using Gio.FileMonitor with debounce coalescing."""

    def __init__(
        self,
        on_settled: Callable[[Path, Any], None],
        debounce_ms: int = 300,
    ) -> None:
        self._on_settled = on_settled
        self._debounce_ms = debounce_ms
        self._monitors: list[Gio.FileMonitor] = []
        self._monitor_handlers: dict[Gio.FileMonitor, int] = {}
        self._monitored_paths: set[Path] = set()
        self._debounce_id: int = 0
        self._generation = 0
        self._current_dir: Path | None = None
        self._current_key: Any = None

    def start_watching(self, staging_dir: Path, key: Any) -> None:
        """Recursively monitor staging directory and subdirectories for the active mod."""
        if self._current_dir == staging_dir and self._current_key == key and self._monitors:
            return

        self.stop_watching()
        self._current_key = key
        self._current_dir = staging_dir

        self._watch_subdir_recursive(staging_dir)

    def stop_watching(self) -> None:
        """Cancel and clean up all active staging directory monitors."""
        self._generation += 1
        if self._debounce_id != 0:
            GLib.source_remove(self._debounce_id)
            self._debounce_id = 0
        for mon in self._monitors:
            handler_id = self._monitor_handlers.pop(mon, None)
            if handler_id is not None and mon.handler_is_connected(handler_id):
                mon.disconnect(handler_id)
            try:
                mon.cancel()
            except Exception as e:
                logger.debug("Error cancelling staging monitor: %s", e)
        self._monitors.clear()
        self._monitored_paths.clear()
        self._current_key = None
        self._current_dir = None

    def refresh_subdirs(self) -> None:
        """Re-scan and attach monitors to newly created subdirectories."""
        if self._current_dir:
            self._watch_subdir_recursive(self._current_dir)

    def _watch_subdir_recursive(self, root_dir: Path, max_dirs: int = 250) -> None:
        """Attach monitors to root_dir and its subdirectories up to max_dirs."""
        generation = self._generation

        def _find_dirs() -> list[Path]:
            if not root_dir.is_dir() or root_dir.is_symlink():
                return []
            dirs_to_watch = [root_dir]
            for root, subdirs, _files in os.walk(root_dir):
                for sd in subdirs:
                    if len(dirs_to_watch) >= max_dirs:
                        break
                    path = Path(root) / sd
                    if path.is_dir() and not path.is_symlink():
                        dirs_to_watch.append(path)
                if len(dirs_to_watch) >= max_dirs:
                    break
            return dirs_to_watch

        def _attach(dirs_to_watch: list[Path]) -> None:
            if generation != self._generation:
                return
            for directory in dirs_to_watch:
                self._add_single_monitor(directory)

        run_in_background(_find_dirs, _attach)

    def _add_single_monitor(self, d: Path) -> None:
        if d in self._monitored_paths:
            return
        try:
            gfile = Gio.File.new_for_path(str(d))
            mon = gfile.monitor_directory(Gio.FileMonitorFlags.NONE, None)
            self._monitor_handlers[mon] = mon.connect("changed", self._on_file_changed)
            self._monitors.append(mon)
            self._monitored_paths.add(d)
        except Exception as e:
            logger.debug("Failed to create monitor for %s: %s", d, e)

    def _on_file_changed(
        self,
        _monitor: Gio.FileMonitor,
        file: Gio.File,
        _other_file: Gio.File,
        event_type: Gio.FileMonitorEvent,
    ) -> None:
        """Handle change event inside active mod's staging tree."""
        path_str = file.get_path()
        if not path_str or Path(path_str).name.startswith(".dmm_"):
            return

        # Debounce refresh to coalesce multi-file writes / unzips
        if self._debounce_id != 0:
            GLib.source_remove(self._debounce_id)
        self._debounce_id = GLib.timeout_add(self._debounce_ms, self._on_debounce_timeout)

    def _on_debounce_timeout(self) -> bool:
        self._debounce_id = 0
        st_dir = self._current_dir
        st_key = self._current_key
        if not st_dir or st_key is None:
            return False

        self.refresh_subdirs()
        self._on_settled(st_dir, st_key)
        return False
