"""Filesystem-backed recovery checks for compound deployment operations."""

import errno
import os
from pathlib import Path
from zipfile import ZipFile

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentManifest, DeploymentRule
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.plugins.strategies import SymlinkStrategy
from dunamodmanager.core.services.conflict_service import ConflictService
from dunamodmanager.core.staging import (
    deployment_transaction,
    disable_mod,
    extract_mod_to_staging,
    stage_mod,
    unstage_mod,
)
from tests.integration.identity_helpers import local_mod_identity


@pytest.fixture
def package(tmp_path: Path) -> tuple[Path, Path, BaseGamePlugin]:
    root = tmp_path / "game"
    root.mkdir()
    staged = tmp_path / "staging" / "Package_00000000-0000-4000-8000-000000000001"
    staged.mkdir(parents=True)
    (staged / "tool.exe").write_bytes(b"tool")
    (staged / ".dmm_staged").write_text("tool.zip")
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=root,
        deployment_rules=[DeploymentRule(pattern="**", strategy="symlink")],
    )
    return staged, root, plugin


@pytest.mark.parametrize("strategy", ["symlink", "hardlink", "copy"])
@pytest.mark.parametrize("failure", [errno.EACCES, errno.ENOSPC, "interrupt"])
def test_manifest_failure_restores_overwritten_files_and_previous_manifest(
    package, monkeypatch: pytest.MonkeyPatch, strategy: str, failure: int | str
) -> None:
    staged, root, plugin = package
    plugin.deployment_rules = [DeploymentRule(pattern="**", strategy=strategy)]
    stage_mod(staged, root, plugin=plugin)
    manifest_path = staged / ".dmm_manifest.json"
    original_manifest = manifest_path.read_bytes()
    (root / "tool.exe").unlink()
    (root / "tool.exe").write_bytes(b"prior local content")
    (staged / "new.bin").write_bytes(b"new")

    def fail_save(self, path):
        if failure == "interrupt":
            raise KeyboardInterrupt()
        raise OSError(failure, "injected manifest write failure")

    monkeypatch.setattr(DeploymentManifest, "save", fail_save)
    expected = KeyboardInterrupt if failure == "interrupt" else OSError
    with pytest.raises(expected):
        stage_mod(staged, root, plugin=plugin)

    assert (root / "tool.exe").read_bytes() == b"prior local content"
    assert not (root / "tool.exe").is_symlink()
    assert not (root / "new.bin").exists()
    assert manifest_path.read_bytes() == original_manifest
    assert not list(root.rglob(".dmm_rollback_*"))
    assert not list(staged.parent.rglob(".dmm_rollback_*"))


def test_disable_permission_failure_preserves_files_and_manifest(
    package, monkeypatch: pytest.MonkeyPatch
) -> None:
    staged, root, plugin = package
    stage_mod(staged, root, plugin=plugin)
    manifest = (staged / ".dmm_manifest.json").read_bytes()
    deployed = root / "tool.exe"
    unlink = os.unlink
    failed = False

    def deny_once(path, *args, **kwargs):
        nonlocal failed
        if Path(path) == deployed and not failed:
            failed = True
            raise PermissionError(errno.EACCES, "injected unlink denial")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", deny_once)
    with pytest.raises(OSError):
        disable_mod(staged, root, plugin=plugin, redeploy_fallbacks=False)
    assert failed
    assert deployed.is_symlink()
    assert deployed.resolve() == staged / "tool.exe"
    assert (staged / ".dmm_manifest.json").read_bytes() == manifest


def test_empty_manifest_does_not_remove_unrelated_game_file(package) -> None:
    staged, root, plugin = package
    stage_mod(staged, root, plugin=plugin, is_isolated_tool=True)
    (root / "tool.exe").write_bytes(b"game-owned")
    disable_mod(staged, root, plugin=plugin, redeploy_fallbacks=False)
    assert (root / "tool.exe").read_bytes() == b"game-owned"
    assert not (staged / ".dmm_manifest.json").exists()


