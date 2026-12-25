"""Unit and integration tests for core manager features and workflows."""

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.events import ProfileActivated, event_bus
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import DeployOrderTier
from dunamodmanager.core.models.recipe import RecipeType, StagingRecipe
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeployOrderConfig
from dunamodmanager.core.plugins.registry import plugin_registry


def test_profile_lifecycle(tmp_env):
    """Test duplicate, export, import, and apply loadout."""
    manager: ModManager = tmp_env["manager"]
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    parent_2 = _mod_identity(manager.db, "test_game", "101")
    game_name = tmp_env["game_domain"]
    tmp_path: Path = tmp_env["tmp_path"]

    # 1. Create and snapshot profile
    manager.create_profile(game_name, "prof1", "Alpha Loadout")
    dummy_mods = [
        {
            "mod_uid": parent_1,
            "title": "Mod 10",
            "active_file_name": "mod10.zip",
            "active_status": "Enabled",
        },
        {
            "mod_uid": parent_2,
            "title": "Mod 20",
            "active_file_name": "mod20.zip",
            "active_status": "Downloaded",
        },
    ]
    manager.profile_service.save_current_loadout_to_profile(game_name, "prof1", dummy_mods)

    profiles = manager.get_profiles(game_name)
    assert any(p["profile_id"] == "prof1" for p in profiles)

    # 2. Duplicate profile
    dup_id = manager.duplicate_profile(game_name, "prof1", "Alpha Clone")
    assert dup_id != "prof1"
    dup_states = manager.profile_service.get_profile_states(game_name, dup_id)
    assert "mod10.zip" in dup_states

    # 3. Export profile
    export_file = tmp_path / "alpha_export.json"
    manager.export_profile(game_name, "prof1", export_file)
    assert export_file.is_file()

    content = json.loads(export_file.read_text(encoding="utf-8"))
    assert content["profile_name"] == "Alpha Loadout"
    assert len(content["states"]) > 0

    # 4. Import profile
    imported_id = manager.import_profile(game_name, export_file)
    assert imported_id
    imported_states = manager.profile_service.get_profile_states(game_name, imported_id)
    assert len(imported_states) > 0

    # 5. Apply profile loadout (mocking enable/stage/disable methods)
    mock_mgr = MagicMock()
    mock_mgr.get_local_mods.return_value = [
        {
            "mod_uid": parent_1,
            "title": "Mod 10",
            "active_file_name": "mod10.zip",
            "active_status": "Downloaded",
        },
        {
            "mod_uid": parent_2,
            "title": "Mod 20",
            "active_file_name": "mod20.zip",
            "active_status": "Enabled",
        },
    ]
    res = manager.profile_service.apply_profile_loadout(game_name, "prof1", mock_mgr)
    assert res["enabled"] == 1
    assert res["disabled"] == 1
    mock_mgr.enable_mod.assert_called_once_with(
        game_name,
        parent_1,
        "Mod 10",
        "mod10.zip",
        profile_id="prof1",
        deploy_order_map={},
        sync_profile_states=False,
    )
    mock_mgr.disable_mod.assert_called_once_with(
        game_name, parent_2, "Mod 20", "mod20.zip", sync_profile_states=False
    )


def test_profile_deletion_safety(tmp_env):
    """Test safety invariants when deleting profiles: default and active cannot be deleted."""
    manager: ModManager = tmp_env["manager"]
    game_name = tmp_env["game_domain"]
    db: DatabaseManager = tmp_env["db"]
    parent_1 = _mod_identity(db, "test_game", "100")

    # Initialize default profile
    db.profiles.ensure_default_profile(game_name)

    # 1. Attempt to delete default profile
    with pytest.raises(ValueError, match="Cannot delete the default profile"):
        manager.delete_profile(game_name, "default")

    # 2. Create another profile and make it active
    manager.create_profile(game_name, parent_1, "Active Beta")
    manager.activate_profile(game_name, parent_1, apply_loadout=False)

    # 3. Attempt to delete currently active profile
    with pytest.raises(ValueError, match="Cannot delete the active profile"):
        manager.delete_profile(game_name, parent_1)

    # 4. Switch back to default and delete inactive profile
    manager.activate_profile(game_name, "default", apply_loadout=False)

    # Attach recipe and overwrite to prof_active to ensure full cascade cleanup
    recipe = StagingRecipe(
        game_id=game_name,
        mod_uid=_mod_identity(db, "test_game", "101"),
        profile_id=parent_1,
        recipe_type=RecipeType.FILE_FILTER,
        excluded_patterns=["*.txt"],
    )
    db.recipes.save_recipe(recipe)
    db.overwrites.set_mod_overwrite(
        game_name,
        parent_1,
        _mod_identity(db, "test_game", "101"),
        _mod_identity(db, "test_game", "102"),
    )

    manager.delete_profile(game_name, parent_1)

    # Verify all records associated with prof_active are purged
    profiles = manager.get_profiles(game_name)
    assert not any(p["profile_id"] == parent_1 for p in profiles)
    assert (
        db.recipes.get_recipe(game_name, _mod_identity(db, "test_game", "101"), profile_id=parent_1)
        is None
    )
    assert len(db.overwrites.get_mod_overwrites(game_name, parent_1)) == 0


