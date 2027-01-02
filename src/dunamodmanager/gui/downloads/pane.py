"""Downloads pane widget containing the active download queue and download history."""

import logging
import threading
from typing import Any

import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, GLib, Gtk

from dunamodmanager.core.downloader import DownloadJob, downloader
from dunamodmanager.core.events import GamePluginsChanged, event_bus
from dunamodmanager.core.game_domain import get_game_domain
from dunamodmanager.core.i18n import translate, translate_plural
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import DownloadStatus
from dunamodmanager.core.models.mod_identity import normalize_game_domain
from dunamodmanager.core.utils.formatting import format_size
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.downloads.fetch_banner import NexusFetchBanner
from dunamodmanager.gui.downloads.row import DownloadRow
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.markup import make_plain_toast
from dunamodmanager.gui.utils.paned_touch import configure_touch_safe_paned
from dunamodmanager.gui.window.pane_lifecycle import dispose_detached_subtree

logger = logging.getLogger(__name__)


def _remove_widget(widget: Gtk.Widget) -> None:
    parent = widget.get_parent()
    if isinstance(parent, (Gtk.Box, Gtk.ListBox)):
        parent.remove(widget)


def _dispose_download_row(row: DownloadRow) -> None:
    root = row.get_root()
    if isinstance(root, Gtk.Window):
        focus = root.get_focus()
        if focus is not None and (focus is row or focus.is_ancestor(row)):
            root.set_focus(None)
    _remove_widget(row)
    row.cleanup()
    if row.get_parent() is None:
        dispose_detached_subtree(row)


