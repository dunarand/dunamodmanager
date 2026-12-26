"""Service for scanning and auto-discovering candidate modding tools from mod files."""

from __future__ import annotations

import fnmatch
import hashlib
import logging
import os
from collections.abc import Collection
from pathlib import Path
from typing import TYPE_CHECKING, Any

from dunamodmanager.core.models.enums import ModSourceType, ToolDeploymentStrategy, ToolRunnerType
from dunamodmanager.core.models.mod_identity import normalize_game_domain
from dunamodmanager.core.models.tool import Tool
from dunamodmanager.core.models.tool_config import PreconfiguredTool, ToolConfig
from dunamodmanager.core.services.tool_config_loader import ToolConfigLoader
from dunamodmanager.core.services.tool_detection_snapshot import (
    RegistrationReconciliation,
    ToolDetectionSnapshot,
    ToolDetectionState,
    discovered_tool_id,
    reconcile_registrations,
)

if TYPE_CHECKING:
    from dunamodmanager.core.db import DatabaseManager

logger = logging.getLogger(__name__)

# Executable names commonly excluded from tool discovery (uninstaller, crash reporters, etc.)
IGNORED_EXE_PATTERNS: set[str] = {
    "unins000.exe",
    "uninstall.exe",
    "crashreportclient.exe",
    "unitycrashhandler64.exe",
    "unitycrashhandler32.exe",
    "run_bepinex.sh",
    "start_game_bepinex.sh",
    "start_server_bepinex.sh",
}

# Directories indicative of in-game engine hooks requiring game directory deployment
GAME_DIR_INDICATORS: tuple[str, ...] = (
    "bin/x64",
    "bin",
    "r6",
    "engine",
    "data",
    "mods",
    "plugins",
)


def _is_exe_ignored(filename: str, ignored_set: set[str]) -> bool:
    """Checks whether an executable filename matches any exact name or glob pattern."""
    fn_lower = filename.lower()
    if fn_lower in ignored_set:
        return True
    return any(fnmatch.fnmatch(fn_lower, pat) for pat in ignored_set)


