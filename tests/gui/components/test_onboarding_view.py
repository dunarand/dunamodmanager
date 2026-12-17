"""Unit tests for FirstRunOnboardingView, clean-state sidebar behavior, and tools visibility."""

from unittest.mock import MagicMock, patch

from gi.repository import Gtk  # type: ignore

from dunamodmanager.core.i18n import translate
from dunamodmanager.gui.library_pane.games_section import GamesSection
from dunamodmanager.gui.library_pane.tools_section import ToolsSection
from dunamodmanager.gui.views.onboarding_view import FirstRunOnboardingView
from tests.async_helpers import widget_markup_label


def test_onboarding_view_initial_state() -> None:
    mock_window = MagicMock()
    view = FirstRunOnboardingView(window=mock_window)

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


def test_onboarding_view_display_scan_results() -> None:
    mock_window = MagicMock()
    view = FirstRunOnboardingView(window=mock_window)

    synthetic_apps = [
        {"appid": "1001", "name": "Synthetic RPG", "path": "/path/to/game1"},
        {"appid": "1002", "name": "Synthetic Strategy", "path": "/path/to/game2"},
    ]

    view._display_scan_results(synthetic_apps)
    assert view.stack.get_visible_child_name() == "results"

    # Count rows in results_list
    rows: list[Gtk.Widget] = []
    child = view.results_list.get_first_child()
    while child:
        rows.append(child)
        child = child.get_next_sibling()

    assert len(rows) == 2


def test_onboarding_view_display_no_results() -> None:
    mock_window = MagicMock()
    view = FirstRunOnboardingView(window=mock_window)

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


def test_onboarding_view_result_row_uncached_thumbnail() -> None:
    mock_window = MagicMock()
    view = FirstRunOnboardingView(window=mock_window)

    app = {"appid": "555", "name": "Synthetic Game", "path": "/path/to/game"}
    with patch(
        "dunamodmanager.gui.views.onboarding_view.fetch_steam_app_thumbnail_bytes",
        return_value=None,
    ):
        row = view._create_game_result_row(app)
        assert row is not None
        assert row.get_title() == "Synthetic Game"
        assert hasattr(row, "btn_manage")
        assert isinstance(row.btn_manage, Gtk.Button)


def test_onboarding_view_scan_shows_preset_available_badges() -> None:
    mock_window = MagicMock()
    mock_window.manager.get_known_games.return_value = []
    view = FirstRunOnboardingView(window=mock_window)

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
    child = view.results_list.get_first_child()
    while child:
        rows.append(child)
        child = child.get_next_sibling()
    assert len(rows) == 2

    preset_badge = translate("ui.game_switcher.add_game_dialog.preset_badge")
    preset_subtitle = widget_markup_label(rows[0], "subtitle")
    assert preset_badge in preset_subtitle
    assert "foreground='#26a269'" in preset_subtitle
    assert "1001" in preset_subtitle

    plain_subtitle = widget_markup_label(rows[1], "subtitle")
    assert preset_badge not in plain_subtitle
    assert "None" not in plain_subtitle
    assert "/path/to/custom_game" in plain_subtitle


def test_onboarding_view_scan_error_transitions_to_no_results() -> None:
    mock_window = MagicMock()
    mock_window.manager.get_known_games.return_value = []
    view = FirstRunOnboardingView(window=mock_window)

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
