from __future__ import annotations

import errno
import zipfile
from pathlib import Path

import pytest

from dunamodmanager.core.archive import extract_archive
from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.models.recipe import (
    RecipeType,
    StagingRecipe,
)
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import (
    ArchiveTransformCondition,
    ArchiveTransformMapping,
    ArchiveTransformRule,
    DeploymentRule,
)
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.mod_service import ModService
from dunamodmanager.core.services.staging_recipe_service import StagingRecipeService
from dunamodmanager.core.staging import get_mod_staging_dir
from tests.unit.identity_support import seed_identity


@pytest.fixture
def temp_db(isolated_db: DatabaseManager) -> DatabaseManager:
    """Provide an isolated, fully initialized DatabaseManager."""
    for uid in [
        "066b911b-e9fc-5b43-8be7-ee47d1ed1cf6",
        "0ca0bdea-fbd3-5706-94ac-383b202c05ee",
        "1a893e27-537f-514d-8322-b3f94e416927",
        "1b896b8c-712e-50d1-86de-25915e320dd9",
        "320dc82c-5fdb-553c-ab76-0691521ee216",
        "33f71111-8876-55e2-895c-521dce7eb1b6",
        "6dcf3a00-ca67-5330-b45d-a0288305979e",
        "8d5699c8-8534-5c29-9f9f-17eb2662aae8",
        "9843189b-edb8-51dc-be40-602089fb1754",
        "acea6134-f6f5-59a3-984f-3430bf298c88",
        "f459a49e-d457-5598-96cc-21b86f89183d",
    ]:
        seed_identity(isolated_db, uid, "test_game")
    return isolated_db


@pytest.fixture
def recipe_change_env(temp_db, tmp_path, monkeypatch):
    game_id = "test_game"
    mod_uid = "33f71111-8876-55e2-895c-521dce7eb1b6"
    title = "Sample Mod"
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    staging_root = tmp_path / "staging"
    staging_root.mkdir()
    monkeypatch.setattr(config, "get_game_staging_dir", lambda *_a, **_kw: staging_root)
    monkeypatch.setattr(config, "get_game_download_dir", lambda *_a, **_kw: tmp_path)
    plugin_registry.register(
        BaseGamePlugin(
            game_id=game_id,
            domain_name=game_id,
            display_name="Sample Game",
            deployment_root=game_dir,
            deployment_rules=[DeploymentRule(pattern="Payload/**", strategy="symlink")],
        )
    )
    temp_db.profiles.ensure_default_profile(game_id)
    archive_path = tmp_path / "sample.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("Payload/keep.bin", "keep")
        archive.writestr("Payload/exclude.bin", "exclude")
    staging_dir = get_mod_staging_dir(game_id, mod_uid, title, file_name=archive_path.name)
    return game_id, mod_uid, title, game_dir, staging_dir, archive_path


@pytest.mark.parametrize("already_deployed", [False, True])
def test_recipe_save_failure_restores_staging_deployment_and_database(
    temp_db, recipe_change_env, monkeypatch, already_deployed
):
    game_id, mod_uid, title, game_dir, staging_dir, archive = recipe_change_env
    service = StagingRecipeService(temp_db)
    old = StagingRecipe(game_id, mod_uid, source_archive_name=archive.name)
    service.save_recipe(old)
    service.reextract_and_apply_recipe(staging_dir, archive, old)
    temp_db.save_local_file(game_id, mod_uid, archive.name, ModStatus.DISABLED)
    if already_deployed:
        ModService(temp_db).enable_mod(game_id, mod_uid, title, archive.name)
    previous_status = temp_db.get_local_file_status(game_id, archive.name)
    keep_link = game_dir / "Payload" / "keep.bin"
    excluded_link = game_dir / "Payload" / "exclude.bin"
    manifest = staging_dir / ".dmm_manifest.json"
    previous_manifest = manifest.read_bytes() if already_deployed else None
    new = StagingRecipe(
        game_id,
        mod_uid,
        excluded_patterns=["Payload/exclude.bin"],
        source_archive_name=archive.name,
    )
    save = temp_db.save_staging_recipe

    def write_then_fail(recipe):
        assert keep_link.read_text() == "keep"
        assert not excluded_link.is_symlink()
        assert temp_db.get_local_file_status(game_id, archive.name) == ModStatus.ENABLED
        save(recipe)
        raise OSError(errno.ENOSPC, "Recipe save failed")

    with monkeypatch.context() as failure:
        failure.setattr(temp_db, "save_staging_recipe", write_then_fail)
        with pytest.raises(OSError, match="Recipe save failed"):
            service.apply_and_save_recipe(
                new,
                staging_dir,
                archive,
                title=title,
                file_name=archive.name,
                deploy=not already_deployed,
            )

    assert (staging_dir / "Payload" / "exclude.bin").read_text() == "exclude"
    assert temp_db.get_local_file_status(game_id, archive.name) == previous_status
    assert service.get_recipe(game_id, mod_uid) == old
    if already_deployed:
        assert excluded_link.read_text() == "exclude"
        assert manifest.read_bytes() == previous_manifest
    else:
        assert not keep_link.is_symlink()
        assert not manifest.exists()


def test_reset_configuration_reextracts_and_refreshes_deployment(temp_db, recipe_change_env):
    game_id, mod_uid, title, game_dir, staging_dir, archive = recipe_change_env
    service = StagingRecipeService(temp_db)
    recipe = StagingRecipe(
        game_id,
        mod_uid,
        excluded_patterns=["Payload/exclude.bin"],
        source_archive_name=archive.name,
    )
    temp_db.save_local_file(game_id, mod_uid, archive.name, ModStatus.DISABLED)

    result = service.apply_and_save_recipe(
        recipe, staging_dir, archive, title=title, file_name=archive.name, deploy=True
    )
    assert result.status == ModStatus.ENABLED
    assert (game_dir / "Payload" / "keep.bin").is_symlink()
    assert not (game_dir / "Payload" / "exclude.bin").exists()
    assert service.get_recipe(game_id, mod_uid) is not None
    assert service.get_standard_roots(game_id) == {"payload"}

    result = service.reset_mod_configuration(
        game_id, mod_uid, staging_dir, archive, title=title, file_name=archive.name
    )
    assert result.status == ModStatus.ENABLED
    assert service.resolve_recipe(game_id, mod_uid, title=title, file_name=archive.name) is None
    assert (game_dir / "Payload" / "exclude.bin").read_text() == "exclude"


def test_reset_configuration_restores_deployment_if_deleting_the_recipe_fails(
    temp_db, recipe_change_env, monkeypatch
):
    game_id, mod_uid, title, game_dir, staging_dir, archive = recipe_change_env
    service = StagingRecipeService(temp_db)
    recipe = StagingRecipe(
        game_id,
        mod_uid,
        excluded_patterns=["Payload/exclude.bin"],
        source_archive_name=archive.name,
    )
    temp_db.save_local_file(game_id, mod_uid, archive.name, ModStatus.DISABLED)
    service.apply_and_save_recipe(
        recipe, staging_dir, archive, title=title, file_name=archive.name, deploy=True
    )
    deployed = game_dir / "Payload" / "exclude.bin"
    delete = temp_db.delete_staging_recipe

    def delete_then_fail(*args, **kwargs):
        assert deployed.read_text() == "exclude"
        if delete(*args, **kwargs):
            raise PermissionError(errno.EACCES, "Recipe deletion failed")
        return False

    monkeypatch.setattr(temp_db, "delete_staging_recipe", delete_then_fail)
    with pytest.raises(PermissionError, match="Recipe deletion failed"):
        service.reset_mod_configuration(
            game_id, mod_uid, staging_dir, archive, title=title, file_name=archive.name
        )
    assert not deployed.is_symlink()
    assert not (staging_dir / "Payload" / "exclude.bin").exists()
    assert service.get_recipe(game_id, mod_uid) == recipe


# ---------------------------------------------------------------------------
# Domain Model Tests
# ---------------------------------------------------------------------------