class ToolDiscoveryService:
    """Discovers runnable tools and executable entry points from staged mod directories."""

    def __init__(
        self,
        config_loader: ToolConfigLoader | None = None,
        db: DatabaseManager | None = None,
    ) -> None:
        self.config_loader = config_loader or ToolConfigLoader()
        self.db = db

    def _configured_nexus_id(self, game_id: str, mod_uid: str) -> str | None:
        # Bundled tool rules contain raw Nexus IDs; never compare those with UUIDs.
        identity = self.db.identities.get(mod_uid) if self.db and mod_uid else None
        return (
            identity.provider_mod_id
            if identity
            and identity.game_domain == normalize_game_domain(game_id)
            and identity.source == ModSourceType.NEXUS
            else None
        )

    @staticmethod
    def _contained_file(root: Path, path: Path) -> bool:
        return path.is_file() and path.resolve().is_relative_to(root.resolve())

    def _match_preconfigured_tool(
        self,
        tool_cfg: PreconfiguredTool,
        discovered_exes: list[Path],
        staging_dir: Path,
        package_matches: bool,
    ) -> Path | None:
        """Identify a package separately from selecting its executable entry point."""
        rule = tool_cfg.match
        matching = [
            path
            for path in discovered_exes
            if any(fnmatch.fnmatch(path.name.lower(), pat.lower()) for pat in rule.exe_names)
        ]
        if not package_matches and not matching:
            return None
        if tool_cfg.executable_path:
            specified = staging_dir / tool_cfg.executable_path
            return (
                specified
                if specified in discovered_exes and self._contained_file(staging_dir, specified)
                else None
            )
        if len(matching) == 1:
            return matching[0]
        # Identity-only presets can select a single unambiguous binary, never a helper
        # from a multi-executable archive or a substitute for a named missing main exe.
        if not rule.exe_names and len(discovered_exes) == 1:
            return discovered_exes[0]
        return None

    def _manual_candidate(
        self,
        game_id: str,
        mod_uid: str | None,
        mod_name: str,
        source: str,
        path: Path,
        staging_dir: Path,
        standalone: bool,
    ) -> Tool:
        relative = path.relative_to(staging_dir).as_posix()
        strategy = ToolDeploymentStrategy.ISOLATED
        if not standalone and any(
            relative.lower().startswith(prefix + "/") for prefix in GAME_DIR_INDICATORS
        ):
            strategy = ToolDeploymentStrategy.GAME_DIRECTORY
        return Tool(
            tool_id=discovered_tool_id(source, relative),
            game_id=game_id,
            mod_uid=mod_uid,
            name=f"{mod_name} ({path.stem})",
            executable_path=str(path.resolve()) if standalone else relative,
            working_dir=str(staging_dir.resolve()) if standalone else None,
            runner_type=ToolRunnerType.PROTON
            if path.suffix.lower() == ".exe"
            else ToolRunnerType.NATIVE,
            deployment_strategy=strategy,
        )

    @staticmethod
    def _preset_candidate(
        game_id: str, mod_uid: str | None, source: str, preset: PreconfiguredTool, path: str
    ) -> Tool:
        return Tool(
            tool_id=f"{source}_{preset.id}",
            game_id=game_id,
            mod_uid=mod_uid,
            name=preset.name,
            description=preset.registration_description or preset.description,
            icon_name=preset.icon_name,
            executable_path=path,
            working_dir=preset.working_dir,
            command_args=preset.command_args,
            runner_type=preset.runner_type,
            deployment_strategy=preset.deployment_strategy,
            is_pre_launch=preset.is_pre_launch,
            is_post_launch=preset.is_post_launch,
            auto_register=preset.auto_register,
        )

    def _discover_package(
        self,
        game_id: str,
        mod_uid: str | None,
        mod_name: str,
        staging_dir: Path,
        tool_config: ToolConfig,
        provider_id: str | None,
        has_deployable_files: bool | None = None,
        standalone: bool = False,
    ) -> list[Tool]:
        if not staging_dir.is_dir() or provider_id in tool_config.ignored_nexus_mod_ids:
            return []
        ignored = IGNORED_EXE_PATTERNS | tool_config.ignored_exe_names
        files = sorted(
            (
                p
                for p in staging_dir.rglob("*")
                if self._contained_file(staging_dir, p) and not _is_exe_ignored(p.name, ignored)
            ),
            key=lambda p: p.relative_to(staging_dir).as_posix(),
        )
        executables = [p for p in files if p.suffix.lower() == ".exe"]
        native = [
            p
            for p in files
            if p.suffix.lower() in {".sh", ".py", ".x86_64", ".x86"}
            or (p.suffix.lower() == ".bin" and os.access(p, os.X_OK))
            or (not p.suffix and os.access(p, os.X_OK))
        ]
        source = (
            mod_uid or "ext_" + hashlib.sha256(str(staging_dir.resolve()).encode()).hexdigest()[:16]
        )
        matched: list[Tool] = []
        manual_paths: set[Path] = set()
        verified_paths: set[Path] = set()
        package_identified = False
        for preset in tool_config.tools:
            rule = preset.match
            verified = provider_id is not None and provider_id in rule.nexus_mod_ids
            package_matches = verified or any(
                fnmatch.fnmatch(mod_name.lower(), pat.lower()) for pat in rule.archive_patterns
            )
            package_identified |= package_matches
            available = (
                [p for p in files if p.suffix.lower() != ".exe"]
                if preset.runner_type == ToolRunnerType.NATIVE
                and (rule.exe_names or preset.executable_path)
                else native
                if preset.runner_type == ToolRunnerType.NATIVE
                else executables
            )
            path = self._match_preconfigured_tool(preset, available, staging_dir, package_matches)
            if path is None:
                continue
            if verified:
                verified_paths.add(path)
                matched.append(
                    self._preset_candidate(
                        game_id,
                        mod_uid,
                        source,
                        preset,
                        str(path.resolve())
                        if standalone
                        else path.relative_to(staging_dir).as_posix(),
                    )
                )
            else:
                manual_paths.add(path)
        if not (matched or manual_paths or package_identified):
            if not standalone and has_deployable_files is not True:
                from dunamodmanager.core.plugins import plugin_registry

                plugin = plugin_registry.find_plugin(game_id)
                if plugin:
                    if has_deployable_files is None:
                        has_deployable_files = plugin.check_mod_issues(staging_dir).get(
                            "has_deployable_files", False
                        )
                    if not has_deployable_files and (executables or native):
                        from dunamodmanager.core.plugins.strategies import IgnoreStrategy
                        from dunamodmanager.core.services.archive_transform_service import (
                            ArchiveTransformEngine,
                        )

                        preview = ArchiveTransformEngine().preview_transforms(staging_dir, plugin)
                        # Only a canonical wrapper is unambiguous here. Explicit tool
                        # presets above retain priority over generic script detection.
                        if preview.unwrapped_wrapper and not preview.folder_mappings:
                            inner = staging_dir / preview.unwrapped_wrapper
                            has_deployable_files = any(
                                not isinstance(
                                    plugin.get_deployment_strategy(path.relative_to(inner)),
                                    IgnoreStrategy,
                                )
                                for path in inner.rglob("*")
                                if self._contained_file(inner, path)
                            )
            if standalone or not has_deployable_files:
                manual_paths.update(executables + native)
        matched.extend(
            self._manual_candidate(
                game_id, mod_uid, mod_name, source, path, staging_dir, standalone
            )
            for path in sorted(manual_paths - verified_paths)
        )
        return matched

    def discover_tools_in_staging(
        self,
        game_id: str,
        mod_uid: str,
        mod_name: str,
        staging_dir: Path,
        has_deployable_files: bool | None = None,
    ) -> list[Tool]:
        """Scan a package on a worker; native candidates can carry readiness failures."""
        cfg = self.config_loader.load_config(game_id)
        needs_identity = bool(
            cfg.ignored_nexus_mod_ids or any(p.match.nexus_mod_ids for p in cfg.tools)
        )
        provider_id = self._configured_nexus_id(game_id, mod_uid) if needs_identity else None
        candidates = self._discover_package(
            game_id, mod_uid, mod_name, staging_dir, cfg, provider_id, has_deployable_files
        )
        registered = self.db.tools.get_tools_for_mod(game_id, mod_uid) if self.db else []
        return self._reconciled_tools(candidates, registered)

    def discover_all_staged_tools(self, game_id: str) -> list[Tool]:
        """Scan each package once and include explicit game-local preset executables."""
        snapshot = ToolDetectionSnapshot.capture(game_id, self.db)
        cfg = self.config_loader.load_config(game_id)
        provider_ids = {}
        if self.db and (cfg.ignored_nexus_mod_ids or any(p.match.nexus_mod_ids for p in cfg.tools)):
            provider_ids = {
                identity.mod_uid: identity.provider_mod_id
                for identity in self.db.identities.list_for_game(snapshot.game_id)
                if identity.source == ModSourceType.NEXUS
            }
        candidates: list[Tool] = []
        for package in snapshot.packages:
            candidates.extend(
                self._discover_package(
                    game_id,
                    package.mod_uid,
                    package.name,
                    package.directory,
                    cfg,
                    provider_ids.get(package.mod_uid or ""),
                    standalone=package.mod_uid is None,
                )
            )
        candidates.extend(
            tool
            for tool in snapshot.game_local_candidates(cfg.tools)
            if not _is_exe_ignored(
                Path(tool.executable_path).name, IGNORED_EXE_PATTERNS | cfg.ignored_exe_names
            )
        )

        return self._reconciled_tools(candidates, snapshot.registered_tools, snapshot.game_root)

    def discover_tools_in_directory(self, game_id: str, directory: Path) -> list[Tool]:
        """Scan an external directory using the same executable selection as staging."""
        candidates = self._discover_package(
            game_id,
            None,
            directory.name,
            directory,
            self.config_loader.load_config(game_id),
            None,
            standalone=True,
        )
        registered = self.db.tools.list_tools(game_id) if self.db else []
        return self._reconciled_tools(candidates, registered)

    def get_recommended_tools(self, game_id: str) -> list[PreconfiguredTool]:
        """Returns all pre-configured/recommended tools defined for the game."""
        tool_config = self.config_loader.load_config(game_id)
        return list(tool_config.tools)

    def is_tool_system_configured(self, game_id: str) -> bool:
        """Determines if the game has game-specific tools configured or registered."""
        if self.config_loader.is_configured_for_game(game_id):
            return True
        if self.db is not None:
            try:
                tools = self.db.tools.list_tools(game_id)
                if tools:
                    return True
            except Exception as e:
                logger.debug("Failed querying registered tools for configuration check: %s", e)
        return False

    def create_detection_snapshot(
        self,
        game_id: str,
        registered_tools: list[Tool] | None = None,
        installed_mod_summaries: list[dict[str, Any]] | None = None,
        nexus_mod_ids: Collection[str] = (),
    ) -> ToolDetectionSnapshot:
        """Capture one game on the calling worker; rebuild after library changes."""
        cfg = self.config_loader.load_config(game_id)
        ids = set(cfg.ignored_nexus_mod_ids) | set(nexus_mod_ids)
        for preset in cfg.tools:
            ids.update(preset.match.nexus_mod_ids)
        return ToolDetectionSnapshot.capture(
            game_id,
            self.db,
            registered_tools,
            installed_mod_summaries,
            nexus_mod_ids=ids,
        )

    def get_tool_detection_states(
        self,
        game_id: str,
        snapshot: ToolDetectionSnapshot | None = None,
        candidates: list[Tool] | None = None,
    ) -> dict[str, ToolDetectionState]:
        """Return independent presence/registration/readiness facts for each preset.

        This blocking backend API belongs on a worker. Callers can pass a snapshot
        and candidate list from the same operation, then publish only current-game
        results. Local readiness does not establish Proton runtime compatibility.
        """
        snapshot = snapshot or self.create_detection_snapshot(game_id)
        if snapshot.game_id != game_id:
            raise ValueError("Tool snapshot belongs to a different game")
        return {
            preset.id: snapshot.state_for(preset, candidates or ())
            for preset in self.get_recommended_tools(game_id)
        }

    def get_preset_registrations(self, game_id: str, preset_id: str) -> tuple[Tool, ...]:
        """Resolve saved registrations for a preset using the same matching as Modding Tools."""
        preset = next(
            (tool for tool in self.get_recommended_tools(game_id) if tool.id == preset_id), None
        )
        if preset is None:
            return ()
        snapshot = ToolDetectionSnapshot.capture(
            game_id, self.db, nexus_mod_ids=preset.match.nexus_mod_ids
        )
        return snapshot.registrations_for(preset)

    @staticmethod
    def _reconciled_tools(
        candidates: list[Tool],
        registered_tools: Collection[Tool],
        game_root: Path | None = None,
    ) -> list[Tool]:
        result = reconcile_registrations(candidates, list(registered_tools), game_root)
        if result.duplicate_registrations:
            logger.warning(
                "Preserved %d duplicate tool registration groups; explicit resolution required",
                len(result.duplicate_registrations),
            )
        if result.id_conflicts:
            logger.warning(
                "Withheld %d tool candidates whose IDs conflict with saved executables",
                len(result.id_conflicts),
            )
        return list(result.tools)

    @staticmethod
    def reconcile_candidates(
        candidates: list[Tool],
        registered_tools: list[Tool],
        game_root: Path | None = None,
    ) -> RegistrationReconciliation:
        """Preserve saved settings and expose duplicate registrations/ID conflicts."""
        return reconcile_registrations(candidates, registered_tools, game_root)

    def get_uninstalled_recommended_tools(
        self,
        game_id: str,
        registered_tools: list[Tool] | None = None,
        installed_mod_summaries: list[dict[str, Any]] | None = None,
    ) -> list[PreconfiguredTool]:
        """Keep unregistered recommendations configurable, including downloaded/built-in tools."""
        presets = self.get_recommended_tools(game_id)
        if not presets:
            return []
        snapshot = self.create_detection_snapshot(
            game_id, registered_tools, installed_mod_summaries
        )
        return [preset for preset in presets if not snapshot.state_for(preset).registered]
