"""Canonical Proton and protontricks loader execution service."""

from __future__ import annotations

import fcntl
import io
import logging
import os
import re
import shlex
import shutil
import stat
import subprocess
import threading
from collections.abc import Callable, Mapping
from copy import copy
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from dunamodmanager.core.config import config
from dunamodmanager.core.dev import dev_harness
from dunamodmanager.core.models.process_execution import ProcessSnapshot
from dunamodmanager.core.plugins.paths import find_proton_prefix, resolve_compatdata_override
from dunamodmanager.core.services.process_execution_service import (
    ProcessCallback,
    ProcessExecutionService,
)
from dunamodmanager.core.services.proton.environment import ProtonEnvironmentService
from dunamodmanager.core.services.proton.registry import ProtonPrefixRegService
from dunamodmanager.core.services.steam.vdf import SteamVdfService, parse_winedlloverrides

if TYPE_CHECKING:
    from dunamodmanager.core.plugins.base import BaseGamePlugin

logger = logging.getLogger(__name__)

FLATPAK_PROTONTRICKS_ID = "com.github.Matoking.protontricks"
MAX_LAUNCH_LOG_BYTES = 5 * 1024 * 1024

_SAFE_LOG_DOMAIN_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_FLATPAK_FORWARD_ENV_KEYS = (
    "SteamAppId",
    "SteamGameId",
    "WINEDLLOVERRIDES",
    "STEAM_COMPAT_DATA_PATH",
    "STEAM_COMPAT_CLIENT_INSTALL_PATH",
    "PROTON_LOG",
    "PROTON_LOG_DIR",
    "PROTON_USE_WINED3D",
    "PROTON_NO_ESYNC",
    "PROTON_NO_FSYNC",
)
_LAUNCH_LOG_LOCKS_GUARD = threading.Lock()
_LAUNCH_LOG_LOCKS: dict[Path, threading.Lock] = {}


def _get_launch_log_lock(path: Path) -> threading.Lock:
    with _LAUNCH_LOG_LOCKS_GUARD:
        lock = _LAUNCH_LOG_LOCKS.get(path)
        if lock is None:
            lock = threading.Lock()
            _LAUNCH_LOG_LOCKS[path] = lock
        return lock


def _sanitize_launch_log_domain(domain_name: str, launch_dir: Path) -> str:
    """Validate domain_name as a single safe filename segment contained inside launch_dir."""
    if not isinstance(domain_name, str):
        raise ValueError("Invalid launch log domain name")
    clean = domain_name.strip()
    if (
        not clean
        or clean in (".", "..")
        or "/" in clean
        or "\\" in clean
        or "\x00" in clean
        or not _SAFE_LOG_DOMAIN_RE.match(clean)
    ):
        raise ValueError(f"Unsafe launch log domain name: {domain_name!r}")
    resolved_dir = launch_dir.resolve(strict=False)
    for suffix in (".log", ".log.old"):
        candidate_path = launch_dir / f"{clean}{suffix}"
        _reject_symlink_or_non_regular(candidate_path)
        candidate = candidate_path.resolve(strict=False)
        if candidate.parent != resolved_dir:
            raise ValueError(f"Launch log path escapes logs directory: {domain_name!r}")
    return clean


