"""Service for executing and managing modding tools across Proton and Native runtimes."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shlex
import subprocess
from collections.abc import Callable, Iterator
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING

from dunamodmanager.core.events import ToolProcessChanged, event_bus
from dunamodmanager.core.models.process_execution import ProcessSnapshot
from dunamodmanager.core.models.tool_readiness import ExecutionReadiness, inspect_executable
from dunamodmanager.core.services.proton.execution import ProtonExecutionService

if TYPE_CHECKING:
    from dunamodmanager.core.plugins.base import BaseGamePlugin

from dunamodmanager.core.models.enums import ToolDeploymentStrategy, ToolRunnerType
from dunamodmanager.core.models.tool import Tool
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.core.plugins.models import DeploymentManifest, validate_manifest_rel_path
from dunamodmanager.core.services.steam.vdf import _iter_vdf_tokens
from dunamodmanager.core.utils.fs import compute_file_sha256

logger = logging.getLogger(__name__)


def _steam_library_paths(steam_root: Path) -> Iterator[Path]:
    vdf_path = steam_root / "steamapps" / "libraryfolders.vdf"
    try:
        content = vdf_path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return
    except OSError as exc:
        logger.debug("Could not read Steam libraries from %s: %s", vdf_path, exc)
        return

    sections: list[str] = []
    key: str | None = None
    for value, opening, closing in _iter_vdf_tokens(content):
        if opening:
            sections.append(key or "")
            key = None
        elif closing:
            if not sections:
                return
            sections.pop()
            key = None
        elif value is not None:
            if key is None:
                key = value.lower()
                continue
            if sections[:1] == ["libraryfolders"] and (
                (len(sections) == 2 and sections[1].isdigit() and key == "path")
                or (len(sections) == 1 and key.isdigit())
            ):
                library = Path(value)
                if library.is_absolute():
                    yield library
            key = None


class ToolRunnerService:
    """Orchestrates environment discovery, log capture, and execution of modding tools."""

    def __init__(self) -> None:
        self.proton_service = ProtonExecutionService()

    @staticmethod
    def process_key(game_id: str, tool_id: str) -> str:
        from dunamodmanager.core.plugins.registry import plugin_registry

        plugin = plugin_registry.find_plugin(game_id)
        norm_game = (
            plugin.domain_name
            if plugin is not None and plugin.domain_name
            else get_game_domain(game_id) or game_id.strip().lower()
        )
        return json.dumps([norm_game, tool_id], separators=(",", ":"))

    def get_process_state(self, game_id: str, tool_id: str) -> ProcessSnapshot | None:
        return self.proton_service.process_service.snapshot(self.process_key(game_id, tool_id))

    def wait_for_tool(
        self, game_id: str, tool_id: str, timeout: float | None = None
    ) -> ProcessSnapshot:
        """Wait on a worker for exit and output capture; event delivery is asynchronous."""
        return self.proton_service.process_service.wait(self.process_key(game_id, tool_id), timeout)

    def close(self, *, terminate: bool = False) -> None:
        """Reject launches and optionally signal only owned direct processes/wrappers."""
        self.proton_service.process_service.close(terminate=terminate)

    @staticmethod
    def get_tool_log_dir() -> Path:
        """Returns the directory where individual tool execution logs are stored."""
        from dunamodmanager.core.config import config

        log_dir = config.logs_dir / "tools"
        return log_dir

    @classmethod
    def get_tool_log_path(cls, game_id: str, tool_id: str) -> Path:
        """Returns the path to a tool's log file."""
        identity = cls.process_key(game_id, tool_id).encode("utf-8")
        return cls.get_tool_log_dir() / f"{hashlib.sha256(identity).hexdigest()}.log"

    @staticmethod
    def is_protontricks_available() -> bool:
        """Checks if protontricks-launch, protontricks, or Flatpak protontricks is available."""
        from dunamodmanager.core.services.proton.execution import ProtonExecutionService

        return ProtonExecutionService.is_protontricks_available()

    @staticmethod
    def get_protontricks_path() -> Path | None:
        """Returns the resolved Path to protontricks-launch, protontricks, or flatpak binary."""
        from dunamodmanager.core.services.proton.execution import ProtonExecutionService

        return ProtonExecutionService.get_protontricks_path()

    @staticmethod
    def is_flatpak_steam(deployment_root: Path | str | None = None) -> bool:
        """Detects if the active game or Steam installation is running inside a Flatpak sandbox.

        Returns True only if the game is managed by Flatpak Steam or if Flatpak Steam is the
        active Steam installation on the system.
        """
        home = Path.home()
        flatpak_app_dir = home / ".var" / "app" / "com.valvesoftware.Steam"
        flatpak_roots = [
            flatpak_app_dir / "data" / "Steam",
            flatpak_app_dir / ".local" / "share" / "Steam",
        ]

        has_flatpak_install = any(cand.exists() and cand.is_dir() for cand in flatpak_roots)
        if not has_flatpak_install:
            return False

        native_roots = [
            home / ".local" / "share" / "Steam",
            home / ".steam" / "steam",
            home / ".steam" / "root",
        ]
        has_native_install = any(cand.exists() and cand.is_dir() for cand in native_roots)

        # If Flatpak Steam is installed but Native Steam is not, any Steam game is Flatpak
        if not has_native_install:
            return True

        # Both Flatpak and Native Steam exist
        if deployment_root:
            try:
                dep_path = Path(deployment_root).resolve()
                # 1. Direct path inside Flatpak app directory
                if dep_path.is_relative_to(flatpak_app_dir.resolve()):
                    return True

                # 2. Direct path inside Native Steam roots
                for n_root in native_roots:
                    if n_root.exists() and dep_path.is_relative_to(n_root.resolve()):
                        return False

                # 3. Secondary drives: match libraries declared by each installation.
                for roots, is_flatpak in ((flatpak_roots, True), (native_roots, False)):
                    for root in roots:
                        for library in _steam_library_paths(root):
                            try:
                                if dep_path.is_relative_to(library.resolve()):
                                    return is_flatpak
                            except (OSError, RuntimeError) as exc:
                                logger.debug("Could not resolve Steam library %s: %s", library, exc)
            except Exception as e:
                logger.debug("Failed checking deployment_root for flatpak steam: %s", e)

        # Check if Flatpak Steam is actively running in /proc
        try:
            for proc_dir in Path("/proc").glob("[0-9]*"):
                try:
                    cmdline_file = proc_dir / "cmdline"
                    if cmdline_file.exists():
                        cmdline = cmdline_file.read_bytes().decode("utf-8", errors="ignore")
                        if "com.valvesoftware.Steam" in cmdline:
                            return True
                except Exception as e:
                    logger.debug("Failed checking process %s for Steam: %s", proc_dir, e)
                    continue
        except Exception as e:
            logger.debug("Failed scanning /proc for flatpak steam: %s", e)

        return False

    def is_running(self, game_id: str, tool_id: str) -> bool:
        """Query a game/tool identity, including pending output capture."""
        return self.proton_service.process_service.is_running(self.process_key(game_id, tool_id))

    def terminate_tool(self, game_id: str, tool_id: str) -> bool:
        """Signal only the direct process/wrapper; Windows descendants are unverified."""
        return self.proton_service.process_service.terminate(self.process_key(game_id, tool_id))

    def resolve_executable_path(
        self,
        tool: Tool,
        deployment_root: Path | str | None = None,
        staging_dir: Path | str | None = None,
    ) -> Path:
        """Resolve a runnable executable without dereferencing its logical launch location."""
        raw_path = Path(tool.executable_path)
        if raw_path.is_absolute() and not tool.is_mod_backed:
            return Path(os.path.abspath(raw_path))

        relative_path = Path(validate_manifest_rel_path(tool.executable_path, "executable_path"))
        if tool.mod_uid is not None:
            if tool.deployment_strategy == ToolDeploymentStrategy.GAME_DIRECTORY:
                if not deployment_root:
                    raise FileNotFoundError(f"Tool '{tool.name}' has no active deployment")
                if staging_dir is None:
                    from dunamodmanager.core.staging import get_mod_staging_dir

                    staging_dir = get_mod_staging_dir(tool.game_id, tool.mod_uid, "")
                manifest = DeploymentManifest.load(Path(staging_dir) / ".dmm_manifest.json")
                if manifest and manifest.mod_uid == tool.mod_uid:
                    for record in manifest.deployed_files:
                        if (
                            (record.source_rel_path or record.rel_path) == relative_path.as_posix()
                            and record.target_root == "game_root"
                            and record.strategy in ("symlink", "hardlink", "copy")
                            and not record.overridden_by
                        ):
                            root = Path(deployment_root)
                            candidate = Path(os.path.abspath(root / record.rel_path))
                            if not candidate.parent.resolve().is_relative_to(root.resolve()):
                                raise ValueError(
                                    f"Tool executable is outside game root: {candidate}"
                                )
                            source_root = Path(staging_dir)
                            source = source_root / relative_path
                            if not source.resolve().is_relative_to(source_root.resolve()):
                                raise ValueError(f"Tool executable is outside staging: {source}")
                            if not source.is_file() or not candidate.is_file():
                                continue
                            if record.strategy == "symlink":
                                matches = (
                                    candidate.is_symlink()
                                    and candidate.resolve() == source.resolve()
                                )
                            elif record.strategy == "hardlink":
                                matches = not candidate.is_symlink() and os.path.samefile(
                                    candidate, source
                                )
                            else:
                                matches = not candidate.is_symlink() and compute_file_sha256(
                                    candidate
                                ) == (record.sha256 or compute_file_sha256(source))
                            if matches:
                                return candidate
                raise FileNotFoundError(f"Tool '{tool.name}' has no active deployed executable")

            from dunamodmanager.core.config import config

            staging_root = config.get_game_staging_dir(tool.game_id)
            candidates = chain(
                [Path(staging_dir)] if staging_dir else [],
                staging_root.glob(f"*_{tool.mod_uid}"),
            )
            for root in candidates:
                candidate = Path(os.path.abspath(root / relative_path))
                if not candidate.resolve().is_relative_to(root.resolve()):
                    raise ValueError(f"Tool executable is outside staging root: {candidate}")
                if candidate.is_file():
                    return candidate
            raise FileNotFoundError(f"Tool '{tool.name}' has no staged executable")

        if not deployment_root:
            raise ValueError(
                f"Standalone tool '{tool.name}' uses relative executable path "
                f"'{tool.executable_path}' without a configured game root"
            )
        root = Path(deployment_root)
        candidate = Path(os.path.abspath(root / relative_path))
        if not candidate.resolve(strict=False).is_relative_to(root.resolve(strict=False)):
            raise ValueError(f"Tool executable is outside game root: {candidate}")
        return candidate

    def resolve_working_directory(
        self,
        tool: Tool,
        resolved_exe: Path,
        deployment_root: Path | str | None = None,
    ) -> Path:
        """Resolve custom relative directories beside the executable, rejecting traversal."""
        if tool.working_dir:
            if tool.working_dir == "game_dir":
                if not deployment_root:
                    raise ValueError(f"Tool '{tool.name}' requires a game working directory")
                working_dir = Path(deployment_root)
            else:
                custom_path = Path(tool.working_dir)
                if custom_path.is_absolute():
                    working_dir = custom_path
                else:
                    if ".." in custom_path.parts:
                        raise ValueError(
                            f"Tool working directory cannot traverse parent directories: "
                            f"{tool.working_dir}"
                        )
                    allowed_root = resolved_exe.parent.resolve(strict=False)
                    working_dir = resolved_exe.parent / custom_path
                    if not working_dir.resolve(strict=False).is_relative_to(allowed_root):
                        raise ValueError(
                            f"Tool working directory escapes allowed root: {tool.working_dir}"
                        )
        else:
            working_dir = resolved_exe.parent
        working_dir = Path(os.path.abspath(working_dir))
        if not working_dir.is_dir():
            raise FileNotFoundError(f"Tool working directory does not exist: {working_dir}")
        return working_dir

    def build_launch_command(
        self,
        tool: Tool,
        resolved_exe: Path,
        steam_app_id: str | int | None = None,
        deployment_root: Path | str | None = None,
    ) -> list[str]:
        """Constructs the command-line arguments for tool execution."""
        extra_args = shlex.split(tool.command_args) if tool.command_args else []

        if tool.runner_type == ToolRunnerType.PROTON:
            if not steam_app_id:
                raise ValueError(
                    f"Cannot launch Windows tool '{tool.name}' via Proton: "
                    "Steam App ID is not configured."
                )
            from dunamodmanager.core.services.proton.execution import ProtonExecutionService

            extra_args = shlex.split(tool.command_args) if tool.command_args else []
            proton_service = ProtonExecutionService()
            return proton_service.build_proton_command(
                steam_app_id=steam_app_id,
                executable_path=resolved_exe,
                args=extra_args,
                executable_display_name=tool.name,
            )

        if tool.runner_type == ToolRunnerType.NATIVE:
            return [str(resolved_exe), *extra_args]

        if tool.runner_type == ToolRunnerType.CUSTOM:
            # Custom template substitution
            if not tool.command_args:
                return [str(resolved_exe)]
            cmd_template = tool.command_args
            template_tokens = shlex.split(cmd_template)
            if not any("%exe%" in token for token in template_tokens):
                raise ValueError(
                    f"Custom command template for tool '{tool.name}' must include '%exe%'"
                )
            dep_str = str(deployment_root) if deployment_root else ""
            return [
                token.replace("%exe%", str(resolved_exe)).replace("%game_dir%", dep_str)
                for token in template_tokens
            ]

        return [str(resolved_exe), *extra_args]

    def launch_tool(
        self,
        tool: Tool,
        deployment_root: Path | str | None = None,
        staging_dir: Path | str | None = None,
        steam_app_id: str | int | None = None,
        plugin: BaseGamePlugin | None = None,
        on_state_callback: Callable[[ProcessSnapshot], None] | None = None,
    ) -> subprocess.Popen[bytes]:
        """Prepare and dispatch on a worker. A PID is not proof of runtime success.

        State callbacks run on workers; UI consumers must dispatch to their main
        loop and reject stale results. Proton state describes the wrapper only.
        """

        game_id, tool_id = tool.game_id, tool.tool_id

        def notify(snapshot: ProcessSnapshot) -> None:
            event_bus.publish(ToolProcessChanged(game_id, tool_id, snapshot))
            if on_state_callback:
                on_state_callback(snapshot)

        key = self.process_key(tool.game_id, tool.tool_id)
        if self.proton_service.process_service.is_running(key):
            raise RuntimeError("Tool is already active")
        log_path = self.get_tool_log_path(tool.game_id, tool.tool_id)
        previous = self.proton_service.process_service.snapshot(key)
        try:
            resolved_exe = self.resolve_executable_path(tool, deployment_root, staging_dir)
            if tool.runner_type != ToolRunnerType.CUSTOM:
                readiness = inspect_executable(resolved_exe, tool.runner_type)
                if readiness == ExecutionReadiness.MISSING_EXECUTABLE:
                    raise FileNotFoundError(f"Tool executable does not exist: {resolved_exe}")
                if readiness == ExecutionReadiness.NOT_EXECUTABLE:
                    raise PermissionError(f"Tool executable permission is missing: {resolved_exe}")
                if readiness != ExecutionReadiness.READY:
                    raise ValueError(f"Tool executable is not ready ({readiness}): {resolved_exe}")
            else:
                if not resolved_exe.is_file():
                    raise FileNotFoundError(f"Tool executable does not exist: {resolved_exe}")
                if tool.command_args:
                    template_tokens = shlex.split(tool.command_args)
                    if not any("%exe%" in token for token in template_tokens):
                        raise ValueError(
                            f"Custom command template for tool '{tool.name}' must include '%exe%'"
                        )
            working_dir = self.resolve_working_directory(tool, resolved_exe, deployment_root)
            log_path = self.get_tool_log_path(tool.game_id, tool.tool_id)
            if tool.runner_type == ToolRunnerType.PROTON:
                return self.proton_service.launch_proton_executable(
                    key,
                    steam_app_id or "",
                    resolved_exe,
                    working_dir,
                    args=tool.command_args,
                    log_path=log_path,
                    plugin=plugin,
                    on_state_callback=notify,
                )
            cmd = self.build_launch_command(tool, resolved_exe, steam_app_id, deployment_root)
            return self.proton_service.process_service.launch(
                key,
                cmd,
                working_dir,
                os.environ.copy(),
                log_path,
                f"Launching tool: {tool.name}\nCommand: {shlex.join(cmd)}\n",
                callback=notify,
            )
        except Exception as error:
            if self.proton_service.process_service.snapshot(key) is previous:
                self.proton_service.process_service.record_failure(key, log_path, error, notify)
            raise
