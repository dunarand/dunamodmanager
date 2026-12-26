"""Modal dialog to create or auto-detect a custom game configuration."""

import logging
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from gi.repository import Adw, Gio, GLib, Gtk

from dunamodmanager.core.config import config
from dunamodmanager.core.constants.starters import STARTER_TYPES
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.detection import (
    detect_game_plugin_data,
    standardize_nexus_domain,
)
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.plugins.starters import build_starter_plugin, suggest_starter_template
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.keybindings import bind_escape_to_close
from dunamodmanager.gui.utils.markup import (
    make_plain_action_row,
    make_plain_preferences_group,
    make_plain_toast,
)

logger = logging.getLogger(__name__)


def _steam_cover_url(steam_id: str) -> str:
    return (
        f"https://cdn.cloudflare.steamstatic.com/steam/apps/{steam_id}/header.jpg"
        if steam_id
        else ""
    )


def _template_label(template_id: str) -> str:
    key = template_id.replace("-", "_")
    return translate(f"ui.preferences.dialogs.custom_game.templates.{key}")


class AddCustomGameDialog(Adw.Window):
    """Presents a native libadwaita modal window to add/configure a game configuration."""

    def __init__(
        self,
        parent: Gtk.Window | None = None,
        initial_path: Path | None = None,
        initial_name: str | None = None,
        initial_domain: str | None = None,
        on_saved_callback: Callable[[BaseGamePlugin], None] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.set_title(translate("ui.preferences.dialogs.custom_game.window_title"))
        self.set_modal(True)
        if parent:
            self.set_transient_for(parent)
        self.set_default_size(580, 560)
        self.set_size_request(460, 420)
        bind_escape_to_close(self)

        toolbar_view = Adw.ToolbarView()
        header_bar = Adw.HeaderBar()
        header_bar.set_show_end_title_buttons(True)

        cancel_btn = Gtk.Button(label=translate("ui.common.cancel"))
        cancel_btn.connect("clicked", lambda _: self.close())
        header_bar.pack_start(cancel_btn)

        add_btn = Gtk.Button(label=translate("ui.preferences.dialogs.custom_game.save_button"))
        add_btn.add_css_class("suggested-action")
        header_bar.pack_end(add_btn)

        toolbar_view.add_top_bar(header_bar)

        page = Adw.PreferencesPage()
        group = make_plain_preferences_group(
            title=translate("ui.preferences.dialogs.custom_game.general_group_title"),
            description=translate("ui.preferences.dialogs.custom_game.general_group_desc"),
        )
        page.add(group)
        toolbar_view.set_content(page)
        toast_overlay = Adw.ToastOverlay(child=toolbar_view)
        self.set_content(toast_overlay)

        detected_folder: tuple[Path, BaseGamePlugin] | None = None
        detection_request = 0
        name_edited = bool(initial_name)
        domain_edited = bool(initial_domain)
        steam_id_edited = False
        cover_edited = False
        exe_edited = False
        template_edited = False
        populating_detected = False
        suggesting_domain = False
        auto_filling_cover = False
        saving = False
        closed = False

        # 1. Folder selection row
        dir_row = make_plain_action_row(
            title=translate("ui.preferences.dialogs.custom_game.game_dir_title"),
            subtitle=translate("ui.preferences.dialogs.custom_game.game_dir_subtitle"),
        )
        select_dir_btn = Gtk.Button(
            label=translate("ui.preferences.dialogs.custom_game.select_dir_button")
        )
        select_dir_btn.set_valign(Gtk.Align.CENTER)
        dir_row.add_suffix(select_dir_btn)
        group.add(dir_row)

        # 2. Configuration template selector
        template_model = Gtk.StringList.new([_template_label(t) for t in STARTER_TYPES])
        template_row = Adw.ComboRow(
            title=translate("ui.preferences.dialogs.custom_game.template_title"),
            subtitle=translate("ui.preferences.dialogs.custom_game.template_subtitle"),
            model=template_model,
        )
        template_row.set_use_markup(False)
        template_row.set_selected(0)
        group.add(template_row)

        # 3. Game display name
        name_entry = Adw.EntryRow(
            title=translate("ui.preferences.dialogs.custom_game.game_name_title")
        )
        if initial_name:
            name_entry.set_text(initial_name)
        group.add(name_entry)

        # 4. Nexus Domain
        domain_entry = Adw.EntryRow(
            title=translate("ui.preferences.dialogs.custom_game.nexus_domain_title")
        )
        if initial_domain:
            domain_entry.set_text(initial_domain)
        group.add(domain_entry)

        # 5. Steam App ID
        steam_id_entry = Adw.EntryRow(
            title=translate("ui.preferences.dialogs.custom_game.steam_appid_title")
        )
        group.add(steam_id_entry)

        # 6. Cover Art URL
        cover_entry = Adw.EntryRow(
            title=translate("ui.preferences.dialogs.custom_game.cover_url_title")
        )
        group.add(cover_entry)

        # 7. Executables
        exe_entry = Adw.EntryRow(
            title=translate("ui.preferences.dialogs.custom_game.exe_path_title")
        )
        group.add(exe_entry)

        def _update_save_button() -> None:
            add_btn.set_sensitive(
                not saving
                and detected_folder is not None
                and bool(name_entry.get_text().strip())
                and bool(domain_entry.get_text().strip())
            )

        def _suggest_domain(domain: str) -> None:
            nonlocal suggesting_domain
            if not domain_edited:
                suggesting_domain = True
                domain_entry.set_text(domain)
                suggesting_domain = False

        def _on_domain_changed(_entry: Adw.EntryRow, _pspec: Any) -> None:
            nonlocal domain_edited
            if not suggesting_domain:
                domain_edited = True
            _update_save_button()

        def _on_name_changed(entry: Adw.EntryRow, _pspec: Any) -> None:
            nonlocal name_edited
            if not populating_detected:
                name_edited = True
            _suggest_domain(standardize_nexus_domain(entry.get_text()))
            _update_save_button()

        def _on_cover_changed(_entry: Adw.EntryRow, _pspec: Any) -> None:
            nonlocal cover_edited
            if not populating_detected and not auto_filling_cover:
                cover_edited = True

        def _on_exe_changed(_entry: Adw.EntryRow, _pspec: Any) -> None:
            nonlocal exe_edited
            if not populating_detected:
                exe_edited = True

        def _on_template_changed(_row: Adw.ComboRow, _pspec: Any) -> None:
            nonlocal template_edited
            if not populating_detected:
                template_edited = True

        domain_entry.connect("notify::text", _on_domain_changed)
        name_entry.connect("notify::text", _on_name_changed)
        cover_entry.connect("notify::text", _on_cover_changed)
        exe_entry.connect("notify::text", _on_exe_changed)
        template_row.connect("notify::selected", _on_template_changed)

        def _show_unavailable_folder() -> None:
            nonlocal detected_folder
            detected_folder = None
            dir_row.set_subtitle(
                translate("ui.preferences.dialogs.custom_game.game_dir_unavailable")
            )
            _update_save_button()

        def _detect_folder(path: Path) -> None:
            nonlocal detection_request, detected_folder
            detection_request += 1
            request = detection_request
            detected_folder = None
            dir_row.set_subtitle(translate("ui.preferences.dialogs.custom_game.game_dir_checking"))
            _update_save_button()

            def _task() -> tuple[BaseGamePlugin, str] | None:
                if not path.is_dir():
                    return None
                return (detect_game_plugin_data(path), suggest_starter_template(path))

            def _on_success(result: tuple[BaseGamePlugin, str] | None) -> None:
                nonlocal detected_folder, populating_detected
                if closed or request != detection_request:
                    return
                if result is None:
                    _show_unavailable_folder()
                    return
                detected, suggested_template = result
                dir_row.set_subtitle(str(path))
                populating_detected = True
                try:
                    if not template_edited and suggested_template in STARTER_TYPES:
                        template_row.set_selected(STARTER_TYPES.index(suggested_template))
                    if not name_edited:
                        name_entry.set_text(detected.display_name)
                        _suggest_domain(detected.domain_name)
                    elif not domain_edited and not domain_entry.get_text().strip():
                        _suggest_domain(detected.domain_name)
                    if not steam_id_edited:
                        steam_id = str(detected.steam_app_id or "")
                        steam_id_entry.set_text(steam_id)
                        if not cover_edited:
                            cover_entry.set_text(detected.cover_url or _steam_cover_url(steam_id))
                    if not exe_edited:
                        exe_entry.set_text(", ".join(detected.exe_names))
                finally:
                    populating_detected = False
                detected_folder = (path, detected)
                _update_save_button()

            def _on_error(_error: Exception) -> None:
                if not closed and request == detection_request:
                    _show_unavailable_folder()

            run_in_background(_task, _on_success, _on_error)

        def _on_pick_folder_finish(file_dlg: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
            try:
                folder = file_dlg.select_folder_finish(result)
            except GLib.Error as e:
                logger.debug("Folder selection error: %s", e)
                return
            if closed or saving:
                return
            if folder and (folder_path := folder.get_path()):
                _detect_folder(Path(folder_path))

        def _on_pick_folder_clicked(_b: Gtk.Button) -> None:
            file_dlg = Gtk.FileDialog(
                title=translate("ui.preferences.dialogs.custom_game.select_game_dir_dialog")
            )
            file_dlg.select_folder(self, None, _on_pick_folder_finish)

        select_dir_btn.connect("clicked", _on_pick_folder_clicked)

        def _on_steam_id_changed(entry: Adw.EntryRow, _pspec: Any) -> None:
            nonlocal steam_id_edited, auto_filling_cover
            if populating_detected:
                return
            steam_id_edited = True
            sid = entry.get_text().strip()
            if sid and not cover_edited and not cover_entry.get_text().strip():
                auto_filling_cover = True
                try:
                    cover_entry.set_text(_steam_cover_url(sid))
                finally:
                    auto_filling_cover = False

        steam_id_entry.connect("notify::text", _on_steam_id_changed)

        def _on_close_request(_window: Gtk.Window) -> bool:
            nonlocal closed
            if saving:
                return True
            closed = True
            return False

        def _on_unrealize(_window: Gtk.Window) -> None:
            nonlocal closed
            closed = True

        self.connect("close-request", _on_close_request)
        self.connect("unrealize", _on_unrealize)

        def _on_add_clicked(_b: Gtk.Button) -> None:
            nonlocal saving
            if closed or saving or detected_folder is None:
                return
            dep_path, detected = detected_folder
            name = name_entry.get_text().strip()
            domain = domain_entry.get_text().strip().lower()
            if not name or not domain:
                return

            selected_idx = template_row.get_selected()
            selected_template = (
                STARTER_TYPES[selected_idx] if 0 <= selected_idx < len(STARTER_TYPES) else "generic"
            )
            user_chose_template = template_edited

            steam_id = steam_id_entry.get_text().strip()
            cover_url = cover_entry.get_text().strip() or _steam_cover_url(steam_id)
            exes = [x.strip() for x in exe_entry.get_text().split(",") if x.strip()]
            domains = dict(detected.domains)
            domains["nexus"] = domain
            preferred_exe = (
                detected.preferred_exe
                if exes == detected.exe_names or detected.preferred_exe in exes
                else None
            )

            saving = True
            toolbar_view.set_sensitive(False)
            if parent is not None:
                parent._internal_plugin_update = True

            def _save() -> BaseGamePlugin | None:
                if not dep_path.is_dir():
                    return None
                is_bundled_preset = (
                    detected.domain_name != "generic"
                    and plugin_registry.overlay_loader.find_bundled_game_yaml(
                        detected.domain_name, canonical_only=True
                    )
                    is not None
                )
                if selected_template == "generic" and not user_chose_template and is_bundled_preset:
                    plugin_to_save = replace(
                        detected,
                        display_name=name,
                        game_id=name,
                        domain_name=domain,
                        domains=domains,
                        steam_app_id=steam_id or None,
                        cover_url=cover_url or None,
                        exe_names=exes,
                        preferred_exe=preferred_exe,
                        deployment_root=dep_path,
                    )
                else:
                    plugin_to_save = build_starter_plugin(
                        domain=domain,
                        template=selected_template,
                        display_name=name,
                        deployment_root=dep_path,
                        steam_app_id=steam_id or None,
                        cover_url=cover_url or None,
                        exe_names=exes,
                        preferred_exe=preferred_exe,
                        domains=domains,
                        game_id=name,
                    )
                plugin_registry.save_plugin(
                    plugin_to_save,
                    app_config=config,
                    create_only=True,
                )
                return plugin_to_save

            def _finish_save() -> None:
                nonlocal saving
                if parent is not None:
                    parent._internal_plugin_update = False
                saving = False
                if not closed:
                    toolbar_view.set_sensitive(True)

            def _on_saved(saved_plugin: BaseGamePlugin | None) -> None:
                _finish_save()
                if closed:
                    return
                if saved_plugin is None:
                    _show_unavailable_folder()
                    return
                self.close()
                if on_saved_callback is not None:
                    on_saved_callback(saved_plugin)
                if parent is None or getattr(parent, "_subscriptions_cleaned", False):
                    return
                if getattr(parent, "_unsub_plugins", False) is None:
                    return

                if hasattr(parent, "add_toast"):
                    parent.add_toast(
                        make_plain_toast(
                            translate("ui.preferences.dialogs.custom_game.added_toast", name=name)
                        )
                    )

                from dunamodmanager.gui.utils.secondary_staging import (
                    check_and_prompt_secondary_staging,
                )

                check_and_prompt_secondary_staging(
                    parent_window=parent,
                    plugin=saved_plugin,
                    game_path=dep_path,
                )

            def _on_save_error(_error: Exception) -> None:
                _finish_save()
                if not closed:
                    toast_overlay.add_toast(
                        make_plain_toast(
                            translate("ui.preferences.dialogs.custom_game.save_failed")
                        )
                    )

            run_in_background(_save, _on_saved, _on_save_error)

        add_btn.connect("clicked", _on_add_clicked)
        _suggest_domain(standardize_nexus_domain(name_entry.get_text()))
        _update_save_button()
        if initial_path:
            _detect_folder(initial_path)
