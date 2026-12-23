"""Filesystem and database contracts for registered tool packages."""

import errno
import zipfile
from dataclasses import replace

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.db import DatabaseManager
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import ModStatus, ToolDeploymentStrategy
from dunamodmanager.core.models.tool import Tool
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentManifest, DeploymentRule
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.plugins.strategies import SymlinkStrategy
from dunamodmanager.core.staging import get_mod_staging_dir
from tests.integration.identity_helpers import local_mod_identity


@pytest.fixture
def tool_package(tmp_path, monkeypatch, request):
    game = tmp_path / "game"
    game.mkdir()
    staging = tmp_path / "staging"
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _: staging)
    monkeypatch.setattr(config, "get_game_download_dir", lambda _: downloads)
    monkeypatch.setattr(config, "preserve_status_on_version_change", True)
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
    uid = local_mod_identity(db, plugin.game_id).mod_uid
    db.save_mod_metadata(plugin.game_id, uid, {"name": "Package"})
    manager = ModManager(db=db)
    request.addfinalizer(manager.close)
    # No provider/network discovery is needed for these local archive scenarios.
    monkeypatch.setattr(manager, "discover_candidate_tools_for_mod", lambda *a, **kw: [])
    for name, data in (("old.zip", "old executable"), ("new.zip", "new executable")):
        with zipfile.ZipFile(downloads / name, "w") as archive:
            archive.writestr("loader.exe", data)
            archive.writestr("companion.dat", data + " companion")
        db.save_local_file(plugin.game_id, uid, name, ModStatus.DOWNLOADED)
    tool = Tool(
        tool_id="loader",
        game_id=plugin.game_id,
        mod_uid=uid,
        name="Package loader",
        executable_path="loader.exe",
        deployment_strategy=ToolDeploymentStrategy.GAME_DIRECTORY,
        command_args="--user-option",
        working_dir="game_dir",
        is_post_launch=True,
    )
    manager.save_tool(tool)
    return manager, plugin, tool, downloads


def activate(env):
    manager, plugin, tool, _ = env
    manager.enable_mod(plugin.game_id, tool.mod_uid, "Package", "old.zip")
    return get_mod_staging_dir(plugin.game_id, tool.mod_uid, "Package")


def rows(db, uid):
    with db.get_connection() as conn:
        return {
            table: [
                tuple(row)
                for row in conn.execute(
                    f"SELECT * FROM {table} WHERE game_id = ? AND mod_uid = ? ORDER BY rowid",
                    ("test_game", uid),
                )
            ]
            for table in (
                "local_files",
                "mod_user_options",
                "mod_profile_states",
                "registered_tools",
            )
        }


def test_registration_switch_removes_deployment_and_preserves_staging(tool_package):
    manager, plugin, tool, _ = tool_package
    staged = activate(tool_package)
    manager.save_tool(replace(tool, deployment_strategy=ToolDeploymentStrategy.ISOLATED))
    assert not (plugin.deployment_root / "loader.exe").exists()
    assert not (plugin.deployment_root / "companion.dat").exists()
    assert (staged / "loader.exe").read_text() == "old executable"
    assert DeploymentManifest.load(staged / ".dmm_manifest.json").deployed_files == []
    assert manager.db.get_local_file_status(plugin.game_id, "old.zip") == ModStatus.ACTIVE_TOOL
    manager.save_tool(tool)
    assert (plugin.deployment_root / "loader.exe").read_text() == "old executable"
    assert (
        manager.tool_runner_service.resolve_executable_path(tool, plugin.deployment_root, staged)
        == plugin.deployment_root / "loader.exe"
    )


def test_mixed_registrations_require_deployment_and_disable_keeps_staging(tool_package):
    manager, plugin, tool, _ = tool_package
    staged = activate(tool_package)
    isolated = replace(tool, tool_id="editor", deployment_strategy=ToolDeploymentStrategy.ISOLATED)
    manager.save_tool(isolated)
    assert (plugin.deployment_root / "loader.exe").is_symlink()
    manager.disable_mod(plugin.game_id, tool.mod_uid, "Package", "old.zip")
    assert staged.is_dir()
    assert manager.db.get_local_file_status(plugin.game_id, "old.zip") == ModStatus.DISABLED
    with pytest.raises(FileNotFoundError):
        manager.tool_runner_service.resolve_executable_path(tool, plugin.deployment_root, staged)


