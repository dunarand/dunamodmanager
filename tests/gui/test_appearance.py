from unittest.mock import MagicMock

import gi
import pytest

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, Gdk, Gtk  # noqa: E402

from dunamodmanager.core.analytics.models import RGBA  # noqa: E402
from dunamodmanager.core.appearance import (  # noqa: E402
    ARTWORK_THEME,
    SYSTEM_THEME,
    InterfacePalette,
    _contrast,
    builtin_palette,
)
from dunamodmanager.core.config import config  # noqa: E402
from dunamodmanager.core.events import GameCoverArtUpdated, GameSelected, event_bus  # noqa: E402
from dunamodmanager.core.i18n import translate  # noqa: E402
from dunamodmanager.gui import appearance  # noqa: E402
from dunamodmanager.gui.appearance import AppearanceController  # noqa: E402
from dunamodmanager.gui.preferences import PreferencesWindow  # noqa: E402
from dunamodmanager.gui.styles import apply_app_css  # noqa: E402
from tests.async_helpers import wait_until  # noqa: E402
from tests.preferences_helpers import select_preferences_tab  # noqa: E402


def _foreground(widget: Gtk.Widget) -> str:
    value = widget.get_color()
    return RGBA(value.red, value.green, value.blue).to_hex()


def test_theme_picker_and_editor_apply_preview_cancel_and_save() -> None:
    apply_app_css()
    controller = AppearanceController(config)
    window = PreferencesWindow(manager=MagicMock(), appearance=controller)
    sample = Adw.Window()
    label = Gtk.Label(label="Sample")
    badge = Gtk.Label(label="Sample badge", css_classes=["requirement-badge", "badge-accent"])
    content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    content.append(label)
    content.append(badge)
    sample.set_content(content)
    sample.realize()
    system_color = _foreground(label)
    system_accent = badge.get_color().to_string()
    try:
        select_preferences_tab(window, "appearance")
        page = window._appearance_controls
        assert page is not None
        picker = page.picker
        model = picker.get_model()
        index = next(i for i in range(model.get_n_items()) if model.get_string(i) == "Nord")
        picker.set_selected(index)
        wait_until(lambda: controller.selected_id == "builtin:Nord")
        assert _foreground(label) == builtin_palette("Nord").text
        assert _foreground(badge) == builtin_palette("Nord").accent_foreground
        assert Adw.StyleManager.get_default().get_dark()

        page._new_row.emit("activated")
        editor = page._editor
        assert editor is not None
        text_control = editor._color_controls["text"]
        red = Gdk.RGBA()
        assert red.parse("#000000")
        text_control.set_rgba(red)
        if not hasattr(Gtk, "ColorDialogButton"):
            text_control.emit("color-set")
        assert not editor._save.get_sensitive()
        assert _foreground(label) == builtin_palette("Nord").text

        assert red.parse("#f0baba")
        text_control.set_rgba(red)
        if not hasattr(Gtk, "ColorDialogButton"):
            text_control.emit("color-set")
        assert _foreground(label) == "#f0baba"
        editor._cancel.emit("clicked")
        assert _foreground(label) == builtin_palette("Nord").text
        assert config.custom_themes == {}

        page._new_row.emit("activated")
        editor = page._editor
        assert editor is not None
        editor._name.set_text("My <Theme>")
        editor._save.emit("clicked")
        wait_until(lambda: page._editor is None)
        assert controller.selected_id.startswith("custom:")
        assert controller.custom_themes[controller.selected_id][0] == "My <Theme>"

        picker.set_selected(0)
        wait_until(lambda: controller.selected_id == SYSTEM_THEME)
        assert _foreground(label) == system_color
        assert badge.get_color().to_string() == system_accent
    finally:
        window.destroy()
        sample.destroy()
        controller.close()


def test_failed_editor_save_keeps_preview_and_can_retry(monkeypatch) -> None:
    config.appearance_theme = "builtin:Nord"

    def refuse_write(*_args):
        raise PermissionError("test settings are read only")

    controller = AppearanceController(config)
    preferences = PreferencesWindow(manager=MagicMock(), appearance=controller)
    sample = Adw.Window()
    label = Gtk.Label(label="Sample")
    sample.set_content(label)
    sample.realize()
    try:
        select_preferences_tab(preferences, "appearance")
        page = preferences._appearance_controls
        assert page is not None
        page._new_row.emit("activated")
        editor = page._editor
        assert editor is not None
        editor._name.set_text("Recoverable Theme")
        text_control = editor._color_controls["text"]
        text = Gdk.RGBA()
        assert text.parse("#f0baba")
        text_control.set_rgba(text)
        if not hasattr(Gtk, "ColorDialogButton"):
            text_control.emit("color-set")
        assert _foreground(label) == "#f0baba"

        with monkeypatch.context() as patch:
            patch.setattr(config, "save_appearance", refuse_write)
            editor._save.emit("clicked")
            wait_until(lambda: editor._feedback.get_visible())
            assert editor._feedback.get_label() == translate("ui.preferences.appearance.save_error")
            assert editor._save.get_sensitive()
            assert page._editor is editor
            assert controller.selected_id == "builtin:Nord"
            assert config.custom_themes == {}
            assert _foreground(label) == "#f0baba"

        editor._save.emit("clicked")
        wait_until(lambda: page._editor is None)
        assert controller.custom_themes[controller.selected_id][0] == "Recoverable Theme"
        assert _foreground(label) == "#f0baba"
    finally:
        preferences.destroy()
        sample.destroy()
        controller.close()


