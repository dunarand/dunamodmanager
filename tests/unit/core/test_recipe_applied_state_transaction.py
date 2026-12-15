"""
Unit tests for staging recipe applied-state transactions, failure rollback,
and user file preservation.

Verifies fail-closed transactional replacement, manifest coordination,
removal of obsolete deployed files with lower-priority fallback restoration,
recipe error propagation, and user-edited configuration preservation.
"""

from __future__ import annotations

import errno
import os
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.core.models.recipe import RecipeType, StagingRecipe
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentManifest, DeploymentRule
from dunamodmanager.core.plugins.strategies import CopyStrategy
from dunamodmanager.core.services.mod_service import ModService
from dunamodmanager.core.services.staging_recipe_service import StagingRecipeService
from dunamodmanager.core.staging import stage_mod


@pytest.fixture
def temp_env(isolated_db, tmp_path: Path):
    """Set up temporary isolated environment and database."""
    return SimpleNamespace(tmp_path=tmp_path, db=isolated_db)


def _deployment_plugin(game_dir: Path, strategy: str) -> BaseGamePlugin:
    return BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        deployment_rules=[DeploymentRule(pattern="*", strategy=strategy)],
    )


# -----------------------------------------------------------------------------
# Obsolete Deployed Files Coordination & Fallback Restoration
# -----------------------------------------------------------------------------


@pytest.mark.parametrize("strategy", ["copy", "hardlink", "symlink"])
def test_reconfiguration_removes_obsolete_deployed_files(
    temp_env: SimpleNamespace, strategy: str
) -> None:
    """
    Changing a recipe to exclude or relocate previously deployed files must
    remove obsolete files from the deployment root and update the manifest cleanly
    across copy, hardlink, and symlink strategies.
    """
    game_dir = temp_env.tmp_path / f"game_{strategy}"
    game_dir.mkdir()
    mod_uid = "acea6134-f6f5-59a3-984f-3430bf298c88"
    staging_dir = temp_env.tmp_path / mod_uid
    staging_dir.mkdir()

    archive_path = temp_env.tmp_path / "mod_reconfig.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("a.bin", "Content A")
        zf.writestr("b.bin", "Content B")
        zf.writestr("config.ini", "setting=1")

    with zipfile.ZipFile(archive_path) as zf:
        zf.extractall(staging_dir)
    (staging_dir / ".dmm_staged").write_text(archive_path.name, encoding="utf-8")

    plugin = _deployment_plugin(game_dir, strategy)

    # 1. Initial deployment
    stage_mod(staging_dir, game_dir, plugin=plugin)
    assert (game_dir / "a.bin").exists()
    assert (game_dir / "b.bin").exists()
    assert (game_dir / "config.ini").exists()

    # 2. Reconfigure recipe to exclude b.bin
    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid=mod_uid,
        excluded_patterns=["b.bin"],
        source_archive_name=archive_path.name,
    )
    svc = StagingRecipeService(temp_env.db)
    svc.reextract_and_apply_recipe(staging_dir, archive_path, recipe=recipe)

    # Manifest must still exist in staging before re-staging to coordinate replacement
    assert (staging_dir / ".dmm_manifest.json").exists()
    assert not (staging_dir / "b.bin").exists()

    # 3. Redeploy
    stage_mod(staging_dir, game_dir, plugin=plugin)

    # b.bin must be removed from game_dir, and others kept
    assert not (game_dir / "b.bin").exists(), "Excluded file must be undeployed from game root"
    assert (game_dir / "a.bin").exists()
    assert (game_dir / "config.ini").exists()

    # Manifest records must not contain b.bin
    manifest = DeploymentManifest.load(staging_dir / ".dmm_manifest.json")
    assert manifest is not None
    deployed_rel_paths = {r.rel_path for r in manifest.deployed_files}
    assert "b.bin" not in deployed_rel_paths
    assert "a.bin" in deployed_rel_paths
    assert "config.ini" in deployed_rel_paths


