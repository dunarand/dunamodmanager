"""
Unit tests for recipe profile contracts, profile-switch deltas, multi-dimensional
edits, and scope promotion.

Verifies canonical profile key usage (profile_id), differential profile
switching with effective recipe comparison, lossless multi-dimensional recipe
edits, file-specific multi-package staging resolution, and explicit scope promotion.
"""

from __future__ import annotations

import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.models.recipe import RecipeType, StagingRecipe
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.strategies import CopyStrategy
from dunamodmanager.core.services.mod_service import ModService
from dunamodmanager.core.services.profile_service import ProfileService


def create_test_plugin(game_dir: Path) -> MagicMock:
    """Create a mock plugin fixture adhering to BaseGamePlugin spec."""
    plugin = MagicMock(spec=BaseGamePlugin)
    plugin.game_id = "test_game"
    plugin.domain_name = "test_game"
    plugin.display_name = "Test Game"
    plugin.deployment_root = game_dir
    plugin.strategy = CopyStrategy()
    plugin.get_deployment_strategy.return_value = CopyStrategy()
    plugin.deploy_order = SimpleNamespace(enabled=False)
    plugin.resolve_target_roots.return_value = {"game_root": game_dir.resolve()}
    plugin.target_roots = {"game_root": game_dir.resolve()}
    return plugin


def insert_test_mod_identity(db: DatabaseManager, game_id: str, mod_uid: str) -> None:
    """Helper to insert parent mod identity satisfying SQLite foreign key constraints."""
    with db.conn_mgr.get_connection() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO mod_identities (mod_uid, game_domain, source, provider_mod_id) "
            "VALUES (?, ?, 'nexus', ?)",
            (mod_uid, game_id, mod_uid[:8]),
        )


@pytest.fixture
def recipe_env(isolated_db, tmp_path: Path):
    """Set up temporary isolated test environment with SQLite and download/staging dirs."""
    downloads_dir = tmp_path / "downloads"
    downloads_dir.mkdir(parents=True, exist_ok=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True, exist_ok=True)
    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True, exist_ok=True)

    plugin = create_test_plugin(game_dir)

    return SimpleNamespace(
        tmp_path=tmp_path,
        db=isolated_db,
        downloads_dir=downloads_dir,
        staging_dir=staging_dir,
        game_dir=game_dir,
        plugin=plugin,
    )


# -----------------------------------------------------------------------------
# Canonical Profile Key (profile_id) Resolution
# -----------------------------------------------------------------------------


def test_active_profile_sqlite_row_shape_resolution(recipe_env: SimpleNamespace) -> None:
    """
    SQLite row access in resolve_and_apply_staging_recipe must read
    'profile_id' without relying on 'in row' membership (which checks values)
    or failing back to missing 'id'.
    """
    db = recipe_env.db
    game_id = "test_game"
    mod_uid = "22222222-2222-4222-8222-222222222222"
    insert_test_mod_identity(db, game_id, mod_uid)

    db.profiles.create_profile(game_id, "profile_alpha", "Profile Alpha")
    db.profiles.set_active_profile(game_id, "profile_alpha")

    archive_name = "test_pkg.zip"
    archive_path = recipe_env.downloads_dir / archive_name
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("test.bin", b"hello world")

    mgr = MagicMock()
    mgr.resolve_staging_recipe.return_value = None
    mgr.discover_candidate_tools_for_mod.return_value = []

    modsvc = ModService(db, mgr)
    with (
        patch(
            "dunamodmanager.core.services.mod_service.get_game_domain",
            return_value=game_id,
        ),
        patch(
            "dunamodmanager.core.services.mod_service.plugin_registry.get_plugin",
            return_value=recipe_env.plugin,
        ),
    ):
        modsvc.resolve_and_apply_staging_recipe(
            game_id, mod_uid, "Test Mod", archive_name, recipe_env.staging_dir
        )

    mgr.resolve_staging_recipe.assert_called_once()
    kwargs = mgr.resolve_staging_recipe.call_args.kwargs
    assert kwargs.get("profile_id") == "profile_alpha", (
        f"Expected profile_id 'profile_alpha', got {kwargs.get('profile_id')!r}"
    )


