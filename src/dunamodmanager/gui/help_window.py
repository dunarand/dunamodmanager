from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

from dunamodmanager.core.i18n import translate
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.utils.keybindings import bind_escape_to_close
from dunamodmanager.gui.utils.markup import make_plain_action_row


class HelpWindow(Adw.Window):
    """Help & Shortcuts window for dunamodmanager."""

    _instance: Any = None

    @classmethod
    def open(cls, transient_for: Gtk.Window | None = None, **kwargs: Any) -> Any:
        """Open or focus the singleton HelpWindow instance."""
        if cls._instance is not None:
            inst = cls._instance
            if transient_for:
                inst.set_transient_for(transient_for)
            inst.present()
            return inst

        win = cls(transient_for=transient_for, **kwargs)
        win.present()
        return win

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        HelpWindow._instance = self
        self.connect("close-request", self._on_help_close)
        self.connect("destroy", self._on_help_destroy)
        self.set_title(translate("ui.help.title"))
        self.set_default_size(700, 620)
        self.set_size_request(520, 400)
        bind_escape_to_close(self)

        self.refresh_language()

    def refresh_language(self) -> None:
        self.set_title(translate("ui.help.title"))
        # ── 1. Shortcuts Page ─────────────────────────────────────────────────
        shortcuts_page = Adw.PreferencesPage(
            title=translate("ui.help.shortcuts_title"),
            icon_name=icons.KEYBOARD_SHORTCUTS,
        )
        toolbar_view = Adw.ToolbarView()
        toolbar_view.add_top_bar(Adw.HeaderBar())
        toolbar_view.set_content(shortcuts_page)
        self.set_content(toolbar_view)

        def _add_shortcut_row(
            group: Adw.PreferencesGroup,
            title: str,
            accel: str,
            subtitle: str = "",
        ) -> None:
            row = make_plain_action_row(title=title, subtitle=subtitle)
            label = Gtk.ShortcutLabel(accelerator=accel)
            label.set_valign(Gtk.Align.CENTER)
            row.add_suffix(label)
            group.add(row)

        # Navigation & Search
        nav_group = Adw.PreferencesGroup(
            title=translate("ui.help.nav_group_title"),
            description=translate("ui.help.nav_group_desc"),
        )
        shortcuts_page.add(nav_group)
        _add_shortcut_row(
            nav_group,
            translate("ui.help.nav_focus_search_title"),
            "<Control>f",
            translate("ui.help.nav_focus_search_desc"),
        )
        _add_shortcut_row(
            nav_group,
            translate("ui.help.nav_clear_search_title"),
            "Escape",
            translate("ui.help.nav_clear_search_desc"),
        )
        _add_shortcut_row(
            nav_group,
            translate("ui.help.nav_mods_view_title"),
            "<Control>1",
            translate("ui.help.nav_mods_view_desc"),
        )
        _add_shortcut_row(
            nav_group,
            translate("ui.help.nav_downloads_view_title"),
            "<Control>2",
            translate("ui.help.nav_downloads_view_desc"),
        )
        _add_shortcut_row(
            nav_group,
            translate("ui.help.nav_logs_view_title"),
            "<Control>3",
            translate("ui.help.nav_logs_view_desc"),
        )
        _add_shortcut_row(
            nav_group,
            translate("ui.help.nav_preview_pane_title"),
            "F9",
            translate("ui.help.nav_preview_pane_desc"),
        )

        # Mod Management
        mod_group = Adw.PreferencesGroup(
            title=translate("ui.help.mgmt_group_title"),
            description=translate("ui.help.mgmt_group_desc"),
        )
        shortcuts_page.add(mod_group)
        _add_shortcut_row(
            mod_group,
            translate("ui.help.mgmt_toggle_title"),
            "space",
            translate("ui.help.mgmt_toggle_desc"),
        )
        _add_shortcut_row(
            mod_group,
            translate("ui.help.mgmt_browse_staging_title"),
            "<Control>b",
            translate("ui.help.mgmt_browse_staging_desc"),
        )
        _add_shortcut_row(
            mod_group,
            translate("ui.help.mgmt_open_nexus_title"),
            "<Control>x",
            translate("ui.help.mgmt_open_nexus_desc"),
        )
        _add_shortcut_row(
            mod_group,
            translate("ui.help.mgmt_stage_title"),
            "<Control>s",
            translate("ui.help.mgmt_stage_desc"),
        )
        _add_shortcut_row(
            mod_group,
            translate("ui.help.mgmt_delete_title"),
            "Delete",
            translate("ui.help.mgmt_delete_desc"),
        )

        # Operations & Game
        ops_group = Adw.PreferencesGroup(
            title=translate("ui.help.ops_group_title"),
            description=translate("ui.help.ops_group_desc"),
        )
        shortcuts_page.add(ops_group)
        _add_shortcut_row(
            ops_group,
            translate("ui.help.ops_refresh_title"),
            "<Control>r",
            translate("ui.help.ops_refresh_desc"),
        )
        _add_shortcut_row(
            ops_group,
            translate("ui.help.ops_updates_title"),
            "<Control>u",
            translate("ui.help.ops_updates_desc"),
        )
        _add_shortcut_row(
            ops_group,
            translate("ui.help.ops_verify_title"),
            "<Control><Shift>v",
            translate("ui.help.ops_verify_desc"),
        )
        _add_shortcut_row(
            ops_group,
            translate("ui.help.ops_launch_title"),
            "<Control>g",
            translate("ui.help.ops_launch_desc"),
        )
        _add_shortcut_row(
            ops_group,
            translate("ui.help.ops_preferences_title"),
            "<Control>comma",
            translate("ui.help.ops_preferences_desc"),
        )
        _add_shortcut_row(
            ops_group,
            translate("ui.help.ops_help_title"),
            "F1",
            translate("ui.help.ops_help_desc"),
        )

    def _on_help_close(self, _win: Any) -> bool:
        if HelpWindow._instance is self:
            HelpWindow._instance = None
        return False

    def _on_help_destroy(self, _win: Any) -> None:
        if HelpWindow._instance is self:
            HelpWindow._instance = None

    def destroy(self) -> None:
        if HelpWindow._instance is self:
            HelpWindow._instance = None
        super().destroy()