@pytest.mark.parametrize("missing", [False, True])
def test_incompatible_executable_does_not_activate_or_replace_existing_file(tool_package, missing):
    manager, plugin, tool, _ = tool_package
    existing = plugin.deployment_root / "companion.dat"
    existing.write_text("existing game file")
    if missing:
        manager.save_tool(replace(tool, executable_path="missing.exe"))
    else:
        plugin.deployment_rules.insert(0, DeploymentRule(pattern="loader.exe", strategy="ignore"))
    before = rows(manager.db, tool.mod_uid)
    with pytest.raises(FileNotFoundError):
        manager.enable_mod(plugin.game_id, tool.mod_uid, "Package", "old.zip")
    assert existing.read_text() == "existing game file"
    assert not existing.is_symlink()
    assert rows(manager.db, tool.mod_uid) == before
    assert not (plugin.deployment_root / "loader.exe").exists()


@pytest.mark.parametrize("failure", [errno.EACCES, errno.ENOSPC, "interrupt"])
def test_failed_registration_restores_manifest_files_and_exact_database(
    tool_package, monkeypatch, failure
):
    manager, plugin, tool, _ = tool_package
    staged = activate(tool_package)
    before = rows(manager.db, tool.mod_uid)
    manifest = (staged / ".dmm_manifest.json").read_bytes()
    original_save = DeploymentManifest.save

    def fail_empty(self, path):
        if not self.deployed_files:
            if failure == "interrupt":
                raise KeyboardInterrupt()
            raise OSError(failure, "injected manifest failure")
        return original_save(self, path)

    monkeypatch.setattr(DeploymentManifest, "save", fail_empty)
    error = KeyboardInterrupt if failure == "interrupt" else OSError
    with pytest.raises(error):
        manager.save_tool(replace(tool, deployment_strategy=ToolDeploymentStrategy.ISOLATED))
    assert (plugin.deployment_root / "loader.exe").read_text() == "old executable"
    assert (plugin.deployment_root / "companion.dat").read_text() == "old executable companion"
    assert (staged / ".dmm_manifest.json").read_bytes() == manifest
    assert rows(manager.db, tool.mod_uid) == before


@pytest.mark.parametrize("isolated", [False, True])
@pytest.mark.parametrize("explicit_status", [False, True])
def test_version_switch_preserves_activation_and_user_tool_settings(
    tool_package, isolated, explicit_status
):
    manager, plugin, tool, _ = tool_package
    if isolated:
        tool = replace(tool, deployment_strategy=ToolDeploymentStrategy.ISOLATED)
        manager.save_tool(tool)
    activate(tool_package)
    previous = manager.get_tool(plugin.game_id, tool.tool_id).to_dict()
    result = manager.set_active_version(
        plugin.game_id,
        tool.mod_uid,
        "Package",
        "new.zip",
        preserve_status=True,
        previous_status=ModStatus.ACTIVE_TOOL if explicit_status else None,
        previous_file="old.zip" if explicit_status else None,
    )
    staged = get_mod_staging_dir(plugin.game_id, tool.mod_uid, "Package")
    assert result["status"] == ModStatus.ACTIVE_TOOL
    assert (staged / "loader.exe").read_text() == "new executable"
    assert manager.db.get_local_file_status(plugin.game_id, "new.zip") == ModStatus.ACTIVE_TOOL
    assert manager.db.get_local_file_status(plugin.game_id, "old.zip") == ModStatus.DOWNLOADED
    assert manager.get_tool(plugin.game_id, tool.tool_id).to_dict() == previous
    assert (plugin.deployment_root / "loader.exe").exists() is not isolated
    assert (
        manager.db.get_mod_user_options(plugin.game_id)[f"{tool.mod_uid}_Package"][
            "active_file_name"
        ]
        == "new.zip"
    )


