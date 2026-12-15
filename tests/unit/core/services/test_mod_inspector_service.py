"""Unit tests for read-only mod inspection and structure validation."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import (
    ArchiveTransformRule,
    DeploymentRule,
)
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.mod_inspector_service import ModInspectorService


def _create_mock_plugin(
    domain: str = "test_game",
    archive_transforms: list[ArchiveTransformRule] | None = None,
) -> BaseGamePlugin:
    return BaseGamePlugin(
        game_id=domain,
        domain_name=domain,
        display_name="Test Game",
        deployment_rules=[
            DeploymentRule(pattern="BepInEx/**", strategy="symlink"),
            DeploymentRule(pattern="**", strategy="ignore"),
        ],
        archive_transforms=archive_transforms or [],
        exe_names=["game.exe"],
    )


def test_mod_inspector_calculates_sizes(tmp_path: Path) -> None:
    """Verify archive and staged directory size calculations."""
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    archive_file = downloads / "mod123.zip"
    archive_file.write_bytes(b"x" * 500)

    staging = tmp_path / "staging" / "test_game" / "TestMod_123"
    staging.mkdir(parents=True)
    (staging / "file1.dll").write_bytes(b"y" * 300)
    (staging / "file2.dll").write_bytes(b"z" * 200)

    mock_config = MagicMock()
    mock_config.get_game_download_dir.return_value = downloads

    inspector = ModInspectorService(
        config_provider=lambda: mock_config,
        staging_dir_fn=lambda g, m, t: staging,
    )

    archive_size, staged_size = inspector.calculate_mod_sizes(
        game_name="test_game",
        mod_uid="123",
        title="TestMod",
        files=[{"file_name": "mod123.zip"}],
        active_status="Staged",
    )
    assert archive_size == 500
    assert staged_size == 500


def test_mod_inspector_clean_structure(tmp_path: Path) -> None:
    """Verify clean structure returns no unrecognized items or issues."""
    plugin = _create_mock_plugin(domain="test_clean_game")
    plugin_registry._plugins["test_clean_game"] = plugin

    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "BepInEx").mkdir()
    (staging / "BepInEx" / "plugin.dll").write_bytes(b"dll")

    inspector = ModInspectorService(staging_dir_fn=lambda g, m, t: staging)

    assert inspector.validate_mod_structure("test_clean_game", "1", "Test") is True
    assert inspector.get_unrecognized_items("test_clean_game", "1", "Test") == []
    issues = inspector.get_mod_issues("test_clean_game", "1", "Test")
    assert issues["unrecognized_items"] == []


@pytest.mark.parametrize("method", ["get_unrecognized_items", "get_mod_issues"])
def test_mod_inspection_preserves_installed_fomod(tmp_path: Path, monkeypatch, method) -> None:
    """Unexpected installed folders must not trigger replay of a consumed installer."""
    plugin = _create_mock_plugin(domain="test_resolve_game")
    monkeypatch.setitem(plugin_registry._plugins, plugin.domain_name, plugin)

    staging = tmp_path / "staging"
    staging.mkdir()
    patchers_dir = staging / "patchers"
    patchers_dir.mkdir()
    (patchers_dir / "patch.dll").write_bytes(b"patch")
    cache = staging / ".dmm_fomod"
    cache.mkdir()
    (cache / "ModuleConfig.xml").write_text(
        '<config><requiredInstallFiles><file source="consumed.bin" '
        'destination="patchers/patch.dll"/></requiredInstallFiles></config>'
    )
    (staging / ".dmm_staged").write_text("installer.zip")
    before = {p.relative_to(staging): p.read_bytes() for p in staging.rglob("*") if p.is_file()}

    mock_manager = MagicMock()
    mock_mod_service = MagicMock()
    mock_manager.mod_service = mock_mod_service

    inspector = ModInspectorService(
        manager=mock_manager,
        staging_dir_fn=lambda g, m, t: staging,
    )

    result = getattr(inspector, method)(
        "test_resolve_game", "00000000-0000-4000-8000-000000000123", "Enemy HP Bar"
    )
    assert (result["unrecognized_items"] if isinstance(result, dict) else result) == ["patchers"]
    mock_mod_service.resolve_and_apply_staging_recipe.assert_not_called()
    assert {
        p.relative_to(staging): p.read_bytes() for p in staging.rglob("*") if p.is_file()
    } == before


@pytest.mark.parametrize("error_type", [FileNotFoundError, PermissionError, OSError])
def test_calculate_mod_sizes_skips_unstatable_archive(tmp_path, monkeypatch, error_type):
    unreadable = tmp_path / "unreadable.zip"
    unreadable.write_bytes(b"unavailable")
    (tmp_path / "readable.zip").write_bytes(b"valid")
    stat = Path.stat

    def fail_archive_stat(path, *args, **kwargs):
        if path == unreadable:
            raise error_type("archive became unavailable")
        return stat(path, *args, **kwargs)

    # Simulate a failure after the directory entry has been discovered.
    exists = Path.exists
    monkeypatch.setattr(Path, "exists", lambda path: path == unreadable or exists(path))
    monkeypatch.setattr(Path, "stat", fail_archive_stat)
    inspector = ModInspectorService(
        config_provider=SimpleNamespace(get_game_download_dir=lambda _: tmp_path)
    )

    assert inspector.calculate_mod_sizes(
        "test_game",
        "1",
        "Test Mod",
        [{"file_name": unreadable.name}, {"file_name": "readable.zip"}],
        "Downloaded",
    ) == (5, 0)


@pytest.mark.parametrize("method", ["get_unrecognized_items", "get_mod_issues"])
def test_inspection_does_not_require_recipe_resolution(tmp_path, monkeypatch, method):
    plugin = _create_mock_plugin()
    monkeypatch.setitem(plugin_registry._plugins, plugin.domain_name, plugin)
    staging = tmp_path / "staging"
    unexpected = staging / "unknown"
    unexpected.mkdir(parents=True)
    (unexpected / "file.txt").write_text("payload")
    resolve = MagicMock(side_effect=RuntimeError("recipe could not be applied"))
    inspector = ModInspectorService(
        manager=SimpleNamespace(
            mod_service=SimpleNamespace(resolve_and_apply_staging_recipe=resolve)
        ),
        staging_dir_fn=lambda *_: staging,
    )

    result = getattr(inspector, method)(plugin.domain_name, "1", "Test Mod")

    assert (result["unrecognized_items"] if isinstance(result, dict) else result) == ["unknown"]
    resolve.assert_not_called()
    assert (unexpected / "file.txt").read_text() == "payload"


def test_unreadable_deployment_root_can_be_scanned_after_recovery(tmp_path, monkeypatch):
    staging = tmp_path / "staging"
    staged = staging / "vanilla"
    staged.mkdir(parents=True)
    (staged / "file.txt").write_text("payload")
    deployment = tmp_path / "game"
    (deployment / "vanilla").mkdir(parents=True)
    plugin = _create_mock_plugin()
    plugin.deployment_root = deployment
    monkeypatch.setitem(plugin_registry._plugins, plugin.domain_name, plugin)
    inspector = ModInspectorService(staging_dir_fn=lambda *_: staging)
    iterdir = Path.iterdir

    def denied(path):
        if path == deployment:
            raise PermissionError("cannot list game directory")
        return iterdir(path)

    with monkeypatch.context() as blocked:
        blocked.setattr(Path, "iterdir", denied)
        assert inspector.scan_game(plugin.domain_name, deployment) == 0
        assert inspector.get_unrecognized_items(plugin.domain_name, "1", "Test Mod") == ["vanilla"]

    assert inspector.get_unrecognized_items(plugin.domain_name, "1", "Test Mod") == []


@pytest.mark.parametrize("deployment_root_mode", ["none", "missing"])
def test_get_unrecognized_items_respects_custom_allowed_without_deployment_root_or_recipe_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment_root_mode: str
) -> None:
    """Allowed custom folders are filtered even without deployment_root and skip recipe lookup."""
    plugin = _create_mock_plugin(domain="test_custom_allowed_game")
    plugin.allowed_custom_folders = ["CustomRoot"]
    plugin.deployment_root = None if deployment_root_mode == "none" else tmp_path / "does_not_exist"
    monkeypatch.setitem(plugin_registry._plugins, plugin.domain_name, plugin)

    staging = tmp_path / "staging"
    (staging / "CustomRoot").mkdir(parents=True)
    (staging / "CustomRoot" / "data.bin").write_bytes(b"payload")

    resolve = MagicMock()
    inspector = ModInspectorService(
        manager=SimpleNamespace(
            mod_service=SimpleNamespace(resolve_and_apply_staging_recipe=resolve)
        ),
        staging_dir_fn=lambda *_: staging,
    )

    assert inspector.get_unrecognized_items(plugin.domain_name, "1", "Test Mod") == []
    resolve.assert_not_called()

    # An unallowed sibling still filters out allowed folders when deployment_root is absent
    (staging / "UnexpectedDir").mkdir()
    (staging / "UnexpectedDir" / "extra.bin").write_bytes(b"extra")
    resolve.return_value = None

    assert inspector.get_unrecognized_items(plugin.domain_name, "1", "Test Mod") == [
        "UnexpectedDir"
    ]
    resolve.assert_not_called()
