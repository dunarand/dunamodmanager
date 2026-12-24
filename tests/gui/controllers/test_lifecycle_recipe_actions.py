"""Unit tests for staging recipe lifecycle actions in LifecycleActionsMixin."""

import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.core.db import DatabaseManager
from dunamodmanager.core.events import ProfileActivated, event_bus
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models import ModSourceType, ModStatus, ProviderModReference
from dunamodmanager.core.models.recipe import RecipeType, StagingRecipe
from dunamodmanager.core.models.tool import Tool, ToolDeploymentStrategy, ToolRunnerType
from dunamodmanager.core.services.staging_recipe_service import RecipeChangeResult
from dunamodmanager.gui.models import ModItem
from tests.gui.controllers.helpers import DummyLifecycleController


def test_apply_variant_selection(tmp_path: Path) -> None:
    mock_manager = MagicMock()
    mock_manager.resolve_staging_recipe.return_value = None
    mock_manager.apply_and_save_recipe.return_value = RecipeChangeResult(
        staged_files=[], replaced_files=[], status=ModStatus.ENABLED
    )
    mock_window = MagicMock()
    controller = DummyLifecycleController(mock_manager, mock_window)

    mock_manager.get_active_profile.return_value = {"id": "prof_99", "name": "Profile 99"}

    # Mock download directory and archive
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir(parents=True)
    archive = dl_dir / "test_mod.zip"
    archive.write_bytes(b"dummy archive")

    item = ModItem(
        mod_uid="e27e4cbd-fae4-57cb-b11f-17c090e45fab",
        source="nexus",
        provider_mod_id="501",
        title="Test Armor",
        active_file_name="test_mod.zip",
    )
    item._active_status = ModStatus.ENABLED

    with patch("dunamodmanager.gui.controllers.mod_actions.lifecycle.get_config") as mock_get_cfg:
        mock_cfg = MagicMock()
        mock_cfg.get_game_download_dir.return_value = dl_dir
        mock_get_cfg.return_value = mock_cfg

        # Synchronous execution of run_in_background
        with patch(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.run_in_background"
        ) as mock_bg:

            def sync_bg(task, on_success=None, on_error=None, *, heavy=False):
                try:
                    res = task()
                    if on_success:
                        on_success(res)
                except Exception as e:
                    if on_error:
                        on_error(e)

            mock_bg.side_effect = sync_bg

            done_cb = MagicMock()
            controller.apply_variant_selection(
                "test_game",
                item,
                selected_variant="Hyst Body",
                profile_specific=True,
                on_finished=done_cb,
            )

            # Verify transactional apply_and_save_recipe call
            mock_manager.apply_and_save_recipe.assert_called_once()
            args, kwargs = mock_manager.apply_and_save_recipe.call_args
            recipe = args[0]
            assert recipe.mod_uid == "e27e4cbd-fae4-57cb-b11f-17c090e45fab"
            assert recipe.recipe_type == RecipeType.FILE_FILTER
            assert recipe.root_subfolder == "Hyst Body"
            assert recipe.profile_id == "prof_99"
            assert args[2] == archive
            assert kwargs["title"] == "Test Armor"
            assert kwargs["file_name"] == "test_mod.zip"
            assert kwargs["deploy"] is False
            done_cb.assert_called_once()
            assert len(controller.toasts) > 0