def test_artwork_switch_ignores_stale_results_and_recovers_on_cover_update(monkeypatch) -> None:
    config.appearance_theme = ARTWORK_THEME
    config.active_game_id = "test_first"
    requests = []
    monkeypatch.setattr(
        appearance,
        "run_in_background",
        lambda task, success, error: requests.append((success, error)),
    )
    monkeypatch.setattr(appearance, "get_game_domain", lambda game: f"{game}_domain")
    controller = AppearanceController(config)
    updates = []
    unsubscribe = event_bus.subscribe(GameCoverArtUpdated, updates.append, dispatch_to_ui=True)
    try:
        assert controller.artwork_loading
        controller.set_game("test_second")
        assert len(requests) == 2
        event_bus.publish(GameCoverArtUpdated(domain_name="test_first_domain"))
        wait_until(lambda: bool(updates))
        assert len(requests) == 2
        requests[0][0]("#112233")
        assert not controller.artwork_available
        requests[1][1](OSError("cover unavailable"))
        assert not controller.artwork_loading
        assert not controller.artwork_available

        event_bus.publish(GameCoverArtUpdated(domain_name="test_second_domain"))
        wait_until(lambda: len(requests) == 3)
        requests[2][0]("#654321")
        assert controller.artwork_available
        assert controller.editor_base().accent == "#654321"
        assert controller.editor_base().dark == Adw.StyleManager.get_default().get_dark()

        event_bus.publish(GameCoverArtUpdated(domain_name="test_second_domain"))
        wait_until(lambda: len(requests) == 4)
        assert controller.editor_base().accent == "#654321"
        controller.set_game("")
        assert not controller.artwork_available
        assert not controller.artwork_loading
        requests[3][0]("#123456")
        assert not controller.artwork_available
    finally:
        controller.close()
        unsubscribe()


def test_artwork_palette_can_be_kept_as_a_custom_theme(monkeypatch) -> None:
    config.appearance_theme = ARTWORK_THEME
    config.active_game_id = "test_game"
    monkeypatch.setattr(appearance, "_load_artwork_accent", lambda game_id: "#8b3155")
    controller = AppearanceController(config)
    window = PreferencesWindow(manager=MagicMock(), appearance=controller)
    try:
        select_preferences_tab(window, "appearance")
        page = window._appearance_controls
        assert page is not None
        wait_until(lambda: controller.artwork_available)
        page._new_row.emit("activated")
        editor = page._editor
        assert editor is not None
        editor._save.emit("clicked")
        wait_until(lambda: page._editor is None)
        assert controller.selected_id.startswith("custom:")

        controller.set_game("test_other")
        assert controller.editor_base().accent == "#8b3155"
    finally:
        window.destroy()
        controller.close()


def test_high_contrast_restores_system_and_suspends_live_preview(monkeypatch) -> None:
    style = Adw.StyleManager.get_default()
    high_contrast = False
    monkeypatch.setattr(style, "get_high_contrast", lambda: high_contrast)
    config.appearance_theme = "builtin:Nord"
    window = Adw.Window()
    label = Gtk.Label(label="Sample")
    window.set_content(label)
    window.realize()
    system_text = _foreground(label)
    controller = AppearanceController(config)
    preferences = PreferencesWindow(manager=MagicMock(), appearance=controller)
    try:
        select_preferences_tab(preferences, "appearance")
        page = preferences._appearance_controls
        assert page is not None
        assert _foreground(label) == builtin_palette("Nord").text
        page._new_row.emit("activated")
        assert page._editor is not None

        high_contrast = True
        style.notify("high-contrast")
        assert style.get_color_scheme() == Adw.ColorScheme.DEFAULT
        assert _foreground(label) == system_text
        assert not page.swatches.get_visible()
        assert page.preview_row.get_subtitle() == translate(
            "ui.preferences.appearance.high_contrast"
        )

        high_contrast = False
        style.notify("high-contrast")
        assert _foreground(label) == builtin_palette("Nord").text
        assert page.swatches.get_visible()
    finally:
        preferences.destroy()
        controller.close()
        window.destroy()


