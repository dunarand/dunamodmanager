"""Unit tests for DeploymentHealthPane and conflict UI indicators."""

from unittest.mock import MagicMock, patch

import pytest
from gi.repository import Adw, Gtk, Pango  # type: ignore

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.services.conflict_service import (
    CollisionType,
    DeploymentHealthReport,
    FileCollision,
)
from dunamodmanager.core.verifier import GameScanReport, ModVerificationIssue
from dunamodmanager.gui.library_pane.tools_section import ToolsSection
from dunamodmanager.gui.models import ModItem
from dunamodmanager.gui.utils.markup import safe_markup_escape
from dunamodmanager.gui.views.deployment_health_view import DeploymentHealthPane
from dunamodmanager.gui.views.status_cell import apply_status_css, bind_status_cell
from tests.async_helpers import find_widgets, run_in_background_sync


def test_tools_section_deployment_health_nav_item() -> None:
    """Test ToolsSection includes Deployment Health row and triggers activation callback."""
    mock_win = MagicMock()
    callback_called = False

    def on_open_health() -> None:
        nonlocal callback_called
        callback_called = True

    section = ToolsSection(mock_win, on_open_deployment_health=on_open_health)
    assert hasattr(section, "conflict_row")
    assert getattr(section.conflict_row, "target_id", None) == "deployment_health"
    assert not hasattr(section, "verify_row")

    # Test badge update
    assert section.conflict_badge.get_visible() is False
    section.set_conflict_badge_count(5)
    assert section.conflict_badge.get_visible() is True
    assert section.conflict_badge.get_label() == "5"

    section.set_conflict_badge_count(0)
    assert section.conflict_badge.get_visible() is False

    cb = getattr(section.conflict_row, "_action_cb", None)
    assert callable(cb)
    cb()
    assert callback_called is True


def test_deployment_health_pane_initial_unscanned_state() -> None:
    """Test initial state before running scan shows prompt and hides groups."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    pane = DeploymentHealthPane(mock_win, mock_mgr)

    assert pane._empty_page.get_visible() is True
    assert pane._empty_page.get_child() is pane._initial_scan_btn
    assert pane._filter_bar.get_visible() is False
    assert pane._collisions_group.get_visible() is False
    assert pane._variants_group.get_visible() is False
    assert pane._repairs_group.get_visible() is False


def test_deployment_health_pane_empty_state() -> None:
    """Test DeploymentHealthPane renders empty status page when no collisions or issues exist."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    pane = DeploymentHealthPane(mock_win, mock_mgr)

    health_report = DeploymentHealthReport(
        game_id="testgame",
        profile_id="default",
        physical_collisions=[],
        order_collisions=[],
        variant_collisions=[],
        checksum_mismatches=[],
        missing_links=[],
        is_healthy=True,
    )
    scan_report = GameScanReport(game_name="Test Game")

    pane._current_report = health_report
    pane._current_scan_report = scan_report
    pane._render_results()

    assert pane._empty_page.get_visible() is True
    assert pane._empty_page.get_child() is None
    assert pane._filter_bar.get_visible() is False
    assert pane._collisions_group.get_visible() is False
    assert pane._variants_group.get_visible() is False
    assert pane._repairs_group.get_visible() is False


def test_deployment_health_pane_renders_collisions_and_actions() -> None:
    """Test DeploymentHealthPane creates collision expander rows and action buttons."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    mock_mgr.db.mods.get_mod_title.side_effect = lambda g, mid: f"Mod {mid}"

    pane = DeploymentHealthPane(mock_win, mock_mgr)

    col = FileCollision(
        collision_type=CollisionType.PHYSICAL,
        rel_path="r6/scripts/test.reds",
        competing_selectors=[
            "08a14791-9e48-57c1-98f4-efb2b6df2c25",
            "7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
        ],
        competing_titles={
            "08a14791-9e48-57c1-98f4-efb2b6df2c25": "Mod 101",
            "7de77ab8-a9ad-530a-a2d0-6818cd9293c6": "Mod 102",
        },
        winning_selector="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        is_resolved=True,
    )

    health_report = DeploymentHealthReport(
        game_id="testgame",
        profile_id="default",
        physical_collisions=[col],
        order_collisions=[],
        variant_collisions=[],
        checksum_mismatches=[],
        missing_links=[],
        is_healthy=False,
    )
    scan_report = GameScanReport(game_name="Test Game")

    pane._current_report = health_report
    pane._current_scan_report = scan_report
    pane._render_results()

    assert pane._empty_page.get_visible() is False
    assert pane._collisions_group.get_visible() is True

    # Test jump to mod
    pane._on_jump_to_mod("08a14791-9e48-57c1-98f4-efb2b6df2c25")
    mock_win.select_mod_by_id.assert_called_once_with("08a14791-9e48-57c1-98f4-efb2b6df2c25")
    mock_win.stack.set_visible_child_name.assert_called_once_with("list")


def test_deployment_health_pane_filtering() -> None:
    """Test filter button switching toggles visibility of respective groups."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    pane = DeploymentHealthPane(mock_win, mock_mgr)

    col = FileCollision(
        collision_type=CollisionType.PHYSICAL,
        rel_path="r6/scripts/test.reds",
        competing_selectors=[
            "08a14791-9e48-57c1-98f4-efb2b6df2c25",
            "7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
        ],
        competing_titles={
            "08a14791-9e48-57c1-98f4-efb2b6df2c25": "Mod 101",
            "7de77ab8-a9ad-530a-a2d0-6818cd9293c6": "Mod 102",
        },
        winning_selector=None,
        is_resolved=False,
    )
    var_col = FileCollision(
        collision_type=CollisionType.VARIANT,
        rel_path="r6/tweaks/var.yaml",
        competing_selectors=["08a14791-9e48-57c1-98f4-efb2b6df2c25"],
        competing_titles={"08a14791-9e48-57c1-98f4-efb2b6df2c25": "Mod 101"},
        winning_selector=None,
        is_resolved=False,
    )

    health_report = DeploymentHealthReport(
        game_id="testgame",
        profile_id="default",
        physical_collisions=[col],
        order_collisions=[],
        variant_collisions=[var_col],
        checksum_mismatches=[],
        missing_links=[],
        is_healthy=False,
    )
    scan_report = GameScanReport(
        game_name="Test Game",
        issues_by_mod={
            "08a14791-9e48-57c1-98f4-efb2b6df2c25": [
                ModVerificationIssue(
                    mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
                    title="Mod 101",
                    file_name="m101.zip",
                    issue_type="missing_file",
                    detail="File missing",
                    rel_path="bin/x64/test.dll",
                )
            ]
        },
        mod_titles={"08a14791-9e48-57c1-98f4-efb2b6df2c25": "Mod 101"},
        mod_files={"08a14791-9e48-57c1-98f4-efb2b6df2c25": "m101.zip"},
    )

    pane._current_report = health_report
    pane._current_scan_report = scan_report
    pane._render_results()

    # Filter: All
    pane._set_filter("all")
    assert pane._collisions_group.get_visible() is True
    assert pane._variants_group.get_visible() is True
    assert pane._repairs_group.get_visible() is True

    # Filter: Collisions
    pane._set_filter("collisions")
    assert pane._collisions_group.get_visible() is True
    assert pane._variants_group.get_visible() is False
    assert pane._repairs_group.get_visible() is False

    # Filter: Variants
    pane._set_filter("variants")
    assert pane._collisions_group.get_visible() is False
    assert pane._variants_group.get_visible() is True
    assert pane._repairs_group.get_visible() is False

    # Filter: Repairs
    pane._set_filter("repairs")
    assert pane._collisions_group.get_visible() is False
    assert pane._variants_group.get_visible() is False
    assert pane._repairs_group.get_visible() is True