def test_apply_file_filter_selection(tmp_path: Path) -> None:
    mock_manager = MagicMock()
    mock_manager.resolve_staging_recipe.return_value = None
    mock_manager.apply_and_save_recipe.return_value = RecipeChangeResult(
        staged_files=[], replaced_files=[], status=ModStatus.STAGED
    )
    mock_window = MagicMock()
    controller = DummyLifecycleController(mock_manager, mock_window)

    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir(parents=True)
    archive = dl_dir / "tattoos.zip"
    archive.write_bytes(b"dummy")

    item = ModItem(
        mod_uid="f9ec7636-eb6d-59e5-9833-b4d6ae28bc78",
        source="nexus",
        provider_mod_id="502",
        title="Tattoo Pack",
        active_file_name="tattoos.zip",
    )
    item._active_status = ModStatus.STAGED

    with patch("dunamodmanager.gui.controllers.mod_actions.lifecycle.get_config") as mock_get_cfg:
        mock_cfg = MagicMock()
        mock_cfg.get_game_download_dir.return_value = dl_dir
        mock_get_cfg.return_value = mock_cfg

        with patch(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.run_in_background"
        ) as mock_bg:

            def sync_bg(task, on_success=None, on_error=None, *, heavy=False):
                res = task()
                if on_success:
                    on_success(res)

            mock_bg.side_effect = sync_bg

            controller.apply_file_filter_selection(
                "test_game",
                item,
                excluded_patterns=["right_arm.archive"],
                profile_specific=False,
            )

            mock_manager.apply_and_save_recipe.assert_called_once()
            args, kwargs = mock_manager.apply_and_save_recipe.call_args
            recipe = args[0]
            assert recipe.recipe_type == RecipeType.FILE_FILTER
            assert recipe.excluded_patterns == ["literal:right_arm.archive"]
            assert recipe.profile_id == ""
            assert args[2] == archive
            assert kwargs["deploy"] is False


def test_toggle_recipe_profile_scope() -> None:
    mock_manager = MagicMock()
    mock_window = MagicMock()
    mock_window._subscriptions_cleaned = False
    controller = DummyLifecycleController(mock_manager, mock_window)

    mock_manager.get_active_profile.return_value = {"id": "prof_abc"}
    existing_recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="e32a3b1d-c5d0-5925-a1bc-9efd69185af7",
        profile_id="",
        recipe_type=RecipeType.FILE_FILTER,
        root_subfolder="Body A",
    )
    mock_manager.resolve_staging_recipe.return_value = existing_recipe

    item = ModItem(
        mod_uid="e32a3b1d-c5d0-5925-a1bc-9efd69185af7",
        source="nexus",
        provider_mod_id="503",
        title="Body A Mod",
    )

    queued: list[tuple] = []
    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.get_active_game_id",
            return_value="test_game",
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.run_in_background",
            side_effect=lambda task, on_success=None, on_error=None, **kw: queued.append(
                (task, on_success, on_error)
            ),
        ),
    ):
        # Turn ON profile-specific: must not touch DB synchronously on main thread
        controller.toggle_recipe_profile_scope("test_game", item, is_profile_specific=True)
        mock_manager.get_active_profile.assert_not_called()
        mock_manager.save_staging_recipe.assert_not_called()
        task, on_success, _ = queued.pop()
        on_success(task())
        saved_on = mock_manager.save_staging_recipe.call_args.args[0]
        assert saved_on.profile_id == "prof_abc"
        assert existing_recipe.profile_id == ""
        mock_manager.save_staging_recipe.assert_called_once()

        # Turn OFF profile-specific
        mock_manager.resolve_staging_recipe.return_value = saved_on
        controller.toggle_recipe_profile_scope("test_game", item, is_profile_specific=False)
        mock_manager.delete_staging_recipe.assert_not_called()
        task, on_success, _ = queued.pop()
        on_success(task())
        saved_off = mock_manager.save_staging_recipe.call_args.args[0]
        assert saved_off.profile_id == ""
        assert saved_on.profile_id == "prof_abc"
        mock_manager.delete_staging_recipe.assert_called_once_with(
            "test_game",
            "e32a3b1d-c5d0-5925-a1bc-9efd69185af7",
            profile_id="prof_abc",
            variant_key="",
        )


def test_reset_mod_configuration(tmp_path: Path) -> None:
    mock_manager = MagicMock()
    mock_manager.reset_mod_configuration.return_value = RecipeChangeResult(
        staged_files=[], replaced_files=[], status=ModStatus.STAGED
    )
    mock_window = MagicMock()
    controller = DummyLifecycleController(mock_manager, mock_window)

    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir(parents=True)
    archive = dl_dir / "mod.zip"
    archive.write_bytes(b"dummy")

    item = ModItem(
        mod_uid="ccfb1e3f-8b5a-58c4-834f-f088541d437d",
        source="nexus",
        provider_mod_id="504",
        title="Custom Mod",
        active_file_name="mod.zip",
    )
    item._active_status = ModStatus.STAGED

    with patch("dunamodmanager.gui.controllers.mod_actions.lifecycle.get_config") as mock_get_cfg:
        mock_cfg = MagicMock()
        mock_cfg.get_game_download_dir.return_value = dl_dir
        mock_get_cfg.return_value = mock_cfg

        with patch(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.run_in_background"
        ) as mock_bg:

            def sync_bg(task, on_success=None, on_error=None, *, heavy=False):
                res = task()
                if on_success:
                    on_success(res)

            mock_bg.side_effect = sync_bg

            controller.reset_mod_configuration("test_game", item)

            mock_manager.reset_mod_configuration.assert_called_once()
            args, kwargs = mock_manager.reset_mod_configuration.call_args
            assert args[0] == "test_game"
            assert args[1] == "ccfb1e3f-8b5a-58c4-834f-f088541d437d"
            assert args[3] == archive
            assert kwargs["title"] == "Custom Mod"
            assert kwargs["file_name"] == "mod.zip"


