from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from gi.repository import Gtk  # type: ignore

from dunamodmanager.core.fomod import FOMODConfig, FOMODGroup, FOMODPlugin, FOMODStep
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.models.recipe import RecipeType, StagingRecipe
from dunamodmanager.core.services.batch_mod_service import BatchModService
from dunamodmanager.core.services.conflict_service import (
    CollisionType,
    DeploymentHealthReport,
    FileCollision,
)
from dunamodmanager.gui.fomod_dialog import FOMODInstallerDialog
from dunamodmanager.gui.main_window import MainWindow
from dunamodmanager.gui.models import ModItem


def test_fomod_dialog_prepopulates_flags_and_steps_upfront(tmp_path: Path) -> None:
    """FOMODInstallerDialog pre-populates selection tree and flags upfront across all steps."""
    plugin = FOMODPlugin(name="Option Blue", condition_flags={"livery": "blue"})
    group = FOMODGroup(name="Liveries", plugins=[plugin])
    step = FOMODStep(name="Livery Selection", groups=[group])
    fomod_cfg = FOMODConfig(module_name="Test FOMOD", steps=[step])

    saved_recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="2ce0bb96-676f-55d4-9761-cded72bb9d14",
        recipe_type=RecipeType.FOMOD,
        fomod_selections={"Livery Selection": ["Option Blue"]},
        fomod_flags={"livery": "blue"},
    )

    cb = MagicMock()
    parent = Gtk.Window()
    dialog = FOMODInstallerDialog(
        parent=parent,
        fomod_config=fomod_cfg,
        staging_dir=tmp_path,
        on_install_callback=cb,
        saved_recipe=saved_recipe,
    )

    try:
        # Selections must be populated in dialog.selections immediately without visiting
        assert 0 in dialog.selections
        assert "Liveries" in dialog.selections[0]
        assert dialog.flags.get("livery") == "blue"
        # Visible steps check should work
        visible = dialog._get_visible_step_indices()
        assert 0 in visible
    finally:
        dialog.destroy()
        parent.destroy()


def test_resilient_batch_enable_stages_safe_first_and_reports_summary() -> None:
    """When a batch contains safe and non-deployable mods, safe mods are enabled first
    and non-deployable reported in post-batch summary.
    """
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["Test Game"]

    def fake_get_mod_issues(game_name, mod_uid, title):
        if mod_uid == "04e24e98-a1e3-5626-9bba-e0dc1ffa70a1":
            return {
                "is_fomod": False,
                "nested_archives": [],
                "unrecognized_items": ["bad_path"],
                "has_deployable_files": False,
            }
        return {
            "is_fomod": False,
            "nested_archives": [],
            "unrecognized_items": [],
            "has_deployable_files": True,
        }

    mock_manager.get_mod_issues.side_effect = fake_get_mod_issues
    mock_manager.enable_mods_batch.return_value = MagicMock(
        __iter__=lambda self: iter(([item_safe], [])),
        replaced={},
    )

    item_safe = ModItem(
        mod_uid="50a6f165-4e93-5520-a959-d9cb78e96bed",
        title="Safe Mod",
        active_file_name="safe.zip",
    )
    item_bad = ModItem(
        mod_uid="04e24e98-a1e3-5626-9bba-e0dc1ffa70a1",
        title="Non-Deployable Mod",
        active_file_name="bad.zip",
    )

    with (
        patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager),
        patch("dunamodmanager.gui.main_window.Adw.MessageDialog") as mock_dialog_cls,
        patch(
            "dunamodmanager.gui.utils.async_helpers.run_in_background",
            side_effect=lambda task, on_success=None, on_error=None, *, heavy=False: (
                on_success(task()) if on_success else task()
            ),
        ),
    ):
        mock_dialog = MagicMock()
        mock_dialog_cls.return_value = mock_dialog

        win = MainWindow()
        win.mod_actions._show_post_batch_review_dialog = MagicMock()

        # Run structure check with batch of 2 mods
        win._check_structure_and_enable("Test Game", [item_safe, item_bad])

        # Manager should have enabled safe_1
        mock_manager.enable_mods_batch.assert_called_once()
        call_items = mock_manager.enable_mods_batch.call_args[0][1]
        assert len(call_items) == 1
        assert call_items[0].mod_uid == "50a6f165-4e93-5520-a959-d9cb78e96bed"

        # Post-batch review dialog must be invoked reporting the non-deployable mod
        win.mod_actions._show_post_batch_review_dialog.assert_called_once()
        args = win.mod_actions._show_post_batch_review_dialog.call_args[0]
        # (game_name, successful, failed, non_deployable)
        assert args[0] == "Test Game"
        assert len(args[1]) == 1  # successful
        assert len(args[3]) == 1  # non_deployable
        assert args[3][0][0].mod_uid == "04e24e98-a1e3-5626-9bba-e0dc1ffa70a1"