def test_staging_recipe_model_serialization() -> None:
    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="1a893e27-537f-514d-8322-b3f94e416927",
        profile_id="playthrough_a",
        recipe_type=RecipeType.FILE_FILTER,
        root_subfolder="Y-Body",
        excluded_patterns=["*right_arm*.archive"],
        fomod_selections={"Step 1": ["Option A"]},
        archive_hash="md5_abc123",
    )

    assert recipe.is_profile_specific is True
    data = recipe.to_dict()
    assert data["recipe_type"] == "file_filter"
    assert data["root_subfolder"] == "Y-Body"
    assert data["excluded_patterns"] == ["*right_arm*.archive"]

    json_str = recipe.to_json()
    restored = StagingRecipe.from_json(json_str)
    assert restored.game_id == "test_game"
    assert restored.mod_uid == "1a893e27-537f-514d-8322-b3f94e416927"
    assert restored.profile_id == "playthrough_a"
    assert restored.recipe_type == RecipeType.FILE_FILTER
    assert restored.root_subfolder == "Y-Body"
    assert restored.excluded_patterns == ["*right_arm*.archive"]
    assert restored.fomod_selections == {"Step 1": ["Option A"]}
    assert restored.archive_hash == "md5_abc123"


def test_staging_recipe_global_profile_flag() -> None:
    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="33f71111-8876-55e2-895c-521dce7eb1b6",
        profile_id="",
    )
    assert recipe.is_profile_specific is False


# ---------------------------------------------------------------------------
# Repository Tests (CRUD & Option B Profile Resolution)
# ---------------------------------------------------------------------------


def test_recipe_repository_crud_and_fallback(temp_db: DatabaseManager) -> None:
    repo = temp_db.recipes

    # 1. No recipe initially
    assert (
        repo.get_recipe("test_game", "6dcf3a00-ca67-5330-b45d-a0288305979e", profile_id="") is None
    )
    assert (
        repo.resolve_active_recipe(
            "test_game", "6dcf3a00-ca67-5330-b45d-a0288305979e", profile_id="profile_1"
        )
        is None
    )

    # 2. Save global recipe (profile_id="")
    global_recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="6dcf3a00-ca67-5330-b45d-a0288305979e",
        profile_id="",
        recipe_type=RecipeType.FILE_FILTER,
        root_subfolder="Standard_Body",
    )
    repo.save_recipe(global_recipe)

    # Global lookup
    loaded_global = repo.get_recipe(
        "test_game", "6dcf3a00-ca67-5330-b45d-a0288305979e", profile_id=""
    )
    assert loaded_global is not None
    assert loaded_global.root_subfolder == "Standard_Body"

    # Resolving for a profile with no override should fall back to global
    fallback_res = repo.resolve_active_recipe(
        "test_game", "6dcf3a00-ca67-5330-b45d-a0288305979e", profile_id="profile_1"
    )
    assert fallback_res is not None
    assert fallback_res.profile_id == ""
    assert fallback_res.root_subfolder == "Standard_Body"

    # 3. Save profile-specific override (Option B)
    profile_override = StagingRecipe(
        game_id="test_game",
        mod_uid="6dcf3a00-ca67-5330-b45d-a0288305979e",
        profile_id="profile_1",
        recipe_type=RecipeType.FILE_FILTER,
        root_subfolder="Y-Body_Refit",
    )
    repo.save_recipe(profile_override)

    # Profile lookup now returns the override
    override_res = repo.resolve_active_recipe(
        "test_game", "6dcf3a00-ca67-5330-b45d-a0288305979e", profile_id="profile_1"
    )
    assert override_res is not None
    assert override_res.profile_id == "profile_1"
    assert override_res.root_subfolder == "Y-Body_Refit"

    # Another profile still falls back to global
    other_res = repo.resolve_active_recipe(
        "test_game", "6dcf3a00-ca67-5330-b45d-a0288305979e", profile_id="profile_2"
    )
    assert other_res is not None
    assert other_res.profile_id == ""
    assert other_res.root_subfolder == "Standard_Body"

    # 4. List recipes
    all_recipes = repo.list_recipes_for_game("test_game")
    assert len(all_recipes) == 2

    # 5. Delete specific override
    assert (
        repo.delete_recipe(
            "test_game", "6dcf3a00-ca67-5330-b45d-a0288305979e", profile_id="profile_1"
        )
        is True
    )
    # Now profile_1 falls back to global again
    resolved_after_delete = repo.resolve_active_recipe(
        "test_game", "6dcf3a00-ca67-5330-b45d-a0288305979e", profile_id="profile_1"
    )
    assert resolved_after_delete is not None
    assert resolved_after_delete.profile_id == ""

    # 6. Delete all recipes for mod
    deleted_count = repo.delete_all_mod_recipes("test_game", "6dcf3a00-ca67-5330-b45d-a0288305979e")
    assert deleted_count == 1
    assert (
        repo.get_recipe("test_game", "6dcf3a00-ca67-5330-b45d-a0288305979e", profile_id="") is None
    )


# ---------------------------------------------------------------------------
# StagingRecipeService Tests
# ---------------------------------------------------------------------------


def test_scan_and_backup_unmanaged_files(temp_db: DatabaseManager, tmp_path: Path) -> None:
    service = StagingRecipeService(temp_db)
    staging_dir = tmp_path / "staging_mod"
    staging_dir.mkdir()

    # Original archive files
    (staging_dir / "archive").mkdir()
    (staging_dir / "archive" / "mod.archive").write_text("mod content")

    # User-created custom files
    (staging_dir / "user_tweaks.ini").write_text("[Settings]\ncustom=1")
    (staging_dir / "archive" / "custom_config.json").write_text('{"val": 42}')

    # DMM internal markers
    (staging_dir / ".dmm_manifest.json").write_text("{}")
    (staging_dir / ".dmm_staged").write_text("archive.zip")

    archive_members = ["archive/mod.archive"]

    # 1. Scan for unmanaged files
    unmanaged = service.scan_unmanaged_files(staging_dir, archive_members)
    unmanaged_names = {f.relative_to(staging_dir).as_posix() for f in unmanaged}

    assert "user_tweaks.ini" in unmanaged_names
    assert "archive/custom_config.json" in unmanaged_names
    assert "archive/mod.archive" not in unmanaged_names
    assert ".dmm_manifest.json" not in unmanaged_names
    assert ".dmm_staged" not in unmanaged_names

    # 2. Backup unmanaged files
    backup_dir = tmp_path / "backup"
    backed_up = service.backup_unmanaged_files(staging_dir, unmanaged, backup_dir)
    assert len(backed_up) == 2
    assert (backup_dir / "user_tweaks.ini").read_text() == "[Settings]\ncustom=1"
    assert (backup_dir / "archive" / "custom_config.json").read_text() == '{"val": 42}'

    # 3. Simulate clean re-extraction into target_dir
    target_dir = tmp_path / "new_staging"
    target_dir.mkdir()
    (target_dir / "archive").mkdir()
    (target_dir / "archive" / "mod.archive").write_text("updated mod content")

    restored = service.restore_unmanaged_files(backup_dir, target_dir)
    assert len(restored) == 2
    assert (target_dir / "user_tweaks.ini").read_text() == "[Settings]\ncustom=1"
    assert (target_dir / "archive" / "custom_config.json").read_text() == '{"val": 42}'


def test_apply_recipe_root_subfolder_elevation(temp_db: DatabaseManager, tmp_path: Path) -> None:
    service = StagingRecipeService(temp_db)
    staging_dir = tmp_path / "staging_clothes"
    staging_dir.mkdir()

    # Create clothing mod variants
    (staging_dir / "X-Body" / "archive" / "pc" / "mod").mkdir(parents=True)
    (staging_dir / "X-Body" / "archive" / "pc" / "mod" / "x.archive").write_text("X")

    (staging_dir / "Y-Body" / "archive" / "pc" / "mod").mkdir(parents=True)
    (staging_dir / "Y-Body" / "archive" / "pc" / "mod" / "y.archive").write_text("Y")

    (staging_dir / "Z-Body" / "archive" / "pc" / "mod").mkdir(parents=True)
    (staging_dir / "Z-Body" / "archive" / "pc" / "mod" / "z.archive").write_text("Z")

    (staging_dir / ".dmm_staged").write_text("clothes.zip")

    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="320dc82c-5fdb-553c-ab76-0691521ee216",
        recipe_type=RecipeType.FILE_FILTER,
        root_subfolder="Y-Body",
    )

    remaining = service.apply_recipe_to_staging(staging_dir, recipe)
    remaining_rel = {p.relative_to(staging_dir).as_posix() for p in remaining}

    # Y-Body should have been elevated to the root of staging_dir
    assert "archive/pc/mod/y.archive" in remaining_rel
    assert not (staging_dir / "X-Body").exists()
    assert not (staging_dir / "Z-Body").exists()
    assert (staging_dir / ".dmm_staged").exists()