def test_semantic_labels_stay_readable_on_custom_surfaces() -> None:
    palette = InterfacePalette(True, "#fefefe", "#f9f9f9", "#ffffff", "#000000", "#ffffff")
    config.appearance_theme = "custom:light-surfaces"
    config.custom_themes = {config.appearance_theme: palette.to_config("Light surfaces")}
    controller = AppearanceController(config)
    window = Adw.Window()
    box = Gtk.Box()
    labels = [Gtk.Label(label=role, css_classes=[role]) for role in ("error", "warning", "success")]
    for label in labels:
        box.append(label)
    window.set_content(box)
    try:
        window.realize()
        foregrounds = [_foreground(label) for label in labels]
        assert len(set(foregrounds)) == 3
        assert all(_contrast(foreground, palette.window) >= 4.5 for foreground in foregrounds)
    finally:
        window.destroy()
        controller.close()


@pytest.mark.parametrize("theme_id", ["unknown", "custom:invalid"])
def test_unavailable_theme_uses_system_without_rewriting_config(theme_id) -> None:
    config.appearance_theme = theme_id
    config.custom_themes = {"custom:invalid": {"accent": "#invalid"}}
    controller = AppearanceController(config)
    try:
        assert controller.selected_id == SYSTEM_THEME
        assert config.appearance_theme == theme_id
    finally:
        controller.close()


def test_game_selected_event_updates_artwork_theme_and_unsubscribes_on_close(monkeypatch) -> None:
    from gi.repository import GLib

    config.appearance_theme = ARTWORK_THEME
    config.active_game_id = "test_initial"
    requests = []
    monkeypatch.setattr(
        appearance,
        "run_in_background",
        lambda task, success, error: requests.append((task, success, error)),
    )
    controller = AppearanceController(config)
    try:
        assert len(requests) == 1
        requests[0][1]("#112233")
        assert controller.editor_base().accent == "#112233"

        event_bus.publish(GameSelected(game_id="test_newly_added"))
        assert len(requests) == 2
        requests[1][1]("#aa5522")
        assert controller.editor_base().accent == "#aa5522"

        # Clearing the game synchronously after GameSelected must not revert to the old game.
        event_bus.publish(GameSelected(game_id="test_transient"))
        controller.set_game("")
        ctx = GLib.MainContext.default()
        while ctx.pending():
            ctx.iteration(False)
        assert not controller.artwork_available
        assert not controller.artwork_loading
    finally:
        controller.close()

    count_before_close_event = len(requests)
    event_bus.publish(GameSelected(game_id="test_after_close"))
    ctx = GLib.MainContext.default()
    while ctx.pending():
        ctx.iteration(False)
    assert len(requests) == count_before_close_event


def test_artwork_game_switch_keeps_current_theme_until_loaded_and_caches(monkeypatch) -> None:
    apply_app_css()
    config.appearance_theme = ARTWORK_THEME
    config.active_game_id = "test_first"
    requests = []
    monkeypatch.setattr(
        appearance,
        "run_in_background",
        lambda task, success, error: requests.append((success, error)),
    )
    monkeypatch.setattr(appearance, "get_game_domain", lambda game: f"{game}_domain")
    sample = Adw.Window()
    badge = Gtk.Label(label="Accent", css_classes=["requirement-badge", "badge-accent"])
    sample.set_content(badge)
    sample.realize()
    system_accent = badge.get_color().to_string()
    controller = AppearanceController(config)
    try:
        assert len(requests) == 1
        requests[0][0]("#114488")
        assert controller.artwork_available
        first_accent = controller.editor_base().accent
        assert first_accent == "#114488"
        first_badge_color = badge.get_color().to_string()
        assert first_badge_color != system_accent

        # Switching to another game keeps the current artwork theme until extraction finishes.
        controller.set_game("test_second")
        assert len(requests) == 2
        assert controller.artwork_loading
        assert controller.artwork_available
        assert controller.editor_base().accent == "#114488"
        assert badge.get_color().to_string() == first_badge_color

        requests[1][0]("#884411")
        assert not controller.artwork_loading
        assert controller.editor_base().accent == "#884411"

        # Switching back to the first game hits the cache without spawning a worker.
        controller.set_game("test_first")
        assert len(requests) == 2
        assert not controller.artwork_loading
        assert controller.editor_base().accent == "#114488"

        # Cover art updates for an inactive game invalidate its cached accent.
        event_bus.publish(GameCoverArtUpdated(domain_name="test_second_domain"))
        wait_until(lambda: "test_second" not in controller._artwork_cache)
        controller.set_game("test_second")
        assert len(requests) == 3
        requests[2][0]("#226633")
        assert controller.editor_base().accent == "#226633"

        # Switching to a game without artwork falls back to system after extraction resolves.
        controller.set_game("test_missing")
        assert len(requests) == 4
        assert controller.editor_base().accent == "#226633"
        requests[3][0](None)
        assert not controller.artwork_loading
        assert not controller.artwork_available
        assert badge.get_color().to_string() == system_accent
    finally:
        sample.destroy()
        controller.close()
