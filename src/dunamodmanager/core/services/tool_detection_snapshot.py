"""Operation-owned library data and registration reconciliation for tool detection."""

from __future__ import annotations

import fnmatch
import hashlib
import os
import re
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from dunamodmanager.core.models.enums import ModSourceType, ToolDeploymentStrategy
from dunamodmanager.core.models.mod_identity import normalize_game_domain
from dunamodmanager.core.models.tool import Tool
from dunamodmanager.core.models.tool_config import PreconfiguredTool
from dunamodmanager.core.models.tool_readiness import ExecutionReadiness, inspect_executable
from dunamodmanager.core.utils.strings import extract_mod_uid_from_staging_dir_name

if TYPE_CHECKING:
    from dunamodmanager.core.db import DatabaseManager


@dataclass(frozen=True, slots=True)
class StagedPackage:
    """A staging folder, without assuming that it contains a usable entry point."""

    mod_uid: str | None
    name: str
    directory: Path


@dataclass(frozen=True, slots=True)
class ToolDetectionState:
    """Independent availability facts; registration alone does not establish readiness.

    ``downloaded`` records a matching archive/library record, including records
    whose files have subsequently been staged. ``staged`` records an actual
    staging folder, which can still lack its requested executable.
    ``runnable`` describes local executable readiness only. Proton prefix/runtime
    compatibility and process launch must still be checked by the execution service.
    """

    downloaded: bool
    staged: bool
    game_local_available: bool
    registered: bool
    runnable: bool
    registrations: tuple[Tool, ...]
    candidates: tuple[Tool, ...]


def discovered_tool_id(source: str, relative_path: str) -> str:
    """Derive a generic registration ID from the complete path within its source."""
    stem = re.sub(r"[^a-z0-9_]+", "_", Path(relative_path).stem.lower().strip()).strip("_")
    digest = hashlib.sha256(relative_path.encode()).hexdigest()[:16]
    return f"{source}_{stem}_{digest}"


def canonical_tool_identity(tool: Tool, game_root: Path | None = None) -> tuple[str, str, str]:
    """Identify an entry point by game, source package, and lexical executable path.

    Keep Linux path casing and avoid dereferencing deployed links. Two packages
    containing the same relative path remain different tools. A standalone
    relative registration is relative to its game root, as at execution time.
    """
    path = os.path.normpath(tool.executable_path)
    source = f"mod:{tool.mod_uid}" if tool.mod_uid else "standalone"
    if not tool.mod_uid:
        if game_root is not None and not os.path.isabs(path):
            path = str(game_root / path)
        path = os.path.abspath(path)
    return tool.game_id, source, path


@dataclass(frozen=True, slots=True)
class RegistrationReconciliation:
    """Read-only reconciliation; duplicate/custom registrations require an explicit edit."""

    tools: tuple[Tool, ...]
    duplicate_registrations: tuple[tuple[Tool, ...], ...]
    id_conflicts: tuple[tuple[Tool, Tool], ...]


def reconcile_registrations(
    candidates: Sequence[Tool],
    registered_tools: Sequence[Tool],
    game_root: Path | None = None,
) -> RegistrationReconciliation:
    """Retain saved settings when discovery learns a new ID for an existing path.

    Existing duplicates are reported and preserved, never merged or overwritten.
    A candidate whose ID already names another executable is withheld and reported
    for explicit resolution, preventing accidental replacement through save_tool.
    """
    by_identity: dict[tuple[str, str, str], list[Tool]] = defaultdict(list)
    by_id = {(tool.game_id, tool.tool_id): tool for tool in registered_tools}
    for tool in registered_tools:
        by_identity[canonical_tool_identity(tool, game_root)].append(tool)
    result: list[Tool] = []
    conflicts: list[tuple[Tool, Tool]] = []
    seen: set[tuple[str, str, str]] = set()
    for candidate in candidates:
        key = canonical_tool_identity(candidate, game_root)
        if key in seen:
            continue
        seen.add(key)
        if saved := by_identity.get(key):
            result.extend(saved)
        elif conflict := by_id.get((candidate.game_id, candidate.tool_id)):
            conflicts.append((candidate, conflict))
        else:
            result.append(candidate)
    duplicates = tuple(tuple(group) for group in by_identity.values() if len(group) > 1)
    return RegistrationReconciliation(tuple(result), duplicates, tuple(conflicts))


