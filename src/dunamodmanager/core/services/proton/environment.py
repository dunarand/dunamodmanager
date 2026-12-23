"""Proton environment orchestrator for DLL overrides and framework onboarding."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dunamodmanager.core.config import config
from dunamodmanager.core.models.enums import OverrideStatus, ProtonPrefixState
from dunamodmanager.core.plugins import plugin_registry
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentManifest, ProxyOverrideRule
from dunamodmanager.core.plugins.paths import find_proton_prefix
from dunamodmanager.core.services.game_executable import authorize_game_executable
from dunamodmanager.core.services.proton.binary_inspector import (
    BinaryFormat,
    inspect_binary_format,
)
from dunamodmanager.core.services.proton.detector import (
    ProxyDllDetector,
    _resolve_case_insensitive_rel,
)
from dunamodmanager.core.services.proton.registry import ProtonPrefixRegService
from dunamodmanager.core.services.steam.vdf import (
    SteamVdfService,
    is_override_mode_satisfied,
)

logger = logging.getLogger(__name__)


@dataclass
class OverrideEvaluationResult:
    """Result of evaluating a single ProxyOverrideRule for a game."""

    rule: ProxyOverrideRule
    status: OverrideStatus
    prefix_state: ProtonPrefixState
    prefix_path: Path | None = None
    matched_files: list[str] = field(default_factory=list)
    all_probes_present: bool = False
    prefix_override_value: str | None = None
    steam_override_value: str | None = None
    merged_launch_options: str = ""
    is_linux_native: bool = False
    linux_loader_executable: bool = True
    unmanaged_windows_dlls: list[str] = field(default_factory=list)
    linux_wrapper_name: str = ""

    @property
    def target_dll(self) -> str:
        return self.rule.target_dll

    @property
    def is_satisfied(self) -> bool:
        """True if the override is configured in prefix, Steam, both, or explicitly ignored."""
        return self.status in (
            OverrideStatus.SATISFIED_PREFIX,
            OverrideStatus.SATISFIED_STEAM,
            OverrideStatus.SATISFIED_BOTH,
            OverrideStatus.IGNORED,
        )

    @property
    def can_apply_to_prefix(self) -> bool:
        """True only when the Proton prefix has been initialized and is not busy."""
        return self.prefix_state == ProtonPrefixState.READY and self.prefix_path is not None


class ProtonEnvironmentService:
    """
    Central orchestrator for Proton DLL override detection, prefix registry updates,
    Steam LaunchOptions diagnostics, and framework onboarding state.
    """

    def __init__(
        self,
        vdf_service: SteamVdfService | None = None,
        reg_service: ProtonPrefixRegService | None = None,
        detector: ProxyDllDetector | None = None,
        registry: Any = None,
    ) -> None:
        self.vdf_service = vdf_service or SteamVdfService()
        self.reg_service = reg_service or ProtonPrefixRegService()
        self.detector = detector or ProxyDllDetector()
        self._plugin_registry: Any = registry or plugin_registry

    def detect_installed_binary_platform(self, plugin: BaseGamePlugin) -> str:
        """
        Detects whether the currently installed game in deployment_root is a Windows build
        (running via Proton/Wine) or a native Linux ELF build.

        Returns:
            - 'windows': If a declared or discovered Windows .exe exists.
            - 'linux': If a native Linux binary or Unix Doorstop loader exists without any .exe.
            - 'unknown': If deployment_root is unconfigured, missing, or empty/ambiguous.
        """
        dep_root = Path(plugin.deployment_root) if plugin.deployment_root else None
        if dep_root is None or not dep_root.is_dir():
            return "unknown"

        win_exes = [e for e in plugin.exe_names if e.lower().endswith(".exe")]
        linux_exes = [e for e in plugin.exe_names if not e.lower().endswith(".exe")]

        has_win_exe = False
        if win_exes:
            for exe in win_exes:
                resolved = _resolve_case_insensitive_rel(dep_root, exe)
                if resolved is not None:
                    fmt = inspect_binary_format(resolved)
                    if fmt == BinaryFormat.ELF:
                        continue
                    has_win_exe = True
                    break
        else:
            try:
                for child in dep_root.iterdir():
                    if child.is_file() and child.name.lower().endswith(".exe"):
                        fmt = inspect_binary_format(child)
                        if fmt != BinaryFormat.ELF:
                            has_win_exe = True
                            break
            except OSError as e:
                logger.debug("Failed listing deployment_root %s for exe detection: %s", dep_root, e)

        if has_win_exe:
            return "windows"

        has_linux_exe = False
        if linux_exes:
            for exe in linux_exes:
                resolved = _resolve_case_insensitive_rel(dep_root, exe)
                if resolved is not None:
                    fmt = inspect_binary_format(resolved)
                    if fmt == BinaryFormat.ELF:
                        has_linux_exe = True
                        break
                    if fmt in (BinaryFormat.PE_MANAGED_CIL, BinaryFormat.PE_NATIVE_WINDOWS):
                        return "windows"
                    has_linux_exe = True
                    break

        has_unix_loader = False
        for loader_name in (
            "run_bepinex.sh",
            "start_game_bepinex.sh",
            "start_server_bepinex.sh",
            "doorstop_libs/libdoorstop_x64.so",
            "doorstop_libs/libdoorstop_x86.so",
            "libdoorstop.so",
        ):
            if _resolve_case_insensitive_rel(dep_root, loader_name) is not None:
                has_unix_loader = True
                break

        if has_linux_exe or has_unix_loader:
            return "linux"

        return "unknown"

    def is_proton_environment_applicable(
        self,
        plugin: BaseGamePlugin,
        prefix_dir: Path | None = None,
        has_explicit_artifacts: bool = False,
    ) -> bool:
        """
        Determines whether the Proton DLL override subsystem applies to `plugin`.
        Prevents false positives on Linux-native games (e.g. Stardew Valley) or
        Linux-native builds of dual-platform games (e.g. native Valheim / Hollow Knight / Silksong).
        """
        if not plugin.proxy_overrides:
            return False

        if plugin.launch_method and plugin.launch_method.strip().lower() == "native":
            return False

        dep_root = Path(plugin.deployment_root) if plugin.deployment_root else None
        resolved_prefix = prefix_dir if prefix_dir is not None else find_proton_prefix(plugin)

        if dep_root is not None and dep_root.is_dir():
            platform = self.detect_installed_binary_platform(plugin)
            if platform == "windows":
                return True
            if platform == "linux":
                # Stale or pre-allocated compatdata/<app_id>/pfx directory MUST NOT cause
                # native Linux installations to be treated as Proton environments.
                return False

            # If platform is unknown, fall back to prefix check
            if resolved_prefix is not None and resolved_prefix.is_dir():
                return True
            return False

        # When deployment_root is not on disk yet, require prefix_dir or explicit artifacts
        return resolved_prefix is not None or has_explicit_artifacts

    def evaluate_game_overrides(
        self,
        plugin: BaseGamePlugin,
        deployed_paths: list[Path] | None = None,
        manifest: DeploymentManifest | None = None,
        prefix_dir: Path | None = None,
        include_inactive_onboarding: bool = False,
    ) -> list[OverrideEvaluationResult]:
        """
        Evaluates whether required proxy DLLs for the active deployment
        or game framework are properly satisfied in user.reg or Steam LaunchOptions.
        """
        resolved_prefix = prefix_dir if prefix_dir is not None else find_proton_prefix(plugin)
        has_explicit = bool(deployed_paths or (manifest and manifest.deployed_files))

        if not self.is_proton_environment_applicable(
            plugin, prefix_dir=resolved_prefix, has_explicit_artifacts=has_explicit
        ):
            return []

        prefix_state = self.reg_service.get_prefix_state(resolved_prefix)
        prefix_overrides = (
            self.reg_service.get_dll_overrides(resolved_prefix)
            if prefix_state != ProtonPrefixState.UNINITIALIZED
            else {}
        )

        raw_launch_opts: str | None = None
        if plugin.steam_app_id:
            raw_launch_opts = self.vdf_service.get_launch_options(plugin.steam_app_id)
        steam_overrides = self.vdf_service.parse_env_overrides_from_launch_options(raw_launch_opts)

        dep_root = Path(plugin.deployment_root) if plugin.deployment_root else None
        ignored_set = {d.strip().lower().removesuffix(".dll") for d in plugin.ignored_dll_overrides}
        onboarding_rule_id = (
            plugin.framework_onboarding.rule_id if plugin.framework_onboarding.enabled else ""
        )

        results: list[OverrideEvaluationResult] = []
        for rule in plugin.proxy_overrides:
            is_active, matched_files = self.detector.is_rule_deployed(
                rule,
                deployment_root=dep_root,
                deployed_paths=deployed_paths,
                manifest=manifest,
            )
            is_onboarding_rule = bool(onboarding_rule_id and rule.id == onboarding_rule_id)

            if not is_active and not (include_inactive_onboarding and is_onboarding_rule):
                continue

            all_probes = (
                self.detector.are_all_probes_present(rule, dep_root)
                if dep_root is not None
                else is_active
            )

            dll_key = rule.target_dll.strip().lower().removesuffix(".dll")
            pfx_val = prefix_overrides.get(dll_key)
            stm_val = steam_overrides.get(dll_key)

            in_prefix = is_override_mode_satisfied(pfx_val, rule.override_type)
            in_steam = is_override_mode_satisfied(stm_val, rule.override_type)
            steam_conflicts = stm_val is not None and not in_steam

            if dll_key in ignored_set:
                status = OverrideStatus.IGNORED
            elif steam_conflicts:
                status = OverrideStatus.MISSING
            elif in_prefix and in_steam:
                status = OverrideStatus.SATISFIED_BOTH
            elif in_prefix:
                status = OverrideStatus.SATISFIED_PREFIX
            elif in_steam:
                status = OverrideStatus.SATISFIED_STEAM
            else:
                status = OverrideStatus.MISSING

            merged_launch = self.vdf_service.merge_launch_options(
                raw_launch_opts, [f"{dll_key}={rule.override_type}"]
            )

            results.append(
                OverrideEvaluationResult(
                    rule=rule,
                    status=status,
                    prefix_state=prefix_state,
                    prefix_path=resolved_prefix,
                    matched_files=matched_files,
                    all_probes_present=all_probes,
                    prefix_override_value=pfx_val,
                    steam_override_value=stm_val,
                    merged_launch_options=merged_launch,
                )
            )

        return results

    def ensure_loader_executable(
        self, plugin: BaseGamePlugin, loader_name: str = "run_bepinex.sh"
    ) -> bool:
        """Make the selected onboarding wrapper executable if its target is authorized."""
        dep_root = Path(plugin.deployment_root) if plugin.deployment_root else None
        if dep_root is None or not dep_root.is_dir():
            return False
        if loader_name.lower() not in (
            "run_bepinex.sh",
            "start_game_bepinex.sh",
            "start_server_bepinex.sh",
        ):
            return False
        loader = _resolve_case_insensitive_rel(dep_root, loader_name)
        if loader is None or not loader.is_file():
            return False
        return authorize_game_executable(plugin, loader.absolute()).ensure_owner_executable()

    def evaluate_native_mod_compatibility(
        self,
        plugin: BaseGamePlugin,
        deployed_paths: list[Path] | None = None,
    ) -> list[str]:
        """
        Scans deployed mod files for unmanaged native Windows PE binaries (.dll)
        that will fail to load in a native Linux ELF game process.
        Returns a list of relative paths of offending unmanaged Windows DLLs.
        """
        dep_root = Path(plugin.deployment_root) if plugin.deployment_root else None
        candidates: list[Path] = []

        if deployed_paths:
            candidates = [p for p in deployed_paths if p.is_file() and p.suffix.lower() == ".dll"]
        elif dep_root is not None and dep_root.is_dir():
            # Scan mod locations (BepInEx/plugins/ and Managed mod folders)
            scan_dirs = [
                dep_root / "BepInEx" / "plugins",
                dep_root / "BepInEx" / "patchers",
            ]
            for sdir in scan_dirs:
                if sdir.is_dir():
                    try:
                        for item in sdir.rglob("*.dll"):
                            if item.is_file():
                                candidates.append(item)
                    except OSError as e:
                        logger.debug("Failed scanning %s: %s", sdir, e)

        offending: list[str] = []
        for cand in candidates:
            fmt = inspect_binary_format(cand)
            if fmt == BinaryFormat.PE_NATIVE_WINDOWS:
                rel = (
                    cand.relative_to(dep_root).as_posix()
                    if dep_root and cand.is_relative_to(dep_root)
                    else cand.name
                )
                offending.append(rel)

        return offending

    def evaluate_linux_framework_onboarding(
        self,
        plugin: BaseGamePlugin,
    ) -> OverrideEvaluationResult | None:
        """
        Evaluates framework onboarding for a Linux-native game install (e.g. Silksong with BepInEx).
        Checks for Linux Doorstop loader scripts, executable permissions, Steam LaunchOptions,
        and unmanaged Windows DLL compatibility.
        """
        if not plugin.framework_onboarding.enabled:
            return None

        target_id = plugin.framework_onboarding.rule_id
        rule = next((r for r in plugin.proxy_overrides if r.id == target_id), None)
        if rule is None:
            return None

        dep_root = Path(plugin.deployment_root) if plugin.deployment_root else None
        has_loader = False
        matched_files: list[str] = []
        detected_wrapper: str | None = None

        if dep_root is not None and dep_root.is_dir():
            for ldr in (
                "start_game_bepinex.sh",
                "run_bepinex.sh",
                "doorstop_libs/libdoorstop_x64.so",
                "libdoorstop.so",
            ):
                res = _resolve_case_insensitive_rel(dep_root, ldr)
                if res is not None:
                    has_loader = True
                    matched_files.append(res.relative_to(dep_root).as_posix())
                    if res.suffix.lower() == ".sh" and detected_wrapper is None:
                        detected_wrapper = res.name

        # If not deployed yet, inspect staging directories (including single-level wrapper dirs)
        if detected_wrapper is None:
            try:
                staging_root = config.get_game_staging_dir(plugin.game_id)
                if staging_root.is_dir():
                    candidate_dirs: list[Path] = []
                    for mod_dir in staging_root.iterdir():
                        if not mod_dir.is_dir():
                            continue
                        candidate_dirs.append(mod_dir)
                        try:
                            for sub in mod_dir.iterdir():
                                if sub.is_dir() and not sub.name.startswith("."):
                                    candidate_dirs.append(sub)
                        except OSError:
                            continue
                    for wrapper_cand in ("start_game_bepinex.sh", "run_bepinex.sh"):
                        if any(
                            _resolve_case_insensitive_rel(cdir, wrapper_cand) is not None
                            for cdir in candidate_dirs
                        ):
                            detected_wrapper = wrapper_cand
                            break
            except Exception as e:
                logger.debug("Failed inspecting staging dir for loader wrapper: %s", e)

        if target_id.lower() not in ("bepinex", "doorstop") and not has_loader:
            return None
        core_dll_present = False
        if dep_root is not None and dep_root.is_dir():
            core_dll = _resolve_case_insensitive_rel(dep_root, "BepInEx/core/BepInEx.dll")
            if core_dll is not None and core_dll.is_file():
                core_dll_present = True
                matched_files.append("BepInEx/core/BepInEx.dll")

        all_probes = has_loader and core_dll_present

        raw_launch_opts: str | None = None
        if plugin.steam_app_id:
            raw_launch_opts = self.vdf_service.get_launch_options(plugin.steam_app_id)

        if detected_wrapper is None and raw_launch_opts:
            if self.vdf_service.has_wrapper_in_launch_options(
                raw_launch_opts, "start_game_bepinex.sh"
            ):
                detected_wrapper = "start_game_bepinex.sh"
            elif self.vdf_service.has_wrapper_in_launch_options(raw_launch_opts, "run_bepinex.sh"):
                detected_wrapper = "run_bepinex.sh"

        wrapper_name = detected_wrapper or ""

        is_satisfied = (
            self.vdf_service.has_wrapper_in_launch_options(raw_launch_opts, wrapper_name)
            if wrapper_name
            else False
        )
        if not is_satisfied and raw_launch_opts:
            for alt in ("start_game_bepinex.sh", "run_bepinex.sh"):
                if alt != wrapper_name and self.vdf_service.has_wrapper_in_launch_options(
                    raw_launch_opts, alt
                ):
                    is_satisfied = True
                    wrapper_name = alt
                    break

        merged_launch = (
            self.vdf_service.merge_wrapper_launch_options(
                raw_launch_opts, f"./{wrapper_name} %command%"
            )
            if wrapper_name
            else ""
        )

        wrapper_path = (
            _resolve_case_insensitive_rel(dep_root, wrapper_name)
            if (dep_root and wrapper_name)
            else None
        )
        is_exec = wrapper_path is None or os.access(wrapper_path, os.X_OK)

        status = OverrideStatus.SATISFIED_STEAM if is_satisfied else OverrideStatus.MISSING
        unmanaged_dlls = self.evaluate_native_mod_compatibility(plugin)

        return OverrideEvaluationResult(
            rule=rule,
            status=status,
            prefix_state=ProtonPrefixState.NOT_APPLICABLE,
            prefix_path=None,
            matched_files=matched_files,
            all_probes_present=all_probes,
            prefix_override_value=None,
            steam_override_value=raw_launch_opts,
            merged_launch_options=merged_launch,
            is_linux_native=True,
            linux_loader_executable=is_exec,
            unmanaged_windows_dlls=unmanaged_dlls,
            linux_wrapper_name=wrapper_name,
        )

    def evaluate_framework_onboarding(
        self,
        plugin: BaseGamePlugin,
        prefix_dir: Path | None = None,
    ) -> OverrideEvaluationResult | None:
        """
        Evaluates the primary framework onboarding rule for a framework-centric game,
        even before the framework's files are deployed.
        Handles both Windows (Proton) and Linux-native game installations.
        """
        if not plugin.framework_onboarding.enabled:
            return None

        platform = self.detect_installed_binary_platform(plugin)
        if platform == "linux":
            return self.evaluate_linux_framework_onboarding(plugin)

        results = self.evaluate_game_overrides(
            plugin,
            prefix_dir=prefix_dir,
            include_inactive_onboarding=True,
        )
        target_id = plugin.framework_onboarding.rule_id
        for res in results:
            if not target_id or res.rule.id == target_id:
                return res
        return None

    def apply_prefix_override(
        self,
        plugin: BaseGamePlugin,
        dll_name: str,
        override_type: str = "native,builtin",
        prefix_dir: Path | None = None,
    ) -> bool:
        """Apply a DLL override to the game's Proton prefix user.reg if initialized and ready."""
        resolved_prefix = prefix_dir if prefix_dir is not None else find_proton_prefix(plugin)
        if resolved_prefix is None:
            return False
        return self.reg_service.set_dll_override(resolved_prefix, dll_name, override_type)

    def is_framework_onboarding_dismissed(self, game_id: str) -> bool:
        """Checks if the user clicked 'I know what I'm doing' for this game."""
        plugin: BaseGamePlugin | None = self._plugin_registry.find_plugin(game_id)
        if plugin is None:
            return False
        return bool(plugin.dismissed_framework_onboarding)

    def dismiss_framework_onboarding(self, game_id: str, dismissed: bool = True) -> None:
        """Persists the dismissal flag to the per-game sparse YAML overlay."""
        plugin: BaseGamePlugin | None = self._plugin_registry.find_plugin(game_id)
        if plugin is not None:
            plugin.dismissed_framework_onboarding = bool(dismissed)
            self._plugin_registry.save_plugin(plugin)

    def is_dll_override_ignored(self, game_id: str, dll_name: str) -> bool:
        """Checks if a specific DLL override warning is ignored for this game."""
        plugin: BaseGamePlugin | None = self._plugin_registry.find_plugin(game_id)
        if plugin is None:
            return False
        clean_dll = dll_name.strip().lower().removesuffix(".dll")
        return clean_dll in {d.lower().removesuffix(".dll") for d in plugin.ignored_dll_overrides}

    def ignore_dll_override(self, game_id: str, dll_name: str, ignored: bool = True) -> None:
        """Persists or removes a DLL override from the per-game ignored_dll_overrides list."""
        plugin: BaseGamePlugin | None = self._plugin_registry.find_plugin(game_id)
        if plugin is None:
            return
        clean_dll = dll_name.strip().lower().removesuffix(".dll")
        current = [d.lower().removesuffix(".dll") for d in plugin.ignored_dll_overrides]
        if ignored and clean_dll not in current:
            current.append(clean_dll)
        elif not ignored and clean_dll in current:
            current = [d for d in current if d != clean_dll]
        plugin.ignored_dll_overrides = current
        self._plugin_registry.save_plugin(plugin)