def test_status_cell_conflict_warning() -> None:
    """Test status cell renders warning glyph and class when mod has a collision."""
    btn = Gtk.Button()
    apply_status_css(btn, ModStatus.ENABLED, needs_repair=False, has_conflict=False)
    assert "mod-status-enabled" in btn.get_css_classes()

    apply_status_css(btn, ModStatus.ENABLED, needs_repair=False, has_conflict=True)
    assert "mod-status-warning" in btn.get_css_classes()

    # Test ModItem properties and bind_status_cell
    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod 101",
        status=ModStatus.ENABLED,
    )
    item.has_conflict = True
    item.conflict_tooltip = "File collision with Mod 102"

    list_item = MagicMock()
    wrapper = Gtk.Box()
    split_btn = Adw.SplitButton()
    wrapper.append(split_btn)
    list_item.get_child.return_value = wrapper
    list_item.get_item.return_value = item

    bind_status_cell(MagicMock(), list_item)

    assert "mod-status-warning" in split_btn.get_css_classes()
    assert split_btn.get_tooltip_text() == "File collision with Mod 102"


def test_deployment_health_pane_tools_banner() -> None:
    """Test tools group banner button navigates to modding tools pane."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    pane = DeploymentHealthPane(mock_win, mock_mgr)

    assert hasattr(pane, "_tools_group")
    assert hasattr(pane, "_bisector_row")
    assert hasattr(pane, "_bisector_btn")
    assert pane._bisector_btn.get_tooltip_text() is not None
    assert len(pane._bisector_btn.get_tooltip_text()) > 0
    pane._on_open_modding_tools()

    mock_win.stack.set_visible_child_name.assert_called_once_with("modding_tools")
    mock_win.modding_tools_pane.load_tools.assert_called_once()


def test_deployment_health_pane_run_conflict_bisector() -> None:
    """Test conflict bisector action button navigates to troubleshooting pane in conflict mode."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    mock_mgr.config.get_active_game_id.return_value = "synthetic_game"
    pane = DeploymentHealthPane(mock_win, mock_mgr)

    pane._on_run_conflict_bisector()

    mock_win.stack.set_visible_child_name.assert_called_once_with("troubleshoot")
    mock_win.troubleshoot_pane.start_bisection_flow.assert_called_once_with(
        mode="conflict", game_id="synthetic_game"
    )


