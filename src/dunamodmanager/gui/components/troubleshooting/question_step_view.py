"""Question step view displaying selectable options in a Libadwaita PreferencesGroup."""

from __future__ import annotations

import logging
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk, Pango

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.troubleshooting.models import (
    QuestionOption,
    TroubleshootStep,
)
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.utils.markup import safe_markup, safe_markup_escape

logger = logging.getLogger(__name__)

_ICON_MAP = {
    "dialog-information-symbolic": icons.INFORMATION,
    "dialog-warning-symbolic": icons.WARNING,
    "dialog-error-symbolic": icons.ERROR,
    "system-search-symbolic": icons.SEARCH,
    "action-unavailable-symbolic": icons.DISABLE,
    "go-next-symbolic": icons.CHEVRON_RIGHT,
}


class QuestionStepView(Gtk.Box):
    """View rendering a troubleshooting symptom or question node."""

    def __init__(
        self,
        step: TroubleshootStep,
        on_option_selected: Callable[[str], None],
        **kwargs: Any,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=16, **kwargs)
        self.step = step
        self.on_option_selected = on_option_selected

        self.set_halign(Gtk.Align.FILL)
        self.set_valign(Gtk.Align.START)
        self.set_margin_top(8)
        self.set_margin_bottom(16)

        header_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        header_box.set_halign(Gtk.Align.START)

        title_label = Gtk.Label()
        title_label.set_markup(
            safe_markup(
                "<span size='large' weight='bold'>{title}</span>",
                title=step.title or "Troubleshooting Step",
            )
        )
        title_label.set_halign(Gtk.Align.START)
        title_label.set_wrap(True)
        title_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        header_box.append(title_label)

        if step.description:
            desc_label = Gtk.Label(label=step.description)
            desc_label.add_css_class("dim-label")
            desc_label.set_halign(Gtk.Align.START)
            desc_label.set_wrap(True)
            desc_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            header_box.append(desc_label)

        self.append(header_box)

        group = Adw.PreferencesGroup()
        group.set_title(translate("ui.troubleshooting.question.select_option"))

        for opt in step.options:
            row = self._create_option_row(opt)
            group.add(row)

        self.append(group)

    def _create_option_row(self, option: QuestionOption) -> Adw.ActionRow:
        """Create an interactive Adw.ActionRow for an option."""
        row = Adw.ActionRow()
        row.set_title(safe_markup_escape(option.label))
        if option.description:
            row.set_subtitle(safe_markup_escape(option.description))

        row.set_activatable(True)
        row.set_cursor_from_name("pointer")

        icon_name = _ICON_MAP.get(option.icon, icons.INFORMATION)
        img = icons.create_symbolic_icon(icon_name, css_classes=["accent"])
        row.add_prefix(img)

        chevron = icons.create_symbolic_icon(icons.CHEVRON_RIGHT, css_classes=["dim-label"])
        row.add_suffix(chevron)

        row.connect("activated", lambda *_: self._handle_activate(option.id))
        return row

    def _handle_activate(self, option_id: str) -> None:
        """Forward selection callback."""
        try:
            self.on_option_selected(option_id)
        except Exception as e:
            logger.error("Error activating option %s: %s", option_id, e)