def test_obsolete_file_restores_lower_priority_provider(temp_env: SimpleNamespace) -> None:
    """
    When an obsolete file is undeployed during reconfiguration, if a lower-priority
    provider exists for that path, the lower-priority provider's file must be redeployed.
    """
    game_dir = temp_env.tmp_path / "game_fallback"
    game_dir.mkdir()

    mod1_uid = "11111111-1111-4111-8111-111111111111"
    mod2_uid = "22222222-2222-4222-8222-222222222222"

    stage1 = temp_env.tmp_path / mod1_uid
    stage2 = temp_env.tmp_path / mod2_uid
    stage1.mkdir()
    stage2.mkdir()

    # Lower priority mod provides fallback version of shared.bin
    (stage1 / "shared.bin").write_text("provider_1_fallback")
    (stage1 / ".dmm_staged").write_text("mod1.zip")

    # Higher priority mod provides shared.bin and unique.bin
    (stage2 / "shared.bin").write_text("provider_2_dominant")
    (stage2 / "unique.bin").write_text("unique_content")
    (stage2 / ".dmm_staged").write_text("mod2.zip")

    plugin = _deployment_plugin(game_dir, "copy")

    # Mock conflict service
    conflict_service = MagicMock()
    conflict_service.get_manifest.side_effect = DeploymentManifest.load
    conflict_service.get_active_profile_id.return_value = "default"

    # When querying for shared.bin excluding mod2, return mod1 as active provider
    def mock_get_active_providers(game_id, rel_path, exclude_mod_uid=None, **kwargs):
        if rel_path == "shared.bin" and exclude_mod_uid == mod2_uid:
            return [{"id": mod1_uid, "staging_dir": stage1, "source_rel_path": "shared.bin"}]
        return []

    conflict_service.get_active_providers_for_path.side_effect = mock_get_active_providers
    conflict_service.resolve_winner.return_value = mod1_uid

    # 1. Stage mod 2
    stage_mod(
        stage2, game_dir, plugin=plugin, conflict_service=conflict_service, game_id="test_game"
    )
    assert (game_dir / "shared.bin").read_text() == "provider_2_dominant"

    # 2. Reconfigure mod 2 to exclude shared.bin
    archive2 = temp_env.tmp_path / "mod2.zip"
    with zipfile.ZipFile(archive2, "w") as zf:
        zf.writestr("shared.bin", "provider_2_dominant")
        zf.writestr("unique.bin", "unique_content")

    recipe2 = StagingRecipe(game_id="test_game", mod_uid=mod2_uid, excluded_patterns=["shared.bin"])
    svc = StagingRecipeService(temp_env.db)
    svc.reextract_and_apply_recipe(stage2, archive2, recipe=recipe2)

    # 3. Redeploy mod 2
    stage_mod(
        stage2, game_dir, plugin=plugin, conflict_service=conflict_service, game_id="test_game"
    )

    # shared.bin should now be restored to provider 1's content!
    assert (game_dir / "shared.bin").read_text() == "provider_1_fallback"


def test_deployment_failure_restores_pre_operation_state(temp_env: SimpleNamespace) -> None:
    """
    An injected failure during replacement must roll back and restore old files,
    manifest, and pre-operation state fail-closed.
    """
    game_dir = temp_env.tmp_path / "game_rollback"
    game_dir.mkdir()
    mod_uid = "acea6134-f6f5-59a3-984f-3430bf298c88"
    staging_dir = temp_env.tmp_path / mod_uid
    staging_dir.mkdir()

    archive_path = temp_env.tmp_path / "mod_fail.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("file1.bin", "Original 1")
        zf.writestr("file2.bin", "Original 2")

    with zipfile.ZipFile(archive_path) as zf:
        zf.extractall(staging_dir)
    (staging_dir / ".dmm_staged").write_text(archive_path.name, encoding="utf-8")

    plugin = _deployment_plugin(game_dir, "copy")

    # Initial deployment
    stage_mod(staging_dir, game_dir, plugin=plugin)
    assert (game_dir / "file1.bin").read_text() == "Original 1"
    assert (game_dir / "file2.bin").read_text() == "Original 2"

    manifest_before = (staging_dir / ".dmm_manifest.json").read_text()

    # Modify staging files for replacement
    (staging_dir / "file1.bin").write_text("Replaced 1")
    (staging_dir / "file2.bin").write_text("Replaced 2")

    # Inject failure during deployment of file2
    strat = CopyStrategy()
    orig_deploy = strat.deploy

    def failing_deploy(source, destination, deployment_root, *args, **kwargs):
        if destination.name == "file2.bin":
            raise PermissionError("Injected EACCES on file2")
        return orig_deploy(source, destination, deployment_root, *args, **kwargs)

    with patch.object(CopyStrategy, "deploy", side_effect=failing_deploy):
        with pytest.raises(PermissionError, match="Injected EACCES"):
            stage_mod(staging_dir, game_dir, plugin=plugin)

    # Assert pre-operation state restored
    assert (game_dir / "file1.bin").read_text() == "Original 1", (
        "file1 must be restored to original"
    )
    assert (game_dir / "file2.bin").read_text() == "Original 2", "file2 must remain original"
    assert (staging_dir / ".dmm_manifest.json").read_text() == manifest_before, "Manifest restored"