def test_batch_disable_optimizations() -> None:
    """disable_mods_batch builds staging_index, passes profile_id, and clears cache once."""
    mock_mod_service = MagicMock()
    mock_db = MagicMock()
    mock_db.profiles.get_active_profile.return_value = {"profile_id": "profile_1"}
    mock_mod_service.db = mock_db

    mock_conflict_service = MagicMock()
    mock_manager = MagicMock()
    mock_manager.conflict_service = mock_conflict_service
    mock_manager.db = mock_db

    service = BatchModService(mod_service=mock_mod_service, manager=mock_manager)

    items = [
        {
            "mod_uid": "27f9c579-86a8-52e2-a419-b6a1dde2e6f8",
            "title": "Mod 1",
            "file_name": "f1.zip",
        },
        {
            "mod_uid": "7c38d926-28b5-5369-941e-1ccb751943be",
            "title": "Mod 2",
            "file_name": "f2.zip",
        },
    ]

    with (
        patch("dunamodmanager.core.services.batch_mod_service.plugin_registry") as mock_plugins,
        patch(
            "dunamodmanager.core.services.batch_mod_service.build_staging_index"
        ) as mock_build_idx,
        patch(
            "dunamodmanager.core.services.batch_mod_service.get_game_domain",
            return_value="test_game",
        ),
    ):
        mock_plugin = MagicMock()
        mock_plugin.deployment_root = Path("/fake/deployment")
        mock_plugins.get_plugin.return_value = mock_plugin

        mock_index = MagicMock()
        mock_build_idx.return_value = mock_index

        res = service.disable_mods_batch("Test Game", items)

        # Staging index built once
        mock_build_idx.assert_called_once_with("Test Game")
        # Active profile queried once
        mock_db.profiles.get_active_profile.assert_called_once()
        # Conflict cache cleared once after the batch
        mock_conflict_service.clear_cache.assert_called_once()
        # Batched local files status update in DB
        mock_db.update_local_files_status_batch.assert_called_once_with(
            "test_game",
            [("f1.zip", ModStatus.DISABLED), ("f2.zip", ModStatus.DISABLED)],
        )
        assert len(res.successful) == 2