# -----------------------------------------------------------------------------
# Profile Switching Recipe Delta Updates
# -----------------------------------------------------------------------------


def test_profile_switch_recipe_delta_enabled_to_enabled(recipe_env: SimpleNamespace) -> None:
    """
    When a mod is enabled in both current and target profile, but has
    differing effective recipes (e.g. root_subfolder or exclusions), profile
    switching must include recipe differences in the delta, restaging and
    reenabling the mod with target-profile configuration.
    """
    db = recipe_env.db
    game_id = "test_game"
    mod_uid = "33333333-3333-4333-8333-333333333333"
    file_name = "mod_variants.zip"
    insert_test_mod_identity(db, game_id, mod_uid)

    # Create profiles
    db.profiles.create_profile(game_id, "prof_a", "Profile A")
    db.profiles.create_profile(game_id, "prof_b", "Profile B")
    db.profiles.set_active_profile(game_id, "prof_a")

    # Set mod state as ENABLED in both profiles
    db.profiles.save_profile_state(
        game_id,
        "prof_a",
        [{"mod_uid": mod_uid, "file_name": file_name, "status": ModStatus.ENABLED}],
    )
    db.profiles.save_profile_state(
        game_id,
        "prof_b",
        [{"mod_uid": mod_uid, "file_name": file_name, "status": ModStatus.ENABLED}],
    )

    # Save distinct recipes for prof_a and prof_b
    key = StagingRecipe.make_variant_key("Variant Mod", file_name)
    recipe_a = StagingRecipe(
        game_id=game_id,
        mod_uid=mod_uid,
        profile_id="prof_a",
        variant_key=key,
        root_subfolder="FolderA",
        source_archive_name=file_name,
    )
    recipe_b = StagingRecipe(
        game_id=game_id,
        mod_uid=mod_uid,
        profile_id="prof_b",
        variant_key=key,
        root_subfolder="FolderB",
        source_archive_name=file_name,
    )
    db.recipes.save_recipe(recipe_a)
    db.recipes.save_recipe(recipe_b)

    mgr = MagicMock()
    mgr.get_local_mods.return_value = [
        {
            "mod_uid": mod_uid,
            "title": "Variant Mod",
            "active_file_name": file_name,
            "active_status": ModStatus.ENABLED,
        }
    ]

    svc = ProfileService(db, mgr)
    with (
        patch(
            "dunamodmanager.core.services.profile_service.get_game_domain",
            return_value=game_id,
        ),
        patch(
            "dunamodmanager.core.services.profile_service.plugin_registry.find_plugin",
            return_value=recipe_env.plugin,
        ),
    ):
        result = svc.apply_profile_loadout(game_id, "prof_b", mgr)

    assert result["staged"] == 1
    assert result["enabled"] == 1
    mgr.stage_mod.assert_called_once_with(
        game_id,
        mod_uid,
        "Variant Mod",
        file_name,
        profile_id="prof_b",
        sync_profile_states=False,
    )
    mgr.enable_mod.assert_called_once()
    assert mgr.enable_mod.call_args.kwargs.get("profile_id") == "prof_b"


