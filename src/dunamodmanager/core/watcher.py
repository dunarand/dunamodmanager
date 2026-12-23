from __future__ import annotations

import fcntl
import logging
from concurrent.futures import Future, ThreadPoolExecutor, wait
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any, Callable

from dunamodmanager.core.archive_publication import registered_archive_owners
from dunamodmanager.core.config import config
from dunamodmanager.core.constants.archive import (
    MOD_PACKAGE_EXTENSIONS,
    TEMP_DOWNLOAD_SUFFIXES,
)
from dunamodmanager.core.db import DatabaseManager
from dunamodmanager.core.parser import extract_mod_info
from dunamodmanager.core.services.offsite_service import OffsiteModService

if TYPE_CHECKING:
    from gi.repository import Gio


logger = logging.getLogger(__name__)


class DirectoryWatcher:
    """Uses Gio.FileMonitor to watch the downloads and staged directories."""

    def __init__(
        self,
        db: DatabaseManager,
        on_changed: Callable[[], None] | None = None,
        manager: Any | None = None,
    ) -> None:
        self.db = db
        self.manager = manager
        self.monitors: list[Gio.FileMonitor] = []
        self._monitor_handlers: list[tuple[Gio.FileMonitor, int]] = []
        self.on_changed = on_changed
        self._debounce_source_id = 0
        self._plugin_source_id = 0
        self._changed_plugin_domains: set[str] = set()
        self._notification_lock = Lock()
        self._idle_source_ids: set[int] = set()
        self._executor: ThreadPoolExecutor | None = None
        self._pending_scans: set[Future[None]] = set()
        self._generation = 0

    @staticmethod
    def _is_file_ready(path: Path) -> bool:
        """Check if file is non-zero, readable, and not exclusively locked."""
        try:
            if not path.is_file() or path.stat().st_size == 0:
                return False
            with open(path, "rb") as f:
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                except (BlockingIOError, OSError) as e:
                    logger.debug("File lock check failed for %s: %s", path, e)
                    return False
                f.read(16)
            return True
        except (OSError, PermissionError) as e:
            logger.debug("File readiness check failed for %s: %s", path, e)
            return False

    def _trigger_changed(self) -> None:
        from gi.repository import GLib

        if not self.on_changed:
            return

        if self._debounce_source_id != 0:
            GLib.source_remove(self._debounce_source_id)

        self._debounce_source_id = GLib.timeout_add(1000, self._emit_changed)

    def _emit_changed(self) -> bool:
        self._debounce_source_id = 0
        if self.on_changed:
            self.on_changed()
        return False

    def _submit(self, task: Callable[[], None]) -> None:
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="DMM-Watcher")
        self._pending_scans = {future for future in self._pending_scans if not future.done()}
        self._pending_scans.add(self._executor.submit(task))

    def _queue_notification(self, generation: int, notify: Callable[[], None]) -> None:
        from gi.repository import GLib

        def deliver() -> bool:
            with self._notification_lock:
                self._idle_source_ids.discard(source_id)
                current = generation == self._generation
            if current:
                notify()
            return GLib.SOURCE_REMOVE

        with self._notification_lock:
            if generation == self._generation:
                source_id = GLib.idle_add(deliver)
                self._idle_source_ids.add(source_id)

    def start(self) -> None:
        """Start watching directories for all managed games and plugins."""
        from dunamodmanager.core.plugins.registry import plugin_registry

        self.stop(
            timeout=0, shutdown_executor=False
        )  # Clear existing monitors without overlapping workers
        self._watch_plugins_dir()
        for plugin in plugin_registry.get_all_plugins():
            if plugin.deployment_root:
                self._watch_game_dirs(plugin.domain_name)

    def stop(self, timeout: float = 2.0, *, shutdown_executor: bool = True) -> bool:
        """Stop all monitors and report whether outstanding scans drained."""
        with self._notification_lock:
            self._generation += 1
            if self._idle_source_ids:
                from gi.repository import GLib

                for source_id in self._idle_source_ids:
                    GLib.source_remove(source_id)
                self._idle_source_ids.clear()
        if shutdown_executor and self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = None
        else:
            for future in list(self._pending_scans):
                future.cancel()
        for m, hid in self._monitor_handlers:
            try:
                if hid and m.handler_is_connected(hid):
                    m.disconnect(hid)
            except Exception as e:
                logger.debug("Failed to disconnect monitor handler %s: %s", hid, e)

        for m in self.monitors:
            try:
                m.cancel()
            except Exception as e:
                logger.debug("Failed to cancel monitor: %s", e)

        self._monitor_handlers.clear()
        self.monitors.clear()

        if self._debounce_source_id or self._plugin_source_id:
            from gi.repository import GLib

            if self._debounce_source_id:
                GLib.source_remove(self._debounce_source_id)
                self._debounce_source_id = 0
            if self._plugin_source_id:
                GLib.source_remove(self._plugin_source_id)
                self._plugin_source_id = 0
        self._changed_plugin_domains.clear()
        _, self._pending_scans = wait(
            [future for future in self._pending_scans if not future.done()], timeout=timeout
        )
        return not self._pending_scans

    def _watch_plugins_dir(self) -> None:
        """Watch user plugins directory for additions, modifications, and deletions."""
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio

        plugins_dir = config.config_dir / "plugins"
        try:
            plugins_dir.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.error("Failed to create plugins dir for watcher: %s", e)
            return

        p_file = Gio.File.new_for_path(str(plugins_dir))
        p_monitor = p_file.monitor_directory(Gio.FileMonitorFlags.NONE, None)
        hid = p_monitor.connect("changed", self._on_plugins_changed)
        self.monitors.append(p_monitor)
        self._monitor_handlers.append((p_monitor, hid))

    def _on_plugins_changed(
        self,
        monitor: Gio.FileMonitor,
        file: Gio.File,
        other_file: Gio.File,
        event_type: Gio.FileMonitorEvent,
    ) -> None:
        from gi.repository import Gio, GLib

        path_str = file.get_path()
        if not path_str:
            return

        p = Path(path_str)
        is_config_file = p.suffix.lower() in (".yaml", ".yml", ".json")
        is_dir_change = event_type in (
            Gio.FileMonitorEvent.CREATED,
            Gio.FileMonitorEvent.DELETED,
            Gio.FileMonitorEvent.CHANGES_DONE_HINT,
        )

        if not (is_config_file or is_dir_change):
            return

        domain = p.parent.name if p.name.lower() in ("game.yaml", "game.yml") else p.stem
        self._changed_plugin_domains.add(domain)
        if self._plugin_source_id:
            GLib.source_remove(self._plugin_source_id)
        self._plugin_source_id = GLib.timeout_add(1000, self._reload_plugins)

    def _reload_plugins(self) -> bool:
        from dunamodmanager.core.events import GamePluginsChanged, event_bus
        from dunamodmanager.core.plugins.registry import plugin_registry

        self._plugin_source_id = 0
        domains = sorted(self._changed_plugin_domains)
        self._changed_plugin_domains.clear()
        generation = self._generation

        def notify() -> None:
            for domain in domains:
                if generation != self._generation:
                    return
                event_bus.publish(GamePluginsChanged(domain_name=domain))
            if generation == self._generation:
                self._trigger_changed()

        def reload() -> None:
            if generation != self._generation:
                return
            try:
                plugin_registry.reload_all()
            except Exception:
                logger.exception("Failed reloading game plugins")
            else:
                self._queue_notification(generation, notify)

        self._submit(reload)
        return False

    def _watch_game_dirs(self, game_domain: str) -> None:
        from gi.repository import Gio

        # Watch downloads
        download_dir = config.get_game_download_dir(game_domain)
        if not download_dir.exists():
            try:
                download_dir.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                logger.error("Failed to create download dir for watcher: %s", e)
                download_dir = None

        if download_dir and download_dir.exists():
            dl_file = Gio.File.new_for_path(str(download_dir))
            dl_monitor = dl_file.monitor_directory(Gio.FileMonitorFlags.NONE, None)
            dl_hid = dl_monitor.connect("changed", self._on_download_changed, game_domain)
            self.monitors.append(dl_monitor)
            self._monitor_handlers.append((dl_monitor, dl_hid))

        # Watch top-level staging directory
        staging_dir = config.get_game_staging_dir(game_domain)
        if not staging_dir.exists():
            try:
                staging_dir.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                logger.error("Failed to create staging dir for watcher: %s", e)
                staging_dir = None

        if staging_dir and staging_dir.exists():
            st_file = Gio.File.new_for_path(str(staging_dir))
            st_monitor = st_file.monitor_directory(Gio.FileMonitorFlags.NONE, None)
            st_hid = st_monitor.connect("changed", self._on_staging_root_changed, game_domain)
            self.monitors.append(st_monitor)
            self._monitor_handlers.append((st_monitor, st_hid))

    def _on_staging_root_changed(
        self,
        monitor: Gio.FileMonitor,
        file: Gio.File,
        other_file: Gio.File,
        event_type: Gio.FileMonitorEvent,
        game_domain: str,
    ) -> None:
        path_str = file.get_path()
        if not path_str:
            return
        logger.debug("Watcher detected staging root event: %s on %s", event_type, path_str)
        self._trigger_changed()

    def _on_download_changed(
        self,
        monitor: Gio.FileMonitor,
        file: Gio.File,
        other_file: Gio.File,
        event_type: Gio.FileMonitorEvent,
        game_domain: str,
    ) -> None:
        from gi.repository import Gio

        path_str = file.get_path()
        if not path_str:
            return

        path = Path(path_str)
        file_name = path.name

        # Ignore temporary / partial files
        if file_name.lower().endswith(TEMP_DOWNLOAD_SUFFIXES):
            return

        # Ignore files currently managed by the active download queue
        from dunamodmanager.core.downloader import downloader

        active_jobs = downloader.get_jobs()
        active_names = {j.expected_filename for j in active_jobs if j.expected_filename} | {
            j.file_path.name for j in active_jobs if j.file_path is not None
        }
        if file_name in active_names:
            return

        if event_type not in (
            Gio.FileMonitorEvent.DELETED,
            Gio.FileMonitorEvent.CREATED,
            Gio.FileMonitorEvent.MOVED_IN,
            Gio.FileMonitorEvent.CHANGES_DONE_HINT,
        ):
            return
        generation = self._generation

        def process() -> None:
            if generation != self._generation:
                return
            try:
                if self._process_download_change(path, event_type, game_domain):
                    self._queue_notification(generation, self._trigger_changed)
            except Exception:
                logger.exception("Failed processing download directory change for %s", path)

        self._submit(process)

    def _process_download_change(
        self, path: Path, event_type: Gio.FileMonitorEvent, game_domain: str
    ) -> bool:
        """Read archives and update their records on the watcher worker."""
        from gi.repository import Gio

        file_name = path.name
        if event_type == Gio.FileMonitorEvent.DELETED:
            logger.debug("Watcher detected deletion: %s", file_name)
            with self.db.get_connection() as conn:
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                owners = registered_archive_owners(conn, game_domain, file_name)
                if not owners:
                    owners = {
                        str(row[0])
                        for row in conn.execute(
                            "SELECT DISTINCT mod_uid FROM downloaded_archives "
                            "WHERE game_id = ? AND file_name = ?",
                            (game_domain, file_name),
                        )
                    }
                self.db.delete_local_file(game_domain, file_name)
                if len(owners) == 1:
                    only_owner = next(iter(owners))
                    self.db.mods.download_history.delete_downloaded_archive_by_name(
                        game_domain, file_name, mod_uid=only_owner
                    )
                elif len(owners) > 1:
                    logger.warning(
                        "Skipping ambiguous download history deletion for shared filename %s "
                        "in %s (%d owners)",
                        file_name,
                        game_domain,
                        len(owners),
                    )
            return True
        elif event_type in (
            Gio.FileMonitorEvent.CREATED,
            Gio.FileMonitorEvent.MOVED_IN,
            Gio.FileMonitorEvent.CHANGES_DONE_HINT,
        ):
            if not file_name.lower().endswith(MOD_PACKAGE_EXTENSIONS):
                return False

            if not self._is_file_ready(path):
                logger.debug(
                    "Archive %s is not yet ready or being written; waiting for completion hint",
                    file_name,
                )
                return False

            logger.debug("Watcher detected addition/change: %s", file_name)

            extract_fn = (
                getattr(self.manager, "extract_mod_info", None)
                if self.manager is not None
                else None
            )
            if extract_fn is None:
                extract_fn = extract_mod_info

            info = extract_fn(file_name)
            if not info:
                with self.db.get_connection() as conn:
                    # Wait for an in-flight publisher to register the file it just linked.
                    if not conn.in_transaction:
                        conn.execute("BEGIN IMMEDIATE")
                    owners = registered_archive_owners(conn, game_domain, file_name)
                if not owners:
                    try:
                        offsite_svc = OffsiteModService(self.db, manager=self.manager)
                        offsite_svc.ingest_from_path(game_id=game_domain, source_path=path)
                        logger.info(
                            "Auto-registered offsite mod archive from watcher: %s", file_name
                        )
                    except Exception as e:
                        logger.warning("Failed to auto-ingest offsite archive %s: %s", file_name, e)

            return True
        return False