def test_apply_recipe_loose_file_exclusions(temp_db: DatabaseManager, tmp_path: Path) -> None:
    service = StagingRecipeService(temp_db)
    staging_dir = tmp_path / "staging_tattoo"
    staging_dir.mkdir()

    mod_dir = staging_dir / "archive" / "pc" / "mod"
    mod_dir.mkdir(parents=True)

    (mod_dir / "body_tattoo.archive").write_text("body")
    (mod_dir / "left_arm_tattoo.archive").write_text("left")
    (mod_dir / "right_arm_tattoo.archive").write_text("right")

    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="0ca0bdea-fbd3-5706-94ac-383b202c05ee",
        recipe_type=RecipeType.FILE_FILTER,
        excluded_patterns=["*right_arm*.archive"],
    )

    remaining = service.apply_recipe_to_staging(staging_dir, recipe)
    remaining_names = {p.name for p in remaining}

    assert "body_tattoo.archive" in remaining_names
    assert "left_arm_tattoo.archive" in remaining_names
    assert "right_arm_tattoo.archive" not in remaining_names
    assert not (mod_dir / "right_arm_tattoo.archive").exists()


def test_evaluate_update_drift_detection(temp_db: DatabaseManager) -> None:
    service = StagingRecipeService(temp_db)

    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="f459a49e-d457-5598-96cc-21b86f89183d",
        recipe_type=RecipeType.FILE_FILTER,
        root_subfolder="Y-Body",
        excluded_patterns=["*right_arm*.archive"],
    )

    # 1. Matching new archive files
    new_files_match = [
        "Y-Body/archive/pc/mod/clothes.archive",
        "Y-Body/archive/pc/mod/right_arm_tattoo.archive",
    ]
    res_match = service.evaluate_update_drift(recipe, new_files_match)
    assert res_match.has_drift is False
    assert res_match.is_applicable is True
    assert len(res_match.missing_files) == 0

    # 2. Upstream removed Y-Body variant
    new_files_no_variant = [
        "X-Body/archive/pc/mod/clothes.archive",
        "Z-Body/archive/pc/mod/clothes.archive",
    ]
    res_drift = service.evaluate_update_drift(recipe, new_files_no_variant)
    assert res_drift.has_drift is True
    assert res_drift.is_applicable is False
    assert "Y-Body" in res_drift.missing_files


def test_detect_variant_folders(temp_db: DatabaseManager, tmp_path: Path) -> None:
    service = StagingRecipeService(temp_db)
    staging_dir = tmp_path / "staging_detect"
    staging_dir.mkdir()

    # Create variant folders with recognized game roots inside
    (staging_dir / "X-Body" / "archive").mkdir(parents=True)
    (staging_dir / "Y-Body" / "archive").mkdir(parents=True)
    (staging_dir / "Z-Body" / "bin").mkdir(parents=True)
    # A standard recognized root should NOT be detected as a variant
    (staging_dir / "archive").mkdir()
    (staging_dir / "r6").mkdir()
    # A metadata directory should NOT be detected as a variant
    (staging_dir / ".dmm_fomod").mkdir()
    (staging_dir / "fomod").mkdir()

    accepted_roots = {"archive", "bin", "r6"}
    variants = service.detect_variant_folders(staging_dir, accepted_roots=accepted_roots)
    assert variants == ["X-Body", "Y-Body", "Z-Body"]

    # Even with accepted_roots=None, standard game roots (archive, r6) are never variants
    variants_no_roots = service.detect_variant_folders(staging_dir)
    assert variants_no_roots == ["X-Body", "Y-Body", "Z-Body"]


def test_reextract_and_apply_recipe_end_to_end(temp_db: DatabaseManager, tmp_path: Path) -> None:
    service = StagingRecipeService(temp_db)

    # 1. Create a dummy mod archive
    archive_path = tmp_path / "clothes_mod.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("X-Body/archive/pc/mod/x.archive", "X data")
        zf.writestr("Y-Body/archive/pc/mod/skin.archive", "Y skin")
        zf.writestr("Y-Body/archive/pc/mod/right_arm.archive", "Y arm")

    # 2. Initial extraction to staging
    staging_dir = tmp_path / "staging_clothes"
    staging_dir.mkdir()
    with zipfile.ZipFile(archive_path, "r") as zf:
        zf.extractall(staging_dir)

    # User adds custom settings file
    (staging_dir / "custom_tweaks.ini").write_text("[Tweaks]\nenabled=true")

    # 3. Configure recipe (Variant Y-Body + exclude right_arm)
    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="acea6134-f6f5-59a3-984f-3430bf298c88",
        recipe_type=RecipeType.FILE_FILTER,
        root_subfolder="Y-Body",
        excluded_patterns=["*right_arm*.archive"],
    )

    remaining = service.reextract_and_apply_recipe(staging_dir, archive_path, recipe=recipe)
    remaining_names = {p.name for p in remaining}

    assert "skin.archive" in remaining_names
    assert "right_arm.archive" not in remaining_names
    assert not (staging_dir / "X-Body").exists()
    assert (staging_dir / "custom_tweaks.ini").read_text() == "[Tweaks]\nenabled=true"
    assert (staging_dir / ".dmm_staged").read_text() == "clothes_mod.zip"


def test_recipe_rebuild_preserves_java_package_and_user_files(
    temp_db: DatabaseManager, tmp_path: Path
) -> None:
    from dunamodmanager.core.archive import get_archive_file_list

    package = tmp_path / "sample.jar"
    with zipfile.ZipFile(package, "w") as jar:
        jar.writestr("example/Sample.class", b"java payload")

    assert get_archive_file_list(package) == ["sample.jar"]

    staging = tmp_path / "stage"
    extract_archive(package, staging)
    (staging / "custom.ini").write_text("value=1", encoding="utf-8")
    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="066b911b-e9fc-5b43-8be7-ee47d1ed1cf6",
        recipe_type=RecipeType.FOLDER_MAP,
        folder_mappings={"sample.jar": "mods"},
    )

    rebuilt = StagingRecipeService(temp_db).reextract_and_apply_recipe(staging, package, recipe)

    deployed_package = staging / "mods" / package.name
    assert set(rebuilt) == {deployed_package, staging / "custom.ini"}
    assert deployed_package.read_bytes() == package.read_bytes()
    assert (staging / "custom.ini").read_text(encoding="utf-8") == "value=1"
    assert not (staging / package.name).exists()


def test_reextraction_does_not_restore_excluded_windows_archive_member(
    temp_db: DatabaseManager, tmp_path: Path
) -> None:
    archive = tmp_path / "mod.zip"
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr(r"Data\excluded.esp", "archive payload")
        package.writestr(r"Data\keep.esp", "kept payload")
    staging = tmp_path / "stage"
    extract_archive(archive, staging)
    assert (staging / "Data" / "excluded.esp").is_file()
    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="066b911b-e9fc-5b43-8be7-ee47d1ed1cf6",
        excluded_patterns=["Data/excluded.esp"],
    )

    result = StagingRecipeService(temp_db).reextract_and_apply_recipe(staging, archive, recipe)

    assert result == [staging / "Data" / "keep.esp"]
    assert not (staging / "Data" / "excluded.esp").exists()


def test_reextraction_preserves_user_files_when_archive_listing_is_empty(
    temp_db: DatabaseManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = tmp_path / "mod.zip"
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("settings.ini", "value=0")
        package.writestr("excludable.bin", "archive payload")
    staging = tmp_path / "stage"
    extract_archive(archive, staging)
    (staging / "settings.ini").write_text("value=1")
    (staging / "custom.ini").write_text("custom")
    monkeypatch.setattr("dunamodmanager.core.archive.get_archive_file_list", lambda _path: [])
    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="066b911b-e9fc-5b43-8be7-ee47d1ed1cf6",
        excluded_patterns=["excludable.bin"],
    )

    StagingRecipeService(temp_db).reextract_and_apply_recipe(staging, archive, recipe)

    assert (staging / "settings.ini").read_text() == "value=1"
    assert (staging / "custom.ini").read_text() == "custom"
    assert not (staging / "excludable.bin").exists()


