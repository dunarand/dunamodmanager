"""Reusable Metric Card widget for statistics, graphs, and analyzers in GTK 4 / libadwaita."""

from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk

from dunamodmanager.gui import symbolic_icons as icons


class MetricCard(Gtk.Box):
    """
    A compact metric widget displaying a prominent value, label, and optional icon.
    """

    def __init__(
        self,
        title: str,
        value: str | float = 0,
        subtitle: str | None = None,
        icon_name: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4, **kwargs)
        self.add_css_class("metric-card")
        self.add_css_class("card")

        header_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        if icon_name:
            self.icon = icons.create_symbolic_icon(icon_name, ["metric-card-icon"])
            header_box.append(self.icon)

        self.title_label = Gtk.Label(label=title)
        self.title_label.add_css_class("metric-card-title")
        self.title_label.add_css_class("dim-label")
        self.title_label.set_xalign(0.0)
        self.title_label.set_hexpand(True)
        header_box.append(self.title_label)
        self.append(header_box)

        self.value_label = Gtk.Label(label=str(value))
        self.value_label.add_css_class("metric-card-value")
        self.value_label.add_css_class("title-2")
        self.value_label.set_xalign(0.0)
        self.append(self.value_label)

        self.subtitle_label = Gtk.Label()
        self.subtitle_label.add_css_class("caption")
        self.subtitle_label.add_css_class("dim-label")
        self.subtitle_label.set_xalign(0.0)
        self.subtitle_label.set_visible(bool(subtitle))
        if subtitle:
            self.subtitle_label.set_text(subtitle)
        self.append(self.subtitle_label)

    def set_value(self, value: str | float) -> None:
        """Update displayed numerical or text metric value."""
        self.value_label.set_text(str(value))

    def set_title(self, title: str) -> None:
        """Update metric title."""
        self.title_label.set_text(title)

    def set_subtitle(self, subtitle: str | None) -> None:
        """Update or toggle the secondary description caption."""
        if subtitle:
            self.subtitle_label.set_text(subtitle)
            self.subtitle_label.set_visible(True)
        else:
            self.subtitle_label.set_visible(False)
