from __future__ import annotations

import logging
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gio", "2.0")
from gi.repository import Adw, Gio, Gtk

from dunamodmanager.core.archive_publication import parse_archive_name_heuristics
from dunamodmanager.core.constants.archive import JAVA_MOD_EXTENSION
from dunamodmanager.core.game_domain import get_game_domain
from dunamodmanager.core.i18n import translate, translate_plural
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.gui.controllers.base import (
    ControllerAccessMixin,
    get_active_game_id,
    run_in_background,
)
from dunamodmanager.gui.dialogs.provider_mod_dialog import (
    SUPPORTED_ARCHIVE_PATTERNS,
    AddGitHubModDialog,
    AddThunderstoreModDialog,
)
from dunamodmanager.gui.utils.async_helpers import is_window_game_current

if TYPE_CHECKING:
    from dunamodmanager.core.events import DownloadCompleted

logger = logging.getLogger(__name__)


class IngestionActionsMixin(ControllerAccessMixin):
    """Domain actions mixin for selecting and ingesting offsite and provider mods."""

    def _on_download_completed(self: Any, ev: DownloadCompleted) -> None:
        """Handle download completion event by reloading the mod item in the active library."""
        if getattr(self.window, "_subscriptions_cleaned", False) is True:
            return
        active_game = getattr(self.window, "current_game", None) or get_active_game_id()
        if not active_game or get_game_domain(active_game) == get_game_domain(ev.game_domain):
            if ev.mod_uid:
                if hasattr(self.window, "reload_mod_item"):
                    self.window.reload_mod_item(str(ev.mod_uid))
                elif hasattr(self.window, "load_mods_from_db"):
                    self.window.load_mods_from_db()
            else:
                if hasattr(self.window, "load_mods_from_db"):
                    self.window.load_mods_from_db()

        from dunamodmanager.gui.window.pane_lifecycle import get_mounted_pane

        downloads = get_mounted_pane(self.window, "downloads", "downloads_pane")
        if downloads is not None:
            downloads.reload_history()

    def _open_provider_mod_dialog(
        self: Any, dialog_cls: type[AddGitHubModDialog] | type[AddThunderstoreModDialog]
    ) -> Any:
        game_id = getattr(self.window, "current_game", None) or get_active_game_id()
        if not game_id:
            self.show_toast(translate("ui.controllers.game_launcher.no_game_selected"))
            return None

        plugin = plugin_registry.find_plugin(game_id) or plugin_registry.get_plugin(game_id)
        if not plugin or not plugin.is_configured:
            self.show_toast(
                translate(
                    "ui.controllers.game_launcher.staging_folder_missing",
                    game=game_id,
                )
            )
            return None

        dlg = dialog_cls(
            controller=self,
            game_id=game_id,
            parent=self.window if isinstance(self.window, Gtk.Window) else None,
        )
        dlg.present()
        return dlg

    def on_add_mod_github(self: Any, _action: Any = None, _param: Any = None) -> Any:
        """Open the Add Mod from GitHub dialog."""
        return self._open_provider_mod_dialog(AddGitHubModDialog)

    def on_add_mod_thunderstore(self: Any, _action: Any = None, _param: Any = None) -> Any:
        """Open the Add Mod from Thunderstore dialog."""
        return self._open_provider_mod_dialog(AddThunderstoreModDialog)

    @staticmethod
    def _configure_archive_filters(fd: Gtk.FileDialog) -> None:
        try:
            filters = Gio.ListStore.new(Gtk.FileFilter)

            f_archives = Gtk.FileFilter()
            f_archives.set_name(
                translate("ui.controllers.mod_actions.ingestion.file_filter_archives")
            )
            for pat in SUPPORTED_ARCHIVE_PATTERNS:
                f_archives.add_pattern(pat)
            f_archives.add_suffix(JAVA_MOD_EXTENSION.removeprefix("."))
            filters.append(f_archives)

            f_all = Gtk.FileFilter()
            f_all.set_name(translate("ui.controllers.mod_actions.ingestion.file_filter_all"))
            f_all.add_pattern("*")
            filters.append(f_all)

            fd.set_filters(filters)
            fd.set_default_filter(f_archives)
        except Exception as e:
            logger.debug("Could not configure FileDialog filters: %s", e)

    def on_add_local_version(self: Any, _action: Any, param: Any) -> None:
        """Choose one package for a specific local mod in the current game."""
        group, folder = param.unpack()
        item = self.window.get_mod_item_by_id(group)
        game = getattr(self.window, "current_game", None) or get_active_game_id()
        if not game or not item or not item.is_offsite:
            return
        uid, title = item.mod_uid, item.title

        def current() -> bool:
            active = getattr(self.window, "current_game", None) or get_active_game_id()
            return (
                is_window_game_current(self.window, game, active)
                and getattr(self.window, "is_viewing_inactive_profile", False) is not True
            )

        if not current():
            return
        if not getattr(Gtk, "FileDialog", None):
            self.show_toast(translate("ui.profiles.toasts.file_picker_not_supported"))
            return
        picker = Gtk.FileDialog.new()
        picker.set_title(translate("ui.menus.mod.add_version"))
        if not folder:
            self._configure_archive_filters(picker)

        def picked(dialog: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
            if not current():
                return
            try:
                selected = (
                    dialog.select_folder_finish(result) if folder else dialog.open_finish(result)
                )
            except Exception as exc:
                logger.debug("Version selection cancelled or failed: %s", exc)
                return
            path = selected.get_path() if selected else None
            if not path:
                return
            source = Path(path)
            prompt = Adw.AlertDialog.new(translate("ui.menus.mod.add_version"), "")
            prompt.set_body_use_markup(False)
            prompt.set_body(
                translate(
                    "ui.controllers.mod_actions.ingestion.version_prompt",
                    file=source.name,
                    title=title,
                )
            )
            entry = Gtk.Entry()
            entry.set_placeholder_text(translate("ui.mod_details.properties_window.field_version"))
            entry.set_text(parse_archive_name_heuristics(source.name, is_directory=folder)[1])
            entry.set_activates_default(True)
            prompt.set_extra_child(entry)
            prompt.add_response("cancel", translate("ui.common.cancel"))
            prompt.add_response("add", translate("ui.common.add"))
            prompt.set_response_appearance("add", Adw.ResponseAppearance.SUGGESTED)
            validation_handler = entry.connect(
                "changed",
                lambda field: prompt.set_response_enabled("add", bool(field.get_text().strip())),
            )
            prompt.set_default_response("add")
            prompt.set_close_response("cancel")

            def confirmed(_dialog: Adw.AlertDialog, response: str) -> None:
                entry.disconnect(validation_handler)
                if response == "add" and current():
                    self._add_local_version(game, uid, source, entry.get_text().strip())

            prompt.connect("response", confirmed)
            prompt.present(self.window)

        if folder:
            picker.select_folder(self.window, None, picked)
        else:
            picker.open(self.window, None, picked)

    def _add_local_version(self: Any, game: str, uid: str, source: Path, version: str) -> None:
        manager = self.manager
        self._begin_busy()

        def task() -> tuple[str, bool]:
            return manager.add_offsite_version(game, uid, source, version)

        def finish() -> bool:
            self._end_busy()
            active = getattr(self.window, "current_game", None) or get_active_game_id()
            return is_window_game_current(self.window, game, active)

        def success(result: tuple[str, bool]) -> None:
            if not finish():
                return
            name, added = result
            if added:
                self.window.reload_mod_item(uid)
                self.show_toast(
                    translate("ui.controllers.mod_actions.ingestion.version_added", file=name)
                )
            else:
                self.show_toast(
                    translate("ui.controllers.mod_actions.ingestion.version_exists", file=name)
                )

        def failure(error: Exception) -> None:
            if finish():
                self.show_toast(
                    translate(
                        "ui.controllers.mod_actions.ingestion.version_failed", error=str(error)
                    )
                )

        run_in_background(task, success, failure, heavy=True)

    def on_add_mod_archive(self: Any, _action: Any = None, _param: Any = None) -> None:
        """Open a file chooser dialog to select mod archive(s) for ingestion."""
        file_dialog = getattr(Gtk, "FileDialog", None)
        if not file_dialog:
            self.show_toast(translate("ui.profiles.toasts.file_picker_not_supported"))
            return

        fd = Gtk.FileDialog.new()
        fd.set_title(translate("ui.controllers.mod_actions.ingestion.dialog_add_archive_title"))

        self._configure_archive_filters(fd)

        def _on_open_multiple_finish(_fd: Any, task_res: Any) -> None:
            if getattr(self.window, "_subscriptions_cleaned", False) is True:
                return
            paths: list[Path] = []
            try:
                gfiles = fd.open_multiple_finish(task_res)
                if not gfiles:
                    return
                n_items = gfiles.get_n_items() if hasattr(gfiles, "get_n_items") else len(gfiles)
                for i in range(n_items):
                    item = gfiles.get_item(i) if hasattr(gfiles, "get_item") else gfiles[i]
                    if item is not None:
                        p = item.get_path() if hasattr(item, "get_path") else str(item)
                        if p:
                            paths.append(Path(p))
            except Exception as e:
                logger.debug("Archive selection cancelled or failed: %s", e)
                return

            if paths:
                self.ingest_paths_in_background(paths)

        fd.open_multiple(self.window, None, _on_open_multiple_finish)

    def on_add_mod_folder(self: Any, _action: Any = None, _param: Any = None) -> None:
        """Open a directory chooser dialog to select an uncompressed mod folder for ingestion."""
        file_dialog = getattr(Gtk, "FileDialog", None)
        if not file_dialog:
            self.show_toast(translate("ui.profiles.toasts.file_picker_not_supported"))
            return

        fd = Gtk.FileDialog.new()
        fd.set_title(translate("ui.controllers.mod_actions.ingestion.dialog_add_folder_title"))

        def _on_select_folder_finish(_fd: Any, task_res: Any) -> None:
            if getattr(self.window, "_subscriptions_cleaned", False) is True:
                return
            path: Path | None = None
            try:
                gfile = fd.select_folder_finish(task_res)
                if gfile and hasattr(gfile, "get_path"):
                    p = gfile.get_path()
                    if p:
                        path = Path(p)
            except Exception as e:
                logger.debug("Folder selection cancelled or failed: %s", e)
                return

            if path:
                self.ingest_paths_in_background([path])

        fd.select_folder(self.window, None, _on_select_folder_finish)

    def ingest_paths_in_background(self: Any, paths: Sequence[Path | str]) -> None:
        """Ingest archive and folder paths into game downloads and DB in background."""
        try:
            valid_paths = [Path(p) for p in paths if p and Path(p).exists()]
            if not valid_paths:
                self.show_toast(translate("ui.controllers.mod_actions.ingestion.no_valid_items"))
                return

            game_id = getattr(self.window, "current_game", None) or get_active_game_id()
            if not game_id:
                self.show_toast(translate("ui.controllers.game_launcher.no_game_selected"))
                return

            plugin = plugin_registry.find_plugin(game_id) or plugin_registry.get_plugin(game_id)
            if not plugin or not plugin.is_configured:
                self.show_toast(
                    translate(
                        "ui.controllers.game_launcher.staging_folder_missing",
                        game=game_id,
                    )
                )
                return
        except Exception as e:
            logger.error("Failed to prepare mod ingestion: %s", e, exc_info=True)
            self.show_toast(
                translate(
                    "ui.controllers.mod_actions.ingestion.ingest_failed",
                    error=str(e),
                )
            )
            return

        self._begin_busy()

        total = len(valid_paths)
        if total == 1:
            self.show_toast(
                translate(
                    "ui.controllers.mod_actions.ingestion.ingesting_single",
                    name=valid_paths[0].name,
                )
            )
        else:
            self.show_toast(
                translate_plural(
                    "ui.controllers.mod_actions.ingestion.ingesting_multiple",
                    total,
                )
            )

        def _task() -> tuple[list[str], list[tuple[Path, Exception]]]:
            successful: list[str] = []
            failed: list[tuple[Path, Exception]] = []
            for path in valid_paths:
                try:
                    mod_uid = self.manager.ingest_offsite_mod(game_id, path)
                    successful.append(mod_uid)
                except Exception as e:
                    logger.error(
                        "Failed to ingest offsite mod '%s': %s",
                        path,
                        e,
                        exc_info=True,
                    )
                    failed.append((path, e))
            return successful, failed

        def _is_current() -> bool:
            active_game = getattr(self.window, "current_game", None) or get_active_game_id()
            return is_window_game_current(self.window, game_id, active_game)

        def _on_success(res: tuple[list[str], list[tuple[Path, Exception]]]) -> None:
            if getattr(self.window, "_subscriptions_cleaned", False) is True:
                return
            self._end_busy()
            if not _is_current():
                return
            successful, failed = res
            if successful:
                if len(successful) == 1:
                    name = valid_paths[0].stem
                    self.show_toast(
                        translate(
                            "ui.controllers.mod_actions.ingestion.ingest_success_single",
                            name=name,
                        )
                    )
                else:
                    self.show_toast(
                        translate_plural(
                            "ui.controllers.mod_actions.ingestion.ingest_success_multiple",
                            len(successful),
                        )
                    )

                def _on_loaded() -> None:
                    if not _is_current():
                        return
                    if len(successful) == 1 and hasattr(self.window, "navigation"):
                        self.window.navigation.switch_to_mods_list(game_id, successful[0])

                self.window.load_mods_from_db(on_loaded=_on_loaded)

            if failed:
                first_err = str(failed[0][1])
                self.show_toast(
                    translate(
                        "ui.controllers.mod_actions.ingestion.ingest_failed",
                        error=first_err,
                    )
                )

        def _on_error(err: Exception) -> None:
            if getattr(self.window, "_subscriptions_cleaned", False) is True:
                return
            self._end_busy()
            logger.error("Error during mod ingestion task: %s", err, exc_info=True)
            if not _is_current():
                return
            self.show_toast(
                translate(
                    "ui.controllers.mod_actions.ingestion.ingest_failed",
                    error=str(err),
                )
            )

        run_in_background(_task, _on_success, _on_error)