def test_elevation_retains_cached_fomod_and_relink_journals(
    temp_db: DatabaseManager, tmp_path: Path
) -> None:
    staging = tmp_path / "stage"
    (staging / "variant").mkdir(parents=True)
    (staging / "variant" / "payload.bin").write_text("payload")
    (staging / ".dmm_fomod").mkdir()
    config = staging / ".dmm_fomod" / "ModuleConfig.xml"
    config.write_text("<config/>")
    journals = [
        staging / ".dmm_relink_txn_pending.json",
        staging / ".dmm_relink_recovery_pending.json",
    ]
    for journal in journals:
        journal.write_text(journal.name)
    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="066b911b-e9fc-5b43-8be7-ee47d1ed1cf6",
        root_subfolder="variant",
        excluded_patterns=["*.json", "*.xml"],
    )

    result = StagingRecipeService(temp_db).apply_recipe_to_staging(staging, recipe)

    assert result == [staging / "payload.bin"]
    assert config.read_text() == "<config/>"
    assert [journal.read_text() for journal in journals] == [path.name for path in journals]


def test_failed_publication_restores_the_original_staging_directory(
    temp_db: DatabaseManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staging = tmp_path / "stage"
    staging.mkdir()
    (staging / "payload.bin").write_bytes(b"original")
    original_inode = staging.stat().st_ino
    rename = Path.rename
    failed_promotion = False

    def fail_candidate_promotion(source: Path, destination: Path) -> Path:
        nonlocal failed_promotion
        if destination == staging and not failed_promotion:
            assert source.parent == staging.parent
            failed_promotion = True
            raise OSError("injected rename error")
        return rename(source, destination)

    monkeypatch.setattr(Path, "rename", fail_candidate_promotion)
    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="066b911b-e9fc-5b43-8be7-ee47d1ed1cf6",
        excluded_patterns=["payload.bin"],
    )

    with pytest.raises(OSError, match="injected rename error"):
        StagingRecipeService(temp_db).apply_recipe_to_staging(staging, recipe)

    assert staging.stat().st_ino == original_inode
    assert (staging / "payload.bin").read_bytes() == b"original"


@pytest.mark.parametrize("enable", [False, True], ids=["stage", "enable"])
def test_mod_applies_saved_fomod_recipe_on_extraction(
    isolated_db, test_plugin, register_test_mod, enable
):
    domain = test_plugin.domain_name
    mod_uid = register_test_mod(isolated_db, game=domain)
    title, filename = "Test FOMOD Mod", "fomod_mod.zip"
    module_config = """
    <config><installSteps><installStep name="Extras">
      <group name="Options" type="SelectAny">
        <plugin name="Extra content">
          <files><file source="optional.bin" destination="mods/extra.bin"/></files>
        </plugin>
      </group>
    </installStep></installSteps></config>
    """
    with zipfile.ZipFile(config.get_game_download_dir(domain) / filename, "w") as archive:
        archive.writestr("fomod/ModuleConfig.xml", module_config)
        archive.writestr("optional.bin", "selected content")
    isolated_db.save_local_file(domain, mod_uid, filename, ModStatus.DOWNLOADED)
    isolated_db.profiles.create_profile(domain, "alternate", "Alternate")
    isolated_db.profiles.set_active_profile(domain, "alternate")

    with ModManager(db=isolated_db) as manager:
        manager.save_staging_recipe(
            StagingRecipe(
                game_id=domain,
                mod_uid=mod_uid,
                profile_id="alternate",
                recipe_type=RecipeType.FOMOD,
                fomod_selections={"Extras": ["Extra content"]},
            )
        )
        run = manager.enable_mod if enable else manager.stage_mod
        run(domain, mod_uid, title, filename)

    staged = get_mod_staging_dir(domain, mod_uid, title, file_name=filename)
    assert (staged / "mods/extra.bin").read_text() == "selected content"
    expected = ModStatus.ENABLED if enable else ModStatus.DISABLED
    assert isolated_db.get_local_file_status(domain, filename) == expected
    deployed = test_plugin.deployment_root / "mods/extra.bin"
    if enable:
        assert deployed.read_text() == "selected content"
    else:
        assert not deployed.exists()


@pytest.mark.parametrize(
    "failure", [None, "corrupt_archive", "empty_installer", errno.EACCES, errno.ENOSPC]
)
@pytest.mark.parametrize("route_payload", [False, True])
def test_repair_rebuilds_metadata_only_fomod_staging(
    isolated_db, test_plugin, register_test_mod, monkeypatch, caplog, failure, route_payload
):
    from dunamodmanager.core.verifier import repair_mod_deployment, verify_mod_integrity

    domain = test_plugin.domain_name
    if route_payload:
        test_plugin.archive_transforms = [
            ArchiveTransformRule(
                id="route_installed_payload",
                name="Route Installed Payload",
                when=ArchiveTransformCondition(has_any=["mods/**"], missing_all=["Data/**"]),
                route=[ArchiveTransformMapping(match="mods", to="Data")],
            )
        ]
        test_plugin.deployment_rules = [
            DeploymentRule(pattern="Data/**", strategy="symlink"),
            DeploymentRule(pattern="**", strategy="ignore"),
        ]
    mod_uid = register_test_mod(isolated_db, game=domain)
    title, filename = "Test Installed Mod", "installed_mod.zip"
    module_config = """
        <config><requiredInstallFiles><folder source="core" destination=""/>
        </requiredInstallFiles><installSteps><installStep name="Options">
        <group name="Variants" type="SelectExactlyOne"><plugin name="Selected">
        <files><folder source="selected" destination=""/></files></plugin>
        <plugin name="Other"><files><folder source="other" destination=""/></files>
        </plugin></group></installStep></installSteps></config>
    """
    if failure == "empty_installer":
        module_config = "<config/>"
    archive_path = config.get_game_download_dir(domain) / filename
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("Installer/fomod/ModuleConfig.xml", module_config)
        archive.writestr("Installer/core/mods/base.bin", "required content")
        archive.writestr("Installer/selected/mods/payload.bin", "selected content")
        archive.writestr("Installer/other/mods/unused.bin", "unselected content")
    isolated_db.save_local_file(domain, mod_uid, filename, ModStatus.ENABLED)
    staged = get_mod_staging_dir(domain, mod_uid, title, file_name=filename)
    (staged / ".dmm_fomod").mkdir(parents=True)
    (staged / ".dmm_fomod/ModuleConfig.xml").write_text(module_config)
    (staged / ".dmm_staged").write_text(filename)
    before = {p.relative_to(staged): p.read_bytes() for p in staged.rglob("*") if p.is_file()}

    if failure == "corrupt_archive":
        archive_path.write_bytes(b"invalid archive")
    elif isinstance(failure, int):

        def fail_extract(*args, **kwargs):
            raise OSError(failure, "Extraction failed")

        monkeypatch.setattr("dunamodmanager.core.staging.extract_archive", fail_extract)

    with ModManager(db=isolated_db) as manager:
        manager.save_staging_recipe(
            StagingRecipe(
                game_id=domain,
                mod_uid=mod_uid,
                recipe_type=RecipeType.HYBRID,
                root_subfolder="Installer",
                fomod_selections={"Options": ["Selected"]},
                source_archive_name=filename,
            )
        )
        result = repair_mod_deployment(
            domain, mod_uid, title, filename, conflict_service=manager.conflict_service
        )
        assert result is (failure is None)
        assert isolated_db.get_local_file_status(domain, filename) == ModStatus.ENABLED
        if failure is None:
            prefix = Path("Data") if route_payload else Path()
            assert (staged / prefix / "mods/base.bin").read_text() == "required content"
            assert (staged / prefix / "mods/payload.bin").read_text() == "selected content"
            assert not (staged / prefix / "mods/unused.bin").exists()
            assert (
                test_plugin.deployment_root / prefix / "mods/payload.bin"
            ).read_text() == "selected content"
            assert (
                verify_mod_integrity(
                    domain,
                    mod_uid,
                    title,
                    filename,
                    db=isolated_db,
                    conflict_service=manager.conflict_service,
                )
                == []
            )
        else:
            if failure == "empty_installer":
                assert "Archive recovery produced no deployable files" in caplog.text
            assert {
                p.relative_to(staged): p.read_bytes() for p in staged.rglob("*") if p.is_file()
            } == before
            assert not (test_plugin.deployment_root / "mods/payload.bin").exists()