def test_deployment_health_pane_repair_all() -> None:
    """Test clicking Repair All invokes repair_mods_batch and updates rows in-place."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    mock_mgr.config.get_active_game_id.return_value = "testgame"
    mock_mgr.repair_mods_batch.return_value = ["08a14791-9e48-57c1-98f4-efb2b6df2c25"]

    pane = DeploymentHealthPane(mock_win, mock_mgr)
    pane._current_scan_report = GameScanReport(
        game_name="Test Game",
        issues_by_mod={"08a14791-9e48-57c1-98f4-efb2b6df2c25": [MagicMock()]},
    )

    with patch(
        "dunamodmanager.gui.views.deployment_health_view.run_in_background",
        side_effect=lambda task, on_success, on_error: on_success(task()),
    ):
        pane._on_repair_all()
        mock_mgr.repair_mods_batch.assert_called_once_with(
            "testgame", ["08a14791-9e48-57c1-98f4-efb2b6df2c25"]
        )
        assert "08a14791-9e48-57c1-98f4-efb2b6df2c25" not in pane._current_scan_report.issues_by_mod


@pytest.mark.parametrize(
    "mod_issue_type",
    [
        "missing_staging",
        "empty_staging",
        "missing_deployment_root",
        "manifest_unreadable",
        "unsupported_strategy",
        "invalid_file_type",
    ],
)
def test_deployment_health_repairs_and_ignores_only_the_target_mod(mod_issue_type: str) -> None:
    game_id = "test_game"
    titles = ["Mod <One> & Co", "Mod <Two> & Co", "Mod Three", "Mod Four"]
    items = [
        ModItem(mod_uid=f"00000000-0000-4000-8000-{index:012d}", title=title)
        for index, title in enumerate(titles, 1)
    ]
    first, second, third, fourth = items
    paths = ["mods/<loose & file>/bad\x00name.txt", "", "three.bin", "four.bin"]
    report = GameScanReport(
        game_name=game_id,
        total_enabled=len(items),
        mod_titles={item.mod_uid: item.title for item in items},
        issues_by_mod={
            item.mod_uid: [
                ModVerificationIssue(
                    mod_uid=item.mod_uid,
                    title=item.title,
                    file_name=f"{index}.zip",
                    issue_type="missing_symlink" if path else mod_issue_type,
                    detail="Missing link",
                    rel_path=path,
                )
            ]
            for index, (item, path) in enumerate(zip(items, paths, strict=True))
        },
    )
    mock_win = MagicMock()
    mock_win.list_store.get_n_items.return_value = len(items)
    mock_win.list_store.get_item.side_effect = items.__getitem__
    mock_mgr = MagicMock()
    mock_mgr.db.profiles.get_active_profile.return_value = None
    mock_mgr.conflict_service.scan_for_collisions.return_value = DeploymentHealthReport(
        game_id=game_id,
        profile_id="default",
        physical_collisions=[],
        variant_collisions=[],
        order_collisions=[],
        checksum_mismatches=[],
        missing_links=[],
        is_healthy=True,
    )
    mock_mgr.repair_mod.side_effect = [False, True]
    mock_mgr.repair_mods_batch.return_value = [third.mod_uid]
    pane = DeploymentHealthPane(mock_win, mock_mgr)
    pane.on_game_changed(game_id)

    def click_row_action(row: Adw.ActionRow, key: str) -> None:
        button = next(
            button
            for button in find_widgets(row, Gtk.Button)
            if button.get_tooltip_text() == translate(key)
        )
        assert button.get_sensitive()
        button.emit("clicked")

    try:
        with patch(
            "dunamodmanager.gui.views.deployment_health_view.run_in_background",
            side_effect=run_in_background_sync,
        ):
            pane.run_scan(preloaded_scan_report=report)
            assert all(item.needs_repair for item in items)
            assert len(pane._repair_rows) == len(items)
            assert pane._repair_all_btn.get_visible()
            mock_mgr.repair_mod.assert_not_called()
            mock_mgr.ignore_mod_repair.assert_not_called()

            from tests.async_helpers import widget_markup_label

            first_row, second_row, _, fourth_row = pane._repair_rows
            _, _, parsed_path, _ = Pango.parse_markup(
                widget_markup_label(first_row, "title"), -1, "\0"
            )
            _, _, parsed_byline, _ = Pango.parse_markup(
                widget_markup_label(first_row, "subtitle"), -1, "\0"
            )
            assert parsed_path == "mods/<loose & file>/bad\ufffdname.txt"
            assert parsed_byline.startswith(first.title)
            _, _, parsed_title, _ = Pango.parse_markup(
                widget_markup_label(second_row, "title"), -1, "\0"
            )
            assert parsed_title == second.title
            assert second_row.get_subtitle() == translate(
                f"ui.deployment_health.issue_{mod_issue_type}"
            )

            click_row_action(first_row, "ui.deployment_health.repair_tooltip")
            assert first.needs_repair and first_row in pane._repair_rows
            click_row_action(first_row, "ui.deployment_health.repair_tooltip")
            mock_mgr.repair_mod.assert_called_with(game_id, first.mod_uid, first.title)
            assert not first.needs_repair and first_row not in pane._repair_rows
            assert second.needs_repair and third.needs_repair and fourth.needs_repair

            click_row_action(second_row, "ui.deployment_health.ignore_tooltip")
            mock_mgr.ignore_mod_repair.assert_called_once_with(
                game_id, second.mod_uid, ignored=True
            )
            assert not second.needs_repair and second_row not in pane._repair_rows
            assert third.needs_repair and fourth.needs_repair

            pane._repair_all_btn.emit("clicked")
            mock_mgr.repair_mods_batch.assert_called_once_with(
                game_id, [third.mod_uid, fourth.mod_uid]
            )
            assert not third.needs_repair and fourth.needs_repair
            assert pane._repair_rows == [fourth_row]
            assert pane._repair_all_btn.get_visible()
    finally:
        pane._on_destroy()


def test_deployment_health_pane_disable_competing_mod() -> None:
    """Test disabling a competing mod calls manager.disable_mod and triggers scan."""
    mock_win = MagicMock(spec=[])
    mock_mgr = MagicMock()
    mock_mgr.config.get_active_game_id.return_value = "testgame"

    pane = DeploymentHealthPane(mock_win, mock_mgr)

    with (
        patch(
            "dunamodmanager.gui.views.deployment_health_view.run_in_background",
            side_effect=lambda task, on_success, on_error: on_success(task()),
        ),
        patch.object(pane, "run_scan") as mock_scan,
    ):
        pane._on_disable_mod("7de77ab8-a9ad-530a-a2d0-6818cd9293c6", "Mod 102")

        mock_mgr.disable_mod.assert_called_once_with(
            "testgame", "7de77ab8-a9ad-530a-a2d0-6818cd9293c6", "Mod 102", ""
        )
        mock_scan.assert_called_once()


def test_deployment_health_scan_preloads_missing_titles_for_rendering() -> None:
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    mock_mgr.config.get_active_game_id.return_value = "test_game"
    pane = DeploymentHealthPane(mock_win, mock_mgr)
    preloaded_scan = GameScanReport(game_name="test_game")
    collision = FileCollision(
        rel_path="mods/example.txt",
        collision_type=CollisionType.PHYSICAL,
        competing_selectors=["first_uid", "second_uid"],
        competing_titles={"first_uid": "First Mod"},
        winning_selector=None,
        is_resolved=False,
    )
    mock_mgr.conflict_service.scan_for_collisions.return_value = DeploymentHealthReport(
        game_id="test_game",
        profile_id="default",
        physical_collisions=[collision],
        order_collisions=[],
        variant_collisions=[],
        checksum_mismatches=[],
        missing_links=[],
        is_healthy=False,
    )
    get_title = mock_mgr.db.mods.get_mod_title
    get_title.return_value = "Second Mod"

    try:
        with (
            patch("dunamodmanager.gui.views.deployment_health_view.run_in_background") as dispatch,
            patch(
                "dunamodmanager.gui.views.deployment_health_view.verify_game_deployment"
            ) as verify,
        ):
            pane.run_scan(preloaded_scan_report=preloaded_scan)
            task, complete, _ = dispatch.call_args.args
            get_title.assert_not_called()

            result = task()
            verify.assert_not_called()
            get_title.assert_called_once_with("test_game", "second_uid")
            get_title.reset_mock()

            complete(result)
            assert pane._current_scan_report is preloaded_scan
            assert "First Mod" in pane._collision_rows[0].get_title()
            assert "Second Mod" in pane._collision_rows[0].get_title()
            get_title.assert_not_called()
    finally:
        pane._on_destroy()
        pane.run_dispose()


def test_main_window_open_deployment_health_does_not_trigger_scan(test_plugin) -> None:
    """Opening a current health view switches the real stack without a redundant scan."""
    from dunamodmanager.gui.main_window import MainWindow

    win = MainWindow()
    try:
        pane = win.deployment_health_pane
        pane._needs_refresh = False
        pane._needs_game_refresh = False
        with patch.object(pane, "run_scan") as scan:
            win.open_deployment_health()
            assert win.stack.get_visible_child_name() == "deployment_health"
            scan.assert_not_called()
    finally:
        win.destroy()


def test_deployment_health_rescan_clears_rows_without_duplication() -> None:
    """Test that repeated _render_results calls cleanly clear previous rows without duplicating."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    pane = DeploymentHealthPane(mock_win, mock_mgr)

    col = FileCollision(
        collision_type=CollisionType.PHYSICAL,
        rel_path="r6/scripts/test.reds",
        competing_selectors=[
            "08a14791-9e48-57c1-98f4-efb2b6df2c25",
            "7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
        ],
        competing_titles={
            "08a14791-9e48-57c1-98f4-efb2b6df2c25": "Mod 101",
            "7de77ab8-a9ad-530a-a2d0-6818cd9293c6": "Mod 102",
        },
        winning_selector=None,
        is_resolved=False,
    )
    pane._current_report = DeploymentHealthReport(
        game_id="testgame",
        profile_id="default",
        physical_collisions=[col],
        order_collisions=[],
        variant_collisions=[],
        checksum_mismatches=[],
        missing_links=[],
        is_healthy=False,
    )
    pane._current_scan_report = GameScanReport(game_name="Test Game")

    # First render
    pane._render_results()
    assert len(pane._collision_rows) == 1

    # Second render should replace, not accumulate
    pane._render_results()
    assert len(pane._collision_rows) == 1

    # Third render
    pane._render_results()
    assert len(pane._collision_rows) == 1