def test_profile_duplication_cascades(tmp_env):
    """Test that duplicating a profile clones states, deploy orders, recipes, and overwrites."""
    manager: ModManager = tmp_env["manager"]
    game_name = tmp_env["game_domain"]
    db: DatabaseManager = tmp_env["db"]
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")

    # 1. Create base profile with state, deploy order, recipe, and overwrite
    manager.create_profile(game_name, parent_1, "Source Profile")
    manager.profile_service.save_current_loadout_to_profile(
        game_name,
        parent_1,
        [{"mod_uid": parent_2, "file_name": "mod50.zip", "status": "Enabled"}],
    )
    db.deploy_order.set_batch_mod_orders(game_name, parent_1, [(parent_2, 10)])

    recipe = StagingRecipe(
        game_id=game_name,
        mod_uid=parent_2,
        profile_id=parent_1,
        recipe_type=RecipeType.FILE_FILTER,
        excluded_patterns=["*.bak"],
    )
    db.recipes.save_recipe(recipe)
    db.overwrites.set_mod_overwrite(
        game_name, parent_1, parent_2, _mod_identity(db, "test_game", "51")
    )

    # 2. Duplicate profile
    new_pid = manager.duplicate_profile(game_name, parent_1, "Cloned Profile")

    # 3. Assert full cascade copy
    cloned_states = manager.profile_service.get_profile_states(game_name, new_pid)
    assert "mod50.zip" in cloned_states

    cloned_orders = db.deploy_order.get_ordered_mods(game_name, new_pid)
    assert any(str(r["mod_uid"]) == parent_2 and int(r["order_index"]) == 10 for r in cloned_orders)

    cloned_recipe = db.recipes.get_recipe(game_name, parent_2, profile_id=new_pid)
    assert cloned_recipe is not None
    assert cloned_recipe.profile_id == new_pid
    assert cloned_recipe.excluded_patterns == ["*.bak"]

    cloned_overwrites = db.overwrites.get_mod_overwrites(game_name, new_pid)
    assert len(cloned_overwrites) == 1
    assert str(cloned_overwrites[0]["dominant_mod_uid"]) == parent_2
    assert str(cloned_overwrites[0]["subordinate_mod_uid"]) == _mod_identity(db, "test_game", "51")


def test_profile_renaming(tmp_env):
    """Test profile renaming functionality and validation."""
    manager: ModManager = tmp_env["manager"]
    game_name = tmp_env["game_domain"]

    manager.create_profile(game_name, "p1", "Original Name")
    manager.create_profile(game_name, "p2", "Another Name")

    # 1. Successful rename
    manager.rename_profile(game_name, "p1", "Renamed Success")
    profiles = manager.get_profiles(game_name)
    p1 = next(p for p in profiles if p["profile_id"] == "p1")
    assert p1["name"] == "Renamed Success"

    # 2. Reject empty name
    with pytest.raises(ValueError, match="cannot be empty"):
        manager.rename_profile(game_name, "p1", "   ")

    # 3. Reject duplicate name
    with pytest.raises(ValueError, match="already exists"):
        manager.rename_profile(game_name, "p1", "Another Name")


def test_profile_event_deduplication(tmp_env):
    """Test that activating a profile emits ProfileActivated exactly once."""
    manager: ModManager = tmp_env["manager"]
    game_name = tmp_env["game_domain"]

    manager.create_profile(game_name, "p_event", "Event Profile")

    received_events: list[ProfileActivated] = []

    def _listener(evt: ProfileActivated) -> None:
        if evt.profile_id == "p_event":
            received_events.append(evt)

    unsub = event_bus.subscribe(ProfileActivated, _listener)
    try:
        manager.activate_profile(game_name, "p_event", apply_loadout=False)
        assert len(received_events) == 1
    finally:
        unsub()


def test_game_running_guard(tmp_env):
    """Test that profile switching is blocked if game process is running."""
    manager: ModManager = tmp_env["manager"]
    game_name = tmp_env["game_domain"]

    manager.db.profiles.ensure_default_profile(game_name)
    manager.create_profile(game_name, "p_run", "Run Guard Profile")
    original_profile = manager.get_active_profile(game_name)
    assert original_profile is not None
    assert original_profile["profile_id"] == "default"

    # Mock launcher_service.is_game_running to return True
    manager.launcher_service.is_game_running = MagicMock(return_value=True)

    with pytest.raises(RuntimeError, match="Cannot switch profiles while .* is running"):
        manager.activate_profile(game_name, "p_run")

    assert manager.get_active_profile(game_name) == original_profile


def test_profile_delta_deployment(tmp_env):
    """Test differential deployment: unmodified mods are untouched, disabled mods are preserved."""
    manager: ModManager = tmp_env["manager"]
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    parent_2 = _mod_identity(manager.db, "test_game", "101")
    parent_3 = _mod_identity(manager.db, "test_game", "102")
    game_name = tmp_env["game_domain"]

    manager.create_profile(game_name, "prof_delta", "Delta Target")
    manager.profile_service.save_current_loadout_to_profile(
        game_name,
        "prof_delta",
        [
            {"mod_uid": parent_2, "file_name": "b.zip", "status": "Enabled"},
            {"mod_uid": parent_3, "file_name": "c.zip", "status": "Enabled"},
            {"mod_uid": parent_1, "file_name": "a.zip", "status": "Downloaded"},
        ],
    )

    mock_mgr = MagicMock()
    # Currently: Mod A and Mod B are Enabled, Mod C is Downloaded
    mock_mgr.get_local_mods.return_value = [
        {
            "mod_uid": parent_1,
            "title": "Mod A",
            "active_file_name": "a.zip",
            "active_status": "Enabled",
        },
        {
            "mod_uid": parent_2,
            "title": "Mod B",
            "active_file_name": "b.zip",
            "active_status": "Enabled",
        },
        {
            "mod_uid": parent_3,
            "title": "Mod C",
            "active_file_name": "c.zip",
            "active_status": "Downloaded",
        },
    ]

    res = manager.profile_service.apply_profile_loadout(game_name, "prof_delta", mock_mgr)

    assert res["disabled"] == 1
    assert res["enabled"] == 1
    assert res["reordered"] == 0

    # Mod A should be disabled
    mock_mgr.disable_mod.assert_called_once_with(
        game_name, parent_1, "Mod A", "a.zip", sync_profile_states=False
    )
    # unstage_mod must NEVER be called (non-destructive disable)
    assert not hasattr(mock_mgr, "unstage_mod") or mock_mgr.unstage_mod.call_count == 0

    # Mod C should be enabled
    mock_mgr.enable_mod.assert_called_once_with(
        game_name,
        parent_3,
        "Mod C",
        "c.zip",
        profile_id="prof_delta",
        deploy_order_map={},
        sync_profile_states=False,
    )

    # Mod B was enabled in both with same order -> completely untouched!
    enabled_calls = [call.args[1] for call in mock_mgr.enable_mod.call_args_list]
    disabled_calls = [call.args[1] for call in mock_mgr.disable_mod.call_args_list]
    assert parent_2 not in enabled_calls
    assert parent_2 not in disabled_calls