def test_detect_variant_folders_with_loose_archives(
    temp_db: DatabaseManager, tmp_path: Path
) -> None:
    """Verify variant folders containing loose archive files are detected."""
    service = StagingRecipeService(temp_db)
    staging_dir = tmp_path / "staging_loose_variants"
    staging_dir.mkdir()

    # Create variant folders with loose .archive files (no inner archive/pc/mod dir)
    (staging_dir / "Option 1 - Blue").mkdir()
    (staging_dir / "Option 1 - Blue" / "blue.archive").write_text("blue")
    (staging_dir / "Option 2 - Red").mkdir()
    (staging_dir / "Option 2 - Red" / "red.archive").write_text("red")

    accepted_roots = {"archive", "r6", "bin"}
    variants = service.detect_variant_folders(
        staging_dir, accepted_roots=accepted_roots, game_id="test_game"
    )
    assert variants == ["Option 1 - Blue", "Option 2 - Red"]


def test_scan_unmanaged_files_accounts_for_previous_recipe(
    temp_db: DatabaseManager, tmp_path: Path
) -> None:
    """Verify scan_unmanaged_files does not falsely flag elevated/mapped files as unmanaged."""
    service = StagingRecipeService(temp_db)
    staging_dir = tmp_path / "staging_recipe_unmanaged"
    staging_dir.mkdir()

    # Archive members were in X-Body
    archive_members = [
        "X-Body/archive/pc/mod/x.archive",
        "Y-Body/archive/pc/mod/y.archive",
    ]

    # Staging has x.archive elevated to root
    elevated_dir = staging_dir / "archive" / "pc" / "mod"
    elevated_dir.mkdir(parents=True)
    (elevated_dir / "x.archive").write_text("x")

    # Plus a genuinely unmanaged user tweak
    (staging_dir / "custom_user_settings.ini").write_text("[User]\nval=1")

    # With recipe awareness (previous recipe elevated X-Body)
    previous_recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="8d5699c8-8534-5c29-9f9f-17eb2662aae8",
        root_subfolder="X-Body",
    )
    unmanaged = service.scan_unmanaged_files(staging_dir, archive_members, recipe=previous_recipe)
    unmanaged_names = {p.name for p in unmanaged}

    assert "x.archive" not in unmanaged_names
    assert "custom_user_settings.ini" in unmanaged_names

    # Without recipe awareness, basename safeguard still identifies relocated archive members
    unmanaged_no_recipe = service.scan_unmanaged_files(staging_dir, archive_members, recipe=None)
    unmanaged_no_recipe_names = {p.name for p in unmanaged_no_recipe}
    assert "x.archive" not in unmanaged_no_recipe_names
    assert "custom_user_settings.ini" in unmanaged_no_recipe_names


def test_reextract_and_apply_recipe_no_duplicate_files_on_variant_switch(
    temp_db: DatabaseManager, tmp_path: Path
) -> None:
    """Verify switching variants or re-extracting after elevation produces no duplicate files."""
    service = StagingRecipeService(temp_db)

    # Create archive with 2 variants
    archive_path = tmp_path / "variant_mod.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("Option A/archive/pc/mod/opt_a.archive", "A")
        zf.writestr("Option B/archive/pc/mod/opt_b.archive", "B")

    staging_dir = tmp_path / "staging_variant_mod"
    staging_dir.mkdir()
    with zipfile.ZipFile(archive_path, "r") as zf:
        zf.extractall(staging_dir)

    # 1. First elevation to Option A
    recipe_a = StagingRecipe(
        game_id="test_game",
        mod_uid="9843189b-edb8-51dc-be40-602089fb1754",
        root_subfolder="Option A",
        source_archive_name="variant_mod.zip",
    )
    remaining_a = service.reextract_and_apply_recipe(staging_dir, archive_path, recipe=recipe_a)
    names_a = {p.name for p in remaining_a}
    assert "opt_a.archive" in names_a
    assert "opt_b.archive" not in names_a
    assert not (staging_dir / "Option A").exists()
    assert not (staging_dir / "Option B").exists()

    # 2. Switch to Option B (or save new recipe) passing existing_recipe
    recipe_b = StagingRecipe(
        game_id="test_game",
        mod_uid="9843189b-edb8-51dc-be40-602089fb1754",
        root_subfolder="Option B",
        source_archive_name="variant_mod.zip",
    )
    remaining_b = service.reextract_and_apply_recipe(
        staging_dir, archive_path, recipe=recipe_b, existing_recipe=recipe_a
    )
    names_b = {p.name for p in remaining_b}
    assert "opt_b.archive" in names_b
    # opt_a must NOT be duplicated or retained!
    assert "opt_a.archive" not in names_b
    assert not (staging_dir / "Option A").exists()
    assert not (staging_dir / "Option B").exists()


def test_staging_recipe_lookup_with_uuid(temp_db: DatabaseManager) -> None:
    """Verify StagingRecipeService persists and resolves recipes with permanent mod UUID."""
    service = StagingRecipeService(temp_db)
    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="066b911b-e9fc-5b43-8be7-ee47d1ed1cf6",
        root_subfolder="Booty",
        source_archive_name="garment.zip",
    )
    service.save_recipe(recipe)

    # Lookup with integer mod_uid
    found_by_int = service.resolve_recipe("test_game", "066b911b-e9fc-5b43-8be7-ee47d1ed1cf6")
    assert found_by_int is not None
    assert found_by_int.mod_uid == "066b911b-e9fc-5b43-8be7-ee47d1ed1cf6"
    assert found_by_int.root_subfolder == "Booty"

    # Lookup with string mod_uid
    found_by_str = service.resolve_recipe("test_game", "066b911b-e9fc-5b43-8be7-ee47d1ed1cf6")
    assert found_by_str is not None
    assert found_by_str.mod_uid == "066b911b-e9fc-5b43-8be7-ee47d1ed1cf6"
    assert found_by_str.root_subfolder == "Booty"

    # Delete with int
    deleted = service.delete_recipe("test_game", "066b911b-e9fc-5b43-8be7-ee47d1ed1cf6")
    assert deleted is True
    assert service.resolve_recipe("test_game", "066b911b-e9fc-5b43-8be7-ee47d1ed1cf6") is None


def test_stage_mod_applies_active_profile_variant(isolated_db, test_plugin, register_test_mod):
    domain = test_plugin.domain_name
    mod_uid = register_test_mod(isolated_db, game=domain)
    title, filename = "Test Variant Mod", "variants.zip"
    with zipfile.ZipFile(config.get_game_download_dir(domain) / filename, "w") as archive:
        archive.writestr("VariantA/payload.bin", "global variant")
        archive.writestr("VariantB/payload.bin", "profile variant")
    isolated_db.save_local_file(domain, mod_uid, filename, ModStatus.DOWNLOADED)
    isolated_db.profiles.create_profile(domain, "alternate", "Alternate")
    isolated_db.profiles.set_active_profile(domain, "alternate")

    with ModManager(db=isolated_db) as manager:
        for profile_id, folder in (("", "VariantA"), ("alternate", "VariantB")):
            manager.save_staging_recipe(
                StagingRecipe(
                    game_id=domain,
                    mod_uid=mod_uid,
                    profile_id=profile_id,
                    recipe_type=RecipeType.FILE_FILTER,
                    root_subfolder=folder,
                )
            )
        manager.stage_mod(domain, mod_uid, title, filename)

    staged = get_mod_staging_dir(domain, mod_uid, title, file_name=filename)
    assert (staged / "payload.bin").read_text() == "profile variant"
    assert not (staged / "VariantA").exists()
    assert isolated_db.get_local_file_status(domain, filename) == ModStatus.DISABLED