def test_reset_mod_configuration_multi_file(tmp_path: Path) -> None:
    mock_manager = MagicMock()
    mock_manager.reset_mod_configuration.return_value = RecipeChangeResult(
        staged_files=[], replaced_files=[], status=ModStatus.STAGED
    )
    mock_window = MagicMock()
    controller = DummyLifecycleController(mock_manager, mock_window)

    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir(parents=True)
    archive = dl_dir / "mod_part2.zip"
    archive.write_bytes(b"dummy")

    item = ModItem(
        mod_uid="2218ebbd-98c9-55fa-b135-60fa321fb8e5",
        source="nexus",
        provider_mod_id="13878",
        title="Test Outfit",
        active_file_name="mod_part2.zip",
        files=[{"file_name": "mod_part1.zip"}, {"file_name": "mod_part2.zip"}],
    )
    item._active_status = ModStatus.STAGED

    with patch("dunamodmanager.gui.controllers.mod_actions.lifecycle.get_config") as mock_get_cfg:
        mock_cfg = MagicMock()
        mock_cfg.get_game_download_dir.return_value = dl_dir
        mock_get_cfg.return_value = mock_cfg

        with patch(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.run_in_background"
        ) as mock_bg:

            def sync_bg(task, on_success=None, on_error=None, *, heavy=False):
                res = task()
                if on_success:
                    on_success(res)

            mock_bg.side_effect = sync_bg

            controller.reset_mod_configuration("test_game", item)

            mock_manager.delete_all_mod_staging_recipes.assert_not_called()
            mock_manager.reset_mod_configuration.assert_called_once()
            args, kwargs = mock_manager.reset_mod_configuration.call_args
            assert args[3] == archive
            assert kwargs["file_name"] == "mod_part2.zip"


def test_reset_mod_configuration_auto_transformed_opts_out(
    tmp_path: Path, test_plugin, monkeypatch
) -> None:
    db = DatabaseManager(tmp_path / "dmm.db")
    manager = ModManager(db=db)
    try:
        game = test_plugin.game_id
        mod_uid = db.identities.get_or_create(
            ProviderModReference(game, ModSourceType.NEXUS, "505")
        ).mod_uid
        dl_dir = tmp_path / "downloads"
        dl_dir.mkdir(parents=True)
        archive = dl_dir / "mod.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("nested/payload.bin", b"raw")
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir(parents=True)
        (staging_dir / "payload.bin").write_bytes(b"raw")

        existing_recipe = StagingRecipe(
            game_id=game,
            mod_uid=mod_uid,
            variant_key=StagingRecipe.make_variant_key("Auto Mod", "mod.zip"),
            root_subfolder="nested",
            auto_transform_id="auto_rule_1",
            recipe_type=RecipeType.FOLDER_MAP,
        )
        manager.save_staging_recipe(existing_recipe)

        item = ModItem(
            mod_uid=mod_uid,
            source="nexus",
            provider_mod_id="505",
            title="Auto Mod",
            active_file_name="mod.zip",
            files=[{"file_name": "mod.zip", "status": ModStatus.STAGED}],
        )
        mock_window = MagicMock()
        mock_window._subscriptions_cleaned = False
        controller = DummyLifecycleController(manager, mock_window)

        mock_cfg = MagicMock()
        mock_cfg.get_game_download_dir.return_value = dl_dir
        monkeypatch.setattr(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.get_config", lambda: mock_cfg
        )
        monkeypatch.setattr(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.get_mod_staging_dir",
            lambda *_a, **_kw: staging_dir,
        )
        monkeypatch.setattr(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.get_active_game_id",
            lambda: game,
        )
        monkeypatch.setattr(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.run_in_background",
            lambda task, on_success=None, on_error=None, **_kw: (
                on_success(task()) if on_success else task()
            ),
        )

        controller.reset_mod_configuration(game, item)

        saved = manager.resolve_staging_recipe(game, mod_uid, title="Auto Mod", file_name="mod.zip")
        assert saved is not None
        assert saved.auto_transform_id == StagingRecipe.AUTO_TRANSFORM_DISABLED
        assert saved.is_auto_transform_disabled is True
        assert (staging_dir / "nested" / "payload.bin").read_bytes() == b"raw"
    finally:
        manager.close()
        db.close()