def test_deployment_health_in_place_winner_update() -> None:
    """Test that setting a winner updates row widgets in-place without a full rescan."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    mock_mgr.conflict_service.resolve_winner.return_value = "08a14791-9e48-57c1-98f4-efb2b6df2c25"
    pane = DeploymentHealthPane(mock_win, mock_mgr)

    col = FileCollision(
        collision_type=CollisionType.PHYSICAL,
        rel_path="r6/scripts/test.reds",
        competing_selectors=[
            "08a14791-9e48-57c1-98f4-efb2b6df2c25",
            "7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
        ],
        competing_titles={
            "08a14791-9e48-57c1-98f4-efb2b6df2c25": "Mod 101",
            "7de77ab8-a9ad-530a-a2d0-6818cd9293c6": "Mod 102",
        },
        winning_selector=None,
        is_resolved=False,
    )
    pane._current_report = DeploymentHealthReport(
        game_id="testgame",
        profile_id="default",
        physical_collisions=[col],
        order_collisions=[],
        variant_collisions=[],
        checksum_mismatches=[],
        missing_links=[],
        is_healthy=False,
    )
    pane._current_scan_report = GameScanReport(game_name="Test Game")
    pane._render_results()

    row = pane._collision_row_map[col.rel_path]
    indicator = row._action_box.get_first_child()
    assert indicator is not None
    assert indicator.has_css_class("error")
    assert indicator.get_last_child().get_text() == "Unresolved"

    # In-place winner update
    pane._update_after_winner_resolved(
        "08a14791-9e48-57c1-98f4-efb2b6df2c25", "7de77ab8-a9ad-530a-a2d0-6818cd9293c6"
    )

    assert col.is_resolved is True
    assert col.winning_selector == "08a14791-9e48-57c1-98f4-efb2b6df2c25"
    resolved_indicator = row._action_box.get_first_child()
    assert resolved_indicator is not None
    assert resolved_indicator.has_css_class("success")
    assert resolved_indicator.get_last_child().get_text() == "Mod 101"


def test_deployment_health_set_winner_for_group_resolves_titles() -> None:
    """Test that setting a winner for a group resolves titles cleanly without missing methods."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    mock_mgr.config.get_active_game_id.return_value = "testgame"
    mock_mgr.db.mods.get_mod_title.side_effect = lambda g, mid: f"Mod {mid}"
    pane = DeploymentHealthPane(mock_win, mock_mgr)
    pane._current_report = DeploymentHealthReport(
        game_id="testgame",
        profile_id="default",
        physical_collisions=[],
        order_collisions=[],
        variant_collisions=[],
        checksum_mismatches=[],
        missing_links=[],
        is_healthy=True,
    )

    with patch(
        "dunamodmanager.gui.views.deployment_health_view.run_in_background",
        side_effect=lambda task, on_success, on_error: on_success(task()),
    ):
        pane._on_set_winner_for_group(
            ["08a14791-9e48-57c1-98f4-efb2b6df2c25", "7de77ab8-a9ad-530a-a2d0-6818cd9293c6"],
            "08a14791-9e48-57c1-98f4-efb2b6df2c25",
        )

        mock_mgr.conflict_service.apply_conflict_resolution.assert_called_once()
        call_kwargs = mock_mgr.conflict_service.apply_conflict_resolution.call_args.kwargs
        assert call_kwargs["dominant_id"] == "08a14791-9e48-57c1-98f4-efb2b6df2c25"
        assert call_kwargs["competing_selectors"] == [
            "08a14791-9e48-57c1-98f4-efb2b6df2c25",
            "7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
        ]


def test_deployment_health_variant_section_description() -> None:
    """Test that variant warnings section has an explanatory description subtitle."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    pane = DeploymentHealthPane(mock_win, mock_mgr)
    desc = pane._variants_group.get_description()
    assert desc is not None
    assert "mutually exclusive" in desc.lower()


def test_deployment_health_repairs_section_header_and_description() -> None:
    """Test repairs section description and title with ampersand renders without blanking."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    pane = DeploymentHealthPane(mock_win, mock_mgr)
    from tests.async_helpers import widget_markup_label

    pane._repairs_group.set_title(safe_markup_escape("Deployment Integrity & Repairs (5)"))
    assert "Deployment Integrity &amp; Repairs" in widget_markup_label(pane._repairs_group, "title")
    assert pane._repairs_group.get_description() is not None