def test_multi_file_recipe_resolution_and_isolation(temp_db: DatabaseManager) -> None:
    """
    Verify that multi-file mods (e.g. Nexus Mod with multiple distinct files)
    maintain completely isolated recipes per file without tangling or overwriting.
    """
    game_id = "test_game"
    mod_uid = "066b911b-e9fc-5b43-8be7-ee47d1ed1cf6"
    title = "Test Garment"
    file_1 = "Test_Garment_Main-13878-1-0.zip"
    file_2 = "Test_Garment_Atelier_Store-13878-1-0.zip"

    # 1. Initially no recipe for either file
    assert temp_db.resolve_staging_recipe(game_id, mod_uid, title=title, file_name=file_1) is None
    assert temp_db.resolve_staging_recipe(game_id, mod_uid, title=title, file_name=file_2) is None

    # 2. Save recipe for File 1
    recipe_1 = StagingRecipe(
        game_id=game_id,
        mod_uid=mod_uid,
        variant_key=StagingRecipe.make_variant_key(title, file_1),
        profile_id="",
        recipe_type=RecipeType.FILE_FILTER,
        root_subfolder="Booty",
        source_archive_name=file_1,
    )
    temp_db.save_staging_recipe(recipe_1)

    # File 1 resolves its recipe
    res_1 = temp_db.resolve_staging_recipe(game_id, mod_uid, title=title, file_name=file_1)
    assert res_1 is not None
    assert res_1.root_subfolder == "Booty"

    # File 2 must NOT receive File 1's recipe (no cross-file tangling)
    res_2_initial = temp_db.resolve_staging_recipe(game_id, mod_uid, title=title, file_name=file_2)
    assert res_2_initial is None

    # 3. Save recipe for File 2
    recipe_2 = StagingRecipe(
        game_id=game_id,
        mod_uid=mod_uid,
        variant_key=StagingRecipe.make_variant_key(title, file_2),
        profile_id="",
        recipe_type=RecipeType.FOLDER_MAP,
        folder_mappings={"Atelier": "r6/scripts"},
        source_archive_name=file_2,
    )
    temp_db.save_staging_recipe(recipe_2)

    # Both recipes co-exist in DB without overwriting
    res_1_after = temp_db.resolve_staging_recipe(game_id, mod_uid, title=title, file_name=file_1)
    res_2_after = temp_db.resolve_staging_recipe(game_id, mod_uid, title=title, file_name=file_2)
    assert res_1_after is not None
    assert res_1_after.root_subfolder == "Booty"
    assert res_2_after is not None
    assert res_2_after.folder_mappings == {"Atelier": "r6/scripts"}

    # 4. Profile override on File 1 only
    prof_recipe_1 = StagingRecipe(
        game_id=game_id,
        mod_uid=mod_uid,
        variant_key=StagingRecipe.make_variant_key(title, file_1),
        profile_id="prof_custom",
        recipe_type=RecipeType.FILE_FILTER,
        root_subfolder="Slim",
        source_archive_name=file_1,
    )
    temp_db.save_staging_recipe(prof_recipe_1)

    # Under prof_custom: File 1 has "Slim", File 2 still falls back to global "Atelier"
    prof_res_1 = temp_db.resolve_staging_recipe(
        game_id, mod_uid, profile_id="prof_custom", title=title, file_name=file_1
    )
    prof_res_2 = temp_db.resolve_staging_recipe(
        game_id, mod_uid, profile_id="prof_custom", title=title, file_name=file_2
    )
    assert prof_res_1 is not None
    assert prof_res_1.root_subfolder == "Slim"
    assert prof_res_2 is not None
    assert prof_res_2.folder_mappings == {"Atelier": "r6/scripts"}

    # 5. Delete all recipes for mod 13878 cleans up all file variants
    deleted_count = temp_db.delete_all_mod_staging_recipes(game_id, mod_uid)
    assert deleted_count >= 3
    assert temp_db.resolve_staging_recipe(game_id, mod_uid, title=title, file_name=file_1) is None
    assert temp_db.resolve_staging_recipe(game_id, mod_uid, title=title, file_name=file_2) is None


def test_multi_file_archive_compatibility_guard_on_generic_recipe(
    temp_db: DatabaseManager,
) -> None:
    """
    Verify that a legacy generic recipe stored under bare mod_uid is only inherited
    by compatible files (e.g. version upgrades) and rejected for different archive stems.
    """
    game_id = "test_game"
    mod_uid = "066b911b-e9fc-5b43-8be7-ee47d1ed1cf6"
    title = "Test Garment"

    # Generic recipe saved under bare numeric mod_uid with source_archive_name
    legacy_recipe = StagingRecipe(
        game_id=game_id,
        mod_uid=mod_uid,
        profile_id="",
        recipe_type=RecipeType.FILE_FILTER,
        root_subfolder="Booty",
        source_archive_name="Test_Garment_Main-13878-1-0.zip",
    )
    temp_db.save_staging_recipe(legacy_recipe)

    # Upgraded version of File 1: compatible stem matches -> inherits recipe cleanly
    upgraded_file_1 = "Test_Garment_Main-13878-1-1.zip"
    res_upgraded = temp_db.resolve_staging_recipe(
        game_id, mod_uid, title=title, file_name=upgraded_file_1
    )
    assert res_upgraded is not None
    assert res_upgraded.root_subfolder == "Booty"

    # Completely different file of same mod: incompatible stem -> rejected, does not leak
    different_file_2 = "Test_Garment_Atelier_Store-13878-1-0.zip"
    res_different = temp_db.resolve_staging_recipe(
        game_id, mod_uid, title=title, file_name=different_file_2
    )
    assert res_different is None


def test_count_local_files_for_mod(temp_db: DatabaseManager) -> None:
    """Verify count_local_files_for_mod accurately counts distinct files for a mod."""
    game_id = "test_game"
    mod_uid = "066b911b-e9fc-5b43-8be7-ee47d1ed1cf6"

    assert temp_db.count_local_files_for_mod(game_id, mod_uid) == 0

    seed_identity(temp_db, mod_uid, game_id)
    temp_db.save_local_file(game_id, mod_uid, "file_a.zip")
    assert temp_db.count_local_files_for_mod(game_id, mod_uid) == 1

    seed_identity(temp_db, mod_uid, game_id)
    temp_db.save_local_file(game_id, mod_uid, "file_b.zip")
    assert temp_db.count_local_files_for_mod(game_id, mod_uid) == 2

    # Different mod_uid does not affect count
    seed_identity(temp_db, "64105585-9031-5a15-bc1e-d5ef55cf62b8", game_id)
    temp_db.save_local_file(game_id, "64105585-9031-5a15-bc1e-d5ef55cf62b8", "file_c.zip")
    assert temp_db.count_local_files_for_mod(game_id, mod_uid) == 2


def test_multi_file_recipe_resilience_across_updates(temp_db: DatabaseManager) -> None:
    """
    Verify that when File 1 of a multi-file mod is updated (new archive filename
    with updated version), the file-specific recipe is preserved and inherited
    via archive stem resolution without tangling with File 2.
    """
    game_id = "test_game"
    mod_uid = "066b911b-e9fc-5b43-8be7-ee47d1ed1cf6"
    title = "Test Garment"
    file_1_v1 = "Test_Garment_Main-13878-1-0.zip"
    file_2_v1 = "Test_Garment_Atelier_Store-13878-1-0.zip"

    # Save isolated recipes for both files
    recipe_1 = StagingRecipe(
        game_id=game_id,
        mod_uid=mod_uid,
        variant_key=StagingRecipe.make_variant_key(title, file_1_v1),
        profile_id="",
        recipe_type=RecipeType.FILE_FILTER,
        root_subfolder="Booty",
        source_archive_name=file_1_v1,
    )
    recipe_2 = StagingRecipe(
        game_id=game_id,
        mod_uid=mod_uid,
        variant_key=StagingRecipe.make_variant_key(title, file_2_v1),
        profile_id="",
        recipe_type=RecipeType.FOLDER_MAP,
        folder_mappings={"Atelier": "r6/scripts"},
        source_archive_name=file_2_v1,
    )
    temp_db.save_staging_recipe(recipe_1)
    temp_db.save_staging_recipe(recipe_2)

    # Now File 1 receives an update to v1.1
    file_1_v2 = "Test_Garment_Main-13878-1-1.zip"

    # Resolving recipe for File 1 v1.1 inherits File 1's v1.0 recipe!
    res_1_v2 = temp_db.resolve_staging_recipe(game_id, mod_uid, title=title, file_name=file_1_v2)
    assert res_1_v2 is not None
    assert res_1_v2.root_subfolder == "Booty"

    # Resolving recipe for File 2 still resolves File 2's recipe, completely untangled
    res_2 = temp_db.resolve_staging_recipe(game_id, mod_uid, title=title, file_name=file_2_v1)
    assert res_2 is not None
    assert res_2.folder_mappings == {"Atelier": "r6/scripts"}