def test_reset_mod_configuration_re_enables_auto_transform(
    tmp_path: Path, test_plugin, monkeypatch
) -> None:
    db = DatabaseManager(tmp_path / "dmm.db")
    manager = ModManager(db=db)
    try:
        game = test_plugin.game_id
        mod_uid = db.identities.get_or_create(
            ProviderModReference(game, ModSourceType.NEXUS, "506")
        ).mod_uid
        dl_dir = tmp_path / "downloads"
        dl_dir.mkdir(parents=True)
        archive = dl_dir / "mod.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("nested/payload.bin", b"raw")
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir(parents=True)
        (staging_dir / "nested").mkdir()
        (staging_dir / "nested" / "payload.bin").write_bytes(b"raw")

        existing_recipe = StagingRecipe(
            game_id=game,
            mod_uid=mod_uid,
            variant_key=StagingRecipe.make_variant_key("Auto Mod", "mod.zip"),
            auto_transform_id=StagingRecipe.AUTO_TRANSFORM_DISABLED,
            recipe_type=RecipeType.FILE_FILTER,
        )
        manager.save_staging_recipe(existing_recipe)

        new_auto_recipe = StagingRecipe(
            game_id=game,
            mod_uid=mod_uid,
            variant_key=StagingRecipe.make_variant_key("Auto Mod", "mod.zip"),
            root_subfolder="nested",
            auto_transform_id="auto_rule_1",
        )
        mock_transform = MagicMock()
        mock_transform.evaluate_transforms.return_value = new_auto_recipe
        manager.archive_transform_service = mock_transform

        item = ModItem(
            mod_uid=mod_uid,
            source="nexus",
            provider_mod_id="506",
            title="Auto Mod",
            active_file_name="mod.zip",
            files=[{"file_name": "mod.zip", "status": ModStatus.STAGED}],
        )
        mock_window = MagicMock()
        mock_window._subscriptions_cleaned = False
        controller = DummyLifecycleController(manager, mock_window)

        mock_cfg = MagicMock()
        mock_cfg.get_game_download_dir.return_value = dl_dir
        monkeypatch.setattr(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.get_config", lambda: mock_cfg
        )
        monkeypatch.setattr(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.get_mod_staging_dir",
            lambda *_a, **_kw: staging_dir,
        )
        monkeypatch.setattr(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.get_active_game_id",
            lambda: game,
        )
        monkeypatch.setattr(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.run_in_background",
            lambda task, on_success=None, on_error=None, **_kw: (
                on_success(task()) if on_success else task()
            ),
        )

        controller.reset_mod_configuration(game, item)

        mock_transform.evaluate_transforms.assert_called_once()
        saved = manager.resolve_staging_recipe(game, mod_uid, title="Auto Mod", file_name="mod.zip")
        assert saved is not None
        assert saved.auto_transform_id == "auto_rule_1"
        assert (staging_dir / "payload.bin").read_bytes() == b"raw"
    finally:
        manager.close()
        db.close()


