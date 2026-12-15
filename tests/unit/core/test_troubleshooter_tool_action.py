"""Unit tests for LAUNCH_TOOL resolution actions in the troubleshooting subsystem."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.db import DatabaseManager
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.tool import Tool
from dunamodmanager.core.services.tool_config_loader import ToolConfigLoader
from dunamodmanager.core.troubleshooting.engine import TroubleshootingEngine
from dunamodmanager.core.troubleshooting.models import (
    ResolutionAction,
    ResolutionActionType,
)


def test_resolution_action_launch_tool_factory() -> None:
    action = ResolutionAction.launch_tool(
        tool_id="test_compiler",
        label="Run Test Compiler",
        description="Recompile scripts",
        fallback_url="https://www.nexusmods.com/test_game/mods/1511",
        fallback_name="Test Compiler",
    )

    assert action.action_type == ResolutionActionType.LAUNCH_TOOL
    assert action.target == "test_compiler"
    assert action.label == "Run Test Compiler"
    assert action.description == "Recompile scripts"
    assert action.url == "https://www.nexusmods.com/test_game/mods/1511"
    assert action.payload.get("tool_id") == "test_compiler"

    # Test serialization round-trip
    d = action.to_dict()
    restored = ResolutionAction.from_dict(d)
    assert restored.action_type == ResolutionActionType.LAUNCH_TOOL
    assert restored.target == "test_compiler"
    assert restored.label == "Run Test Compiler"


def test_troubleshooting_engine_execute_launch_tool() -> None:
    engine = TroubleshootingEngine()

    mock_context = MagicMock()
    mock_context.game_id = "test_game"
    mock_manager = MagicMock()
    mock_context.manager = mock_manager

    fake_proc = MagicMock()
    fake_proc.pid = 12345
    mock_manager.launch_tool.return_value = fake_proc
    mock_manager.resolve_registered_tool.return_value = SimpleNamespace(
        tool_id="test_archive_test_tool", name="Test Tool"
    )

    action = ResolutionAction.launch_tool("test_tool", label="Open Test Tool")
    result = engine.execute_resolution_action(action, mock_context)

    assert result["success"] is True
    assert result["tool_id"] == "test_archive_test_tool"
    assert result["pid"] == 12345
    mock_manager.resolve_registered_tool.assert_called_once_with("test_game", "test_tool")
    mock_manager.launch_tool.assert_called_once_with("test_game", "test_archive_test_tool")


def test_troubleshooting_engine_execute_launch_tool_error() -> None:
    engine = TroubleshootingEngine()

    mock_context = MagicMock()
    mock_context.game_id = "test_game"
    mock_manager = MagicMock()
    mock_context.manager = mock_manager
    mock_manager.resolve_registered_tool.return_value = None

    action = ResolutionAction.launch_tool("test_tool", label="Open Test Tool")
    result = engine.execute_resolution_action(action, mock_context)

    assert result["success"] is False
    assert result["unregistered_tool"] is True
    assert "not registered" in result["error"]
    mock_manager.launch_tool.assert_not_called()


def test_resolve_saved_tool_by_preset_preserves_exact_ids_and_refuses_ambiguity(
    tmp_path, request: pytest.FixtureRequest
) -> None:
    game_id = "test_game"
    plugin = tmp_path / game_id
    plugin.mkdir()
    (plugin / "tools.yaml").write_text(
        "tools:\n  - id: test_tool\n    name: Test Tool\n    match: {exe_names: [utility.exe]}\n",
        encoding="utf-8",
    )
    db = DatabaseManager(tmp_path / "library.sqlite")
    request.addfinalizer(db.close)
    manager = ModManager(db=db)
    request.addfinalizer(manager.close)
    manager.tool_discovery_service.config_loader = ToolConfigLoader(user_dir=tmp_path)

    assert manager.resolve_registered_tool(game_id, "test_tool") is None
    for number in (1, 2):
        tool = Tool(
            tool_id=f"saved_{number}",
            game_id=game_id,
            name=f"Test Tool {number}",
            executable_path=str(tmp_path / str(number) / "utility.exe"),
        )
        db.tools.save_tool(tool)
        if number == 1:
            assert manager.resolve_registered_tool(game_id, "test_tool") == tool
    with pytest.raises(ValueError, match="Multiple registrations"):
        manager.resolve_registered_tool(game_id, "test_tool")
    assert manager.resolve_registered_tool(game_id, "saved_2") == tool
