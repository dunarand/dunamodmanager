"""Real-window navigation remains usable with tall setup content."""

from unittest.mock import MagicMock

import gi
import pytest

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk  # noqa: E402

from dunamodmanager.gui.main_window import MainWindow, ModItem  # noqa: E402
from tests.async_helpers import find_widgets, run_in_background_sync, wait_until  # noqa: E402


@pytest.fixture(params=[96 * 1024, 144 * 1024])
def text_scale(request):
    settings = Gtk.Settings.get_default()
    original = settings.get_property("gtk-xft-dpi")
    settings.set_property("gtk-xft-dpi", request.param)
    try:
        yield
    finally:
        settings.set_property("gtk-xft-dpi", original)


@pytest.mark.usefixtures("text_scale")
@pytest.mark.parametrize("setup_visible", [False, True])
@pytest.mark.parametrize("page", ["empty", "list"])
def test_short_window_keeps_logs_reachable(monkeypatch, page, setup_visible):
    manager = MagicMock()
    manager.nexus_fetch_queue = None
    manager.get_known_games.return_value = []
    manager.get_local_mods.return_value = []
    monkeypatch.setattr(
        "dunamodmanager.gui.main_window.ModManager",
        lambda *, defer_nexus_download_info=False: manager,
    )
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
    manager.nexus_fetch_queue = None
    manager.get_known_games.return_value = []
    manager.get_local_mods.return_value = []
    monkeypatch.setattr(
        "dunamodmanager.gui.main_window.ModManager",
        lambda *, defer_nexus_download_info=False: manager,
    )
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


def test_right_pane_header_fits_within_window_without_duplicate_collapse(monkeypatch):
    manager = MagicMock()
    manager.nexus_fetch_queue = None
    manager.get_known_games.return_value = []
    manager.get_local_mods.return_value = []
    monkeypatch.setattr(
        "dunamodmanager.gui.main_window.ModManager",
        lambda *, defer_nexus_download_info=False: manager,
    )
    monkeypatch.setattr("dunamodmanager.gui.main_window.run_in_background", run_in_background_sync)
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.mod_sync.run_in_background", run_in_background_sync
    )
    settings = Gtk.Settings.get_default()
    original_layout = settings.get_property("gtk-decoration-layout")
    original_dpi = settings.get_property("gtk-xft-dpi")
    settings.set_property("gtk-decoration-layout", ":minimize,maximize,close")
    settings.set_property("gtk-xft-dpi", 96 * 1024)
    win = MainWindow()
    try:
        win.stack.set_visible_child_name("list")
        win.set_default_size(1200, 700)
        Gtk.Widget.set_visible(win, True)
        wait_until(
            lambda: (
                win.get_mapped()
                and not win._compact_details
                and win.right_pane_container.get_width() > 0
            )
        )

        # Details and Filters toggles live in list_header, and only one collapse button is visible.
        assert win.preview_toggle_btn.is_ancestor(win.list_header)
        assert win.filter_toggle_btn.is_ancestor(win.list_header)
        assert win.sidebar_toggle_btn.get_visible()
        assert not win.right_header_close_btn.get_visible()

        long_mod = ModItem(
            mod_uid="00000000-0000-0000-0000-000000000001",
            title="SyntheticModWithVeryLongUnbreakableTitle_" + ("A" * 80),
            author="SyntheticAuthorWithVeryLongName_" + ("B" * 40),
            version="1.2.3.4.5.6.7.8.9",
            category="Gameplay / Overhaul / Extended",
        )
        win.details_pane.bind_item(long_mod, force_rebuild=True)

        for show_pane in (win._show_details_pane, win._show_filters_pane):
            show_pane()
            wait_until(lambda: win.right_pane_container.get_width() > 0)
            # Attempting to drag the divider past the right pane's minimum width must not crush it.
            win.details_paned.set_position(win.details_paned.get_width() - 50)
            wait_until(
                lambda: (
                    win.right_header.measure(Gtk.Orientation.HORIZONTAL, -1).minimum
                    <= win.right_pane_container.get_width()
                )
            )
            rh_min = win.right_header.measure(Gtk.Orientation.HORIZONTAL, -1).minimum
            assert rh_min <= win.right_pane_container.get_width()
            controls = [
                control
                for control in find_widgets(win, Gtk.WindowControls)
                if control.get_mapped() and not control.get_empty()
            ]
            assert controls
            for control in controls:
                ok, bounds = control.compute_bounds(win)
                assert ok
                assert bounds.get_x() + bounds.get_width() <= win.get_width() + 1

        # In compact mode, list_header is hidden so the inner collapse button becomes visible.
        win.set_default_size(800, 480)
        wait_until(lambda: win._compact_details)
        assert win.right_header_close_btn.get_visible()
    finally:
        win.destroy()
        settings.set_property("gtk-decoration-layout", original_layout)
        settings.set_property("gtk-xft-dpi", original_dpi)