def test_debounced_collision_checks_in_enable_pipeline() -> None:
    """schedule_collision_check schedules debounced background check and updates conflict badges."""
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_conflict_service = MagicMock()
    mock_manager.conflict_service = mock_conflict_service

    # Sample health report with 1 collision
    report = DeploymentHealthReport(
        game_id="test_game",
        profile_id="default",
        physical_collisions=[
            FileCollision(
                rel_path="archive/pc/mod/shared.archive",
                collision_type=CollisionType.PHYSICAL,
                competing_selectors=["e85f46ad-2490-538b-844a-e8aa2e22df0c", "20"],
                competing_titles={
                    "e85f46ad-2490-538b-844a-e8aa2e22df0c": "Mod Ten",
                    "20": "Mod Twenty",
                },
                winning_selector=None,
                is_resolved=False,
            )
        ],
        variant_collisions=[],
        order_collisions=[],
        checksum_mismatches=[],
        missing_links=[],
        is_healthy=False,
    )
    mock_conflict_service.scan_for_collisions.return_value = report

    with (
        patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.run_in_background",
            side_effect=lambda task, on_success=None, on_error=None, *, heavy=False: (
                on_success(task()) if on_success else task()
            ),
        ),
    ):
        win = MainWindow()
        win.update_conflict_badge = MagicMock()

        item1 = ModItem(
            mod_uid="e85f46ad-2490-538b-844a-e8aa2e22df0c",
            source="nexus",
            provider_mod_id="10",
            title="Mod Ten",
            active_file_name="ten.zip",
        )
        item2 = ModItem(
            mod_uid="61f01ccb-e9d3-5c58-bddc-8e5748e40c45",
            source="nexus",
            provider_mod_id="30",
            title="Mod Thirty",
            active_file_name="thirty.zip",
        )
        win.list_store.append(item1)
        win.list_store.append(item2)

        # Schedule collision check
        win.mod_actions.schedule_collision_check("Test Game", delay_ms=10)
        assert getattr(win.mod_actions, "_collision_debounce_source_id", 0) != 0

        # Trigger check directly
        notified: list[tuple[str, bool, str]] = []
        item1.connect(
            "notify::has-conflict",
            lambda obj, _p: notified.append(
                ("has-conflict", obj.has_conflict, obj.conflict_tooltip)
            ),
        )
        item1.connect(
            "notify::active-status",
            lambda obj, _p: notified.append(
                ("active-status", obj.has_conflict, obj.conflict_tooltip)
            ),
        )
        win.mod_actions._start_async_collision_check("Test Game")
        assert (
            "has-conflict",
            True,
            "1 colliding file: archive/pc/mod/shared.archive",
        ) in notified
        assert (
            "active-status",
            True,
            "1 colliding file: archive/pc/mod/shared.archive",
        ) in notified

        # Badge updated
        win.update_conflict_badge.assert_called_once_with(1)
        # Mod Ten has collision
        assert item1.has_conflict is True
        assert "shared.archive" in item1.conflict_tooltip
        # Mod Thirty has no collision
        assert item2.has_conflict is False
        assert item2.conflict_tooltip == ""


def test_batch_unstage_optimizations() -> None:
    """unstage_mods_batch builds staging_index, passes profile_id,
    clear_conflict_cache=False, and clears cache once."""
    mock_mod_service = MagicMock()
    mock_db = MagicMock()
    mock_db.profiles.get_active_profile.return_value = {"profile_id": "profile_1"}
    mock_mod_service.db = mock_db

    mock_conflict_service = MagicMock()
    mock_manager = MagicMock()
    mock_manager.conflict_service = mock_conflict_service
    mock_manager.db = mock_db

    service = BatchModService(mod_service=mock_mod_service, manager=mock_manager)

    items = [
        {
            "mod_uid": "27f9c579-86a8-52e2-a419-b6a1dde2e6f8",
            "title": "Mod 1",
            "file_name": "f1.zip",
        },
        {
            "mod_uid": "7c38d926-28b5-5369-941e-1ccb751943be",
            "title": "Mod 2",
            "file_name": "f2.zip",
        },
    ]

    with (
        patch(
            "dunamodmanager.core.services.batch_mod_service.build_staging_index"
        ) as mock_build_idx,
        patch(
            "dunamodmanager.core.services.batch_mod_service.get_game_domain",
            return_value="test_game",
        ),
    ):
        mock_index = MagicMock()
        mock_build_idx.return_value = mock_index

        res = service.unstage_mods_batch("Test Game", items)

        # Staging index built once
        mock_build_idx.assert_called_once_with("Test Game")
        # Active profile queried once
        mock_db.profiles.get_active_profile.assert_called_once()
        # Conflict cache cleared once after the batch
        mock_conflict_service.clear_cache.assert_called_once()
        # Batched local files status update in DB
        mock_db.update_local_files_status_batch.assert_called_once_with(
            "test_game",
            [("f1.zip", ModStatus.DOWNLOADED), ("f2.zip", ModStatus.DOWNLOADED)],
        )
        assert len(res.successful) == 2


