"""Domain model for registered modding tools."""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from typing import Any

from dunamodmanager.core.models.enums import (
    ToolDeploymentStrategy,
    ToolRunnerType,
    ToolSourceType,
)
from dunamodmanager.core.models.mod_identity import normalize_game_domain, normalize_mod_uid


@dataclass
class Tool:
    """Represents a registered modding tool or external utility."""

    tool_id: str
    game_id: str
    name: str
    executable_path: str
    mod_uid: str | None = None
    description: str = ""
    icon_name: str = "utilities-terminal-symbolic"
    working_dir: str | None = None
    command_args: str = ""
    runner_type: ToolRunnerType = ToolRunnerType.PROTON
    deployment_strategy: ToolDeploymentStrategy = ToolDeploymentStrategy.ISOLATED
    is_pre_launch: bool = False
    is_post_launch: bool = False
    auto_register: bool = False
    created_timestamp: int = 0
    updated_timestamp: int = 0

    def __post_init__(self) -> None:
        self.game_id = normalize_game_domain(self.game_id)
        if self.mod_uid is not None:
            self.mod_uid = normalize_mod_uid(self.mod_uid)
        now = int(time.time())
        if not self.created_timestamp:
            self.created_timestamp = now
        if not self.updated_timestamp:
            self.updated_timestamp = now

    @property
    def source_type(self) -> ToolSourceType:
        """Derives whether the tool is backed by an installed mod or is standalone."""
        return ToolSourceType.MOD_BACKED if self.mod_uid else ToolSourceType.STANDALONE

    @property
    def is_mod_backed(self) -> bool:
        """Returns True if the tool files are supplied by an installed mod."""
        return self.mod_uid is not None

    def to_dict(self) -> dict[str, Any]:
        """Serializes tool attributes to a dictionary."""
        return {
            "tool_id": self.tool_id,
            "game_id": self.game_id,
            "mod_uid": self.mod_uid,
            "name": self.name,
            "description": self.description,
            "icon_name": self.icon_name,
            "executable_path": self.executable_path,
            "working_dir": self.working_dir,
            "command_args": self.command_args,
            "runner_type": str(self.runner_type),
            "deployment_strategy": str(self.deployment_strategy),
            "is_pre_launch": self.is_pre_launch,
            "is_post_launch": self.is_post_launch,
            "created_timestamp": self.created_timestamp,
            "updated_timestamp": self.updated_timestamp,
            "source_type": str(self.source_type),
        }

    @classmethod
    def from_row(cls, row: sqlite3.Row | dict[str, Any]) -> Tool:
        """Constructs a Tool instance from a database row or dict."""
        d = dict(row)
        return cls(
            tool_id=str(d["tool_id"]),
            game_id=str(d["game_id"]),
            mod_uid=str(d["mod_uid"]) if d.get("mod_uid") is not None else None,
            name=str(d.get("name", "")),
            description=str(d.get("description", "") or ""),
            icon_name=str(
                d.get("icon_name", "utilities-terminal-symbolic") or "utilities-terminal-symbolic"
            ),
            executable_path=str(d.get("executable_path", "")),
            working_dir=str(d["working_dir"]) if d.get("working_dir") is not None else None,
            command_args=str(d.get("command_args", "") or ""),
            runner_type=ToolRunnerType(d.get("runner_type", ToolRunnerType.PROTON)),
            deployment_strategy=ToolDeploymentStrategy(
                d.get("deployment_strategy", ToolDeploymentStrategy.ISOLATED)
            ),
            is_pre_launch=bool(d.get("is_pre_launch", 0)),
            is_post_launch=bool(d.get("is_post_launch", 0)),
            created_timestamp=int(d.get("created_timestamp", 0) or 0),
            updated_timestamp=int(d.get("updated_timestamp", 0) or 0),
        )
