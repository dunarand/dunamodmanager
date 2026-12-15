import logging
from pathlib import Path
from typing import Any

import gi

from dunamodmanager.gui.utils.desktop import open_path

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.paths import (
    find_proton_prefix,
    get_resolved_game_logs,
)
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.utils.keybindings import bind_escape_to_close
from dunamodmanager.gui.utils.markup import make_plain_action_row, safe_markup_escape

logger = logging.getLogger(__name__)


class GameLogsWindow(Adw.Window):
    """Window displaying resolved game engine and mod log directories."""

    def __init__(self, plugin: BaseGamePlugin, **kwargs) -> None:
        super().__init__(**kwargs)
        self.set_title(f"{translate('ui.game_logs.window_title')} — {plugin.display_name}")
        self.set_default_size(720, 560)
        self.set_size_request(520, 380)
        bind_escape_to_close(self)
        self._closed = False
        self.connect("close-request", self._on_close_request)
        self.connect("destroy", self._on_destroy)

        self.logs_page = Adw.PreferencesPage(
            title=translate("ui.game_logs.window_title"), icon_name=icons.OPEN_LOGS
        )
        toolbar_view = Adw.ToolbarView()
        toolbar_view.add_top_bar(Adw.HeaderBar())
        toolbar_view.set_content(self.logs_page)
        self.set_content(toolbar_view)

        loading_group = Adw.PreferencesGroup()
        spinner_row = Adw.ActionRow(title=translate("ui.game_logs.discovering"))
        spinner = Gtk.Spinner(spinning=True)
        spinner.set_size_request(24, 24)
        spinner.set_valign(Gtk.Align.CENTER)
        spinner_row.add_suffix(spinner)
        loading_group.add(spinner_row)
        self.logs_page.add(loading_group)

        def _task():
            resolved = get_resolved_game_logs(plugin)
            pfx = find_proton_prefix(plugin)
            dep_root = plugin.deployment_root
            return {
                "resolved": resolved,
                "pfx": pfx,
                "dep_exists": bool(dep_root and Path(dep_root).exists()),
                "pfx_exists": bool(pfx and pfx.exists()),
            }

        def _error(err: Exception) -> None:
            if self._closed:
                return
            self.logs_page.remove(loading_group)
            err_group = Adw.PreferencesGroup(title=translate("ui.game_logs.error_title"))
            err_row = make_plain_action_row(
                title=translate("ui.game_logs.error_desc"),
                subtitle=str(err),
            )
            err_group.add(err_row)
            self.logs_page.add(err_group)

        def _success(data: dict[str, Any]):
            if self._closed:
                return
            self.logs_page.remove(loading_group)
            resolved = data["resolved"]
            pfx = data["pfx"]

            # ── 1. Mod & Framework Logs ───────────────────────────────────────────
            mod_group = Adw.PreferencesGroup(
                title=translate("ui.game_logs.mod_logs_title"),
                description=translate("ui.game_logs.mod_logs_desc"),
            )
            self.logs_page.add(mod_group)

            if resolved["mod"]:
                for item in resolved["mod"]:
                    self._add_log_row(mod_group, item)
            else:
                empty_mod_row = Adw.ActionRow(
                    title=translate("ui.game_logs.mod_logs_empty_title"),
                    subtitle=translate("ui.game_logs.mod_logs_empty_subtitle"),
                )
                mod_group.add(empty_mod_row)

            # ── 2. Game Engine & Crash Logs ───────────────────────────────────────
            engine_group = Adw.PreferencesGroup(
                title=translate("ui.game_logs.game_logs_title"),
                description=translate("ui.game_logs.game_logs_desc"),
            )
            self.logs_page.add(engine_group)

            if resolved["engine"]:
                for item in resolved["engine"]:
                    self._add_log_row(engine_group, item)
            else:
                empty_eng_row = Adw.ActionRow(
                    title=translate("ui.game_logs.game_logs_empty_title"),
                    subtitle=translate("ui.game_logs.game_logs_empty_subtitle"),
                )
                engine_group.add(empty_eng_row)

            # ── 3. Runtime & Prefix Paths ─────────────────────────────────────────
            info_group = Adw.PreferencesGroup(
                title=translate("ui.game_logs.env_paths_title"),
                description=translate("ui.game_logs.env_paths_desc"),
            )
            self.logs_page.add(info_group)

            # Deployment Root
            dep_root = plugin.deployment_root
            dep_row = make_plain_action_row(
                title=translate("ui.game_logs.deployment_dir"),
                subtitle=str(dep_root) if dep_root else translate("ui.game_logs.not_configured"),
            )
            if dep_root and data["dep_exists"]:
                dep_btn = Gtk.Button(label=translate("ui.game_logs.open_btn"))
                dep_btn.set_valign(Gtk.Align.CENTER)
                dep_btn.connect(
                    "clicked",
                    lambda _, p=dep_root: self._open_path(Path(p)),
                )
                dep_row.add_suffix(dep_btn)
            info_group.add(dep_row)

            # Proton Prefix
            pfx_row = make_plain_action_row(
                title=translate("ui.game_logs.wine_prefix"),
                subtitle=str(pfx) if pfx else translate("ui.game_logs.proton_not_detected"),
            )
            if pfx and data["pfx_exists"]:
                pfx_btn = Gtk.Button(label=translate("ui.game_logs.open_btn"))
                pfx_btn.set_valign(Gtk.Align.CENTER)
                pfx_btn.connect(
                    "clicked",
                    lambda _, p=pfx: self._open_path(Path(p)),
                )
                pfx_row.add_suffix(pfx_btn)
            info_group.add(pfx_row)

        from dunamodmanager.gui.utils.async_helpers import run_in_background

        run_in_background(_task, _success, _error)

    def _on_close_request(self, *_args: Any) -> bool:
        self._closed = True
        return False

    def _on_destroy(self, *_args: Any) -> None:
        self._closed = True

    def _add_log_row(self, group: Adw.PreferencesGroup, item: dict[str, object]) -> None:
        raw = str(item.get("raw", ""))
        res_path = item.get("path")
        exists = bool(item.get("exists", False))
        path_str = str(res_path) if res_path else ""

        status_text = path_str if exists else translate("ui.game_logs.dir_not_found", path=path_str)
        row = Adw.ActionRow(title=safe_markup_escape(raw), subtitle=safe_markup_escape(status_text))

        btn = Gtk.Button(
            label=(
                translate("ui.game_logs.open_btn")
                if exists
                else translate("ui.game_logs.not_found_btn")
            )
        )
        btn.set_valign(Gtk.Align.CENTER)
        btn.set_sensitive(exists)

        if exists:
            btn.add_css_class("suggested-action")
            if isinstance(res_path, Path):
                btn.connect(
                    "clicked",
                    lambda _, p=res_path: self._open_path(p),
                )

        row.add_suffix(btn)
        group.add(row)

    def _open_path(self, target: Path) -> None:
        if target.exists():
            open_path(target)
