"""Unit tests for GameSwitcherPane, GameCard, and GamesSection."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from gi.repository import GLib, Gtk  # type: ignore

from dunamodmanager.core.config import AppConfig
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.state import StateManager
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.cache.texture_cache import create_scaled_texture_from_bytes
from dunamodmanager.gui.game_switcher.pane import GameCard, GameSwitcherPane
from dunamodmanager.gui.library_pane.games_section import GamesSection
from dunamodmanager.gui.library_pane.management_section import ManagementSection
from dunamodmanager.gui.library_pane.tools_section import ToolsSection
from tests.async_helpers import find_widgets, run_in_background_sync, wait_until
from tests.gui.identity_data import uid as fixture_uid


def test_game_card_active_state_and_selection(tmp_path: Path) -> None:
    mock_pane = MagicMock()
    mock_pane.window = MagicMock()
    mock_pane.manager = MagicMock()
    mock_pane.manager.db = DatabaseManager(tmp_path / "test.db")
    try:
        mock_pane.domain = "test_game"

        with patch("dunamodmanager.gui.game_switcher.pane.config") as mock_cfg:
            mock_cfg.active_game_id = "test_game"
            mock_cfg.get_active_game_id.return_value = "test_game"

            # Active game card
            card_active = GameCard(pane=mock_pane, game_id="test_game", display_name="Test Game")
            assert card_active._is_active_game() is True
            assert card_active.active_badge.get_visible() is True
            assert card_active.btn_content.get_label() == "Manage Mods"

            # Inactive game card
            card_inactive = GameCard(
                pane=mock_pane, game_id="other_game", display_name="Other Game"
            )
            assert card_inactive._is_active_game() is False
            assert card_inactive.active_badge.get_visible() is False
            assert card_inactive.btn_content.get_label() == "Switch to Game"

            # Click action button
            card_inactive._on_action_clicked(card_inactive.action_btn)
            mock_pane.select_game.assert_called_with("other_game")
    finally:
        mock_pane.manager.db.close()


def test_game_switcher_pane_reload_and_filtering(tmp_path: Path) -> None:
    mock_manager = MagicMock()
    mock_manager.nexus_fetch_queue = None
    mock_manager.db = DatabaseManager(tmp_path / "test.db")
    try:
        mock_manager.get_known_games.return_value = ["test_game", "other_game", "third_game"]

        mock_window = MagicMock()
        mock_window.manager = mock_manager

        with patch("dunamodmanager.gui.game_switcher.pane.config") as mock_cfg:
            mock_cfg.active_game_id = "test_game"
            mock_cfg.get_active_game_id.return_value = "test_game"

            pane = GameSwitcherPane(window=mock_window)

            # Synchronously invoke reload callback
            def fake_run_in_background(task, success, error=None):
                res = task()
                success(res)

            with patch(
                "dunamodmanager.gui.game_switcher.pane.run_in_background",
                side_effect=fake_run_in_background,
            ):
                pane.reload()

            assert len(pane._cards) == 3
            assert pane.view_stack.get_visible_child_name() == "grid"
            assert pane.title_widget.get_title() == "Managed Games"
            # Search matching "other"
            pane.search_entry.set_text("other")
            wait_until(
                lambda: (
                    [card.game_id for card in find_widgets(pane.cards_container, GameCard)]
                    == ["other_game"]
                )
            )

            # Search matching nothing
            pane.search_entry.set_text("nonexistent_game_xyz")
            wait_until(lambda: pane.view_stack.get_visible_child_name() == "empty")

            # Clear search
            pane.search_entry.set_text("")
            wait_until(lambda: pane.view_stack.get_visible_child_name() == "grid")

            # Back button
            pane._on_back_clicked(pane.back_btn)
            mock_window.on_game_selected.assert_called_with("test_game")
    finally:
        mock_manager.db.close()


def test_reopening_managed_games_keeps_cover_and_refreshes_stats(test_plugin, monkeypatch):
    from dunamodmanager.core.dev.archive_server import TINY_PNG
    from dunamodmanager.gui.game_switcher import pane as switcher

    game = test_plugin.game_id
    manager = MagicMock()
    manager.nexus_fetch_queue = None
    manager.get_known_games.return_value = [game]
    manager.db.get_game_loadout_metrics.return_value = {"total_mods": 1, "enabled_mods": 1}
    texture = create_scaled_texture_from_bytes(TINY_PNG, 24, 14)
    assert texture is not None
    cover_requests = []

    def dispatch(task, done=None, _error=None):
        result = task()
        if done is not None:
            done(result)

    monkeypatch.setattr(switcher.config, "get_active_game_id", lambda: game)
    monkeypatch.setattr(switcher, "run_in_background", dispatch)
    monkeypatch.setattr(
        switcher.texture_cache,
        "load_game_cover_async",
        lambda _plugin, done, *_size: cover_requests.append(done),
    )

    stack = Gtk.Stack()
    owner = SimpleNamespace(manager=manager, stack=stack)
    pane = GameSwitcherPane(owner)
    stack.add_named(Gtk.Box(), "list")
    stack.add_named(pane, "game_switcher")
    window = Gtk.Window(child=stack)
    try:
        Gtk.Widget.set_visible(window, True)
        stack.set_visible_child_name("game_switcher")
        wait_until(lambda: len(cover_requests) == 1)
        card = pane._cards[0]
        cover_requests.pop()(texture)
        assert card._cover.picture.get_paintable() is texture
        before = card.stats_lbl.get_text()

        stack.set_visible_child_name("list")
        manager.db.get_game_loadout_metrics.return_value = {"total_mods": 12, "enabled_mods": 11}
        stack.set_visible_child_name("game_switcher")
        wait_until(lambda: card.stats_lbl.get_text() != before)

        assert pane._cards == [card]
        assert card._cover.picture.get_paintable() is texture
        assert not cover_requests

        pane.reload()
        assert len(cover_requests) == 1
        assert card._cover.picture.get_paintable() is texture
        cover_requests.pop()(None)
        assert card._cover.stack.get_visible_child() is card._placeholder_box
        assert card._cover.picture.get_paintable() is None
    finally:
        pane._on_destroy()
        window.destroy()


def test_games_section_two_row_redesign(tmp_path: Path) -> None:
    nav_list = Gtk.ListBox()
    mock_window = MagicMock()
    mock_window.stack = MagicMock()
    mock_window.stack.get_visible_child_name.return_value = "list"

    with patch("dunamodmanager.gui.library_pane.games_section.config") as mock_cfg:
        mock_cfg.get_active_game_id.return_value = "test_game"
        mock_cfg.active_game_id = "test_game"

        section = GamesSection(window=mock_window, nav_list=nav_list)
        section.refresh_game_list()

        # Row 0 must be the switcher row ("Managed Games")
        row0 = nav_list.get_row_at_index(0)
        assert row0 is not None
        assert getattr(row0, "_is_switcher_row", False) is True
        assert getattr(row0, "target_id", None) == "game_switcher"

        # Check Row 0 label is "Managed Games"
        box0 = row0.get_child()
        assert box0 is not None
        lbls = [c.get_label() for c in box0 if isinstance(c, Gtk.Label)]
        assert "Managed Games" in lbls

        # Row 1 must be the active game card
        row1 = nav_list.get_row_at_index(1)
        assert row1 is not None
        assert getattr(row1, "_is_game_row", False) is True
        assert getattr(row1, "game_id", None) == "test_game"


def test_library_sidebar_three_sections() -> None:
    nav_list = Gtk.ListBox()
    mock_window = MagicMock()
    mock_window.stack = MagicMock()

    # 1. Tools Section
    tools_section = ToolsSection(
        window=mock_window,
        on_open_dep_graph=MagicMock(),
        on_open_missing_deps=MagicMock(),
    )
    tools_section.attach_to_list(nav_list)

    # 2. Management Section
    mgmt_section = ManagementSection(window=mock_window)
    mgmt_section.attach_to_list(nav_list)

    # Verify active tool rows
    assert getattr(tools_section.dep_graph_row, "_is_action_row", False) is True
    assert getattr(tools_section.missing_deps_row, "target_id", None) == "dependency_analyzer"
    assert tools_section.missing_deps_row.get_selectable() is True
    assert tools_section.missing_deps_row.get_activatable() is True
    assert tools_section.missing_deps_row.get_sensitive() is True
    assert getattr(tools_section.log_parser_row, "target_id", None) == "game_logs"
    assert tools_section.log_parser_row.get_selectable() is True
    assert tools_section.dep_graph_row.get_activatable() is True
    assert tools_section.log_parser_row.get_activatable() is True
    assert tools_section.log_parser_row.get_sensitive() is True
    assert getattr(tools_section.troubleshooting_row, "target_id", None) == "troubleshoot"
    assert tools_section.troubleshooting_row.get_selectable() is True
    assert tools_section.troubleshooting_row.get_activatable() is True
    assert tools_section.troubleshooting_row.get_sensitive() is True

    # Verify Deployment Health navigation row
    assert getattr(tools_section.conflict_row, "target_id", None) == "deployment_health"
    assert tools_section.conflict_row.get_selectable() is True
    assert tools_section.conflict_row.get_activatable() is True
    assert tools_section.conflict_row.get_sensitive() is True

    # Verify Modding Tools navigation row
    assert getattr(tools_section.custom_tools_row, "target_id", None) == "modding_tools"
    assert tools_section.custom_tools_row.get_selectable() is True
    assert tools_section.custom_tools_row.get_activatable() is True
    assert tools_section.custom_tools_row.get_sensitive() is True

    # Verify Management rows
    assert getattr(mgmt_section.activity_row, "target_id", None) == "activity"
    assert getattr(mgmt_section.downloads_row, "target_id", None) == "downloads"
    assert getattr(mgmt_section.logs_row, "target_id", None) == "logs"

    # Cleanup subscriptions
    mgmt_section.cleanup()


def test_management_section_activity_feed_badge_reactive_updates(monkeypatch) -> None:
    """Ensure Activity Feed badge reactively updates on ActivityFeedUpdated events."""
    from gi.repository import GLib

    from dunamodmanager.core.events import ActivityFeedUpdated, event_bus

    def _drain_glib() -> None:
        while GLib.MainContext.default().pending():
            GLib.MainContext.default().iteration(False)

    monkeypatch.setattr(
        "dunamodmanager.gui.library_pane.management_section.run_in_background",
        lambda task, done: done(task()),
    )
    mock_manager = MagicMock()
    mock_manager.nexus_fetch_queue = None
    mock_manager.get_activity_unread_count.return_value = 3

    mock_window = MagicMock()
    mock_window.manager = mock_manager

    with patch("dunamodmanager.core.config.config.get_active_game_id", return_value="test_game"):
        mgmt_section = ManagementSection(window=mock_window)
        nav_list = Gtk.ListBox()
        mgmt_section.attach_to_list(nav_list)
        _drain_glib()

        # Initial badge count refreshed on attach
        assert mgmt_section.activity_badge.get_visible() is True
        assert mgmt_section.activity_badge.get_label() == "3"

        # Update event for active game domain -> updates badge
        event_bus.publish(ActivityFeedUpdated(game_id="test_game", unread_count=2))
        _drain_glib()
        assert mgmt_section.activity_badge.get_label() == "2"
        assert mgmt_section.activity_badge.get_visible() is True

        # Dismiss all -> count 0 -> badge hidden
        event_bus.publish(ActivityFeedUpdated(game_id="test_game", unread_count=0))
        _drain_glib()
        assert mgmt_section.activity_badge.get_visible() is False

        # Event for another unrelated game domain -> ignored, does not alter badge
        event_bus.publish(ActivityFeedUpdated(game_id="other_game", unread_count=5))
        _drain_glib()
        assert mgmt_section.activity_badge.get_visible() is False

        mgmt_section.cleanup()


def test_management_section_without_active_game_does_not_query_activity() -> None:
    """A fresh library can attach its navigation without querying an empty domain."""
    from gi.repository import GLib

    mock_window = MagicMock()
    mock_window.manager.get_activity_unread_count.side_effect = ValueError("empty domain")
    with patch("dunamodmanager.core.config.config.get_active_game_id", return_value=""):
        section = ManagementSection(window=mock_window)
        try:
            section.attach_to_list(Gtk.ListBox())
            while GLib.MainContext.default().pending():
                GLib.MainContext.default().iteration(False)
            mock_window.manager.get_activity_unread_count.assert_not_called()
            assert section.activity_badge.get_visible() is False
        finally:
            section.cleanup()


def test_config_startup_page_persistence(tmp_path: Path) -> None:
    settings_file = tmp_path / "settings.json"
    with patch("dunamodmanager.core.config.XDG_CONFIG_HOME", tmp_path):
        cfg = AppConfig()
        cfg.settings_path = settings_file
        assert cfg.startup_page == "last_game"

        cfg.startup_page = "game_switcher"
        cfg.save_settings()

        cfg2 = AppConfig()
        cfg2.settings_path = settings_file
        cfg2.load_settings()
        assert cfg2.startup_page == "game_switcher"


def test_game_switcher_add_game_action() -> None:
    """Ensure GameSwitcherPane exposes + Add Game button in header and empty state."""
    mock_window = MagicMock()
    mock_window.manager = MagicMock()
    mock_window.manager.get_known_games.return_value = []

    pane = GameSwitcherPane(window=mock_window)
    assert hasattr(pane, "add_game_btn")
    assert hasattr(pane, "empty_add_btn")

    # Header bar contains add_game_btn
    assert pane.add_game_btn.get_tooltip_text() == "Add a new game to manage"

    # Empty state displays empty_add_btn
    assert pane.view_stack.get_visible_child_name() == "empty"
    assert pane.empty_status.get_child() == pane.empty_add_btn


def test_add_game_view_lifecycle(tmp_path: Path) -> None:
    """Ensure AddGameView renders discovered candidates and handles search filtering."""
    from dunamodmanager.core.i18n import translate_plural
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.gui.game_switcher.add_game_view import AddGameView

    mock_plugin_a = BaseGamePlugin.generic()
    mock_plugin_a.game_id = "test_game_a"
    mock_plugin_a.display_name = "Synthetic Game A"
    mock_plugin_a.deployment_root = tmp_path / "game_a"

    mock_plugin_b = BaseGamePlugin.generic()
    mock_plugin_b.game_id = "test_game_b"
    mock_plugin_b.display_name = "Synthetic Game B"
    mock_plugin_b.deployment_root = tmp_path / "game_b"

    fake_candidates = [
        {
            "name": "Synthetic Game A",
            "appid": "12345",
            "path": tmp_path / "game_a",
            "preset_matched": True,
            "plugin": mock_plugin_a,
        },
        {
            "name": "Synthetic Game B",
            "appid": "67890",
            "path": tmp_path / "game_b",
            "preset_matched": False,
            "plugin": mock_plugin_b,
        },
    ]

    def fake_run_in_background(task, success, error=None):
        success(task())

    mock_window = MagicMock()
    with (
        patch(
            "dunamodmanager.gui.game_switcher.add_game_view.run_in_background",
            side_effect=fake_run_in_background,
        ),
        patch(
            "dunamodmanager.gui.game_switcher.add_game_view.get_discoverable_games",
            return_value=fake_candidates,
        ),
        patch(
            "dunamodmanager.gui.game_switcher.add_game_view.fetch_steam_app_thumbnail_bytes",
            return_value=None,
        ),
    ):
        dlg = AddGameView(
            window=mock_window, manager=MagicMock(), on_close=MagicMock(), on_game_added=MagicMock()
        )

    assert dlg.stack.get_visible_child_name() == "discovered"
    # Both discovered games are available before filtering.
    assert len(dlg._all_candidates) == 2
    row0 = dlg.results_grid.get_first_child()
    assert row0 is not None
    assert "Synthetic Game A" in row0.title_label.get_text()
    assert dlg.results_count.get_text() == translate_plural(
        "ui.game_switcher.add_game_dialog.results_count", 2
    )
    assert row0.get_tooltip_text() is None
    detail_labels = [
        label
        for label in find_widgets(row0, Gtk.Label)
        if str(fake_candidates[0]["path"]) in (label.get_tooltip_text() or "")
    ]
    assert len(detail_labels) == 1
    assert fake_candidates[0]["appid"] in detail_labels[0].get_tooltip_text()

    # Search filter matching Game B
    dlg.search_entry.set_text("Game B")
    dlg._render_candidates()
    row_filtered = dlg.results_grid.get_first_child()
    assert row_filtered is not None
    assert "Synthetic Game B" in row_filtered.title_label.get_text()
    assert dlg.results_count.get_text() == translate_plural(
        "ui.game_switcher.add_game_dialog.results_count", 1
    )

    # IDs and installation paths remain searchable when hidden from the subtitle.
    for query in ("12345", str(tmp_path / "game_a")):
        dlg.search_entry.set_text(query)
        dlg._render_candidates()
        assert dlg.results_grid.get_first_child() is row0

    with patch.object(dlg, "_on_manage_clicked") as add_game:
        row0.add_button.emit("clicked")
        add_game.assert_called_once_with(fake_candidates[0])

    # Search filter with zero matches -> empty notice row
    dlg.search_entry.set_text("Nonexistent")
    dlg._render_candidates()
    empty_row = dlg.results_grid.get_first_child()
    assert empty_row is None
    assert dlg.empty_search.get_visible()
    assert dlg.results_count.get_text() == translate_plural(
        "ui.game_switcher.add_game_dialog.results_count", 0
    )

    dlg.dispose()


@pytest.mark.parametrize("scan_fails", [False, True])
def test_add_game_manual_folder_available_without_discovered_games(monkeypatch, scan_fails):
    from dunamodmanager.gui.game_switcher.add_game_view import AddGameView

    jobs = []
    monkeypatch.setattr(
        "dunamodmanager.gui.game_switcher.add_game_view.run_in_background",
        lambda task, success, error=None: jobs.append((success, error)),
    )
    manual_folder = MagicMock()
    monkeypatch.setattr(AddGameView, "_on_manual_folder_clicked", manual_folder)
    dialog = AddGameView(
        window=MagicMock(), manager=MagicMock(), on_close=MagicMock(), on_game_added=MagicMock()
    )
    try:
        assert dialog.stack.get_visible_child_name() == "scanning"
        dialog.btn_manual_folder.emit("clicked")
        manual_folder.assert_called_once()
        manual_folder.reset_mock()
        success, error = jobs.pop()
        if scan_fails:
            error(OSError("Discovery unavailable"))
        else:
            success([])
        assert dialog.stack.get_visible_child_name() == "no_results"
        assert dialog.btn_manual_folder.get_sensitive()
        assert dialog.btn_manual_folder.get_visible()
        dialog.btn_manual_folder.emit("clicked")
        manual_folder.assert_called_once()
    finally:
        dialog.dispose()


def test_create_scaled_texture_from_bytes_empty_and_invalid() -> None:
    """Ensure create_scaled_texture_from_bytes cleanly handles empty and corrupt byte streams."""
    assert create_scaled_texture_from_bytes(b"") is None
    assert create_scaled_texture_from_bytes(b"corrupt_non_image_bytes") is None


def test_games_section_reactive_stats_updates() -> None:
    """Ensure GamesSection dynamically updates the mod count under banner on domain events."""
    from gi.repository import GLib

    from dunamodmanager.core.events import (
        ModListUpdated,
        ModStatusChanged,
        ProfileActivated,
        event_bus,
    )

    def _drain_glib() -> None:
        while GLib.MainContext.default().pending():
            GLib.MainContext.default().iteration(False)

    nav_list = Gtk.ListBox()
    mock_window = MagicMock()
    mock_window.stack = MagicMock()
    mock_window.stack.get_visible_child_name.return_value = "list"
    mock_window.manager.get_known_games.return_value = ["test_game"]

    mock_db = MagicMock()
    mock_db.get_installed_mod_summaries.return_value = [
        {"mod_uid": "27f9c579-86a8-52e2-a419-b6a1dde2e6f8", "status": "Enabled"},
        {"mod_uid": fixture_uid("2"), "status": "Disabled"},
    ]

    with (
        patch("dunamodmanager.gui.library_pane.games_section.config") as mock_cfg,
        patch("dunamodmanager.gui.library_pane.games_section.run_in_background") as mock_bg,
    ):
        mock_cfg.get_active_game_id.return_value = "test_game"
        mock_cfg.active_game_id = "test_game"
        mock_window.manager.db = mock_db

        def _sync_bg(task, on_success, on_error=None, *args, **kwargs):
            try:
                res = task(*args, **kwargs)
                if on_success:
                    GLib.idle_add(on_success, res)
            except Exception as e:
                if on_error:
                    GLib.idle_add(on_error, e)

        mock_bg.side_effect = _sync_bg

        section = GamesSection(window=mock_window, nav_list=nav_list)
        section.refresh_game_list()
        _drain_glib()

        assert section._stats_lbl is not None
        assert "2 mods (1 active)" in section._stats_lbl.get_label()

        # 1. ModStatusChanged updates active count to 2
        mock_db.get_installed_mod_summaries.return_value = [
            {"mod_uid": "27f9c579-86a8-52e2-a419-b6a1dde2e6f8", "status": "Enabled"},
            {"mod_uid": fixture_uid("2"), "status": "Enabled"},
        ]
        event_bus.publish(
            ModStatusChanged(
                game_id="test_game",
                mod_uid="2",
                old_status="Disabled",
                new_status="Enabled",
            )
        )
        _drain_glib()
        section.refresh_stats()
        _drain_glib()
        assert "2 mods (2 active)" in section._stats_lbl.get_label()

        # 2. ModListUpdated updates total to 3
        mock_db.get_installed_mod_summaries.return_value = [
            {"mod_uid": "27f9c579-86a8-52e2-a419-b6a1dde2e6f8", "status": "Enabled"},
            {"mod_uid": fixture_uid("2"), "status": "Enabled"},
            {"mod_uid": fixture_uid("3"), "status": "Downloaded"},
        ]
        event_bus.publish(ModListUpdated(game_id="test_game"))
        _drain_glib()
        section.refresh_stats()
        _drain_glib()
        assert "3 mods (2 active)" in section._stats_lbl.get_label()

        # 3. ProfileActivated alters active count to 1
        mock_db.get_installed_mod_summaries.return_value = [
            {"mod_uid": "27f9c579-86a8-52e2-a419-b6a1dde2e6f8", "status": "Enabled"},
            {"mod_uid": fixture_uid("2"), "status": "Disabled"},
            {"mod_uid": fixture_uid("3"), "status": "Downloaded"},
        ]
        event_bus.publish(ProfileActivated(game_id="test_game", profile_id="profile_b"))
        _drain_glib()
        section.refresh_stats()
        _drain_glib()
        assert "3 mods (1 active)" in section._stats_lbl.get_label()

        # 4. Event for unrelated game is ignored
        mock_db.get_installed_mod_summaries.return_value = [
            {"mod_uid": "b8e31a03-3b82-55d6-8a62-c390cebb5ace", "status": "Enabled"},
        ]
        event_bus.publish(ModListUpdated(game_id="other_game"))
        _drain_glib()
        assert section._stats_debounce._source_id is None
        assert "3 mods (1 active)" in section._stats_lbl.get_label()

        # 5. ModListUpdated when all mods are removed -> 0 mods installed
        mock_db.get_installed_mod_summaries.return_value = []
        event_bus.publish(ModListUpdated(game_id="test_game"))
        _drain_glib()
        section.refresh_stats()
        _drain_glib()
        assert "0 mods installed" in section._stats_lbl.get_label()

        section.cleanup()


def test_clear_game_rows_removes_shared_long_press_controller_once() -> None:
    """Teardown disconnects all handlers on shared controllers without duplicate removal."""
    nav_list = Gtk.ListBox()
    row = Gtk.ListBoxRow()
    row._is_game_row = True  # type: ignore[attr-defined]
    row._is_switcher_row = False  # type: ignore[attr-defined]

    long_press = Gtk.GestureLongPress(touch_only=True)
    h_begin = long_press.connect("begin", lambda *_args: None)
    h_pressed = long_press.connect("pressed", lambda *_args: None)
    row.add_controller(long_press)

    click = Gtk.GestureClick.new()
    h_click = click.connect("pressed", lambda *_args: None)
    row.add_controller(click)

    row._context_menu_connection = (click, h_click)  # type: ignore[attr-defined]
    row._context_menu_connections = [  # type: ignore[attr-defined]
        (click, h_click),
        (long_press, h_begin),
        (long_press, h_pressed),
    ]
    nav_list.append(row)

    removed: list[Gtk.EventController] = []
    original_remove = row.remove_controller

    def _track_remove(controller: Gtk.EventController) -> None:
        removed.append(controller)
        original_remove(controller)

    row.remove_controller = _track_remove  # type: ignore[method-assign]

    mock_window = MagicMock()
    section = GamesSection(window=mock_window, nav_list=nav_list)
    section._clear_game_rows()

    assert not long_press.handler_is_connected(h_begin)
    assert not long_press.handler_is_connected(h_pressed)
    assert not click.handler_is_connected(h_click)
    assert removed.count(long_press) == 1
    assert removed.count(click) == 1
    assert long_press.get_widget() is None
    assert click.get_widget() is None
    assert nav_list.get_first_child() is None


def test_game_card_plain_labels_and_keyboard_long_press_context_menu(tmp_path: Path) -> None:
    """Plain GameCard labels do not double-escape ampersands, and keyboard/touch open menu."""
    from gi.repository import Gdk

    from tests.async_helpers import find_widgets

    mock_pane = MagicMock()
    mock_pane.window = MagicMock()
    mock_pane.manager = MagicMock()
    mock_pane.manager.db = DatabaseManager(tmp_path / "test.db")
    window = Gtk.Window()
    try:
        mock_plugin = MagicMock()
        mock_plugin.domain_name = "test_domain"
        mock_plugin.engine = "Engine & Tools <v2>"

        with (
            patch("dunamodmanager.gui.game_switcher.pane.config") as mock_cfg,
            patch(
                "dunamodmanager.gui.game_switcher.pane.plugin_registry.get_plugin",
                return_value=mock_plugin,
            ),
        ):
            mock_cfg.active_game_id = "test_game"
            mock_cfg.get_active_game_id.return_value = "test_game"
            card = GameCard(
                pane=mock_pane,
                game_id="test_game",
                display_name="Games & Mods <Edition>",
            )

        assert card.get_focusable() is True
        labels = [lbl.get_text() for lbl in find_widgets(card, Gtk.Label)]
        assert "Engine & Tools <v2>" in labels
        assert "Games & Mods <Edition>" in labels
        assert all("&amp;" not in text and "&lt;" not in text for text in labels)

        # Context menu opens via Menu key, Shift+F10, and GestureLongPress
        window.set_child(card)
        Gtk.Widget.set_visible(window, True)
        wait_until(card.get_mapped)
        assert card._on_card_key_pressed(None, Gdk.KEY_Menu, 0, Gdk.ModifierType(0)) is True
        assert card._on_card_key_pressed(None, Gdk.KEY_F10, 0, Gdk.ModifierType.SHIFT_MASK) is True
        assert card._on_card_key_pressed(None, Gdk.KEY_F10, 0, Gdk.ModifierType(0)) is False
        card._on_card_long_pressed(None, 24.0, 48.0)
        assert mock_pane.open_game_context_menu.call_count == 3
    finally:
        window.destroy()
        mock_pane.manager.db.close()


def test_game_card_selects_on_tap_and_opens_menu_on_long_press() -> None:
    pane = MagicMock()
    with patch("dunamodmanager.gui.game_switcher.pane.run_in_background"):
        card = GameCard(pane=pane, game_id="test_game", display_name="Test Game")
        window = Gtk.Window(child=card)
        try:
            Gtk.Widget.set_visible(window, True)
            wait_until(card.get_mapped)
            controllers = list(card.observe_controllers())
            click = next(
                c for c in controllers if isinstance(c, Gtk.GestureClick) and c.get_button() == 1
            )
            long_press = next(c for c in controllers if isinstance(c, Gtk.GestureLongPress))
            assert long_press.is_grouped_with(click)

            coords = (24.0, 48.0)
            click.emit("pressed", 1, *coords)
            pane.select_game.assert_not_called()

            with (
                patch.object(long_press, "set_state", wraps=long_press.set_state) as claim,
                patch.object(click, "reset", wraps=click.reset) as reset_click,
            ):
                long_press.emit("pressed", *coords)
                claim.assert_called_once_with(Gtk.EventSequenceState.CLAIMED)
                reset_click.assert_called_once_with()
            pane.open_game_context_menu.assert_called_once_with(
                "test_game", card, coords=coords, has_arrow=False
            )

            pane.select_game.assert_not_called()

            click.emit("pressed", 1, *coords)
            pane.select_game.assert_not_called()
            click.emit("released", 1, *coords)
            pane.select_game.assert_called_once_with("test_game")
            assert pane.open_game_context_menu.call_count == 1

            window.set_child(None)
            long_press.emit("pressed", *coords)
            assert pane.open_game_context_menu.call_count == 1
        finally:
            window.destroy()


def test_game_switcher_resizes_cards_and_search_from_layout_controls(monkeypatch) -> None:
    """Window width, size choice, column limit and filtering determine usable grid width."""
    manager = MagicMock()
    manager.nexus_fetch_queue = None
    manager.get_known_games.return_value = ["game_a", "game_b", "game_c"]
    monkeypatch.setattr(
        "dunamodmanager.gui.game_switcher.pane.run_in_background", run_in_background_sync
    )
    pane = GameSwitcherPane(SimpleNamespace(manager=manager))
    window = Gtk.Window(child=pane, default_width=900, default_height=600)

    def cards() -> list[GameCard]:
        return find_widgets(pane.cards_container, GameCard)

    def bounds_or_none(card: Gtk.Widget):
        found, result = card.compute_bounds(pane)
        return result if found else None

    def bounds(card: Gtk.Widget):
        result = bounds_or_none(card)
        assert result is not None
        return result

    try:
        Gtk.Widget.set_visible(window, True)

        def _initial_two_column_settled() -> bool:
            current = cards()
            if len(current) != 3 or current[-1].get_width() <= 0:
                return False
            b1, b2, b3 = (bounds_or_none(c) for c in current)
            b_search = bounds_or_none(pane.search_entry)
            if not (b1 and b2 and b3 and b_search):
                return False
            return b1.get_y() == b2.get_y() < b3.get_y() and b_search.get_x() == b1.get_x()

        wait_until(_initial_two_column_settled)
        first, second, third = cards()
        assert bounds(first).get_y() == bounds(second).get_y() < bounds(third).get_y()
        assert bounds(pane.search_entry).get_x() == bounds(first).get_x()
        assert (
            bounds(pane.search_entry).get_x() + bounds(pane.search_entry).get_width()
            == bounds(second).get_x() + bounds(second).get_width()
        )

        medium_width = first.get_width()
        medium_banner_height = first.banner_box.get_height()
        assert pane.activate_action("games_view.card_size", GLib.Variant.new_string("small"))
        wait_until(
            lambda: (
                0 < first.get_width() < medium_width
                and (b1 := bounds_or_none(first)) is not None
                and (b3 := bounds_or_none(third)) is not None
                and b1.get_y() == b3.get_y()
            )
        )
        assert first.banner_box.get_height() < medium_banner_height
        assert bounds(first).get_y() == bounds(third).get_y()

        assert pane.activate_action("games_view.max_columns", GLib.Variant.new_string("2"))
        wait_until(
            lambda: (
                (b1 := bounds_or_none(first)) is not None
                and (b3 := bounds_or_none(third)) is not None
                and b1.get_y() < b3.get_y()
            )
        )
        assert bounds(first).get_y() == bounds(second).get_y()
        assert pane.search_entry.get_width() > first.get_width()

        pane.search_entry.set_text("game_b")
        wait_until(
            lambda: (
                cards() == [second]
                and (bs := bounds_or_none(pane.search_entry)) is not None
                and (b2 := bounds_or_none(second)) is not None
                and bs.get_width() == b2.get_width()
            )
        )

        pane.search_entry.set_text("")
        assert pane.activate_action("games_view.card_size", GLib.Variant.new_string("large"))
        window.set_default_size(650, 600)
        wait_until(
            lambda: (
                len(cards()) == 3
                and window.get_width() <= 650
                and first.get_width() > medium_width
                and (bs := bounds_or_none(pane.search_entry)) is not None
                and (b1 := bounds_or_none(first)) is not None
                and (b2 := bounds_or_none(second)) is not None
                and (b3 := bounds_or_none(third)) is not None
                and bs.get_width() == b1.get_width()
                and b1.get_y() < b2.get_y() < b3.get_y()
            )
        )
        assert first.get_width() > medium_width
        assert first.banner_box.get_height() > medium_banner_height
        assert bounds(first).get_y() < bounds(second).get_y() < bounds(third).get_y()
    finally:
        window.destroy()


def test_game_switcher_pins_favorites_across_sorts_and_restart(monkeypatch) -> None:
    from dunamodmanager.gui.game_switcher import pane as switcher

    manager = MagicMock()
    manager.nexus_fetch_queue = None
    manager.get_known_games.return_value = ["game_a", "game_b", "game_c"]
    counts = {"game_a": 10, "game_b": 3, "game_c": 0}
    manager.db.get_game_loadout_metrics.side_effect = lambda game: {
        "total_mods": counts[game],
        "enabled_mods": 0,
    }
    monkeypatch.setattr(switcher, "run_in_background", run_in_background_sync)
    app_window = SimpleNamespace(manager=manager)
    game_pane = GameSwitcherPane(app_window)
    window = Gtk.Window(child=game_pane)

    def ordered_games(pane: GameSwitcherPane) -> list[str]:
        return [card.game_id for card in find_widgets(pane.cards_container, GameCard)]

    try:
        game_pane.reload()
        assert ordered_games(game_pane) == ["game_a", "game_b", "game_c"]
        next(card for card in game_pane._cards if card.game_id == "game_b").favorite_btn.emit(
            "clicked"
        )
        assert ordered_games(game_pane) == ["game_b", "game_a", "game_c"]

        assert game_pane.activate_action(
            "games_view.sort_order", GLib.Variant.new_string("title_descending")
        )
        assert ordered_games(game_pane) == ["game_b", "game_c", "game_a"]
        assert game_pane.activate_action(
            "games_view.sort_order", GLib.Variant.new_string("most_mods")
        )
        assert ordered_games(game_pane) == ["game_b", "game_a", "game_c"]

        counts["game_c"] = 15
        game_pane.reload()
        wait_until(lambda: ordered_games(game_pane) == ["game_b", "game_c", "game_a"])
        saved_state = StateManager(switcher.config.state.state_dir)
        monkeypatch.setattr(switcher.config, "state", saved_state)
        reopened = GameSwitcherPane(app_window)
        window.set_child(reopened)
        reopened.reload()
        assert ordered_games(reopened) == ["game_b", "game_c", "game_a"]
        favorited = next(card for card in reopened._cards if card.game_id == "game_b")
        assert favorited.favorite_btn.get_active()
        favorited.favorite_btn.emit("clicked")
        assert ordered_games(reopened) == ["game_c", "game_a", "game_b"]
    finally:
        window.destroy()


def test_managed_games_list_actions_filter_and_restore_layout(monkeypatch) -> None:
    from gi.repository import Adw

    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.gui.game_switcher import pane as switcher

    manager = MagicMock()
    manager.nexus_fetch_queue = None
    manager.get_known_games.return_value = ["game_a", "game_b"]
    plugins = {name: BaseGamePlugin(name, name, name) for name in manager.get_known_games()}
    counts = {"game_a": 2, "game_b": 8}
    manager.db.get_game_loadout_metrics.side_effect = lambda game: {
        "total_mods": counts[game],
        "enabled_mods": 0,
    }
    owner = SimpleNamespace(
        manager=manager, on_game_selected=MagicMock(), switch_to_mods=MagicMock()
    )
    monkeypatch.setattr(switcher, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(switcher.config, "get_active_game_id", lambda: "game_a")
    monkeypatch.setattr(switcher.plugin_registry, "find_plugin", plugins.get)
    pane = GameSwitcherPane(owner)
    window = Gtk.Window(child=pane)
    reopened = None

    try:
        Gtk.Widget.set_visible(window, True)
        assert pane.view_stack.get_visible_child_name() == "grid"
        assert pane.activate_action("games_view.view_mode", GLib.Variant.new_string("list"))
        assert pane.view_stack.get_visible_child_name() == "list"

        first, second = find_widgets(pane.list_container, Adw.ActionRow)
        assert pane.activate_action("games_view.sort_order", GLib.Variant.new_string("most_mods"))
        assert pane.list_container.get_row_at_index(0) is second
        more = next(
            button
            for button in find_widgets(first, Gtk.Button)
            if isinstance(child := button.get_child(), Gtk.Image)
            and child.get_icon_name() == icons.MORE_ACTIONS
        )
        more.emit("clicked")
        (popover,) = [
            widget for widget in find_widgets(pane, Gtk.PopoverMenu) if widget.get_parent() is pane
        ]
        assert popover.get_visible()
        assert popover.activate_action(
            "games_view.toggle_favorite", GLib.Variant.new_string("game_a")
        )
        assert pane.list_container.get_row_at_index(0) is first
        owner.on_game_selected.assert_not_called()

        pane.search_entry.set_text("game_b")
        wait_until(lambda: find_widgets(pane.list_container, Adw.ActionRow) == [second])
        second.activate()
        owner.on_game_selected.assert_called_once_with("game_b")
        owner.switch_to_mods.assert_called_once()

        saved_state = StateManager(switcher.config.state.state_dir)
        monkeypatch.setattr(switcher.config, "state", saved_state)
        reopened = GameSwitcherPane(owner)
        window.set_child(reopened)
        wait_until(lambda: reopened.view_stack.get_visible_child_name() == "list")
        assert reopened.list_container.get_row_at_index(1) is not None
        assert reopened.activate_action("games_view.view_mode", GLib.Variant.new_string("grid"))
        assert [card.game_id for card in find_widgets(reopened.cards_container, GameCard)] == [
            "game_a",
            "game_b",
        ]
    finally:
        pane._on_destroy()
        if reopened is not None:
            reopened._on_destroy()
        window.destroy()


def test_game_card_placeholder_omits_duplicate_name_and_centers_icon() -> None:
    """GameCard placeholder shows only a centered icon without duplicating the game name."""
    mock_pane = MagicMock()
    mock_pane.manager = MagicMock()
    with (
        patch("dunamodmanager.core.config.config.get_active_game_id", return_value="other_game"),
        patch.object(GameCard, "_load_cover_async", lambda self: None),
        patch.object(GameCard, "_load_stats_async", lambda self: None),
    ):
        card = GameCard(pane=mock_pane, game_id="test_game", display_name="Test Game")

    children = []
    child = card._placeholder_box.get_first_child()
    while child is not None:
        children.append(child)
        child = child.get_next_sibling()

    assert len(children) == 1
    icon = children[0]
    assert isinstance(icon, Gtk.Image)
    assert icon.get_valign() == Gtk.Align.CENTER
    assert icon.get_halign() == Gtk.Align.CENTER
    assert icon.get_vexpand() is True
    assert icon.get_hexpand() is True


pytestmark = pytest.mark.usefixtures("test_plugin")


def test_management_badge_discards_stale_and_destroyed_results(monkeypatch):
    pending = []
    monkeypatch.setattr(
        "dunamodmanager.gui.library_pane.management_section.run_in_background",
        lambda task, done: pending.append((task, done)),
    )
    window = MagicMock()
    window.manager.get_activity_unread_count.return_value = 7
    with patch("dunamodmanager.core.config.config.get_active_game_id", return_value="test_game"):
        section = ManagementSection(window)
        section._refresh_badge()
        task, done = pending.pop()
        count = task()
        section.cleanup()
        done(count)
        assert not section.activity_badge.get_visible()


@pytest.mark.parametrize(("width", "columns"), [(500, 1), (650, 2), (850, 3), (1200, 3)])
def test_add_game_filter_preserves_card_size(monkeypatch, width, columns):
    from dunamodmanager.gui.game_switcher.add_game_view import AddGameView
    from dunamodmanager.gui.game_switcher.layout import CARD_WIDTHS

    candidates = [{"name": f"Test Game {index}"} for index in range(5)]
    monkeypatch.setattr(
        "dunamodmanager.gui.game_switcher.add_game_view.run_in_background",
        lambda task, success, error=None: success(candidates),
    )
    page = AddGameView(MagicMock(), MagicMock(), MagicMock(), MagicMock())
    try:
        page.breakpoint_bin.allocate(width, 600, -1, None)
        page.stack.allocate(width, 600, -1, None)
        grid = page.results_grid

        def assert_centered(first, last):
            ok, left = first.compute_bounds(grid)
            assert ok
            ok, right = last.compute_bounds(grid)
            assert ok
            assert abs(left.get_x() + right.get_x() + right.get_width() - grid.get_width()) <= 2

        cards = list(grid)
        card = cards[0]
        last_row_size = len(cards) % columns or columns
        assert_centered(cards[-last_row_size], cards[-1])
        size = card.get_width(), card.get_height()
        assert 0 < size[0] <= CARD_WIDTHS["medium"]
        assert size[1] > 0

        page.search_entry.set_text("Game 0")
        page.search_entry.emit("search-changed")
        page.stack.allocate(width, 600, -1, None)
        assert grid.get_first_child() is card
        assert_centered(card, card)
        # GTK distributes indivisible pixels across tracks when centering.
        assert abs(card.get_width() - size[0]) <= 2
        assert abs(card.get_height() - size[1]) <= 1
    finally:
        page.dispose()


def test_add_game_search_reuses_rows_and_thumbnail_requests(monkeypatch):
    from dunamodmanager.gui.game_switcher.add_game_view import AddGameView

    jobs = []
    monkeypatch.setattr(
        "dunamodmanager.gui.game_switcher.add_game_view.run_in_background",
        lambda task, success, error=None: jobs.append((task, success)),
    )
    dialog = AddGameView(
        window=MagicMock(), manager=MagicMock(), on_close=MagicMock(), on_game_added=MagicMock()
    )
    candidate = {"name": "Test Game", "appid": "42", "path": "/test"}
    jobs.pop(0)[1]([candidate])
    row = dialog.results_grid.get_first_child()
    assert row is not None
    assert len(jobs) == 1
    dialog.search_entry.set_text("missing")
    dialog._render_candidates()
    dialog.search_entry.set_text("")
    dialog._render_candidates()
    assert dialog.results_grid.get_first_child() is row
    assert len(jobs) == 1
    dialog.dispose()


def test_add_game_page_back_preserves_managed_games_and_discards_late_scan(
    monkeypatch, test_plugin
):
    jobs = []
    monkeypatch.setattr(
        "dunamodmanager.gui.game_switcher.add_game_view.run_in_background",
        lambda task, success, error=None: jobs.append((task, success, error)),
    )
    monkeypatch.setattr("dunamodmanager.gui.game_switcher.pane.run_in_background", MagicMock())
    monkeypatch.setattr(
        "dunamodmanager.gui.game_switcher.add_game_view.event_bus.publish", MagicMock()
    )
    monkeypatch.setattr(
        "dunamodmanager.gui.utils.secondary_staging.check_and_prompt_secondary_staging", MagicMock()
    )
    window = MagicMock()
    pane = GameSwitcherPane(window)
    try:
        pane.search_entry.set_text("test search")
        pane.add_game_btn.emit("clicked")
        assert pane.main_stack.get_visible_child_name() == "add_game"
        page = pane.main_stack.get_visible_child()
        _, scan_success, _ = jobs.pop()
        page.back_button.emit("clicked")
        assert pane.main_stack.get_visible_child_name() == "grid"
        assert pane.search_entry.get_text() == "test search"
        scan_success([{"name": "Late Game", "appid": "42"}])
        assert page.results_grid.get_first_child() is None
        assert pane.main_stack.get_visible_child_name() == "grid"

        pane.empty_add_btn.emit("clicked")
        assert pane.main_stack.get_visible_child_name() == "add_game"
        assert pane.main_stack.get_visible_child() is not page
        pane.show_grid()
        assert pane.main_stack.get_visible_child_name() == "grid"

        reload = MagicMock()
        monkeypatch.setattr(pane, "reload", reload)
        pane.add_game_btn.emit("clicked")
        page = pane.main_stack.get_visible_child()
        jobs.pop()[1]([{"name": test_plugin.display_name, "plugin": test_plugin}])
        page.results_grid.get_first_child().add_button.emit("clicked")
        jobs.pop()[1](test_plugin)
        assert pane.main_stack.get_visible_child_name() == "grid"
        wait_until(lambda: reload.called)
    finally:
        pane._on_destroy()


@pytest.mark.parametrize("failure", [PermissionError("denied"), OSError("disk full")])
def test_add_game_can_retry_failed_save(monkeypatch, test_plugin, failure):
    from dunamodmanager.core.config import config
    from dunamodmanager.core.events import GamePluginsChanged, GameSelected
    from dunamodmanager.gui.game_switcher.add_game_view import AddGameView

    jobs = []
    monkeypatch.setattr(
        "dunamodmanager.gui.game_switcher.add_game_view.run_in_background",
        lambda task, success, error=None: jobs.append((task, success, error)),
    )
    save = MagicMock(side_effect=[failure, None])
    monkeypatch.setattr(
        "dunamodmanager.gui.game_switcher.add_game_view.plugin_registry.save_plugin", save
    )
    save_settings = MagicMock()
    monkeypatch.setattr(config, "save_settings", save_settings)
    monkeypatch.setattr(config, "active_game_id", config.active_game_id)
    publish = MagicMock()
    monkeypatch.setattr("dunamodmanager.gui.game_switcher.add_game_view.event_bus.publish", publish)
    monkeypatch.setattr(
        "dunamodmanager.gui.utils.secondary_staging.check_and_prompt_secondary_staging", MagicMock()
    )
    on_added = MagicMock()
    on_close = MagicMock()
    window = MagicMock()
    page = AddGameView(window, window.manager, on_close, on_added)
    try:
        candidate = {"name": test_plugin.display_name, "plugin": test_plugin}
        jobs.pop()[1]([candidate])
        card = page.results_grid.get_first_child()
        card.add_button.emit("clicked")
        page.back_button.emit("clicked")
        page.close()
        on_close.assert_not_called()
        task, success, error = jobs.pop()
        with pytest.raises(type(failure)):
            task()
        error(failure)
        on_added.assert_not_called()
        save_settings.assert_not_called()
        publish.assert_not_called()
        assert page.results_grid.get_sensitive()
        assert page.back_button.get_sensitive()
        assert window.show_toast.call_count == 1

        card.add_button.emit("clicked")
        task, success, _ = jobs.pop()
        success(task())
        on_added.assert_called_once_with(test_plugin.display_name or test_plugin.game_id)
        save_settings.assert_called_once()
        assert save.call_count == 2
        assert [type(call.args[0]) for call in publish.call_args_list] == [
            GamePluginsChanged,
            GameSelected,
        ]
    finally:
        page.dispose()


def test_add_game_disposal_ignores_pending_artwork(monkeypatch):
    from dunamodmanager.gui.game_switcher.add_game_view import AddGameView

    jobs = []
    monkeypatch.setattr(
        "dunamodmanager.gui.game_switcher.add_game_view.run_in_background",
        lambda task, success, error=None: jobs.append((task, success, error)),
    )
    page = AddGameView(MagicMock(), MagicMock(), MagicMock(), MagicMock())
    jobs.pop()[1]([{"name": "Test Game", "appid": "42"}])
    card = page.results_grid.get_first_child()
    _, loaded, failed = jobs.pop()
    page.dispose()
    loaded(b"invalid image")
    failed(OSError("network unavailable"))
    assert card.artwork.picture.get_paintable() is None
    assert card.artwork.stack.get_visible_child_name() == "placeholder"


def test_add_game_unmatched_candidate_opens_game_config_create_mode(
    tmp_path: Path, monkeypatch
) -> None:
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.gui.game_switcher.add_game_view import AddGameView

    jobs = []
    monkeypatch.setattr(
        "dunamodmanager.gui.game_switcher.add_game_view.run_in_background",
        lambda task, success, error=None: jobs.append((task, success, error)),
    )
    game_dir = tmp_path / "unmatched_game"
    game_dir.mkdir()
    unmatched_plugin = BaseGamePlugin.generic()
    candidate = {
        "name": "Synthetic Unmatched Game",
        "appid": "54321",
        "path": game_dir,
        "preset_matched": False,
        "plugin": unmatched_plugin,
    }
    opened: list[tuple[Path, str | None]] = []
    window = MagicMock()
    page = AddGameView(
        window,
        window.manager,
        MagicMock(),
        MagicMock(),
        on_open_new_game=lambda path, name: opened.append((path, name)),
    )
    try:
        jobs.pop(0)[1]([candidate])
        card = page.results_grid.get_first_child()
        card.add_button.emit("clicked")
        assert opened == [(game_dir, "Synthetic Unmatched Game")]
    finally:
        page.dispose()


@pytest.mark.parametrize("has_mods", [True, False])
def test_game_switcher_manage_mods_and_switch_game_navigate_to_modlist(
    test_plugin, monkeypatch, has_mods: bool
) -> None:
    """Manage Mods, Switch to Game, and Back buttons leave game_switcher for the mod list."""
    from gi.repository import GLib

    from dunamodmanager.core.config import config
    from dunamodmanager.gui import main_window
    from dunamodmanager.gui.main_window import MainWindow

    def _drain_glib() -> None:
        while GLib.MainContext.default().pending():
            GLib.MainContext.default().iteration(False)

    manager = MagicMock()
    manager.nexus_fetch_queue = None
    manager.get_known_games.return_value = [test_plugin.game_id, "other_game"]
    sample_mod = [{"mod_uid": "c1eadddb-e1c2-5adf-9f58-198d45560e11", "title": "Test Mod"}]
    active_ids = {test_plugin.game_id, test_plugin.domain_name, test_plugin.display_name}

    def _get_local_mods(*args, **kwargs):
        gid = args[0] if args else kwargs.get("game_id")
        if has_mods and (gid is None or gid in active_ids):
            return sample_mod
        return []

    manager.get_local_mods.side_effect = _get_local_mods
    manager.db.get_installed_mod_summaries.side_effect = lambda domain: (
        sample_mod if has_mods and domain in active_ids else []
    )

    def _sync_bg(task, on_success=None, on_error=None, **_kwargs):
        try:
            res = task()
        except Exception as err:
            if on_error:
                on_error(err)
            return
        if on_success:
            on_success(res)

    monkeypatch.setattr(
        main_window, "ModManager", lambda *, defer_nexus_download_info=False: manager
    )
    monkeypatch.setattr(main_window, "run_in_background", _sync_bg)
    monkeypatch.setattr("dunamodmanager.gui.controllers.mod_sync.run_in_background", _sync_bg)
    monkeypatch.setattr("dunamodmanager.gui.game_switcher.pane.run_in_background", _sync_bg)
    monkeypatch.setattr("dunamodmanager.gui.library_pane.games_section.run_in_background", _sync_bg)
    monkeypatch.setattr(
        "dunamodmanager.gui.library_pane.management_section.run_in_background", _sync_bg
    )
    monkeypatch.setattr(config, "save_settings", lambda: None)

    win = MainWindow()
    try:
        Gtk.Widget.set_visible(win, True)
        wait_until(win.get_mapped)
        _drain_glib()
        expected_page = "list" if has_mods else "empty"
        assert win.stack.get_visible_child_name() == expected_page

        switcher_row = win.nav_list.get_row_at_index(0)
        assert switcher_row is not None
        win.nav_list.select_row(switcher_row)
        wait_until(lambda: len(win.game_switcher_pane._cards) == 2)
        assert win.stack.get_visible_child_name() == "game_switcher"

        cards_by_id = {card.game_id: card for card in win.game_switcher_pane._cards}
        assert test_plugin.game_id in cards_by_id
        assert "other_game" in cards_by_id

        # Clicking "Manage Mods" on the active game card navigates to the mod list
        active_card = cards_by_id[test_plugin.game_id]
        active_card.action_btn.emit("clicked")
        _drain_glib()
        assert win.stack.get_visible_child_name() == expected_page
        selected_row = win.nav_list.get_selected_row()
        assert getattr(selected_row, "game_id", None) == test_plugin.game_id

        # Clicking the Back button from game_switcher also returns to the mod list
        win.nav_list.select_row(switcher_row)
        _drain_glib()
        assert win.stack.get_visible_child_name() == "game_switcher"
        win.game_switcher_pane.back_btn.emit("clicked")
        _drain_glib()
        assert win.stack.get_visible_child_name() == expected_page
        selected_row = win.nav_list.get_selected_row()
        assert getattr(selected_row, "game_id", None) == test_plugin.game_id

        # Clicking "Switch to Game" on an inactive game card switches game and leaves game_switcher
        win.nav_list.select_row(switcher_row)
        _drain_glib()
        assert win.stack.get_visible_child_name() == "game_switcher"
        cards_by_id = {card.game_id: card for card in win.game_switcher_pane._cards}
        cards_by_id["other_game"].action_btn.emit("clicked")
        _drain_glib()
        assert config.active_game_id == "other_game"
        assert win.stack.get_visible_child_name() == "empty"
        selected_row = win.nav_list.get_selected_row()
        assert getattr(selected_row, "game_id", None) == "other_game"
    finally:
        win.destroy()


def test_reload_falls_back_when_active_bundled_game_is_unmanaged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deleting a bundled active game must trigger fallback even though its preset stays loaded."""
    from dunamodmanager.core.plugins.base import BaseGamePlugin

    monkeypatch.setattr(
        "dunamodmanager.gui.game_switcher.pane.run_in_background",
        lambda task, on_success, _on_error=None: on_success(task()),
    )

    mock_window = MagicMock()
    mock_window.manager = MagicMock()
    mock_window.manager.get_known_games.return_value = ["Remaining Game"]
    mock_window.manager.get_mod_counts_by_game.return_value = {}

    pane = GameSwitcherPane(window=mock_window)
    deleted_bundled = BaseGamePlugin(
        game_id="Deleted Bundled",
        domain_name="deleted_bundled",
        display_name="Deleted Bundled",
        deployment_root=None,
    )
    remaining_plugin = BaseGamePlugin(
        game_id="Remaining Game",
        domain_name="remaining_game",
        display_name="Remaining Game",
    )

    def _find_plugin(ident: str):
        if ident in ("Deleted Bundled", "deleted_bundled"):
            return deleted_bundled
        if ident in ("Remaining Game", "remaining_game"):
            return remaining_plugin
        return None

    try:
        with (
            patch("dunamodmanager.gui.game_switcher.pane.config") as mock_cfg,
            patch(
                "dunamodmanager.gui.game_switcher.pane.plugin_registry.find_plugin",
                side_effect=_find_plugin,
            ),
        ):
            mock_cfg.active_game_id = "Deleted Bundled"
            mock_cfg.get_active_game_id.return_value = "Deleted Bundled"

            pane.reload()

            assert mock_cfg.active_game_id == "Deleted Bundled"
            mock_window.on_game_selected.assert_called_once_with(
                "Remaining Game", force_reload=True
            )
    finally:
        pane._on_destroy()


def test_game_switcher_subscribes_to_game_and_plugin_events_on_ui_thread() -> None:
    """GameSelected and GamePluginsChanged subscriptions must dispatch onto the GTK UI loop."""
    from dunamodmanager.core.events import GamePluginsChanged, GameSelected, event_bus

    recorded: list[tuple[type, bool]] = []
    real_subscribe = event_bus.subscribe

    def _spy_subscribe(event_type, callback, *, dispatch_to_ui=False):
        recorded.append((event_type, dispatch_to_ui))
        return real_subscribe(event_type, callback, dispatch_to_ui=dispatch_to_ui)

    mock_window = MagicMock()
    mock_window.manager = MagicMock()
    with patch.object(event_bus, "subscribe", side_effect=_spy_subscribe):
        pane = GameSwitcherPane(window=mock_window)
    try:
        assert (GameSelected, True) in recorded
        assert (GamePluginsChanged, True) in recorded
    finally:
        pane._on_destroy()