def test_profile_delta_reordering(tmp_env, monkeypatch):
    """Test differential reordering: mods with changed load order between profiles are relinked."""
    manager: ModManager = tmp_env["manager"]
    game_name = tmp_env["game_domain"]
    db: DatabaseManager = tmp_env["db"]
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    parent_3 = _mod_identity(db, "test_game", "102")

    plugin = BaseGamePlugin(
        game_id="TestGame",
        domain_name="test_game",
        display_name="Test Game",
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            target_patterns=["archive/*.pak"],
            prefix_format="{index:04d}_",
        ),
    )
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda g: plugin)
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda g: plugin)

    # Active profile: mod_x has order 10
    db.profiles.ensure_default_profile(game_name)
    db.deploy_order.set_batch_mod_orders(game_name, parent_1, [(parent_3, 10)])

    # Target profile: mod_x has order 50
    manager.create_profile(game_name, parent_2, "Reorder Target")
    manager.profile_service.save_current_loadout_to_profile(
        game_name,
        parent_2,
        [{"mod_uid": parent_3, "file_name": "x.zip", "status": "Enabled"}],
    )
    db.deploy_order.set_batch_mod_orders(game_name, parent_2, [(parent_3, 50)])

    mock_mgr = MagicMock()
    mock_mgr.get_local_mods.return_value = [
        {
            "mod_uid": parent_3,
            "title": "Mod X",
            "active_file_name": "x.zip",
            "active_status": "Enabled",
        },
    ]

    res = manager.profile_service.apply_profile_loadout(game_name, parent_2, mock_mgr)

    assert res["reordered"] == 1
    mock_mgr.disable_mod.assert_not_called()
    mock_mgr.enable_mod.assert_not_called()
    mock_mgr.deploy_order_service.relink_mod.assert_called_once_with(
        game_name, parent_3, profile_id=parent_2
    )


def test_profile_switch_atomic_rollback_on_failure(tmp_env):
    """Test that if an error occurs during profile switch, applied changes are rolled back."""
    manager: ModManager = tmp_env["manager"]
    game_name = tmp_env["game_domain"]
    db: DatabaseManager = tmp_env["db"]
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    parent_3 = _mod_identity(db, "test_game", "102")

    db.profiles.ensure_default_profile(game_name)

    manager.create_profile(game_name, "prof_fail", "Failing Target")
    manager.profile_service.save_current_loadout_to_profile(
        game_name,
        "prof_fail",
        [
            {"mod_uid": parent_2, "file_name": "1.zip", "status": "Enabled"},
            {"mod_uid": parent_3, "file_name": "2.zip", "status": "Enabled"},
            {"mod_uid": parent_1, "file_name": "3.zip", "status": "Downloaded"},
        ],
    )

    mock_mgr = MagicMock()
    mock_mgr.get_local_mods.return_value = [
        {
            "mod_uid": parent_1,
            "title": "Mod 3",
            "active_file_name": "3.zip",
            "active_status": "Enabled",
        },
        {
            "mod_uid": parent_2,
            "title": "Mod 1",
            "active_file_name": "1.zip",
            "active_status": "Downloaded",
        },
        {
            "mod_uid": parent_3,
            "title": "Mod 2",
            "active_file_name": "2.zip",
            "active_status": "Downloaded",
        },
    ]

    # Disable mod_3 succeeds, enable mod_1 succeeds, enable mod_2 throws an OSError
    def _enable_side_effect(game, mid, title, file_name, **kwargs):
        if mid == parent_3:
            raise OSError("Simulated disk error during deployment")
        return []

    mock_mgr.enable_mod.side_effect = _enable_side_effect

    with pytest.raises(
        RuntimeError, match="Failed switching to profile 'prof_fail'.*Rollback completed"
    ):
        manager.profile_service.apply_profile_loadout(game_name, "prof_fail", mock_mgr)

    # Verify rollback calls:
    # 1. mod_1 (which was enabled) must be disabled
    # 2. mod_3 (which was disabled) must be re-enabled back to default
    mock_mgr.disable_mod.assert_any_call(game_name, parent_2, "Mod 1", "1.zip")
    mock_mgr.enable_mod.assert_any_call(
        game_name, parent_1, "Mod 3", "3.zip", profile_id="default", deploy_order_map={}
    )

    # Active profile must NOT be prof_fail
    active = manager.get_active_profile(game_name)
    assert active is not None
    assert active["profile_id"] != "prof_fail"


