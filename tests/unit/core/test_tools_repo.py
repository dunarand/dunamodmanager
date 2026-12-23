"""Unit tests for ToolsRepository CRUD, mod linking, and query methods."""

import sqlite3

import pytest

from dunamodmanager.core.models.enums import ToolDeploymentStrategy, ToolRunnerType, ToolSourceType
from dunamodmanager.core.models.tool import Tool
from tests.unit.identity_support import seed_identity


def test_tools_repo_crud_and_queries(isolated_db) -> None:
    conn_mgr = isolated_db.conn_mgr
    repo = isolated_db.tools

    # 1. Initially empty
    assert repo.list_tools("test_game") == []
    assert repo.get_tool("test_game", "example_tool") is None

    # 2. Save standalone tool
    tool_standalone = Tool(
        tool_id="example_tool",
        game_id="test_game",
        mod_uid=None,
        name="ExampleTool Save Editor",
        description="Test Game save editor",
        executable_path="/opt/example_tool/ExampleTool-SimpleGUI.exe",
        working_dir="/opt/example_tool",
        command_args="--test",
        runner_type=ToolRunnerType.PROTON,
        deployment_strategy=ToolDeploymentStrategy.ISOLATED,
        is_pre_launch=False,
        is_post_launch=False,
    )
    repo.save_tool(tool_standalone)

    # 3. Retrieve and verify properties
    retrieved = repo.get_tool("test_game", "example_tool")
    assert retrieved is not None
    assert retrieved.name == "ExampleTool Save Editor"
    assert retrieved.runner_type == ToolRunnerType.PROTON
    assert retrieved.deployment_strategy == ToolDeploymentStrategy.ISOLATED
    assert retrieved.source_type == ToolSourceType.STANDALONE
    assert not retrieved.is_mod_backed

    # 4. Insert mod in mod_metadata, then save mod-backed pre-launch tool
    with conn_mgr.get_connection() as conn:
        seed_identity(conn, "86cbd242-da56-5c14-91ce-4ee3a107d035", "test_game")
        conn.execute(
            """
            INSERT INTO mod_metadata (game_id, mod_uid, name, version)
            VALUES (?, ?, ?, ?)
            """,
            ("test_game", "86cbd242-da56-5c14-91ce-4ee3a107d035", "CompilerTool", "0.5.0"),
        )

    tool_mod_backed = Tool(
        tool_id="compiler_tool_compiler",
        game_id="test_game",
        mod_uid="86cbd242-da56-5c14-91ce-4ee3a107d035",
        name="CompilerTool Compiler",
        description="Compiles swift scripts for Test Game",
        executable_path="engine/tools/scc.exe",
        working_dir=None,
        command_args="-compile",
        runner_type=ToolRunnerType.PROTON,
        deployment_strategy=ToolDeploymentStrategy.GAME_DIRECTORY,
        is_pre_launch=True,
        is_post_launch=False,
    )
    repo.save_tool(tool_mod_backed)

    # 5. List tools for game
    all_tools = repo.list_tools("test_game")
    assert len(all_tools) == 2
    assert {tool.tool_id for tool in all_tools} == {"example_tool", "compiler_tool_compiler"}

    # 6. Query by mod_uid
    mod_tools = repo.get_tools_for_mod("test_game", "86cbd242-da56-5c14-91ce-4ee3a107d035")
    assert len(mod_tools) == 1
    assert mod_tools[0].tool_id == "compiler_tool_compiler"
    assert mod_tools[0].source_type == ToolSourceType.MOD_BACKED
    assert mod_tools[0].is_mod_backed

    # 7. Query pre-launch tools
    pre_launch = repo.get_pre_launch_tools("test_game")
    assert len(pre_launch) == 1
    assert pre_launch[0].tool_id == "compiler_tool_compiler"

    # 8. Delete tool
    assert repo.delete_tool("test_game", "example_tool") is True
    assert repo.get_tool("test_game", "example_tool") is None
    assert len(repo.list_tools("test_game")) == 1

    # 9. Delete non-existent tool
    assert repo.delete_tool("test_game", "non_existent") is False

    # 10. Foreign key ON DELETE CASCADE test
    with conn_mgr.get_connection() as conn:
        seed_identity(conn, "86cbd242-da56-5c14-91ce-4ee3a107d035", "test_game")
        conn.execute(
            "DELETE FROM mod_metadata WHERE game_id = ? AND mod_uid = ?",
            ("test_game", "86cbd242-da56-5c14-91ce-4ee3a107d035"),
        )
    assert repo.get_tool("test_game", "compiler_tool_compiler") is not None
    isolated_db.delete_mod("test_game", "86cbd242-da56-5c14-91ce-4ee3a107d035")
    assert repo.list_tools("test_game") == []