def test_reextract_stages_unmanaged_backup_as_staging_sibling(
    temp_db: DatabaseManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unmanaged-file backups during re-extraction live next to staging_dir, not in /tmp."""
    import tempfile
    import zipfile

    service = StagingRecipeService(temp_db)
    staging_parent = tmp_path / "staging_root"
    staging_parent.mkdir()
    staging_dir = staging_parent / "SampleMod_066b911b-e9fc-5b43-8be7-ee47d1ed1cf6"
    staging_dir.mkdir()

    archive_path = tmp_path / "sample.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("data/mod.bin", b"pristine payload")

    (staging_dir / "data").mkdir()
    (staging_dir / "data" / "mod.bin").write_bytes(b"pristine payload")
    (staging_dir / "user_custom.ini").write_text("custom=true\n", encoding="utf-8")
    (staging_dir / ".dmm_staged").write_text(archive_path.name, encoding="utf-8")

    orig_mkdtemp = tempfile.mkdtemp
    observed_dirs: list[Path] = []

    def spy_mkdtemp(*args, **kwargs):
        if (parent := kwargs.get("dir")) is not None:
            observed_dirs.append(Path(parent))
        return orig_mkdtemp(*args, **kwargs)

    monkeypatch.setattr(tempfile, "mkdtemp", spy_mkdtemp)

    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="066b911b-e9fc-5b43-8be7-ee47d1ed1cf6",
        source_archive_name=archive_path.name,
    )
    remaining = service.reextract_and_apply_recipe(staging_dir, archive_path, recipe=recipe)

    assert observed_dirs == [staging_parent]
    assert (staging_dir / "user_custom.ini").read_text(encoding="utf-8") == "custom=true\n"
    assert (staging_dir / "data" / "mod.bin").read_bytes() == b"pristine payload"
    assert any(p.name == "user_custom.ini" for p in remaining)
    assert not list(staging_parent.glob("*.unmanaged_bak.*"))


def test_apply_recipe_single_pass_elevation_rejects_escaping_symlink_and_rolls_back(
    temp_db: DatabaseManager, tmp_path: Path
) -> None:
    """Single-pass root elevation rejects escaping symlinks and restores staging_dir intact."""
    service = StagingRecipeService(temp_db)
    staging_dir = tmp_path / "staging_elev"
    (staging_dir / "VariantA" / "mods").mkdir(parents=True)
    (staging_dir / "VariantA" / "mods" / "good.bin").write_bytes(b"good")
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"secret")
    (staging_dir / "VariantA" / "mods" / "escape.bin").symlink_to(outside)
    (staging_dir / "keep_before.bin").write_bytes(b"prior")

    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="066b911b-e9fc-5b43-8be7-ee47d1ed1cf6",
        root_subfolder="VariantA",
    )

    with pytest.raises(ValueError, match="outside root"):
        service.apply_recipe_to_staging(staging_dir, recipe)

    assert (staging_dir / "keep_before.bin").read_bytes() == b"prior"
    assert (staging_dir / "VariantA" / "mods" / "good.bin").read_bytes() == b"good"
    assert outside.read_bytes() == b"secret"
    assert not list(tmp_path.glob("*.apply_bak.*"))


def test_apply_recipe_elevation_preserves_root_markers_and_rolls_back_on_interrupt_and_eacces(
    temp_db: DatabaseManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Single-pass elevation preserves root markers without clobbering backup_staging, and
    rolls back cleanly on KeyboardInterrupt and EACCES without masking the original error.
    """
    from dunamodmanager.core.services import staging_recipe_service as srs_mod

    service = StagingRecipeService(temp_db)
    staging_dir = tmp_path / "staging_markers"
    (staging_dir / "VariantA" / "mods").mkdir(parents=True)
    (staging_dir / "VariantA" / "mods" / "payload.bin").write_bytes(b"payload")
    (staging_dir / "VariantA" / ".dmm_staged").write_text("nested_archive.zip", encoding="utf-8")
    (staging_dir / ".dmm_staged").write_text("root_archive.zip", encoding="utf-8")

    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="066b911b-e9fc-5b43-8be7-ee47d1ed1cf6",
        root_subfolder="VariantA",
    )

    # 1. KeyboardInterrupt after elevation begins must roll back cleanly without clobbering markers
    orig_copy2 = srs_mod.shutil.copy2

    def interrupt_on_marker(src: Path, dst: Path):
        if Path(src).name == ".dmm_staged":
            raise KeyboardInterrupt("user cancelled")
        return orig_copy2(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(srs_mod.shutil, "copy2", interrupt_on_marker)
        with pytest.raises(KeyboardInterrupt, match="user cancelled"):
            service.apply_recipe_to_staging(staging_dir, recipe)

    assert (staging_dir / ".dmm_staged").read_text(encoding="utf-8") == "root_archive.zip"
    assert (staging_dir / "VariantA" / ".dmm_staged").read_text(
        encoding="utf-8"
    ) == "nested_archive.zip"
    assert not list(tmp_path.glob("*.apply_bak.*"))

    # 2. If safe_rmtree fails to delete staging_dir under EACCES during rollback, moving
    # staging_dir aside still restores backup_staging and preserves the original error.
    def fail_later(staging: Path, mappings: dict[str, str]) -> None:
        raise RuntimeError("mapping failed")

    def noop_rmtree(path: Path, ignore_errors: bool = False) -> None:
        return None

    recipe_with_map = StagingRecipe(
        game_id="test_game",
        mod_uid="066b911b-e9fc-5b43-8be7-ee47d1ed1cf6",
        root_subfolder="VariantA",
        folder_mappings={"mods": "out"},
    )
    with monkeypatch.context() as mp:
        mp.setattr(service, "_apply_folder_mappings", fail_later)
        mp.setattr(srs_mod, "safe_rmtree", noop_rmtree)
        with pytest.raises(RuntimeError, match="mapping failed"):
            service.apply_recipe_to_staging(staging_dir, recipe_with_map)

    assert (staging_dir / ".dmm_staged").read_text(encoding="utf-8") == "root_archive.zip"
    assert (staging_dir / "VariantA" / "mods" / "payload.bin").read_bytes() == b"payload"

    # 3. Happy path preserves root .dmm_staged cleanly
    remaining = service.apply_recipe_to_staging(staging_dir, recipe)
    assert [p.relative_to(staging_dir).as_posix() for p in remaining] == ["mods/payload.bin"]
    assert (staging_dir / ".dmm_staged").read_text(encoding="utf-8") == "root_archive.zip"


def test_metadata_namespace_excluded_across_unmanaged_scan_exclusions_and_planning(
    temp_db: DatabaseManager, tmp_path: Path
) -> None:
    """Nested and transient manager metadata paths are ignored by scans, exclusions, and plans."""
    from dunamodmanager.core.services.recipe_plan import (
        build_transformation_plan,
        validate_folder_mappings,
    )

    service = StagingRecipeService(temp_db)
    staging_dir = tmp_path / "staging_metadata"
    (staging_dir / "mods").mkdir(parents=True)
    (staging_dir / "mods" / "payload.json").write_text('{"k": 1}', encoding="utf-8")
    (staging_dir / "mods" / "user_edit.ini").write_text("edited=1\n", encoding="utf-8")
    (staging_dir / "mods" / ".dmm_nested_marker.json").write_text("{}", encoding="utf-8")
    (staging_dir / ".dmm_fomod" / "sub").mkdir(parents=True)
    (staging_dir / ".dmm_fomod" / "sub" / "ModuleConfig.xml").write_text("<cfg/>", encoding="utf-8")
    (staging_dir / ".dmm_tmp_stage.json").write_text("{}", encoding="utf-8")
    (staging_dir / ".dmm_relink_txn_abc.json").write_text("{}", encoding="utf-8")
    (staging_dir / ".dmm_relink_recovery_abc.json").write_text("{}", encoding="utf-8")

    # 1. scan_unmanaged_files ignores nested .dmm_* files, .dmm_tmp_*, and relink journals
    archive_path = tmp_path / "mod.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("mods/payload.json", '{"k": 1}')

    unmanaged = service.scan_unmanaged_files(
        staging_dir, ["mods/payload.json"], archive_path=archive_path
    )
    unmanaged_rels = {p.relative_to(staging_dir).as_posix() for p in unmanaged}
    assert unmanaged_rels == {"mods/user_edit.ini"}

    # 2. _apply_exclusion_patterns never removes nested or unlisted .dmm_* metadata files
    service._apply_exclusion_patterns(staging_dir, ["*.json", "*.xml"])
    assert not (staging_dir / "mods" / "payload.json").exists()
    assert (staging_dir / "mods" / ".dmm_nested_marker.json").exists()
    assert (staging_dir / ".dmm_fomod" / "sub" / "ModuleConfig.xml").exists()
    assert (staging_dir / ".dmm_tmp_stage.json").exists()
    assert (staging_dir / ".dmm_relink_txn_abc.json").exists()
    assert (staging_dir / ".dmm_relink_recovery_abc.json").exists()

    # 3. validate_folder_mappings and build_transformation_plan skip relink journals & nested meta
    staged_list = [
        "src/data.bin",
        "src/.dmm_relink_txn_123.json",
        "dst/.dmm_relink_txn_123.json",
        ".dmm_relink_recovery_999.json",
        ".dmm_fomod/info.xml",
        ".DMM_manifest.json",
        "src/.Dmm_fomod/ModuleConfig.xml",
        "src/.dmm_fomod/nested/info.xml",
        "src/.dmm_tmp_partial/temp.bin",
    ]
    # Would raise FolderMappingCollisionError if metadata paths were not skipped
    validate_folder_mappings({"src": "dst"}, staged_files=staged_list, strict=True)

    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="066b911b-e9fc-5b43-8be7-ee47d1ed1cf6",
        folder_mappings={"src": "dst"},
    )
    plan = build_transformation_plan(staged_list, recipe)
    assert plan.resulting_files == ["dst/data.bin"]


