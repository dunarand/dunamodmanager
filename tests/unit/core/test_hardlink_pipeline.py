"""Comprehensive tests for the Hardlink deployment pipeline, mount helpers, and inode integrity."""

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentRule
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.plugins.strategies import (
    CopyStrategy,
    HardlinkStrategy,
    SymlinkStrategy,
)
from dunamodmanager.core.staging import disable_mod, stage_mod
from dunamodmanager.core.utils.fs import (
    get_default_secondary_staging_dir,
    get_mount_point,
    is_same_device,
)
from dunamodmanager.core.verifier import (
    _verify_hardlink_integrity,
)


def test_plugin_strategy_resolution_with_fallback() -> None:
    """Test that BaseGamePlugin respects can_hardlink and drops to fallback."""
    plugin = BaseGamePlugin(
        game_id="Test",
        domain_name="test",
        display_name="Test Game",
        deployment_rules=[
            DeploymentRule(pattern="scripts/**", strategy="hardlink", fallback="copy"),
            DeploymentRule(pattern="assets/**", strategy="hardlink", fallback="symlink"),
            DeploymentRule(pattern="docs/**", strategy="ignore"),
        ],
    )

    # When hardlinking is supported on same partition
    assert isinstance(
        plugin.get_deployment_strategy(Path("scripts/main.lua"), can_hardlink=True),
        HardlinkStrategy,
    )
    assert isinstance(
        plugin.get_deployment_strategy(Path("assets/tex.png"), can_hardlink=True), HardlinkStrategy
    )

    # When cross-device boundary forces fallback
    assert isinstance(
        plugin.get_deployment_strategy(Path("scripts/main.lua"), can_hardlink=False), CopyStrategy
    )
    assert isinstance(
        plugin.get_deployment_strategy(Path("assets/tex.png"), can_hardlink=False), SymlinkStrategy
    )


def test_stage_and_disable_mod_hardlinks(tmp_path: Path) -> None:
    """Verify stage_mod creates hardlinks and disable_mod preserves modified staging files."""
    staging_dir = tmp_path / "staging" / "mod_00000000-0000-4000-8000-000000000001"
    game_dir = tmp_path / "game"
    staging_dir.mkdir(parents=True)
    game_dir.mkdir(parents=True)

    src_file = staging_dir / "bin" / "mod.ini"
    src_file.parent.mkdir(parents=True)
    src_file.write_text("setting=1")

    plugin = BaseGamePlugin(
        game_id="Test",
        domain_name="test",
        display_name="Test Game",
        deployment_rules=[DeploymentRule(pattern="**", strategy="hardlink", fallback="copy")],
    )

    # Deploy mod
    deployed = stage_mod(staging_dir, game_dir, plugin=plugin)
    assert len(deployed) == 1
    dest_file = deployed[0]
    assert dest_file.exists()
    assert not dest_file.is_symlink()
    assert dest_file.stat().st_ino == src_file.stat().st_ino

    # Simulate game mutating in-game config
    dest_file.write_text("setting=999")
    assert src_file.read_text() == "setting=999"

    # Undeploy mod
    disable_mod(staging_dir, game_dir)
    assert not dest_file.exists()
    assert not (game_dir / "bin").exists()
    # Staging preserves the user's in-game setting change
    assert src_file.exists()
    assert src_file.read_text() == "setting=999"


def test_disable_mod_untracked_hardlink_fallback(tmp_path: Path) -> None:
    """Verify disable_mod fallback undeploys hardlinks by inode comparison without manifest."""
    staging_dir = tmp_path / "staging" / "mod_untracked"
    game_dir = tmp_path / "game"
    staging_dir.mkdir(parents=True)
    game_dir.mkdir(parents=True)

    src_file = staging_dir / "asset.bin"
    src_file.write_bytes(b"binary_asset")

    dest_file = game_dir / "asset.bin"
    HardlinkStrategy().deploy(src_file, dest_file, game_dir)
    assert dest_file.exists()
    assert dest_file.stat().st_ino == src_file.stat().st_ino

    # Remove manifest to test untracked fallback scan
    (staging_dir / ".dmm_manifest.json").unlink(missing_ok=True)

    disable_mod(staging_dir, game_dir)
    assert not dest_file.exists()
    assert src_file.exists()


