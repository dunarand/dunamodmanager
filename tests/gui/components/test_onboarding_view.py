"""Unit tests for FirstRunOnboardingView, clean-state sidebar behavior, and tools visibility."""

from unittest.mock import MagicMock, patch

import pytest
from gi.repository import Gtk  # type: ignore

from dunamodmanager.core.i18n import translate_plural
from dunamodmanager.gui.library_pane.games_section import GamesSection
from dunamodmanager.gui.library_pane.tools_section import ToolsSection
from dunamodmanager.gui.views.onboarding_view import FirstRunOnboardingView
from tests.async_helpers import find_widgets, run_in_background_sync


@pytest.fixture
def make_view(monkeypatch):
    monkeypatch.setattr(
        "dunamodmanager.gui.views.onboarding_view.run_in_background", run_in_background_sync
    )
    monkeypatch.setattr(
        "dunamodmanager.gui.views.onboarding_view.fetch_steam_app_thumbnail_bytes",
        lambda _appid: None,
    )
    views = []

    def create(window):
        view = FirstRunOnboardingView(window=window)
        views.append(view)
        return view

    yield create
    for view in views:
        view._on_destroy()


def test_onboarding_view_initial_state(make_view) -> None:
    mock_window = MagicMock()
    view = make_view(mock_window)

    assert view.stack.get_visible_child_name() == "welcome"
    assert view.stack.get_child_by_name("welcome") is not None
    assert view.stack.get_child_by_name("scanning") is not None
    assert view.stack.get_child_by_name("results") is not None
    assert view.stack.get_child_by_name("no_results") is not None

    welcome_page = view.stack.get_child_by_name("welcome")
    btn_box = welcome_page.get_child()
    assert isinstance(btn_box, Gtk.Box)
    buttons = []
    w = btn_box.get_first_child()
    while w:
        if isinstance(w, Gtk.Button):
            buttons.append(w)
        w = w.get_next_sibling()
    assert len(buttons) > 0


def test_onboarding_view_display_scan_results(make_view) -> None:
    mock_window = MagicMock()
    view = make_view(mock_window)

    synthetic_apps = [
        {"appid": "1001", "name": "Synthetic RPG", "path": "/path/to/game1"},
        {"appid": "1002", "name": "Synthetic Strategy", "path": "/path/to/game2"},
    ]

    view._display_scan_results(synthetic_apps)
    assert view.stack.get_visible_child_name() == "results"

    # Count rows in results_grid
    rows: list[Gtk.Widget] = []
    child = view.results_grid.get_first_child()
    while child:
        rows.append(child)
        child = child.get_next_sibling()

    assert len(rows) == 2


def test_onboarding_view_display_no_results(make_view) -> None:
    mock_window = MagicMock()
    view = make_view(mock_window)

    view._display_scan_results([])
    assert view.stack.get_visible_child_name() == "no_results"


def test_tools_section_set_visible() -> None:
    mock_window = MagicMock()
    tools = ToolsSection(window=mock_window)

    # Initial state is visible
    assert tools.header_row.get_visible() is True
    assert tools.dep_graph_row.get_visible() is True

    # Hide all tool rows
    tools.set_visible(False)
    assert tools.header_row.get_visible() is False
    assert tools.dep_graph_row.get_visible() is False
    assert tools.missing_deps_row.get_visible() is False
    assert tools.conflict_row.get_visible() is False
    assert tools.deploy_order_row.get_visible() is False
    assert tools.modding_tools_row.get_visible() is False
    assert tools.log_parser_row.get_visible() is False
    assert tools.troubleshooting_row.get_visible() is False

    # Reveal all tool rows
    tools.set_visible(True)
    assert tools.header_row.get_visible() is True
    assert tools.dep_graph_row.get_visible() is True
    assert tools.troubleshooting_row.get_visible() is True


def test_games_section_clean_state_without_games() -> None:
    mock_window = MagicMock()
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = []
    mock_window.manager = mock_manager

    nav_list = Gtk.ListBox()
    tools_section = ToolsSection(window=mock_window)
    tools_section.attach_to_list(nav_list)

    with patch("dunamodmanager.gui.library_pane.games_section.config") as mock_cfg:
        mock_cfg.get_active_game_id.return_value = ""
        mock_cfg.active_game_id = ""

        games_sec = GamesSection(window=mock_window, nav_list=nav_list, tools_section=tools_section)
        games_sec.refresh_game_list()

        # Tools section should be hidden
        assert tools_section.header_row.get_visible() is False
        assert tools_section.dep_graph_row.get_visible() is False

        # Verify only 1 switcher row was added to nav_list (no active game card)
        first_row = nav_list.get_first_child()
        assert first_row is not None
        assert getattr(first_row, "_is_switcher_row", False) is True
        assert getattr(first_row, "target_id", "") == "onboarding"
        assert getattr(first_row, "_is_game_row", False) is False


def test_onboarding_view_card_without_thumbnail_can_add_game(make_view) -> None:
    mock_window = MagicMock()
    view = make_view(mock_window)

    app = {"appid": "555", "name": "Synthetic Game", "path": "/path/to/game"}
    with patch(
        "dunamodmanager.gui.views.onboarding_view.fetch_steam_app_thumbnail_bytes",
        return_value=None,
    ):
        view._display_scan_results([app])
        card = view.results_grid.get_first_child()
        assert card.title_label.get_text() == app["name"]
        assert card.artwork.stack.get_visible_child_name() == "placeholder"
        with patch.object(view, "_on_manage_game_clicked") as add_game:
            card.add_button.emit("clicked")
            add_game.assert_called_once_with(app)


