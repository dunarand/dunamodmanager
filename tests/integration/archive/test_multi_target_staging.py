"""Integration tests for G2 multi-target staging deployment and rollback."""

from pathlib import Path
from unittest.mock import patch

import pytest

from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import (
    DeploymentManifest,
    DeploymentRule,
    DeployOrderConfig,
    TargetRootConfig,
)
from dunamodmanager.core.services.deploy_order_service import DeployOrderService
from dunamodmanager.core.staging import disable_mod, stage_mod


def _create_multi_target_plugin(game_dir: Path, docs_dir: Path) -> BaseGamePlugin:
    return BaseGamePlugin(
        game_id="test_game",
        domain_name="test_domain",
        display_name="Test Game",
        deployment_root=game_dir,
        target_roots={
            "game_root": TargetRootConfig(
                id="game_root",
                label="Game Directory",
                default=True,
            ),
            "documents_mods": TargetRootConfig(
                id="documents_mods",
                label="User Documents",
                path=str(docs_dir),
            ),
        },
        deployment_rules=[
            DeploymentRule(
                pattern="packages/*.pak",
                strategy="copy",
                target_root="documents_mods",
            ),
            DeploymentRule(
                pattern="bin/**",
                strategy="symlink",
                target_root="game_root",
            ),
            DeploymentRule(
                pattern="**",
                strategy="copy",
                target_root="game_root",
            ),
        ],
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            target_patterns=["packages/*.pak"],
        ),
    )


def test_deploy_and_undeploy_multi_target(tmp_path: Path) -> None:
    game_dir = tmp_path / "game_dir"
    game_dir.mkdir()
    docs_dir = tmp_path / "documents_dir"
    docs_dir.mkdir()

    mod_dir = tmp_path / "staged_mod_1_00000000-0000-4000-8000-000000000001"
    mod_dir.mkdir()
    (mod_dir / "bin").mkdir()
    (mod_dir / "bin" / "mod.dll").write_text("binary content", encoding="utf-8")
    (mod_dir / "packages").mkdir()
    (mod_dir / "packages" / "mod.pak").write_text("pak content", encoding="utf-8")

    plugin = _create_multi_target_plugin(game_dir, docs_dir)

    # 1. Deploy
    deployed_paths = stage_mod(
        mod_dir=mod_dir,
        deployment_root=game_dir,
        plugin=plugin,
    )

    assert len(deployed_paths) == 2

    # Check game_root received bin/mod.dll
    deployed_dll = game_dir / "bin" / "mod.dll"
    assert deployed_dll.exists()
    assert deployed_dll.is_symlink()

    # Check documents_dir received packages/mod.pak
    deployed_pak = docs_dir / "packages" / "mod.pak"
    assert deployed_pak.exists()
    assert deployed_pak.is_file()

    # Check manifest
    manifest = DeploymentManifest.load(mod_dir / ".dmm_manifest.json")
    assert manifest is not None
    assert len(manifest.deployed_files) == 2

    dll_rec = next(r for r in manifest.deployed_files if r.rel_path == "bin/mod.dll")
    assert dll_rec.target_root == "game_root"

    pak_rec = next(r for r in manifest.deployed_files if r.rel_path == "packages/mod.pak")
    assert pak_rec.target_root == "documents_mods"

    # 2. Undeploy
    disable_mod(
        mod_dir=mod_dir,
        deployment_root=game_dir,
        plugin=plugin,
        game_id="test_domain",
    )

    assert not deployed_dll.exists()
    assert not deployed_pak.exists()
    # Verify empty parent folders were cleaned up
    assert not (game_dir / "bin").exists()
    assert not (docs_dir / "packages").exists()


def test_deploy_multi_target_rollback_on_failure(tmp_path: Path) -> None:
    game_dir = tmp_path / "game_dir"
    game_dir.mkdir()
    (game_dir / "bin").mkdir()
    preexisting_dll = game_dir / "bin" / "mod.dll"
    preexisting_dll.write_text("original preexisting dll", encoding="utf-8")
    docs_dir = tmp_path / "documents_dir"
    docs_dir.mkdir()

    mod_dir = tmp_path / "staged_mod_fail_00000000-0000-4000-8000-000000000001"
    mod_dir.mkdir()
    (mod_dir / "bin").mkdir()
    (mod_dir / "bin" / "mod.dll").write_text("dll", encoding="utf-8")
    (mod_dir / "packages").mkdir()
    (mod_dir / "packages" / "mod.pak").write_text("pak", encoding="utf-8")

    plugin = _create_multi_target_plugin(game_dir, docs_dir)
    orig_strat_getter = plugin.get_deployment_strategy

    from dunamodmanager.core.plugins.strategies import CopyStrategy

    class FailingCopyStrategy(CopyStrategy):
        def deploy(self, *args: object, **kwargs: object) -> None:
            raise OSError("Disk write error")

    def mock_get_strategy(rel_path: Path, can_hardlink: bool = True) -> object:
        if rel_path.name == "mod.pak":
            return FailingCopyStrategy()
        return orig_strat_getter(rel_path, can_hardlink=can_hardlink)

    with patch.object(plugin, "get_deployment_strategy", side_effect=mock_get_strategy):
        with pytest.raises(OSError, match="Disk write error"):
            stage_mod(
                mod_dir=mod_dir,
                deployment_root=game_dir,
                plugin=plugin,
            )

    # Assert rollback restores overwritten files and removes newly deployed files across roots
    assert preexisting_dll.read_text(encoding="utf-8") == "original preexisting dll"
    assert not (docs_dir / "packages" / "mod.pak").exists()


