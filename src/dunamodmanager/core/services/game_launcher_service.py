"""Game launcher service for locating and executing game binaries, Proton loaders, or Steam URIs."""

from __future__ import annotations

import logging
import math
import os
import shlex
import shutil
import subprocess
import threading
import webbrowser
from collections.abc import Callable
from concurrent.futures import CancelledError
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.core.plugins.models import LaunchResult, LaunchTarget
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.game_executable import LaunchExecutable, authorize_game_executable
from dunamodmanager.core.services.game_hook_service import GameHookService
from dunamodmanager.core.services.game_launch_session import GameLaunchSession, GameLaunchSnapshot
from dunamodmanager.core.services.game_process_observer import (
    GameProcessObserver,
    ProcessObservationError,
)
from dunamodmanager.core.services.proton.detector import _resolve_case_insensitive_rel
from dunamodmanager.core.services.proton.execution import (
    MAX_LAUNCH_LOG_BYTES,
    ProtonExecutionService,
)
from dunamodmanager.core.services.tool_detection_snapshot import canonical_tool_identity

if TYPE_CHECKING:
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.services.tool_runner_service import ToolRunnerService

logger = logging.getLogger(__name__)


def _is_windows_executable(executable: str | Path) -> bool:
    return Path(executable).suffix.lower() == ".exe"


def _find_local_executable(
    plugin: BaseGamePlugin, root: Path, executable_names: list[str]
) -> LaunchExecutable | None:
    roots = (root, root / "Game")
    for name in executable_names:
        relative = Path(name.replace("\\", "/"))
        if relative.is_absolute() or ".." in relative.parts:
            raise PermissionError(f"Invalid game-relative executable: {name}")
        for directory in roots:
            candidate = Path(os.path.abspath(directory / relative))
            if candidate.is_file() or candidate.is_symlink():
                return authorize_game_executable(plugin, candidate)
        for directory in roots:
            candidate = _resolve_case_insensitive_rel(directory, relative.as_posix())
            if candidate is not None and (candidate.is_file() or candidate.is_symlink()):
                return authorize_game_executable(plugin, candidate.absolute())
    return None


def _windows_runner_required(target: LaunchTarget) -> ValueError:
    return ValueError(
        translate("ui.controllers.game_launcher.windows_runner_required", target=target.name)
    )


def _resolve_target_working_dir(
    deployment_root: Path | str | None,
    raw_working_dir: str | None,
    default_dir: Path,
) -> Path:
    """Resolve a launch target working directory while preventing relative traversal."""
    if not raw_working_dir or not deployment_root:
        return default_dir
    rel = Path(raw_working_dir.replace("\\", "/"))
    if rel.is_absolute():
        return rel
    if ".." in rel.parts:
        raise ValueError(
            f"Launch target working directory cannot traverse parent directories: {raw_working_dir}"
        )
    root = Path(deployment_root)
    candidate = Path(os.path.abspath(root / rel))
    if not candidate.resolve(strict=False).is_relative_to(root.resolve(strict=False)):
        raise ValueError(f"Launch target working directory escapes game root: {raw_working_dir}")
    return candidate


def _drain_stream_bounded(stream: Any, log_handle: Any, max_bytes: int) -> None:
    """Copy child output to log_handle up to max_bytes while draining any excess."""
    written = 0
    write_failed = False
    try:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            if not isinstance(chunk, (bytes, bytearray)):
                break
            if not write_failed and written < max_bytes:
                remaining = max_bytes - written
                to_write = chunk[:remaining]
                try:
                    log_handle.write(to_write)
                    log_handle.flush()
                    written += len(to_write)
                except OSError as err:
                    write_failed = True
                    logger.warning("Launch log write stopped: %s", err)
    except (OSError, ValueError) as err:
        logger.debug("Stopped draining native launch output: %s", err)
    finally:
        try:
            stream.close()
        except (OSError, ValueError) as err:
            logger.debug("Failed closing native launch output stream: %s", err)


