"""Canonical Proton and protontricks loader execution service."""

from __future__ import annotations

import io
import logging
import os
import shlex
import shutil
import subprocess
import threading
from collections.abc import Callable
from copy import copy
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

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
from dunamodmanager.core.services.steam.vdf import SteamVdfService

if TYPE_CHECKING:
    from dunamodmanager.core.plugins.base import BaseGamePlugin

logger = logging.getLogger(__name__)

FLATPAK_PROTONTRICKS_ID = "com.github.Matoking.protontricks"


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
            return [
                flatpak_cmd,
                "run",
                "--command=protontricks-launch",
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

        # 1. Existing WINEDLLOVERRIDES from env
        existing = env.get("WINEDLLOVERRIDES", "")
        if existing:
            for part in existing.split(";"):
                if "=" in part:
                    k, v = part.split("=", 1)
                    if k.strip():
                        overrides[k.strip().lower().removesuffix(".dll")] = v.strip()

        # 2. Extract Steam LaunchOptions WINEDLLOVERRIDES via SteamVdfService
        if steam_app_id and self.vdf_service:
            raw_opts = self.vdf_service.get_launch_options(steam_app_id)
            compatdata = resolve_compatdata_override(raw_opts, steam_app_id)
            if compatdata is not None and compatdata.is_absolute():
                env["STEAM_COMPAT_DATA_PATH"] = str(compatdata)
            vdf_overrides = self.vdf_service.parse_env_overrides_from_launch_options(raw_opts)
            for k, v in vdf_overrides.items():
                overrides[k.strip().lower().removesuffix(".dll")] = v.strip()

        # 3. Evaluate active non-ignored proxy_overrides via ProtonEnvironmentService
        if plugin and self.env_service:
            eval_results = self.env_service.evaluate_game_overrides(plugin)
            ignored = {d.strip().lower().removesuffix(".dll") for d in plugin.ignored_dll_overrides}
            for res in eval_results:
                dll_key = res.rule.target_dll.strip().lower().removesuffix(".dll")
                if dll_key not in ignored and res.rule.override_type:
                    overrides[dll_key] = res.rule.override_type

        # 4. Merge explicit env_overrides
        if env_overrides:
            for ek, ev in env_overrides.items():
                if ek == "WINEDLLOVERRIDES":
                    for part in ev.split(";"):
                        if "=" in part:
                            k, v = part.split("=", 1)
                            if k.strip():
                                overrides[k.strip().lower().removesuffix(".dll")] = v.strip()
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
        """Rotates existing session launch log to .log.old and opens a fresh log file."""
        launch_dir = config.logs_dir / "launch"
        launch_dir.mkdir(parents=True, exist_ok=True)
        log_path = launch_dir / f"{domain_name}.log"

        if log_path.exists() and log_path.is_file():
            try:
                if log_path.stat().st_size > 0:
                    old_path = launch_dir / f"{domain_name}.log.old"
                    log_path.replace(old_path)
            except OSError as e:
                logger.debug("Failed rotating log %s: %s", log_path, e)

        if header_lines:
            header_text = "".join(header_lines)
            log_path.write_text(header_text, encoding="utf-8")
            handle = open(log_path, "ab")
        else:
            handle = open(log_path, "wb")

        return log_path, handle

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
            prefix_dir = (
                find_proton_prefix(plugin, vdf_service=self.vdf_service) if plugin else None
            )
            if env_overrides is not None and "STEAM_COMPAT_DATA_PATH" in env_overrides:
                override = Path(env_overrides["STEAM_COMPAT_DATA_PATH"])
                prefix_dir = override / "pfx" if override.is_absolute() else None
            if prefix_dir is None or not self.reg_service.is_prefix_initialized(prefix_dir):
                raise RuntimeError(
                    f"Proton prefix for Steam App ID '{steam_app_id}' is not initialized. "
                    "Please launch the vanilla game once via Steam to initialize its Proton prefix."
                )

        cmd = self.build_proton_command(
            steam_app_id=steam_app_id,
            executable_path=executable_path,
            args=args,
            executable_display_name=plugin.display_name if plugin else None,
        )
        env = self.build_launch_environment(plugin, steam_app_id, env_overrides=env_overrides)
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