def test_profile_service_normalizes_display_alias_on_new_data(tmp_path, request):
    """New profile writes use canonical domains and UUID parent references."""
    db = DatabaseManager(tmp_path / "profiles.sqlite")
    request.addfinalizer(db.close)
    manager = ModManager(db=db)
    request.addfinalizer(manager.close)
    uid = _mod_identity(db, "test_game", "100")
    manager.create_profile("Test Game", "profile", "Test Profile")
    manager.profile_service.save_current_loadout_to_profile(
        "Test Game",
        "profile",
        [
            {"mod_uid": uid, "file_name": "first.zip", "status": "Enabled"},
        ],
    )
    states = db.profiles.get_profile_states("test_game", "profile")
    assert len(states) == 1
    assert states[0]["mod_uid"] == uid and states[0]["file_name"] == "first.zip"
    with pytest.raises(ValueError):
        db.profiles.get_profiles("Test Game")


def test_active_profile_state_sync_on_local_file_update(tmp_env):
    """Test that updating local files automatically keeps the active profile state in sync."""
    manager: ModManager = tmp_env["manager"]
    game_name = tmp_env["game_domain"]
    db: DatabaseManager = tmp_env["db"]

    db.profiles.ensure_default_profile(game_name)

    uid = _mod_identity(db, "test_game", "600")
    db.save_local_file("test_game", uid, "mod_live.zip", "Downloaded")
    db.update_local_file_status("test_game", "mod_live.zip", "Enabled")

    states = manager.profile_service.get_profile_states(game_name, "default")
    assert "mod_live.zip" in states
    assert states["mod_live.zip"]["status"] == "Enabled"


def test_get_local_mods_profile_projection(tmp_env):
    """Test that get_local_mods projects statuses from inactive profile states."""
    manager: ModManager = tmp_env["manager"]
    game_name = tmp_env["game_domain"]
    db: DatabaseManager = tmp_env["db"]
    parent_1 = _mod_identity(db, "test_game", "100")

    db.profiles.ensure_default_profile(game_name)
    manager.create_profile(game_name, "prof_custom", "Custom Profile")
    db.profiles.save_profile_state(
        game_name,
        "prof_custom",
        [{"mod_uid": parent_1, "file_name": "f1.zip", "status": "Disabled"}],
    )

    manager.local_mod_scanner = MagicMock()
    manager.local_mod_scanner.scan_local_mods.return_value = [
        {
            "mod_uid": parent_1,
            "title": "Mod 1",
            "active_file_name": "f1.zip",
            "active_status": "Enabled",
            "status": "1 Enabled",
            "files": [{"file_name": "f1.zip", "status": "Enabled"}],
        }
    ]

    active_mods = manager.get_local_mods(game_name, profile_id="default")
    assert active_mods[0]["active_status"] == "Enabled"

    custom_mods = manager.get_local_mods(game_name, profile_id="prof_custom")
    assert custom_mods[0]["active_status"] == "Disabled"
    assert "Disabled" in custom_mods[0]["status"]


def test_profile_duplication_preserves_four_tuple_deploy_orders(tmp_env) -> None:
    """Test that duplicating a profile preserves (mod_uid, tier, tier_index, order_index)."""
    manager: ModManager = tmp_env["manager"]
    game_name = tmp_env["game_domain"]
    db: DatabaseManager = tmp_env["db"]
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    parent_3 = _mod_identity(db, "test_game", "102")
    parent_4 = _mod_identity(db, "test_game", "103")

    manager.create_profile(game_name, parent_1, "Original Profile")
    manager.profile_service.save_current_loadout_to_profile(
        game_name,
        parent_1,
        [
            {"mod_uid": parent_2, "file_name": "m1.zip", "status": "Enabled"},
            {"mod_uid": parent_3, "file_name": "m2.zip", "status": "Enabled"},
            {"mod_uid": parent_4, "file_name": "m3.zip", "status": "Enabled"},
        ],
    )
    db.deploy_order.set_batch_mod_orders(
        game_name,
        parent_1,
        [
            (parent_2, DeployOrderTier.HEAD, 1, 100),
            (parent_3, DeployOrderTier.BODY, 2, 1020),
            (parent_4, DeployOrderTier.TAIL, 3, 9030),
        ],
    )

    cloned_pid = manager.duplicate_profile(game_name, parent_1, "Cloned Profile")
    cloned_orders = db.deploy_order.get_ordered_mods(game_name, cloned_pid)
    assert len(cloned_orders) == 3

    order_map = {
        str(r["mod_uid"]): (str(r["tier"]), int(r["tier_index"]), int(r["order_index"]))
        for r in cloned_orders
    }
    assert order_map[parent_2] == (DeployOrderTier.HEAD, 1, 100)
    assert order_map[parent_3] == (DeployOrderTier.BODY, 2, 1020)
    assert order_map[parent_4] == (DeployOrderTier.TAIL, 3, 9030)


