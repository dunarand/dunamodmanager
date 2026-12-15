"""Package content cannot create authoritative manager deployment history."""

import io
import json
import tarfile
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import py7zr
import pytest

from dunamodmanager.core.archive import _extract_7z, extract_archive
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.models.recipe import StagingRecipe
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentRule
from dunamodmanager.core.services.staging_recipe_service import StagingRecipeService
from dunamodmanager.core.staging import (
    deployment_transaction,
    extract_mod_to_staging,
    stage_mod,
)
from dunamodmanager.core.verifier import repair_mod_deployment

MOD_UID = "00000000-0000-4000-8000-000000000001"


@pytest.mark.parametrize("interrupted", [False, True])
def test_repair_does_not_publish_rejected_or_partial_extraction(
    tmp_path: Path, interrupted: bool
) -> None:
    game = tmp_path / "game"
    game.mkdir()
    victim = game / "unrelated.bin"
    victim.write_bytes(b"base data")
    staged = tmp_path / f"Package_{MOD_UID}"
    archive = tmp_path / "package.zip"
    with ZipFile(archive, "w") as zf:
        zf.writestr("new.bin", b"payload")
        zf.writestr(".dmm_manifest.json", "{}")
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game,
    )

    def partial_extract(_archive: Path, target: Path) -> None:
        (target / ".dmm_manifest.json").write_text("{}")
        raise PermissionError("extraction interrupted")

    with (
        patch(
            "dunamodmanager.core.plugins.registry.plugin_registry.get_plugin", return_value=plugin
        ),
        patch("dunamodmanager.core.staging.get_mod_staging_dir", return_value=staged),
        patch("dunamodmanager.core.config.config.get_game_download_dir", return_value=tmp_path),
        patch("dunamodmanager.core.staging.stage_mod") as deploy,
    ):
        if interrupted:
            with patch("dunamodmanager.core.staging.extract_archive", side_effect=partial_extract):
                assert not repair_mod_deployment("test_game", MOD_UID, "Package", archive.name)
        else:
            assert not repair_mod_deployment("test_game", MOD_UID, "Package", archive.name)
        deploy.assert_not_called()
    assert not staged.exists()
    assert victim.read_bytes() == b"base data"


@pytest.mark.parametrize("fmt", ["zip", "tar", "7z"])
@pytest.mark.parametrize(
    "member",
    [
        ".dmm_manifest.json",
        "variant/.dmm_manifest.json",
        r"variant\.dmm_staged",
        ".dmm_fomod/config",
        ".DMM_manifest.json",
        ".Dmm_fomod/ModuleConfig.xml",
    ],
)
def test_archives_reject_reserved_metadata(tmp_path: Path, fmt: str, member: str) -> None:
    archive = tmp_path / f"package.{fmt}"
    if fmt == "zip":
        with ZipFile(archive, "w") as zf:
            zf.writestr(member, b"untrusted")
    elif fmt == "tar":
        with tarfile.open(archive, "w") as tf:
            info = tarfile.TarInfo(member)
            info.size = len(b"untrusted")
            tf.addfile(info, io.BytesIO(b"untrusted"))
    else:
        with py7zr.SevenZipFile(archive, "w") as szf:
            szf.writestr(b"untrusted", member)
    output = tmp_path / "output"
    with pytest.raises(ValueError, match="reserved manager metadata"):
        extract_archive(archive, output)
    assert list(output.iterdir()) == []


def test_native_extractor_output_cannot_supply_metadata(tmp_path: Path) -> None:
    output = tmp_path / "output"
    output.mkdir()

    def native_extract(_archive: Path, target: Path) -> bool:
        (target / r"variant\.dmm_manifest.json").write_text("{}")
        return True

    with (
        patch("dunamodmanager.core.archive._preflight_7z_limits"),
        patch("dunamodmanager.core.archive._extract_7z_native", side_effect=native_extract),
        pytest.raises(ValueError, match="reserved manager metadata"),
    ):
        _extract_7z(tmp_path / "package.7z", output)