@pytest.mark.parametrize("field", ["runner_type", "deployment_strategy"])
def test_tools_repo_rejects_invalid_persisted_enum(isolated_db, field):
    repo = isolated_db.tools
    tool = Tool(tool_id="test_tool", game_id="test_game", name="Tool", executable_path="tool.exe")
    repo.save_tool(tool)
    assert repo.get_tool("test_game", tool.tool_id) is not None
    with isolated_db.get_connection() as conn:
        conn.execute(
            f"UPDATE registered_tools SET {field} = ? WHERE game_id = ? AND tool_id = ?",
            ("unknown", tool.game_id, tool.tool_id),
        )

    with pytest.raises(ValueError, match="unknown"):
        repo.get_tool(tool.game_id, tool.tool_id)


def test_tools_repo_rejects_mod_uid_from_another_game(isolated_db):
    mod_uid = "86cbd242-da56-5c14-91ce-4ee3a107d035"
    seed_identity(isolated_db, mod_uid, "other_game")
    repo = isolated_db.tools
    tool = Tool(
        tool_id="test_tool",
        game_id="test_game",
        mod_uid=mod_uid,
        name="Tool",
        executable_path="tool.exe",
    )
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        repo.save_tool(tool)
    assert repo.list_tools("test_game") == []


def test_tool_registrations_with_same_id_are_game_scoped(isolated_db):
    repo = isolated_db.tools
    for game in ("test_game", "other_game"):
        repo.save_tool(
            Tool(
                tool_id="shared",
                game_id=game,
                name=game,
                executable_path="tool.exe",
                is_pre_launch=True,
            )
        )

    assert [tool.name for tool in repo.get_pre_launch_tools("test_game")] == ["test_game"]
    assert repo.delete_tool("test_game", "shared")
    assert repo.list_tools("test_game") == []
    assert [tool.name for tool in repo.list_tools("other_game")] == ["other_game"]


def test_tools_repo_normalizes_game_id_on_queries(isolated_db, monkeypatch):
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.registry import plugin_registry

    plugin = BaseGamePlugin(game_id="Test Game", domain_name="test_game", display_name="Test Game")
    monkeypatch.setattr(
        plugin_registry,
        "find_plugin",
        lambda gid: plugin if gid in ("Test Game", "test_game") else None,
    )
    repo = isolated_db.tools
    repo.save_tool(
        Tool(
            tool_id="loader",
            game_id="test_game",
            name="Loader",
            executable_path="/opt/loader",
            is_pre_launch=True,
            is_post_launch=True,
        )
    )
    assert repo.get_tool("Test Game", "loader") is not None
    assert repo.get_tool("test_game", "loader") is not None
    assert [t.tool_id for t in repo.list_tools("Test Game")] == ["loader"]
    assert [t.tool_id for t in repo.get_pre_launch_tools("Test Game")] == ["loader"]
    assert [t.tool_id for t in repo.get_post_launch_tools("Test Game")] == ["loader"]
    assert repo.delete_tool("Test Game", "loader") is True
    assert repo.list_tools("test_game") == []