@pytest.mark.parametrize("isolated", [False, True])
@pytest.mark.parametrize("failure", [errno.EACCES, errno.ENOSPC, "interrupt"])
def test_failed_version_switch_restores_user_files_activation_and_configuration(
    tool_package, monkeypatch, isolated, failure
):
    manager, plugin, tool, _ = tool_package
    if isolated:
        manager.save_tool(replace(tool, deployment_strategy=ToolDeploymentStrategy.ISOLATED))
    staged = activate(tool_package)
    (staged / "user-settings.ini").write_text("user customization")
    before = rows(manager.db, tool.mod_uid)
    manifest = (staged / ".dmm_manifest.json").read_bytes()
    original_save = DeploymentManifest.save

    def fail_replacement(self, path):
        if self.file_name == "new.zip":
            if failure == "interrupt":
                raise KeyboardInterrupt()
            raise OSError(failure, "injected replacement failure")
        return original_save(self, path)

    monkeypatch.setattr(DeploymentManifest, "save", fail_replacement)
    error = KeyboardInterrupt if failure == "interrupt" else OSError
    with pytest.raises(error):
        manager.set_active_version(
            plugin.game_id,
            tool.mod_uid,
            "Package",
            "new.zip",
            preserve_status=True,
            previous_status=ModStatus.ACTIVE_TOOL,
            previous_file="old.zip",
        )
    assert (staged / "loader.exe").read_text() == "old executable"
    assert (staged / "user-settings.ini").read_text() == "user customization"
    assert (staged / ".dmm_manifest.json").read_bytes() == manifest
    assert rows(manager.db, tool.mod_uid) == before
    assert (plugin.deployment_root / "loader.exe").exists() is not isolated
    if not isolated:
        assert (plugin.deployment_root / "loader.exe").read_text() == "old executable"


def test_failed_deployment_restores_overwritten_game_file(tool_package, monkeypatch):
    manager, plugin, tool, _ = tool_package
    existing = plugin.deployment_root / "loader.exe"
    existing.write_text("original loader")
    original = SymlinkStrategy.deploy

    def fail_companion(self, source, destination, *args, **kwargs):
        if source.name == "companion.dat":
            raise PermissionError(errno.EACCES, "injected deployment failure")
        return original(self, source, destination, *args, **kwargs)

    monkeypatch.setattr(SymlinkStrategy, "deploy", fail_companion)
    with pytest.raises(PermissionError):
        manager.enable_mod(plugin.game_id, tool.mod_uid, "Package", "old.zip")
    assert existing.read_text() == "original loader"
    assert not existing.is_symlink()
    assert manager.db.get_local_file_status(plugin.game_id, "old.zip") == ModStatus.DOWNLOADED


def test_switching_to_isolated_restores_lower_active_tool_provider(tool_package):
    manager, plugin, tool, downloads = tool_package
    lower_uid = local_mod_identity(manager.db, plugin.game_id).mod_uid
    ordinary_uid = local_mod_identity(manager.db, plugin.game_id).mod_uid
    for uid, title, filename, member, content in (
        (lower_uid, "Lower", "lower.zip", "loader.exe", "lower loader"),
        (ordinary_uid, "Ordinary", "ordinary.zip", "ordinary.dat", "ordinary data"),
    ):
        manager.db.save_mod_metadata(plugin.game_id, uid, {"name": title})
        manager.db.save_local_file(plugin.game_id, uid, filename, ModStatus.DOWNLOADED)
        with zipfile.ZipFile(downloads / filename, "w") as archive:
            archive.writestr(member, content)
        if uid == lower_uid:
            manager.save_tool(replace(tool, tool_id="lower", mod_uid=uid, name=title))
        manager.enable_mod(plugin.game_id, uid, title, filename)
    activate(tool_package)
    assert (plugin.deployment_root / "loader.exe").read_text() == "old executable"
    manager.save_tool(replace(tool, deployment_strategy=ToolDeploymentStrategy.ISOLATED))
    assert (plugin.deployment_root / "loader.exe").read_text() == "lower loader"
    lower_stage = get_mod_staging_dir(plugin.game_id, lower_uid, "Lower")
    assert (plugin.deployment_root / "loader.exe").resolve() == lower_stage / "loader.exe"
    assert (plugin.deployment_root / "ordinary.dat").read_text() == "ordinary data"
    assert manager.db.get_local_file_status(plugin.game_id, "lower.zip") == ModStatus.ACTIVE_TOOL