def test_profile_delta_reordering_effective_prefix_optimization(tmp_env, monkeypatch) -> None:
    """Test that delta reordering skips mods whose effective prefixes are identical."""
    manager: ModManager = tmp_env["manager"]
    game_name = tmp_env["game_domain"]
    game_domain = tmp_env["game_domain"]
    db: DatabaseManager = tmp_env["db"]
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    parent_3 = _mod_identity(db, "test_game", "102")
    tmp_path = tmp_env["tmp_path"]

    # Active profile: mod_body has index 1000 (BODY) -> prefix ""
    db.profiles.ensure_default_profile(game_name)
    db.deploy_order.set_batch_mod_orders(
        game_domain, parent_1, [(parent_3, DeployOrderTier.BODY, 1, 1000)]
    )

    # Target profile: mod_body has index 1020 (BODY) -> prefix "" in sparse mode
    manager.create_profile(game_name, parent_2, "Sparse Target")
    manager.profile_service.save_current_loadout_to_profile(
        game_name,
        parent_2,
        [{"mod_uid": parent_3, "file_name": "body.zip", "status": "Enabled"}],
    )
    db.deploy_order.set_batch_mod_orders(
        game_domain, parent_2, [(parent_3, DeployOrderTier.BODY, 2, 1020)]
    )

    # Create mock plugin with sparse prefix rename
    plugin = BaseGamePlugin(
        game_id="Test Game",
        domain_name=game_domain,
        display_name="Test Game",
        deployment_root=tmp_path / "game_dir",
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            target_patterns=["mods/*.pak"],
        ),
    )
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda g: plugin)

    mock_mgr = MagicMock()
    mock_mgr.get_local_mods.return_value = [
        {
            "mod_uid": parent_3,
            "title": "Mod Body",
            "active_file_name": "body.zip",
            "active_status": "Enabled",
        },
    ]

    res = manager.profile_service.apply_profile_loadout(game_name, parent_2, mock_mgr)

    # Because both effective prefixes are "" (BODY tier in sparse mode), zero relinking is needed!
    assert res["reordered"] == 0
    mock_mgr.disable_mod.assert_not_called()
    mock_mgr.enable_mod.assert_not_called()


def test_profile_duplication_preserves_plugin_load_order(tmp_env) -> None:
    """Test that duplicating a profile clones plugin_load_order rows for Bethesda games."""
    manager: ModManager = tmp_env["manager"]
    game_name = tmp_env["game_domain"]
    db: DatabaseManager = tmp_env["db"]

    first = _mod_identity(db, "test_game", "300")
    second = _mod_identity(db, "test_game", "400")
    manager.create_profile(game_name, "prof_beth", "Bethesda Profile")
    db.deploy_order.set_plugin_load_orders(
        game_name,
        "prof_beth",
        [
            ("BaseMaster.esm", 0, 1, None, "HEAD"),
            ("ModA_Main.esp", 10, 1, first, "BODY"),
            ("ModB.esp", 20, 0, second, "BODY"),
            ("ModA_Patch.esp", 30, 1, first, "BODY"),
        ],
    )

    cloned_pid = manager.duplicate_profile(game_name, "prof_beth", "Cloned Bethesda Profile")
    cloned_plugins = db.deploy_order.get_plugin_load_orders(game_name, cloned_pid)
    assert len(cloned_plugins) == 4
    assert [
        (r["plugin_name"], int(r["load_index"]), int(r["enabled"]), r["mod_uid"])
        for r in cloned_plugins
    ] == [
        ("BaseMaster.esm", 0, 1, None),
        ("ModA_Main.esp", 10, 1, first),
        ("ModB.esp", 20, 0, second),
        ("ModA_Patch.esp", 30, 1, first),
    ]


def test_profile_delta_reordering_skips_non_orderable_staged_mods(tmp_env, monkeypatch) -> None:
    """Test that apply_profile_loadout skips to_reorder for staged mods without orderable files."""
    from dunamodmanager.core.config import config

    manager: ModManager = tmp_env["manager"]
    game_name = tmp_env["game_domain"]
    game_domain = tmp_env["game_domain"]
    db: DatabaseManager = tmp_env["db"]
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    parent_3 = _mod_identity(db, "test_game", "102")
    tmp_path = tmp_env["tmp_path"]

    # Create staging dir for script_mod containing only a non-orderable .lua file
    staging_root = config.get_game_staging_dir(game_domain)
    mod_staging = staging_root / f"Script_Mod_{parent_3}"
    mod_staging.mkdir(parents=True, exist_ok=True)
    (mod_staging / "init.lua").write_text("print('hello')", encoding="utf-8")

    db.profiles.ensure_default_profile(game_name)
    db.deploy_order.set_batch_mod_orders(
        game_domain, parent_1, [(parent_3, DeployOrderTier.HEAD, 1, 100)]
    )

    manager.create_profile(game_name, parent_2, "Script Target")
    manager.profile_service.save_current_loadout_to_profile(
        game_name,
        parent_2,
        [{"mod_uid": parent_3, "file_name": "script.zip", "status": "Enabled"}],
    )
    db.deploy_order.set_batch_mod_orders(
        game_domain, parent_2, [(parent_3, DeployOrderTier.TAIL, 1, 9010)]
    )

    plugin = BaseGamePlugin(
        game_id="Test Game",
        domain_name=game_domain,
        display_name="Test Game",
        deployment_root=tmp_path / "game_dir",
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            target_patterns=["archive/*.pak"],
            prefix_format="{index:04d}_",
        ),
    )
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda g: plugin)
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda g: plugin)

    mock_mgr = MagicMock()
    mock_mgr.deploy_order_service = manager.deploy_order_service
    mock_mgr.get_local_mods.return_value = [
        {
            "mod_uid": parent_3,
            "title": "Script Mod",
            "active_file_name": "script.zip",
            "active_status": "Enabled",
        },
    ]

    res = manager.profile_service.apply_profile_loadout(game_name, parent_2, mock_mgr)
    assert res["reordered"] == 0


def _fixture_uid(label):
    from uuid import NAMESPACE_URL, uuid5

    return str(uuid5(NAMESPACE_URL, "dmm-test:" + label))


