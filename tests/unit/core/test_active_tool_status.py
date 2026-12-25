"""Unit tests for ModStatus.ACTIVE_TOOL lifecycle, scanner resolution, and status UI."""

from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.models.enums import (
    ModStatus,
    ToolDeploymentStrategy,
    ToolRunnerType,
    is_mod_dict_enabled,
)
from dunamodmanager.core.models.tool import Tool
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentManifest, DeploymentRecord
from dunamodmanager.core.services.local_mod_scanner import LocalModScanner
from tests.integration.identity_helpers import local_mod_identity


def test_mod_status_active_tool_enum_and_dict_helper():
    """Verify ACTIVE_TOOL enum value and detection in is_mod_dict_enabled."""
    assert ModStatus.ACTIVE_TOOL == "Active Tool"

    # Enabled helper checks
    assert is_mod_dict_enabled({"active_status": ModStatus.ACTIVE_TOOL}) is True
    assert is_mod_dict_enabled({"status": "1 Active Tool"}) is True
    assert is_mod_dict_enabled({"status": "Active Tool"}) is True
    assert is_mod_dict_enabled({"files": [{"status": ModStatus.ACTIVE_TOOL}]}) is True
    assert is_mod_dict_enabled({"active_status": ModStatus.DISABLED}) is False


@pytest.mark.gui
def test_mod_item_active_tool_properties():
    """Verify ModItem correctly exposes is_active_tool and is_staged."""
    from dunamodmanager.gui.models import ModItem

    item = ModItem(
        mod_uid="8d5699c8-8534-5c29-9f9f-17eb2662aae8",
        title="ExampleTool",
        active_status=ModStatus.ACTIVE_TOOL,
        status="Active Tool",
        active_file_name="example_tool.zip",
        files=[{"file_name": "example_tool.zip", "status": ModStatus.ACTIVE_TOOL}],
    )
    assert item.is_active_tool is True
    assert item.is_enabled is False
    assert item.is_staged is True
    assert item.is_disabled is False
    assert item.is_tool is True


@pytest.mark.gui
def test_status_cell_active_tool_state_machine_and_css():
    """Verify get_next_status and apply_status_css for ACTIVE_TOOL and isolated tools."""
    from gi.repository import Adw, Gtk

    from dunamodmanager.gui import symbolic_icons as icons
    from dunamodmanager.gui.models import ModItem
    from dunamodmanager.gui.views.status_cell import (
        bind_status_cell,
        get_next_status,
        setup_status_cell,
        unbind_status_cell,
    )

    # State machine transitions - Standard mod
    assert get_next_status(ModStatus.ACTIVE_TOOL) == ModStatus.DISABLED
    assert get_next_status(ModStatus.DISABLED, is_tool=False) == ModStatus.ENABLED

    # State machine transitions - Isolated tool (2 states)
    assert (
        get_next_status(ModStatus.ACTIVE_TOOL, is_tool=True, is_isolated=True)
        == ModStatus.DOWNLOADED
    )
    assert (
        get_next_status(ModStatus.DOWNLOADED, is_tool=True, is_isolated=True)
        == ModStatus.ACTIVE_TOOL
    )

    # State machine transitions - Game directory tool (3 states)
    assert (
        get_next_status(ModStatus.ACTIVE_TOOL, is_tool=True, is_isolated=False)
        == ModStatus.DISABLED
    )
    assert (
        get_next_status(ModStatus.DISABLED, is_tool=True, is_isolated=False)
        == ModStatus.ACTIVE_TOOL
    )

    factory = Gtk.SignalListItemFactory()
    list_item = Gtk.ListItem()
    item = ModItem(
        title="ExampleTool",
        active_status=ModStatus.ACTIVE_TOOL,
        active_file_name="tool.zip",
        files=[{"file_name": "tool.zip", "status": ModStatus.ACTIVE_TOOL}],
    )
    list_item.get_item = MagicMock(return_value=item)
    setup_status_cell(factory, list_item)
    bind_status_cell(factory, list_item)
    try:
        split_button = list_item.get_child().get_first_child()
        assert isinstance(split_button, Adw.SplitButton)
        status_icon = split_button.get_child()
        assert isinstance(status_icon, Gtk.Image)
        assert status_icon.get_icon_name() == icons.TERMINAL
        assert split_button.has_css_class("mod-status-active-tool")

        item.update_file_status("tool.zip", ModStatus.DISABLED)
        assert split_button.get_child() is status_icon
        assert status_icon.get_icon_name() == icons.DISABLED
        assert split_button.has_css_class("mod-status-disabled")
    finally:
        unbind_status_cell(factory, list_item)


