"""Unit tests for staging recipe custom folder mappings and component resolution."""

from __future__ import annotations

import zipfile
from pathlib import Path
from unittest.mock import MagicMock

from dunamodmanager.core.config import config
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.models.recipe import RecipeType, StagingRecipe
from dunamodmanager.core.services.staging_recipe_service import StagingRecipeService
from dunamodmanager.core.staging import get_mod_staging_dir


def test_staging_recipe_folder_mappings_serialization() -> None:
    """Verify StagingRecipe serializes and deserializes folder_mappings correctly."""
    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="1a893e27-537f-514d-8322-b3f94e416927",
        profile_id="prof_abc",
        recipe_type=RecipeType.FOLDER_MAP,
        folder_mappings={"Addon": "archive/pc/mod", "Config": "r6/scripts"},
        excluded_patterns=["*.txt"],
    )

    data = recipe.to_dict()
    assert data["recipe_type"] == "folder_map"
    assert data["folder_mappings"] == {"Addon": "archive/pc/mod", "Config": "r6/scripts"}

    # Roundtrip via JSON
    json_str = recipe.to_json()
    reconstructed = StagingRecipe.from_json(json_str)
    assert reconstructed.recipe_type == RecipeType.FOLDER_MAP
    assert reconstructed.folder_mappings == {"Addon": "archive/pc/mod", "Config": "r6/scripts"}
    assert reconstructed.excluded_patterns == ["*.txt"]
    assert reconstructed.profile_id == "prof_abc"


def test_apply_folder_mappings_to_staging_directory(tmp_path: Path) -> None:
    """Verify StagingRecipeService moves and merges folders and files according to mappings."""
    mock_db = MagicMock()
    mock_db.identities.get.return_value.game_domain = "test_game"
    connection = mock_db.get_connection.return_value.__enter__.return_value
    connection.execute.return_value.fetchall.return_value = []
    service = StagingRecipeService(db=mock_db)

    staging_dir = tmp_path / "staging_mod"
    staging_dir.mkdir(parents=True)

    # Setup non-standard layout
    addon_dir = staging_dir / "CustomAddon" / "textures"
    addon_dir.mkdir(parents=True)
    (addon_dir / "skin.dds").write_text("texture data")

    loose_dir = staging_dir / "LooseFiles"
    loose_dir.mkdir(parents=True)
    (loose_dir / "mod.archive").write_text("archive payload")

    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="33f71111-8876-55e2-895c-521dce7eb1b6",
        recipe_type=RecipeType.FOLDER_MAP,
        folder_mappings={
            "CustomAddon": "archive/pc/mod/addon",
            "LooseFiles/mod.archive": "archive/pc/mod/mod.archive",
        },
    )

    remaining = service.apply_recipe_to_staging(staging_dir, recipe)

    # Verify destination files exist
    target_tex = staging_dir / "archive" / "pc" / "mod" / "addon" / "textures" / "skin.dds"
    target_arc = staging_dir / "archive" / "pc" / "mod" / "mod.archive"
    assert target_tex.exists()
    assert target_tex.read_text() == "texture data"
    assert target_arc.exists()
    assert target_arc.read_text() == "archive payload"

    # Verify original non-standard folder was safely cleaned up
    assert not (staging_dir / "CustomAddon").exists()
    assert len(remaining) == 2


def test_apply_folder_mappings_traversal_protection(tmp_path: Path) -> None:
    """Verify StagingRecipeService defends against path traversal in source and target."""
    mock_db = MagicMock()
    mock_db.identities.get.return_value.game_domain = "test_game"
    connection = mock_db.get_connection.return_value.__enter__.return_value
    connection.execute.return_value.fetchall.return_value = []
    service = StagingRecipeService(db=mock_db)

    staging_dir = tmp_path / "staging_mod"
    staging_dir.mkdir(parents=True)
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir(parents=True)
    (outside_dir / "secret.txt").write_text("secret")

    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="33f71111-8876-55e2-895c-521dce7eb1b6",
        recipe_type=RecipeType.FOLDER_MAP,
        folder_mappings={
            "../../outside_dir": "archive/pc/mod",
            "sub": "../../escaped",
        },
    )

    # Should not raise exception and should not execute traversal moves
    service.apply_recipe_to_staging(staging_dir, recipe)
    assert not (staging_dir / "archive" / "pc" / "mod" / "secret.txt").exists()


def test_stage_mod_auto_applies_folder_map_recipe(isolated_db, test_plugin, register_test_mod):
    domain = test_plugin.domain_name
    mod_uid = register_test_mod(isolated_db, game=domain)
    title, filename = "Mapped Mod", "mapped_mod.zip"
    with zipfile.ZipFile(config.get_game_download_dir(domain) / filename, "w") as archive:
        archive.writestr("Custom/payload.bin", "mapped content")
    isolated_db.save_local_file(domain, mod_uid, filename, ModStatus.DOWNLOADED)

    with ModManager(db=isolated_db) as manager:
        manager.save_staging_recipe(
            StagingRecipe(
                game_id=domain,
                mod_uid=mod_uid,
                recipe_type=RecipeType.FOLDER_MAP,
                folder_mappings={"Custom": "mods"},
            )
        )
        manager.stage_mod(domain, mod_uid, title, filename)

    staged = get_mod_staging_dir(domain, mod_uid, title, file_name=filename)
    assert (staged / "mods/payload.bin").read_text() == "mapped content"
    assert not (staged / "Custom").exists()
    assert isolated_db.get_local_file_status(domain, filename) == ModStatus.DISABLED