def test_deployment_health_collapsible_sections() -> None:
    """Test clicking section toggle button collapses and expands rows."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    pane = DeploymentHealthPane(mock_win, mock_mgr)

    col = FileCollision(
        collision_type=CollisionType.PHYSICAL,
        rel_path="r6/scripts/test.reds",
        competing_selectors=[
            "08a14791-9e48-57c1-98f4-efb2b6df2c25",
            "7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
        ],
        competing_titles={
            "08a14791-9e48-57c1-98f4-efb2b6df2c25": "Mod 101",
            "7de77ab8-a9ad-530a-a2d0-6818cd9293c6": "Mod 102",
        },
        winning_selector=None,
        is_resolved=False,
    )
    pane._current_report = DeploymentHealthReport(
        game_id="testgame",
        profile_id="default",
        physical_collisions=[col],
        order_collisions=[],
        variant_collisions=[],
        checksum_mismatches=[],
        missing_links=[],
        is_healthy=False,
    )
    pane._current_scan_report = GameScanReport(game_name="Test Game")
    pane._render_results()

    row = pane._collision_rows[0]
    assert row.get_visible() is True

    # Collapse collisions
    pane._toggle_section("collisions")
    assert row.get_visible() is False
    assert pane._collisions_expanded is False

    # Expand collisions again
    pane._toggle_section("collisions")
    assert row.get_visible() is True
    assert pane._collisions_expanded is True


def test_deployment_health_mod_grouped_variant_warnings() -> None:
    """Test that multiple variant collisions for the same mod are grouped into one expander row."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    pane = DeploymentHealthPane(mock_win, mock_mgr)

    var1 = FileCollision(
        collision_type=CollisionType.VARIANT,
        rel_path="archive/pc/mod/sample_ex_color.archive",
        competing_selectors=["14213"],
        competing_titles={"14213": "Sample Vehicle"},
        winning_selector=None,
        is_resolved=False,
    )
    var2 = FileCollision(
        collision_type=CollisionType.VARIANT,
        rel_path="archive/pc/mod/sample_in_color.archive",
        competing_selectors=["14213"],
        competing_titles={"14213": "Sample Vehicle"},
        winning_selector=None,
        is_resolved=False,
    )
    pane._current_report = DeploymentHealthReport(
        game_id="testgame",
        profile_id="default",
        physical_collisions=[],
        order_collisions=[],
        variant_collisions=[var1, var2],
        checksum_mismatches=[],
        missing_links=[],
        is_healthy=False,
    )
    pane._current_scan_report = GameScanReport(game_name="Test Game")
    pane._render_results()

    # Should have 1 grouped row for mod 14213, not 2 separate rows
    assert len(pane._variant_rows) == 1
    row = pane._variant_rows[0]
    assert "Sample Vehicle" in (row.get_title() or "")
    assert "2" in (row.get_subtitle() or "")


def test_deployment_health_jump_to_mod_files_tab() -> None:
    """Test jump to mod with tab='files' switches mod_details to files tab."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    pane = DeploymentHealthPane(mock_win, mock_mgr)
    pane._on_jump_to_mod("14213", tab="files")
    mock_win.select_mod_by_id.assert_called_once_with("14213")
    mock_win.mod_details.view_stack.set_visible_child_name.assert_called_once_with("files")


def test_deployment_health_collisions_description() -> None:
    """Test collisions section description is present and informative."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    pane = DeploymentHealthPane(mock_win, mock_mgr)
    desc = pane._collisions_group.get_description()
    assert desc is not None
    assert len(desc) > 0


def test_deployment_health_selects_the_other_conflict_winner() -> None:
    """Choosing the other winner updates the existing resolved conflict row."""
    mock_win = MagicMock()
    mock_win.list_store.get_n_items.return_value = 0
    mock_mgr = MagicMock()
    mock_mgr.db.profiles.get_active_profile.return_value = None
    new_winner = "08a14791-9e48-57c1-98f4-efb2b6df2c25"
    old_winner = "7de77ab8-a9ad-530a-a2d0-6818cd9293c6"
    col = FileCollision(
        collision_type=CollisionType.PHYSICAL,
        rel_path="archive/pc/mod/test.archive",
        competing_selectors=[new_winner, old_winner],
        competing_titles={new_winner: "Mod A", old_winner: "Mod B"},
        winning_selector=old_winner,
        is_resolved=True,
    )
    mock_mgr.conflict_service.scan_for_collisions.return_value = DeploymentHealthReport(
        game_id="testgame",
        profile_id="default",
        physical_collisions=[col],
        order_collisions=[],
        variant_collisions=[],
        checksum_mismatches=[],
        missing_links=[],
        is_healthy=False,
    )
    mock_mgr.conflict_service.resolve_winner.return_value = new_winner
    pane = DeploymentHealthPane(mock_win, mock_mgr)
    pane.on_game_changed("testgame")

    def description(winner):
        return translate("ui.deployment_health.desc_deployed", winning_mod=winner)

    try:
        with patch(
            "dunamodmanager.gui.views.deployment_health_view.run_in_background",
            side_effect=run_in_background_sync,
        ):
            pane.run_scan(preloaded_scan_report=GameScanReport(game_name="Test Game"))
            (row,) = [
                row
                for row in find_widgets(pane, Adw.ExpanderRow)
                if col.rel_path in {label.get_text() for label in find_widgets(row, Gtk.Label)}
            ]
            row.set_expanded(True)
            assert description("Mod B") in {
                label.get_text() for label in find_widgets(row, Gtk.Label)
            }
            (set_winner,) = [
                button
                for button in find_widgets(row, Gtk.Button)
                if translate("ui.deployment_health.btn_set_winner")
                in {label.get_text() for label in find_widgets(button, Gtk.Label)}
            ]
            set_winner.emit("clicked")

        mock_mgr.conflict_service.apply_conflict_resolution.assert_called_once()
        call_kwargs = mock_mgr.conflict_service.apply_conflict_resolution.call_args.kwargs
        assert call_kwargs["dominant_id"] == new_winner
        assert call_kwargs["competing_selectors"] == [new_winner, old_winner]
        assert col.winning_selector == new_winner
        assert row.is_ancestor(pane)
        assert description("Mod A") in {label.get_text() for label in find_widgets(row, Gtk.Label)}
    finally:
        pane._on_destroy()