# -----------------------------------------------------------------------------
# Recipe Application Errors Fail Closed
# -----------------------------------------------------------------------------


def test_partial_mapping_failure_fails_closed_and_propagates(temp_env: SimpleNamespace) -> None:
    """
    A midway mapping failure must raise an exception (never return None as if
    no recipe existed) and preserve the prior usable staging configuration intact.
    """
    svc = StagingRecipeService(temp_env.db)
    staging = temp_env.tmp_path / "partial_staging"
    (staging / "Addon").mkdir(parents=True)
    (staging / "Other").mkdir()
    (staging / "Addon" / "first.bin").write_text("first")
    (staging / "Addon" / "collision").write_text("blocking file")
    (staging / "Other" / "second.bin").write_text("second")

    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="acea6134-f6f5-59a3-984f-3430bf298c88",
        recipe_type=RecipeType.FOLDER_MAP,
        folder_mappings={"Addon": "data", "Other": "data/collision"},
    )

    manager = SimpleNamespace(
        resolve_staging_recipe=lambda *a, **kw: recipe,
        apply_recipe_to_staging=svc.apply_recipe_to_staging,
    )
    mod_svc = ModService(temp_env.db, manager)

    with (
        patch("dunamodmanager.core.services.mod_service.get_game_domain", return_value="test_game"),
        patch(
            "dunamodmanager.core.services.mod_service.plugin_registry.get_plugin",
            return_value=MagicMock(),
        ),
    ):
        with pytest.raises(FileExistsError):
            mod_svc.resolve_and_apply_staging_recipe(
                "test_game", "acea6134-f6f5-59a3-984f-3430bf298c88", "Test", "mod.zip", staging
            )

    # Assert pre-operation files byte-for-byte restored fail-closed
    remaining = sorted(p.relative_to(staging).as_posix() for p in staging.rglob("*") if p.is_file())
    assert remaining == ["Addon/collision", "Addon/first.bin", "Other/second.bin"]
    assert (staging / "Addon" / "first.bin").read_text() == "first"
    assert (staging / "Addon" / "collision").read_text() == "blocking file"
    assert (staging / "Other" / "second.bin").read_text() == "second"


def test_exclusion_unlink_failure_fails_closed(temp_env: SimpleNamespace) -> None:
    """
    Unlink failure during exclusion (e.g. EACCES / read-only) must produce a
    terminal error and roll back staging transformations.
    """
    svc = StagingRecipeService(temp_env.db)
    staging = temp_env.tmp_path / "exclusion_staging"
    staging.mkdir()
    (staging / "keep.bin").write_text("keep")
    (staging / "locked.bin").write_text("locked")

    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="acea6134-f6f5-59a3-984f-3430bf298c88",
        excluded_patterns=["locked.bin"],
    )

    orig_unlink = os.unlink
    calls: list[str] = []

    def failing_unlink(path, *args, **kwargs):
        if "locked.bin" in str(path) and not calls:
            calls.append(str(path))
            raise PermissionError("EACCES on unlink")
        return orig_unlink(path, *args, **kwargs)

    with patch("os.unlink", side_effect=failing_unlink):
        with pytest.raises(PermissionError, match="EACCES on unlink"):
            svc.apply_recipe_to_staging(staging, recipe)

    # Rollback must leave both files intact
    assert (staging / "keep.bin").exists()
    assert (staging / "locked.bin").exists()


# -----------------------------------------------------------------------------
# Failed Apply Preserves Old Recipe and Staged State
# -----------------------------------------------------------------------------