def test_registration_database_failure_restores_deployment(tool_package, monkeypatch):
    manager, plugin, tool, _ = tool_package
    staged = activate(tool_package)
    manifest = (staged / ".dmm_manifest.json").read_bytes()
    before = rows(manager.db, tool.mod_uid)

    def fail_status(*args, **kwargs):
        raise OSError(errno.ENOSPC, "injected status failure")

    monkeypatch.setattr(manager.db, "update_local_file_status", fail_status)
    with pytest.raises(OSError):
        manager.save_tool(replace(tool, deployment_strategy=ToolDeploymentStrategy.ISOLATED))
    assert rows(manager.db, tool.mod_uid) == before
    assert (staged / ".dmm_manifest.json").read_bytes() == manifest
    assert (plugin.deployment_root / "loader.exe").read_text() == "old executable"


def test_caught_nested_deployment_failure_rolls_back_database_and_disk(tool_package, monkeypatch):
    from dunamodmanager.core.staging import deployment_transaction

    manager, plugin, tool, _ = tool_package
    staged = activate(tool_package)
    before = rows(manager.db, tool.mod_uid)
    manifest = (staged / ".dmm_manifest.json").read_bytes()
    original_status = manager.db.update_local_file_status

    def save_then_catch_failure(*args, **kwargs):
        original_status(*args, **kwargs)
        try:
            with deployment_transaction():
                raise PermissionError(errno.EACCES, "nested deployment failure")
        except PermissionError:
            pass

    monkeypatch.setattr(manager.db, "update_local_file_status", save_then_catch_failure)
    with pytest.raises(RuntimeError):
        manager.save_tool(replace(tool, deployment_strategy=ToolDeploymentStrategy.ISOLATED))
    assert rows(manager.db, tool.mod_uid) == before
    assert (staged / ".dmm_manifest.json").read_bytes() == manifest
    assert (plugin.deployment_root / "loader.exe").read_text() == "old executable"


def test_removing_last_isolated_registration_deploys_ordinary_package(tool_package):
    manager, plugin, tool, _ = tool_package
    manager.save_tool(replace(tool, deployment_strategy=ToolDeploymentStrategy.ISOLATED))
    activate(tool_package)
    assert manager.delete_tool(plugin.game_id, tool.tool_id)
    assert manager.get_tool(plugin.game_id, tool.tool_id) is None
    assert (plugin.deployment_root / "loader.exe").read_text() == "old executable"
    assert manager.db.get_local_file_status(plugin.game_id, "old.zip") == ModStatus.ENABLED


@pytest.mark.parametrize("isolated", [False, True])
def test_replacement_missing_required_executable_recovers_previous_version(tool_package, isolated):
    manager, plugin, tool, downloads = tool_package
    if isolated:
        manager.save_tool(replace(tool, deployment_strategy=ToolDeploymentStrategy.ISOLATED))
    staged = activate(tool_package)
    before = rows(manager.db, tool.mod_uid)
    with zipfile.ZipFile(downloads / "new.zip", "w") as archive:
        archive.writestr("unrelated.exe", "different entry point")
    with pytest.raises(FileNotFoundError):
        manager.set_active_version(
            plugin.game_id,
            tool.mod_uid,
            "Package",
            "new.zip",
            preserve_status=True,
            previous_status=ModStatus.ACTIVE_TOOL,
            previous_file="old.zip",
        )
    assert rows(manager.db, tool.mod_uid) == before
    assert (staged / "loader.exe").read_text() == "old executable"
    saved = manager.get_tool(plugin.game_id, tool.tool_id)
    resolved = manager.tool_runner_service.resolve_executable_path(
        saved, plugin.deployment_root, staged
    )
    assert resolved.read_text() == "old executable"


def test_registration_reconciliation_keeps_deployment_lock_through_status_write(
    tool_package, monkeypatch
):
    from concurrent.futures import ThreadPoolExecutor

    manager, plugin, tool, _ = tool_package
    activate(tool_package)
    original_status = manager.db.update_local_file_status
    observed = []

    def probe_lock():
        lock = manager._get_deployment_lock(plugin.game_id)
        acquired = lock.acquire(blocking=False)
        if acquired:
            lock.release()
        return acquired

    with ThreadPoolExecutor(max_workers=1) as worker:

        def status_with_contender(*args, **kwargs):
            observed.append(worker.submit(probe_lock).result(timeout=5))
            return original_status(*args, **kwargs)

        monkeypatch.setattr(manager.db, "update_local_file_status", status_with_contender)
        manager.save_tool(replace(tool, deployment_strategy=ToolDeploymentStrategy.ISOLATED))
    assert observed and not any(observed)
    assert (
        manager.get_tool(plugin.game_id, tool.tool_id).deployment_strategy
        == ToolDeploymentStrategy.ISOLATED
    )
    assert not (plugin.deployment_root / "loader.exe").exists()


