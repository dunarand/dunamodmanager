"""Registered package activation follows the selected profile loadout."""

import errno
import queue
import threading
import zipfile
from dataclasses import replace
from typing import Any

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.db import DatabaseManager
from dunamodmanager.core.deployment_lock import hold_deployment_lock
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import ModStatus, ToolDeploymentStrategy
from dunamodmanager.core.models.tool import Tool
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentRule
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.staging import get_mod_staging_dir
from tests.integration.identity_helpers import local_mod_identity


@pytest.fixture(params=["isolated", "deployed", "mixed"])
def profile_tool_package(tmp_path, monkeypatch, request):
    game = tmp_path / "game"
    game.mkdir()
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _: tmp_path / "staging")
    monkeypatch.setattr(config, "get_game_download_dir", lambda _: downloads)
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game,
        deployment_rules=[DeploymentRule(pattern="**", strategy="symlink")],
    )
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda _: plugin)
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda _: plugin)
    db = DatabaseManager(tmp_path / "library.sqlite")
    request.addfinalizer(db.close)
    db.profiles.ensure_default_profile(plugin.game_id)
    db.profiles.create_profile(plugin.game_id, "inactive", "Inactive")
    uid = local_mod_identity(db, plugin.game_id).mod_uid
    db.save_mod_metadata(plugin.game_id, uid, {"name": "Package"})
    with zipfile.ZipFile(downloads / "package.zip", "w") as archive:
        archive.writestr("tool.exe", "package executable")
        archive.writestr("companion.dat", "package companion")
    db.save_local_file(plugin.game_id, uid, "package.zip", ModStatus.DOWNLOADED)
    manager = ModManager(db=db)
    request.addfinalizer(manager.close)
    monkeypatch.setattr(manager, "discover_candidate_tools_for_mod", lambda *a, **kw: [])
    tool = Tool(
        tool_id="tool",
        game_id=plugin.game_id,
        mod_uid=uid,
        name="Package tool",
        executable_path="tool.exe",
        deployment_strategy=(
            ToolDeploymentStrategy.ISOLATED
            if request.param == "isolated"
            else ToolDeploymentStrategy.GAME_DIRECTORY
        ),
        command_args="--saved-user-option",
        working_dir="game_dir",
        is_post_launch=True,
    )
    manager.save_tool(tool)
    if request.param == "mixed":
        manager.save_tool(
            replace(tool, tool_id="editor", deployment_strategy=ToolDeploymentStrategy.ISOLATED)
        )
    manager.enable_mod(plugin.game_id, uid, "Package", "package.zip")
    db.profiles.save_profile_state(
        plugin.game_id,
        "inactive",
        [{"mod_uid": uid, "file_name": "package.zip", "status": ModStatus.DISABLED}],
    )
    return manager, plugin, tool, request.param


def test_profile_switch_disables_and_reactivates_registered_package(profile_tool_package):
    manager, plugin, tool, kind = profile_tool_package
    game_id = plugin.game_id
    saved = [entry.to_dict() for entry in manager.get_registered_tools(game_id)]
    assert manager.db.get_local_file_status(game_id, "package.zip") == ModStatus.ACTIVE_TOOL

    staged_dir = get_mod_staging_dir(game_id, tool.mod_uid, "Package")
    preset_file = staged_dir / "user_presets.ini"
    preset_file.write_text("saved_preset=1\n", encoding="utf-8")

    result = manager.profile_service.apply_profile_loadout(game_id, "inactive", manager)

    assert result["disabled"] == 1
    assert not (plugin.deployment_root / "tool.exe").exists()
    assert manager.db.get_local_file_status(game_id, "package.zip") != ModStatus.ACTIVE_TOOL
    if kind == "isolated":
        assert manager.db.get_local_file_status(game_id, "package.zip") == ModStatus.DISABLED
        assert preset_file.read_text(encoding="utf-8") == "saved_preset=1\n"
    else:
        with pytest.raises(FileNotFoundError):
            manager.tool_runner_service.resolve_executable_path(
                tool,
                plugin.deployment_root,
                staged_dir,
            )
    assert [entry.to_dict() for entry in manager.get_registered_tools(game_id)] == saved

    result = manager.profile_service.apply_profile_loadout(game_id, "default", manager)

    if kind != "isolated":
        assert result["enabled"] == 1
    assert manager.db.get_local_file_status(game_id, "package.zip") == ModStatus.ACTIVE_TOOL
    assert preset_file.read_text(encoding="utf-8") == "saved_preset=1\n"
    executable = manager.tool_runner_service.resolve_executable_path(
        tool,
        plugin.deployment_root,
        get_mod_staging_dir(game_id, tool.mod_uid, "Package"),
    )
    assert executable.read_text() == "package executable"
    assert (plugin.deployment_root / "tool.exe").exists() == (kind != "isolated")
    assert [entry.to_dict() for entry in manager.get_registered_tools(game_id)] == saved