class GameLauncherService:
    """Service responsible for launching games via Steam, Proton, or direct/native binaries."""

    def __init__(
        self,
        proton_service: ProtonExecutionService | None = None,
        db: Any | None = None,
        tool_runner: ToolRunnerService | None = None,
    ) -> None:
        self._last_launch_times: dict[str, datetime] = {}
        self._active_processes: dict[str, subprocess.Popen[Any]] = {}
        self._launch_state_lock = threading.Lock()
        self.proton_service = proton_service or ProtonExecutionService()
        self.db = db
        self.tool_runner = tool_runner
        self._sessions: dict[str, GameLaunchSession] = {}
        self._session_lock = threading.Lock()
        self._closed = False

    @staticmethod
    def _start_reaper(proc: subprocess.Popen[Any], callback: Callable[[], object]) -> None:
        try:
            threading.Thread(target=callback, daemon=True, name="game-reaper").start()
        except RuntimeError:
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
            raise

    def get_last_launch_time(self, game_name: str) -> datetime | None:
        """Returns the recorded last launch timestamp for a game, if any."""
        with self._launch_state_lock:
            return self._last_launch_times.get(game_name)

    def _forget_process(self, game_key: str, proc: subprocess.Popen[Any]) -> None:
        with self._launch_state_lock:
            if self._active_processes.get(game_key) is proc:
                self._active_processes.pop(game_key)

    def is_game_running(self, game_name: str) -> bool:
        """Check if the game process is currently running.

        Inspects active tracked subprocesses, ProtonExecutionService tracked processes,
        and scans system processes via /proc for configured game executables.
        """
        try:
            plugin = plugin_registry.get_plugin(game_name)
        except Exception as e:
            logger.debug("Plugin lookup failed for %s: %s", game_name, e)
            return False

        game_key = plugin.domain_name or plugin.game_id

        # 1. Check actively tracked child process
        with self._launch_state_lock:
            proc = self._active_processes.get(game_key)
        if proc is not None:
            if proc.poll() is None:
                return True
            self._forget_process(game_key, proc)

        # 2. Check ProtonExecutionService tracked launch wrappers
        if self.proton_service and self.proton_service.is_running(game_key):
            return True

        # An unconfigured installation has no process identity to protect.
        if not plugin.deployment_root or not (plugin.exe_names or plugin.preferred_exe):
            return False
        # Wrappers and URI acceptance do not establish that a game is running.
        return bool(GameProcessObserver(plugin).capture())

    def get_launch_state(self, game_name: str) -> GameLaunchSnapshot | None:
        """Return the latest asynchronous lifecycle outcome, including start failures."""
        plugin = plugin_registry.get_plugin(game_name)
        with self._session_lock:
            session = self._sessions.get(plugin.domain_name or plugin.game_id)
        return session.snapshot if session else None

    def wait_for_launch(self, game_name: str, timeout: float | None = None) -> GameLaunchSnapshot:
        """Wait on a worker for the latest game lifetime and post hooks to settle."""
        plugin = plugin_registry.get_plugin(game_name)
        with self._session_lock:
            session = self._sessions.get(plugin.domain_name or plugin.game_id)
        if session is None:
            raise KeyError("No launch recorded for this game")
        if not session.done.wait(timeout):
            raise TimeoutError("Game lifetime is still active")
        return session.snapshot

    def close(self) -> None:
        """Reject future launches and detach all pending lifetimes/post hooks."""
        with self._session_lock:
            if self._closed:
                return
            self._closed = True
            sessions = tuple(self._sessions.values())
        for session in sessions:
            session.cancel()
        self.proton_service.process_service.close()

    def _detect_steam_app_id(self, deployment_root: Path) -> str | None:
        """Attempts to detect Steam App ID if deployment root is in Steam library."""
        try:
            from dunamodmanager.core.steam import resolve_plugin_steam_app_id

            return resolve_plugin_steam_app_id(
                SimpleNamespace(steam_app_id=None, deployment_root=deployment_root)
            )
        except Exception as e:
            logger.debug("Failed to detect Steam App ID: %s", e)
        return None

    def _launch_executable(
        self,
        plugin: BaseGamePlugin,
        deployment_root: Path | str | None,
        target: LaunchTarget | None = None,
        *,
        on_exit: Callable[[int], None] | None = None,
        executable: LaunchExecutable | None = None,
    ) -> LaunchResult:
        """Locates and launches the game executable directly from the deployment root."""
        if not deployment_root or not Path(deployment_root).exists():
            raise FileNotFoundError(
                f"Deployment root for '{plugin.display_name}' is not configured or does not exist."
            )

        if executable is None:
            candidates = sorted(plugin.exe_names, key=_is_windows_executable)
            if plugin.preferred_exe:
                candidates.insert(0, plugin.preferred_exe)
            executable = _find_local_executable(plugin, Path(deployment_root), candidates)

        if executable is None:
            configured_exes = ", ".join(plugin.exe_names) if plugin.exe_names else "None configured"
            raise FileNotFoundError(
                f"Could not locate game executable in {deployment_root}. "
                f"Configured executable name(s): {configured_exes}"
            )

        exe_path = executable.path
        effective_target = target or LaunchTarget(
            id="direct",
            name=plugin.display_name,
            runner="direct",
            executable=exe_path.name,
        )
        if _is_windows_executable(exe_path):
            raise _windows_runner_required(effective_target)

        args = shlex.split(target.command_args) if target and target.command_args else []
        working_dir = _resolve_target_working_dir(
            deployment_root,
            target.working_dir if target else None,
            Path(deployment_root),
        )
        options: dict[str, Any] = {"cwd": str(working_dir)}
        if target and target.env_vars:
            options["env"] = {**os.environ, **target.env_vars}
        executable.check_current()
        proc = subprocess.Popen([str(exe_path), *args], **options)
        game_key = plugin.domain_name or plugin.game_id
        with self._launch_state_lock:
            self._active_processes[game_key] = proc

        def reap() -> None:
            returncode = proc.wait()
            self._forget_process(game_key, proc)
            if on_exit is not None:
                on_exit(returncode)

        try:
            self._start_reaper(proc, reap)
        except RuntimeError:
            self._forget_process(game_key, proc)
            raise
        return LaunchResult(
            game_id=game_key,
            target=effective_target,
            pid=proc.pid,
        )

    def resolve_launch_target(
        self,
        plugin: BaseGamePlugin,
        target_id: str | None = None,
        db: Any | None = None,
        tool_runner: ToolRunnerService | None = None,
    ) -> tuple[LaunchTarget, Path | None, bool, str]:
        """Resolve an authorized target while retaining its logical executable path."""
        target, executable, fallback, reason = self._resolve_launch_target(
            plugin, target_id, db, tool_runner
        )
        return target, executable.path if executable else None, fallback, reason

    def _resolve_launch_target(
        self,
        plugin: BaseGamePlugin,
        target_id: str | None = None,
        db: Any | None = None,
        tool_runner: ToolRunnerService | None = None,
    ) -> tuple[LaunchTarget, LaunchExecutable | None, bool, str]:
        """
        Resolves the target to launch, its non-dereferenced executable path (if applicable),
        whether a fallback to vanilla occurred, and the fallback reason.
        """
        targets = plugin.get_effective_launch_targets()
        if not targets:
            default_runner = (plugin.launch_method or "steam").lower()
            targets = [
                LaunchTarget(
                    id="default",
                    name=plugin.display_name,
                    runner=default_runner,
                    default=True,
                )
            ]

        # Determine target to resolve
        if target_id is not None:
            target = next((t for t in targets if t.id == target_id), None)
            if target is None:
                raise ValueError(
                    f"Unknown launch target '{target_id}' for '{plugin.display_name}'."
                )
            is_auto = False
        else:
            active_id = getattr(plugin, "active_launch_target", None)
            if active_id:
                target = next((t for t in targets if t.id == active_id), None)
                if target is None:
                    target = next((t for t in targets if t.default), targets[0])
                is_auto = False
            else:
                target = next((t for t in targets if t.default), targets[0])
                is_auto = True

        # Pure Steam targets without an explicit executable need no local path resolution
        if target.runner == "steam" and not target.executable:
            return (target, None, False, "")

        dep_root = Path(plugin.deployment_root) if plugin.deployment_root else None
        # A declared target or preferred executable pins a path. The executable
        # shown on a synthesized target can just be the first name in the list.
        pinned_exe = (target.executable if plugin.launch_targets else None) or plugin.preferred_exe
        if pinned_exe:
            candidates = [pinned_exe]
        elif target.runner in ("direct", "native"):
            candidates = sorted(plugin.exe_names, key=_is_windows_executable)
        else:
            candidates = plugin.exe_names

        if not candidates:
            if is_auto:
                vanilla = next(
                    (t for t in targets if t.id == "vanilla" or t.runner == "steam"), None
                )
                if vanilla and vanilla.id != target.id:
                    reason = (
                        f"No executable configured for '{target.name}'. "
                        "Falling back to vanilla Steam launch."
                    )
                    return (
                        vanilla,
                        None,
                        True,
                        reason,
                    )
            raise FileNotFoundError(f"No executable configured for launch target '{target.name}'.")

        resolved_exe = (
            _find_local_executable(plugin, dep_root, candidates)
            if dep_root and dep_root.is_dir()
            else None
        )

        actual_db = db or self.db
        actual_tool_runner = tool_runner or self.tool_runner
        if not resolved_exe and actual_db:
            game_key = (
                plugin.domain_name
                or get_game_domain(plugin.game_id)
                or plugin.game_id.strip().lower()
            )
            tools_repo = getattr(actual_db, "tools", actual_db)
            if hasattr(tools_repo, "get_tool"):
                tool = tools_repo.get_tool(game_key, target.id)
                if not tool:
                    for name in candidates:
                        tool = tools_repo.get_tool(game_key, Path(name).name)
                        if tool:
                            break
                if tool and actual_tool_runner:
                    registered_tool_executable = actual_tool_runner.resolve_executable_path(
                        tool, deployment_root=dep_root
                    )
                    if registered_tool_executable.is_file():
                        path = Path(os.path.abspath(registered_tool_executable))
                        if not tool.mod_uid and Path(tool.executable_path).is_absolute():
                            # Standalone paths explicitly saved by the user can be external.
                            resolved_exe = LaunchExecutable.capture(path)
                        elif dep_root and path.is_relative_to(dep_root.absolute()):
                            resolved_exe = authorize_game_executable(plugin, path)
                        elif tool.mod_uid:
                            staging = config.get_game_staging_dir(game_key)
                            relative = path.relative_to(staging.absolute())
                            package = staging.resolve() / relative.parts[0]
                            resolved_exe = LaunchExecutable.capture(path)
                            if not package.name.endswith(
                                f"_{tool.mod_uid}"
                            ) or not resolved_exe.resolved.is_relative_to(package):
                                raise PermissionError(f"Tool executable is outside staging: {path}")

        if resolved_exe:
            return (target, resolved_exe, False, "")

        # Target executable not found on disk
        configured_exes = ", ".join(f"'{name}'" for name in candidates)
        if is_auto:
            vanilla = next((t for t in targets if t.id == "vanilla" or t.runner == "steam"), None)
            if vanilla and vanilla.id != target.id:
                reason = (
                    f"Executable {configured_exes} not found in '{dep_root}'. "
                    "Falling back to vanilla Steam launch."
                )
                return (vanilla, None, True, reason)

        configured_desc = f"{configured_exes} in {dep_root}" if dep_root else configured_exes
        raise FileNotFoundError(
            f"Could not locate game executable {configured_desc} for launch target '{target.name}'."
        )

    def launch_game(
        self,
        game_name: str,
        target_id: str | None = None,
        db: Any | None = None,
        tool_runner: ToolRunnerService | None = None,
        *,
        ignore_validation_errors: bool = False,
        cancel_event: threading.Event | None = None,
        optional_tool_ids: frozenset[str] = frozenset(),
        hook_timeout: float = 120.0,
        start_timeout: float = 120.0,
    ) -> LaunchResult:
        """Prepare on a worker; return dispatch acceptance, not observed game exit.

        Registered pre hooks are required unless explicitly selected as optional.
        Cancellation interrupts preparation and detaches post-game observation.
        Asynchronous startup/post-hook failures remain in get_launch_state().
        """
        if not all(math.isfinite(t) and t > 0 for t in (hook_timeout, start_timeout)):
            raise ValueError("Launch timeouts must be positive")
        plugin = plugin_registry.get_plugin(game_name)
        game_key = plugin.domain_name or plugin.game_id
        session = GameLaunchSession(cancel_event)
        with self._session_lock:
            if self._closed:
                raise RuntimeError("Game launcher is closed")
            previous = self._sessions.get(game_key)
            if previous and not previous.done.is_set():
                raise RuntimeError("A game launch is already active")
            self._sessions[game_key] = session
        try:
            session.check_cancelled()
            return self._launch_game(
                game_name,
                target_id,
                db,
                tool_runner,
                ignore_validation_errors=ignore_validation_errors,
                session=session,
                optional_tool_ids=optional_tool_ids,
                hook_timeout=hook_timeout,
                start_timeout=start_timeout,
            )
        except InterruptedError, CancelledError:
            session.cancel()
            raise
        except Exception as error:
            session.fail(error)
            raise

    def _launch_game(
        self,
        game_name: str,
        target_id: str | None = None,
        db: Any | None = None,
        tool_runner: ToolRunnerService | None = None,
        *,
        ignore_validation_errors: bool = False,
        session: GameLaunchSession,
        optional_tool_ids: frozenset[str],
        hook_timeout: float,
        start_timeout: float,
    ) -> LaunchResult:
        """Executes pre-launch tools, launches target, and schedules post-launch tools."""
        with self._launch_state_lock:
            self._last_launch_times[game_name] = datetime.now()
        plugin = deepcopy(plugin_registry.get_plugin(game_name))
        game_key = plugin.domain_name or plugin.game_id

        actual_db = db or self.db
        actual_tool_runner = tool_runner or self.tool_runner

        # 0. Replay any interrupted relink commit journals before running tools or game
        deployment_db: object = actual_db
        if isinstance(deployment_db, DatabaseManager):
            from dunamodmanager.core.services.deploy_order_service import DeployOrderService

            DeployOrderService(deployment_db).recover_game_interrupted_relinks(game_name)

        # Resolve first so required preparation belongs to the actual selected target.
        target, executable, used_fallback, fallback_reason = self._resolve_launch_target(
            plugin, target_id=target_id, db=actual_db, tool_runner=actual_tool_runner
        )
        plugin.active_launch_target = target.id
        resolved_exe = executable.path if executable else None
        from dunamodmanager.core.steam import normalize_steam_app_id, resolve_plugin_steam_app_id

        if target_app_id := normalize_steam_app_id(target.steam_app_id):
            plugin.steam_app_id = target_app_id
        effective_app_id = resolve_plugin_steam_app_id(plugin)
        is_windows = resolved_exe is not None and _is_windows_executable(resolved_exe)
        wants_proton = target.runner == "proton" or (
            target.runner not in ("steam", "direct") and is_windows and bool(effective_app_id)
        )
        proton_app_id = effective_app_id if wants_proton else None
        if not proton_app_id and (wants_proton or (is_windows and target.runner != "steam")):
            raise _windows_runner_required(target)

        if (
            isinstance(deployment_db, DatabaseManager)
            and plugin.has_runtime_targets
            and not plugin.deploy_order.is_manifest_strategy
        ):
            from dunamodmanager.core.services.runtime_deployment import sync_runtime_deployment

            sync_runtime_deployment(plugin, deployment_db)

        # Enabled preparation is required by default; failures propagate to the caller.
        pre_launch_ran: list[str] = []
        hooks = None
        tools_repo = getattr(actual_db, "tools", actual_db)
        if target.pre_launch_tools and (actual_db is None or actual_tool_runner is None):
            raise RuntimeError("Launch target requires a tool database and runner")
        if actual_db and actual_tool_runner:
            hooks = GameHookService(actual_db, actual_tool_runner)
            tools_repo = getattr(actual_db, "tools", actual_db)
            required = (
                hooks.resolve_required_tools(plugin, target.pre_launch_tools)
                if target.pre_launch_tools
                else []
            )
            required_identities = {
                canonical_tool_identity(tool, plugin.deployment_root) for tool in required
            }
            preparation = [
                *required,
                *(
                    tool
                    for tool in tools_repo.get_pre_launch_tools(game_key)
                    if canonical_tool_identity(tool, plugin.deployment_root)
                    not in required_identities
                ),
            ]
            pre_launch_ran = hooks.run(
                plugin,
                preparation,
                session.cancel_event,
                optional_tool_ids=optional_tool_ids,
                timeout=hook_timeout,
                required_tool_ids=frozenset(tool.tool_id for tool in required),
            )
        session.check_cancelled()

        # 2. Check manifest synchronization for manifest-driven strategies
        deploy_order = getattr(plugin, "deploy_order", None)
        if deploy_order and getattr(deploy_order, "is_manifest_strategy", False) is True:
            from dunamodmanager.core.services.manifest.base import (
                ManifestSerializationError,
                ManifestSyncError,
            )
            from dunamodmanager.core.services.manifest.sync_service import (
                ManifestSyncService,
                ManifestSyncStatus,
            )

            try:
                sync_svc = ManifestSyncService(actual_db)
                active_profile_id = sync_svc.resolve_active_profile_id(game_key)
                status = sync_svc.check_sync_state(plugin, profile_id=active_profile_id)
                if status in (
                    ManifestSyncStatus.EXTERNAL_CHANGES,
                    ManifestSyncStatus.CONFLICT,
                    ManifestSyncStatus.UNREADABLE,
                    ManifestSyncStatus.INCOMPLETE_DISCOVERY,
                ):
                    logger.warning(
                        "Pre-launch guard: skipping automatic manifest export for %s "
                        "(status=%s) to avoid overwriting external edits or incomplete state",
                        game_key,
                        status,
                    )
                elif status in (ManifestSyncStatus.DESYNCED, ManifestSyncStatus.MISSING_FILE):
                    logger.info(
                        "Pre-launch guard: synchronizing load order manifest for %s (profile=%s)",
                        game_key,
                        active_profile_id,
                    )
                    res = sync_svc.sync_manifest(
                        plugin,
                        profile_id=active_profile_id,
                        preserve_external=True,
                        raise_on_error=True,
                    )
                    if not res:
                        res_status = getattr(sync_svc.last_result, "status", None)
                        reason = (
                            getattr(sync_svc.last_result, "declined_reason", None)
                            or "manifest synchronization rejected"
                        )
                        if res_status in (
                            ManifestSyncStatus.EXTERNAL_CHANGES,
                            ManifestSyncStatus.CONFLICT,
                        ):
                            logger.warning(
                                "Pre-launch guard: preserved external manifest edits for %s: %s",
                                game_key,
                                reason,
                            )
                        else:
                            raise ManifestSyncError(
                                f"Pre-launch manifest sync failed for '{game_key}': {reason}",
                                result=sync_svc.last_result,
                            )
            except (ManifestSerializationError, ManifestSyncError) as sync_err:
                if not ignore_validation_errors:
                    logger.error(
                        "Pre-launch guard: aborted launch of %s due to fatal manifest "
                        "sync error: %s",
                        game_key,
                        sync_err,
                    )
                    raise
                logger.warning(
                    "Pre-launch guard: launch override active for %s despite manifest "
                    "sync failure: %s",
                    game_key,
                    sync_err,
                )
            except Exception as err:
                if not ignore_validation_errors:
                    logger.error(
                        "Pre-launch guard: aborted launch of %s due to unexpected "
                        "manifest sync error: %s",
                        game_key,
                        err,
                    )
                    raise
                logger.warning(
                    "Pre-launch guard: launch override active for %s despite manifest "
                    "sync failure: %s",
                    game_key,
                    err,
                )
        elif deploy_order and getattr(deploy_order, "is_bethesda_strategy", False) is True:
            from dunamodmanager.core.services.bethesda.models import (
                IncompletePluginDiscoveryError,
                LoadOrderValidationError,
                PendingRecoveryError,
                PluginDecodingError,
                PluginStateReadError,
            )
            from dunamodmanager.core.services.bethesda.plugins_txt_service import (
                PluginsTxtSyncService,
            )

            logger.info("Pre-launch guard: synchronizing plugins.txt for %s", game_key)
            bethesda_sync = PluginsTxtSyncService(actual_db)
            try:
                bethesda_sync.reconcile_pending_operations(plugin)
                pending_ledgers = bethesda_sync.get_pending_recovery_ledgers(plugin)
                if pending_ledgers:
                    raise PendingRecoveryError(
                        f"Unresolved Bethesda recovery ledger blocks launch for '{game_key}': "
                        f"{', '.join(str(p) for p in pending_ledgers)}",
                        ledger_paths=tuple(str(p) for p in pending_ledgers),
                    )
                if bethesda_sync.check_external_modification(plugin):
                    logger.warning(
                        "Pre-launch guard: preserving unimported external plugin list edits for %s",
                        game_key,
                    )
                    report = bethesda_sync.validate_load_order(plugin)
                    if report.has_fatal_errors:
                        summary = report.format_error_summary()
                        raise LoadOrderValidationError(
                            f"Bethesda load order validation failed for '{game_key}': {summary}",
                            report=report,
                        )
                else:
                    bethesda_sync.sync_plugins_txt(plugin)
            except (
                LoadOrderValidationError,
                PendingRecoveryError,
                IncompletePluginDiscoveryError,
                PluginDecodingError,
                PluginStateReadError,
            ) as val_err:
                if not ignore_validation_errors:
                    logger.error(
                        "Pre-launch guard: aborted launch of %s due to fatal errors: %s",
                        game_key,
                        val_err,
                    )
                    raise
                logger.warning(
                    "Pre-launch guard: launch override active for %s despite validation errors: %s",
                    game_key,
                    val_err,
                )
            except Exception as err:
                if not ignore_validation_errors:
                    logger.error("Pre-launch plugins.txt sync failed for %s: %s", game_key, err)
                    raise
                logger.warning("Pre-launch plugins.txt sync failed for %s: %s", game_key, err)

        # 4. Check Steam running state
        steam_offline = False
        if target.requires_steam and not self.proton_service.is_steam_running():
            steam_offline = True

        def post_hooks() -> None:
            if hooks is not None and tools_repo is not None:
                hooks.run(
                    plugin,
                    tools_repo.get_post_launch_tools(game_key),
                    session.cancel_event,
                    optional_tool_ids=optional_tool_ids,
                    timeout=hook_timeout,
                )

        def _post_launch_callback(returncode: int) -> None:
            session.exited(post_hooks, returncode=returncode)

        session.check_cancelled()
        observation_error = None
        is_native_loader = bool(
            resolved_exe
            and plugin.exe_names
            and plugin.deployment_root
            and resolved_exe
            not in [
                Path(os.path.abspath(Path(plugin.deployment_root) / name))
                for name in plugin.exe_names
            ]
        )
        observe_lifetime = target.runner == "steam" or proton_app_id is not None or is_native_loader
        if observe_lifetime:
            try:
                observer = GameProcessObserver(plugin, steam_app_id=effective_app_id)
            except ProcessObservationError as error:
                if (
                    hooks is not None
                    and tools_repo is not None
                    and tools_repo.get_post_launch_tools(game_key)
                ):
                    raise
                observation_error = str(error)
            else:
                session.observe(observer, post_hooks, start_timeout=start_timeout)

        def dispatched_external() -> None:
            session.dispatched(direct=False)
            if observation_error is not None:
                session.detach(observation_error)

        if target.runner == "direct":
            session.check_cancelled()
            result = self._launch_executable(
                plugin,
                plugin.deployment_root,
                target=target,
                on_exit=None if observe_lifetime else _post_launch_callback,
                executable=executable,
            )
            if observe_lifetime:
                dispatched_external()
            else:
                session.dispatched(direct=True)
            result.pre_launch_tools_ran = pre_launch_ran
            return result

        if target.runner == "steam":
            if effective_app_id:
                steam_url = f"steam://rungameid/{effective_app_id}"
                try:
                    session.check_cancelled()
                    if webbrowser.open(steam_url):
                        dispatched_external()
                        return LaunchResult(
                            game_id=game_name,
                            target=target,
                            used_fallback=used_fallback,
                            fallback_reason=fallback_reason,
                            steam_offline_warning=steam_offline,
                            pre_launch_tools_ran=pre_launch_ran,
                        )
                    steam_executable = shutil.which("steam")
                    if steam_executable:
                        uri_process = subprocess.Popen([steam_executable, steam_url])
                        self._start_reaper(uri_process, lambda: uri_process.wait())
                        dispatched_external()
                        return LaunchResult(
                            game_id=game_name,
                            target=target,
                            used_fallback=used_fallback,
                            fallback_reason=fallback_reason,
                            steam_offline_warning=steam_offline,
                            pre_launch_tools_ran=pre_launch_ran,
                        )
                except Exception as e:
                    logger.warning("Failed to launch via Steam URL (%s): %s", steam_url, e)

            # Fallback to direct binary execution if Steam launch cannot proceed
            session.check_cancelled()
            result = self._launch_executable(
                plugin,
                plugin.deployment_root,
                target=target,
                on_exit=None if observe_lifetime else _post_launch_callback,
                executable=executable,
            )
            if observe_lifetime:
                dispatched_external()
            else:
                session.dispatched(direct=True)
            result.pre_launch_tools_ran = pre_launch_ran
            return result

        if proton_app_id:
            if executable is None:
                raise FileNotFoundError(
                    f"Cannot launch target '{target.name}': executable not resolved."
                )

            working_dir = _resolve_target_working_dir(
                plugin.deployment_root, target.working_dir, executable.path.parent
            )

            session.check_cancelled()
            executable.check_current()
            proc = self.proton_service.launch_proton_executable(
                process_key=game_key,
                steam_app_id=proton_app_id,
                executable_path=executable.path,
                working_dir=working_dir,
                args=target.command_args,
                env_overrides=target.env_vars,
                plugin=plugin,
                require_initialized_prefix=True,
                on_exit_callback=None,
            )
            dispatched_external()
            log_path = config.logs_dir / "launch" / f"{plugin.domain_name}.log"
            return LaunchResult(
                game_id=game_name,
                target=target,
                used_fallback=used_fallback,
                fallback_reason=fallback_reason,
                steam_offline_warning=steam_offline,
                pid=proc.pid,
                log_path=log_path,
                pre_launch_tools_ran=pre_launch_ran,
            )

        # Native runner
        if executable is None:
            raise FileNotFoundError(
                f"Cannot launch target '{target.name}': executable not resolved."
            )

        resolved_exe = executable.path
        working_dir = _resolve_target_working_dir(
            plugin.deployment_root, target.working_dir, resolved_exe.parent
        )

        raw_args = getattr(target, "command_args", None)
        args = shlex.split(raw_args) if isinstance(raw_args, str) and raw_args.strip() else []
        cmd = [str(resolved_exe), *args]
        env = os.environ.copy()
        if target.env_vars:
            env.update(target.env_vars)

        now_str = datetime.now().isoformat()
        header = [
            f"{'=' * 70}\n",
            f"--- Launching native binary: {resolved_exe.name} at {now_str} ---\n",
            f"Command: {shlex.join(cmd)}\n",
            f"Working Directory: {working_dir}\n",
            f"{'=' * 70}\n\n",
        ]

        # Run pre-spawn checks before rotating retained launch logs
        session.check_cancelled()
        if executable.may_set_mode:
            executable.ensure_owner_executable()
        executable.check_current()

        log_path, log_handle = ProtonExecutionService.rotate_and_open_launch_log(
            plugin.domain_name, header
        )

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(working_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=env,
            )
        except Exception:
            log_handle.close()
            old_path = log_path.with_name(f"{log_path.name}.old")
            if old_path.is_file() and not old_path.is_symlink():
                try:
                    os.replace(old_path, log_path)
                except OSError as err:
                    logger.debug("Failed restoring prior launch log '%s': %s", log_path, err)
            raise

        with self._launch_state_lock:
            self._active_processes[game_key] = proc
        if observe_lifetime:
            dispatched_external()
        else:
            session.dispatched(direct=True)

        def _native_reaper() -> None:
            if proc.stdout is not None and hasattr(proc.stdout, "read"):
                _drain_stream_bounded(proc.stdout, log_handle, MAX_LAUNCH_LOG_BYTES)
            ret = proc.wait()
            try:
                log_handle.close()
            except Exception as e:
                logger.debug("Failed closing log handle for %s: %s", game_key, e)
            self._forget_process(game_key, proc)
            if not observe_lifetime:
                _post_launch_callback(ret)

        try:
            self._start_reaper(proc, _native_reaper)
        except RuntimeError:
            log_handle.close()
            self._forget_process(game_key, proc)
            raise

        return LaunchResult(
            game_id=game_name,
            target=target,
            used_fallback=used_fallback,
            fallback_reason=fallback_reason,
            steam_offline_warning=steam_offline,
            pid=proc.pid,
            log_path=log_path,
            pre_launch_tools_ran=pre_launch_ran,
        )