def test_profile_switch_rollback_restores_current_profile_bytes(
    recipe_env: SimpleNamespace,
) -> None:
    """
    If profile switching encounters a deployment error midway, rollback
    must re-stage and re-enable with current_pid's recipe, restoring previous
    state fail-closed.
    """
    db = recipe_env.db
    game_id = "test_game"
    mod_uid = "44444444-4444-4444-8444-444444444444"
    file_name = "test_rollback.zip"
    insert_test_mod_identity(db, game_id, mod_uid)

    db.profiles.create_profile(game_id, "prof_a", "Profile A")
    db.profiles.create_profile(game_id, "prof_b", "Profile B")
    db.profiles.set_active_profile(game_id, "prof_a")

    db.profiles.save_profile_state(
        game_id,
        "prof_a",
        [{"mod_uid": mod_uid, "file_name": file_name, "status": ModStatus.ENABLED}],
    )
    db.profiles.save_profile_state(
        game_id,
        "prof_b",
        [{"mod_uid": mod_uid, "file_name": file_name, "status": ModStatus.ENABLED}],
    )

    key = StagingRecipe.make_variant_key("Mod", file_name)
    db.recipes.save_recipe(
        StagingRecipe(
            game_id=game_id,
            mod_uid=mod_uid,
            profile_id="prof_a",
            variant_key=key,
            root_subfolder="A",
            source_archive_name=file_name,
        )
    )
    db.recipes.save_recipe(
        StagingRecipe(
            game_id=game_id,
            mod_uid=mod_uid,
            profile_id="prof_b",
            variant_key=key,
            root_subfolder="B",
            source_archive_name=file_name,
        )
    )

    mgr = MagicMock()
    mgr.get_local_mods.return_value = [
        {
            "mod_uid": mod_uid,
            "title": "Mod",
            "active_file_name": file_name,
            "active_status": ModStatus.ENABLED,
        }
    ]
    # Injected enable failure for prof_b
    mgr.enable_mod.side_effect = [RuntimeError("Injected switch failure"), None]

    svc = ProfileService(db, mgr)
    with (
        patch(
            "dunamodmanager.core.services.profile_service.get_game_domain",
            return_value=game_id,
        ),
        patch(
            "dunamodmanager.core.services.profile_service.plugin_registry.find_plugin",
            return_value=recipe_env.plugin,
        ),
    ):
        with pytest.raises(RuntimeError, match="Injected switch failure"):
            svc.apply_profile_loadout(game_id, "prof_b", mgr)

    # Active profile in db remains prof_a
    active_row = db.profiles.get_active_profile(game_id)
    assert active_row["profile_id"] == "prof_a"

    # Rollback must re-stage and re-enable the previously enabled mod under prof_a.
    stage_profiles = [c.kwargs.get("profile_id") for c in mgr.stage_mod.call_args_list]
    enable_profiles = [c.kwargs.get("profile_id") for c in mgr.enable_mod.call_args_list]
    assert stage_profiles == ["prof_b", "prof_a"]
    assert enable_profiles == ["prof_b", "prof_a"]


def test_profile_switch_rollback_restores_recipe_when_target_disables_and_restages(
    recipe_env: SimpleNamespace,
) -> None:
    """
    When a previously enabled mod is disabled and restaged for the target profile's
    recipe and a later switch step fails, rollback must re-stage under current_pid
    before re-enabling so the original profile's recipe is restored.
    """
    db = recipe_env.db
    game_id = "test_game"
    mod_a = "44444441-4444-4444-8444-444444444441"
    mod_b = "44444442-4444-4444-8444-444444444442"
    file_a = "mod_a.zip"
    file_b = "mod_b.zip"
    insert_test_mod_identity(db, game_id, mod_a)
    insert_test_mod_identity(db, game_id, mod_b)

    db.profiles.create_profile(game_id, "prof_a", "Profile A")
    db.profiles.create_profile(game_id, "prof_b", "Profile B")
    db.profiles.set_active_profile(game_id, "prof_a")

    db.profiles.save_profile_state(
        game_id,
        "prof_a",
        [
            {"mod_uid": mod_a, "file_name": file_a, "status": ModStatus.ENABLED},
            {"mod_uid": mod_b, "file_name": file_b, "status": ModStatus.DOWNLOADED},
        ],
    )
    db.profiles.save_profile_state(
        game_id,
        "prof_b",
        [
            {"mod_uid": mod_a, "file_name": file_a, "status": ModStatus.DISABLED},
            {"mod_uid": mod_b, "file_name": file_b, "status": ModStatus.ENABLED},
        ],
    )

    key_a = StagingRecipe.make_variant_key("Mod A", file_a)
    db.recipes.save_recipe(
        StagingRecipe(
            game_id=game_id,
            mod_uid=mod_a,
            profile_id="prof_a",
            variant_key=key_a,
            root_subfolder="A",
            source_archive_name=file_a,
        )
    )
    db.recipes.save_recipe(
        StagingRecipe(
            game_id=game_id,
            mod_uid=mod_a,
            profile_id="prof_b",
            variant_key=key_a,
            root_subfolder="B",
            source_archive_name=file_a,
        )
    )

    call_log: list[tuple[str, str, str | None]] = []
    mgr = MagicMock()
    mgr.get_local_mods.return_value = [
        {
            "mod_uid": mod_a,
            "title": "Mod A",
            "active_file_name": file_a,
            "active_status": ModStatus.ENABLED,
        },
        {
            "mod_uid": mod_b,
            "title": "Mod B",
            "active_file_name": file_b,
            "active_status": ModStatus.DOWNLOADED,
        },
    ]

    def _stage(_g, uid, _t, _f, *, profile_id=None, **_kw):
        call_log.append(("stage", uid, profile_id))

    def _enable(_g, uid, _t, _f, *, profile_id=None, **_kw):
        call_log.append(("enable", uid, profile_id))
        if uid == mod_b and profile_id == "prof_b":
            raise RuntimeError("Injected enable failure on mod_b")

    mgr.stage_mod.side_effect = _stage
    mgr.enable_mod.side_effect = _enable

    svc = ProfileService(db, mgr)
    with (
        patch(
            "dunamodmanager.core.services.profile_service.get_game_domain",
            return_value=game_id,
        ),
        patch(
            "dunamodmanager.core.services.profile_service.plugin_registry.find_plugin",
            return_value=recipe_env.plugin,
        ),
    ):
        with pytest.raises(RuntimeError, match="Rollback completed"):
            svc.apply_profile_loadout(game_id, "prof_b", mgr)

    assert call_log == [
        ("stage", mod_a, "prof_b"),
        ("enable", mod_b, "prof_b"),
        ("stage", mod_a, "prof_a"),
        ("enable", mod_a, "prof_a"),
    ]
    assert db.profiles.get_active_profile(game_id)["profile_id"] == "prof_a"


