"""Drive the rendered severity buttons in log filter tests."""

from gi.repository import Gtk

from dunamodmanager.core.models.game_logs import LogLevel
from dunamodmanager.gui.components.logging.level_filter_bar import LogLevelFilterBar
from tests.async_helpers import find_widgets


def level_button(bar: LogLevelFilterBar, level: LogLevel) -> Gtk.ToggleButton:
    [button] = [
        button
        for button in find_widgets(bar, Gtk.ToggleButton)
        if button.has_css_class(f"pill-{level.value.lower()}")
    ]
    return button


def select_log_levels(bar: LogLevelFilterBar, levels: set[LogLevel]) -> None:
    for level in LogLevel:
        level_button(bar, level).set_active(level in levels)
