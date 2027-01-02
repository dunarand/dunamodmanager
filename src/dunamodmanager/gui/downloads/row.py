"""Download row widget for the downloads queue and history list."""

import logging
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
gi.require_version("Pango", "1.0")
from gi.repository import Adw, Gio, Gtk, Pango

from dunamodmanager.core.download_destination import validate_download_destination
from dunamodmanager.core.downloader import DownloadJob, GameDownloadInProgressError, downloader
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models import ModSourceType, ProviderModReference
from dunamodmanager.core.models.enums import DownloadStatus
from dunamodmanager.core.services.logging.sanitizing import sanitize_text
from dunamodmanager.core.utils.formatting import (
    format_duration,
    format_relative_time,
    format_size,
)
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.markup import make_plain_toast, sanitize_display_text
from dunamodmanager.gui.utils.text_overflow import TextKind, configure_label_overflow

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)


class DownloadRow(Gtk.ListBoxRow):
    @staticmethod
    def create_column_groups() -> tuple[Gtk.SizeGroup, ...]:
        """Create horizontal groups for the four text columns and two action slots."""
        return tuple(Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL) for _ in range(6))

    def __init__(
        self,
        job: DownloadJob,
        on_delete=None,
        on_click=None,
        *,
        column_groups: tuple[Gtk.SizeGroup, ...] = (),
        get_manager=None,
        on_retry_succeeded=None,
    ) -> None:
        super().__init__()
        self.job = job
        self.on_delete = on_delete
        self.on_click = on_click
        self._get_manager = get_manager
        self._on_retry_succeeded = on_retry_succeeded
        self._destroyed = False
        self._cleaned_up = False
        self._signal_connections: list[tuple[Any, int]] = []
        self._column_groups: tuple[Gtk.SizeGroup, ...] = ()
        self._columns: tuple[Gtk.Widget, ...] = ()
        self._attached_to_size_groups = False
        self._connect_signal(self, "destroy", self._on_row_destroy)
        self.set_focusable(True)
        self.set_activatable(True)
        self._connect_signal(self, "activate", self._on_row_activated)

        # Pointer click on row to navigate
        click_gesture = Gtk.GestureClick.new()
        self._connect_signal(click_gesture, "released", self._on_row_clicked)
        self.add_controller(click_gesture)

        grid = Gtk.Grid(column_spacing=12)
        grid.set_valign(Gtk.Align.CENTER)
        grid.set_margin_top(4)
        grid.set_margin_bottom(4)
        grid.set_margin_start(12)
        grid.set_margin_end(12)

        # Col 0: Title Column
        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        title_box.set_hexpand(True)
        title_box.set_valign(Gtk.Align.CENTER)

        title_text = job.title or translate("ui.downloads.row.unknown_mod")
        self.title_lbl = Gtk.Label(label=title_text)
        self.title_lbl.set_xalign(0.0)
        self.title_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self.title_lbl.set_width_chars(1)
        self.title_lbl.set_lines(1)
        self.title_lbl.add_css_class("heading")
        self.title_lbl.add_css_class("download-title-link")
        self.title_lbl.set_cursor_from_name("pointer")

        title_click = Gtk.GestureClick.new()
        self._connect_signal(title_click, "released", self._on_title_clicked)
        self.title_lbl.add_controller(title_click)

        title_box.append(self.title_lbl)

        subtitle_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        subtitle_box.set_valign(Gtk.Align.CENTER)

        self.game_lbl = Gtk.Label(label=job.game_domain)
        configure_label_overflow(self.game_lbl, kind=TextKind.IDENTIFIER)
        self.game_lbl.add_css_class("dim-label")
        self.game_lbl.add_css_class("caption")
        self.game_lbl.set_valign(Gtk.Align.CENTER)
        subtitle_box.append(self.game_lbl)

        raw_file_name = job.file_path.name if job.file_path else job.expected_filename
        file_name = sanitize_display_text(raw_file_name) or f"File ID: {job.file_id}"
        self.file_lbl = Gtk.Label(label=f"• {file_name}")
        self.file_lbl.set_tooltip_text(file_name)
        self.file_lbl.set_xalign(0.0)
        self.file_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self.file_lbl.set_width_chars(1)
        self.file_lbl.set_lines(1)
        self.file_lbl.set_hexpand(True)
        self.file_lbl.set_valign(Gtk.Align.CENTER)
        self.file_lbl.add_css_class("dim-label")
        self.file_lbl.add_css_class("caption")
        subtitle_box.append(self.file_lbl)

        title_box.append(subtitle_box)
        self.information_pending_lbl = Gtk.Label(xalign=0, wrap=True, visible=False)
        self.information_pending_lbl.add_css_class("dim-label")
        self.information_pending_lbl.add_css_class("caption")
        title_box.append(self.information_pending_lbl)

        # Slim Progress Bar (only visible when Downloading or Paused)
        self.progress = Gtk.ProgressBar()
        self.progress.set_margin_top(2)
        self.progress.set_visible(False)
        title_box.append(self.progress)

        grid.attach(title_box, 0, 0, 1, 1)

        # Col 1: Status Column (natural width with clean truncation)
        self.status_lbl = Gtk.Label(label=job.status)
        self.status_lbl.set_xalign(0.0)
        self.status_lbl.set_halign(Gtk.Align.START)
        self.status_lbl.set_valign(Gtk.Align.CENTER)
        self.status_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self.status_lbl.set_lines(1)
        self.status_lbl.set_max_width_chars(14)
        grid.attach(self.status_lbl, 1, 0, 1, 1)

        # Col 2: Size Column
        self.stats_lbl = Gtk.Label(label="")
        self.stats_lbl.set_xalign(1.0)
        self.stats_lbl.set_halign(Gtk.Align.END)
        self.stats_lbl.set_valign(Gtk.Align.CENTER)
        self.stats_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self.stats_lbl.set_lines(1)
        self.stats_lbl.set_max_width_chars(22)
        grid.attach(self.stats_lbl, 2, 0, 1, 1)

        # Col 3: Time / Speed Column
        time_speed_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        time_speed_box.set_halign(Gtk.Align.END)
        time_speed_box.set_valign(Gtk.Align.CENTER)

        self.speed_lbl = Gtk.Label(label="")
        self.speed_lbl.set_xalign(1.0)
        self.speed_lbl.set_halign(Gtk.Align.END)
        self.speed_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self.speed_lbl.set_lines(1)
        self.speed_lbl.set_max_width_chars(18)
        time_speed_box.append(self.speed_lbl)

        self.time_lbl = Gtk.Label(label="")
        self.time_lbl.set_xalign(1.0)
        self.time_lbl.set_halign(Gtk.Align.END)
        self.time_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self.time_lbl.set_lines(1)
        self.time_lbl.set_max_width_chars(18)
        self.time_lbl.add_css_class("dim-label")
        self.time_lbl.add_css_class("caption")
        time_speed_box.append(self.time_lbl)

        grid.attach(time_speed_box, 3, 0, 1, 1)

        # Col 4: Action Buttons (Two dedicated slots in a Grid)
        actions_grid = Gtk.Grid(column_spacing=4)
        actions_grid.set_valign(Gtk.Align.CENTER)
        actions_grid.set_halign(Gtk.Align.END)

        # Slot 1: Secondary button (Pause/Resume or Retry)
        self.slot1_bin = Adw.Bin()
        self.slot1_bin.set_valign(Gtk.Align.CENTER)
        self.slot1_bin.set_halign(Gtk.Align.CENTER)
        actions_grid.attach(self.slot1_bin, 0, 0, 1, 1)

        self._pause_resume_icon = icons.create_symbolic_icon(icons.PAUSE)
        self.pause_resume_btn = Gtk.Button(child=self._pause_resume_icon)
        self.pause_resume_btn.add_css_class("flat")
        pause_label = translate("ui.downloads.row.pause_download")
        self.pause_resume_btn.set_tooltip_text(pause_label)
        self.pause_resume_btn.update_property([Gtk.AccessibleProperty.LABEL], [pause_label])
        self._connect_signal(self.pause_resume_btn, "clicked", self._on_pause_resume_clicked)

        self.retry_btn = icons.create_symbolic_button(
            icons.RERUN, tooltip_text=translate("ui.downloads.row.retry_download")
        )
        self._connect_signal(self.retry_btn, "clicked", self._on_retry_clicked)

        # Slot 2: Primary button (Cancel or Trash)
        self.slot2_bin = Adw.Bin()
        self.slot2_bin.set_valign(Gtk.Align.CENTER)
        self.slot2_bin.set_halign(Gtk.Align.CENTER)
        actions_grid.attach(self.slot2_bin, 1, 0, 1, 1)

        self.cancel_btn = icons.create_symbolic_button(
            icons.STOP, tooltip_text=translate("ui.downloads.row.cancel_download")
        )
        self._connect_signal(self.cancel_btn, "clicked", self._on_cancel_clicked)

        self.trash_btn = icons.create_symbolic_button(
            icons.REMOVE_ENTRY, tooltip_text=translate("ui.downloads.row.remove_history")
        )
        self._connect_signal(self.trash_btn, "clicked", self._on_trash_clicked)

        grid.attach(actions_grid, 4, 0, 1, 1)

        self.set_child(grid)
        if column_groups:
            columns = (
                title_box,
                self.status_lbl,
                self.stats_lbl,
                time_speed_box,
                self.slot1_bin,
                self.slot2_bin,
            )
            self._column_groups = column_groups
            self._columns = columns
            self._connect_signal(
                self, "notify::parent", self._sync_column_groups, column_groups, columns
            )

        self._prev_status: str | None = None
        self._prev_title: str | None = None
        self._prev_file: str | None = None
        self._prev_stats: str | None = None
        self._prev_speed: str | None = None
        self._prev_time: str | None = None
        self._prev_fraction: float | None = None
        self._prev_is_error: bool | None = None
        self._prev_is_completed: bool | None = None
        self._prev_pending_portions: frozenset[str] | None = None
        self.update(job)

    def set_pending_information(self, portions: frozenset[str]) -> None:
        """Distinguish missing remote information from an empty dependency result."""
        if self._destroyed:
            return
        normalized = frozenset(portions)
        if normalized == self._prev_pending_portions:
            return
        self._prev_pending_portions = normalized
        self.information_pending_lbl.set_visible(bool(normalized))
        if "metadata" in normalized and "requirements" in normalized:
            text = translate("ui.downloads.fetch_queue.both_pending")
        elif "metadata" in normalized:
            text = translate("ui.downloads.fetch_queue.metadata_pending")
        elif "requirements" in normalized:
            text = translate("ui.downloads.fetch_queue.requirements_pending")
        else:
            text = ""
        self.information_pending_lbl.set_text(text)

    def _connect_signal(self, owner: Any, signal_name: str, callback: Any, *args: Any) -> int:
        handler_id = owner.connect(signal_name, callback, *args)
        self._signal_connections.append((owner, handler_id))
        return handler_id

    def cleanup(self) -> None:
        """Disconnect handlers, release SizeGroups, and dispose detached action buttons."""
        if self._cleaned_up:
            return
        self._cleaned_up = True
        self._destroyed = True

        connections = self._signal_connections
        self._signal_connections = []
        for owner, handler_id in connections:
            try:
                if handler_id and owner.handler_is_connected(handler_id):
                    owner.disconnect(handler_id)
            except Exception as err:
                logger.debug("Failed disconnecting DownloadRow signal %s: %s", handler_id, err)

        if self._attached_to_size_groups:
            self._attached_to_size_groups = False
            for group, column in zip(self._column_groups, self._columns, strict=True):
                try:
                    group.remove_widget(column)
                except Exception as err:
                    logger.debug("Failed removing DownloadRow widget from SizeGroup: %s", err)
        self._column_groups = ()
        self._columns = ()

        for bin_attr in ("slot1_bin", "slot2_bin"):
            slot_bin = getattr(self, bin_attr, None)
            if slot_bin is not None:
                slot_bin.set_child(None)

        for btn_attr in ("pause_resume_btn", "retry_btn", "cancel_btn", "trash_btn"):
            btn = getattr(self, btn_attr, None)
            if btn is not None and btn.get_parent() is None:
                btn.run_dispose()

        self.on_delete = None
        self.on_click = None
        self._get_manager = None
        self._on_retry_succeeded = None

    def _on_row_destroy(self, *_args: Any) -> None:
        self.cleanup()

    def _sync_column_groups(
        self,
        _row: Gtk.ListBoxRow,
        _param: object,
        groups: tuple[Gtk.SizeGroup, ...],
        columns: tuple[Gtk.Widget, ...],
    ) -> None:
        attached = self.get_parent() is not None
        if attached == self._attached_to_size_groups:
            return
        self._attached_to_size_groups = attached
        for group, column in zip(groups, columns, strict=True):
            if attached:
                group.add_widget(column)
            else:
                group.remove_widget(column)

    def _handle_navigation(self) -> None:
        if self.job.status == DownloadStatus.COMPLETED:
            if self.on_click:
                self.on_click(self.job)
        else:
            game_domain, mod_uid = self.job.game_domain, self.job.mod_uid
            get_manager = self._get_manager

            def _task() -> str | None:
                if get_manager is not None:
                    manager = get_manager()
                    return manager.get_mod_browser_url(game_domain, mod_uid) if manager else None
                from dunamodmanager.core.manager import ModManager

                with ModManager() as temp_manager:
                    return temp_manager.get_mod_browser_url(game_domain, mod_uid)

            def _open(url: str | None) -> None:
                if url:
                    Gio.AppInfo.launch_default_for_uri(url, None)

            run_in_background(
                _task, _open, lambda err: logger.warning("Failed resolving download page: %s", err)
            )

    def _on_title_clicked(self, gesture, n_press, x, y):
        self._handle_navigation()

    def _on_row_activated(self, _row: Gtk.ListBoxRow) -> None:
        self._handle_navigation()

    def _on_row_clicked(self, gesture, n_press, x, y):
        if n_press == 2 and not isinstance(self.get_parent(), Gtk.ListBox):
            self._handle_navigation()
        elif n_press == 1 and self.job.status == DownloadStatus.COMPLETED and self.on_click:
            self.on_click(self.job)

    def _on_pause_resume_clicked(self, btn: Gtk.Button) -> None:
        if self.job.status == DownloadStatus.PAUSED:
            downloader.resume_job(self.job.mod_uid, self.job.file_id, self.job.game_domain)
        else:
            downloader.pause_job(self.job.mod_uid, self.job.file_id, self.job.game_domain)

    def _on_cancel_clicked(self, _btn: Gtk.Button) -> None:
        job = self.job
        title = sanitize_display_text(job.title or job.expected_filename or "")
        dialog = Adw.AlertDialog.new(
            translate("ui.downloads.row.cancel_confirm_heading"),
            translate("ui.downloads.row.cancel_confirm_body", title=title),
        )
        dialog.add_response("keep", translate("ui.downloads.row.keep_download"))
        dialog.add_response("confirm_cancel", translate("ui.downloads.row.cancel_download"))
        dialog.set_response_appearance("confirm_cancel", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("keep")
        dialog.set_close_response("keep")

        def _on_response(_dlg: Adw.AlertDialog, response: str) -> None:
            if response == "confirm_cancel":
                run_in_background(
                    lambda: downloader.cancel_job(job.mod_uid, job.file_id, job.game_domain)
                )

        dialog.connect("response", _on_response)
        root = self.get_root()
        parent = root if isinstance(root, Gtk.Window) else None
        dialog.present(parent)

    def _on_trash_clicked(self, _btn: Gtk.Button) -> None:
        on_delete = self.on_delete
        if not on_delete:
            return
        job = self.job
        title = sanitize_display_text(job.title or job.expected_filename or "")
        dialog = Adw.AlertDialog.new(
            translate("ui.downloads.row.remove_history_confirm_heading"),
            translate("ui.downloads.row.remove_history_confirm_body", title=title),
        )
        dialog.add_response("cancel", translate("ui.common.cancel"))
        dialog.add_response("remove", translate("ui.common.remove"))
        dialog.set_response_appearance("remove", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def _on_response(_dlg: Adw.AlertDialog, response: str) -> None:
            if response == "remove":
                on_delete(job)

        dialog.connect("response", _on_response)
        root = self.get_root()
        parent = root if isinstance(root, Gtk.Window) else None
        dialog.present(parent)

    def _on_retry_clicked(self, btn: Gtk.Button) -> None:
        btn.set_sensitive(False)
        self.status_lbl.set_text(translate("ui.downloads.status_retrying"))
        self.status_lbl.remove_css_class("error")
        self.status_lbl.add_css_class("dim-label")

        get_manager = self._get_manager
        if get_manager is None:
            btn.set_sensitive(True)
            return

        def _ensure_completion_handler(job: DownloadJob) -> None:
            if job.on_complete is not None:
                return

            def _on_retried_complete(completed_job: DownloadJob) -> None:
                if completed_job.file_path is None:
                    return
                from dunamodmanager.core.events import DownloadCompleted, event_bus

                fname = completed_job.file_path.name
                event_bus.publish(
                    DownloadCompleted(
                        game_domain=completed_job.game_domain,
                        mod_uid=completed_job.mod_uid,
                        file_id=completed_job.file_id,
                        file_name=fname,
                        file_path=completed_job.file_path,
                        deferred_information=completed_job.deferred_information,
                    )
                )

            job.on_complete = _on_retried_complete

        job = self.job
        game_domain = job.game_domain
        mod_uid = job.mod_uid
        file_id = job.file_id
        existing_url = job.url
        needs_db = job.database is None
        needs_dl_dir = job.download_dir is None

        def _prepare_retry() -> tuple[bool, str, dict[str, Any]]:
            if downloader.is_game_blocked(game_domain) is True:
                return False, translate("ui.game_config.delete_downloads_busy"), {}
            manager = get_manager()
            if manager is None:
                return False, "", {}
            getattr(manager, "post_download_scheduler", None)
            updates: dict[str, Any] = {}
            if needs_db:
                updates["database"] = manager.db
            if needs_dl_dir:
                dl_dir = manager.config.get_game_download_dir(game_domain)
                if isinstance(dl_dir, Path):
                    updates["download_dir"] = dl_dir
            if existing_url:
                return True, "", updates

            api_key = manager.get_api_key()
            if not api_key:
                return (
                    False,
                    translate("ui.downloads.row.missing_api_key"),
                    {},
                )

            try:
                from dunamodmanager.core.api import nexus_client

                identity = manager.get_mod_identity(game_domain, mod_uid)
                if identity.source != ModSourceType.NEXUS or not identity.provider_mod_id:
                    raise ValueError(translate("ui.downloads.row.provider_url_required"))
                updates["reference"] = ProviderModReference(
                    identity.game_domain,
                    identity.source,
                    str(identity.provider_mod_id),
                )
                links_data = nexus_client.get_download_link(
                    identity.game_domain, identity.provider_mod_id, file_id
                )
                if not links_data:
                    return (
                        False,
                        translate("ui.downloads.row.no_download_links"),
                        {},
                    )
                new_url = links_data[0].get("URI")
                if not new_url:
                    return (
                        False,
                        translate("ui.downloads.row.missing_uri"),
                        {},
                    )
                validate_download_destination(new_url, ModSourceType.NEXUS)
                updates["url"] = new_url
                return True, "", updates
            except GameDownloadInProgressError:
                return False, translate("ui.game_config.delete_downloads_busy"), {}
            except Exception as e:
                logger.debug("Failed to get download link: %s", e)
                err_str = sanitize_text(str(e))
                if "403" in err_str or "premium" in err_str.lower():
                    return (
                        False,
                        translate("ui.downloads.row.premium_required"),
                        {},
                    )
                return (
                    False,
                    translate("ui.downloads.row.download_link_failed", error=err_str),
                    updates,
                )

        def _task() -> tuple[bool, str]:
            ok, msg, updates = _prepare_retry()
            if "database" in updates and job.database is None:
                job.database = updates["database"]
            if "download_dir" in updates and job.download_dir is None:
                job.download_dir = updates["download_dir"]
            if "reference" in updates:
                job.reference = updates["reference"]
            if ok:
                if "url" in updates:
                    job.url = updates["url"]
                _ensure_completion_handler(job)
                try:
                    downloader.retry_job(job)
                except GameDownloadInProgressError:
                    ok = False
                    msg = translate("ui.game_config.delete_downloads_busy")
            return ok, msg

        def _success(result: tuple[bool, str]):
            if self._destroyed:
                return
            btn.set_sensitive(True)
            ok, msg = result
            if ok:
                if self._on_retry_succeeded is not None:
                    self._on_retry_succeeded()
            else:
                self.status_lbl.set_text(self.job.status)
                if self.job.status == DownloadStatus.ERROR:
                    self.status_lbl.add_css_class("error")
                self.status_lbl.remove_css_class("dim-label")
                safe_msg = sanitize_display_text(sanitize_text(msg))
                self.speed_lbl.set_tooltip_text(safe_msg)
                self.status_lbl.set_tooltip_text(safe_msg)
                root_win: Any = self.get_root()
                if root_win and hasattr(root_win, "toast_overlay"):
                    root_win.toast_overlay.add_toast(make_plain_toast(safe_msg, timeout=5))

        def _error(err: Exception):
            if self._destroyed:
                return
            btn.set_sensitive(True)
            self.status_lbl.set_text(self.job.status)
            if self.job.status == DownloadStatus.ERROR:
                self.status_lbl.add_css_class("error")
            self.status_lbl.remove_css_class("dim-label")
            err_msg = sanitize_display_text(
                translate("ui.downloads.toasts.retry_failed", error=sanitize_text(str(err)))
            )
            self.speed_lbl.set_tooltip_text(err_msg)
            self.status_lbl.set_tooltip_text(err_msg)
            root_win: Any = self.get_root()
            if root_win and hasattr(root_win, "toast_overlay"):
                root_win.toast_overlay.add_toast(make_plain_toast(err_msg, timeout=5))

        run_in_background(_task, _success, _error)

    def _set_action_buttons(self, first: Gtk.Button | None, second: Gtk.Button) -> None:
        if self.slot1_bin.get_child() is not first:
            self.slot1_bin.set_child(first)
        if self.slot2_bin.get_child() is not second:
            self.slot2_bin.set_child(second)

    def update(self, job: DownloadJob) -> None:
        self.job = job

        if self._prev_status != job.status:
            self.status_lbl.set_text(sanitize_display_text(job.status))
            self._prev_status = job.status

        title_text = sanitize_display_text(job.title) or translate("ui.downloads.row.unknown_mod")
        if self._prev_title != title_text:
            self.title_lbl.set_text(title_text)
            self._prev_title = title_text

        if job.status == DownloadStatus.COMPLETED:
            self.title_lbl.set_tooltip_text(
                f"{title_text}\n" + translate("ui.downloads.row.click_view_mod")
            )
        else:
            self.title_lbl.set_tooltip_text(
                f"{title_text}\n" + translate("ui.downloads.row.click_open_nexus")
            )

        raw_file_name = job.file_path.name if job.file_path else job.expected_filename
        file_name = sanitize_display_text(raw_file_name) or f"File ID: {job.file_id}"
        file_lbl_text = f"• {file_name}"
        if self._prev_file != file_lbl_text:
            self.file_lbl.set_text(file_lbl_text)
            self.file_lbl.set_tooltip_text(file_name)
            self._prev_file = file_lbl_text

        if job.status in (DownloadStatus.ERROR, DownloadStatus.CANCELLED):
            if self._prev_is_error is not True:
                if job.status == DownloadStatus.ERROR:
                    self.status_lbl.add_css_class("error")
                    self.status_lbl.remove_css_class("dim-label")
                else:
                    self.status_lbl.add_css_class("dim-label")
                    self.status_lbl.remove_css_class("error")
                self.status_lbl.remove_css_class("success")
                self.status_lbl.remove_css_class("warning")
                self._set_action_buttons(self.retry_btn, self.trash_btn)
                self.pause_resume_btn.set_visible(False)
                self.cancel_btn.set_visible(False)
                self.retry_btn.set_visible(True)
                self.trash_btn.set_visible(True)
                self.progress.set_visible(False)
                self._prev_is_error = True
                self._prev_is_completed = False

            if self._prev_stats != "":
                self.stats_lbl.set_text("")
                self.stats_lbl.set_tooltip_text("")
                self._prev_stats = ""

            if job.timestamp:
                rel_time = format_relative_time(job.timestamp)
                exact_time = datetime.fromtimestamp(job.timestamp).strftime("%Y-%m-%d %H:%M:%S")
                if self._prev_speed != rel_time:
                    self.speed_lbl.set_text(rel_time)
                    self.speed_lbl.set_tooltip_text(exact_time)
                    self._prev_speed = rel_time
            elif self._prev_speed != "":
                self.speed_lbl.set_text("")
                self.speed_lbl.set_tooltip_text("")
                self._prev_speed = ""

            if self._prev_time != "":
                self.time_lbl.set_text("")
                self.time_lbl.set_visible(False)
                self._prev_time = ""

            if job.status == DownloadStatus.ERROR and job.error_msg:
                self.status_lbl.set_tooltip_text(job.error_msg)
                self.speed_lbl.set_tooltip_text(job.error_msg)
            return

        if self._prev_is_error is True:
            self.status_lbl.remove_css_class("error")
            self.status_lbl.remove_css_class("dim-label")
            self._prev_is_error = False

        if job.status == DownloadStatus.COMPLETED:
            if self._prev_is_completed is not True:
                self.progress.set_visible(False)
                self._set_action_buttons(None, self.trash_btn)
                self.pause_resume_btn.set_visible(False)
                self.cancel_btn.set_visible(False)
                self.retry_btn.set_visible(False)
                self.trash_btn.set_visible(True)
                self.status_lbl.add_css_class("success")
                self.status_lbl.remove_css_class("warning")
                self._prev_is_completed = True

            size_str = format_size(job.total_bytes)
            if self._prev_stats != size_str:
                self.stats_lbl.set_text(size_str)
                self.stats_lbl.set_tooltip_text(size_str)
                self._prev_stats = size_str

            exact_time = ""
            if job.timestamp:
                rel_time = format_relative_time(job.timestamp)
                exact_time = datetime.fromtimestamp(job.timestamp).strftime("%Y-%m-%d %H:%M:%S")
                if self._prev_speed != rel_time:
                    self.speed_lbl.set_text(rel_time)
                    self._prev_speed = rel_time
            elif self._prev_speed != "":
                self.speed_lbl.set_text("")
                self._prev_speed = ""

            if job.start_time > 0 and job.end_time > 0:
                elapsed_sec = (
                    job.elapsed_seconds
                    if hasattr(job, "elapsed_seconds")
                    else max(0.0, job.end_time - job.start_time)
                )
                dur_str = format_duration(elapsed_sec)
                time_str = translate("ui.downloads.row.took_duration", duration=dur_str)
                if self._prev_time != time_str:
                    self.time_lbl.set_text(time_str)
                    self.time_lbl.set_visible(True)
                    self._prev_time = time_str
                tip = (
                    translate(
                        "ui.downloads.row.completed_tip",
                        completed=exact_time,
                        duration=dur_str,
                    )
                    if exact_time
                    else translate("ui.downloads.row.total_time_tip", duration=dur_str)
                )
                self.speed_lbl.set_tooltip_text(tip)
                self.time_lbl.set_tooltip_text(tip)
            else:
                if self._prev_time != "":
                    self.time_lbl.set_text("")
                    self.time_lbl.set_visible(False)
                    self._prev_time = ""
                if exact_time:
                    self.speed_lbl.set_tooltip_text(
                        translate("ui.downloads.row.completed_time", time=exact_time)
                    )
                else:
                    self.speed_lbl.set_tooltip_text("")
        else:
            # Active in queue (Queued, Downloading, Paused)
            if self._prev_is_completed is True:
                self.status_lbl.remove_css_class("success")
                self._prev_is_completed = False

            self._set_action_buttons(self.pause_resume_btn, self.cancel_btn)
            self.pause_resume_btn.set_visible(True)
            self.cancel_btn.set_visible(True)
            self.retry_btn.set_visible(False)
            self.trash_btn.set_visible(False)

            paused = job.status == DownloadStatus.PAUSED
            icon_name = icons.LAUNCH if paused else icons.PAUSE
            if self._pause_resume_icon.get_icon_name() != icon_name:
                self._pause_resume_icon.set_from_icon_name(icon_name)
                label = (
                    translate("ui.downloads.row.resume_download")
                    if paused
                    else translate("ui.downloads.row.pause_download")
                )
                self.pause_resume_btn.set_tooltip_text(label)
                self.pause_resume_btn.update_property([Gtk.AccessibleProperty.LABEL], [label])

            if paused:
                self.status_lbl.add_css_class("warning")
            else:
                self.status_lbl.remove_css_class("warning")
            self.progress.set_visible(paused or job.status == DownloadStatus.DOWNLOADING)
            if job.total_bytes > 0:
                frac = job.downloaded_bytes / job.total_bytes
                if self._prev_fraction != frac:
                    self.progress.set_fraction(frac)
                    self._prev_fraction = frac

                stats_text = f"{format_size(job.downloaded_bytes)} / {format_size(job.total_bytes)}"
                if self._prev_stats != stats_text:
                    self.stats_lbl.set_text(stats_text)
                    self.stats_lbl.set_tooltip_text(stats_text)
                    self._prev_stats = stats_text
            else:
                if self._prev_fraction != 0:
                    self.progress.set_fraction(0)
                    self._prev_fraction = 0

                stats_text = format_size(job.downloaded_bytes)
                if self._prev_stats != stats_text:
                    self.stats_lbl.set_text(stats_text)
                    self.stats_lbl.set_tooltip_text(stats_text)
                    self._prev_stats = stats_text

            if job.status == DownloadStatus.DOWNLOADING:
                speed_text = f"{format_size(int(job.speed_bytes_per_sec))}/s"
                if self._prev_speed != speed_text:
                    self.speed_lbl.set_text(speed_text)
                    self._prev_speed = speed_text

                # Time Taken (Elapsed) & ETA
                elapsed_sec = (
                    job.elapsed_seconds
                    if hasattr(job, "elapsed_seconds")
                    else (max(0.0, time.time() - job.start_time) if job.start_time > 0 else 0.0)
                )
                taken_str = format_duration(elapsed_sec)

                if job.speed_bytes_per_sec > 0 and job.total_bytes > job.downloaded_bytes:
                    remaining_bytes = job.total_bytes - job.downloaded_bytes
                    eta_sec = remaining_bytes / job.speed_bytes_per_sec
                    eta_str = format_duration(eta_sec)
                    time_str = f"ETA: {eta_str}"
                    tip_str = (
                        f"Speed: {speed_text}\nTime remaining: {eta_str}\nTime taken: {taken_str}"
                    )
                else:
                    time_str = f"Took {taken_str}" if elapsed_sec > 0 else ""
                    tip_str = f"Speed: {speed_text}\nTime taken: {taken_str}"

                if self._prev_time != time_str:
                    self.time_lbl.set_text(time_str)
                    self.time_lbl.set_visible(bool(time_str))
                    self._prev_time = time_str

                self.speed_lbl.set_tooltip_text(tip_str)
                self.time_lbl.set_tooltip_text(tip_str)

            elif job.status == DownloadStatus.PAUSED:
                paused_str = translate("ui.downloads.status_paused")
                if self._prev_speed != paused_str:
                    self.speed_lbl.set_text(paused_str)
                    self.speed_lbl.set_tooltip_text(translate("ui.downloads.paused_tooltip"))
                    self._prev_speed = paused_str

                elapsed_sec = (
                    job.elapsed_seconds
                    if hasattr(job, "elapsed_seconds")
                    else (max(0.0, time.time() - job.start_time) if job.start_time > 0 else 0.0)
                )
                taken_str = format_duration(elapsed_sec)
                time_str = f"Took {taken_str}" if elapsed_sec > 0 else ""

                if self._prev_time != time_str:
                    self.time_lbl.set_text(time_str)
                    self.time_lbl.set_visible(bool(time_str))
                    self._prev_time = time_str

            else:
                queued_str = translate("ui.downloads.status_queued")
                if self._prev_speed != queued_str:
                    self.speed_lbl.set_text(queued_str)
                    self.speed_lbl.set_tooltip_text(translate("ui.downloads.queued_tooltip"))
                    self._prev_speed = queued_str

                if self._prev_time != "":
                    self.time_lbl.set_text("")
                    self.time_lbl.set_visible(False)
                    self._prev_time = ""


__all__ = ["DownloadRow"]