# -----------------------------------------------------------------------------
# Lossless Multi-Dimensional Recipe Edits
# -----------------------------------------------------------------------------


@pytest.mark.gui
def test_lossless_multidimensional_edits_across_actions(recipe_env: SimpleNamespace) -> None:
    """
    Editing one dimension of a recipe (e.g. root variant, file filter,
    folder mapping, or FOMOD) must preserve all untouched dimensions and
    correctly classify hybrid types.
    """
    from dunamodmanager.gui.controllers.mod_actions.lifecycle import LifecycleActionsMixin

    db = recipe_env.db
    game_id = "test_game"
    mod_uid = "55555555-5555-4555-8555-555555555555"
    file_name = "hybrid_mod.zip"
    insert_test_mod_identity(db, game_id, mod_uid)
    key = StagingRecipe.make_variant_key("Hybrid Mod", file_name)

    archive_path = recipe_env.downloads_dir / file_name
    archive_path.write_bytes(b"dummy")

    # Initial hybrid recipe with FOMOD choices, custom files, and exclusions
    initial_recipe = StagingRecipe(
        game_id=game_id,
        mod_uid=mod_uid,
        variant_key=key,
        profile_id="p1",
        recipe_type=RecipeType.FOMOD,
        fomod_selections={"Step 1": ["Option Alpha"]},
        fomod_flags={"flag_texture": "4k"},
        excluded_patterns=["unwanted.txt"],
        custom_managed_files=["config/user.json"],
        source_archive_name=file_name,
    )
    db.recipes.save_recipe(initial_recipe)

    # Test StagingRecipe.derive_recipe_type
    assert initial_recipe.derive_recipe_type() == RecipeType.HYBRID

    manager = MagicMock()
    manager.get_active_profile.return_value = {"profile_id": "p1"}
    manager.resolve_staging_recipe.return_value = initial_recipe

    ctrl = SimpleNamespace(
        manager=manager,
        window=MagicMock(),
        show_toast=MagicMock(),
    )
    mod_item = SimpleNamespace(
        mod_uid=mod_uid,
        title="Hybrid Mod",
        active_file_name=file_name,
        active_status=ModStatus.STAGED,
    )

    # 1. Quick variant selection should preserve FOMOD and exclusions
    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.get_config",
            return_value=SimpleNamespace(get_game_download_dir=lambda _: recipe_env.downloads_dir),
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.get_mod_staging_dir",
            return_value=recipe_env.staging_dir,
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.run_in_background",
            side_effect=lambda task, *_, heavy=False: task(),
        ),
    ):
        LifecycleActionsMixin.apply_variant_selection(ctrl, game_id, mod_item, "Variant B")

    saved_rec = manager.apply_and_save_recipe.call_args.args[0]
    assert saved_rec.root_subfolder == "Variant B"
    assert saved_rec.fomod_selections == {"Step 1": ["Option Alpha"]}
    assert saved_rec.fomod_flags == {"flag_texture": "4k"}
    assert saved_rec.excluded_patterns == ["unwanted.txt"]
    assert saved_rec.custom_managed_files == ["config/user.json"]
    assert saved_rec.recipe_type == RecipeType.HYBRID