def test_save_tool_validates_paths_and_rejects_traversal(tool_package):
    manager, plugin, tool, _ = tool_package
    with pytest.raises(ValueError, match="parent directories|normalized relative"):
        manager.save_tool(
            replace(
                tool,
                tool_id="bad_standalone",
                mod_uid=None,
                executable_path="../../../etc/passwd",
            )
        )
    with pytest.raises(ValueError, match="parent directories"):
        manager.save_tool(
            replace(
                tool,
                tool_id="bad_workdir",
                mod_uid=None,
                executable_path="/usr/bin/env",
                working_dir="../../../tmp",
            )
        )
    with pytest.raises(ValueError):
        manager.save_tool(replace(tool, executable_path="/abs/path/tool.exe"))
    assert manager.get_tool(plugin.game_id, "bad_standalone") is None
    assert manager.get_tool(plugin.game_id, "bad_workdir") is None


def test_isolated_tool_stage_without_deployment_root_stays_disabled(tool_package):
    manager, plugin, tool, _ = tool_package
    manager.save_tool(replace(tool, deployment_strategy=ToolDeploymentStrategy.ISOLATED))
    plugin.deployment_root = None
    manager.stage_mod(plugin.game_id, tool.mod_uid, "Package", "old.zip")
    staged = get_mod_staging_dir(plugin.game_id, tool.mod_uid, "Package")
    assert not (staged / ".dmm_manifest.json").exists()
    assert manager.db.get_local_file_status(plugin.game_id, "old.zip") == ModStatus.DISABLED


def test_set_active_version_disabled_isolated_tool_removes_manifest(tool_package):
    manager, plugin, tool, _ = tool_package
    activate(tool_package)
    manager.save_tool(replace(tool, deployment_strategy=ToolDeploymentStrategy.ISOLATED))
    manager.disable_mod(plugin.game_id, tool.mod_uid, "Package", "old.zip")

    manager.set_active_version(
        plugin.game_id,
        tool.mod_uid,
        "Package",
        "new.zip",
        previous_status=ModStatus.DISABLED,
    )
    staged_new = get_mod_staging_dir(plugin.game_id, tool.mod_uid, "Package", file_name="new.zip")
    assert manager.db.get_local_file_status(plugin.game_id, "new.zip") == ModStatus.DISABLED
    assert not (staged_new / ".dmm_manifest.json").exists()


def test_failed_version_commit_does_not_emit_success(tool_package, monkeypatch):
    from dunamodmanager.core.events import ModStatusChanged, event_bus

    manager, plugin, tool, _ = tool_package
    staged = activate(tool_package)
    events = []
    unsubscribe = event_bus.subscribe(ModStatusChanged, events.append)
    original_set_active = manager.db.set_active_file
    attempts = 0

    def fail_final_commit(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            raise OSError(errno.ENOSPC, "active selection commit failed")
        return original_set_active(*args, **kwargs)

    monkeypatch.setattr(manager.db, "set_active_file", fail_final_commit)
    try:
        with pytest.raises(OSError):
            manager.set_active_version(
                plugin.game_id,
                tool.mod_uid,
                "Package",
                "new.zip",
                preserve_status=True,
                previous_status=ModStatus.ACTIVE_TOOL,
                previous_file="old.zip",
            )
        assert attempts == 2
        assert events == []
        assert (staged / "loader.exe").read_text() == "old executable"
        monkeypatch.setattr(manager.db, "set_active_file", original_set_active)
        manager.set_active_version(
            plugin.game_id, tool.mod_uid, "Package", "new.zip", preserve_status=True
        )
        assert [event.new_status for event in events] == [ModStatus.ACTIVE_TOOL]
    finally:
        unsubscribe()