def test_verify_hardlink_integrity(tmp_path: Path) -> None:
    """
    Verify _verify_hardlink_integrity detects missing files, invalid symlinks,
    inode mismatch with different content, and passes identical content.
    """
    staging_dir = tmp_path / "staging"
    game_dir = tmp_path / "game"
    staging_dir.mkdir()
    game_dir.mkdir()

    src = staging_dir / "mod.dll"
    src.write_bytes(b"dll_bytes")
    dest = game_dir / "mod.dll"

    # 1. Missing deployed file
    issue = _verify_hardlink_integrity(dest, src, "mod.dll", "1", "Mod", "mod.zip")
    assert issue is not None
    assert issue.issue_type == "missing_file"

    # 2. Hardlink deployed successfully
    HardlinkStrategy().deploy(src, dest, game_dir)
    assert _verify_hardlink_integrity(dest, src, "mod.dll", "1", "Mod", "mod.zip") is None

    # 3. Destination is a symlink instead of hardlink
    dest.unlink()
    dest.symlink_to(src)
    issue = _verify_hardlink_integrity(dest, src, "mod.dll", "1", "Mod", "mod.zip")
    assert issue is not None
    assert issue.issue_type == "invalid_link"

    # 4. Destination replaced by physical file with different content (different inode)
    dest.unlink()
    dest.write_bytes(b"different_file")
    issue = _verify_hardlink_integrity(dest, src, "mod.dll", "1", "Mod", "mod.zip")
    assert issue is not None
    assert issue.issue_type == "invalid_link"

    # 5. Destination has different inode (shared file) but identical content
    dest.unlink()
    dest.write_bytes(b"dll_bytes")
    assert _verify_hardlink_integrity(dest, src, "mod.dll", "1", "Mod", "mod.zip") is None


def test_fs_mount_and_device_helpers(tmp_path: Path) -> None:
    """Verify mount point resolution, same device check, and secondary staging path generation."""
    mount = get_mount_point(tmp_path)
    assert mount.exists()
    assert mount.is_dir()

    # Same device checks
    sub_a = tmp_path / "dir_a" / "file.txt"
    sub_b = tmp_path / "dir_b" / "file.txt"
    assert is_same_device(sub_a, sub_b) is True

    # Secondary staging path format (when mount is writable)
    with patch("os.access", return_value=True):
        sec_staging = get_default_secondary_staging_dir(tmp_path / "game", "Test Game")
        assert sec_staging == mount / "dmm_staging" / "test_game"


def test_get_default_secondary_staging_dir_non_writable_mount(tmp_path: Path) -> None:
    """Verify secondary staging path falls back gracefully if mount root is not writable."""
    mount = get_mount_point(tmp_path)
    game_dir = tmp_path / "library" / "game"
    game_dir.mkdir(parents=True)
    staging_root = tmp_path / "custom-staging"
    staging_root.mkdir()

    def _mock_access(path: Any, mode: int) -> bool:
        if Path(path) == mount:
            return False
        return True

    with (
        patch("os.access", side_effect=_mock_access),
        patch.object(config, "staging_root", staging_root),
    ):
        sec_staging = get_default_secondary_staging_dir(game_dir, "Test Game")
        assert sec_staging == staging_root / "test_game"


def test_disable_mod_closes_fallback_services_on_failure(tmp_path, monkeypatch):
    db = MagicMock()
    fallback = MagicMock()
    fallback.get_active_profile_id.side_effect = OSError("profile unavailable")
    closed = []
    fallback.close.side_effect = lambda: closed.append("conflict")
    db.close.side_effect = lambda: closed.append("db")
    monkeypatch.setattr("dunamodmanager.core.db.manager.DatabaseManager", lambda _: db)
    monkeypatch.setattr(
        "dunamodmanager.core.services.conflict_service.ConflictService", lambda _: fallback
    )
    mod_dir = tmp_path / "mod"
    mod_dir.mkdir()
    with pytest.raises(OSError, match="profile unavailable"):
        disable_mod(mod_dir, tmp_path, game_id="test_game")
    assert closed == ["conflict", "db"]


def test_config_game_staging_dir_custom_root(tmp_path: Path) -> None:
    """Verify AppConfig.get_game_staging_dir honors plugin.staging_root."""
    custom_staging = tmp_path / "external_drive" / "dmm_staging" / "test_game"
    plugin = BaseGamePlugin(
        game_id="CustomStagingGame",
        domain_name="customstaginggame",
        display_name="Custom Staging Game",
        staging_root=custom_staging,
    )
    plugin_registry.register(plugin)

    resolved = config.get_game_staging_dir("CustomStagingGame")
    assert resolved == custom_staging
    assert resolved.exists()