def _mod_identity(database, game_domain, provider_id):
    """Allocate fixture parents through the real identity registry."""
    from dunamodmanager.core.db.repositories.mod_identities_repo import ModIdentitiesRepository
    from dunamodmanager.core.models.enums import ModSourceType
    from dunamodmanager.core.models.mod_identity import ProviderModReference

    connection = getattr(database, "conn_mgr", database)
    return (
        ModIdentitiesRepository(connection)
        .get_or_create(ProviderModReference(game_domain, ModSourceType.NEXUS, provider_id))
        .mod_uid
    )


def test_duplicate_display_name_copies_all_profile_data_and_rolls_back_on_error(
    tmp_env, monkeypatch
) -> None:
    import sqlite3

    db = tmp_env["db"]
    service = tmp_env["manager"].profile_service
    from dunamodmanager.core.parser import clear_game_domain_cache

    plugin = BaseGamePlugin("test_game", "test_game", "Test Game")
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda _: plugin)
    clear_game_domain_cache()
    first = _mod_identity(db, "test_game", "801")
    second = _mod_identity(db, "test_game", "802")
    service.create_profile("test_game", "source", "Source")
    db.profiles.save_profile_state(
        "test_game", "source", [{"mod_uid": first, "file_name": "a.zip", "status": "Staged"}]
    )
    db.deploy_order.set_batch_mod_orders("test_game", "source", [(first, "BODY", 0, 1)])
    db.deploy_order.set_plugin_load_orders(
        "test_game", "source", [("test.esp", 0, 1, first, "BODY")]
    )
    db.recipes.save_recipe(
        StagingRecipe(
            game_id="test_game",
            mod_uid=first,
            profile_id="source",
            recipe_type=RecipeType.FILE_FILTER,
            excluded_patterns=["*.txt"],
        )
    )
    db.overwrites.set_mod_overwrite("test_game", "source", first, second)
    clone = service.duplicate_profile("Test Game", "source", "Clone")
    assert len(db.profiles.get_profile_states("test_game", clone)) == 1
    assert len(db.deploy_order.get_ordered_mods("test_game", clone)) == 1
    assert len(db.deploy_order.get_plugin_load_orders("test_game", clone)) == 1
    assert any(r.profile_id == clone for r in db.recipes.list_recipes_for_game("test_game"))
    assert len(db.overwrites.get_mod_overwrites("test_game", clone)) == 1
    before = len(db.profiles.get_profiles("test_game"))
    monkeypatch.setattr(
        db.recipes, "save_recipe", MagicMock(side_effect=sqlite3.OperationalError("disk full"))
    )
    with pytest.raises(sqlite3.OperationalError, match="disk full"):
        service.duplicate_profile("Test Game", "source", "Broken")
    assert len(db.profiles.get_profiles("test_game")) == before
    clear_game_domain_cache()


def test_native_profile_status_round_trip_and_corrupt_text(tmp_env) -> None:
    from dunamodmanager.core.models.enums import ModStatus

    db = tmp_env["db"]
    service = tmp_env["manager"].profile_service
    service.create_profile("test_game", "source", "Source")
    statuses = [
        ModStatus.STAGED,
        ModStatus.DISABLED,
        ModStatus.ACTIVE_TOOL,
        ModStatus.ENABLED,
        ModStatus.DOWNLOADED,
    ]
    states = [
        {
            "mod_uid": _mod_identity(db, "test_game", str(900 + i)),
            "file_name": f"file{i}.zip",
            "status": status.value,
        }
        for i, status in enumerate(statuses)
    ]
    db.profiles.save_profile_state("test_game", "source", states)
    path = tmp_env["tmp_path"] / "profile.json"
    service.export_profile("test_game", "source", path)
    imported, _ = service.import_profile_detailed("test_game", path, local_mods=[])
    actual = service.get_profile_states("test_game", imported)
    assert {name: row["status"] for name, row in actual.items()} == {
        state["file_name"]: state["status"] for state in states
    }
    before = len(service.get_profiles("test_game"))
    for text in ('{"states": [', "[broken]"):
        with pytest.raises(ValueError):
            service.import_profile_from_text("test_game", text, local_mods=[])
    assert len(service.get_profiles("test_game")) == before


def test_profile_budget_refusal_preserves_profile_and_identities(tmp_env, monkeypatch):
    from dunamodmanager.core.services import profile_importers

    db = tmp_env["db"]
    service = tmp_env["manager"].profile_service
    service.create_profile("test_game", "existing", "Existing")
    profiles = service.get_profiles("test_game")
    with db.get_connection() as conn:
        identities = conn.execute("SELECT * FROM mod_identities").fetchall()
    monkeypatch.setattr(profile_importers, "MAX_PROFILE_ITEMS", 1)
    with pytest.raises(ValueError):
        service.import_profile_from_text(
            "test_game", "nxm://test_game/mods/1 nxm://test_game/mods/2", local_mods=[]
        )
    assert service.get_profiles("test_game") == profiles
    with db.get_connection() as conn:
        assert conn.execute("SELECT * FROM mod_identities").fetchall() == identities