def test_replacement_failure_restores_staging_and_hardlink_ownership(
    package, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staged, root, plugin = package
    uid = staged.name.rsplit("_", 1)[-1]
    plugin.deployment_rules = [DeploymentRule(pattern="**", strategy="hardlink")]
    monkeypatch.setattr(config, "get_game_staging_dir", lambda game: staged.parent)
    stage_mod(staged, root, plugin=plugin)
    original_manifest = (staged / ".dmm_manifest.json").read_bytes()
    (staged / "user.ini").write_text("custom setting")
    archive = tmp_path / "replacement.zip"
    with ZipFile(archive, "w") as zipped:
        zipped.writestr("tool.exe", b"replacement")

    with pytest.raises(KeyboardInterrupt), deployment_transaction():
        disable_mod(staged, root, plugin=plugin, redeploy_fallbacks=False)
        extract_mod_to_staging(archive, plugin.game_id, uid, "Package")
        stage_mod(staged, root, plugin=plugin)
        assert (root / "tool.exe").read_bytes() == b"replacement"
        raise KeyboardInterrupt()

    assert (staged / "tool.exe").read_bytes() == b"tool"
    assert (staged / "user.ini").read_text() == "custom setting"
    assert (staged / ".dmm_staged").read_text() == "tool.zip"
    assert (staged / ".dmm_manifest.json").read_bytes() == original_manifest
    assert (root / "tool.exe").samefile(staged / "tool.exe")
    assert not list(tmp_path.rglob(".dmm_rollback_*"))


def test_outer_failure_restores_unstaged_tree(package) -> None:
    staged, _, plugin = package
    original = (staged / "tool.exe").read_bytes()
    unstaged = False
    with pytest.raises(OSError, match="later state persistence failed"), deployment_transaction():
        unstage_mod(plugin.game_id, staged.name.rsplit("_", 1)[-1], "Package", staging_dir=staged)
        assert not staged.exists()
        unstaged = True
        raise OSError(errno.ENOSPC, "later state persistence failed")
    assert unstaged is True
    assert (staged / "tool.exe").read_bytes() == original


def test_transaction_rejects_parent_symlink_before_touching_external_file(
    package, tmp_path: Path
) -> None:
    staged, root, plugin = package
    external = tmp_path / "external"
    external.mkdir()
    (external / "payload.bin").write_bytes(b"untouched")
    (root / "linked").symlink_to(external, target_is_directory=True)
    (staged / "linked").mkdir()
    (staged / "linked" / "payload.bin").write_bytes(b"replacement")
    with pytest.raises(ValueError):
        stage_mod(staged, root, plugin=plugin)
    assert (external / "payload.bin").read_bytes() == b"untouched"
    assert not (root / "tool.exe").exists()
    assert not (staged / ".dmm_manifest.json").exists()


def test_transaction_rejects_source_symlink_outside_staging(package, tmp_path: Path) -> None:
    staged, root, plugin = package
    external = tmp_path / "external.bin"
    external.write_bytes(b"external")
    (staged / "escape.bin").symlink_to(external)
    with pytest.raises(ValueError):
        stage_mod(staged, root, plugin=plugin)
    assert external.read_bytes() == b"external"
    assert not (root / "tool.exe").exists()
    assert not (root / "escape.bin").exists()


def test_failed_restoration_retains_recovery_bytes(
    package, monkeypatch: pytest.MonkeyPatch
) -> None:
    staged, root, _ = package
    target = root / "existing.bin"
    target.write_bytes(b"original")
    rename = Path.rename

    def fail_restore(self, destination):
        if self.name.startswith(".dmm_rollback_") and Path(destination) == target:
            raise PermissionError(errno.EACCES, "restore denied")
        return rename(self, destination)

    monkeypatch.setattr(Path, "rename", fail_restore)
    with pytest.raises(RuntimeError, match="restoration failed"):
        with deployment_transaction() as journal:
            journal.preserve(target, root)
            target.write_bytes(b"modified")
            raise OSError(errno.ENOSPC, "operation failed")
    retained = list(root.glob(".dmm_rollback_*"))
    assert retained
    assert any(path.read_bytes() == b"original" for path in retained)
    assert (staged / "tool.exe").read_bytes() == b"tool"


@pytest.mark.parametrize("failure", [None, errno.EACCES, errno.ENOSPC])
def test_isolation_restores_conflict_provider_or_rolls_back(
    package,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: int | None,
    request,
) -> None:
    upper, root, plugin = package
    db = DatabaseManager(tmp_path / "providers.sqlite")
    request.addfinalizer(db.close)
    db.profiles.ensure_default_profile(plugin.game_id)
    lower_uid = local_mod_identity(db, plugin.game_id).mod_uid
    upper_uid = local_mod_identity(db, plugin.game_id).mod_uid
    upper_target = upper.with_name(f"Upper_{upper_uid}")
    upper.rename(upper_target)
    upper = upper_target
    lower = upper.parent / f"Lower_{lower_uid}"
    lower.mkdir()
    (lower / "tool.exe").write_bytes(b"lower provider")
    (lower / ".dmm_staged").write_text("lower.zip")
    monkeypatch.setattr(config, "get_game_staging_dir", lambda game: upper.parent)
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda game: plugin)
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda game: plugin)
    for directory, uid, filename in (
        (lower, lower_uid, "lower.zip"),
        (upper, upper_uid, "tool.zip"),
    ):
        db.save_local_file(plugin.game_id, uid, filename, ModStatus.ENABLED)
        db.set_active_file(plugin.game_id, uid, directory.name.split("_")[0], filename)
        stage_mod(directory, root, plugin=plugin)
    manifest = (upper / ".dmm_manifest.json").read_bytes()
    conflicts = ConflictService(db)
    deploy = SymlinkStrategy.deploy

    def fail_fallback(self, source, destination, *args, **kwargs):
        if source == lower / "tool.exe" and failure is not None:
            raise OSError(failure, "fallback deploy denied")
        return deploy(self, source, destination, *args, **kwargs)

    monkeypatch.setattr(SymlinkStrategy, "deploy", fail_fallback)
    try:
        if failure is None:
            stage_mod(
                upper,
                root,
                plugin=plugin,
                is_isolated_tool=True,
                conflict_service=conflicts,
                game_id=plugin.game_id,
                profile_id="default",
            )
            assert (root / "tool.exe").resolve() == lower / "tool.exe"
            assert (root / "tool.exe").read_bytes() == b"lower provider"
            isolated = DeploymentManifest.load(upper / ".dmm_manifest.json")
            assert isolated is not None and isolated.deployed_files == []
        else:
            with pytest.raises(OSError):
                stage_mod(
                    upper,
                    root,
                    plugin=plugin,
                    is_isolated_tool=True,
                    conflict_service=conflicts,
                    game_id=plugin.game_id,
                    profile_id="default",
                )
            assert (root / "tool.exe").resolve() == upper / "tool.exe"
            assert (upper / ".dmm_manifest.json").read_bytes() == manifest
        assert db.get_local_file_status(plugin.game_id, "tool.zip") == ModStatus.ENABLED
        assert db.get_local_file_status(plugin.game_id, "lower.zip") == ModStatus.ENABLED
    finally:
        conflicts.close()