def test_profile_switch_failure_restores_active_tool_package(profile_tool_package, monkeypatch):
    manager, plugin, tool, kind = profile_tool_package
    game_id = plugin.game_id
    saved = [entry.to_dict() for entry in manager.get_registered_tools(game_id)]

    def reject_profile(*args, **kwargs):
        assert manager.db.get_local_file_status(game_id, "package.zip") != ModStatus.ACTIVE_TOOL
        assert not (plugin.deployment_root / "tool.exe").exists()
        raise OSError(errno.ENOSPC, "injected profile activation failure")

    monkeypatch.setattr(manager.profile_service, "activate_profile", reject_profile)
    with pytest.raises(RuntimeError):
        manager.profile_service.apply_profile_loadout(game_id, "inactive", manager)

    assert manager.db.profiles.get_active_profile(game_id)["profile_id"] == "default"
    assert manager.db.get_local_file_status(game_id, "package.zip") == ModStatus.ACTIVE_TOOL
    executable = manager.tool_runner_service.resolve_executable_path(
        tool,
        plugin.deployment_root,
        get_mod_staging_dir(game_id, tool.mod_uid, "Package"),
    )
    assert executable.read_text() == "package executable"
    assert (plugin.deployment_root / "tool.exe").exists() == (kind != "isolated")
    assert [entry.to_dict() for entry in manager.get_registered_tools(game_id)] == saved


def test_batch_stage_completes_under_profile_deployment_owner(profile_tool_package):
    manager, plugin, tool, _ = profile_tool_package
    manager.disable_mod(plugin.game_id, tool.mod_uid, "Package", "package.zip")
    results: queue.Queue[tuple[Any, ...]] = queue.Queue()

    def stage_package():
        try:
            with hold_deployment_lock(plugin.game_id, manager=manager, db=manager.db):
                result = manager.stage_mods_batch(
                    plugin.game_id,
                    [(tool.mod_uid, "Package", "package.zip")],
                    sync_profile_states=False,
                )
            staged = get_mod_staging_dir(plugin.game_id, tool.mod_uid, "Package")
            results.put(
                (
                    len(result.successful),
                    len(result.failed),
                    (staged / "tool.exe").read_text(),
                )
            )
        except Exception as error:
            results.put((type(error).__name__, str(error)))

    worker = threading.Thread(target=stage_package, daemon=True)
    worker.start()
    worker.join(5)
    assert not worker.is_alive(), "Batch staging did not complete under its profile lock owner"
    assert results.get_nowait() == (1, 0, "package executable")


def test_batch_stage_reports_the_same_package_readiness_as_single_stage(profile_tool_package):
    manager, plugin, tool, kind = profile_tool_package
    game_id = plugin.game_id
    manager.disable_mod(game_id, tool.mod_uid, "Package", "package.zip")

    result = manager.stage_mods_batch(game_id, [(tool.mod_uid, "Package", "package.zip")])

    assert len(result.successful) == 1
    assert result.failed == []
    staged = get_mod_staging_dir(game_id, tool.mod_uid, "Package")
    assert (staged / "tool.exe").read_text() == "package executable"
    expected = ModStatus.ACTIVE_TOOL if kind == "isolated" else ModStatus.DISABLED
    assert manager.db.get_local_file_status(game_id, "package.zip") == expected
    assert (
        manager.profile_service.get_profile_states(game_id, "default")["package.zip"]["status"]
        == expected
    )


def test_disable_isolated_tool_without_archive_preserves_staging_and_user_files(
    profile_tool_package,
):
    manager, plugin, tool, kind = profile_tool_package
    if kind != "isolated":
        pytest.skip("isolated tool only")
    game_id = plugin.game_id
    staged_dir = get_mod_staging_dir(game_id, tool.mod_uid, "Package")
    preset_file = staged_dir / "user_presets.ini"
    preset_file.write_text("custom=true\n", encoding="utf-8")
    (config.get_game_download_dir(game_id) / "package.zip").unlink()

    manager.disable_mod(game_id, tool.mod_uid, "Package", "package.zip")

    assert manager.db.get_local_file_status(game_id, "package.zip") == ModStatus.DISABLED
    assert staged_dir.is_dir()
    assert (staged_dir / "tool.exe").is_file()
    assert preset_file.read_text(encoding="utf-8") == "custom=true\n"
    assert not (staged_dir / ".dmm_manifest.json").exists()
