"""Interactions shared by tests that open the Preferences window."""

from gi.repository import Adw, Gtk

from dunamodmanager.core.i18n import translate
from tests.async_helpers import find_widgets


def select_preferences_tab(window: Gtk.Window, tab: str) -> None:
    """Activate the Preferences tab with the corresponding translated label."""
    title = translate(f"ui.preferences.tabs.{tab}")
    (switcher,) = find_widgets(window, Adw.ViewSwitcher)
    (button,) = (
        candidate
        for candidate in find_widgets(switcher, Gtk.ToggleButton)
        if any(label.get_text() == title for label in find_widgets(candidate, Gtk.Label))
    )
    button.emit("clicked")
    assert button.get_active()