@pytest.mark.gui
def test_failed_apply_does_not_persist_recipe(temp_env: SimpleNamespace) -> None:
    """
    When re-extracting or applying a recipe encounters an error, the database
    must NOT persist the new recipe; the previous recipe and staging bytes must remain.
    """
    from dunamodmanager.gui.recipe_editor_dialog import RecipeEditorDialog

    uid = "11111111-1111-4111-8111-111111111111"
    item = SimpleNamespace(
        mod_uid=uid, title="Test Mod", active_file_name="test.zip", active_status="Staged"
    )
    key = StagingRecipe.make_variant_key(item.title, item.active_file_name)
    old_recipe = StagingRecipe(
        game_id="test_game",
        mod_uid=uid,
        variant_key=key,
        profile_id="p1",
        recipe_type=RecipeType.FILE_FILTER,
        root_subfolder="Old Variant",
        source_archive_name="test.zip",
    )
    with temp_env.db.get_connection() as conn:
        conn.execute(
            "INSERT INTO mod_identities (mod_uid, game_domain, source, provider_mod_id) "
            "VALUES (?, ?, ?, ?)",
            (uid, "test_game", "offsite", None),
        )
    temp_env.db.save_staging_recipe(old_recipe)

    staging_dir = temp_env.tmp_path / "failure_staging"
    staging_dir.mkdir()
    (staging_dir / "old_payload.bin").write_text("old payload")

    archive_path = temp_env.tmp_path / "test.zip"
    archive_path.write_bytes(b"dummy archive")

    manager = SimpleNamespace(
        save_staging_recipe=temp_env.db.save_staging_recipe,
        reextract_and_apply_recipe=MagicMock(side_effect=PermissionError("injected EACCES")),
        config=SimpleNamespace(get_game_download_dir=lambda _: temp_env.tmp_path),
    )

    state = SimpleNamespace(
        _btn_save_recipe=MagicMock(),
        _btn_save_and_deploy=MagicMock(),
        _profile_switch=SimpleNamespace(get_active=lambda: True),
        active_profile_id="p1",
        _discovered_categories={},
        _category_selections={},
        _category_targets={},
        _folder_mappings={},
        _clean_unselected=True,
        _all_top_level_subdirs=set(),
        _selected_root_variant="New Variant",
        mod_item=item,
        game_domain="test_game",
        manager=manager,
        staging_dir=staging_dir,
        _existing_recipe=old_recipe,
        game_name="test_game",
        get_transient_for=lambda: None,
        on_applied_callback=None,
        destroy=lambda: None,
    )

    def sync_failure(task, success, error):
        try:
            success(task())
        except Exception as failure:
            error(failure)

    with (
        patch(
            "dunamodmanager.gui.recipe_editor_dialog.run_in_background", side_effect=sync_failure
        ),
        patch(
            "dunamodmanager.gui.recipe_editor_dialog.plugin_registry.find_plugin", return_value=None
        ),
    ):
        RecipeEditorDialog._on_apply(state, deploy=False)

    # Persisted recipe in database must remain old_recipe with 'Old Variant'
    persisted = temp_env.db.recipes.get_recipe("test_game", uid, "p1", key)
    assert persisted is not None
    assert persisted.root_subfolder == "Old Variant"
    assert persisted.root_subfolder != "New Variant"

    # Staging directory must retain original payload
    assert (staging_dir / "old_payload.bin").read_text() == "old payload"