def test_local_mod_scanner_resolves_active_tool_for_isolated_mod(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify LocalModScanner resolves ACTIVE_TOOL for isolated tools."""
    mock_db = MagicMock()
    scanner = LocalModScanner(mock_db)

    tool = Tool(
        tool_id="101_cat",
        game_id="test_game",
        mod_uid="8d5699c8-8534-5c29-9f9f-17eb2662aae8",
        name="ExampleTool",
        executable_path="ExampleTool.exe",
        runner_type=ToolRunnerType.PROTON,
        deployment_strategy=ToolDeploymentStrategy.ISOLATED,
    )

    staging_dir = tmp_path / "ExampleTool_101"
    staging_dir.mkdir()
    (staging_dir / ".dmm_staged").write_text("example_tool.zip", encoding="utf-8")
    (staging_dir / "ExampleTool.exe").write_text("fixture executable")

    monkeypatch.setattr(
        "dunamodmanager.core.services.local_mod_scanner.get_mod_staging_dir",
        lambda *a, **kw: staging_dir,
    )

    # 1. Isolated tool: Staged on disk with active manifest -> ACTIVE_TOOL
    DeploymentManifest(
        mod_uid=tool.mod_uid,
        file_name="example_tool.zip",
        deployed_files=[DeploymentRecord("ExampleTool.exe", "copy")],
    ).save(staging_dir / ".dmm_manifest.json")
    resolved = scanner._resolve_staging_and_status(
        game_name="Test Game",
        game_domain="test_game",
        mod_uid_str="8d5699c8-8534-5c29-9f9f-17eb2662aae8",
        title="ExampleTool",
        file_name="example_tool.zip",
        current_status=ModStatus.DOWNLOADED,
        staging_index=None,
        registered_tools=[tool],
    )
    assert resolved == ModStatus.ACTIVE_TOOL
    mock_db.update_local_file_status.assert_called_with(
        "test_game", "example_tool.zip", ModStatus.ACTIVE_TOOL
    )

    # 2. Isolated tool: staged on disk without manifest remains DISABLED
    (staging_dir / ".dmm_manifest.json").unlink()
    resolved_staged = scanner._resolve_staging_and_status(
        game_name="Test Game",
        game_domain="test_game",
        mod_uid_str="8d5699c8-8534-5c29-9f9f-17eb2662aae8",
        title="ExampleTool",
        file_name="example_tool.zip",
        current_status=ModStatus.DISABLED,
        staging_index=None,
        registered_tools=[tool],
    )
    assert resolved_staged == ModStatus.DISABLED

    # 3. Isolated tool: Not staged -> DOWNLOADED
    non_existent = tmp_path / "does_not_exist"
    monkeypatch.setattr(
        "dunamodmanager.core.services.local_mod_scanner.get_mod_staging_dir",
        lambda *a, **kw: non_existent,
    )
    resolved_unstaged = scanner._resolve_staging_and_status(
        game_name="Test Game",
        game_domain="test_game",
        mod_uid_str="8d5699c8-8534-5c29-9f9f-17eb2662aae8",
        title="ExampleTool",
        file_name="example_tool.zip",
        current_status=ModStatus.ACTIVE_TOOL,
        staging_index=None,
        registered_tools=[tool],
    )
    assert resolved_unstaged == ModStatus.DOWNLOADED

    # 4. Game directory tool: 3 states (DOWNLOADED, DISABLED, ACTIVE_TOOL/ENABLED)
    game_dir_tool = Tool(
        tool_id="synthetic_tool",
        game_id="test_game",
        mod_uid="9843189b-edb8-51dc-be40-602089fb1754",
        name="Example Launcher",
        executable_path="bin/x64/launcher.exe",
        runner_type=ToolRunnerType.NATIVE,
        deployment_strategy=ToolDeploymentStrategy.GAME_DIRECTORY,
    )
    (staging_dir / ".dmm_staged").write_text("launcher.zip", encoding="utf-8")
    monkeypatch.setattr(
        "dunamodmanager.core.services.local_mod_scanner.get_mod_staging_dir",
        lambda *a, **kw: staging_dir,
    )
    resolved_game_tool_disabled = scanner._resolve_staging_and_status(
        game_name="Test Game",
        game_domain="test_game",
        mod_uid_str="9843189b-edb8-51dc-be40-602089fb1754",
        title="Example Launcher",
        file_name="launcher.zip",
        current_status=ModStatus.DISABLED,
        staging_index=None,
        registered_tools=[game_dir_tool],
    )
    assert resolved_game_tool_disabled == ModStatus.DISABLED


def test_local_mod_scanner_resolves_active_tool_for_game_directory_mod(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify LocalModScanner resolves ACTIVE_TOOL for game_directory tools when deployed."""
    mock_db = MagicMock()
    scanner = LocalModScanner(mock_db)

    tool = Tool(
        tool_id="1511_scc",
        game_id="test_game",
        mod_uid="86cbd242-da56-5c14-91ce-4ee3a107d035",
        name="compiler_tool",
        executable_path="scc.exe",
        runner_type=ToolRunnerType.PROTON,
        deployment_strategy=ToolDeploymentStrategy.GAME_DIRECTORY,
    )

    staging_dir = tmp_path / "compiler_tool_1511"
    staging_dir.mkdir()
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    (staging_dir / "scc.exe").write_text("fixture executable")
    (game_dir / "scc.exe").symlink_to(staging_dir / "scc.exe")
    DeploymentManifest(
        mod_uid=tool.mod_uid,
        file_name="compiler_tool.zip",
        deployed_files=[DeploymentRecord("scc.exe", "symlink")],
    ).save(staging_dir / ".dmm_manifest.json")
    monkeypatch.setattr(
        "dunamodmanager.core.services.local_mod_scanner.plugin_registry.get_plugin",
        lambda _: BaseGamePlugin(
            game_id="test_game",
            domain_name="test_game",
            display_name="Test Game",
            deployment_root=game_dir,
        ),
    )
    (staging_dir / ".dmm_staged").write_text("compiler_tool.zip", encoding="utf-8")

    monkeypatch.setattr(
        "dunamodmanager.core.services.local_mod_scanner.get_mod_staging_dir",
        lambda *a, **kw: staging_dir,
    )

    resolved = scanner._resolve_staging_and_status(
        game_name="Test Game",
        game_domain="test_game",
        mod_uid_str="86cbd242-da56-5c14-91ce-4ee3a107d035",
        title="compiler_tool",
        file_name="compiler_tool.zip",
        current_status=ModStatus.DOWNLOADED,
        staging_index=None,
        registered_tools=[tool],
    )
    assert resolved == ModStatus.ACTIVE_TOOL


def test_local_mod_scanner_finalizes_disabled_file_when_no_enabled():
    """Verify LocalModScanner selects disabled file as active when only disabled exist."""
    mock_db = MagicMock()
    scanner = LocalModScanner(mock_db)
    mods_by_id = {
        "mod1": {
            "mod_uid": "a43cdf6a-33d0-569d-99b6-776ca885e1cf",
            "title": "Test Mod",
            "files": [
                {"file_name": "mod_optional.zip", "status": ModStatus.DOWNLOADED},
                {"file_name": "mod_main.zip", "status": ModStatus.DISABLED},
            ],
        }
    }
    result = scanner._finalize_mod_groups(
        mods_by_id=mods_by_id,
        game_domain="test_game",
        all_tags_map={},
        ignored_updates_map=set(),
    )
    assert result[0]["active_file_name"] == "mod_main.zip"
    mock_db.set_active_file.assert_called_with(
        "test_game", "a43cdf6a-33d0-569d-99b6-776ca885e1cf", "Test Mod", "mod_main.zip"
    )


@pytest.mark.parametrize("missing", ["manifest", "deployed_executable", "isolated_executable"])
def test_library_scan_keeps_mixed_package_disabled_when_required_tool_is_missing(
    isolated_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str
):
    db = isolated_db
    uid = local_mod_identity(db, "test_game").mod_uid
    db.save_mod_metadata("test_game", uid, {"name": "Package"})
    db.save_local_file("test_game", uid, "package.zip", ModStatus.ACTIVE_TOOL)
    db.set_active_file("test_game", uid, "Package", "package.zip")
    staging_root = tmp_path / "staging"
    staging = staging_root / f"Package_{uid}"
    staging.mkdir(parents=True)
    game = tmp_path / "game"
    game.mkdir()
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    (downloads / "package.zip").write_bytes(b"registered archive")
    (staging / ".dmm_staged").write_text("package.zip")
    (staging / "loader.exe").write_text("loader executable")
    (staging / "editor.exe").write_text("editor executable")
    (game / "loader.exe").symlink_to(staging / "loader.exe")
    DeploymentManifest(
        mod_uid=uid,
        file_name="package.zip",
        deployed_files=[DeploymentRecord("loader.exe", "symlink")],
    ).save(staging / ".dmm_manifest.json")
    tool = Tool(
        tool_id="loader",
        game_id="test_game",
        mod_uid=uid,
        name="Loader",
        executable_path="loader.exe",
        deployment_strategy=ToolDeploymentStrategy.GAME_DIRECTORY,
    )
    db.tools.save_tool(tool)
    # Sorting this entry last exposed the former one-registration-per-package map.
    db.tools.save_tool(
        replace(
            tool,
            tool_id="editor",
            name="Z Editor",
            executable_path="editor.exe",
            deployment_strategy=ToolDeploymentStrategy.ISOLATED,
        )
    )
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game,
    )
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _: staging_root)
    monkeypatch.setattr(config, "staging_root", staging_root)
    monkeypatch.setattr(config, "get_game_download_dir", lambda _: downloads)
    monkeypatch.setattr(
        "dunamodmanager.core.services.local_mod_scanner.plugin_registry.get_plugin",
        lambda _: plugin,
    )
    monkeypatch.setattr(
        "dunamodmanager.core.services.local_mod_scanner.plugin_registry.find_plugin",
        lambda _: plugin,
    )
    scanner = LocalModScanner(db)
    active = scanner.get_local_mods("test_game")
    assert len(active) == 1
    assert active[0]["active_status"] == ModStatus.ACTIVE_TOOL
    assert active[0]["is_isolated_tool"] is False
    assert active[0]["tool_strategy"] == ToolDeploymentStrategy.GAME_DIRECTORY

    missing_path = {
        "manifest": staging / ".dmm_manifest.json",
        "deployed_executable": game / "loader.exe",
        "isolated_executable": staging / "editor.exe",
    }[missing]
    missing_path.unlink()
    disabled = scanner.get_local_mods("test_game")
    assert len(disabled) == 1
    assert disabled[0]["active_status"] == ModStatus.DISABLED
    assert disabled[0]["is_isolated_tool"] is False
    assert db.get_local_file_status("test_game", "package.zip") == ModStatus.DISABLED
