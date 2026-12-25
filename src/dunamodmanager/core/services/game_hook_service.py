"""Worker-only preparation hooks with bounded, cancellable process waits."""

from __future__ import annotations

import logging
import math
import os
import signal
import subprocess
import threading
import time
from collections.abc import Sequence
from concurrent.futures import CancelledError
from copy import copy
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from dunamodmanager.core.deployment_lock import hold_deployment_lock
from dunamodmanager.core.models.enums import ModStatus, ToolRunnerType
from dunamodmanager.core.models.process_execution import ProcessSnapshot, ProcessState
from dunamodmanager.core.models.tool import Tool
from dunamodmanager.core.services.tool_arguments import expand_tool_arguments
from dunamodmanager.core.services.tool_config_loader import ToolConfigLoader
from dunamodmanager.core.services.tool_detection_snapshot import (
    ToolDetectionSnapshot,
    discovered_tool_id,
)
from dunamodmanager.core.staging import get_mod_staging_dir, get_staged_file_name

if TYPE_CHECKING:
    from dunamodmanager.core.db import DatabaseManager
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.services.tool_runner_service import ToolRunnerService

logger = logging.getLogger(__name__)


class HookExecutionError(RuntimeError):
    """Required preparation did not complete successfully."""


class GameHookService:
    """Run explicitly selected hooks before launch or after observed game exit.

    Hooks are required unless their IDs are explicitly made optional. Disabled
    packages are not selected, even when their staged files remain. Completion
    means the owned process/wrapper exited zero; log capture errors are logged
    as warnings rather than failing a clean exit. It does not certify a
    detached Windows child or a GUI workflow.
    """

    def __init__(self, db: DatabaseManager, runner: ToolRunnerService) -> None:
        self.db = db
        self.runner = runner

    def resolve_required_tools(
        self, plugin: BaseGamePlugin, preset_ids: Sequence[str]
    ) -> list[Tool]:
        """Resolve target requirements without installing or registering packages.

        Saved settings take precedence. An unregistered preset must declare an
        existing contained game-local executable; arbitrary downloaded packages
        are never activated implicitly. Ambiguous registrations require an edit.
        """
        game_id = plugin.domain_name or plugin.game_id
        presets = {preset.id: preset for preset in ToolConfigLoader().load_config(game_id).tools}
        # Registering a filename-only discovery authorizes a manual tool entry.
        # The user can opt that source into preparation by enabling its hook.
        registrations = tuple(
            tool
            for tool in self.db.tools.list_tools(game_id)
            if tool.is_pre_launch
            or (
                not tool.tool_id.startswith("ext_")
                and (
                    not tool.mod_uid
                    or tool.tool_id != discovered_tool_id(tool.mod_uid, tool.executable_path)
                )
            )
        )
        snapshot = ToolDetectionSnapshot(
            game_id,
            registrations,
            (),
            (),
            {},
            Path(plugin.deployment_root) if plugin.deployment_root else None,
        )
        required: list[Tool] = []
        for preset_id in preset_ids:
            preset = presets.get(preset_id)
            if preset is None:
                raise HookExecutionError(f"Unknown required tool preset '{preset_id}'")
            saved = snapshot.state_for(preset).registrations
            if len(saved) > 1:
                raise HookExecutionError(
                    f"Multiple registrations match required tool '{preset.name}'"
                )
            candidates = list(saved) or snapshot.game_local_candidates([preset])
            if not candidates:
                raise FileNotFoundError(
                    f"Required tool '{preset.name}' is not installed or configured"
                )
            if preset.command_args.strip() and not candidates[0].command_args.strip():
                raise HookExecutionError(
                    f"Required tool '{preset.name}' has empty arguments; "
                    "configure its command first"
                )
            required.append(replace(candidates[0]))
        return required

    def run(
        self,
        plugin: BaseGamePlugin,
        tools: Sequence[Tool],
        cancel_event: threading.Event,
        *,
        optional_tool_ids: frozenset[str] = frozenset(),
        timeout: float = 120.0,
        required_tool_ids: frozenset[str] = frozenset(),
    ) -> list[str]:
        """Return only successful names; cancellation always stops the workflow.

        The timeout bounds each dispatched hook, including output capture.
        Cancellation/timeout signals only the owned direct process, never a
        descendant, wineserver, or a newer execution with the same tool ID.
        Uncooperative children remain tracked by the runner after detachment.
        """
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Hook timeout must be finite and positive")
        completed: list[str] = []
        for original in tools:
            self._check_cancelled(cancel_event)
            tool = replace(original)
            try:
                with hold_deployment_lock(plugin.domain_name or plugin.game_id, db=self.db):
                    staging_dir, eligible = self._prepare_source(plugin, tool)
                    if not eligible:
                        if tool.tool_id in required_tool_ids:
                            raise HookExecutionError("Required hook source package is disabled")
                        continue
                    self._check_cancelled(cancel_event)
                    if tool.runner_type == ToolRunnerType.PROTON:
                        from dunamodmanager.core.steam import resolve_plugin_steam_app_id

                        steam_app_id = resolve_plugin_steam_app_id(plugin)
                    else:
                        steam_app_id = plugin.steam_app_id
                    context = copy(plugin)
                    context.steam_app_id = steam_app_id
                    tool = expand_tool_arguments(context, tool)
                    completion = threading.Event()
                    results: list[ProcessSnapshot] = []

                    def on_state(
                        snapshot: ProcessSnapshot,
                        completion: threading.Event = completion,
                        results: list[ProcessSnapshot] = results,
                    ) -> None:
                        if snapshot.state in (ProcessState.EXITED, ProcessState.FAILED):
                            results.append(snapshot)
                            completion.set()

                    proc = self.runner.launch_tool(
                        tool,
                        deployment_root=plugin.deployment_root,
                        staging_dir=staging_dir,
                        steam_app_id=steam_app_id,
                        plugin=context,
                        on_state_callback=on_state,
                    )
                    self._wait(tool, proc, cancel_event, timeout, completion, results)
                completed.append(tool.name)
            except CancelledError:
                raise
            except Exception as error:
                if tool.tool_id in required_tool_ids or tool.tool_id not in optional_tool_ids:
                    partial = (
                        f" (completed before failure: {', '.join(completed)})" if completed else ""
                    )
                    raise HookExecutionError(
                        f"Required hook '{tool.name}' failed: {error}{partial}"
                    ) from error
                logger.warning("Optional hook '%s' failed: %s", tool.name, error)
        self._check_cancelled(cancel_event)
        return completed

    def _prepare_source(self, plugin: BaseGamePlugin, tool: Tool) -> tuple[Path | None, bool]:
        game_id = plugin.domain_name or plugin.game_id
        if tool.game_id != game_id:
            raise ValueError("Hook game identity does not match the launch")
        if not tool.mod_uid:
            return None, True
        identity = self.db.identities.get(tool.mod_uid)
        if identity is None or identity.game_domain != game_id:
            raise ValueError("Hook source package does not belong to the game")
        metadata = self.db.get_mod_metadata(game_id, tool.mod_uid)
        title = str(metadata["name"]) if metadata and metadata["name"] else ""
        staging_dir = get_mod_staging_dir(game_id, tool.mod_uid, title)
        staged_file = get_staged_file_name(game_id, tool.mod_uid, title, staging_dir=staging_dir)
        with self.db.get_connection() as connection:
            packages = connection.execute(
                "SELECT file_name, status FROM local_files WHERE game_id = ? AND mod_uid = ?",
                (game_id, tool.mod_uid),
            ).fetchall()
        active = [p for p in packages if p["status"] in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL)]
        if not active:
            return None, False
        if not any(p["file_name"] == staged_file for p in active):
            raise FileNotFoundError("Active hook package does not match prepared staging")
        return staging_dir, True

    @staticmethod
    def _check_cancelled(cancel_event: threading.Event) -> None:
        if cancel_event.is_set():
            raise CancelledError("Game hook execution cancelled")

    def _wait(
        self,
        tool: Tool,
        proc: subprocess.Popen[bytes],
        cancel_event: threading.Event,
        timeout: float,
        completion: threading.Event,
        results: list[ProcessSnapshot],
    ) -> None:
        deadline = time.monotonic() + timeout
        try:
            while True:
                self._check_cancelled(cancel_event)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"Hook exceeded {timeout:g} seconds")
                if not completion.wait(min(remaining, 0.1)):
                    continue
                result = results[0]
                self._check_cancelled(cancel_event)
                if result.pid != proc.pid:
                    raise HookExecutionError("Hook execution was superseded")
                if result.state != ProcessState.EXITED or result.returncode != 0:
                    raise HookExecutionError(result.error or f"Hook exited {result.returncode}")
                if result.log_error:
                    logger.warning(
                        "Hook '%s' exited cleanly but log capture failed: %s",
                        tool.name,
                        result.log_error,
                    )
                return
        except CancelledError, TimeoutError:
            self._terminate_hook_process(tool, proc)
            raise

    @staticmethod
    def _terminate_hook_process(
        tool: Tool, proc: subprocess.Popen[bytes], *, grace_seconds: float = 0.25
    ) -> None:
        """Terminate a hook process group with bounded SIGTERM -> SIGKILL escalation."""
        pid = getattr(proc, "pid", None)
        use_pg = isinstance(pid, int) and pid > 0 and pid != os.getpid()

        def _send(sig: signal.Signals) -> None:
            if use_pg and isinstance(pid, int):
                try:
                    os.killpg(pid, sig)
                    return
                except ProcessLookupError:
                    return
                except OSError as err:
                    logger.debug("Process-group signal %s failed for pid %s: %s", sig, pid, err)
            if sig == signal.SIGKILL:
                proc.kill()
            else:
                proc.terminate()

        try:
            if proc.poll() is None:
                _send(signal.SIGTERM)
                try:
                    proc.wait(timeout=grace_seconds)
                except subprocess.TimeoutExpired:
                    _send(signal.SIGKILL)
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        logger.warning(
                            "Hook '%s' (PID %s) did not exit after SIGKILL", tool.name, pid
                        )
        except ProcessLookupError:
            logger.debug("Cancelled hook '%s' already exited before termination", tool.name)
        except OSError as error:
            logger.warning("Could not terminate cancelled hook '%s': %s", tool.name, error)