@pytest.mark.parametrize("strategy", ["plugins_txt", "text_lines"])
@pytest.mark.parametrize("failure", ["sync", "activation", "rollback"])
def test_profile_switch_restores_load_order_on_failure(
    tmp_env, monkeypatch, strategy, failure
) -> None:
    from dunamodmanager.core.services.bethesda.plugins_txt_service import PluginsTxtSyncService
    from dunamodmanager.core.services.manifest.sync_service import ManifestSyncService

    db = tmp_env["db"]
    service = tmp_env["manager"].profile_service
    db.profiles.ensure_default_profile("test_game")
    service.create_profile("test_game", "target", "Target")
    order_kwargs = (
        {"plugins_txt_path": str(tmp_env["tmp_path"] / "order.txt")}
        if strategy == "plugins_txt"
        else {"output_file": "order.txt"}
    )
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=tmp_env["tmp_path"],
        deploy_order=DeployOrderConfig(enabled=True, strategy=strategy, **order_kwargs),
    )
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda _: plugin)
    path = tmp_env["tmp_path"] / "order.txt"
    path.write_text("default")
    calls = []

    def sync(_self, _plugin, *, profile_id, **kwargs):
        calls.append(profile_id)
        if strategy == "text_lines":
            assert kwargs["raise_on_error"] is True
        path.write_text(profile_id)
        if (failure == "sync" and profile_id == "target") or (
            failure == "rollback" and strategy != "plugins_txt" and profile_id == "default"
        ):
            raise OSError("disk full")
        return True

    cls = PluginsTxtSyncService if strategy == "plugins_txt" else ManifestSyncService
    monkeypatch.setattr(
        cls, "sync_plugins_txt" if strategy == "plugins_txt" else "sync_manifest", sync
    )
    if strategy == "plugins_txt" and failure == "rollback":
        from dunamodmanager.core.services import profile_service as profile_service_mod

        orig_write = profile_service_mod.atomic_write_bytes

        def fail_restore(target_path, data, *args, **kwargs):
            if target_path == path:
                raise OSError("disk full")
            return orig_write(target_path, data, *args, **kwargs)

        monkeypatch.setattr(profile_service_mod, "atomic_write_bytes", fail_restore)
    if failure != "sync":
        monkeypatch.setattr(
            service, "activate_profile", MagicMock(side_effect=OSError("activation failed"))
        )
    mock_mgr = MagicMock()
    mock_mgr.get_local_mods.return_value = []
    with pytest.raises(RuntimeError) as exc:
        service.apply_profile_loadout("test_game", "target", mock_mgr)
    expected_calls = ["target"] if strategy == "plugins_txt" else ["target", "default"]
    assert calls == expected_calls
    assert db.profiles.get_active_profile("test_game")["profile_id"] == "default"
    if failure == "rollback":
        assert "Rollback incomplete" in str(exc.value)
        assert "disk full" in str(exc.value)
    else:
        assert path.read_text() == "default"
        assert "Rollback completed" in str(exc.value)


@pytest.mark.parametrize("from_file", [False, True])
def test_profile_import_rolls_back_identities_and_profile_on_save_failure(
    tmp_env, monkeypatch, from_file
) -> None:
    import sqlite3

    db = tmp_env["db"]
    service = tmp_env["manager"].profile_service
    with db.get_connection() as conn:
        before = conn.execute("SELECT COUNT(*) FROM mod_identities").fetchone()[0]
    monkeypatch.setattr(
        db.profiles,
        "save_profile_state",
        MagicMock(side_effect=sqlite3.OperationalError("disk full")),
    )
    with pytest.raises(sqlite3.OperationalError, match="disk full"):
        if from_file:
            path = tmp_env["tmp_path"] / "modlist.txt"
            path.write_text("+Synthetic Mod\n")
            service.import_profile_detailed("test_game", path, local_mods=[])
        else:
            service.import_profile_from_text("test_game", "+Synthetic Mod\n", local_mods=[])
    with db.get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM mod_identities").fetchone()[0] == before
    assert service.get_profiles("test_game") == []


def test_profile_switch_forwards_deploy_order_service_to_bethesda_sync(
    tmp_env, monkeypatch
) -> None:
    """Profile switching passes the active deploy_order_service into PluginsTxtSyncService."""
    from unittest.mock import patch

    db = tmp_env["db"]
    service = tmp_env["manager"].profile_service
    db.profiles.ensure_default_profile("test_game")
    service.create_profile("test_game", "target", "Target")
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=tmp_env["tmp_path"],
        deploy_order=DeployOrderConfig(enabled=True, strategy="plugins_txt"),
    )
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda _: plugin)

    order_svc = MagicMock()
    mock_mgr = MagicMock()
    mock_mgr.deploy_order_service = order_svc
    mock_mgr.get_local_mods.return_value = []

    with patch(
        "dunamodmanager.core.services.bethesda.plugins_txt_service.PluginsTxtSyncService"
    ) as mock_cls:
        service.apply_profile_loadout("test_game", "target", mock_mgr)

    mock_cls.assert_called_once_with(db, deploy_order_service=order_svc)
    mock_cls.return_value.sync_plugins_txt.assert_called_once_with(plugin, profile_id="target")


def test_profile_switch_rolls_back_when_manifest_sync_returns_false(tmp_env, monkeypatch) -> None:
    """A falsy sync_manifest result aborts the profile switch and rolls back."""
    from unittest.mock import patch

    db = tmp_env["db"]
    service = tmp_env["manager"].profile_service
    db.profiles.ensure_default_profile("test_game")
    service.create_profile("test_game", "target", "Target")
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=tmp_env["tmp_path"],
        deploy_order=DeployOrderConfig(
            enabled=True, strategy="text_lines", output_file="order.txt"
        ),
    )
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda _: plugin)

    mock_mgr = MagicMock()
    mock_mgr.get_local_mods.return_value = []

    calls: list[str] = []

    def fake_sync(_plugin, *, profile_id, **_kwargs):
        calls.append(profile_id)
        return profile_id == "default"

    with patch(
        "dunamodmanager.core.services.manifest.sync_service.ManifestSyncService"
    ) as mock_cls:
        mock_cls.return_value.sync_manifest.side_effect = fake_sync
        with pytest.raises(RuntimeError, match="Rollback completed"):
            service.apply_profile_loadout("test_game", "target", mock_mgr)

    assert calls == ["target", "default"]
    assert db.profiles.get_active_profile("test_game")["profile_id"] == "default"