def test_apply_variant_selection_rolls_back_staging_deployment_and_db_on_save_failure(
    tmp_path: Path, test_plugin, monkeypatch
) -> None:
    """Failing recipe persistence rolls back staging, deployed links, and DB status atomically."""
    from dunamodmanager.core.staging import get_mod_staging_dir

    db = DatabaseManager(tmp_path / "dmm.db")
    manager = ModManager(db=db)
    try:
        game = test_plugin.game_id
        mod_uid = db.identities.get_or_create(
            ProviderModReference(game, ModSourceType.NEXUS, "701")
        ).mod_uid
        dl_dir = manager.config.get_game_download_dir(game)
        dl_dir.mkdir(parents=True, exist_ok=True)
        archive = dl_dir / "variants.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("VariantA/data.bin", b"variant-a")
            zf.writestr("VariantB/data.bin", b"variant-b")

        staging_dir = get_mod_staging_dir(game, mod_uid, "Variant Pack", file_name="variants.zip")
        staging_dir.mkdir(parents=True, exist_ok=True)
        (staging_dir / ".dmm_staged").write_text("variants.zip", encoding="utf-8")
        (staging_dir / "data.bin").write_bytes(b"variant-a")
        deployed_file = test_plugin.deployment_root / "data.bin"

        db.save_local_file(game, mod_uid, "variants.zip", status=ModStatus.STAGED)
        manager.enable_mod(game, mod_uid, "Variant Pack", "variants.zip")
        assert deployed_file.read_bytes() == b"variant-a"

        item = ModItem(
            mod_uid=mod_uid,
            source="nexus",
            provider_mod_id="701",
            title="Variant Pack",
            active_file_name="variants.zip",
            files=[{"file_name": "variants.zip", "status": ModStatus.ENABLED}],
        )
        mock_window = MagicMock()
        mock_window._subscriptions_cleaned = False
        controller = DummyLifecycleController(manager, mock_window)

        monkeypatch.setattr(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.get_active_game_id",
            lambda: game,
        )
        monkeypatch.setattr(
            manager.staging_recipe_service,
            "save_recipe",
            MagicMock(side_effect=OSError("disk full saving recipe")),
        )

        failed_cb = MagicMock()
        done_cb = MagicMock()

        def sync_bg(task, on_success=None, on_error=None, **_kw):
            try:
                res = task()
            except Exception as err:
                if on_error:
                    on_error(err)
            else:
                if on_success:
                    on_success(res)

        monkeypatch.setattr(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.run_in_background", sync_bg
        )

        controller.apply_variant_selection(
            game,
            item,
            selected_variant="VariantB",
            on_finished=done_cb,
            on_failed=failed_cb,
        )

        done_cb.assert_not_called()
        failed_cb.assert_called_once()
        # Staging tree, deployed symlink target, and DB status must all remain at VariantA
        assert (staging_dir / "data.bin").read_bytes() == b"variant-a"
        assert deployed_file.read_bytes() == b"variant-a"
        assert db.get_local_file_status(game, "variants.zip") == ModStatus.ENABLED
        assert (
            manager.resolve_staging_recipe(
                game, mod_uid, title="Variant Pack", file_name="variants.zip"
            )
            is None
        )
    finally:
        manager.close()
        db.close()


