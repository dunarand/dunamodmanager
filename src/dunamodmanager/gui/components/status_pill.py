"""Reusable Status Pill / Badge widget for GTK 4 and libadwaita."""

from typing import Any

import gi

from dunamodmanager.core.models.enums import ModStatus

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk

from dunamodmanager.core.i18n import translate as t
from dunamodmanager.gui.utils.mod_display import mod_status_label


class StatusPill(Gtk.Box):
    """
    A compact, stylish status pill badge for mods, dependencies, and files.

    Supports states: Enabled, Staged, Missing, Outdated, Disabled, Orphaned,
    Optional, Ignored, Active, External.
    """

    _KNOWN_STATUS_CLASSES = {
        "enabled": "status-pill-enabled",
        "active": "status-pill-enabled",
        "staged": "status-pill-disabled",
        "missing": "status-pill-missing",
        "broken": "status-pill-missing",
        "error": "status-pill-missing",
        "outdated": "status-pill-outdated",
        "warning": "status-pill-warning",
        "update": "status-pill-outdated",
        "disabled": "status-pill-disabled",
        "downloaded": "status-pill-downloaded",
        "installed": "status-pill-disabled",
        "installed_disabled": "status-pill-disabled",
        "orphaned": "status-pill-orphaned",
        "optional": "status-pill-optional",
        "missing_optional": "status-pill-optional",
        "ignored": "status-pill-ignored",
        "external": "status-pill-optional",
    }

    def __init__(
        self,
        status: str | ModStatus = ModStatus.ENABLED,
        count: int | None = None,
        custom_label: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=4, **kwargs)
        self.add_css_class("status-pill")
        self.set_valign(Gtk.Align.CENTER)

        self._status: str = status.value if isinstance(status, ModStatus) else str(status)
        self._count: int | None = count
        self._current_class: str = ""

        self.label = Gtk.Label()
        self.label.set_valign(Gtk.Align.CENTER)
        self.append(self.label)

        self.set_status(status, count=count, custom_label=custom_label)

    def set_status(
        self,
        status: str | ModStatus,
        count: int | None = None,
        custom_label: str | None = None,
    ) -> None:
        """Update the displayed status, styling, and optional count."""
        raw_status = status.value if isinstance(status, ModStatus) else str(status)
        self._status = raw_status
        self._count = count

        norm = raw_status.strip().lower().replace(" ", "_").replace("-", "_")
        target_css = self._KNOWN_STATUS_CLASSES.get(norm, "status-pill-disabled")

        if self._current_class and self._current_class != target_css:
            self.remove_css_class(self._current_class)

        self.add_css_class(target_css)
        self._current_class = target_css

        translated_status = mod_status_label(raw_status)
        display_text = custom_label if custom_label is not None else translated_status
        if count is not None and count > 0:
            display_text = f"{display_text} ({count})"

        self.label.set_text(display_text)
        self.set_tooltip_text(t("ui.common.status_tooltip", status=translated_status))

    def get_status(self) -> str:
        """Return current status string."""
        return self._status
