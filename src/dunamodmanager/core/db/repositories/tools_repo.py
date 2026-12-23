"""Repository for persisting and querying registered modding tools."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

from dunamodmanager.core.models.tool import Tool
from dunamodmanager.core.parser import get_game_domain


def _resolve_game_key(game_id: str) -> str:
    """Resolve a game identifier or display name to its normalized domain key."""
    from dunamodmanager.core.plugins.registry import plugin_registry

    plugin = plugin_registry.find_plugin(game_id)
    if plugin is not None and plugin.domain_name:
        return plugin.domain_name
    return get_game_domain(game_id) or game_id.strip().lower()


if TYPE_CHECKING:
    from dunamodmanager.core.db.connection import ConnectionManager

logger = logging.getLogger(__name__)


class ToolsRepository:
    """Handles CRUD operations for registered modding tools."""

    def __init__(self, connection_mgr: ConnectionManager) -> None:
        self.conn_mgr = connection_mgr

    def save_tool(self, tool: Tool) -> None:
        """Saves or updates a tool registration."""
        norm_game = _resolve_game_key(tool.game_id)
        now = int(time.time())
        tool.updated_timestamp = now
        if not tool.created_timestamp:
            tool.created_timestamp = now

        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO registered_tools (
                    tool_id, game_id, mod_uid, name, description, icon_name,
                    executable_path, working_dir, command_args, runner_type,
                    deployment_strategy, is_pre_launch, is_post_launch,
                    created_timestamp, updated_timestamp
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tool.tool_id,
                    norm_game,
                    tool.mod_uid,
                    tool.name,
                    tool.description,
                    tool.icon_name,
                    tool.executable_path,
                    tool.working_dir,
                    tool.command_args,
                    str(tool.runner_type),
                    str(tool.deployment_strategy),
                    1 if tool.is_pre_launch else 0,
                    1 if tool.is_post_launch else 0,
                    tool.created_timestamp,
                    tool.updated_timestamp,
                ),
            )
        logger.debug("Saved tool %s (%s) for game %s", tool.name, tool.tool_id, norm_game)

    def get_tool(self, game_id: str, tool_id: str) -> Tool | None:
        """Retrieves a single tool by its identifier."""
        norm_game = _resolve_game_key(game_id)
        with self.conn_mgr.get_connection() as conn:
            cursor = conn.execute(
                """
                SELECT * FROM registered_tools
                WHERE game_id = ? AND tool_id = ?
                """,
                (norm_game, tool_id),
            )
            row = cursor.fetchone()
            if row:
                return Tool.from_row(row)
        return None

    def list_tools(self, game_id: str) -> list[Tool]:
        """Lists all registered tools for a given game."""
        norm_game = _resolve_game_key(game_id)
        with self.conn_mgr.get_connection() as conn:
            cursor = conn.execute(
                """
                SELECT * FROM registered_tools
                WHERE game_id = ?
                ORDER BY name COLLATE NOCASE ASC
                """,
                (norm_game,),
            )
            rows = cursor.fetchall()
            return [Tool.from_row(row) for row in rows]

    def delete_tool(self, game_id: str, tool_id: str) -> bool:
        """Deletes a tool registration by identifier. Returns True if deleted."""
        norm_game = _resolve_game_key(game_id)
        with self.conn_mgr.get_connection() as conn:
            cursor = conn.execute(
                """
                DELETE FROM registered_tools
                WHERE game_id = ? AND tool_id = ?
                """,
                (norm_game, tool_id),
            )
            deleted = cursor.rowcount > 0
        if deleted:
            logger.debug("Deleted tool %s for game %s", tool_id, norm_game)
        return deleted

    def get_tools_for_mod(self, game_id: str, mod_uid: str) -> list[Tool]:
        """Returns all tools associated with a specific mod."""
        norm_game = _resolve_game_key(game_id)
        with self.conn_mgr.get_connection() as conn:
            cursor = conn.execute(
                """
                SELECT * FROM registered_tools
                WHERE game_id = ? AND mod_uid = ?
                ORDER BY name COLLATE NOCASE ASC
                """,
                (norm_game, mod_uid),
            )
            rows = cursor.fetchall()
            return [Tool.from_row(row) for row in rows]

    def get_pre_launch_tools(self, game_id: str) -> list[Tool]:
        """Returns all tools configured to run before game launch."""
        norm_game = _resolve_game_key(game_id)
        with self.conn_mgr.get_connection() as conn:
            cursor = conn.execute(
                """
                SELECT * FROM registered_tools
                WHERE game_id = ? AND is_pre_launch = 1
                ORDER BY name COLLATE NOCASE ASC
                """,
                (norm_game,),
            )
            rows = cursor.fetchall()
            return [Tool.from_row(row) for row in rows]

    def get_post_launch_tools(self, game_id: str) -> list[Tool]:
        """Returns all tools configured to run after game exit."""
        norm_game = _resolve_game_key(game_id)
        with self.conn_mgr.get_connection() as conn:
            cursor = conn.execute(
                """
                SELECT * FROM registered_tools
                WHERE game_id = ? AND is_post_launch = 1
                ORDER BY name COLLATE NOCASE ASC
                """,
                (norm_game,),
            )
            rows = cursor.fetchall()
            return [Tool.from_row(row) for row in rows]