def test_lifecycle_handlers_avoid_main_thread_db_and_fs_io(tmp_path: Path, monkeypatch) -> None:
    """Lifecycle actions defer file/DB/plugin writes off the calling thread and use cached flags."""
    mock_manager = MagicMock()
    mock_window = MagicMock()
    mock_window._subscriptions_cleaned = False
    mock_window.is_viewing_inactive_profile = True
    mock_window.profile_draft_session = MagicMock()
    controller = DummyLifecycleController(mock_manager, mock_window)

    queued: list[tuple] = []
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.mod_actions.lifecycle.get_active_game_id",
        lambda: "test_game",
    )
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.mod_actions.lifecycle.run_in_background",
        lambda task, on_success=None, on_error=None, **_kw: queued.append(
            (task, on_success, on_error)
        ),
    )

    item = ModItem(
        mod_uid="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        source="nexus",
        provider_mod_id="801",
        title="Async Guard Mod",
        active_file_name="async.zip",
        files=[{"file_name": "async.zip", "status": ModStatus.STAGED}],
    )

    # 1. _do_enable_items and on_disable_mod use window.is_viewing_inactive_profile directly
    controller._do_enable_items("test_game", [item])
    mock_manager.get_active_profile.assert_not_called()

    mock_window._get_mod_item_by_id.return_value = item
    param = MagicMock()
    param.get_string.return_value = item.mod_uid
    controller.on_disable_mod(None, param)
    mock_manager.get_active_profile.assert_not_called()

    # 2. apply_file_filter_selection defers archive/profile/recipe checks off main thread
    controller.apply_file_filter_selection("test_game", item, ["extra.txt"])
    mock_manager.get_active_profile.assert_not_called()
    mock_manager.resolve_staging_recipe.assert_not_called()
    assert len(queued) == 1
    queued.clear()

    # 3. _register_detected_tool defers save_tool & DB status update off main thread
    tool = Tool(
        tool_id="tool_1",
        game_id="test_game",
        mod_uid=item.mod_uid,
        name="HelperTool",
        executable_path="helper.exe",
        runner_type=ToolRunnerType.PROTON,
        deployment_strategy=ToolDeploymentStrategy.ISOLATED,
        auto_register=True,
    )
    controller._register_detected_tool("test_game", item, [tool])
    mock_manager.save_tool.assert_not_called()
    mock_manager.db.update_local_file_status.assert_not_called()
    task, on_success, _ = queued.pop()
    on_success(task())
    mock_manager.save_tool.assert_called_once_with(tool)
    mock_manager.db.update_local_file_status.assert_called_once()

    # 4. _handle_unrecognized_mods defers tool discovery and allow_custom_folders
    mock_manager.discover_candidate_tools_for_mod.return_value = []
    shown_alerts: list[MagicMock] = []
    mock_dlg = MagicMock()
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.mod_actions.lifecycle.Adw.AlertDialog.new",
        lambda *_a: shown_alerts.append(mock_dlg) or mock_dlg,
    )
    controller._handle_unrecognized_mods("test_game", [item], [(item, ["custom_dir"])])
    mock_manager.discover_candidate_tools_for_mod.assert_not_called()
    task, on_success, _ = queued.pop()
    on_success(task())
    mock_manager.discover_candidate_tools_for_mod.assert_called_once()
    assert len(shown_alerts) == 1

    response_cb = mock_dlg.connect.call_args[0][1]
    response_cb(mock_dlg, "continue")
    mock_manager.allow_custom_folders.assert_not_called()
    task, on_success, _ = queued.pop()
    on_success(task())
    mock_manager.allow_custom_folders.assert_called_once_with("test_game", ["custom_dir"])
    mock_window._do_enable_items.assert_called_once_with("test_game", [item])

    # 5. _confirm_active_dependents_impact resolves identities inside background worker
    mock_manager.get_active_dependents_for_mods.return_value = {
        item.mod_uid: [{"name": "Dependent Mod", "mod_uid": "dep-1"}]
    }
    mock_manager.db.identities.get.return_value = MagicMock(provider_mod_id="801")
    confirmed = MagicMock()
    controller._confirm_active_dependents_impact("test_game", [item.mod_uid], "disable", confirmed)
    task, on_done, _ = queued.pop()
    bg_result = task()
    mock_manager.db.identities.get.assert_called_once_with(item.mod_uid)
    mock_manager.db.identities.get.reset_mock()
    on_done(bg_result)
    mock_manager.db.identities.get.assert_not_called()


def test_start_async_collision_check_closes_ephemeral_conflict_service(
    tmp_path: Path, monkeypatch
) -> None:
    """When manager lacks a shared conflict_service, the temporary instance is closed after scan."""
    db = DatabaseManager(tmp_path / "dmm.db")
    try:
        mock_manager = MagicMock(spec=["db"])
        mock_manager.db = db
        mock_window = MagicMock()
        mock_window._subscriptions_cleaned = False
        controller = DummyLifecycleController(mock_manager, mock_window)

        monkeypatch.setattr(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.get_active_game_id",
            lambda: "test_game",
        )
        monkeypatch.setattr(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.run_in_background",
            lambda task, on_success=None, on_error=None, **_kw: (
                on_success(task()) if on_success else task()
            ),
        )

        before = len(event_bus._subscribers.get(ProfileActivated, []))
        controller._start_async_collision_check("test_game")
        after = len(event_bus._subscribers.get(ProfileActivated, []))
        assert after == before
    finally:
        db.close()


pytestmark = pytest.mark.usefixtures("test_plugin")
