"""Unit tests for the pre-configured tools system and anti-false-positive filtering."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from dunamodmanager.core.models.enums import (
    ModStatus,
    ToolDeploymentStrategy,
    ToolRunnerType,
)
from dunamodmanager.core.models.tool import Tool
from dunamodmanager.core.models.tool_config import (
    PreconfiguredTool,
    ToolConfig,
    ToolMatchRule,
)
from dunamodmanager.core.services.mod_service import ModService
from dunamodmanager.core.services.tool_config_loader import (
    ToolConfigLoader,
    _deep_merge_tools_dict,
)
from dunamodmanager.core.services.tool_discovery_service import (
    ToolDiscoveryService,
    _is_exe_ignored,
)

pytestmark = pytest.mark.usefixtures("test_plugin")


@pytest.fixture
def library_db(isolated_db):
    return isolated_db


def test_tool_match_rule_and_preconfigured_tool_from_dict(library_db, register_test_mod):
    """Verify ToolMatchRule and PreconfiguredTool deserialize cleanly from dictionary."""
    data = {
        "id": "example_tool",
        "name": "ExampleTool SimpleGUI",
        "description": "Test Game Save Editor",
        "icon_name": "accessories-character-map-symbolic",
        "url": "https://example.com/example_tool",
        "match": {
            "mod_ids": ["101", "718"],
            "exe_names": ["ExampleTool.exe"],
            "archive_patterns": ["*ExampleTool*"],
        },
        "config": {
            "executable_path": "ExampleTool.exe",
            "runner_type": "proton",
            "deployment_strategy": "isolated",
            "command_args": "--gui",
            "is_pre_launch": False,
            "is_post_launch": False,
        },
        "auto_register": True,
    }

    tool = PreconfiguredTool.from_dict(data)
    assert tool.id == "example_tool"
    assert tool.name == "ExampleTool SimpleGUI"
    assert tool.description == "Test Game Save Editor"
    assert tool.icon_name == "accessories-character-map-symbolic"
    assert tool.url == "https://example.com/example_tool"
    assert tool.get_url("test_game") == "https://example.com/example_tool"
    assert tool.match.nexus_mod_ids == ["101", "718"]
    assert tool.match.exe_names == ["ExampleTool.exe"]
    assert tool.match.archive_patterns == ["*ExampleTool*"]
    assert tool.executable_path == "ExampleTool.exe"
    assert tool.runner_type == ToolRunnerType.PROTON
    assert tool.deployment_strategy == ToolDeploymentStrategy.ISOLATED
    assert tool.command_args == "--gui"
    assert tool.auto_register is True

    # Fallback to nexus URL if url is empty
    data["url"] = ""
    tool2 = PreconfiguredTool.from_dict(data)
    assert tool2.url == ""
    assert tool2.get_url("test_game") == "https://www.nexusmods.com/test_game/mods/101"


def test_deep_merge_tools_dict(library_db, register_test_mod):
    """Verify deep merge unions ignored lists and merges tools by id."""
    base = {
        "ignored": {
            "mod_ids": ["100"],
            "exe_names": ["unins000.exe", "crashreport.exe"],
        },
        "tools": [
            {
                "id": "tool_a",
                "name": "Tool A Base",
                "config": {"runner_type": "proton", "command_args": "-v"},
            }
        ],
    }

    override = {
        "ignored": {
            "mod_ids": ["200"],
            "exe_names": ["scc.exe"],
        },
        "tools": [
            {
                "id": "tool_a",
                "name": "Tool A Overridden",
                "config": {"command_args": "-v --debug"},
            },
            {
                "id": "tool_b",
                "name": "Tool B New",
                "config": {"runner_type": "native"},
            },
        ],
    }

    merged = _deep_merge_tools_dict(base, override)
    assert set(merged["ignored"]["mod_ids"]) == {"100", "200"}
    assert set(merged["ignored"]["exe_names"]) == {"unins000.exe", "crashreport.exe", "scc.exe"}

    tools = {t["id"]: t for t in merged["tools"]}
    assert len(tools) == 2
    assert tools["tool_a"]["name"] == "Tool A Overridden"
    assert tools["tool_a"]["config"]["runner_type"] == "proton"
    assert tools["tool_a"]["config"]["command_args"] == "-v --debug"
    assert tools["tool_b"]["name"] == "Tool B New"


def test_tool_config_loader_tiers(tmp_path: Path, library_db, register_test_mod):
    """Verify multi-tier loading: generic baseline + bundled game + user override."""
    bundled_dir = tmp_path / "bundled"
    user_dir = tmp_path / "user"

    # 1. Generic baseline
    (bundled_dir / "generic").mkdir(parents=True)
    (bundled_dir / "generic" / "tools.yaml").write_text(
        yaml.dump(
            {
                "ignored": {"exe_names": ["dxsetup.exe", "vcredist_x64.exe"]},
                "tools": [],
            }
        ),
        encoding="utf-8",
    )

    # 2. Bundled game config
    (bundled_dir / "test_game").mkdir(parents=True)
    (bundled_dir / "test_game" / "tools.yaml").write_text(
        yaml.dump(
            {
                "ignored": {
                    "mod_ids": ["1511"],
                    "exe_names": ["scc.exe"],
                },
                "tools": [
                    {
                        "id": "example_tool",
                        "name": "ExampleTool",
                        "match": {"mod_ids": ["101"]},
                        "config": {"runner_type": "proton", "deployment_strategy": "isolated"},
                        "auto_register": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # 3. User override
    (user_dir / "test_game").mkdir(parents=True)
    (user_dir / "test_game" / "tools.yaml").write_text(
        yaml.dump(
            {
                "ignored": {"mod_ids": ["9999"]},
                "tools": [
                    {
                        "id": "example_tool",
                        "name": "ExampleTool Custom Name",
                        "config": {"command_args": "--custom"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    loader = ToolConfigLoader(bundled_dir=bundled_dir, user_dir=user_dir)
    config = loader.load_config("test_game")

    assert "1511" in config.ignored_nexus_mod_ids
    assert "9999" in config.ignored_nexus_mod_ids
    assert "dxsetup.exe" in config.ignored_exe_names
    assert "scc.exe" in config.ignored_exe_names

    assert len(config.tools) == 1
    t = config.tools[0]
    assert t.id == "example_tool"
    assert t.name == "ExampleTool Custom Name"
    assert t.command_args == "--custom"
    assert t.auto_register is True

    # A display edit must never mutate the cached preset or the sparse override.
    t.name = "Unsaved display edit"
    assert loader.load_config("test_game").tools[0].name == "ExampleTool Custom Name"
    loader.clear_cache()
    assert loader.load_config("test_game").tools[0].name == "ExampleTool Custom Name"


def test_is_exe_ignored(library_db, register_test_mod):
    """Verify _is_exe_ignored handles exact matches and wildcards case-insensitively."""
    patterns = {"unins000.exe", "unitycrashhandler*.exe", "vcredist*.exe"}
    assert _is_exe_ignored("UNINS000.EXE", patterns) is True
    assert _is_exe_ignored("unitycrashhandler64.exe", patterns) is True
    assert _is_exe_ignored("UnityCrashHandler32.exe", patterns) is True
    assert _is_exe_ignored("vcredist_x64.exe", patterns) is True
    assert _is_exe_ignored("ExampleTool.exe", patterns) is False


def test_tool_discovery_blacklisted_mod_id(tmp_path: Path, library_db, register_test_mod):
    """Verify mods in ignored_nexus_mod_ids are never classified as tools."""
    staging_dir = tmp_path / "compiler_tool_1511"
    staging_dir.mkdir()
    (staging_dir / "scc.exe").write_text("binary", encoding="utf-8")

    mock_loader = MagicMock()
    mock_loader.load_config.return_value = ToolConfig(
        ignored_nexus_mod_ids={"1511"},
        ignored_exe_names={"scc.exe"},
        tools=[],
    )

    discovery = ToolDiscoveryService(config_loader=mock_loader, db=library_db)
    tools = discovery.discover_tools_in_staging(
        game_id="test_game",
        mod_uid=register_test_mod(library_db, "1511"),
        mod_name="compiler_tool",
        staging_dir=staging_dir,
    )
    assert tools == []


def test_tool_discovery_preconfigured_match(tmp_path: Path, library_db, register_test_mod):
    """Verify pre-configured tools match by mod_id or exe_name and return rich metadata."""
    staging_dir = tmp_path / "example_tool_101"
    staging_dir.mkdir()
    (staging_dir / "ExampleTool.exe").write_text("binary", encoding="utf-8")

    preconfigured = PreconfiguredTool(
        id="example_tool",
        name="ExampleTool SimpleGUI",
        description="Save Editor for Test Game",
        icon_name="accessories-character-map-symbolic",
        match=ToolMatchRule(nexus_mod_ids=["101"], exe_names=["ExampleTool.exe"]),
        executable_path="ExampleTool.exe",
        runner_type=ToolRunnerType.PROTON,
        deployment_strategy=ToolDeploymentStrategy.ISOLATED,
        command_args="--arg1",
        auto_register=True,
    )

    mock_loader = MagicMock()
    mock_loader.load_config.return_value = ToolConfig(
        ignored_nexus_mod_ids=set(),
        ignored_exe_names=set(),
        tools=[preconfigured],
    )

    discovery = ToolDiscoveryService(config_loader=mock_loader, db=library_db)
    tools = discovery.discover_tools_in_staging(
        game_id="test_game",
        mod_uid=register_test_mod(library_db, "101"),
        mod_name="ExampleTool",
        staging_dir=staging_dir,
    )

    assert len(tools) == 1
    t = tools[0]
    assert t.tool_id == f"{register_test_mod(library_db, '101')}_example_tool"
    assert t.name == "ExampleTool SimpleGUI"
    assert t.description == "Save Editor for Test Game"
    assert t.executable_path == "ExampleTool.exe"
    assert t.deployment_strategy == ToolDeploymentStrategy.ISOLATED
    assert t.auto_register is True


def test_tool_discovery_deployable_mod_guard(tmp_path: Path, library_db, register_test_mod):
    """Verify standard game mods with deployable assets are NOT classified as tools."""
    staging_dir = tmp_path / "compiler_tool_1511"
    staging_dir.mkdir()
    (staging_dir / "engine").mkdir()
    (staging_dir / "engine" / "scc.exe").write_text("binary", encoding="utf-8")

    mock_loader = MagicMock()
    mock_loader.load_config.return_value = ToolConfig()

    discovery = ToolDiscoveryService(config_loader=mock_loader, db=library_db)

    # 1. When has_deployable_files is True -> skipped completely!
    tools = discovery.discover_tools_in_staging(
        game_id="test_game",
        mod_uid=register_test_mod(library_db, "1511"),
        mod_name="compiler_tool",
        staging_dir=staging_dir,
        has_deployable_files=True,
    )
    assert tools == []

    # 2. When has_deployable_files is False (e.g. standalone tool) -> detected
    tools_isolated = discovery.discover_tools_in_staging(
        game_id="test_game",
        mod_uid=register_test_mod(library_db, "1511"),
        mod_name="compiler_tool",
        staging_dir=staging_dir,
        has_deployable_files=False,
    )
    assert len(tools_isolated) == 1
    assert tools_isolated[0].executable_path == "engine/scc.exe"


@pytest.mark.parametrize("provider_id", ["101", "102"])
def test_mod_service_stage_mod_only_auto_registers_verified_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, library_db, register_test_mod, provider_id
):
    """The same archive title and executable need the configured source identity."""
    mock_db = library_db
    mock_manager = MagicMock()

    # Mock config download dir
    mock_config = MagicMock()
    download_dir = tmp_path / "downloads"
    download_dir.mkdir()
    (download_dir / "example_tool.zip").write_text("archive")
    mock_config.get_game_download_dir.return_value = download_dir
    mock_manager.config = mock_config

    service = ModService(db=mock_db, manager=mock_manager)

    mock_manager.get_local_mods.return_value = []
    uid = register_test_mod(library_db, provider_id)
    mock_db.save_local_file("test_game", uid, "example_tool.zip", ModStatus.DOWNLOADED)

    # Supply real staged files while isolating archive extraction.
    def extract_tool(archive, game_name, mod_uid, title):
        from dunamodmanager.core.staging import get_mod_staging_dir

        directory = get_mod_staging_dir(game_name, mod_uid, title)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "ExampleTool.exe").write_bytes(b"MZtest")

    monkeypatch.setattr(
        "dunamodmanager.core.services.mod_service.extract_mod_to_staging",
        extract_tool,
    )
    monkeypatch.setattr(
        "dunamodmanager.core.services.mod_service.get_staged_file_name",
        lambda *a, **kw: None,
    )

    preset = PreconfiguredTool(
        id="example_tool",
        name="Configured Example Tool",
        match=ToolMatchRule(
            nexus_mod_ids=["101"], exe_names=["ExampleTool.exe"], archive_patterns=["*ExampleTool*"]
        ),
        command_args="--prepare",
        is_pre_launch=True,
        is_post_launch=True,
        auto_register=True,
    )
    loader = MagicMock()
    loader.load_config.return_value = ToolConfig(tools=[preset])
    discovery = ToolDiscoveryService(loader, library_db)
    discovered = []

    def discover(game_name, mod_uid, title, *, staging_dir):
        candidates = discovery.discover_tools_in_staging(
            "test_game", mod_uid, title, staging_dir, has_deployable_files=False
        )
        discovered[:] = candidates
        return candidates

    mock_manager.discover_candidate_tools_for_mod.side_effect = discover

    service.stage_mod(
        game_name="Test Game",
        mod_uid=uid,
        title="ExampleTool",
        file_name="example_tool.zip",
    )

    assert len(discovered) == 1
    candidate = discovered[0]
    assert candidate.executable_path == "ExampleTool.exe"
    saved = library_db.tools.list_tools("test_game")
    if provider_id == "101":
        assert len(saved) == 1 and saved[0].to_dict() == candidate.to_dict()
        assert candidate.auto_register
        assert candidate.name == preset.name
        assert candidate.command_args == "--prepare"
        assert candidate.is_pre_launch and candidate.is_post_launch
        assert (
            mock_db.get_local_file_status("test_game", "example_tool.zip") == ModStatus.ACTIVE_TOOL
        )
    else:
        assert saved == []
        assert candidate.name == "ExampleTool (ExampleTool)"
        assert candidate.command_args == ""
        assert not (candidate.auto_register or candidate.is_pre_launch or candidate.is_post_launch)
        assert mock_db.get_local_file_status("test_game", "example_tool.zip") == ModStatus.DISABLED


def test_tool_discovery_recommended_tools(library_db, register_test_mod):
    """Recommendations expose separate download and registration states."""
    mock_loader = MagicMock()
    rec_tool = PreconfiguredTool(
        id="tool_alpha",
        name="Tool Alpha",
        description="A great modding tool",
        match=ToolMatchRule(nexus_mod_ids=["501"], exe_names=["alpha.exe"]),
        executable_path="bin/alpha.exe",
    )
    mock_loader.load_config.return_value = ToolConfig(tools=[rec_tool])
    discovery = ToolDiscoveryService(config_loader=mock_loader, db=library_db)

    # 1. get_recommended_tools
    recs = discovery.get_recommended_tools("test_game")
    assert len(recs) == 1
    assert recs[0].id == "tool_alpha"

    state = discovery.create_detection_snapshot("test_game", [], []).state_for(rec_tool)
    assert not state.downloaded
    assert not state.staged
    assert not state.registered

    # A matching registration does not establish an available executable.
    reg_tool = Tool(
        tool_id="tool_alpha",
        game_id="test_game",
        name="Tool Alpha",
        executable_path="bin/alpha.exe",
    )
    state = discovery.create_detection_snapshot("test_game", [reg_tool], []).state_for(rec_tool)
    assert state.registered
    assert state.registrations == (reg_tool,)
    assert not state.runnable

    # Provider identity matches a custom registration of the same entry point.
    reg_tool2 = Tool(
        tool_id="other_tool",
        game_id="test_game",
        mod_uid=register_test_mod(library_db, "501"),
        name="Custom Name",
        executable_path="bin/alpha.exe",
    )
    state = discovery.create_detection_snapshot("test_game", [reg_tool2], []).state_for(rec_tool)
    assert state.registered
    assert state.registrations == (reg_tool2,)

    # A downloaded package remains unregistered and configurable.
    mod_summary = {"mod_uid": register_test_mod(library_db, "501"), "title": "Tool Alpha Mod"}
    state = discovery.create_detection_snapshot("test_game", [], [mod_summary]).state_for(rec_tool)
    assert state.downloaded
    assert not state.staged
    assert not state.registered
    assert not state.runnable


def test_tool_discovery_recommended_auto_hiding_and_restoring(library_db, register_test_mod):
    """Verify recommendations remain configurable until registration."""
    mock_loader = MagicMock()
    tool_a = PreconfiguredTool(
        id="tool_a",
        name="Tool A",
        match=ToolMatchRule(nexus_mod_ids=["100"], exe_names=["a.exe"]),
    )
    tool_b = PreconfiguredTool(
        id="tool_b",
        name="Tool B",
        match=ToolMatchRule(nexus_mod_ids=["200"], exe_names=["b.exe"]),
    )
    mock_loader.load_config.return_value = ToolConfig(tools=[tool_a, tool_b])
    discovery = ToolDiscoveryService(config_loader=mock_loader, db=library_db)

    # Initially neither is installed
    uninstalled = discovery.get_uninstalled_recommended_tools(
        "test_game", registered_tools=[], installed_mod_summaries=[]
    )
    assert len(uninstalled) == 2
    assert [t.id for t in uninstalled] == ["tool_a", "tool_b"]

    # Install Tool A (registered tool) -> Tool A is auto-hidden
    reg_a = Tool(
        tool_id="tool_a",
        game_id="test_game",
        name="Tool A",
        executable_path="a.exe",
    )
    uninstalled = discovery.get_uninstalled_recommended_tools(
        "test_game", registered_tools=[reg_a], installed_mod_summaries=[]
    )
    assert len(uninstalled) == 1
    assert uninstalled[0].id == "tool_b"

    # Download Tool B without registration -> Configure remains available
    mod_b = {"mod_uid": register_test_mod(library_db, "200"), "title": "Tool B Mod"}
    uninstalled = discovery.get_uninstalled_recommended_tools(
        "test_game", registered_tools=[reg_a], installed_mod_summaries=[mod_b]
    )
    assert [t.id for t in uninstalled] == ["tool_b"]

    # User removes Tool A -> Tool A is restored!
    uninstalled = discovery.get_uninstalled_recommended_tools(
        "test_game", registered_tools=[], installed_mod_summaries=[mod_b]
    )
    assert [t.id for t in uninstalled] == ["tool_a", "tool_b"]

    # User removes Tool B -> Tool B is restored too!
    uninstalled = discovery.get_uninstalled_recommended_tools(
        "test_game", registered_tools=[], installed_mod_summaries=[]
    )
    assert len(uninstalled) == 2
    assert [t.id for t in uninstalled] == ["tool_a", "tool_b"]
