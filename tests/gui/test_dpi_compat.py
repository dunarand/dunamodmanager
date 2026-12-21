"""Default-DPI compatibility preserves SP layout and accessibility scaling."""

import gi
import pytest

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, Gdk, Gtk  # noqa: E402

from dunamodmanager.gui.dpi_compat import DpiCompatibility  # noqa: E402


@pytest.fixture
def settings():
    settings = Gtk.Settings.get_default()
    assert settings is not None
    dpi = settings.get_property("gtk-xft-dpi")
    try:
        yield settings
    finally:
        settings.set_property("gtk-xft-dpi", dpi)


@pytest.mark.parametrize("dpi", [-1, 0, 96 * 1024, 144 * 1024])
@pytest.mark.parametrize("broken", [False, True])
def test_repairs_only_broken_default_conversion(settings, monkeypatch, dpi, broken):
    # Exercise both toolkit behaviors regardless of the installed Libadwaita.
    def to_px(unit, value, current):
        resolution = current.get_property("gtk-xft-dpi")
        if resolution <= 0:
            return 0.0 if broken else float(value)
        return value * resolution / (96 * 1024)

    monkeypatch.setattr(Adw.LengthUnit, "to_px", to_px)
    settings.set_property("gtk-xft-dpi", dpi)
    compat = DpiCompatibility(settings)
    try:
        assert settings.get_property("gtk-xft-dpi") == (96 * 1024 if broken and dpi <= 0 else dpi)
        assert Adw.LengthUnit.SP.to_px(800, settings) == pytest.approx(
            1200 if dpi == 144 * 1024 else 800
        )
    finally:
        compat.close()


def test_later_dpi_changes_are_repaired_until_closed(settings, monkeypatch):
    def to_px(unit, value, current):
        return value * max(0, current.get_property("gtk-xft-dpi")) / (96 * 1024)

    monkeypatch.setattr(Adw.LengthUnit, "to_px", to_px)
    settings.set_property("gtk-xft-dpi", 144 * 1024)
    compat = DpiCompatibility(settings)
    try:
        for dpi in (-1, 144 * 1024, 0, 96 * 1024):
            settings.set_property("gtk-xft-dpi", dpi)
            assert settings.get_property("gtk-xft-dpi") == (dpi if dpi > 0 else 96 * 1024)
        compat.close()
        compat.close()
        settings.set_property("gtk-xft-dpi", -1)
        assert settings.get_property("gtk-xft-dpi") == -1
    finally:
        compat.close()


def test_startup_repairs_before_css_and_disconnects_after_startup_failure(tmp_path, monkeypatch):
    import subprocess
    import sys

    monkeypatch.setenv("HOME", str(tmp_path))
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
from unittest.mock import patch
from dunamodmanager.gui.app import DunaModManagerApp
from gi.repository import Adw, Gtk
Adw.init()
settings = Gtk.Settings.get_default()
original = settings.get_property("gtk-xft-dpi")
def broken_conversion(unit, value, current):
    return value * max(0, current.get_property("gtk-xft-dpi")) / (96 * 1024)
def css_failure():
    assert settings.get_property("gtk-xft-dpi") == 96 * 1024
    raise OSError("synthetic CSS failure")
try:
    settings.set_property("gtk-xft-dpi", -1)
    app = DunaModManagerApp()
    with patch.object(Adw.LengthUnit, "to_px", broken_conversion), patch(
        "dunamodmanager.gui.app.apply_app_css", css_failure
    ):
        app.register(None)
        assert app.run(["dmm"]) == 1
        assert not app.get_windows()
        settings.set_property("gtk-xft-dpi", -1)
        assert settings.get_property("gtk-xft-dpi") == -1
finally:
    settings.set_property("gtk-xft-dpi", original)
""",
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr


def test_desktop_scaling_changes_release_only_our_fallback(settings, monkeypatch):
    display = Gdk.Display.get_default()
    assert display is not None
    monkeypatch.setattr(
        Adw.LengthUnit,
        "to_px",
        lambda unit, value, current: (
            value * max(0, current.get_property("gtk-xft-dpi")) / (96 * 1024)
        ),
    )
    resets = []
    backend_dpi = -1

    def reset(current, name):
        # Model the backend value fetched by GTK after clearing an app override.
        resets.append(name)
        current.set_property(name, backend_dpi)

    monkeypatch.setattr(Gtk.Settings, "reset_property", reset)
    settings.set_property("gtk-xft-dpi", -1)
    compat = DpiCompatibility(settings)
    try:
        for backend_dpi in (-1, 0, 144 * 1024):
            display.emit("setting-changed", "gtk-xft-dpi")
            assert settings.get_property("gtk-xft-dpi") == (
                backend_dpi if backend_dpi > 0 else 96 * 1024
            )
        assert len(resets) == 3
        # Once scaling is valid, GTK owns subsequent desktop updates itself.
        display.emit("setting-changed", "gtk-xft-dpi")
        assert len(resets) == 3
        settings.set_property("gtk-xft-dpi", -1)
        compat.close()
        display.emit("setting-changed", "gtk-xft-dpi")
        assert len(resets) == 3
    finally:
        compat.close()


@pytest.mark.parametrize("dpi", [-1, 0, 96 * 1024, 144 * 1024])
def test_real_sp_breakpoint_transitions_preserve_text_scale(settings, dpi):
    settings.set_property("gtk-xft-dpi", dpi)
    compat = DpiCompatibility(settings)
    bin = Adw.BreakpointBin()
    breakpoint = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 400sp"))
    bin.add_breakpoint(breakpoint)
    bin.set_child(Gtk.Box())
    try:
        # At 500 logical pixels the large-text breakpoint should already apply.
        bin.allocate(500, 200, -1, None)
        assert (bin.get_current_breakpoint() == breakpoint) == (dpi == 144 * 1024)
        bin.allocate(300, 200, -1, None)
        assert bin.get_current_breakpoint() == breakpoint
        bin.allocate(700, 200, -1, None)
        assert bin.get_current_breakpoint() is None
    finally:
        bin.set_child(None)
        compat.close()


@pytest.mark.parametrize("kind", ["clamp", "status", "preferences"])
def test_default_dpi_restores_stock_and_explicit_clamp_content(settings, kind):
    from tests.async_helpers import wait_until

    settings.set_property("gtk-xft-dpi", -1)
    compat = DpiCompatibility(settings)
    text = "Synthetic content should use the available width for readable text"
    if kind == "clamp":
        label = Gtk.Label(label=text, wrap=True)
        content = Adw.Clamp(child=label, maximum_size=800)
    elif kind == "status":
        content = Adw.StatusPage(title=text)
        from tests.async_helpers import find_widgets

        label = next(
            label for label in find_widgets(content, Gtk.Label) if label.get_text() == text
        )
    else:
        content = Adw.PreferencesPage()
        group = Adw.PreferencesGroup()
        row = Adw.ActionRow(title=text)
        group.add(row)
        content.add(group)
        from tests.async_helpers import find_widgets

        label = next(label for label in find_widgets(row, Gtk.Label) if label.get_text() == text)
    window = Adw.Window(default_width=800, default_height=500, content=content)
    try:
        Gtk.Widget.set_visible(window, True)
        wait_until(lambda: label.get_width() > 0)
        # A readable content region, rather than the child's tiny minimum width.
        assert label.get_width() > window.get_width() / 2
        assert label.get_layout().get_line_count() <= 2
    finally:
        window.destroy()
        compat.close()