def test_relink_orderable_files_secondary_target(tmp_path: Path) -> None:
    game_dir = tmp_path / "game_dir"
    game_dir.mkdir()
    docs_dir = tmp_path / "documents_dir"
    docs_dir.mkdir()

    mod_dir = tmp_path / "staged_mod_relink_00000000-0000-4000-8000-000000000001"
    mod_dir.mkdir()
    (mod_dir / "packages").mkdir()
    (mod_dir / "packages" / "mod.pak").write_text("pak data", encoding="utf-8")

    plugin = _create_multi_target_plugin(game_dir, docs_dir)

    # Initial deploy with prefix
    stage_mod(
        mod_dir=mod_dir,
        deployment_root=game_dir,
        plugin=plugin,
        order_index=10,
        tier="HEAD",
    )

    initial_deployed = docs_dir / "packages" / "0010_mod.pak"
    assert initial_deployed.exists()

    # Relink with new prefix
    service = DeployOrderService(db=None)  # db is unused for relink_orderable_files
    service.relink_service.relink_orderable_files(
        staging_dir=mod_dir,
        deployment_root=game_dir,
        plugin=plugin,
        new_prefix="~9010_",
    )

    assert not initial_deployed.exists()
    relinked_path = docs_dir / "packages" / "~9010_mod.pak"
    assert relinked_path.exists()

    manifest = DeploymentManifest.load(mod_dir / ".dmm_manifest.json")
    assert manifest is not None
    assert manifest.deployed_files[0].rel_path == "packages/~9010_mod.pak"
    assert manifest.deployed_files[0].target_root == "documents_mods"


def test_unresolvable_named_target_root_refuses_deployment(tmp_path: Path) -> None:
    """When a deployment rule specifies an unconfigured target root, stage_mod raises.

    Refuses deployment to game root.
    """
    game_dir = tmp_path / "game_dir"
    game_dir.mkdir()
    mod_dir = tmp_path / "staged_mod_00000000-0000-4000-8000-000000000002"
    mod_dir.mkdir()
    (mod_dir / "custom").mkdir()
    (mod_dir / "custom" / "file.txt").write_text("content", encoding="utf-8")

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_domain",
        display_name="Test Game",
        deployment_root=game_dir,
        deployment_rules=[
            DeploymentRule(
                pattern="custom/**",
                strategy="copy",
                target_root="nonexistent_target",
            )
        ],
    )

    with pytest.raises(
        RuntimeError, match="could not be resolved.*refusing to deploy to game root"
    ):
        stage_mod(
            mod_dir=mod_dir,
            deployment_root=game_dir,
            plugin=plugin,
        )

    assert not (game_dir / "custom" / "file.txt").exists()


def test_relink_orderable_files_propagates_oserror(tmp_path: Path) -> None:
    """Relink failures propagate OSError instead of silently corrupting state."""
    import errno
    import os

    game_dir = tmp_path / "game_dir"
    game_dir.mkdir()
    docs_dir = tmp_path / "documents_dir"
    docs_dir.mkdir()

    mod_dir = tmp_path / "staged_mod_relink_00000000-0000-4000-8000-000000000003"
    mod_dir.mkdir()
    (mod_dir / "packages").mkdir()
    (mod_dir / "packages" / "mod.pak").write_text("pak data", encoding="utf-8")

    plugin = _create_multi_target_plugin(game_dir, docs_dir)
    stage_mod(
        mod_dir=mod_dir,
        deployment_root=game_dir,
        plugin=plugin,
        order_index=1,
    )

    service = DeployOrderService(db=None)
    orig_link = os.link

    def fail_prep_link(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if str(dst).endswith(".dmm_new"):
            raise OSError(errno.ENOSPC, "Disk write error during relink")
        orig_link(src, dst)

    # 1. Direct failure during same-directory link preparation propagates and preserves prior copy
    with patch("os.link", side_effect=fail_prep_link):
        with pytest.raises(OSError, match="Disk write error during relink"):
            service.relink_service.relink_orderable_files(
                staging_dir=mod_dir,
                deployment_root=game_dir,
                plugin=plugin,
                new_prefix="~9001_",
            )
    assert (docs_dir / "packages" / "0001_mod.pak").read_text(encoding="utf-8") == "pak data"
    assert not (docs_dir / "packages" / "~9001_mod.pak").exists()

    # 2. Fallback copy failure when same-directory hardlinks are unsupported also propagates cleanly
    def deny_prep_link(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if str(dst).endswith(".dmm_new"):
            raise OSError(errno.EPERM, "Hardlinks unsupported")
        orig_link(src, dst)

    with (
        patch("os.link", side_effect=deny_prep_link),
        patch("shutil.copyfileobj", side_effect=OSError("Copy fallback write error during relink")),
    ):
        with pytest.raises(OSError, match="Copy fallback write error during relink"):
            service.relink_service.relink_orderable_files(
                staging_dir=mod_dir,
                deployment_root=game_dir,
                plugin=plugin,
                new_prefix="~9001_",
            )
    assert (docs_dir / "packages" / "0001_mod.pak").read_text(encoding="utf-8") == "pak data"
    assert not (docs_dir / "packages" / "~9001_mod.pak").exists()
