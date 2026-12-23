"""Game-root argument expansion shared by manual tools and preparation hooks."""

from __future__ import annotations

import os
import shlex
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from dunamodmanager.core.models.enums import ToolRunnerType
from dunamodmanager.core.models.tool import Tool
from dunamodmanager.core.plugins.paths import find_proton_prefix

if TYPE_CHECKING:
    from dunamodmanager.core.plugins.base import BaseGamePlugin


def expand_tool_arguments(plugin: BaseGamePlugin, tool: Tool) -> Tool:
    """Expand explicit path tokens after tokenization without changing saved tools."""
    if not any(token in tool.command_args for token in ("{game_dir}", "{game_dir_windows}")):
        return tool
    args = shlex.split(tool.command_args)
    needs_windows = any("{game_dir_windows}" in arg for arg in args)
    if needs_windows or any("{game_dir}" in arg for arg in args):
        if not plugin.deployment_root:
            raise ValueError("Tool arguments require a game root")
        root = os.path.abspath(plugin.deployment_root)
        args = [arg.replace("{game_dir}", root) for arg in args]
        if needs_windows:
            if tool.runner_type != ToolRunnerType.PROTON:
                raise ValueError("Windows game-root arguments require a Proton tool")
            windows_root = _windows_path(plugin, Path(root))
            args = [arg.replace("{game_dir_windows}", windows_root) for arg in args]
    return replace(tool, command_args=shlex.join(args))


def _windows_path(plugin: BaseGamePlugin, root: Path) -> str:
    """Map through actual prefix drives; never assume Wine maps Z: to /."""
    prefix = find_proton_prefix(plugin, allow_simulation=False)
    if prefix is None:
        raise FileNotFoundError("Tool game-root conversion requires a Proton prefix")
    dosdevices = prefix / "dosdevices"
    if not dosdevices.is_dir():
        raise ValueError(f"Proton prefix at {prefix} is missing its dosdevices directory")
    candidates: list[tuple[int, str]] = []
    root_resolved = root.resolve()
    for drive in sorted(dosdevices.iterdir()):
        if (
            len(drive.name) != 2
            or drive.name[1] != ":"
            or drive.name[0].lower() not in "abcdefghijklmnopqrstuvwxyz"
        ):
            continue
        if not drive.is_symlink():
            continue
        try:
            mapped = drive.resolve()
        except OSError:
            continue
        if not mapped.is_dir():
            continue
        if root_resolved.is_relative_to(mapped):
            relative = root_resolved.relative_to(mapped)
            suffix = "\\".join(relative.parts)
            candidates.append((len(mapped.parts), drive.name.upper() + "\\" + suffix))
    if not candidates:
        raise ValueError("Game root is not mapped by any Proton prefix drive")
    return max(candidates, key=lambda candidate: candidate[0])[1]