def test_unstage_mod_skips_disable_when_already_disabled(tmp_path: Path) -> None:
    """ModService.unstage_mod skips staging_disable_mod when the mod is already disabled."""
    from dunamodmanager.core.services.mod_service import ModService

    mock_db = MagicMock()
    mock_db.get_local_file_status.return_value = ModStatus.DISABLED
    mock_db.identities.get.return_value.game_domain = "test_game"
    connection = mock_db.get_connection.return_value.__enter__.return_value
    connection.execute.return_value.fetchall.return_value = []
    mock_manager = MagicMock()
    mock_manager.conflict_service = MagicMock()

    service = ModService(db=mock_db, manager=mock_manager)

    staging_dir = tmp_path / "staging" / "test_game" / "mod_1_Mod_1"
    staging_dir.mkdir(parents=True, exist_ok=True)
    (staging_dir / "some_file.txt").write_text("hello", encoding="utf-8")

    deployment_root = tmp_path / "game"
    deployment_root.mkdir(parents=True, exist_ok=True)

    with (
        patch("dunamodmanager.core.services.mod_service.plugin_registry") as mock_plugins,
        patch(
            "dunamodmanager.core.services.mod_service.get_mod_staging_dir", return_value=staging_dir
        ),
        patch("dunamodmanager.core.services.mod_service.staging_disable_mod") as mock_disable,
        patch("dunamodmanager.core.services.mod_service.staging_unstage_mod") as mock_unstage,
    ):
        mock_plugin = MagicMock()
        mock_plugin.deployment_root = deployment_root
        mock_plugins.get_plugin.return_value = mock_plugin

        service.unstage_mod(
            "test_game",
            "27f9c579-86a8-52e2-a419-b6a1dde2e6f8",
            "Mod 1",
            "mod1.zip",
            is_disabled=True,
        )

        # staging_disable_mod must be completely skipped
        mock_disable.assert_not_called()
        # staging_unstage_mod must be called
        mock_unstage.assert_called_once()


def test_unstage_schedules_collision_recheck_and_clears_resolved_conflict() -> None:
    """Unstaging a conflicting mod schedules a collision check and clears resolved flags."""
    from gi.repository import Gio, GLib

    from dunamodmanager.gui.controllers.mod_actions import ModActionsController
    from dunamodmanager.gui.models import ModItem

    win = MagicMock()
    win._subscriptions_cleaned = False
    win.current_game = "test_game"
    win.is_viewing_inactive_profile = False
    win.manager = MagicMock()
    win.manager.unstage_mods_batch.side_effect = lambda _game, items, **_kw: (list(items), [])
    win.manager.conflict_service.scan_for_collisions.return_value = MagicMock(
        unresolved_conflicts_count=0,
        checksum_mismatches=[],
        missing_links=[],
        unresolved_mods_map={},
    )

    item_a = ModItem(
        mod_uid="mod_a",
        title="Mod A",
        active_file_name="mod_a.zip",
        active_status=ModStatus.ENABLED,
        has_conflict=True,
        conflict_tooltip="1 colliding file: data/shared.bin",
    )
    item_b = ModItem(
        mod_uid="mod_b",
        title="Mod B",
        active_file_name="mod_b.zip",
        active_status=ModStatus.ENABLED,
        has_conflict=True,
        conflict_tooltip="1 colliding file: data/shared.bin",
    )
    store = Gio.ListStore.new(ModItem)
    store.append(item_a)
    store.append(item_b)
    win.list_store = store
    win._get_mod_item_by_id.return_value = item_a
    win._get_selected_mods.return_value = [item_a]
    win._confirm_active_dependents_impact.side_effect = (
        lambda _game, _uids, _action, callback, **_kw: callback()
    )

    controller = ModActionsController(win)
    win.mod_actions = controller

    scheduled: list[str] = []

    def _run_sync(task, on_success, on_error=None, **_kw):
        try:
            on_success(task())
        except Exception as err:
            if on_error:
                on_error(err)

    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.run_in_background",
            side_effect=_run_sync,
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.get_active_game_id",
            return_value="test_game",
        ),
        patch.object(
            controller,
            "schedule_collision_check",
            side_effect=lambda game_name, **_kw: (
                scheduled.append(game_name),
                controller._start_async_collision_check(game_name),
            ),
        ),
    ):
        controller.on_unstage_mod(None, GLib.Variant.new_string("mod_a"))
        assert scheduled == ["test_game"]
        assert item_a.has_conflict is False
        assert item_a.conflict_tooltip == ""
        assert item_b.has_conflict is False
        assert item_b.conflict_tooltip == ""

        # Reset and verify _unstage_items also triggers collision recheck
        item_a.has_conflict = True
        item_b.has_conflict = True
        scheduled.clear()
        controller._unstage_items("test_game", [item_a])
        assert scheduled == ["test_game"]
        assert item_a.has_conflict is False
        assert item_b.has_conflict is False


pytestmark = pytest.mark.usefixtures("test_plugin")