@pytest.mark.gui
def test_editor_reenable_failure_restores_staging_and_deployed_content(
    temp_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dunamodmanager.gui.recipe_editor_dialog import RecipeEditorDialog

    db = temp_env.db
    game_id = "test_game"
    uid = "11111111-1111-4111-8111-111111111111"
    archive = temp_env.tmp_path / "mod.zip"
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("payload.bin", b"original")
        package.writestr("variant/payload.bin", b"replacement")
    staging = temp_env.tmp_path / uid
    staging.mkdir()
    (staging / "payload.bin").write_bytes(b"original")
    (staging / ".dmm_staged").write_text(archive.name)
    deployed = temp_env.tmp_path / "deployed"
    deployed.mkdir()
    plugin = _deployment_plugin(deployed, "hardlink")
    stage_mod(staging, deployed, plugin=plugin)
    prior_manifest = (staging / ".dmm_manifest.json").read_bytes()
    prior_inode = (staging / "payload.bin").stat().st_ino
    prior_staging_inode = staging.stat().st_ino
    recipe_service = StagingRecipeService(db)
    item = SimpleNamespace(mod_uid=uid, title="Test Mod", active_file_name=archive.name)

    def lock_is_available() -> bool:
        lock = db.get_deployment_lock(game_id)
        if lock.acquire(blocking=False):
            lock.release()
            return True
        return False

    def fail_reenable(*_args) -> None:
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert not pool.submit(lock_is_available).result(timeout=5)
        stage_mod(staging, deployed, plugin=plugin)
        assert (deployed / "payload.bin").read_bytes() == b"replacement"
        raise OSError(errno.ENOSPC, "injected deployment failure")

    save_recipe = MagicMock()
    mod_service = ModService(db)
    monkeypatch.setattr(mod_service, "enable_mod", fail_reenable)
    monkeypatch.setattr(recipe_service, "save_recipe", save_recipe)
    manager = SimpleNamespace(
        db=db,
        mod_service=mod_service,
        config=SimpleNamespace(get_game_download_dir=lambda _: temp_env.tmp_path),
        reextract_and_apply_recipe=recipe_service.reextract_and_apply_recipe,
        apply_and_save_recipe=recipe_service.apply_and_save_recipe,
        enable_mod=fail_reenable,
        save_staging_recipe=save_recipe,
    )
    recipe_service.manager = manager
    state = SimpleNamespace(
        _btn_save_recipe=MagicMock(),
        _btn_save_and_deploy=MagicMock(),
        _profile_switch=SimpleNamespace(get_active=lambda: False),
        _discovered_categories={},
        _category_selections={},
        _category_targets={},
        _folder_mappings={},
        _clean_unselected=False,
        _all_top_level_subdirs=set(),
        _selected_root_variant="variant",
        mod_item=item,
        game_domain=game_id,
        manager=manager,
        staging_dir=staging,
        _existing_recipe=None,
        game_name=game_id,
        on_applied_callback=None,
    )
    errors = []

    def dispatch(task, on_success, on_error):
        try:
            on_success(task())
        except OSError as err:
            errors.append(err)
            on_error(err)

    monkeypatch.setattr("dunamodmanager.gui.recipe_editor_dialog.run_in_background", dispatch)

    RecipeEditorDialog._on_apply(state, deploy=True)

    assert [err.errno for err in errors] == [errno.ENOSPC]
    save_recipe.assert_not_called()
    assert staging.stat().st_ino == prior_staging_inode
    assert (staging / ".dmm_manifest.json").read_bytes() == prior_manifest
    assert (staging / "payload.bin").read_bytes() == b"original"
    assert (deployed / "payload.bin").read_bytes() == b"original"
    assert (deployed / "payload.bin").stat().st_ino == prior_inode
    assert (staging / "payload.bin").stat().st_ino == prior_inode


# -----------------------------------------------------------------------------
# Preservation of User-Edited Configuration & Custom Same-Basename Files
# -----------------------------------------------------------------------------


def test_reextraction_preserves_user_edited_archive_config(temp_env: SimpleNamespace) -> None:
    """
    If a user edits a configuration file that was provided by the archive,
    re-extracting the archive must preserve the user's modifications rather than
    overwriting them with the pristine archive default.
    """
    uid = "acea6134-f6f5-59a3-984f-3430bf298c88"
    staging_dir = temp_env.tmp_path / uid
    staging_dir.mkdir()

    archive_path = temp_env.tmp_path / "mod_user_config.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("settings.ini", "[General]\nsetting=default\n")
        zf.writestr("data.bin", "binary_data")

    with zipfile.ZipFile(archive_path) as zf:
        zf.extractall(staging_dir)
    (staging_dir / ".dmm_staged").write_text(archive_path.name, encoding="utf-8")

    # User modifies settings.ini
    (staging_dir / "settings.ini").write_text("[General]\nsetting=user_customized\n")

    svc = StagingRecipeService(temp_env.db)
    recipe = StagingRecipe(game_id="test_game", mod_uid=uid, source_archive_name=archive_path.name)
    svc.reextract_and_apply_recipe(staging_dir, archive_path, recipe=recipe)

    # settings.ini must retain user changes!
    assert (staging_dir / "settings.ini").read_text() == "[General]\nsetting=user_customized\n", (
        "User modifications to archive-provided settings.ini must be preserved"
    )
    assert (staging_dir / "data.bin").read_text() == "binary_data"


def test_custom_same_basename_file_in_other_directory_preserved(
    temp_env: SimpleNamespace,
) -> None:
    """
    A user-created custom file sharing a basename with an archive member in
    another directory must not be falsely rejected by basename matching.
    """
    uid = "acea6134-f6f5-59a3-984f-3430bf298c88"
    staging_dir = temp_env.tmp_path / uid
    staging_dir.mkdir()

    archive_path = temp_env.tmp_path / "mod_custom_basename.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("archive_dir/config.ini", "archive config")
        zf.writestr("archive_dir/main.bin", "main")

    with zipfile.ZipFile(archive_path) as zf:
        zf.extractall(staging_dir)
    (staging_dir / ".dmm_staged").write_text(archive_path.name, encoding="utf-8")

    # User creates a custom config.ini in an unrelated directory
    custom_dir = staging_dir / "user_custom_dir"
    custom_dir.mkdir()
    (custom_dir / "config.ini").write_text("custom user config")

    svc = StagingRecipeService(temp_env.db)
    recipe = StagingRecipe(game_id="test_game", mod_uid=uid, source_archive_name=archive_path.name)
    svc.reextract_and_apply_recipe(staging_dir, archive_path, recipe=recipe)

    # Custom file in user_custom_dir/config.ini must survive
    assert (custom_dir / "config.ini").exists()
    assert (custom_dir / "config.ini").read_text() == "custom user config"
    assert (staging_dir / "archive_dir" / "config.ini").read_text() == "archive config"