def test_deployment_health_updates_library_mod_repair_status() -> None:
    """Test updating needs_repair flag on ModItems in MainWindow list_store."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()

    item1 = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod One",
    )
    item2 = ModItem(
        mod_uid="7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
        source="nexus",
        provider_mod_id="102",
        title="Mod Two",
    )
    item1.needs_repair = False
    item2.needs_repair = False

    items = [item1, item2]
    list_store = MagicMock()
    list_store.get_n_items.return_value = len(items)
    list_store.get_item.side_effect = lambda idx: items[idx]
    mock_win.list_store = list_store

    pane = DeploymentHealthPane(mock_win, mock_mgr)

    # 1. Update with issues for mod 101
    pane._update_mod_repair_status_in_library(
        issues_map={"08a14791-9e48-57c1-98f4-efb2b6df2c25": ["dummy_issue"]}
    )
    assert item1.needs_repair is True
    assert item2.needs_repair is False
    assert mock_win._refresh_item_inplace.call_count == 1

    # 2. Mark mod 101 repaired
    mock_win._refresh_item_inplace.reset_mock()
    pane._mark_mod_repaired_in_library("08a14791-9e48-57c1-98f4-efb2b6df2c25")
    assert item1.needs_repair is False
    assert mock_win._refresh_item_inplace.call_count == 1


def test_deployment_health_mod_grouped_physical_collisions() -> None:
    """Test multiple colliding files between same mods produce single grouped row."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    pane = DeploymentHealthPane(mock_win, mock_mgr)

    col1 = FileCollision(
        collision_type=CollisionType.PHYSICAL,
        rel_path="r6/scripts/test1.reds",
        competing_selectors=["5091", "3266eca9-c265-4808-bc53-9e83515feea7"],
        competing_titles={
            "5091": "Anti-Theft",
            "3266eca9-c265-4808-bc53-9e83515feea7": "Custom Hacking",
        },
        winning_selector=None,
        is_resolved=False,
    )
    col2 = FileCollision(
        collision_type=CollisionType.PHYSICAL,
        rel_path="r6/scripts/test2.reds",
        competing_selectors=["5091", "3266eca9-c265-4808-bc53-9e83515feea7"],
        competing_titles={
            "5091": "Anti-Theft",
            "3266eca9-c265-4808-bc53-9e83515feea7": "Custom Hacking",
        },
        winning_selector=None,
        is_resolved=False,
    )
    pane._current_report = DeploymentHealthReport(
        game_id="testgame",
        profile_id="default",
        physical_collisions=[col1, col2],
        order_collisions=[],
        variant_collisions=[],
        checksum_mismatches=[],
        missing_links=[],
        is_healthy=False,
    )
    pane._current_scan_report = GameScanReport(game_name="Test Game")
    pane._render_results()

    # Both colliding files should be grouped into 1 row
    assert len(pane._collision_rows) == 1
    row = pane._collision_rows[0]
    assert "Anti-Theft" in (row.get_title() or "")
    assert "Custom Hacking" in (row.get_title() or "")
    assert "2" in (row.get_subtitle() or "")


def test_deployment_health_disable_mod_delegates_to_window() -> None:
    """Test clicking disable delegates to window.on_disable_mod."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    pane = DeploymentHealthPane(mock_win, mock_mgr)
    pane._on_disable_mod("3266eca9-c265-4808-bc53-9e83515feea7", "Custom Hacking")
    mock_win.on_disable_mod.assert_called_once()


def test_deployment_health_progressive_batch_loading() -> None:
    """Test that large collision lists load progressively in idle chunks."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    pane = DeploymentHealthPane(mock_win, mock_mgr)

    # Verify redundant SizeGroups are removed
    assert not hasattr(pane, "_collision_badge_sg")
    assert not hasattr(pane, "_collision_action_sg")

    collisions = [
        FileCollision(
            collision_type=CollisionType.PHYSICAL,
            rel_path=f"archive/pc/mod/col_{i}.archive",
            competing_selectors=[f"mod_{i}_a", f"mod_{i}_b"],
            competing_titles={f"mod_{i}_a": f"Mod A {i}", f"mod_{i}_b": f"Mod B {i}"},
            winning_selector=f"mod_{i}_a",
            is_resolved=False,
        )
        for i in range(35)
    ]
    report = DeploymentHealthReport(
        game_id="test_game",
        profile_id="default",
        physical_collisions=collisions,
        order_collisions=[],
        variant_collisions=[],
        checksum_mismatches=[],
        missing_links=[],
        is_healthy=False,
    )
    pane._current_report = report
    pane._current_scan_report = GameScanReport(game_name="test_game")
    pane._render_results()

    # Initial chunk should render immediately without blocking
    assert len(pane._collision_rows) == pane.INITIAL_RENDER_CHUNK
    assert pane._progressive_load_source_id != 0

    # Pump GLib loop to complete remaining progressive idle batches
    from tests.async_helpers import wait_until

    wait_until(lambda: pane._progressive_load_source_id == 0)

    assert len(pane._collision_rows) == 35
    assert pane._progressive_load_source_id == 0

    # Test cancellation on reset
    pane._reset_to_initial()
    assert pane._progressive_load_source_id == 0
    pane._on_destroy()