@pytest.mark.parametrize(
    "layout", [":minimize,maximize,close", "close,minimize,maximize:", "close:minimize,maximize"]
)
@pytest.mark.parametrize("page", ["empty", "list"])
def test_resizing_keeps_window_controls_at_outer_edges(monkeypatch, layout, page):
    manager = MagicMock()
    manager.nexus_fetch_queue = None
    manager.get_known_games.return_value = []
    manager.get_local_mods.return_value = []
    monkeypatch.setattr(
        "dunamodmanager.gui.main_window.ModManager",
        lambda *, defer_nexus_download_info=False: manager,
    )
    monkeypatch.setattr("dunamodmanager.gui.main_window.run_in_background", run_in_background_sync)
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.mod_sync.run_in_background", run_in_background_sync
    )
    settings = Gtk.Settings.get_default()
    original_layout = settings.get_property("gtk-decoration-layout")
    original_dpi = settings.get_property("gtk-xft-dpi")
    settings.set_property("gtk-decoration-layout", layout)
    win = MainWindow()
    try:
        win.stack.set_visible_child_name(page)
        win.set_default_size(800, 600)
        Gtk.Widget.set_visible(win, True)
        # Exercise both breakpoint directions and the preview's control handoff.
        for width, compact in [(800, True), (1800, False), (800, True)]:
            # The headless display cannot fit a wide window at large text scale.
            settings.set_property("gtk-xft-dpi", original_dpi if compact else 96 * 1024)
            win.set_default_size(width, 600)
            wait_until(lambda: win.get_mapped() and win._compact_details == compact)
            for show_preview in (False, True, False) if page == "list" else (False,):
                if show_preview:
                    win._show_details_pane()
                else:
                    win._collapse_right_pane()
                expected_sides = [
                    side
                    for side, buttons in zip(
                        (Gtk.PackType.START, Gtk.PackType.END), layout.split(":"), strict=True
                    )
                    if buttons
                ]

                def mapped_control_sides():
                    return sorted(
                        control.get_side()
                        for control in find_widgets(win, Gtk.WindowControls)
                        if control.get_mapped() and not control.get_empty()
                    )

                wait_until(lambda: mapped_control_sides() == expected_sides)
                assert mapped_control_sides() == expected_sides
    finally:
        win.destroy()
        settings.set_property("gtk-decoration-layout", original_layout)
        settings.set_property("gtk-xft-dpi", original_dpi)


def test_collapse_right_pane_resets_mod_table_scroll_overshoot() -> None:
    """Collapsing the right pane cancels deceleration and clamps stale horizontal offset."""
    from dunamodmanager.gui.window.paned_layout import MainWindowLayoutMixin

    col_scroll = Gtk.ScrolledWindow()
    col_scroll.add_css_class("mod-table-scroll")
    col_scroll.set_kinetic_scrolling(True)
    hadj = Gtk.Adjustment(
        value=150.0,
        lower=0.0,
        upper=200.0,
        page_increment=50.0,
        step_increment=10.0,
        page_size=120.0,
    )
    col_scroll.set_hadjustment(hadj)

    events: list[bool] = []
    original_set_kinetic = col_scroll.set_kinetic_scrolling

    def _track_kinetic(enabled: bool) -> None:
        events.append(enabled)
        original_set_kinetic(enabled)

    col_scroll.set_kinetic_scrolling = _track_kinetic  # type: ignore[method-assign]

    class _Host(MainWindowLayoutMixin):
        def __init__(self) -> None:
            self.col_scroll = col_scroll

    host = _Host()
    host._reset_mod_table_overshoot()

    assert events == [False, True]
    assert col_scroll.get_kinetic_scrolling() is True
    assert col_scroll.has_css_class("mod-table-scroll")
    assert hadj.get_value() == 80.0