class DownloadsPane(Gtk.Box):
    def __init__(self, manager: ModManager | None = None) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.add_css_class("background")

        self.window: Any | None = None
        self.queue_rows: dict[str, DownloadRow] = {}
        self.history_rows: dict[str, DownloadRow] = {}
        self._queue_columns = DownloadRow.create_column_groups()
        self._history_columns = DownloadRow.create_column_groups()
        self.manager = manager
        self._owns_manager = False
        self._manager_lock = threading.Lock()
        self._history_generation = 0
        self._stats_generation = 0
        self._closed = False
        self._poll_source_id: int = 0
        self._stats_timer_id: int = 0
        self._fetch_timer_id: int = 0
        self._user_adjusted_split: bool = False
        self._programmatic_split: bool = False
        self._signal_connections: list[tuple[Any, int]] = []

        self.header_bar = Adw.HeaderBar()
        self.header_bar.set_show_start_title_buttons(False)
        self.header_bar.set_show_end_title_buttons(True)
        self.title_widget = Adw.WindowTitle(
            title=translate("ui.navigation.sidebar.management.downloads"),
            subtitle="",
        )
        self.header_bar.set_title_widget(self.title_widget)
        self.append(self.header_bar)
        self.fetch_banner = NexusFetchBanner(self._get_fetch_queue)
        self.append(self.fetch_banner)

        self.paned = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL)
        configure_touch_safe_paned(self.paned)
        self.paned.set_vexpand(True)
        self._connect_signal(self.paned, "notify::position", self._on_paned_position_changed)
        self._connect_signal(self.paned, "notify::max-position", self._on_paned_bounds_changed)

        # -----------------------------
        # Top Pane: Downloads Queue
        # -----------------------------
        queue_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)

        header_box_q = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        header_box_q.set_margin_top(12)
        header_box_q.set_margin_bottom(12)
        header_box_q.set_margin_start(24)
        header_box_q.set_margin_end(24)
        queue_icon = icons.create_symbolic_icon(icons.DOWNLOADS)
        queue_icon.set_pixel_size(24)
        header_box_q.append(queue_icon)
        lbl_q = Gtk.Label(label=translate("ui.downloads.queue_title"))
        lbl_q.add_css_class("title-1")
        lbl_q.set_valign(Gtk.Align.CENTER)
        header_box_q.append(lbl_q)

        # Stats Label for Queue
        self.queue_stats_lbl = Gtk.Label(
            label=translate_plural("ui.downloads.queue_stats", 0, speed="0 B/s")
        )
        self.queue_stats_lbl.add_css_class("dim-label")
        self.queue_stats_lbl.set_margin_start(12)
        self.queue_stats_lbl.set_margin_top(4)
        self.queue_stats_lbl.set_valign(Gtk.Align.CENTER)
        header_box_q.append(self.queue_stats_lbl)

        spacer_q = Gtk.Box()
        spacer_q.set_hexpand(True)
        header_box_q.append(spacer_q)

        self.refresh_btn = icons.create_symbolic_button(
            icons.REFRESH, tooltip_text=translate("ui.downloads.refresh_tooltip")
        )
        self.refresh_btn.connect("clicked", lambda _: downloader.refresh_active_downloads())
        header_box_q.append(self.refresh_btn)

        self.pause_all_btn = icons.create_symbolic_button(
            icons.PAUSE, tooltip_text=translate("ui.downloads.pause_all_tooltip")
        )
        self.pause_all_btn.connect("clicked", lambda _: downloader.pause_all())
        header_box_q.append(self.pause_all_btn)

        self.resume_all_btn = icons.create_symbolic_button(
            icons.LAUNCH, tooltip_text=translate("ui.downloads.resume_all_tooltip")
        )
        self.resume_all_btn.connect("clicked", lambda _: downloader.resume_all())
        header_box_q.append(self.resume_all_btn)

        queue_box.append(header_box_q)

        scroll_q = Gtk.ScrolledWindow()
        scroll_q.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll_q.set_vexpand(True)

        self.queue_listbox = Gtk.ListBox()
        self.queue_listbox.set_selection_mode(Gtk.SelectionMode.NONE)
        self.queue_listbox.set_activate_on_single_click(False)
        self.queue_listbox.add_css_class("boxed-list")
        self.queue_listbox.set_margin_start(12)
        self.queue_listbox.set_margin_end(12)
        self.queue_listbox.set_margin_bottom(12)
        scroll_q.set_child(self.queue_listbox)
        queue_box.append(scroll_q)

        self.paned.set_start_child(queue_box)
        self.paned.set_resize_start_child(True)
        self.paned.set_shrink_start_child(False)

        # -----------------------------
        # Bottom Pane: Download History
        # -----------------------------
        history_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)

        header_box_h = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        header_box_h.set_margin_top(12)
        header_box_h.set_margin_bottom(12)
        header_box_h.set_margin_start(24)
        header_box_h.set_margin_end(24)
        history_icon = icons.create_symbolic_icon(icons.DOWNLOAD_HISTORY)
        history_icon.set_pixel_size(24)
        header_box_h.append(history_icon)
        lbl_h = Gtk.Label(label=translate("ui.downloads.history_title"))
        lbl_h.add_css_class("title-1")
        lbl_h.set_valign(Gtk.Align.CENTER)
        header_box_h.append(lbl_h)

        # Stats Label for History
        self.history_stats_lbl = Gtk.Label(
            label=translate_plural("ui.downloads.history_stats", 0, size="0 B")
        )
        self.history_stats_lbl.add_css_class("dim-label")
        self.history_stats_lbl.set_margin_start(12)
        self.history_stats_lbl.set_margin_top(4)
        self.history_stats_lbl.set_valign(Gtk.Align.CENTER)
        header_box_h.append(self.history_stats_lbl)

        spacer_h = Gtk.Box()
        spacer_h.set_hexpand(True)
        header_box_h.append(spacer_h)

        self.clear_history_btn = icons.create_symbolic_button(
            icons.CLEAR_LIST, tooltip_text=translate("ui.downloads.clear_history_tooltip")
        )
        self._connect_signal(self.clear_history_btn, "clicked", self._on_clear_history)
        header_box_h.append(self.clear_history_btn)
        history_box.append(header_box_h)

        scroll_h = Gtk.ScrolledWindow()
        scroll_h.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll_h.set_vexpand(True)

        self.history_listbox = Gtk.ListBox()
        self.history_listbox.set_selection_mode(Gtk.SelectionMode.NONE)
        self.history_listbox.set_activate_on_single_click(False)
        self.history_listbox.add_css_class("boxed-list")
        self.history_listbox.set_margin_start(12)
        self.history_listbox.set_margin_end(12)
        self.history_listbox.set_margin_bottom(12)
        scroll_h.set_child(self.history_listbox)
        history_box.append(scroll_h)

        self.paned.set_end_child(history_box)
        self.paned.set_resize_end_child(True)
        self.paned.set_shrink_end_child(False)

        self.append(self.paned)

        self._map_handler_id = self.connect("map", self._on_map)
        self._unmap_handler_id = self.connect("unmap", self._on_unmap)
        self._connect_signal(self, "destroy", self._on_destroy)
        self._plugins_unsub = event_bus.subscribe(
            GamePluginsChanged, self._on_game_plugins_changed, dispatch_to_ui=True
        )
        self.start_polling()
        if self.get_mapped():
            self._on_map()

    def _connect_signal(self, owner: Any, signal_name: str, callback: Any) -> int:
        handler_id = owner.connect(signal_name, callback)
        self._signal_connections.append((owner, handler_id))
        return handler_id

    def _on_game_plugins_changed(self, event: GamePluginsChanged) -> None:
        if self._closed or not event.removed:
            return
        target_domain = normalize_game_domain(event.domain_name) if event.domain_name else None
        for rows_map in (self.queue_rows, self.history_rows):
            for key, row in list(rows_map.items()):
                row_domain = normalize_game_domain(getattr(row.job, "game_domain", ""))
                if target_domain is None or row_domain == target_domain:
                    del rows_map[key]
                    _dispose_download_row(row)
        self.reload_history()
        self._schedule_stats_update()

    def _on_destroy(self, *_args: Any) -> None:
        with self._manager_lock:
            self._closed = True
            manager = self.manager if self._owns_manager else None
            self.manager = None
            self._owns_manager = False
        for handler_attr in ("_map_handler_id", "_unmap_handler_id"):
            handler_id = getattr(self, handler_attr, 0)
            if handler_id and self.handler_is_connected(handler_id):
                self.disconnect(handler_id)
            setattr(self, handler_attr, 0)
        connections = self._signal_connections
        self._signal_connections = []
        for owner, handler_id in connections:
            try:
                if handler_id and owner.handler_is_connected(handler_id):
                    owner.disconnect(handler_id)
            except Exception as err:
                logger.debug("Failed disconnecting DownloadsPane signal %s: %s", handler_id, err)
        unsub = getattr(self, "_plugins_unsub", None)
        if unsub is not None:
            self._plugins_unsub = None
            unsub()
        self.stop_polling()
        for rows_map in (self.queue_rows, self.history_rows):
            rows = list(rows_map.values())
            rows_map.clear()
            for row in rows:
                _dispose_download_row(row)
        self._queue_columns = ()
        self._history_columns = ()
        self.window = None
        if hasattr(self, "fetch_banner"):
            self.fetch_banner.close()
        if manager is not None:
            for attr in ("nexus_client", "thunderstore_service", "db"):
                resource = getattr(manager, attr, None)
                if resource is not None and hasattr(resource, "close"):
                    try:
                        resource.close()
                    except Exception:
                        logger.debug("Failed closing standalone downloads %s", attr, exc_info=True)

    def _on_map(self, *_args: Any) -> None:
        if self._closed:
            return
        self.reload_history()
        self._refresh_fetch_queue()
        if self._fetch_timer_id == 0:
            self._fetch_timer_id = GLib.timeout_add_seconds(1, self._refresh_fetch_queue)

    def _on_unmap(self, *_args: Any) -> None:
        if self._fetch_timer_id != 0:
            GLib.source_remove(self._fetch_timer_id)
            self._fetch_timer_id = 0

    def _get_fetch_queue(self) -> Any:
        """Read the existing coordinator without constructing or restoring services."""
        return self.manager.nexus_fetch_queue if self.manager is not None else None

    def _sync_row_pending_information(self, row: DownloadRow, queue: Any = None) -> None:
        fetch_queue = queue if queue is not None else self._get_fetch_queue()
        portions = (
            fetch_queue.portions(get_game_domain(row.job.game_domain), row.job.mod_uid)
            if fetch_queue
            else frozenset()
        )
        row.set_pending_information(portions)

    def _refresh_fetch_queue(self) -> bool:
        if self._closed:
            self._fetch_timer_id = 0
            return False
        self.fetch_banner.refresh()
        queue = self._get_fetch_queue()
        for row in (*self.queue_rows.values(), *self.history_rows.values()):
            self._sync_row_pending_information(row, queue)
        return True

    def _get_manager(self) -> ModManager | None:
        """Resolve standalone ownership from a worker, after UI construction."""
        with self._manager_lock:
            if self._closed:
                return None
            if self.manager is None:
                self.manager = ModManager()
                self._owns_manager = True
            return self.manager

    def start_polling(self) -> None:
        if not self._closed and self._poll_source_id == 0:
            self._poll_source_id = GLib.timeout_add(500, self._on_poll)

    def ensure_polling(self) -> None:
        self.start_polling()

    def stop_polling(self) -> None:
        if self._poll_source_id != 0:
            GLib.source_remove(self._poll_source_id)
            self._poll_source_id = 0
        if self._stats_timer_id != 0:
            GLib.source_remove(self._stats_timer_id)
            self._stats_timer_id = 0
        if self._fetch_timer_id != 0:
            GLib.source_remove(self._fetch_timer_id)
            self._fetch_timer_id = 0

    def _on_paned_position_changed(self, paned: Gtk.Paned, _param: object) -> None:
        if self._programmatic_split:
            return
        total_h = paned.get_height()
        pos = paned.get_position()
        if total_h > 0 and pos > 0 and abs(pos - total_h // 2) > 10:
            self._user_adjusted_split = True

    def _on_paned_bounds_changed(self, paned: Gtk.Paned, _param: object) -> None:
        if self._user_adjusted_split or self._closed:
            return
        paned_h = paned.get_height()
        if paned_h <= 0:
            return
        min_pos = int(paned.get_property("min-position"))
        max_pos = int(paned.get_property("max-position"))
        target = paned_h // 2
        if max_pos >= min_pos and max_pos > 0:
            target = max(min_pos, min(max_pos, target))
        if abs(paned.get_position() - target) > 1:
            self._programmatic_split = True
            try:
                paned.set_position(target)
            finally:
                self._programmatic_split = False

    def _on_poll(self) -> bool:
        if self._closed:
            self._poll_source_id = 0
            return False
        has_active = self.update_ui()
        if not has_active:
            self._poll_source_id = 0
            return False
        return True

    def _get_job_key(self, job: DownloadJob) -> str:
        return f"{job.game_domain}_{job.mod_uid}_{job.file_id}"

    def _show_toast(self, message: str) -> None:
        target: Any = self.get_root() or self.window
        if target is None or getattr(target, "_subscriptions_cleaned", False) is True:
            return
        if hasattr(target, "show_toast"):
            target.show_toast(message)
        elif hasattr(target, "toast_overlay") and target.toast_overlay is not None:
            target.toast_overlay.add_toast(make_plain_toast(message))

    def _execute_clear_history(self) -> None:
        """Clear all historical download records in the background."""

        def cleared(_result: Any) -> None:
            if self._closed:
                return
            self.reload_history()
            self._show_toast(translate("ui.downloads.toasts.history_cleared"))

        def failed(err: Exception) -> None:
            logger.warning("Failed clearing download history: %s", err)
            if not self._closed:
                self._show_toast(
                    translate("ui.downloads.toasts.clear_history_failed", error=str(err))
                )

        def _clear_history_task() -> None:
            manager = self._get_manager()
            if manager is not None:
                manager.db.clear_all_download_history()

        run_in_background(
            _clear_history_task,
            cleared,
            failed,
        )

    def _on_clear_history(self, _btn: Gtk.Button) -> None:
        """Confirm before clearing all historical download records."""
        if self._closed:
            return
        dialog = Adw.AlertDialog.new(
            translate("ui.downloads.clear_history_confirm_heading"),
            translate("ui.downloads.clear_history_confirm_body"),
        )
        dialog.add_response("cancel", translate("ui.common.cancel"))
        dialog.add_response("clear", translate("ui.downloads.clear_history_confirm_action"))
        dialog.set_response_appearance("clear", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def _on_response(_dlg: Adw.AlertDialog, response: str) -> None:
            if response == "clear" and not self._closed:
                self._execute_clear_history()

        dialog.connect("response", _on_response)
        root = self.get_root()
        parent = root if isinstance(root, Gtk.Window) else None
        dialog.present(parent)

    def _schedule_stats_update(self) -> None:
        """Schedule a debounced refresh of history stats (coalesces burst completions)."""
        if self._stats_timer_id != 0:
            GLib.source_remove(self._stats_timer_id)
        self._stats_timer_id = GLib.timeout_add(300, self._on_stats_timeout)

    def _on_stats_timeout(self) -> bool:
        self._stats_timer_id = 0
        self._refresh_history_stats()
        return False

    def _refresh_history_stats(self) -> None:
        """Update the history stats label from the database."""
        self._stats_generation += 1
        generation = self._stats_generation

        def _load_stats() -> tuple[int, int] | None:
            manager = self._get_manager()
            return manager.db.get_download_history_stats() if manager is not None else None

        def loaded(stats: tuple[int, int] | None) -> None:
            if stats is not None and generation == self._stats_generation and not self._closed:
                self._apply_history_stats(stats)

        run_in_background(_load_stats, loaded)

    def _apply_history_stats(self, stats: tuple[int, int]) -> None:
        total_count, total_bytes = stats
        if hasattr(self, "clear_history_btn"):
            self.clear_history_btn.set_sensitive(total_count > 0)
        stats_text = translate_plural(
            "ui.downloads.history_stats",
            total_count,
            size=format_size(total_bytes),
        )
        if self.history_stats_lbl.get_text() != stats_text:
            self.history_stats_lbl.set_text(stats_text)

    def _add_completed_to_history(self, job: DownloadJob) -> None:
        """Incrementally prepend a completed download to history in O(1) time."""
        key = self._get_job_key(job)

        # If row was already in history, update or move it
        if key in self.history_rows:
            row_widget = self.history_rows[key]
            _remove_widget(row_widget)
            row_widget.update(job)
        else:
            row_widget = DownloadRow(
                job,
                on_delete=self._on_row_delete,
                on_click=self._on_row_click,
                column_groups=self._history_columns,
                get_manager=self._get_manager,
                on_retry_succeeded=self._on_retry_succeeded,
            )
            self.history_rows[key] = row_widget

        self._sync_row_pending_information(row_widget)
        self.history_listbox.prepend(row_widget)

        # Bounded window: prune oldest row if exceeding 50 items
        if len(self.history_rows) > 50:
            last_child = self.history_listbox.get_last_child()
            if last_child:
                for k, v in list(self.history_rows.items()):
                    if v is last_child:
                        del self.history_rows[k]
                        break
                if isinstance(last_child, DownloadRow):
                    _dispose_download_row(last_child)
                else:
                    self.history_listbox.remove(last_child)

        self._schedule_stats_update()

    def reload_history(self) -> None:
        """Reload historical download records from the database."""
        self._history_generation += 1
        generation = self._history_generation

        def task():
            manager = self._get_manager()
            if manager is None:
                return None
            return manager.db.get_download_history_stats(), manager.db.get_download_history(
                limit=50
            )

        def loaded(result):
            if result is None or generation != self._history_generation or self._closed:
                return
            stats, history_rows = result
            self._apply_history_stats(stats)
            self._apply_history_rows(history_rows)

        run_in_background(task, loaded)

    def _apply_history_rows(self, history_rows) -> None:
        active_jobs = downloader.get_jobs()
        active_keys = {
            self._get_job_key(j)
            for j in active_jobs
            if j.status
            in (DownloadStatus.QUEUED, DownloadStatus.DOWNLOADING, DownloadStatus.PAUSED)
        }
        live_retryable_jobs = {
            self._get_job_key(j): j
            for j in active_jobs
            if j.status in (DownloadStatus.ERROR, DownloadStatus.CANCELLED)
        }

        current_history_keys: set[str] = set()

        # Remove all children from listbox cleanly to rebuild exact order
        while True:
            child = self.history_listbox.get_first_child()
            if not child:
                break
            if isinstance(child, DownloadRow):
                _dispose_download_row(child)
            else:
                self.history_listbox.remove(child)
        self.history_rows.clear()

        for row in history_rows:
            mod_uid = row["mod_uid"]
            file_id = row["file_id"]
            game_id = row["game_id"]
            key = f"{game_id}_{mod_uid}_{file_id}"

            if key in active_keys or key in current_history_keys:
                continue

            current_history_keys.add(key)
            size = row["file_size"] or 0
            title = row["title"] or translate("ui.downloads.row.unknown_mod")
            status = row["status"] if "status" in row.keys() else DownloadStatus.COMPLETED

            live_job = live_retryable_jobs.get(key)
            if live_job is not None and live_job.status == status:
                job = live_job
            else:
                job = DownloadJob(
                    game_domain=game_id,
                    mod_uid=mod_uid,
                    file_id=file_id,
                    url="",
                    title=title,
                    status=status,
                    total_bytes=size,
                    downloaded_bytes=size,
                    expected_filename=row["file_name"],
                    timestamp=row["downloaded_timestamp"] or 0,
                )

            row_widget = DownloadRow(
                job,
                on_delete=self._on_row_delete,
                on_click=self._on_row_click,
                column_groups=self._history_columns,
                get_manager=self._get_manager,
                on_retry_succeeded=self._on_retry_succeeded,
            )
            self._sync_row_pending_information(row_widget)
            self.history_rows[key] = row_widget
            self.history_listbox.append(row_widget)

    def _on_row_delete(self, job: DownloadJob) -> None:
        if self._closed:
            return
        key = self._get_job_key(job)
        if key in self.queue_rows:
            row = self.queue_rows.pop(key)
            _dispose_download_row(row)

        if key in self.history_rows:
            row = self.history_rows.pop(key)
            _dispose_download_row(row)

        def _delete_archive() -> None:
            manager = self._get_manager()
            if manager is not None:
                manager.db.delete_downloaded_archive_by_id(
                    job.game_domain, job.mod_uid, job.file_id
                )

        run_in_background(
            _delete_archive,
            lambda _result: self._schedule_stats_update() if not self._closed else None,
        )
        downloader.remove_job(job.mod_uid, job.file_id, job.game_domain)

    def _on_retry_succeeded(self) -> None:
        if self._closed:
            return
        self.reload_history()
        self.update_ui()

    def _on_row_click(self, job: DownloadJob) -> None:
        window: Any = getattr(self, "window", None) or self.get_root()
        if hasattr(window, "switch_to_mods_list"):
            target_mod = job.mod_uid or job.expected_filename or ""
            window.switch_to_mods_list(job.game_domain, target_mod)

    def update_ui(self) -> bool:
        """Update active download queue rows and statistics."""
        active_jobs = downloader.get_jobs()
        active_job_keys: set[str] = set()

        active_count = 0
        for job in active_jobs:
            key = self._get_job_key(job)

            if job.status in (
                DownloadStatus.QUEUED,
                DownloadStatus.DOWNLOADING,
                DownloadStatus.PAUSED,
            ):
                active_count += 1
                active_job_keys.add(key)
                if key not in self.queue_rows:
                    row = DownloadRow(
                        job,
                        on_delete=self._on_row_delete,
                        on_click=self._on_row_click,
                        column_groups=self._queue_columns,
                        get_manager=self._get_manager,
                        on_retry_succeeded=self._on_retry_succeeded,
                    )
                    self._sync_row_pending_information(row)
                    self.queue_listbox.append(row)
                    self.queue_rows[key] = row
                else:
                    self.queue_rows[key].update(job)
            else:
                # Job transitioned to Completed, Cancelled, or Error
                if key in self.queue_rows:
                    row = self.queue_rows.pop(key)
                    _dispose_download_row(row)
                    self._add_completed_to_history(job)

        # Clean up queue rows that are no longer active
        stale_queue_keys = [k for k in self.queue_rows if k not in active_job_keys]
        for key in stale_queue_keys:
            row = self.queue_rows.pop(key)
            _dispose_download_row(row)

        # Update queue stats label
        total_speed = downloader.get_total_speed()
        speed_str = f"{format_size(int(total_speed))}/s"
        stats_text = translate_plural(
            "ui.downloads.queue_stats",
            active_count,
            speed=speed_str,
        )
        if self.queue_stats_lbl.get_text() != stats_text:
            self.queue_stats_lbl.set_text(stats_text)

        return len(active_job_keys) > 0


__all__ = ["DownloadsPane"]