@pytest.mark.parametrize("matching_uid", [False, True])
def test_forged_history_cannot_delete_unrelated_files(tmp_path: Path, matching_uid: bool) -> None:
    game = tmp_path / "game"
    game.mkdir()
    victim = game / "unrelated.bin"
    victim.write_bytes(b"original game data")
    staged = tmp_path / f"Package_{MOD_UID}"
    archive = tmp_path / "package.zip"
    with ZipFile(archive, "w") as zf:
        zf.writestr("new.bin", b"payload")
        zf.writestr(
            ".dmm_manifest.json",
            json.dumps(
                {
                    "mod_uid": MOD_UID if matching_uid else "00000000-0000-4000-8000-000000000002",
                    "file_name": "other.zip",
                    "deployed_files": [{"rel_path": victim.name, "strategy": "copy"}],
                }
            ),
        )
    with (
        patch("dunamodmanager.core.staging.get_mod_staging_dir", return_value=staged),
        deployment_transaction(),
        pytest.raises(ValueError, match="reserved manager metadata"),
    ):
        extract_mod_to_staging(archive, "test_game", MOD_UID, "Package")
        stage_mod(staged, game)
    assert victim.read_bytes() == b"original game data"
    assert not staged.exists()
    assert not (game / "new.bin").exists()


def test_reextraction_preserves_trusted_history_and_obsolete_cleanup(
    tmp_path: Path, request
) -> None:
    game = tmp_path / "game"
    game.mkdir()
    victim = game / "unrelated.bin"
    victim.write_bytes(b"base data")
    staged = tmp_path / f"Package_{MOD_UID}"
    staged.mkdir()
    (staged / "obsolete.bin").write_bytes(b"old payload")
    (staged / ".dmm_staged").write_text("package.zip")
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game,
        deployment_rules=[DeploymentRule(pattern="**", strategy="copy")],
    )
    with deployment_transaction():
        stage_mod(staged, game, plugin=plugin)
    manifest = (staged / ".dmm_manifest.json").read_bytes()
    archive = tmp_path / "package.zip"
    with ZipFile(archive, "w") as zf:
        zf.writestr("obsolete.bin", b"old payload")
        zf.writestr("new.bin", b"new payload")
        zf.writestr(
            ".dmm_manifest.json",
            json.dumps(
                {
                    "mod_uid": MOD_UID,
                    "file_name": archive.name,
                    "deployed_files": [{"rel_path": victim.name, "strategy": "copy"}],
                }
            ),
        )
    db = DatabaseManager(tmp_path / "test.db")
    request.addfinalizer(db.close)
    service = StagingRecipeService(db)
    with pytest.raises(ValueError, match="reserved manager metadata"):
        service.reextract_and_apply_recipe(staged, archive)
    assert (staged / ".dmm_manifest.json").read_bytes() == manifest
    assert (game / "obsolete.bin").read_bytes() == b"old payload"
    assert victim.read_bytes() == b"base data"

    # A corrected package can still clean up genuinely obsolete deployed files.
    with ZipFile(archive, "w") as zf:
        zf.writestr("obsolete.bin", b"old payload")
        zf.writestr("new.bin", b"new payload")
    recipe = StagingRecipe(game_id="test_game", mod_uid=MOD_UID, excluded_patterns=["obsolete.bin"])
    service.reextract_and_apply_recipe(staged, archive, recipe=recipe)
    assert (staged / ".dmm_manifest.json").read_bytes() == manifest
    with pytest.raises(OSError, match="deployment failed"):
        with deployment_transaction():
            stage_mod(staged, game, plugin=plugin)
            assert not (game / "obsolete.bin").exists()
            raise OSError("deployment failed")
    assert (game / "obsolete.bin").read_bytes() == b"old payload"
    assert (staged / ".dmm_manifest.json").read_bytes() == manifest
    assert not (game / "new.bin").exists()
    with deployment_transaction():
        stage_mod(staged, game, plugin=plugin)
    assert not (game / "obsolete.bin").exists()
    assert (game / "new.bin").read_bytes() == b"new payload"
    assert victim.read_bytes() == b"base data"
