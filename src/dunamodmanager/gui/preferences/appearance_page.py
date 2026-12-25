"""Theme picker, custom-theme library, and reversible live editor."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import uuid4

import cairo
from gi.repository import Adw, Gdk, Gtk

from dunamodmanager.core.analytics.models import RGBA
from dunamodmanager.core.appearance import (
    ARTWORK_THEME,
    BUILTIN_THEMES,
    SYSTEM_THEME,
    InterfacePalette,
)
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.i18n.markup import sanitize_display_text
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.appearance import AppearanceController
from dunamodmanager.gui.utils.keybindings import bind_escape_to_close
from dunamodmanager.gui.utils.markup import make_plain_action_row, make_plain_toast

from .persistence_feedback import refresh_persistence_banner

if TYPE_CHECKING:
    from .window import PreferencesWindow


class AppearancePage:
    """Keep the preferences controls in sync with the application theme."""

    def __init__(self, window: PreferencesWindow, controller: AppearanceController) -> None:
        self.window = window
        self.controller = controller
        self._closed = False
        self._updating = False
        self._options: dict[str, str] = {}
        self._custom_rows: list[Adw.ActionRow] = []
        self._custom_themes: dict[str, tuple[str, InterfacePalette]] | None = None
        self._editor: ThemeEditor | None = None
        self._last_failed_save: tuple[str, str | None] | None = None

        theme_group = Adw.PreferencesGroup(title=translate("ui.preferences.appearance.theme_group"))
        window.appearance_page.add(theme_group)
        self.picker = Adw.ComboRow(title=translate("ui.preferences.appearance.theme"))
        self.picker.connect("notify::selected", self._on_selected)
        theme_group.add(self.picker)

        self.preview_row = make_plain_action_row(translate("ui.preferences.appearance.preview"))
        self.swatches = Gtk.DrawingArea(content_width=112, content_height=22)
        self.swatches.set_valign(Gtk.Align.CENTER)
        self.swatches.set_draw_func(self._draw_swatches)
        self.preview_row.add_suffix(self.swatches)
        theme_group.add(self.preview_row)

        self._manage = Adw.PreferencesGroup(
            title=translate("ui.preferences.appearance.custom_group")
        )
        window.appearance_page.add(self._manage)
        self._new_row = make_plain_action_row(translate("ui.preferences.appearance.duplicate"))
        self._new_row.set_activatable(True)
        self._new_row.add_prefix(icons.create_symbolic_icon(icons.COPY))
        self._new_row.add_suffix(icons.create_symbolic_icon(icons.CHEVRON_RIGHT))
        self._new_row.connect("activated", lambda _row: self._open_editor())
        self._manage.add(self._new_row)

        self._handler = controller.connect("changed", self._sync)
        self._sync()

    def _draw_swatches(
        self, _area: Gtk.DrawingArea, cr: cairo.Context, width: int, height: int
    ) -> None:
        palette = self.controller.editor_base()
        if self.controller.high_contrast:
            return
        step = width / len(InterfacePalette.COLOR_ROLES)
        for index, role in enumerate(InterfacePalette.COLOR_ROLES):
            color = RGBA.from_hex(
                palette.accent_background if role == "accent" else getattr(palette, role)
            )
            cr.set_source_rgb(color.r, color.g, color.b)
            cr.rectangle(index * step, 2, step - 2, height - 4)
            cr.fill_preserve()
            cr.set_source_rgba(0.5, 0.5, 0.5, 0.55)
            cr.set_line_width(1)
            cr.stroke()

    def _sync(self, *_args: object) -> None:
        custom = self.controller.custom_themes
        options = {
            SYSTEM_THEME: translate("ui.preferences.appearance.system"),
            ARTWORK_THEME: translate("ui.preferences.appearance.artwork"),
            **BUILTIN_THEMES,
            **{theme_id: sanitize_display_text(name) for theme_id, (name, _) in custom.items()},
        }
        selected = self.controller.selected_id
        self._updating = True
        try:
            if options != self._options:
                self._options = options
                self.picker.set_model(Gtk.StringList.new(list(options.values())))
            self.picker.set_selected(list(options).index(selected))
        finally:
            self._updating = False

        ready = self.controller.artwork_available
        status = ""
        if self.controller.high_contrast:
            status = translate("ui.preferences.appearance.high_contrast")
        elif selected == ARTWORK_THEME:
            if self.controller.artwork_loading:
                status = translate("ui.preferences.appearance.artwork_loading")
            elif not ready:
                status = translate("ui.preferences.appearance.artwork_missing")
        self.preview_row.set_subtitle(status)
        self.swatches.set_visible(not self.controller.high_contrast)
        self.swatches.queue_draw()

        artwork_selected = selected == ARTWORK_THEME
        self._new_row.set_title(
            translate("ui.preferences.appearance.save_artwork")
            if artwork_selected
            else translate("ui.preferences.appearance.duplicate")
        )
        self._new_row.set_sensitive(not artwork_selected or ready)
        self.picker.set_sensitive(not self.controller.saving)
        self._manage.set_sensitive(not self.controller.saving)
        if custom != self._custom_themes:
            self._custom_themes = custom
            self._rebuild_custom_rows(custom)

    def _rebuild_custom_rows(self, custom: dict[str, tuple[str, InterfacePalette]]) -> None:
        for row in self._custom_rows:
            self._manage.remove(row)
        self._custom_rows.clear()
        for theme_id, (name, _) in custom.items():
            row = make_plain_action_row(name)
            edit = icons.create_symbolic_button(
                icons.EDIT, tooltip_text=translate("ui.preferences.appearance.edit")
            )
            delete = icons.create_symbolic_button(
                icons.DELETE, tooltip_text=translate("ui.common.delete")
            )
            for button in (edit, delete):
                button.set_valign(Gtk.Align.CENTER)
                row.add_suffix(button)
            edit.connect("clicked", lambda _btn, key=theme_id: self._open_editor(key))
            delete.connect("clicked", lambda _btn, key=theme_id: self._confirm_delete(key))
            row.set_activatable_widget(edit)
            self._manage.add(row)
            self._custom_rows.append(row)

    def _on_selected(self, row: Adw.ComboRow, _pspec: object) -> None:
        index = row.get_selected()
        if self._updating or not 0 <= index < len(self._options):
            return
        theme_id = list(self._options)[index]
        if theme_id != self.controller.selected_id:
            self._last_failed_save = (theme_id, None)
            self.controller.save(theme_id, self._show_save_error)

    def _retry_last_save(self) -> None:
        if self._closed or self._last_failed_save is None:
            return
        theme_id, edit_id = self._last_failed_save
        self.controller.save(theme_id, self._show_save_error, edit_id=edit_id)

    def _show_save_error(self, error: Exception | None) -> None:
        if error is None:
            self._last_failed_save = None
            return
        if not self._closed:
            refresh_persistence_banner(self.window)
            toast = make_plain_toast(translate("ui.preferences.appearance.save_error"), timeout=6)
            toast.set_button_label(translate("ui.common.retry"))
            toast.connect("button-clicked", lambda _t: self._retry_last_save())
            self.window.add_toast(toast)

    def _open_editor(self, theme_id: str | None = None) -> None:
        if self._editor is not None:
            self._editor.present()
            return
        if theme_id is None:
            selection = self._options[self.controller.selected_id]
            name = translate("ui.preferences.appearance.copy_name", theme=selection)
            palette = self.controller.editor_base()
        else:
            name, palette = self.controller.custom_themes[theme_id]
        self._editor = ThemeEditor(self, theme_id, name, palette)
        self._editor.present()

    def _confirm_delete(self, theme_id: str) -> None:
        heading = translate("ui.preferences.appearance.delete_title")
        name, _palette = self.controller.custom_themes[theme_id]
        body = sanitize_display_text(translate("ui.preferences.appearance.delete_body", theme=name))
        if hasattr(Adw, "AlertDialog"):
            dialog = Adw.AlertDialog.new(heading, body)
        else:
            dialog = Adw.MessageDialog.new(self.window, heading, body)
        dialog.add_response("cancel", translate("ui.common.cancel"))
        dialog.add_response("delete", translate("ui.common.delete"))
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)

        def remove(_dialog: object, response: str) -> None:
            if response == "delete" and not self._closed:
                selected = self.controller.selected_id
                target_id = SYSTEM_THEME if selected == theme_id else selected
                self._last_failed_save = (target_id, theme_id)
                self.controller.save(
                    target_id,
                    self._show_save_error,
                    edit_id=theme_id,
                )

        dialog.connect("response", remove)
        if isinstance(dialog, Gtk.Window):
            dialog.present()
        else:
            dialog.present(self.window)

    def close(self) -> None:
        self._closed = True
        self.controller.disconnect(self._handler)
        if self._editor is not None:
            self._editor.discard()


class ThemeEditor(Adw.Window):
    """Edit colors with an application preview that is discarded on close."""

    def __init__(
        self, page: AppearancePage, theme_id: str | None, name: str, palette: InterfacePalette
    ) -> None:
        super().__init__(transient_for=page.window, modal=True, destroy_with_parent=True)
        self._page = page
        self._theme_id = theme_id or f"custom:{uuid4()}"
        self._closed = False
        self._saving = False
        self._save_failed = False
        self.set_title(translate("ui.preferences.appearance.edit"))
        self.set_default_size(480, 550)
        self.connect("close-request", self._on_close)
        bind_escape_to_close(self)

        view = Adw.ToolbarView()
        view.add_top_bar(Adw.HeaderBar())
        self.set_content(view)
        preferences = Adw.PreferencesPage()
        view.set_content(preferences)
        self._group = Adw.PreferencesGroup()
        preferences.add(self._group)

        self._name = Adw.EntryRow(title=translate("ui.preferences.appearance.name"))
        self._name.set_text(name)
        self._group.add(self._name)
        self._dark = Adw.SwitchRow(title=translate("ui.preferences.appearance.dark"))
        self._dark.set_active(palette.dark)
        self._group.add(self._dark)
        self._color_controls = {
            role: self._add_color(role, getattr(palette, role))
            for role in InterfacePalette.COLOR_ROLES
        }

        footer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._feedback = Gtk.Label(
            wrap=True, xalign=0, margin_start=12, margin_end=12, margin_top=6
        )
        footer.append(self._feedback)
        actions = Gtk.ActionBar()
        footer.append(actions)
        view.add_bottom_bar(footer)
        self._cancel = Gtk.Button(label=translate("ui.common.cancel"))
        self._cancel.connect("clicked", lambda _button: self.discard())
        self._save = Gtk.Button(label=translate("ui.common.save"))
        self._save.add_css_class("suggested-action")
        self._save.connect("clicked", self._save_clicked)
        actions.pack_end(self._save)
        actions.pack_end(self._cancel)
        self._name.connect("notify::text", self._update)
        self._dark.connect("notify::active", self._update)
        self._update()

    def _add_color(self, role: str, color: str) -> Gtk.ColorDialogButton | Gtk.ColorButton:
        title = translate(f"ui.preferences.appearance.colors.{role}")
        row = make_plain_action_row(title)
        rgba = Gdk.RGBA()
        rgba.parse(color)
        if hasattr(Gtk, "ColorDialogButton"):
            button = Gtk.ColorDialogButton(dialog=Gtk.ColorDialog(title=title, with_alpha=False))
            button.set_rgba(rgba)
            button.connect("notify::rgba", self._update)
        else:
            button = Gtk.ColorButton(title=title, use_alpha=False)
            button.set_rgba(rgba)
            button.connect("color-set", self._update)
        button.set_valign(Gtk.Align.CENTER)
        button.update_property([Gtk.AccessibleProperty.LABEL], [title])
        row.add_suffix(button)
        self._group.add(row)
        return button

    def _draft(self) -> InterfacePalette:
        colors = {}
        for role, button in self._color_controls.items():
            rgba = button.get_rgba()
            colors[role] = RGBA(rgba.red, rgba.green, rgba.blue).to_hex()
        return InterfacePalette(dark=self._dark.get_active(), **colors)

    def _update(self, *_args: object) -> None:
        self._save_failed = False
        palette = self._draft()
        if palette.has_readable_text:
            self._page.controller.set_preview(palette)
        self._sync_controls(palette)

    def _sync_controls(self, palette: InterfacePalette) -> None:
        readable = palette.has_readable_text
        named = bool(self._name.get_text().strip())
        status = ""
        if self._save_failed:
            status = translate("ui.preferences.appearance.save_error")
        elif not readable:
            status = translate("ui.preferences.appearance.low_contrast")
        self._feedback.set_label(status)
        self._feedback.set_visible(bool(status))
        self._save.set_sensitive(named and readable and not self._saving)
        self._cancel.set_sensitive(not self._saving)
        self._group.set_sensitive(not self._saving)

    def _save_clicked(self, _button: Gtk.Button) -> None:
        name, palette = self._name.get_text().strip(), self._draft()
        if not name or not palette.has_readable_text or self._saving:
            return
        self._saving = True
        self._save_failed = False
        self._sync_controls(palette)

        def finished(error: Exception | None) -> None:
            self._saving = False
            if self._closed:
                return
            if error is None:
                self.discard()
            else:
                self._save_failed = True
                refresh_persistence_banner(self._page.window)
                self._sync_controls(palette)

        self._page.controller.save(
            self._theme_id, finished, edit_id=self._theme_id, entry=(name, palette)
        )

    def _on_close(self, _window: Gtk.Window) -> bool:
        if self._saving:
            return True
        self._release_preview()
        return False

    def _release_preview(self) -> None:
        if not self._closed:
            self._closed = True
            self._page._editor = None
            self._page.controller.set_preview(None)

    def discard(self) -> None:
        self._release_preview()
        self.destroy()
