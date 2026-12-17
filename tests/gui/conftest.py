"""Session-scoped GUI test warmup so cold GTK/CSS/fontconfig init does not skew test budgets."""

import pytest


@pytest.fixture(scope="session", autouse=True)
def _warmup_gtk_display() -> None:
    """Initialize Adwaita, application CSS, fontconfig, and the first mapped window once."""
    import gi

    gi.require_version("Adw", "1")
    gi.require_version("Gtk", "4.0")
    from gi.repository import Adw, Gtk

    from dunamodmanager.gui.styles import apply_app_css
    from tests.async_helpers import wait_until

    apply_app_css()
    settings = Gtk.Settings.get_default()
    if settings is not None:
        settings.set_property("gtk-enable-animations", False)
    window = Adw.Window(default_width=200, default_height=120)
    label = Gtk.Label(label="warmup")
    window.set_content(label)
    Gtk.Widget.set_visible(window, True)
    try:
        wait_until(lambda: window.get_mapped() and label.get_width() > 0, timeout=15.0)
    finally:
        window.destroy()