def _reject_symlink_or_non_regular(path: Path) -> os.stat_result | None:
    """Return lstat result if path is a regular file, None if absent, or raise if unsafe."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"Refusing to follow symlink for log file: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise IsADirectoryError(f"Log path is not a regular file: {path}")
    return st


class ProtonExecutionService:
    """Canonical service for executing Windows binaries inside a game's Proton prefix."""

    def __init__(
        self,
        vdf_service: SteamVdfService | None = None,
        reg_service: ProtonPrefixRegService | None = None,
        env_service: ProtonEnvironmentService | None = None,
    ) -> None:
        self.process_service = ProcessExecutionService()
        self._running_processes: dict[str, subprocess.Popen[bytes]] = {}
        self._lock = threading.RLock()
        self.vdf_service = vdf_service or SteamVdfService()
        self.reg_service = reg_service or ProtonPrefixRegService()
        self.env_service = env_service or ProtonEnvironmentService(
            vdf_service=self.vdf_service, reg_service=self.reg_service
        )

    @staticmethod
    def is_flatpak_protontricks_available() -> bool:
        """Checks if Flatpak protontricks is installed on the system."""
        if not shutil.which("flatpak"):
            return False
        flatpak_dirs = [
            Path(f"/var/lib/flatpak/app/{FLATPAK_PROTONTRICKS_ID}"),
            Path.home() / f".local/share/flatpak/app/{FLATPAK_PROTONTRICKS_ID}",
        ]
        return any(p.exists() and p.is_dir() for p in flatpak_dirs)

    @classmethod
    def is_protontricks_available(cls) -> bool:
        """Checks if protontricks-launch, protontricks, or Flatpak protontricks is available."""
        if dev_harness.mock_proton:
            return True
        if shutil.which("protontricks-launch") or shutil.which("protontricks"):
            return True
        return cls.is_flatpak_protontricks_available()

    @classmethod
    def get_protontricks_path(cls) -> Path | None:
        """Returns the resolved Path to protontricks-launch, protontricks, or flatpak binary."""
        cmd = shutil.which("protontricks-launch") or shutil.which("protontricks")
        if cmd:
            return Path(cmd)
        if dev_harness.mock_proton:
            return Path("/usr/bin/protontricks")
        if cls.is_flatpak_protontricks_available():
            flatpak_cmd = shutil.which("flatpak")
            if flatpak_cmd:
                return Path(flatpak_cmd)
        return None

    @staticmethod
    def is_steam_running() -> bool:
        """Checks /proc to determine if native Steam or Flatpak Steam is actively running."""
        proc_dir = Path("/proc")
        if not proc_dir.exists():
            return False
        try:
            for entry in proc_dir.iterdir():
                if not entry.name.isdigit():
                    continue
                try:
                    comm_file = entry / "comm"
                    if comm_file.exists():
                        comm = (
                            comm_file.read_text(encoding="utf-8", errors="ignore").strip().lower()
                        )
                        if comm in ("steam", "steamwebhelper"):
                            return True

                    cmdline_file = entry / "cmdline"
                    if cmdline_file.exists():
                        cmdline = cmdline_file.read_text(encoding="utf-8", errors="ignore").lower()
                        if "com.valvesoftware.steam" in cmdline:
                            return True
                        parts = cmdline.split("\x00")
                        if parts and parts[0]:
                            first_arg = Path(parts[0]).name.lower()
                            if first_arg in ("steam", "steamwebhelper"):
                                return True
                except (PermissionError, FileNotFoundError, ProcessLookupError) as e:
                    logger.debug("Process read skipped for %s: %s", entry.name, e)
                    continue
        except Exception as e:
            logger.debug("Failed scanning /proc for Steam processes: %s", e)
        return False

    def build_proton_command(
        self,
        steam_app_id: str | int | None,
        executable_path: Path,
        args: list[str] | str | None = None,
        executable_display_name: str | None = None,
        env_vars: Mapping[str, str] | None = None,
    ) -> list[str]:
        """Constructs the protontricks command line for launching inside the prefix."""
        if not steam_app_id:
            display = executable_display_name or executable_path.name
            raise ValueError(
                f"Cannot launch '{display}' via Proton: Steam App ID is not configured."
            )

        extra_args: list[str] = []
        if isinstance(args, str):
            extra_args = shlex.split(args) if args.strip() else []
        elif isinstance(args, (list, tuple)):
            extra_args = [str(a) for a in args]

        # 1. protontricks-launch on PATH
        protontricks_launch = shutil.which("protontricks-launch")
        if protontricks_launch:
            return [
                protontricks_launch,
                "--appid",
                str(steam_app_id),
                str(executable_path),
                *extra_args,
            ]

        # 2. protontricks on PATH
        protontricks = shutil.which("protontricks")
        if protontricks:
            quoted_exe = shlex.quote(str(executable_path))
            arg_str = f" {shlex.join(extra_args)}" if extra_args else ""
            return [
                protontricks,
                "-c",
                f"wine {quoted_exe}{arg_str}",
                str(steam_app_id),
            ]

        # 3. Flatpak protontricks
        if self.is_flatpak_protontricks_available():
            flatpak_cmd = shutil.which("flatpak") or "flatpak"
            source_env = env_vars if env_vars is not None else os.environ
            env_flags: list[str] = [
                f"--env=SteamAppId={source_env.get('SteamAppId') or str(steam_app_id)}",
                f"--env=SteamGameId={source_env.get('SteamGameId') or str(steam_app_id)}",
            ]
            for key in _FLATPAK_FORWARD_ENV_KEYS:
                if key in ("SteamAppId", "SteamGameId"):
                    continue
                val = source_env.get(key)
                if val:
                    env_flags.append(f"--env={key}={val}")
            return [
                flatpak_cmd,
                "run",
                "--command=protontricks-launch",
                *env_flags,
                FLATPAK_PROTONTRICKS_ID,
                "--appid",
                str(steam_app_id),
                str(executable_path),
                *extra_args,
            ]

        # 4. dev_harness mock
        if dev_harness.mock_proton:
            quoted_exe = shlex.quote(str(executable_path))
            arg_str = f" {shlex.join(extra_args)}" if extra_args else ""
            return [
                "/usr/bin/protontricks",
                "-c",
                f"wine {quoted_exe}{arg_str}",
                str(steam_app_id),
            ]

        display = executable_display_name or executable_path.name
        raise FileNotFoundError(
            f"Cannot launch '{display}': protontricks is not installed on PATH or via Flatpak. "
            "Please install protontricks or protontricks-launch via your package manager."
        )

    def build_launch_environment(
        self,
        plugin: BaseGamePlugin | None,
        steam_app_id: str | int,
        env_overrides: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """Constructs environment variables including SteamAppId and merged G5 WINEDLLOVERRIDES."""
        env = os.environ.copy()
        if steam_app_id:
            env["SteamAppId"] = str(steam_app_id)
            env["SteamGameId"] = str(steam_app_id)

        overrides: dict[str, str] = {}

        # 1. Existing WINEDLLOVERRIDES from env (comma-grouped and '*' normalized)
        existing = env.get("WINEDLLOVERRIDES", "")
        if existing:
            overrides.update(parse_winedlloverrides(existing))

        # 2. Extract Steam LaunchOptions WINEDLLOVERRIDES via SteamVdfService
        if steam_app_id and self.vdf_service:
            raw_opts = self.vdf_service.get_launch_options(steam_app_id)
            compatdata = resolve_compatdata_override(raw_opts, steam_app_id)
            if compatdata is not None and compatdata.is_absolute():
                env["STEAM_COMPAT_DATA_PATH"] = str(compatdata)
            vdf_overrides = self.vdf_service.parse_env_overrides_from_launch_options(raw_opts)
            for k, v in vdf_overrides.items():
                dll_key = k.strip().lstrip("*").lower().removesuffix(".dll")
                if dll_key:
                    overrides[dll_key] = v.strip()

        # 3. Evaluate active non-ignored proxy_overrides without clobbering explicit user values
        if plugin and self.env_service:
            eval_results = self.env_service.evaluate_game_overrides(plugin)
            ignored = {d.strip().lower().removesuffix(".dll") for d in plugin.ignored_dll_overrides}
            for res in eval_results:
                dll_key = res.rule.target_dll.strip().lstrip("*").lower().removesuffix(".dll")
                if dll_key and dll_key not in ignored and res.rule.override_type:
                    overrides.setdefault(dll_key, res.rule.override_type)

        # 4. Merge explicit env_overrides (comma-grouped and '*' normalized)
        if env_overrides:
            for ek, ev in env_overrides.items():
                if ek == "WINEDLLOVERRIDES":
                    overrides.update(parse_winedlloverrides(ev))
                else:
                    env[ek] = ev

        if overrides:
            env["WINEDLLOVERRIDES"] = ";".join(f"{k}={v}" for k, v in overrides.items())

        return env

    @staticmethod
    def rotate_and_open_launch_log(
        domain_name: str,
        header_lines: list[str] | None = None,
    ) -> tuple[Path, io.BufferedWriter]:
        """Safely rotates existing session launch log to .log.old and opens a fresh log file.

        Validates domain_name as a single safe segment inside logs_dir / "launch",
        rejects symlinks and non-regular files on both active and rotated slots,
        and serializes concurrent rotation with an advisory lock.
        """
        launch_dir = config.logs_dir / "launch"
        safe_domain = _sanitize_launch_log_domain(domain_name, launch_dir)
        launch_dir.mkdir(parents=True, exist_ok=True)
        log_path = launch_dir / f"{safe_domain}.log"
        old_path = launch_dir / f"{safe_domain}.log.old"
        lock_path = launch_dir / f".{safe_domain}.log.lock"

        thread_lock = _get_launch_log_lock(log_path.resolve(strict=False))
        with thread_lock:
            lock_fd = os.open(
                lock_path,
                os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                log_st = _reject_symlink_or_non_regular(log_path)
                _reject_symlink_or_non_regular(old_path)

                if log_st is not None and log_st.st_size > 0:
                    os.replace(log_path, old_path)

                open_flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(log_path, open_flags, 0o600)
                try:
                    handle = os.fdopen(fd, "wb")
                except Exception:
                    os.close(fd)
                    raise
                if header_lines:
                    handle.write("".join(header_lines).encode("utf-8"))
                    handle.flush()
                return log_path, handle
            finally:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except OSError as err:
                    logger.debug("Failed unlocking launch log lock fd: %s", err)
                try:
                    os.close(lock_fd)
                except OSError as err:
                    logger.debug("Failed closing launch log lock fd: %s", err)

    def launch_proton_executable(
        self,
        process_key: str,
        steam_app_id: str | int,
        executable_path: Path,
        working_dir: Path | None = None,
        args: list[str] | str | None = None,
        env_overrides: dict[str, str] | None = None,
        log_path: Path | None = None,
        plugin: BaseGamePlugin | None = None,
        require_initialized_prefix: bool = True,
        on_exit_callback: Callable[[int], None] | None = None,
        on_state_callback: ProcessCallback | None = None,
    ) -> subprocess.Popen[bytes]:
        """Spawns the Windows executable inside Proton with log capture and reaping."""
        if not steam_app_id:
            raise ValueError("Steam App ID is not configured")
        if plugin and str(plugin.steam_app_id) != str(steam_app_id):
            plugin = copy(plugin)
            plugin.steam_app_id = str(steam_app_id)
        if require_initialized_prefix:
            lookup_plugin: Any = (
                plugin
                if plugin is not None
                else SimpleNamespace(steam_app_id=str(steam_app_id), deployment_root=working_dir)
            )
            prefix_dir = find_proton_prefix(lookup_plugin, vdf_service=self.vdf_service)
            if env_overrides is not None and "STEAM_COMPAT_DATA_PATH" in env_overrides:
                override = Path(env_overrides["STEAM_COMPAT_DATA_PATH"])
                prefix_dir = override / "pfx" if override.is_absolute() else None
            if prefix_dir is None or not self.reg_service.is_prefix_initialized(prefix_dir):
                raise RuntimeError(
                    f"Proton prefix for Steam App ID '{steam_app_id}' is not initialized. "
                    "Please launch the vanilla game once via Steam to initialize its Proton prefix."
                )

        env = self.build_launch_environment(plugin, steam_app_id, env_overrides=env_overrides)
        cmd = self.build_proton_command(
            steam_app_id=steam_app_id,
            executable_path=executable_path,
            args=args,
            executable_display_name=plugin.display_name if plugin else None,
            env_vars=env,
        )
        cwd = str(working_dir) if working_dir else str(executable_path.parent)
        domain = plugin.domain_name if plugin else str(steam_app_id)
        now_str = datetime.now().isoformat()
        header = [
            f"{'=' * 70}\n",
            f"--- Launching via Proton: {executable_path.name} at {now_str} ---\n",
            f"Steam App ID: {steam_app_id}\n",
            f"Command: {shlex.join(cmd)}\n",
            f"Working Directory: {cwd}\n",
            f"WINEDLLOVERRIDES: {env.get('WINEDLLOVERRIDES', 'None')}\n",
            f"{'=' * 70}\n\n",
        ]

        if log_path is not None:

            def notify(snapshot: ProcessSnapshot) -> None:
                if on_state_callback:
                    on_state_callback(snapshot)
                if snapshot.returncode is not None and on_exit_callback:
                    on_exit_callback(snapshot.returncode)

            return self.process_service.launch(
                process_key,
                cmd,
                Path(cwd),
                env,
                log_path,
                "".join(header),
                callback=notify,
                tracking_scope="proton_wrapper",
            )

        resolved_log_path, log_handle = self.rotate_and_open_launch_log(domain, header)

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                env=env,
            )
        except Exception:
            log_handle.close()
            raise

        with self._lock:
            self._running_processes[process_key] = proc

        logger.info(
            "Launched Proton executable '%s' (PID %d) for process key '%s'. Log: %s",
            executable_path.name,
            proc.pid,
            process_key,
            resolved_log_path,
        )

        def _reaper() -> None:
            ret = proc.wait()
            try:
                log_handle.close()
            except Exception as e:
                logger.debug("Failed closing log handle for %s: %s", process_key, e)
            with self._lock:
                if self._running_processes.get(process_key) is proc:
                    self._running_processes.pop(process_key, None)
            if on_exit_callback:
                try:
                    on_exit_callback(ret)
                except Exception as e:
                    logger.warning("Error in on_exit_callback for '%s': %s", process_key, e)

        reaper_thread = threading.Thread(
            target=_reaper,
            daemon=True,
            name=f"proton-reaper-{process_key}",
        )
        try:
            reaper_thread.start()
        except RuntimeError:
            try:
                if proc.poll() is None:
                    proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
            finally:
                try:
                    log_handle.close()
                finally:
                    with self._lock:
                        if self._running_processes.get(process_key) is proc:
                            self._running_processes.pop(process_key, None)
            raise
        return proc

    def is_running(self, process_key: str) -> bool:
        """Checks if a tracked process key is actively running."""
        if self.process_service.is_running(process_key):
            return True
        with self._lock:
            proc = self._running_processes.get(process_key)
            if proc is None:
                return False
            if proc.poll() is None:
                return True
            self._running_processes.pop(process_key, None)
            return False

    def terminate_process(self, process_key: str) -> bool:
        """Terminates an actively running Proton process."""
        if self.process_service.is_running(process_key):
            return self.process_service.terminate(process_key)
        with self._lock:
            proc = self._running_processes.get(process_key)
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                    self._running_processes.pop(process_key, None)
                    return True
                except Exception as e:
                    logger.warning("Failed terminating process %s: %s", process_key, e)
            return False

    def get_running_process(self, process_key: str) -> subprocess.Popen[bytes] | None:
        """Returns the running Popen instance for process_key if active."""
        managed = self.process_service.get_running_process(process_key)
        if managed is not None:
            return managed
        with self._lock:
            proc = self._running_processes.get(process_key)
            if proc and proc.poll() is None:
                return proc
            return None
