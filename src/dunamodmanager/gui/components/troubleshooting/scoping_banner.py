"""Contextual action banner displayed in MainWindow during Bisection Scoping Mode."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk, Pango

from dunamodmanager.core.i18n import translate, translate_markup
from dunamodmanager.gui import symbolic_icons as icons

logger = logging.getLogger(__name__)


class BisectionScopingBanner(Gtk.Box):
    """
    Action banner attached directly above the mod table during Bisection Scoping Mode.
    Offers 1-click batch actions to Pin, Exclude, or Clear troubleshooter tags
    on selected mods, and return to the Troubleshooting Assistant.
    """

    def __init__(
        self,
        on_pin: Callable[[], None] | None = None,
        on_exclude: Callable[[], None] | None = None,
        on_clear: Callable[[], None] | None = None,
        on_done: Callable[[], None] | None = None,
        on_pin_selected: Callable[[], None] | None = None,
        on_exclude_selected: Callable[[], None] | None = None,
        on_clear_tags: Callable[[], None] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, **kwargs)
        self.on_pin_selected = on_pin or on_pin_selected
        self.on_exclude_selected = on_exclude or on_exclude_selected
        self.on_clear_tags = on_clear or on_clear_tags
        self.on_done = on_done

        self.revealer = Gtk.Revealer()
        self.revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)
        self.revealer.set_transition_duration(200)
        self.revealer.set_reveal_child(False)
        self.append(self.revealer)

        self._build_content()
        self.update_selection_count(0)

    def _build_content(self) -> None:
        """Construct banner layout and batch action buttons."""
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        bar.add_css_class("scoping-banner")
        bar.set_hexpand(True)
        bar.set_margin_top(2)
        bar.set_margin_bottom(2)
        bar.set_margin_start(4)
        bar.set_margin_end(4)

        # Left Info Group
        info_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        info_box.set_valign(Gtk.Align.CENTER)
        info_box.set_hexpand(True)
        info_box.set_halign(Gtk.Align.START)

        icon = icons.create_symbolic_icon(icons.TARGET, css_classes=["accent"])
        info_box.append(icon)

        self.lbl_info = Gtk.Label()
        self.lbl_info.set_use_markup(True)
        self.lbl_info.set_markup(translate_markup("ui.troubleshooting.scoping_banner.info_markup"))
        self.lbl_info.set_tooltip_text(translate("ui.troubleshooting.scoping_banner.info_tooltip"))
        self.lbl_info.set_halign(Gtk.Align.START)
        self.lbl_info.set_ellipsize(Pango.EllipsizeMode.END)
        info_box.append(self.lbl_info)

        self.lbl_selection = Gtk.Label()
        self.lbl_selection.add_css_class("dim-label")
        self.lbl_selection.set_halign(Gtk.Align.START)
        self.lbl_selection.set_ellipsize(Pango.EllipsizeMode.END)
        info_box.append(self.lbl_selection)

        bar.append(info_box)

        # Right Action Buttons
        actions_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        actions_box.set_valign(Gtk.Align.CENTER)
        actions_box.set_halign(Gtk.Align.END)
        actions_box.set_hexpand(False)

        self.btn_pin = Gtk.Button(label=translate("ui.troubleshooting.scoping_banner.pin_btn"))
        self.btn_pin.set_tooltip_text(translate("ui.troubleshooting.scoping_banner.pin_tooltip"))
        self.btn_pin.add_css_class("flat")
        self.btn_pin.connect("clicked", self._on_pin_clicked)
        actions_box.append(self.btn_pin)

        self.btn_exclude = Gtk.Button(
            label=translate("ui.troubleshooting.scoping_banner.exclude_btn")
        )
        self.btn_exclude.set_tooltip_text(
            translate("ui.troubleshooting.scoping_banner.exclude_tooltip")
        )
        self.btn_exclude.add_css_class("flat")
        self.btn_exclude.connect("clicked", self._on_exclude_clicked)
        actions_box.append(self.btn_exclude)

        self.btn_clear = Gtk.Button(label=translate("ui.common.clear"))
        self.btn_clear.set_tooltip_text(
            translate("ui.troubleshooting.scoping_banner.clear_tooltip")
        )
        self.btn_clear.add_css_class("flat")
        self.btn_clear.connect("clicked", self._on_clear_clicked)
        actions_box.append(self.btn_clear)

        self.btn_done = Gtk.Button(
            child=icons.create_symbolic_button_content(
                icons.APPLY, translate("ui.troubleshooting.scoping_banner.done_btn")
            )
        )
        self.btn_done.set_tooltip_text(translate("ui.troubleshooting.scoping_banner.done_tooltip"))
        self.btn_done.add_css_class("suggested-action")
        self.btn_done.connect("clicked", self._on_done_clicked)
        actions_box.append(self.btn_done)

        bar.append(actions_box)
        self.revealer.set_child(bar)

        # Aliases for convenience
        self.pin_btn = self.btn_pin
        self.exclude_btn = self.btn_exclude
        self.clear_btn = self.btn_clear
        self.done_btn = self.btn_done
        self.status_label = self.lbl_selection

    def set_visible(self, visible: bool) -> None:
        """Toggle banner visibility and child reveal state."""
        super().set_visible(visible)
        if hasattr(self, "revealer"):
            self.revealer.set_reveal_child(visible)

    def set_revealed(self, revealed: bool) -> None:
        """Reveal or hide the scoping banner."""
        self.revealer.set_reveal_child(revealed)

    def get_revealed(self) -> bool:
        """Check whether the scoping banner is currently revealed."""
        return self.revealer.get_reveal_child()

    def update_selection_count(self, count: int) -> None:
        """Update displayed selection count and button sensitivity."""
        if count > 0:
            self.lbl_selection.set_text(
                translate("ui.troubleshooting.scoping_banner.selected_count", count=count)
            )
            self.btn_pin.set_sensitive(True)
            self.btn_exclude.set_sensitive(True)
            self.btn_clear.set_sensitive(True)
        else:
            self.lbl_selection.set_text("")
            self.btn_pin.set_sensitive(False)
            self.btn_exclude.set_sensitive(False)
            self.btn_clear.set_sensitive(False)

    def _on_pin_clicked(self, *_: Any) -> None:
        if self.on_pin_selected:
            self.on_pin_selected()

    def _on_exclude_clicked(self, *_: Any) -> None:
        if self.on_exclude_selected:
            self.on_exclude_selected()

    def _on_clear_clicked(self, *_: Any) -> None:
        if self.on_clear_tags:
            self.on_clear_tags()

    def _on_done_clicked(self, *_: Any) -> None:
        if self.on_done:
            self.on_done()