# -----------------------------------------------------------------------------
# Package-Specific Staging Resolution
# -----------------------------------------------------------------------------


@pytest.mark.gui
def test_quick_actions_use_file_specific_staging_path(
    recipe_env: SimpleNamespace, tmp_path: Path
) -> None:
    """
    Quick variant and file filter actions must use file-specific staging
    resolution and not overwrite the path with a second default lookup.
    """
    from dunamodmanager.gui.controllers.mod_actions.lifecycle import LifecycleActionsMixin

    file_specific_path = tmp_path / "staging_package_alt"
    default_path = tmp_path / "staging_package_default"

    def mock_get_staging_dir(game, uid, title, **kwargs):
        return file_specific_path if kwargs.get("file_name") else default_path

    mod_item = SimpleNamespace(
        mod_uid="66666666-6666-4666-8666-666666666666",
        title="Dual Package Mod",
        active_file_name="package_b.zip",
        active_status=ModStatus.STAGED,
    )

    manager = MagicMock()
    manager.get_active_profile.return_value = {"profile_id": "p1"}
    ctrl = SimpleNamespace(manager=manager, window=MagicMock(), show_toast=MagicMock())

    archive_file = recipe_env.downloads_dir / "package_b.zip"
    archive_file.write_bytes(b"dummy")

    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.get_config",
            return_value=SimpleNamespace(get_game_download_dir=lambda _: recipe_env.downloads_dir),
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.get_mod_staging_dir",
            side_effect=mock_get_staging_dir,
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.run_in_background",
            side_effect=lambda task, *_, heavy=False: task(),
        ),
    ):
        LifecycleActionsMixin.apply_variant_selection(ctrl, "test_game", mod_item, "Variant 1")

    # Verify apply_and_save_recipe was called with file_specific_path, NOT default_path
    passed_staging_dir = manager.apply_and_save_recipe.call_args.args[1]
    assert passed_staging_dir == file_specific_path, (
        f"Expected file-specific path {file_specific_path}, got {passed_staging_dir}"
    )


# -----------------------------------------------------------------------------
# Scope Promotion and Overwrite Cleanup
# -----------------------------------------------------------------------------