def test_onboarding_view_scan_shows_preset_available_badges(make_view) -> None:
    mock_window = MagicMock()
    mock_window.manager.get_known_games.return_value = []
    view = make_view(mock_window)

    discovered = [
        {
            "appid": "1001",
            "name": "Synthetic Preset Game",
            "path": "/path/to/preset_game",
            "preset_matched": True,
        },
        {
            "appid": None,
            "name": "Synthetic Custom Game",
            "path": "/path/to/custom_game",
            "preset_matched": False,
        },
    ]

    def fake_run_in_background(task, success, error=None):
        try:
            result = task()
        except Exception as exc:
            if error:
                error(exc)
            return
        success(result)

    with (
        patch(
            "dunamodmanager.gui.views.onboarding_view.run_in_background",
            side_effect=fake_run_in_background,
        ),
        patch(
            "dunamodmanager.gui.views.onboarding_view.get_discoverable_games",
            return_value=discovered,
        ) as mock_discover,
        patch(
            "dunamodmanager.gui.views.onboarding_view.fetch_steam_app_thumbnail_bytes",
            return_value=None,
        ),
    ):
        view._on_start_scan_clicked(MagicMock())

    mock_discover.assert_called_once_with(known_games=[])
    assert view.stack.get_visible_child_name() == "results"

    rows: list[Gtk.Widget] = []
    child = view.results_grid.get_first_child()
    while child:
        rows.append(child)
        child = child.get_next_sibling()
    assert len(rows) == 2

    for card, app in zip(rows, discovered, strict=True):
        assert card.get_tooltip_text() is None
        details = [
            label.get_tooltip_text()
            for label in find_widgets(card, Gtk.Label)
            if app["path"] in (label.get_tooltip_text() or "")
        ]
        assert len(details) == 1
        assert "None" not in details[0]
        if app["appid"]:
            assert app["appid"] in details[0]
        with patch.object(view, "_on_manage_game_clicked") as add_game:
            card.add_button.emit("clicked")
            add_game.assert_called_once_with(app)


def test_onboarding_view_scan_error_transitions_to_no_results(make_view) -> None:
    mock_window = MagicMock()
    mock_window.manager.get_known_games.return_value = []
    view = make_view(mock_window)

    def fake_run_in_background(task, success, error=None):
        try:
            result = task()
        except Exception as exc:
            if error:
                error(exc)
            return
        success(result)

    with (
        patch(
            "dunamodmanager.gui.views.onboarding_view.run_in_background",
            side_effect=fake_run_in_background,
        ),
        patch(
            "dunamodmanager.gui.views.onboarding_view.get_discoverable_games",
            side_effect=OSError("steam scan failed"),
        ),
    ):
        view._on_start_scan_clicked(MagicMock())

    assert view.stack.get_visible_child_name() == "no_results"


def test_onboarding_search_preserves_cards_and_hidden_metadata(make_view, monkeypatch):
    fetch = MagicMock(return_value=None)
    monkeypatch.setattr(
        "dunamodmanager.gui.views.onboarding_view.fetch_steam_app_thumbnail_bytes", fetch
    )
    view = make_view(MagicMock())
    apps = [
        {"name": "Synthetic First Game", "appid": "101", "path": "/games/first"},
        {"name": "Synthetic Second Game", "appid": "202", "path": "/games/second"},
    ]
    view._display_scan_results(apps)
    first = view.results_grid.get_first_child()
    for query in ("FIRST", "101", "/games/first"):
        view.search_entry.set_text(query)
        view._render_results()
        assert view.results_grid.get_first_child() is first
        assert first.get_next_sibling() is None
        assert view.lbl_results_count.get_text() == translate_plural(
            "ui.onboarding.found_games_count", 1
        )
    view.search_entry.set_text("missing")
    view._render_results()
    assert view.results_grid.get_first_child() is None
    assert view.empty_search.get_visible()
    assert view.lbl_results_count.get_text() == translate_plural(
        "ui.onboarding.found_games_count", 0
    )
    view.search_entry.set_text("")
    view._render_results()
    assert view.results_grid.get_first_child() is first
    assert view.lbl_results_count.get_text() == translate_plural(
        "ui.onboarding.found_games_count", 2
    )
    assert fetch.call_count == 2


def test_onboarding_rescan_discards_old_artwork_and_destroyed_results(make_view, monkeypatch):
    pending = []
    monkeypatch.setattr(
        "dunamodmanager.gui.views.onboarding_view.run_in_background",
        lambda task, success, error=None: pending.append((task, success, error)),
    )
    view = make_view(MagicMock())
    view._display_scan_results([{"name": "Old Game", "appid": "101", "path": "/games/old"}])
    old_card = view.results_grid.get_first_child()
    _, old_loaded, old_failed = pending.pop()
    view.rescan_button.emit("clicked")
    assert view.stack.get_visible_child_name() == "scanning"
    _, scan_success, _ = pending.pop()
    old_loaded(b"invalid image")
    old_failed(OSError("network unavailable"))
    assert old_card.artwork.stack.get_visible_child_name() == "placeholder"
    assert old_card.artwork.picture.get_paintable() is None
    view._on_destroy()
    scan_success([{"name": "Late Game", "appid": "202", "path": "/games/late"}])
    assert view.results_grid.get_first_child() is None


def test_onboarding_manual_icon_opens_game_config_create_mode(make_view):
    window = MagicMock()
    view = make_view(window)
    view.manual_button.emit("clicked")
    window.stack.set_visible_child_name.assert_called_once_with("game_switcher")
    window.game_switcher_pane.open_new_game_config.assert_called_once()
    _, kwargs = window.game_switcher_pane.open_new_game_config.call_args
    assert kwargs["initial_path"] is None
    assert kwargs["initial_name"] is None
    assert kwargs["return_to_view"] == "onboarding"
    assert callable(kwargs["on_created_cb"])
