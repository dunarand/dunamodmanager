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


@pytest.fixture
def sync_background(monkeypatch: pytest.MonkeyPatch):
    """Patch one or more module/object run_in_background targets to execute inline."""
    from tests.async_helpers import run_in_background_sync

    def _install(*targets: object) -> object:
        for target in targets:
            if isinstance(target, str):
                monkeypatch.setattr(target, run_in_background_sync)
            else:
                monkeypatch.setattr(target, "run_in_background", run_in_background_sync)
        return run_in_background_sync

    return _install


@pytest.fixture
def queued_background(monkeypatch: pytest.MonkeyPatch):
    """Patch one or more run_in_background targets with a deterministic FIFO queue."""
    from tests.async_helpers import BackgroundTaskQueue

    def _install(*targets: object, predicate=None) -> BackgroundTaskQueue:
        queue = BackgroundTaskQueue(predicate=predicate)
        for target in targets:
            if isinstance(target, str):
                monkeypatch.setattr(target, queue)
            else:
                monkeypatch.setattr(target, "run_in_background", queue)
        return queue

    return _install