@pytest.mark.gui
def test_profile_scope_turn_off_deletes_old_override(recipe_env: SimpleNamespace) -> None:
    """
    Turning profile switch OFF in RecipeEditorDialog must promote the
    configuration to global scope and delete the old profile override so subsequent
    resolution resolves to the global configuration.
    """
    from dunamodmanager.gui.recipe_editor_dialog import RecipeEditorDialog

    db = recipe_env.db
    game_id = "test_game"
    mod_uid = "77777777-7777-4777-8777-777777777777"
    file_name = "scoped_mod.zip"
    insert_test_mod_identity(db, game_id, mod_uid)
    key = StagingRecipe.make_variant_key("Scoped Mod", file_name)

    scoped_recipe = StagingRecipe(
        game_id=game_id,
        mod_uid=mod_uid,
        variant_key=key,
        profile_id="prof_custom",
        recipe_type=RecipeType.FILE_FILTER,
        root_subfolder="CustomRoot",
        source_archive_name=file_name,
    )
    db.recipes.save_recipe(scoped_recipe)

    # Initial resolution with prof_custom resolves the override
    res_before = db.recipes.resolve_active_recipe(
        game_id, mod_uid, profile_id="prof_custom", title="Scoped Mod", file_name=file_name
    )
    assert res_before.profile_id == "prof_custom"

    import zipfile

    from dunamodmanager.core.services.staging_recipe_service import StagingRecipeService

    db.profiles.create_profile(game_id, "prof_custom", "Custom")
    db.profiles.set_active_profile(game_id, "prof_custom")
    recipe_service = StagingRecipeService(db)
    manager = SimpleNamespace(
        apply_and_save_recipe=recipe_service.apply_and_save_recipe,
        config=SimpleNamespace(get_game_download_dir=lambda _: recipe_env.downloads_dir),
    )
    with zipfile.ZipFile(recipe_env.downloads_dir / file_name, "w") as zf:
        zf.writestr("PromotedRoot/payload.bin", b"data")

    state = SimpleNamespace(
        _btn_save_recipe=MagicMock(),
        _btn_save_and_deploy=MagicMock(),
        _profile_switch=SimpleNamespace(get_active=lambda: False),  # User turns scope OFF
        active_profile_id="prof_custom",
        _discovered_categories={},
        _category_selections={},
        _category_targets={},
        _folder_mappings={},
        _clean_unselected=True,
        _all_top_level_subdirs=set(),
        _selected_root_variant="PromotedRoot",
        mod_item=SimpleNamespace(
            mod_uid=mod_uid,
            title="Scoped Mod",
            active_file_name=file_name,
            active_status=ModStatus.STAGED,
        ),
        game_domain=game_id,
        manager=manager,
        staging_dir=recipe_env.staging_dir,
        _existing_recipe=scoped_recipe,
        game_name=game_id,
    )

    with (
        patch(
            "dunamodmanager.gui.recipe_editor_dialog.run_in_background",
            side_effect=lambda task, *_, heavy=False: task(),
        ),
        patch(
            "dunamodmanager.gui.recipe_editor_dialog.plugin_registry.find_plugin",
            return_value=recipe_env.plugin,
        ),
    ):
        RecipeEditorDialog._on_apply(state, deploy=False)

    # Old profile override row must be removed
    old_row = db.recipes.get_recipe(game_id, mod_uid, "prof_custom", key)
    assert old_row is None, "Old profile override row should be deleted upon global promotion"

    # Global row must exist
    global_row = db.recipes.get_recipe(game_id, mod_uid, "", key)
    assert global_row is not None
    assert global_row.root_subfolder == "PromotedRoot"

    # Subsequent resolution for prof_custom resolves to the promoted global recipe
    res_after = db.recipes.resolve_active_recipe(
        game_id, mod_uid, profile_id="prof_custom", title="Scoped Mod", file_name=file_name
    )
    assert res_after.profile_id == ""
    assert res_after.root_subfolder == "PromotedRoot"


def test_apply_and_save_recipe_delegates_global_promotion_to_repository(
    recipe_env: SimpleNamespace,
) -> None:
    db = recipe_env.db
    game_id = "test_game"
    mod_uid = "55555555-5555-4555-8555-555555555555"
    file_name = "promote.zip"
    insert_test_mod_identity(db, game_id, mod_uid)
    db.profiles.create_profile(game_id, "prof_scoped", "Scoped")
    db.profiles.set_active_profile(game_id, "prof_scoped")

    key = StagingRecipe.make_variant_key("Promote Mod", file_name)
    profile_recipe = StagingRecipe(
        game_id=game_id,
        mod_uid=mod_uid,
        profile_id="prof_scoped",
        variant_key=key,
        source_archive_name=file_name,
    )
    db.recipes.save_recipe(profile_recipe)

    global_recipe = StagingRecipe(
        game_id=game_id,
        mod_uid=mod_uid,
        profile_id="",
        variant_key=key,
        source_archive_name=file_name,
    )
    from dunamodmanager.core.services.staging_recipe_service import StagingRecipeService

    svc = StagingRecipeService(db)
    with patch.object(
        db.recipes, "promote_recipe_to_global", wraps=db.recipes.promote_recipe_to_global
    ) as promote_spy:
        svc.apply_and_save_recipe(
            global_recipe,
            recipe_env.staging_dir,
            None,
            title="Promote Mod",
            file_name=file_name,
            deploy=False,
            replace_profile_override=True,
        )

    promote_spy.assert_called_once_with(
        global_recipe,
        delete_profile_id="prof_scoped",
        delete_variant_key=key,
    )
    assert db.recipes.get_recipe(game_id, mod_uid, "prof_scoped", key) is None
    assert db.recipes.get_recipe(game_id, mod_uid, "", key) is not None