def test_deployment_health_badge_count_resolved_collisions_and_repairs() -> None:
    """Deployment Health badge should count only genuine unresolved issues and pending repairs."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    pane = DeploymentHealthPane(mock_win, mock_mgr)

    # 5 resolved physical collisions
    resolved_physical = [
        FileCollision(
            collision_type=CollisionType.PHYSICAL,
            rel_path=f"file_phys_{i}.dat",
            competing_selectors=[f"m_{i}_a", f"m_{i}_b"],
            competing_titles={f"m_{i}_a": "A", f"m_{i}_b": "B"},
            winning_selector=f"m_{i}_a",
            is_resolved=True,
        )
        for i in range(5)
    ]

    # 5 resolved variant collisions
    resolved_variants = [
        FileCollision(
            collision_type=CollisionType.VARIANT,
            rel_path=f"file_var_{i}.dat",
            competing_selectors=[f"m_var_{i}::A", f"m_var_{i}::B"],
            competing_titles={f"m_var_{i}::A": "Var A", f"m_var_{i}::B": "Var B"},
            winning_selector=f"m_var_{i}::A",
            is_resolved=True,
        )
        for i in range(5)
    ]

    report = DeploymentHealthReport(
        game_id="test_game",
        profile_id="default",
        physical_collisions=resolved_physical,
        order_collisions=[],
        variant_collisions=resolved_variants,
        checksum_mismatches=[],
        missing_links=[],
        is_healthy=True,
    )

    # 1 genuine repair issue pending
    scan_report = GameScanReport(game_name="test_game")
    scan_report.issues_by_mod = {
        "fb5632ce-049d-5b0e-9e07-b9497678afb7": [
            ModVerificationIssue(
                mod_uid="fb5632ce-049d-5b0e-9e07-b9497678afb7",
                title="Mod Broken",
                file_name="mod_broken.zip",
                issue_type="missing_file",
                detail="File missing on disk",
                rel_path="bin/x64/broken.dll",
            )
        ]
    }

    pane._current_report = report
    pane._current_scan_report = scan_report
    pane._render_results()

    # The unresolved count must be strictly 1
    # (0 unresolved physical + 0 unresolved variant + 1 repair)
    assert pane._get_unresolved_issue_count() == 1
    # In-place winner update of another collision (e.g. resolving a pending collision)
    mock_win.update_conflict_badge.reset_mock()
    pane._update_counts_and_visibility()
    mock_win.update_conflict_badge.assert_called_with(1)

    # When mod repair is removed/resolved, badge updates to 0
    pane._remove_repair_rows_for_mod("fb5632ce-049d-5b0e-9e07-b9497678afb7")
    assert pane._get_unresolved_issue_count() == 0
    mock_win.update_conflict_badge.assert_called_with(0)
    pane._on_destroy()


def test_deployment_health_prevents_reentrant_scans_and_debounces_status_changes() -> None:
    """DeploymentHealthPane must not start overlapping scans and must debounce status changes."""
    mock_win = MagicMock()
    mock_win.stack.get_visible_child_name.return_value = "deployment_health"
    mock_mgr = MagicMock()
    mock_mgr.config.get_active_game_id.return_value = "test_game"

    pane = DeploymentHealthPane(mock_win, mock_mgr)
    pane._current_report = MagicMock()

    # 1. _is_scanning guard
    pane._is_scanning = True
    with patch("dunamodmanager.gui.views.deployment_health_view.run_in_background") as mock_bg:
        pane.run_scan()
        mock_bg.assert_not_called()
    pane._is_scanning = False

    # 2. Debouncing of _on_mod_status_changed
    pane._status_debounce.delay_ms = 10
    with patch.object(pane, "run_scan") as mock_scan:
        pane._on_mod_status_changed()
        pane._on_mod_status_changed()
        pane._on_mod_status_changed()
        mock_scan.assert_not_called()
        from tests.async_helpers import wait_until

        wait_until(lambda: mock_scan.call_count == 1)
        assert mock_scan.call_count == 1

    # 3. Defers refresh when not visible on stack
    mock_win.stack.get_visible_child_name.return_value = "library"
    pane._needs_refresh = False
    pane._on_mod_status_changed()
    assert pane._needs_refresh is True

    # 4. Opening deployment health triggers deferred refresh
    from dunamodmanager.gui.main_window import MainWindow

    win = MagicMock(spec=MainWindow)
    win.stack = MagicMock()
    win.deployment_health_pane = pane
    MainWindow.open_deployment_health(win)
    assert pane._needs_refresh is False
    pane._on_destroy()


def test_deployment_health_pane_row_alignment_invariants() -> None:
    """Deployment health collision and variant rows must adhere to column alignment invariants."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    mock_mgr.config.get_active_game_id.return_value = "test_game"
    mock_mgr.db.mods.get_mod_title.side_effect = lambda g, mid: f"Mod {mid}"

    pane = DeploymentHealthPane(mock_win, mock_mgr)

    col1 = FileCollision(
        collision_type=CollisionType.PHYSICAL,
        rel_path="r6/scripts/test1.reds",
        competing_selectors=[
            "08a14791-9e48-57c1-98f4-efb2b6df2c25",
            "7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
        ],
        competing_titles={
            "08a14791-9e48-57c1-98f4-efb2b6df2c25": "Mod 101",
            "7de77ab8-a9ad-530a-a2d0-6818cd9293c6": "Mod 102",
        },
        winning_selector="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        is_resolved=True,
    )
    col2 = FileCollision(
        collision_type=CollisionType.PHYSICAL,
        rel_path="r6/scripts/test2.reds",
        competing_selectors=[
            "08a14791-9e48-57c1-98f4-efb2b6df2c25",
            "7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
            "103",
        ],
        competing_titles={
            "08a14791-9e48-57c1-98f4-efb2b6df2c25": "Mod 101",
            "7de77ab8-a9ad-530a-a2d0-6818cd9293c6": "Mod 102",
            "103": "Mod 103",
        },
        winning_selector=None,
        is_resolved=False,
    )
    var_col = FileCollision(
        collision_type=CollisionType.VARIANT,
        rel_path="r6/tweaks/variant.yaml",
        competing_selectors=["101::opt1", "101::opt2"],
        competing_titles={"101::opt1": "Opt 1", "101::opt2": "Opt 2"},
        winning_selector="101::opt1",
        is_resolved=True,
    )

    health_report = DeploymentHealthReport(
        game_id="test_game",
        profile_id="default",
        physical_collisions=[col1, col2],
        order_collisions=[],
        variant_collisions=[var_col],
        checksum_mismatches=[],
        missing_links=[],
        is_healthy=False,
    )
    scan_report = GameScanReport(game_name="Test Game")

    pane._current_report = health_report
    pane._current_scan_report = scan_report
    pane._render_results()

    assert len(pane._collision_rows) == 2
    assert len(pane._variant_rows) == 1

    # Verify size group tracking
    for row in pane._collision_rows:
        action_box = getattr(row, "_action_box", None)
        assert action_box in pane._action_size_group.get_widgets()

    for v_row in pane._variant_rows:
        action_box = getattr(v_row, "_action_box", None)
        assert action_box in pane._action_size_group.get_widgets()

    pane._on_destroy()


def test_modding_tools_tooltip_unescaped_in_sidebar_and_escaped_in_health_row() -> None:
    """Tooltip catalog string stores literal & and DeploymentHealthPane escapes it for markup."""
    from dunamodmanager.core.i18n import translate

    raw_tip = translate("ui.navigation.sidebar.tools.modding_tools_tooltip")
    assert "&" in raw_tip
    assert "&amp;" not in raw_tip

    mock_win = MagicMock()
    section = ToolsSection(mock_win)
    assert section.modding_tools_row.get_tooltip_text() == raw_tip

    from tests.async_helpers import widget_markup_label

    pane = DeploymentHealthPane(mock_win, MagicMock())
    try:
        assert widget_markup_label(pane._tools_row, "subtitle") == safe_markup_escape(raw_tip)
    finally:
        pane._on_destroy()


