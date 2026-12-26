"""Visual progress and breadcrumb indicator for troubleshooting steps."""

from __future__ import annotations

from typing import Any

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk

from dunamodmanager.core.i18n import translate
from dunamodmanager.gui import symbolic_icons as icons


class StepProgressBar(Gtk.Box):
    """Breadcrumb bar indicating current phase in the Troubleshooting Assistant."""

    STAGES = [
        ("0", "ui.troubleshooting.stages.checks"),
        ("1", "ui.troubleshooting.stages.symptom"),
        ("2", "ui.troubleshooting.stages.bisection"),
        ("3", "ui.troubleshooting.stages.resolution"),
    ]

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, **kwargs)
        self.set_halign(Gtk.Align.CENTER)
        self.set_margin_top(6)
        self.set_margin_bottom(12)

        self._labels: list[Gtk.Label] = []
        self._arrows: list[Gtk.Image] = []

        for idx in range(len(self.STAGES)):
            lbl = Gtk.Label()
            lbl.add_css_class("caption")
            self._labels.append(lbl)
            self.append(lbl)
            if idx < len(self.STAGES) - 1:
                arrow = icons.create_symbolic_icon(icons.CHEVRON_RIGHT, ("dim-label",))
                self._arrows.append(arrow)
                self.append(arrow)
        self.refresh_language()
        self.set_active_stage(0)

    def refresh_language(self) -> None:
        stage_items = [
            ("0", translate("ui.troubleshooting.stages.checks")),
            ("1", translate("ui.troubleshooting.stages.symptom")),
            ("2", translate("ui.troubleshooting.stages.bisection")),
            ("3", translate("ui.troubleshooting.stages.resolution")),
        ]
        for idx, (num, label_text) in enumerate(stage_items):
            self._labels[idx].set_label(f"{num}: {label_text}")

    def set_active_stage(self, stage_idx: int) -> None:
        """Update active phase highlighting."""
        for idx, lbl in enumerate(self._labels):
            lbl.remove_css_class("accent")
            lbl.remove_css_class("heading")
            lbl.remove_css_class("dim-label")
            if idx == stage_idx:
                lbl.add_css_class("accent")
                lbl.add_css_class("heading")
            elif idx < stage_idx:
                lbl.add_css_class("caption")
            else:
                lbl.add_css_class("dim-label")
