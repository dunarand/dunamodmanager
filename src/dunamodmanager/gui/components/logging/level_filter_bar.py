"""Re-usable log severity level filter bar with toggle pills and live counters."""

from collections.abc import Callable, Mapping
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models.game_logs import LogLevel
from dunamodmanager.gui.symbolic_icons import (
    CRITICAL,
    DEBUG,
    ERROR,
    INFORMATION,
    WARNING,
    create_symbolic_icon,
)

# Visual configuration per log level
_LEVEL_CONFIG: dict[LogLevel, dict[str, Any]] = {
    LogLevel.CRITICAL: {
        "icon": CRITICAL,
        "css_class": "pill-critical",
    },
    LogLevel.ERROR: {
        "icon": ERROR,
        "css_class": "pill-error",
    },
    LogLevel.WARNING: {
        "icon": WARNING,
        "css_class": "pill-warning",
    },
    LogLevel.INFO: {
        "icon": INFORMATION,
        "css_class": "pill-info",
    },
    LogLevel.DEBUG: {
        "icon": DEBUG,
        "css_class": "pill-debug",
    },
}


def _get_level_title(level: LogLevel) -> str:
    level_titles = {
        LogLevel.CRITICAL: translate("ui.common.logging_bar.levels.critical"),
        LogLevel.ERROR: translate("ui.common.logging_bar.levels.error"),
        LogLevel.WARNING: translate("ui.common.logging_bar.levels.warning"),
        LogLevel.INFO: translate("ui.common.logging_bar.levels.info"),
        LogLevel.DEBUG: translate("ui.common.logging_bar.levels.debug"),
    }
    return level_titles[level]


class LogLevelFilterBar(Gtk.Box):
    """Horizontal filter bar containing toggle pill buttons with real-time numeric badges."""

    def __init__(
        self,
        default_levels: set[LogLevel] | None = None,
        on_filter_changed: Callable[[set[LogLevel]], None] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, **kwargs)
        self.add_css_class("level-filter-bar")

        self.on_filter_changed_cb = on_filter_changed
        self._buttons: dict[LogLevel, Gtk.ToggleButton] = {}
        self._count_labels: dict[LogLevel, Gtk.Label] = {}

        initial_active = (
            default_levels
            if default_levels is not None
            else {LogLevel.CRITICAL, LogLevel.ERROR, LogLevel.WARNING}
        )

        for level, cfg in _LEVEL_CONFIG.items():
            btn = Gtk.ToggleButton()
            btn.add_css_class("flat")
            btn.add_css_class("pill-filter-btn")
            btn.add_css_class(cfg["css_class"])

            # Internal container: Icon + Label + Badge
            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            icon = create_symbolic_icon(cfg["icon"])
            box.append(icon)

            label = Gtk.Label(label=_get_level_title(level))
            box.append(label)

            badge = Gtk.Label(label="0")
            badge.add_css_class("pill-count-badge")
            badge.set_visible(False)
            box.append(badge)

            btn.set_child(box)
            is_active = level in initial_active
            btn.set_active(is_active)
            self._update_button_visuals(btn)
            btn.connect("toggled", self._on_button_toggled)

            self._buttons[level] = btn
            self._count_labels[level] = badge
            self.append(btn)

    def _update_button_visuals(self, btn: Gtk.ToggleButton) -> None:
        """Updates active/inactive visual classes based on toggle state."""
        if btn.get_active():
            btn.add_css_class("filter-pill-active")
            btn.remove_css_class("filter-pill-inactive")
        else:
            btn.add_css_class("filter-pill-inactive")
            btn.remove_css_class("filter-pill-active")

    def _on_button_toggled(self, btn: Gtk.ToggleButton) -> None:
        """Invoked when any level toggle button state changes."""
        self._update_button_visuals(btn)
        if self.on_filter_changed_cb:
            self.on_filter_changed_cb(self.get_active_levels())

    def get_active_levels(self) -> set[LogLevel]:
        """Returns the set of currently enabled log levels."""
        return {level for level, btn in self._buttons.items() if btn.get_active()}

    def set_counts(self, counts: Mapping[Any, int]) -> None:
        """Updates numeric counter badges next to each level pill."""
        for level, label in self._count_labels.items():
            # Support both enum and string keys
            count = counts.get(level, counts.get(level.value, 0))
            if count > 0:
                label.set_text(str(count))
                label.set_visible(True)
            else:
                label.set_text("0")
                label.set_visible(False)