def test_headless_recipe_editor_scan_and_preview_simulation(tmp_path: Path) -> None:
    """Recipe inspection and preview simulation run headlessly in core without GTK."""
    from unittest.mock import MagicMock

    staging_dir = tmp_path / "staged_mod"
    (staging_dir / "Colors" / "Blue" / "mods").mkdir(parents=True)
    (staging_dir / "Colors" / "Blue" / "mods" / "blue.pak").write_text("blue", encoding="utf-8")
    (staging_dir / "Colors" / "Red" / "mods").mkdir(parents=True)
    (staging_dir / "Colors" / "Red" / "mods" / "red.pak").write_text("red", encoding="utf-8")

    manager = MagicMock()
    manager.get_active_profile.return_value = {"profile_id": "prof1", "name": "Main"}
    manager.resolve_staging_recipe.return_value = None
    manager.get_suggested_deployment_targets.return_value = ["mods"]
    manager.get_subfolder_preferred_targets.return_value = set()
    manager.config.get_game_download_dir.return_value = tmp_path / "downloads"
    manager.detect_variant_folders.return_value = []

    scan = StagingRecipeService.inspect_mod_for_recipe_editor(
        manager,
        "test_game",
        "test_game",
        "066b911b-e9fc-5b43-8be7-ee47d1ed1cf6",
        "Color Mod",
        "color.zip",
        staging_dir,
        default_profile_name="Default",
    )
    assert scan.active_profile_id == "prof1"
    assert scan.active_profile_name == "Main"
    assert scan.discovered_categories == {"Colors": ["Blue", "Red"]}
    assert scan.clean_unselected is True

    sim = StagingRecipeService.simulate_recipe_preview(
        game_name="test_game",
        game_domain="test_game",
        raw_mod_uid="066b911b-e9fc-5b43-8be7-ee47d1ed1cf6",
        all_staged_files=scan.all_staged_files,
        discovered_categories=scan.discovered_categories,
        category_selections={"Colors": "Blue"},
        category_targets={"Colors": ""},
        folder_mappings={},
        clean_unselected=True,
        all_top_level_subdirs=scan.all_top_level_subdirs,
        selected_root_variant="",
        existing_recipe=None,
        fomod_installs=None,
    )
    assert sim.validation_error is None
    assert sim.is_deployable is True
    assert [dest for _name, dest, _dep in sim.simulated_files] == ["mods/blue.pak"]
    assert "Colors/Red/mods/red.pak" in sim.dropped_files

    invalid_sim = StagingRecipeService.simulate_recipe_preview(
        game_name="test_game",
        game_domain="test_game",
        raw_mod_uid="066b911b-e9fc-5b43-8be7-ee47d1ed1cf6",
        all_staged_files=["src/mod.bin"],
        discovered_categories={},
        category_selections={},
        category_targets={},
        folder_mappings={"src": "src/nested"},
        clean_unselected=False,
        all_top_level_subdirs=(),
        selected_root_variant="",
        existing_recipe=None,
        fomod_installs=None,
    )
    assert invalid_sim.validation_error is not None
    assert invalid_sim.simulated_files == []
    assert invalid_sim.is_deployable is False


def test_apply_fomod_installation_transaction_swaps_and_rolls_back_on_enable_failure(
    tmp_path: Path,
) -> None:
    """FOMOD rerun transaction swaps temp staging atomically and restores prior staging on error."""
    from unittest.mock import MagicMock

    from dunamodmanager.core.fomod import FOMODFileInstall
    from dunamodmanager.core.services.mod_service import ModService

    staging_dir = tmp_path / "staging" / "fomod_mod"
    staging_dir.mkdir(parents=True)
    (staging_dir / "old_payload.txt").write_text("old", encoding="utf-8")

    temp_staging = tmp_path / "staging" / ".tmp_fomod_rerun"
    temp_staging.mkdir(parents=True)
    (temp_staging / "new_src.txt").write_text("new", encoding="utf-8")

    installs = [
        FOMODFileInstall(source="new_src.txt", destination="mods/new_payload.txt", is_folder=False)
    ]

    # Failure during enable_mod must roll back staging_dir to its original contents.
    failing_mgr = MagicMock()
    failing_mgr.db = None
    failing_mgr.mod_service = None
    failing_mgr.enable_mod.side_effect = RuntimeError("deploy boom")

    with pytest.raises(RuntimeError, match="deploy boom"):
        ModService.apply_fomod_installation_transaction(
            failing_mgr,
            "test_game",
            "066b911b-e9fc-5b43-8be7-ee47d1ed1cf6",
            "FOMOD Mod",
            "fomod.zip",
            staging_dir,
            installs,
            temp_staging=temp_staging,
            fomod_selections={"Step": ["Option"]},
            fomod_flags={"flag": "1"},
        )

    assert (staging_dir / "old_payload.txt").read_text(encoding="utf-8") == "old"
    assert not (staging_dir / "mods" / "new_payload.txt").exists()
    failing_mgr.save_staging_recipe.assert_not_called()

    # Successful rerun swaps temp_staging into staging_dir and persists the recipe.
    temp_staging_ok = tmp_path / "staging" / ".tmp_fomod_rerun_ok"
    temp_staging_ok.mkdir(parents=True)
    (temp_staging_ok / "new_src.txt").write_text("new", encoding="utf-8")

    ok_mgr = MagicMock()
    ok_mgr.db = None
    ok_mgr.mod_service = None
    ok_mgr.enable_mod.return_value = ["replaced_mod"]

    replaced = ModService.apply_fomod_installation_transaction(
        ok_mgr,
        "test_game",
        "066b911b-e9fc-5b43-8be7-ee47d1ed1cf6",
        "FOMOD Mod",
        "fomod.zip",
        staging_dir,
        installs,
        temp_staging=temp_staging_ok,
        fomod_selections={"Step": ["Option"]},
        fomod_flags={"flag": "1"},
    )
    assert replaced == ["replaced_mod"]
    assert (staging_dir / "mods" / "new_payload.txt").read_text(encoding="utf-8") == "new"
    assert not (staging_dir / "old_payload.txt").exists()
    ok_mgr.save_staging_recipe.assert_called_once()
    saved = ok_mgr.save_staging_recipe.call_args.args[0]
    assert saved.fomod_selections == {"Step": ["Option"]}
    assert saved.fomod_flags == {"flag": "1"}
