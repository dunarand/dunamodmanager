"""Reusable Active Filter Chip component for filtering and selection bars in GTK 4 / libadwaita."""

from collections.abc import Callable
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Pango", "1.0")
from gi.repository import Gtk, Pango

from dunamodmanager.core.i18n import translate
from dunamodmanager.gui import symbolic_icons as icons


class ActiveFilterChip(Gtk.Box):
    """
    A compact active filter chip displaying an icon, truncated/ellipsized label,
    a dismissal button, middle-mouse click dismissal, and responsive non-expanding bounds.
    """

    def __init__(
        self,
        label: str = "",
        icon_name: str | None = None,
        on_dismiss: Callable[[], None] | None = None,
        tooltip: str | None = None,
        max_chars: int = 14,
        **kwargs: Any,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=4, **kwargs)
        self.add_css_class("tag-chip")
        self.add_css_class("suggested-action")
        self.set_valign(Gtk.Align.CENTER)
        self.set_hexpand(False)

        self._on_dismiss = on_dismiss
        self._full_text = label

        # Optional leading icon
        self._icon_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        self._icon_box.set_valign(Gtk.Align.CENTER)
        self.append(self._icon_box)
        if icon_name:
            self._icon_box.append(icons.create_symbolic_icon(icon_name))

        # Truncated & ellipsized text label
        self.label_widget = Gtk.Label(label=label)
        self.label_widget.set_valign(Gtk.Align.CENTER)
        self.label_widget.set_ellipsize(Pango.EllipsizeMode.END)
        self.label_widget.set_max_width_chars(max_chars)
        self.label_widget.set_hexpand(False)
        self.append(self.label_widget)

        # Dismiss button
        self.btn_dismiss = icons.create_symbolic_button(
            icons.REMOVE_CHIP,
            tooltip_text=translate("ui.common.clear_filter"),
        )
        self.btn_dismiss.set_valign(Gtk.Align.CENTER)
        self.btn_dismiss.connect("clicked", self._on_btn_dismiss_clicked)
        self.append(self.btn_dismiss)

        # Middle mouse button click gesture to remove filter
        click_gesture = Gtk.GestureClick.new()
        click_gesture.set_button(0)  # Listen to all buttons
        click_gesture.connect("pressed", self._on_gesture_pressed)
        self.add_controller(click_gesture)

        self._update_tooltip(tooltip or translate("ui.common.filter_prefix", label=label))

    def set_filter(
        self,
        label: str,
        icon_name: str | None = None,
        tooltip: str | None = None,
        max_chars: int = 14,
    ) -> None:
        """Update the filter chip's text, icon, and tooltip."""
        self._full_text = label
        self.label_widget.set_text(label)
        self.label_widget.set_max_width_chars(max_chars)

        while child := self._icon_box.get_first_child():
            self._icon_box.remove(child)
        if icon_name:
            self._icon_box.append(icons.create_symbolic_icon(icon_name))

        self._update_tooltip(tooltip or translate("ui.common.filter_prefix", label=label))
        self.set_visible(True)

    def _update_tooltip(self, text: str) -> None:
        hint = translate("ui.common.clear_filter_interaction")
        full_tt = f"{text}\n{hint}"
        self.set_tooltip_text(full_tt)

    def _on_btn_dismiss_clicked(self, _btn: Gtk.Button) -> None:
        self.clear(notify=True)

    def _on_gesture_pressed(
        self,
        gesture: Gtk.GestureClick,
        _n_press: int,
        _x: float,
        _y: float,
    ) -> None:
        button = gesture.get_current_button()
        # Button 2 is middle mouse button
        if button == 2:
            self.clear(notify=True)

    def clear(self, notify: bool = True) -> None:
        """Clear filter chip and optionally trigger dismiss callback."""
        self.set_visible(False)
        if notify and self._on_dismiss and not getattr(self, "_is_clearing", False):
            try:
                self._is_clearing = True
                self._on_dismiss()
            finally:
                self._is_clearing = False