def test_profile_and_mod_deletion_prune_staging_snapshots(tmp_env) -> None:
    """Deleting profiles, mods, or files removes matching snapshots without touching siblings."""
    from dunamodmanager.core.services.profile_service import (
        _persistent_profile_snapshot_dir,
        _profile_snapshot_root,
        prune_game_staging_snapshots,
        prune_mod_staging_snapshots,
    )

    db = tmp_env["db"]
    service = tmp_env["manager"].profile_service
    domain = tmp_env["game_domain"]
    service.create_profile(domain, "prof_a", "Profile A")
    service.create_profile(domain, "prof_b", "Profile B")

    uid_1 = _mod_identity(db, domain, "101")
    uid_2 = _mod_identity(db, domain, "102")

    snap_a_m1_f1 = _persistent_profile_snapshot_dir(domain, "prof_a", uid_1, "one.zip")
    snap_a_m1_f2 = _persistent_profile_snapshot_dir(domain, "prof_a", uid_1, "two.zip")
    snap_b_m1_f1 = _persistent_profile_snapshot_dir(domain, "prof_b", uid_1, "one.zip")
    snap_b_m2_f1 = _persistent_profile_snapshot_dir(domain, "prof_b", uid_2, "other.zip")
    txn_dir = _profile_snapshot_root(domain) / ".txn_inflight123"

    for path in (snap_a_m1_f1, snap_a_m1_f2, snap_b_m1_f1, snap_b_m2_f1, txn_dir):
        path.mkdir(parents=True, exist_ok=True)
        (path / "data.bin").write_bytes(b"payload")

    service.delete_profile(domain, "prof_a")
    assert not snap_a_m1_f1.exists()
    assert not snap_a_m1_f2.exists()
    assert snap_b_m1_f1.exists()
    assert snap_b_m2_f1.exists()
    assert txn_dir.exists()

    prune_mod_staging_snapshots(domain, uid_1)
    assert not snap_b_m1_f1.exists()
    assert snap_b_m2_f1.exists()
    assert txn_dir.exists()

    prune_game_staging_snapshots(domain)
    assert not snap_b_m2_f1.exists()
    assert txn_dir.exists()


def test_deletion_rollback_preserves_profile_staging_snapshots(tmp_env) -> None:
    """Snapshots must not be pruned when a file or mod deletion transaction rolls back."""
    import errno
    from unittest.mock import patch

    from dunamodmanager.core.services.profile_service import (
        _persistent_profile_snapshot_dir,
    )

    manager: ModManager = tmp_env["manager"]
    db: DatabaseManager = manager.db
    domain = tmp_env["game_domain"]
    dl_dir = manager.config.get_game_download_dir(domain)
    dl_dir.mkdir(parents=True, exist_ok=True)

    mod_uid = _mod_identity(db, domain, "301")
    archive_a = "sample_one.zip"
    archive_b = "sample_two.zip"
    for file_id, fname in (("1", archive_a), ("2", archive_b)):
        (dl_dir / fname).write_bytes(b"archive-data")
        db.save_local_file(
            game_id=domain,
            file_name=fname,
            status="Downloaded",
            mod_uid=mod_uid,
        )
        db.save_downloaded_archive(
            game_id=domain,
            mod_uid=mod_uid,
            file_id=file_id,
            file_name=fname,
            file_size=12,
            md5_hash="",
        )
    db.set_active_file(domain, mod_uid, "Sample Mod", archive_a)

    snap_a = _persistent_profile_snapshot_dir(domain, "default", mod_uid, archive_a)
    snap_b = _persistent_profile_snapshot_dir(domain, "default", mod_uid, archive_b)
    for snap in (snap_a, snap_b):
        snap.mkdir(parents=True, exist_ok=True)
        (snap / "payload.bin").write_bytes(b"snapshot")

    # 1. File deletion rollback keeps the snapshot intact.
    with (
        patch.object(
            db,
            "enqueue_cleanup",
            side_effect=OSError(errno.ENOSPC, "Disk full before commit"),
        ),
        pytest.raises(OSError, match="Disk full before commit"),
    ):
        manager.delete_local_file(domain, archive_a, mod_uid=mod_uid, title="Sample Mod")
    assert snap_a.is_dir()
    assert snap_b.is_dir()

    # 2. Mod deletion rollback keeps both snapshots intact.
    (dl_dir / archive_a).write_bytes(b"archive-data")
    with (
        patch.object(
            db,
            "enqueue_cleanup",
            side_effect=OSError(errno.ENOSPC, "Disk full before commit"),
        ),
        pytest.raises(OSError, match="Disk full before commit"),
    ):
        manager.delete_local_mod(domain, mod_uid, title="Sample Mod")
    assert snap_a.is_dir()
    assert snap_b.is_dir()

    # 3. Successful deletion prunes the matching snapshot while leaving the sibling intact.
    (dl_dir / archive_a).write_bytes(b"archive-data")
    (dl_dir / archive_b).write_bytes(b"archive-data")
    manager.delete_local_file(domain, archive_a, mod_uid=mod_uid, title="Sample Mod")
    assert not snap_a.exists()
    assert snap_b.is_dir()
