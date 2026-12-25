"""Preference rows with explicitly owned responsive text and actions."""

from gi.repository import Adw, Gtk

from dunamodmanager.gui.components.adaptive_actions import AdaptiveActions
from dunamodmanager.gui.components.compact_wrap_box import CompactWrapBox
from dunamodmanager.gui.constants import SPACING_COMPACT, SPACING_NORMAL


class AdaptiveActionRow(Adw.PreferencesRow):
    """Keep Adwaita's text row intact while allocating actions independently."""

    def __init__(self) -> None:
        super().__init__()
        self._text_row = Adw.ActionRow()
        # ActionRow requires a ListBox parent to receive native row styling.
        text_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        text_list.add_css_class("adaptive-row-text")
        text_list.set_valign(Gtk.Align.CENTER)
        text_list.append(self._text_row)
        self._text_row.set_activatable(False)
        self.set_activatable(False)
        self._actions = CompactWrapBox(spacing=SPACING_COMPACT)
        self._actions.set_margin_start(SPACING_NORMAL)
        self._actions.set_margin_end(SPACING_NORMAL)
        self._actions.set_margin_top(SPACING_COMPACT)
        self._actions.set_margin_bottom(SPACING_COMPACT)
        self.set_child(AdaptiveActions(text_list, self._actions))
        self.connect("notify::title", AdaptiveActionRow._sync_title)
        self.connect("notify::use-markup", AdaptiveActionRow._sync_markup)

    @property
    def text_row(self) -> Adw.ActionRow:
        return self._text_row

    def _sync_title(self, *_args: object) -> None:
        self._text_row.set_title(self.get_title())

    def _sync_markup(self, *_args: object) -> None:
        self._text_row.set_use_markup(self.get_use_markup())

    def set_subtitle(self, subtitle: str) -> None:
        self._text_row.set_subtitle(subtitle)

    def get_subtitle(self) -> str:
        return self._text_row.get_subtitle() or ""

    def set_subtitle_lines(self, lines: int) -> None:
        self._text_row.set_subtitle_lines(lines)

    def set_title_lines(self, lines: int) -> None:
        self._text_row.set_title_lines(lines)

    def add_prefix(self, widget: Gtk.Widget) -> None:
        self._text_row.add_prefix(widget)

    def add_action(self, widget: Gtk.Widget) -> None:
        if isinstance(widget, CompactWrapBox):
            # A nested action group must use the region's allocated width,
            # rather than its natural width (the largest individual button).
            widget.set_hexpand(True)
            widget.set_halign(Gtk.Align.FILL)
        self._actions.append(widget)