def test_deployment_health_suffix_widgets_omit_rigid_pixel_widths() -> None:
    """Suffix containers and action buttons rely on SizeGroups instead of rigid pixel widths."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    mock_mgr.db.mods.get_mod_title.side_effect = lambda _g, mid: f"Mod {mid}"
    pane = DeploymentHealthPane(mock_win, mock_mgr)
    try:
        col = FileCollision(
            collision_type=CollisionType.PHYSICAL,
            rel_path="scripts/sample.txt",
            competing_selectors=["u1", "u2"],
            competing_titles={"u1": "Mod A", "u2": "Mod B"},
            winning_selector=None,
            is_resolved=False,
        )
        issue = ModVerificationIssue(
            mod_uid="u1",
            title="Mod A",
            file_name="mod_a.zip",
            issue_type="modified_link",
            detail="Modified",
            rel_path="scripts/sample.txt",
        )
        pane._current_report = DeploymentHealthReport(
            game_id="test_game",
            profile_id="default",
            physical_collisions=[col],
            order_collisions=[],
            variant_collisions=[],
            checksum_mismatches=[],
            missing_links=[],
            is_healthy=False,
        )
        pane._current_scan_report = GameScanReport(
            game_name="Test Game",
            issues_by_mod={"u1": [issue]},
            mod_titles={"u1": "Mod A"},
            mod_files={"u1": "mod_a.zip"},
        )
        pane._render_results()

        c_row = pane._collision_rows[0]
        c_min_w, _, _, _ = c_row.measure(Gtk.Orientation.HORIZONTAL, -1)
        assert c_min_w < 480

        r_row = pane._repair_rows[0]
        r_min_w, _, _, _ = r_row.measure(Gtk.Orientation.HORIZONTAL, -1)
        assert r_min_w < 480
    finally:
        pane._on_destroy()


def test_deployment_health_scan_clears_resolved_mod_conflicts_in_library() -> None:
    """Running a Deployment Health scan syncs resolved conflicts back to library ModItems."""
    from gi.repository import Gio

    from dunamodmanager.gui.models import ModItem

    mock_win = MagicMock()
    mock_mgr = MagicMock()

    item_a = ModItem(
        mod_uid="u_conflict_a",
        title="Mod A",
        active_status=ModStatus.ENABLED,
        has_conflict=True,
        conflict_tooltip="1 colliding file: data/shared.bin",
    )
    item_b = ModItem(
        mod_uid="u_conflict_b",
        title="Mod B",
        active_status=ModStatus.DOWNLOADED,
        has_conflict=True,
        conflict_tooltip="1 colliding file: data/shared.bin",
    )
    store = Gio.ListStore.new(ModItem)
    store.append(item_a)
    store.append(item_b)
    mock_win.list_store = store

    clean_health = DeploymentHealthReport(
        game_id="test_game",
        profile_id="default",
        physical_collisions=[],
        order_collisions=[],
        variant_collisions=[],
        checksum_mismatches=[],
        missing_links=[],
        is_healthy=True,
    )
    clean_scan = GameScanReport(game_name="test_game")
    mock_mgr.conflict_service.scan_for_collisions.return_value = clean_health
    mock_mgr.scan_deployment_health.return_value = clean_scan
    mock_mgr.db.get_all_local_files.return_value = []

    pane = DeploymentHealthPane(mock_win, mock_mgr)
    pane.current_game = "test_game"
    try:
        with (
            patch(
                "dunamodmanager.gui.views.deployment_health_view.run_in_background",
                side_effect=lambda task, ok, err=None, **_kw: ok(task()),
            ),
            patch(
                "dunamodmanager.gui.views.deployment_health_view.config.get_active_game_id",
                return_value="test_game",
            ),
        ):
            pane.run_scan()

        assert item_a.has_conflict is False
        assert item_a.conflict_tooltip == ""
        assert item_b.has_conflict is False
        assert item_b.conflict_tooltip == ""
    finally:
        pane._on_destroy()


def test_deployment_health_error_toasts_use_translation_catalog() -> None:
    """Error and failure toasts in DeploymentHealthPane route through translate()."""
    mod_a = "11111111-1111-4111-8111-111111111111"
    mod_b = "22222222-2222-4222-8222-222222222222"
    mock_win = MagicMock(spec=[])
    mock_mgr = MagicMock()
    mock_mgr.disable_mod.side_effect = RuntimeError("disable boom")
    mock_mgr.repair_mod.return_value = False
    mock_mgr.conflict_service.apply_conflict_resolution.side_effect = RuntimeError("winner boom")

    pane = DeploymentHealthPane(mock_win, mock_mgr)
    pane.current_game = "test_game"
    toasts: list[str] = []
    pane._show_toast = toasts.append  # type: ignore[method-assign]

    def _run_sync(task, ok, err=None, **_kw):
        try:
            res = task()
        except Exception as exc:
            if err is not None:
                err(exc)
        else:
            ok(res)

    def _fake_translate(key: str, **kwargs):
        return f"TR[{key}]:{kwargs}"

    try:
        with (
            patch(
                "dunamodmanager.gui.views.deployment_health_view.run_in_background",
                side_effect=_run_sync,
            ),
            patch(
                "dunamodmanager.gui.views.deployment_health_view.translate",
                side_effect=_fake_translate,
            ),
        ):
            pane._on_disable_mod(mod_a, "Alpha Mod")
            pane._on_repair_item(mod_a, "Alpha Mod", "alpha.zip")
            mock_mgr.repair_mod.side_effect = RuntimeError("repair boom")
            pane._on_repair_item(mod_a, "Alpha Mod", "alpha.zip")
            pane._on_set_winner_for_group([mod_a, mod_b], mod_a)

        assert any(
            t.startswith("TR[ui.deployment_health.disable_mod_failed_toast]:") for t in toasts
        )
        assert any(
            t.startswith("TR[ui.deployment_health.repair_mod_failed_toast]:") for t in toasts
        )
        assert any(t.startswith("TR[ui.deployment_health.repair_mod_error_toast]:") for t in toasts)
        assert any(
            t.startswith("TR[ui.deployment_health.set_winner_failed_toast]:") for t in toasts
        )
    finally:
        pane._on_destroy()
