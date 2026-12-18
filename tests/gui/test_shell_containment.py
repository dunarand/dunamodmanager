"""Real-window navigation remains usable with tall setup content."""

from unittest.mock import MagicMock

import gi
import pytest

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk  # noqa: E402

from dunamodmanager.gui.main_window import MainWindow, ModItem  # noqa: E402
from tests.async_helpers import find_widgets, run_in_background_sync, wait_until  # noqa: E402


@pytest.fixture(autouse=True, params=[96 * 1024, 144 * 1024])
def text_scale(request):
    settings = Gtk.Settings.get_default()
    original = settings.get_property("gtk-xft-dpi")
    settings.set_property("gtk-xft-dpi", request.param)
    try:
        yield
    finally:
        settings.set_property("gtk-xft-dpi", original)


@pytest.mark.parametrize("setup_visible", [False, True])
@pytest.mark.parametrize("page", ["empty", "list"])
def test_short_window_keeps_logs_reachable(monkeypatch, page, setup_visible):
    manager = MagicMock()
    manager.get_known_games.return_value = []
    manager.get_local_mods.return_value = []
    monkeypatch.setattr("dunamodmanager.gui.main_window.ModManager", lambda: manager)
    monkeypatch.setattr("dunamodmanager.gui.main_window.run_in_background", run_in_background_sync)
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.mod_sync.run_in_background", run_in_background_sync
    )
    win = MainWindow()
    try:
        win._collapse_right_pane()
        if page == "list":
            for index in range(80):
                win.list_store.append(
                    ModItem(mod_uid=f"synthetic-{index}", title=f"Synthetic mod {index}")
                )
            assert win.list_store.get_n_items() == 80
        card = (
            win.empty_framework_onboarding_card
            if page == "empty"
            else win.framework_onboarding_card
        )
        # Model a setup failure with long diagnostic content, independent of I/O.
        card.append(Gtk.Label(label="Synthetic setup failure\n" * 100))
        card.set_visible(setup_visible)
        win.stack.set_visible_child_name(page)
        win.set_default_size(800, 480)
        for index in range(20):
            win.library_pane.nav_list.prepend(
                Gtk.ListBoxRow(child=Gtk.Label(label=f"Synthetic game {index}"))
            )
        win.troubleshoot_banner.show_session("Synthetic setup failure")
        win.begin_busy()
        win.start_batch_progress("Synthetic operation", total=3)
        Gtk.Widget.set_visible(win, True)
        scroll = win.library_pane.nav_scroll
        adjustment = scroll.get_vadjustment()
        wait_until(lambda: win.get_mapped() and adjustment.get_upper() > adjustment.get_page_size())
        adjustment.set_value(adjustment.get_upper() - adjustment.get_page_size())
        row = win.library_pane.management_section.logs_row

        def logs_in_view():
            adjustment.set_value(adjustment.get_upper() - adjustment.get_page_size())
            ok, bounds = row.compute_bounds(scroll)
            return ok and 0 <= bounds.get_y() < scroll.get_height()

        wait_until(logs_in_view)
        ok, bounds = row.compute_bounds(scroll)
        assert ok and bounds.get_y() >= 0
        assert bounds.get_y() < scroll.get_height()
        assert win.stack.get_visible_child_name() == page
        if page == "list":
            table_adjustment = win.col_scroll.get_vadjustment()
            wait_until(lambda: table_adjustment.get_upper() > table_adjustment.get_page_size())
            table_adjustment.set_value(
                table_adjustment.get_upper() - table_adjustment.get_page_size()
            )
            assert table_adjustment.get_value() > 0
            assert win.list_store.get_n_items() == 80
        controls = [
            control for control in find_widgets(win, Gtk.WindowControls) if control.get_mapped()
        ]
        assert controls
        assert any(
            control.compute_bounds(win)[1].get_x() + control.get_width() <= win.get_width()
            for control in controls
        )
        win.library_pane.nav_list.select_row(row)
        win.library_pane.nav_list.emit("row-activated", row)
        assert win.stack.get_visible_child_name() == "logs"
        assert win.main_paned.get_height() <= win.get_height()
    finally:
        win.destroy()


def test_compact_preview_returns_to_library_and_preserves_width(monkeypatch):
    manager = MagicMock()
    manager.get_known_games.return_value = []
    manager.get_local_mods.return_value = []
    monkeypatch.setattr("dunamodmanager.gui.main_window.ModManager", lambda: manager)
    monkeypatch.setattr("dunamodmanager.gui.main_window.run_in_background", run_in_background_sync)
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.mod_sync.run_in_background", run_in_background_sync
    )
    win = MainWindow()
    try:
        win.stack.set_visible_child_name("list")
        win.set_default_size(800, 480)
        Gtk.Widget.set_visible(win, True)
        wait_until(lambda: win.get_mapped() and win._compact_details)
        saved = win._saved_preview_width
        win._show_details_pane()
        assert not win.details_paned.get_start_child().get_visible()
        win._show_filters_pane()
        assert win.right_stack.get_visible_child_name() == "filters"
        close_button = next(
            button
            for button in find_widgets(win.right_header, Gtk.Button)
            if button.get_tooltip_text() == win.sidebar_toggle_btn.get_tooltip_text()
        )
        close_button.emit("clicked")
        assert win.details_paned.get_start_child().get_visible()
        Gtk.Settings.get_default().set_property("gtk-xft-dpi", 96 * 1024)
        win.set_default_size(1800, 800)
        wait_until(lambda: not win._compact_details)
        win._show_details_pane()
        assert win.details_paned.get_start_child().get_visible()
        assert win._saved_preview_width == saved
    finally:
        win.destroy()