@dataclass(frozen=True, slots=True)
class ToolDetectionSnapshot:
    """A per-operation snapshot built on a worker; no database connections are retained.

    Rebuild after changes to the library. The snapshot deliberately has no shared
    cache and never performs identity lookups while evaluating recommendations.
    """

    game_id: str
    registered_tools: tuple[Tool, ...]
    summaries: tuple[Mapping[str, Any], ...]
    packages: tuple[StagedPackage, ...]
    provider_ids: Mapping[str, str]
    game_root: Path | None

    @classmethod
    def capture(
        cls,
        game_id: str,
        db: DatabaseManager | None = None,
        registered_tools: Sequence[Tool] | None = None,
        installed_mod_summaries: Sequence[Mapping[str, Any]] | None = None,
        staging_root: Path | None = None,
        game_root: Path | None = None,
        nexus_mod_ids: Collection[str] = (),
    ) -> ToolDetectionSnapshot:
        """Read registrations/summaries once and enumerate staging once.

        Pass configured Nexus IDs (including exclusions) to request provider
        resolution. Empty ID rules require no identity query. Summary provider
        fields are reused; a single game-scoped query fills missing associations.
        Read errors propagate so the owning worker can report a failed snapshot.
        """
        game_id = normalize_game_domain(game_id)
        if registered_tools is None:
            registered_tools = db.tools.list_tools(game_id) if db is not None else ()
        if installed_mod_summaries is None:
            installed_mod_summaries = (
                db.get_installed_mod_summaries(game_id) if db is not None else ()
            )
        if staging_root is None:
            from dunamodmanager.core.config import config

            staging_root = config.get_game_staging_dir(game_id)
        if game_root is None:
            from dunamodmanager.core.plugins import plugin_registry

            plugin = plugin_registry.find_plugin(game_id)
            if plugin and plugin.deployment_root:
                game_root = Path(plugin.deployment_root)

        packages: list[StagedPackage] = []
        if staging_root.is_dir():
            for folder in sorted(staging_root.iterdir()):
                if not folder.is_dir() or not folder.resolve().is_relative_to(
                    staging_root.resolve()
                ):
                    continue
                uid = extract_mod_uid_from_staging_dir_name(folder.name) or None
                name = folder.name.rsplit("_", 1)[0] if uid and "_" in folder.name else folder.name
                packages.append(StagedPackage(uid, name, folder))
        summaries = tuple(MappingProxyType(dict(summary)) for summary in installed_mod_summaries)
        provider_ids: dict[str, str] = {}
        known_ids: set[str] = set()
        if nexus_mod_ids:
            for summary in summaries:
                uid = str(summary.get("mod_uid") or "")
                if (
                    uid
                    and summary.get("source") is not None
                    and (
                        summary.get("source") != ModSourceType.NEXUS
                        or summary.get("provider_mod_id") is not None
                    )
                ):
                    known_ids.add(uid)
                    if summary.get("source") == ModSourceType.NEXUS:
                        provider_id = summary.get("provider_mod_id")
                        if provider_id is not None:
                            provider_ids[uid] = str(provider_id)
            required_ids = {str(s.get("mod_uid")) for s in summaries if s.get("mod_uid")}
            required_ids.update(p.mod_uid for p in packages if p.mod_uid)
            required_ids.update(t.mod_uid for t in registered_tools if t.mod_uid)
            if db is not None and required_ids - known_ids:
                for identity in db.identities.list_for_game(game_id):
                    if identity.source == ModSourceType.NEXUS and identity.provider_mod_id:
                        provider_ids[identity.mod_uid] = identity.provider_mod_id
        return cls(
            game_id,
            tuple(replace(tool) for tool in registered_tools if tool.game_id == game_id),
            summaries,
            tuple(packages),
            MappingProxyType(provider_ids),
            game_root,
        )

    def _package_matches(self, preset: PreconfiguredTool, uid: str | None, name: str) -> bool:
        return bool(
            (
                preset.match.nexus_mod_ids
                and self.provider_ids.get(uid or "") in preset.match.nexus_mod_ids
            )
            or any(
                fnmatch.fnmatch(name.lower(), pattern.lower())
                for pattern in preset.match.archive_patterns
            )
        )

    def _tool_package_matches(self, preset: PreconfiguredTool, tool: Tool) -> bool:
        if self._package_matches(preset, tool.mod_uid, tool.name):
            return True
        if tool.mod_uid is None:
            return False
        names = (
            str(summary.get("title") or summary.get("name") or "")
            for summary in self.summaries
            if summary.get("mod_uid") == tool.mod_uid
        )
        return any(self._package_matches(preset, tool.mod_uid, name) for name in names) or any(
            self._package_matches(preset, package.mod_uid, package.name)
            for package in self.packages
            if package.mod_uid == tool.mod_uid
        )

    def _entry_matches(self, preset: PreconfiguredTool, tool: Tool) -> bool:
        generated_id = f"{tool.mod_uid}_{preset.id}" if tool.mod_uid else f"game_local_{preset.id}"
        if tool.tool_id in (preset.id, generated_id):
            return True
        executable_matches = bool(
            preset.executable_path and tool.executable_path == preset.executable_path
        ) or any(
            fnmatch.fnmatch(Path(tool.executable_path).name.lower(), pattern.lower())
            for pattern in preset.match.exe_names
        )
        if not executable_matches:
            return False
        if preset.match.nexus_mod_ids or preset.match.archive_patterns:
            return self._tool_package_matches(preset, tool)
        return True

    def executable_for(self, tool: Tool) -> Path | None:
        """Resolve metadata readiness without staging fallback for game-directory tools."""
        path = Path(tool.executable_path)
        if path.is_absolute():
            return path
        root: Path | None = None
        if tool.deployment_strategy == ToolDeploymentStrategy.GAME_DIRECTORY:
            root = self.game_root
        elif tool.mod_uid:
            root = next((p.directory for p in self.packages if p.mod_uid == tool.mod_uid), None)
        elif self.game_root is not None:
            root = self.game_root
        if root is None:
            return None
        candidate = root / path
        # Game-local deployed links may legitimately point back into staging;
        # retain their logical path while rejecting lexical traversal.
        if not Path(os.path.abspath(candidate)).is_relative_to(Path(os.path.abspath(root))):
            return None
        return candidate

    def game_local_candidates(self, presets: Sequence[PreconfiguredTool]) -> list[Tool]:
        """Offer built-in preset executables for configuration without registration."""
        if self.game_root is None:
            return []
        candidates: list[Tool] = []
        for preset in presets:
            if not preset.executable_path:
                continue
            path = self.game_root / preset.executable_path
            if not path.resolve().is_relative_to(self.game_root.resolve()) or not path.is_file():
                continue
            candidates.append(
                Tool(
                    tool_id=f"game_local_{preset.id}",
                    game_id=self.game_id,
                    name=preset.name,
                    executable_path=str(path.absolute()),
                    description=preset.registration_description or preset.description,
                    icon_name=preset.icon_name,
                    working_dir=preset.working_dir,
                    command_args=preset.command_args,
                    runner_type=preset.runner_type,
                    deployment_strategy=preset.deployment_strategy,
                    is_pre_launch=preset.is_pre_launch,
                    is_post_launch=preset.is_post_launch,
                )
            )
        return candidates

    def registrations_for(self, preset: PreconfiguredTool) -> tuple[Tool, ...]:
        """Match saved registrations to a preset without probing execution readiness."""
        return tuple(
            tool
            for tool in self.registered_tools
            if self._entry_matches(preset, tool)
            or (
                not preset.executable_path
                and not preset.match.exe_names
                and self._tool_package_matches(preset, tool)
            )
        )

    def state_for(
        self, preset: PreconfiguredTool, candidates: Sequence[Tool] = ()
    ) -> ToolDetectionState:
        """Evaluate one preset against this snapshot and discovered entry points."""
        registrations = self.registrations_for(preset)
        matched_candidates = tuple(t for t in candidates if self._entry_matches(preset, t))
        matched_entry_uids = {
            tool.mod_uid for tool in (*registrations, *matched_candidates) if tool.mod_uid
        }
        matched_summaries = tuple(
            s
            for s in self.summaries
            if s.get("mod_uid") in matched_entry_uids
            or self._package_matches(
                preset, str(s.get("mod_uid") or ""), str(s.get("title") or s.get("name") or "")
            )
        )
        staged = any(
            p.mod_uid in matched_entry_uids or self._package_matches(preset, p.mod_uid, p.name)
            for p in self.packages
        )
        game_local = False
        runnable = False
        for tool in (*registrations, *matched_candidates):
            path = self.executable_for(tool)
            if path is None:
                continue
            if self.game_root is not None and path.is_file():
                logical_path = Path(os.path.abspath(path))
                if logical_path.is_relative_to(Path(os.path.abspath(self.game_root))):
                    game_local = True
            if inspect_executable(path, tool.runner_type) == ExecutionReadiness.READY:
                runnable = True
        if self.game_root is not None and preset.executable_path:
            path = self.game_root / preset.executable_path
            if path.resolve().is_relative_to(self.game_root.resolve()) and path.is_file():
                game_local = True
                runnable = (
                    runnable
                    or inspect_executable(path, preset.runner_type) == ExecutionReadiness.READY
                )
        return ToolDetectionState(
            bool(matched_summaries),
            staged,
            game_local,
            bool(registrations),
            runnable,
            registrations,
            matched_candidates,
        )
