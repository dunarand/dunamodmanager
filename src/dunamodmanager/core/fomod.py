import json
import logging
import os
import re
import shutil
import stat
import tempfile
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path, PureWindowsPath
from typing import Any

from dunamodmanager.core import metadata_limits
from dunamodmanager.core.constants.archive import MAX_ARCHIVE_FILES, MAX_UNCOMPRESSED_SIZE_BYTES
from dunamodmanager.core.deployment_lock import hold_deployment_lock
from dunamodmanager.core.metadata_limits import (
    MetadataLimitError,
    parse_bounded_xml,
    read_bounded_metadata,
)
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.staging import deployment_transaction
from dunamodmanager.core.utils.atomic_io import atomic_write_json
from dunamodmanager.core.utils.fs import (
    compute_file_sha256,
    contained_file_cloner,
    is_manager_metadata_path,
    reject_manager_metadata_path,
    safe_rmtree,
)

logger = logging.getLogger(__name__)

RELINK_JOURNAL_PREFIXES = (".dmm_relink_txn_", ".dmm_relink_recovery_")
FOMOD_OUTPUTS_MANIFEST = ".dmm_fomod_outputs.json"
MAX_FOMOD_MAPPINGS = MAX_ARCHIVE_FILES
MAX_FOMOD_WORK_ENTRIES = 10 * MAX_ARCHIVE_FILES
MAX_FOMOD_OUTPUT_ENTRIES = 2 * MAX_ARCHIVE_FILES
MAX_FOMOD_OUTPUT_BYTES = MAX_UNCOMPRESSED_SIZE_BYTES
MAX_FOMOD_CLONE_BYTES = 2 * MAX_UNCOMPRESSED_SIZE_BYTES
MAX_FOMOD_PATH_METADATA_BYTES = 64 * 1024 * 1024
_MAX_RELATIVE_PATH_BYTES = 4096


def staging_game_id(staging_dir: Path) -> str:
    """Find the game for callers that only have a staging path."""
    parent = staging_dir.parent
    for plugin in plugin_registry.get_all_plugins():
        if plugin.staging_root and Path(plugin.staging_root).resolve() == parent.resolve():
            return plugin.domain_name or plugin.game_id
    return parent.name


def _staging_metadata_files(source: Path, include_other_markers: bool = False) -> Iterator[Path]:
    for item in source.iterdir():
        required = item.name in (
            ".dmm_staged",
            ".dmm_manifest.json",
            FOMOD_OUTPUTS_MANIFEST,
        ) or (item.name.startswith(RELINK_JOURNAL_PREFIXES) and item.suffix == ".json")
        if required or (include_other_markers and item.name.startswith(".dmm_") and item.is_file()):
            if item.is_symlink() or not item.is_file():
                raise ValueError(f"Staging metadata must be a regular file: {item}")
            yield item


def has_raw_fomod_dir(staging_dir: Path) -> bool:
    """Return True if staging_dir contains an unpacked installer fomod/ directory."""
    if not staging_dir.is_dir():
        return False
    direct = staging_dir / "fomod"
    if direct.is_dir() and not direct.is_symlink():
        return True
    try:
        for child in staging_dir.iterdir():
            if child.name.lower() == "fomod" and child.is_dir() and not child.is_symlink():
                return True
    except OSError as exc:
        logger.debug("Failed checking raw FOMOD directory in '%s': %s", staging_dir, exc)
    return False


def _dir_has_module_config(fomod_dir: Path) -> bool:
    """Return True if fomod_dir directly contains a regular ModuleConfig.xml file."""
    if not fomod_dir.is_dir() or fomod_dir.is_symlink():
        return False
    direct = fomod_dir / "ModuleConfig.xml"
    if direct.is_file() and not direct.is_symlink():
        return True
    try:
        for child in fomod_dir.iterdir():
            if (
                child.name.casefold() == "moduleconfig.xml"
                and child.is_file()
                and not child.is_symlink()
            ):
                return True
    except OSError as exc:
        logger.debug("Failed inspecting FOMOD directory '%s': %s", fomod_dir, exc)
    return False


def has_unconfigured_fomod(staging_dir: Path) -> bool:
    """Return True if staging_dir contains an unconfigured raw fomod/ModuleConfig.xml.

    Installed FOMODs move installer metadata into `.dmm_fomod/`, so cached metadata
    under `.dmm_fomod/` does not count as unconfigured. Metadata-only `fomod/info.xml`
    directories without `ModuleConfig.xml` also return False.
    """
    if not staging_dir.is_dir():
        return False
    try:
        for child in staging_dir.iterdir():
            if not child.is_dir() or child.is_symlink():
                continue
            name_cf = child.name.casefold()
            if name_cf.startswith(".dmm_") or name_cf == "__macosx":
                continue
            if name_cf == "fomod" and _dir_has_module_config(child):
                return True
            # Also guard wrapped FOMOD archives (e.g. <Wrapper>/fomod/ModuleConfig.xml).
            try:
                for nested in child.iterdir():
                    if nested.name.casefold() == "fomod" and _dir_has_module_config(nested):
                        return True
            except OSError as exc:
                logger.debug("Failed checking nested FOMOD directory in '%s': %s", child, exc)
    except OSError as exc:
        logger.debug("Failed checking unconfigured FOMOD in '%s': %s", staging_dir, exc)
    return False


def is_installed_fomod_staging(staging_dir: Path) -> bool:
    """Return True if staging_dir holds an installed FOMOD output tree without raw input."""
    if not staging_dir.is_dir() or has_raw_fomod_dir(staging_dir):
        return False
    return (staging_dir / ".dmm_fomod").is_dir() or (staging_dir / FOMOD_OUTPUTS_MANIFEST).is_file()


def load_fomod_outputs_manifest(staging_dir: Path) -> dict[str, dict[str, Any]] | None:
    """Load recorded generated FOMOD payload hashes, or None if unavailable."""
    manifest_path = staging_dir / FOMOD_OUTPUTS_MANIFEST
    if manifest_path.is_symlink() or not manifest_path.is_file():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.debug("Could not load FOMOD outputs manifest '%s': %s", manifest_path, exc)
        return None
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, dict):
        return None
    result: dict[str, dict[str, Any]] = {}
    for rel_key, meta in files.items():
        if isinstance(rel_key, str) and isinstance(meta, dict):
            sha = meta.get("sha256")
            size = meta.get("size")
            if isinstance(sha, str) and isinstance(size, int):
                result[rel_key.replace("\\", "/").lstrip("/")] = {"sha256": sha, "size": size}
    return result


def record_fomod_outputs_manifest(
    staging_dir: Path, payload_paths: Iterable[Path] | None = None
) -> dict[str, dict[str, Any]]:
    """Persist SHA-256 digests and sizes for generated FOMOD payload files."""
    files: dict[str, dict[str, Any]] = {}
    if payload_paths is None:
        for root, dirs, names in os.walk(staging_dir):
            dirs[:] = [d for d in dirs if not d.casefold().startswith(".dmm_")]
            for name in names:
                if name.casefold().startswith(".dmm_"):
                    continue
                path = Path(root) / name
                if path.is_symlink() or not path.is_file():
                    continue
                rel = path.relative_to(staging_dir).as_posix()
                files[rel] = {
                    "sha256": compute_file_sha256(path),
                    "size": path.stat().st_size,
                }
    else:
        for path in payload_paths:
            if not path.is_file() or path.is_symlink():
                continue
            rel_path = path.relative_to(staging_dir)
            if is_manager_metadata_path(rel_path):
                continue
            rel = rel_path.as_posix()
            files[rel] = {
                "sha256": compute_file_sha256(path),
                "size": path.stat().st_size,
            }
    atomic_write_json(staging_dir / FOMOD_OUTPUTS_MANIFEST, {"version": 1, "files": files})
    return files


class MissingFOMODSourceError(FileNotFoundError):
    """Raised when selected or required FOMOD source entries are absent from staging."""

    def __init__(self, missing_sources: list[str], message: str | None = None) -> None:
        self.missing_sources = list(missing_sources)
        detail = ", ".join(self.missing_sources)
        super().__init__(message or f"Missing FOMOD source files: {detail}")


def copy_staging_metadata(
    source: Path, destination: Path, *, include_other_markers: bool = False
) -> None:
    """Carry deployment markers and recovery journals into a staging candidate."""
    for item in _staging_metadata_files(source, include_other_markers):
        shutil.copy2(item, destination / item.name)


@dataclass
class FOMODFileInstall:
    """Represents a file or folder to be installed."""

    source: str
    destination: str
    priority: int = 0
    is_folder: bool = False


@dataclass
class FOMODPlugin:
    """Represents a selectable option (plugin) in a FOMOD group."""

    name: str
    description: str = ""
    image_path: str | None = None
    type_name: str = "Optional"
    condition_flags: dict[str, str] = field(default_factory=dict)
    files: list[FOMODFileInstall] = field(default_factory=list)


@dataclass
class FOMODGroup:
    """Represents a group of selectable plugins/options."""

    name: str
    group_type: str = "SelectExactlyOne"
    plugins: list[FOMODPlugin] = field(default_factory=list)

    @property
    def is_single_choice(self) -> bool:
        return self.group_type in ("SelectExactlyOne", "SelectAtMostOne")

    def initial_selection(
        self, saved_names: Collection[str], *, default_select_all: bool = False
    ) -> list[FOMODPlugin]:
        """Restore compatible choices in saved order and include every required option."""
        required = [plugin for plugin in self.plugins if plugin.type_name.lower() == "required"]
        plugins_by_name: dict[str, list[FOMODPlugin]] = {}
        for plugin in self.plugins:
            plugins_by_name.setdefault(plugin.name, []).append(plugin)
        saved: list[FOMODPlugin] = []
        seen_ids: set[int] = set()
        for name in saved_names:
            for plugin in plugins_by_name.get(name, ()):
                if id(plugin) not in seen_ids:
                    seen_ids.add(id(plugin))
                    saved.append(plugin)
                    break
        if self.is_single_choice:
            return required or saved[:1]
        if default_select_all and self.group_type == "SelectAll" and not saved:
            return list(self.plugins)
        ordered: list[FOMODPlugin] = []
        ordered_ids: set[int] = set()
        for plugin in saved:
            ordered.append(plugin)
            ordered_ids.add(id(plugin))
        for plugin in required:
            if id(plugin) not in ordered_ids:
                ordered.append(plugin)
                ordered_ids.add(id(plugin))
        return ordered


@dataclass
class FOMODStep:
    """Represents a single step / page in the FOMOD installer."""

    name: str
    visible_conditions: ET.Element | None = None
    groups: list[FOMODGroup] = field(default_factory=list)


@dataclass
class FOMODConditionalPattern:
    """Represents conditional file installs based on flags."""

    dependencies: ET.Element | None = None
    files: list[FOMODFileInstall] = field(default_factory=list)


@dataclass
class FOMODConfig:
    """Complete parsed FOMOD configuration."""

    module_name: str
    module_image: str | None = None
    required_files: list[FOMODFileInstall] = field(default_factory=list)
    steps: list[FOMODStep] = field(default_factory=list)
    conditional_patterns: list[FOMODConditionalPattern] = field(default_factory=list)


class FOMODFileState(StrEnum):
    ACTIVE = "active"
    INACTIVE = "inactive"
    MISSING = "missing"


def _file_dependency_key(value: str) -> str:
    return value.replace("\\", "/").strip().lower()


def read_fomod_file_states(config: FOMODConfig, game_id: str) -> dict[str, FOMODFileState]:
    """Snapshot referenced files in the game. An absent entry means unknown."""
    trees = [step.visible_conditions for step in config.steps]
    trees.extend(pattern.dependencies for pattern in config.conditional_patterns)
    names = {
        _file_dependency_key(node.get("file", ""))
        for tree in trees
        if tree is not None
        for node in tree.iter()
        if node.tag.lower() == "filedependency"
    }
    if not names:
        return {}

    from dunamodmanager.core.plugins.registry import plugin_registry
    from dunamodmanager.core.services.bethesda.plugins_txt_service import PluginsTxtSyncService

    plugin = plugin_registry.find_plugin(game_id)
    if not plugin or not plugin.deployment_root:
        return {}

    bethesda = plugin.deploy_order.is_bethesda_strategy
    try:
        game_root = plugin.deployment_root.resolve(strict=True)
        data_dir = PluginsTxtSyncService.get_data_dir(plugin) if bethesda else game_root
        data_root = data_dir.resolve()
        if not game_root.is_dir() or not data_root.is_relative_to(game_root):
            return {}
    except (OSError, RuntimeError) as error:
        logger.debug("Could not resolve FOMOD game directory for %s: %s", game_id, error)
        return {}

    activation: tuple[set[str] | None, set[str]] | None = None
    states: dict[str, FOMODFileState] = {}
    for name in sorted(names):
        rel = Path(name)
        if not rel.parts or rel.is_absolute() or PureWindowsPath(name).drive or ".." in rel.parts:
            continue
        if bethesda and len(rel.parts) > 1 and rel.parts[0] == data_dir.name.lower():
            rel = Path(*rel.parts[1:])
        try:
            path = resolve_case_insensitive_path(
                data_root, rel.as_posix(), directory_boundary=game_root
            )
            # A deployed file can be a symlink to the manager's staging directory.
            # Path.is_file() suppresses all OSErrors on Python 3.14. Keep an
            # inaccessible file unknown rather than selecting a Missing option.
            try:
                is_file = path is not None and stat.S_ISREG(path.stat().st_mode)
            except FileNotFoundError, NotADirectoryError:
                is_file = False
            if not is_file:
                states[name] = FOMODFileState.MISSING
            elif bethesda and len(rel.parts) == 1 and rel.suffix in (".esm", ".esp", ".esl"):
                if activation is None:
                    activation = PluginsTxtSyncService.read_plugin_activation(plugin)
                active_plugins, implicit_plugins = activation
                if rel.name in implicit_plugins or (
                    active_plugins is not None and rel.name in active_plugins
                ):
                    states[name] = FOMODFileState.ACTIVE
                elif active_plugins is not None:
                    states[name] = FOMODFileState.INACTIVE
            elif not plugin.deploy_order.is_manifest_strategy:
                states[name] = FOMODFileState.ACTIVE
        except (OSError, RuntimeError, ValueError) as error:
            logger.debug("Could not determine FOMOD file state for %s: %s", name, error)
    return states


def normalize_fomod_path(rel_path: str) -> str:
    """Normalizes Windows backslashes and cleans relative path string."""
    clean = rel_path.replace("\\", "/").strip("/ ")
    return clean


def find_module_config(staging_dir: Path) -> Path | None:
    """Locates ModuleConfig.xml in staging_dir case-insensitively."""
    if not staging_dir.exists():
        return None

    direct_path = staging_dir / "fomod" / "ModuleConfig.xml"
    if direct_path.is_file():
        return direct_path

    # Check cached FOMOD metadata
    fomod_cache = staging_dir / ".dmm_fomod"
    if fomod_cache.is_dir():
        direct_cache = fomod_cache / "ModuleConfig.xml"
        if direct_cache.is_file():
            return direct_cache
        for child in fomod_cache.iterdir():
            if child.is_file() and child.name.lower() == "moduleconfig.xml":
                return child

    # Search case-insensitively for fomod/moduleconfig.xml
    try:
        for fomod_dir in staging_dir.iterdir():
            if fomod_dir.is_dir() and fomod_dir.name.lower() == "fomod":
                for child in fomod_dir.iterdir():
                    if child.is_file() and child.name.lower() == "moduleconfig.xml":
                        return child
    except OSError as e:
        logger.debug("Failed iterating directory '%s' looking for fomod: %s", staging_dir, e)
    return None


def read_xml_with_encoding(xml_path: Path) -> ET.Element:
    """Reads XML with multi-encoding fallback (UTF-8, UTF-16, etc.)."""
    raw = read_bounded_metadata(xml_path, metadata_limits.MAX_FOMOD_CONFIG_BYTES)
    encodings = [
        "utf-8",
        "utf-16",
        "utf-16-le",
        "utf-16-be",
        "utf-8-sig",
        "latin-1",
        "cp1252",
    ]
    last_err: Exception | None = None
    for enc in encodings:
        try:
            text = raw.decode(enc)
            return parse_bounded_xml(text)
        except MetadataLimitError:
            raise
        except (ValueError, LookupError, ET.ParseError) as e:
            logger.debug("Failed decoding XML at '%s' with encoding '%s': %s", xml_path, enc, e)
            last_err = e
            continue

    raise ValueError(f"Failed to decode XML at {xml_path}: {last_err}") from last_err


_VERSION_SEGMENT_RE = re.compile(r"^\d+")


def _parse_version_tuple(version_str: str | None) -> tuple[int, ...] | None:
    """Parse a dotted numeric version string into an integer tuple."""
    if not version_str:
        return None
    cleaned = version_str.strip().lstrip("vV").strip()
    if not cleaned:
        return None
    parts: list[int] = []
    for raw_part in cleaned.split("."):
        match = _VERSION_SEGMENT_RE.match(raw_part.strip())
        if not match:
            return None
        parts.append(int(match.group(0)))
    return tuple(parts) if parts else None


def _compare_versions_at_least(current_version: str, required_version: str) -> bool | None:
    """Return True if current_version >= required_version, False if lower, None if invalid."""
    current = _parse_version_tuple(current_version)
    required = _parse_version_tuple(required_version)
    if current is None or required is None:
        return None
    width = max(len(current), len(required))
    padded_current = current + (0,) * (width - len(current))
    padded_required = required + (0,) * (width - len(required))
    return padded_current >= padded_required


def collect_unresolved_game_dependencies(
    config: FOMODConfig, game_version: str | None = None
) -> list[str]:
    """Return required <gameDependency> versions that cannot be verified against game_version."""
    unresolved: list[str] = []
    trees: list[ET.Element | None] = [step.visible_conditions for step in config.steps]
    trees.extend(pattern.dependencies for pattern in config.conditional_patterns)
    for tree in trees:
        if tree is None:
            continue
        for node in tree.iter():
            if node.tag.lower() == "gamedependency":
                req = node.get("version", "").strip()
                if not req:
                    continue
                comparison = _compare_versions_at_least(game_version, req) if game_version else None
                if comparison is None and req not in unresolved:
                    unresolved.append(req)
    return unresolved


def evaluate_dependencies(
    dependencies_elem: ET.Element | None,
    flags: dict[str, str],
    game_version: str | None = None,
    *,
    file_states: Mapping[str, FOMODFileState] | None = None,
    unresolved_game_versions: list[str] | None = None,
) -> bool:
    """
    Evaluates a <dependencies> or <visible> XML tree against the current flags.
    Supports <flagDependency>, <fileDependency>, <gameDependency>, and
    nested <dependencies> with 'And' or 'Or' operators.
    """
    if dependencies_elem is None:
        return True

    # If the root element is <visible>, look for internal <dependencies>
    dep_root = dependencies_elem
    if dep_root.tag.lower() == "visible":
        child_dep = dep_root.find("dependencies")
        if child_dep is not None:
            dep_root = child_dep
        else:
            direct_children = list(dep_root)
            if not direct_children:
                return True

    operator = dep_root.get("operator", "And").strip().lower()

    results: list[bool] = []

    for child in dep_root:
        tag = child.tag.lower()
        if tag == "flagdependency":
            flag_name = child.get("flag", "").strip()
            expected_val = child.get("value", "").strip().lower()
            current_val = flags.get(flag_name, "").strip().lower()
            results.append(current_val == expected_val)
        elif tag == "filedependency":
            expected_state = child.get("state", "Active").strip().lower()
            file_name = _file_dependency_key(child.get("file", ""))
            results.append(file_states is not None and file_states.get(file_name) == expected_state)
        elif tag == "gamedependency":
            required_version = child.get("version", "").strip()
            if not required_version:
                results.append(True)
            elif not game_version:
                if unresolved_game_versions is not None and required_version not in (
                    unresolved_game_versions
                ):
                    unresolved_game_versions.append(required_version)
                results.append(False)
            else:
                comparison = _compare_versions_at_least(game_version, required_version)
                if comparison is None:
                    if unresolved_game_versions is not None and required_version not in (
                        unresolved_game_versions
                    ):
                        unresolved_game_versions.append(required_version)
                    results.append(False)
                else:
                    results.append(comparison)
        elif tag == "dependencies":
            sub_res = evaluate_dependencies(
                child,
                flags,
                game_version,
                file_states=file_states,
                unresolved_game_versions=unresolved_game_versions,
            )
            results.append(sub_res)

    if not results:
        return True

    if operator == "or":
        return any(results)
    return all(results)


def is_step_visible(
    step: FOMODStep,
    flags: dict[str, str],
    file_states: Mapping[str, FOMODFileState] | None = None,
    *,
    game_version: str | None = None,
    unresolved_game_versions: list[str] | None = None,
) -> bool:
    """Checks if an install step is visible with the current flags and environment."""
    if step.visible_conditions is None:
        return True
    return evaluate_dependencies(
        step.visible_conditions,
        flags,
        game_version,
        file_states=file_states,
        unresolved_game_versions=unresolved_game_versions,
    )


@dataclass(frozen=True)
class FOMODEvaluationResult:
    """Deterministic result of evaluating FOMOD steps, flags, and conditional installs."""

    installs: list[FOMODFileInstall]
    flags: dict[str, str]
    visible_step_indices: list[int]
    group_selections: list[dict[str, Any]]
    step_selections: dict[str, list[str]]
    ambiguous_selections: list[str] = field(default_factory=list)
    unresolved_game_versions: list[str] = field(default_factory=list)


def make_fomod_selection_entry(
    step_index: int,
    step_name: str,
    group_index: int,
    group_name: str,
    plugin_index: int,
    plugin_name: str,
) -> dict[str, Any]:
    """Build a stable group-qualified selection record."""
    return {
        "step_index": step_index,
        "step": step_name,
        "group_index": group_index,
        "group": group_name,
        "plugin_index": plugin_index,
        "plugin": plugin_name,
    }


def find_ambiguous_legacy_fomod_selections(
    config: FOMODConfig, selections: Mapping[str, Collection[str]]
) -> list[str]:
    """Identify step-flattened legacy selection names matching multiple groups or options."""
    ambiguous: list[str] = []
    for step in config.steps:
        chosen_names = set(selections.get(step.name, ()))
        if not chosen_names:
            continue
        for name in sorted(chosen_names):
            matches = [
                (g_idx, group.name, p_idx)
                for g_idx, group in enumerate(step.groups)
                for p_idx, plugin in enumerate(group.plugins)
                if plugin.name == name
            ]
            if len(matches) > 1:
                ambiguous.append(f"{step.name}: {name}")
    return ambiguous


def resolve_group_selection_entry(
    config: FOMODConfig,
    entry: Mapping[str, Any],
) -> tuple[int, int, int] | None:
    """Resolve a persisted group-qualified selection entry to (step_idx, group_idx, plugin_idx)."""
    step_name = entry.get("step")
    group_name = entry.get("group")
    plugin_name = entry.get("plugin")
    s_idx = entry.get("step_index")
    g_idx = entry.get("group_index")
    p_idx = entry.get("plugin_index")

    if (
        isinstance(s_idx, int)
        and 0 <= s_idx < len(config.steps)
        and config.steps[s_idx].name == step_name
    ):
        step = config.steps[s_idx]
        if (
            isinstance(g_idx, int)
            and 0 <= g_idx < len(step.groups)
            and step.groups[g_idx].name == group_name
        ):
            group = step.groups[g_idx]
            if (
                isinstance(p_idx, int)
                and 0 <= p_idx < len(group.plugins)
                and group.plugins[p_idx].name == plugin_name
            ):
                return (s_idx, g_idx, p_idx)
            for idx, plugin in enumerate(group.plugins):
                if plugin.name == plugin_name:
                    return (s_idx, g_idx, idx)

    if isinstance(step_name, str) and isinstance(group_name, str) and isinstance(plugin_name, str):
        for step_i, step in enumerate(config.steps):
            if step.name != step_name:
                continue
            for group_i, group in enumerate(step.groups):
                if group.name != group_name:
                    continue
                for plugin_i, plugin in enumerate(group.plugins):
                    if plugin.name == plugin_name:
                        return (step_i, group_i, plugin_i)
    return None


def evaluate_fomod_configuration(
    config: FOMODConfig,
    *,
    group_selections: Collection[Mapping[str, Any]] | None = None,
    legacy_selections: Mapping[str, Collection[str]] | None = None,
    saved_flags: Mapping[str, str] | None = None,
    file_states: Mapping[str, FOMODFileState] | None = None,
    game_version: str | None = None,
) -> FOMODEvaluationResult:
    """Evaluate FOMOD choices, flags, visibility, and conditionals with one deterministic order."""
    installs = list(config.required_files)
    flags: dict[str, str] = {}
    visible_step_indices: list[int] = []
    unresolved_versions: list[str] = []
    ambiguous: list[str] = []

    option_flags = {
        flag
        for step in config.steps
        for group in step.groups
        for plugin in group.plugins
        for flag in plugin.condition_flags
    }

    # Build ordered per-step selections as (group_idx, plugin_idx) tuples.
    ordered_by_step: dict[int, list[tuple[int, int]]] = {}
    if group_selections is not None:
        seen_by_group: dict[tuple[int, int], int] = {}
        for entry in group_selections:
            resolved = resolve_group_selection_entry(config, entry)
            if resolved is None:
                continue
            s_idx, g_idx, p_idx = resolved
            group = config.steps[s_idx].groups[g_idx]
            step_list = ordered_by_step.setdefault(s_idx, [])
            if group.is_single_choice:
                if (s_idx, g_idx) in seen_by_group:
                    continue
                seen_by_group[(s_idx, g_idx)] = p_idx
                step_list.append((g_idx, p_idx))
            elif (g_idx, p_idx) not in step_list:
                step_list.append((g_idx, p_idx))
        # Ensure required plugins are always present in each group.
        for s_idx, step in enumerate(config.steps):
            step_list = ordered_by_step.setdefault(s_idx, [])
            present_groups = {g_i for g_i, _ in step_list}
            for g_idx, group in enumerate(step.groups):
                required_indices = [
                    p_idx
                    for p_idx, plugin in enumerate(group.plugins)
                    if plugin.type_name.lower() == "required"
                ]
                if not required_indices:
                    continue
                if group.is_single_choice:
                    if g_idx in present_groups:
                        step_list[:] = [pair for pair in step_list if pair[0] != g_idx]
                    step_list.append((g_idx, required_indices[0]))
                else:
                    for p_idx in required_indices:
                        if (g_idx, p_idx) not in step_list:
                            step_list.append((g_idx, p_idx))
    else:
        raw_legacy = legacy_selections or {}
        ambiguous = find_ambiguous_legacy_fomod_selections(config, raw_legacy)
        for s_idx, step in enumerate(config.steps):
            saved_names = list(raw_legacy.get(step.name, ()))
            step_list = ordered_by_step.setdefault(s_idx, [])
            name_positions = {name: pos for pos, name in enumerate(saved_names)}
            candidate_pairs: list[tuple[int, int, int]] = []
            fallback_pairs: list[tuple[int, int]] = []
            for g_idx, group in enumerate(step.groups):
                selected_plugins = group.initial_selection(saved_names)
                for plugin in selected_plugins:
                    p_idx = next(
                        (idx for idx, cand in enumerate(group.plugins) if cand is plugin),
                        None,
                    )
                    if p_idx is None:
                        continue
                    if plugin.name in name_positions:
                        candidate_pairs.append((name_positions[plugin.name], g_idx, p_idx))
                    else:
                        fallback_pairs.append((g_idx, p_idx))
            candidate_pairs.sort(key=lambda item: (item[0], item[1], item[2]))
            for _, g_idx, p_idx in candidate_pairs:
                step_list.append((g_idx, p_idx))
            step_list.extend(fallback_pairs)

    recorded_group_selections: list[dict[str, Any]] = []
    recorded_step_selections: dict[str, list[str]] = {}

    for s_idx, step in enumerate(config.steps):
        if not is_step_visible(
            step,
            flags,
            file_states,
            game_version=game_version,
            unresolved_game_versions=unresolved_versions,
        ):
            continue
        visible_step_indices.append(s_idx)
        step_plugins: list[str] = []
        for g_idx, p_idx in ordered_by_step.get(s_idx, ()):
            group = step.groups[g_idx]
            plugin = group.plugins[p_idx]
            installs.extend(plugin.files)
            flags.update(plugin.condition_flags)
            step_plugins.append(plugin.name)
            recorded_group_selections.append(
                make_fomod_selection_entry(s_idx, step.name, g_idx, group.name, p_idx, plugin.name)
            )
        if step_plugins:
            recorded_step_selections[step.name] = step_plugins

    # Retain flags from older recipes that are not set by any current option.
    if saved_flags:
        flags.update(
            {name: value for name, value in saved_flags.items() if name not in option_flags}
        )

    for pattern in config.conditional_patterns:
        if evaluate_dependencies(
            pattern.dependencies,
            flags,
            game_version,
            file_states=file_states,
            unresolved_game_versions=unresolved_versions,
        ):
            installs.extend(pattern.files)

    return FOMODEvaluationResult(
        installs=installs,
        flags=flags,
        visible_step_indices=visible_step_indices,
        group_selections=recorded_group_selections,
        step_selections=recorded_step_selections,
        ambiguous_selections=ambiguous,
        unresolved_game_versions=unresolved_versions,
    )


def get_fomod_recipe_installs(
    config: FOMODConfig,
    selections: Mapping[str, list[str]],
    saved_flags: Mapping[str, str],
    file_states: Mapping[str, FOMODFileState],
    *,
    group_selections: Collection[Mapping[str, Any]] | None = None,
    game_version: str | None = None,
) -> list[FOMODFileInstall]:
    """Rebuild a saved recipe against the options, versions, and file state available now."""
    return evaluate_fomod_configuration(
        config,
        group_selections=group_selections,
        legacy_selections=selections,
        saved_flags=saved_flags,
        file_states=file_states,
        game_version=game_version,
    ).installs


def build_fomod_source_map(
    pristine_dir: Path, selected_installs: Collection[FOMODFileInstall]
) -> dict[str, Path]:
    """Map expected destination relative paths (lowercase posix) to source files in pristine_dir.

    Used to recognize unmodified FOMOD-generated outputs on legacy installations that lack
    an outputs manifest.
    """
    mapping: dict[str, Path] = {}
    root = pristine_dir.resolve()
    for item in sorted(selected_installs, key=lambda install: install.priority):
        source = resolve_case_insensitive_path(root, item.source, directory_boundary=root)
        if source is None or not source.exists():
            continue
        dest_clean = normalize_fomod_path(item.destination)
        if item.is_folder or source.is_dir():
            for walk_root, _, files in os.walk(source):
                for name in files:
                    src_file = Path(walk_root) / name
                    rel_sub = src_file.relative_to(source).as_posix()
                    dest_rel = f"{dest_clean}/{rel_sub}" if dest_clean else rel_sub
                    mapping[dest_rel.lower()] = src_file
        else:
            if dest_clean:
                mapping[dest_clean.lower()] = source
    return mapping


def parse_fomod(staging_dir: Path) -> FOMODConfig | None:
    """
    Parses a mod's FOMOD ModuleConfig.xml and returns a FOMODConfig object.
    Returns None if no ModuleConfig.xml is found.
    """
    config_path = find_module_config(staging_dir)
    if not config_path:
        return None

    root = read_xml_with_encoding(config_path)

    module_name = root.findtext("moduleName") or staging_dir.name
    mod_img_elem = root.find("moduleImage")
    module_image = (
        normalize_fomod_path(mod_img_elem.get("path", "")) if mod_img_elem is not None else None
    )

    def _parse_file_installs(parent_node: ET.Element) -> list[FOMODFileInstall]:
        installs: list[FOMODFileInstall] = []
        for file_elem in parent_node.findall("file"):
            src = normalize_fomod_path(file_elem.get("source", ""))
            dst = normalize_fomod_path(file_elem.get("destination", ""))
            prio = int(file_elem.get("priority", "0"))
            if src and dst:
                installs.append(FOMODFileInstall(source=src, destination=dst, priority=prio))
        for folder_elem in parent_node.findall("folder"):
            src = normalize_fomod_path(folder_elem.get("source", ""))
            dst = normalize_fomod_path(folder_elem.get("destination", ""))
            prio = int(folder_elem.get("priority", "0"))
            # An empty destination copies the folder contents to the installation root.
            if src:
                installs.append(
                    FOMODFileInstall(
                        source=src,
                        destination=dst,
                        priority=prio,
                        is_folder=True,
                    )
                )
        return installs

    required_files: list[FOMODFileInstall] = []
    req_node = root.find("requiredInstallFiles")
    if req_node is not None:
        required_files = _parse_file_installs(req_node)

    steps: list[FOMODStep] = []
    steps_node = root.find("installSteps")
    if steps_node is not None:
        for step_elem in steps_node.findall("installStep"):
            step_name = step_elem.get("name", "Option")
            visible_elem = step_elem.find("visible")

            groups: list[FOMODGroup] = []
            groups_parent = step_elem.find("optionalFileGroups")
            group_elements = (
                groups_parent.findall("group")
                if groups_parent is not None
                else step_elem.findall("group")
            )

            for group_elem in group_elements:
                g_name = group_elem.get("name", "")
                g_type = group_elem.get("type", "SelectExactlyOne")
                plugins: list[FOMODPlugin] = []

                plugins_parent = group_elem.find("plugins")
                plugin_elements = (
                    plugins_parent.findall("plugin")
                    if plugins_parent is not None
                    else group_elem.findall("plugin")
                )

                for p_elem in plugin_elements:
                    p_name = p_elem.get("name", "")
                    desc = p_elem.findtext("description", "").strip()

                    img_elem = p_elem.find("image")
                    img_path = (
                        normalize_fomod_path(img_elem.get("path", ""))
                        if img_elem is not None
                        else None
                    )

                    flags: dict[str, str] = {}
                    for flag_elem in p_elem.findall(".//conditionFlags/flag"):
                        f_name = flag_elem.get("name", "").strip()
                        f_val = (flag_elem.text or "").strip()
                        if f_name:
                            flags[f_name] = f_val

                    type_desc_elem = p_elem.find(".//typeDescriptor/type")
                    type_name = (
                        type_desc_elem.get("name", "Optional")
                        if type_desc_elem is not None
                        else "Optional"
                    )

                    files_parent = p_elem.find("files")
                    p_files = _parse_file_installs(files_parent) if files_parent is not None else []

                    plugins.append(
                        FOMODPlugin(
                            name=p_name,
                            description=desc,
                            image_path=img_path,
                            type_name=type_name,
                            condition_flags=flags,
                            files=p_files,
                        )
                    )

                groups.append(FOMODGroup(name=g_name, group_type=g_type, plugins=plugins))

            steps.append(
                FOMODStep(
                    name=step_name,
                    visible_conditions=visible_elem,
                    groups=groups,
                )
            )

    conditional_patterns: list[FOMODConditionalPattern] = []
    cond_node = root.find("conditionalFileInstalls")
    if cond_node is not None:
        patterns_node = cond_node.find("patterns")
        pattern_elems = (
            patterns_node.findall("pattern")
            if patterns_node is not None
            else cond_node.findall("pattern")
        )
        for pat_elem in pattern_elems:
            dep_elem = pat_elem.find("dependencies")
            files_node = pat_elem.find("files")
            pat_files = _parse_file_installs(files_node) if files_node is not None else []
            conditional_patterns.append(
                FOMODConditionalPattern(dependencies=dep_elem, files=pat_files)
            )

    return FOMODConfig(
        module_name=module_name,
        module_image=module_image,
        required_files=required_files,
        steps=steps,
        conditional_patterns=conditional_patterns,
    )


def resolve_case_insensitive_path(
    base_dir: Path, rel_path: str, *, directory_boundary: Path | None = None
) -> Path | None:
    """Finds a file/dir relative to base_dir ignoring path segment casing."""
    parts = [p for p in rel_path.replace("\\", "/").split("/") if p]
    current = base_dir
    for part in parts:
        if directory_boundary and not current.resolve().is_relative_to(directory_boundary):
            raise ValueError(f"FOMOD directory is outside its root: {rel_path}")
        try:
            is_directory = stat.S_ISDIR(current.stat().st_mode)
        except FileNotFoundError, NotADirectoryError:
            return None
        if not is_directory:
            return None
        found = None
        for child in current.iterdir():
            if child.name.lower() == part.lower():
                found = child
                break
        if not found:
            return None
        current = found
    return current


def apply_fomod_installation(
    staging_dir: Path,
    selected_installs: list[FOMODFileInstall],
    *,
    game_id: str | None = None,
    manager: Any = None,
    db: Any = None,
    allow_missing_sources: bool = False,
    use_transaction: bool = True,
    write_outputs_manifest: bool = True,
) -> list[Path]:
    """
    Applies the chosen FOMOD options by copying selected files and folders
    into their destination relative locations in staging_dir and removing
    unselected options and fomod metadata directory.
    Protects against Zip Slip and path traversal.
    Callers with a deployment context can share its lock by supplying the game and manager or DB.
    Pass use_transaction=False when operating on a private temporary preparation directory.
    """
    if not use_transaction:
        return _apply_fomod_installation(
            staging_dir,
            selected_installs,
            allow_missing_sources=allow_missing_sources,
            use_transaction=False,
            write_outputs_manifest=write_outputs_manifest,
        )
    with hold_deployment_lock(game_id or staging_game_id(staging_dir), manager=manager, db=db):
        return _apply_fomod_installation(
            staging_dir,
            selected_installs,
            allow_missing_sources=allow_missing_sources,
            use_transaction=True,
            write_outputs_manifest=write_outputs_manifest,
        )


@dataclass(frozen=True)
class _FOMODClone:
    source: Path
    destination: Path
    size: int
    manager_metadata: bool
    installed_payload: bool


class _FOMODExpansion:
    """Project the candidate and count work even when destinations overlap."""

    def __init__(self, staging_dir: Path) -> None:
        self.root = staging_dir.resolve()
        self.directories: set[Path] = {Path()}
        self.files: dict[Path, int] = {}
        self.clones: list[_FOMODClone] = []
        self.cache_directories: list[tuple[Path, Path]] = []
        self.output_bytes = 0
        self.clone_bytes = 0
        self.work = 0
        self.path_bytes = 0
        self.source_children: dict[Path, dict[str, Path]] = {}

    def visit(self) -> None:
        self.work += 1
        if self.work > MAX_FOMOD_WORK_ENTRIES:
            raise ValueError("FOMOD expansion exceeds work limit")

    def reserve_paths(self, *paths: Path) -> None:
        self.path_bytes += sum(len(os.fsencode(path)) for path in paths)
        if self.path_bytes > MAX_FOMOD_PATH_METADATA_BYTES:
            raise ValueError("FOMOD expansion exceeds path metadata size limit")

    def find_source(self, source: str) -> Path | None:
        if len(os.fsencode(source)) > _MAX_RELATIVE_PATH_BYTES:
            raise ValueError("FOMOD source path exceeds size limit")
        current = self.root
        for part in (p for p in source.replace("\\", "/").split("/") if p):
            self.visit()
            if not current.is_dir():
                return None
            if not current.resolve().is_relative_to(self.root):
                raise ValueError(f"FOMOD source is outside staging: {source}")
            if current not in self.source_children:
                children: dict[str, Path] = {}
                with os.scandir(current) as entries:
                    for child in entries:
                        self.visit()
                        child_path = Path(child.path)
                        self.reserve_paths(child_path)
                        children.setdefault(child.name.lower(), child_path)
                self.source_children[current] = children
            child_path = self.source_children[current].get(part.lower())
            if child_path is None:
                return None
            current = child_path
        if not current.resolve().is_relative_to(self.root):
            raise ValueError(f"FOMOD source is outside staging: {source}")
        return current

    def check_entries(self) -> None:
        if len(self.directories) - 1 + len(self.files) > MAX_FOMOD_OUTPUT_ENTRIES:
            raise ValueError("FOMOD expansion exceeds output entry limit")

    def add_directory(self, destination: Path, *, allow_metadata: bool) -> None:
        if not allow_metadata:
            reject_manager_metadata_path(destination)
        while destination not in self.directories:
            if destination in self.files:
                raise ValueError(f"FOMOD output path is both a file and directory: {destination}")
            self.reserve_paths(destination)
            self.directories.add(destination)
            self.check_entries()
            destination = destination.parent

    def add_file(
        self,
        source: Path,
        destination: Path,
        *,
        cache: bool = False,
        marker: bool = False,
    ) -> None:
        self.visit()
        if not (cache or marker):
            reject_manager_metadata_path(destination)
        if len(os.fsencode(destination)) > _MAX_RELATIVE_PATH_BYTES:
            raise ValueError("FOMOD destination path exceeds size limit")
        self.add_directory(destination.parent, allow_metadata=cache or marker)
        if destination in self.directories:
            raise ValueError(f"FOMOD output path is both a file and directory: {destination}")
        resolved = source.resolve()
        if not resolved.is_relative_to(self.root):
            raise ValueError(f"FOMOD source is outside staging: {source}")
        source_stat = resolved.stat()
        if not stat.S_ISREG(source_stat.st_mode):
            raise ValueError(f"FOMOD source must be a regular file: {source}")
        size = source_stat.st_size
        self.output_bytes += size - self.files.get(destination, 0)
        self.clone_bytes += size
        if self.output_bytes > MAX_FOMOD_OUTPUT_BYTES or self.clone_bytes > MAX_FOMOD_CLONE_BYTES:
            raise ValueError("FOMOD expansion exceeds byte limit")
        self.files[destination] = size
        self.check_entries()
        self.reserve_paths(resolved, destination)
        self.clones.append(_FOMODClone(resolved, destination, size, marker, not (cache or marker)))

    def add_folder(self, source: Path, destination: Path, *, cache: bool = False) -> None:
        self.add_directory(destination, allow_metadata=cache)
        if not source.is_dir():
            return
        pending = [(source, destination)]
        while pending:
            directory, target = pending.pop()
            self.add_directory(target, allow_metadata=cache)
            if cache:
                self.reserve_paths(directory, target)
                self.cache_directories.append((directory, target))
            subdirs = []
            with os.scandir(directory) as children:
                for child in children:
                    self.visit()
                    child_source = Path(child.path)
                    child_target = target / child.name
                    if child.is_dir():
                        # Selected payload folders historically skip directory links.
                        if child.is_symlink():
                            if not cache:
                                continue
                            resolved = child_source.resolve()
                            if not resolved.is_relative_to(self.root):
                                raise ValueError(f"FOMOD source is outside staging: {child_source}")
                            for parent in child_source.parents:
                                self.visit()
                                if parent.resolve() == resolved:
                                    raise ValueError(
                                        f"FOMOD metadata directory cycle: {child_source}"
                                    )
                        if len(os.fsencode(child_target)) > _MAX_RELATIVE_PATH_BYTES:
                            raise ValueError("FOMOD destination path exceeds size limit")
                        self.add_directory(child_target, allow_metadata=cache)
                        subdirs.append((child_source, child_target))
                    else:
                        self.add_file(child_source, child_target, cache=cache)
            pending.extend(reversed(subdirs))


def _copy_fomod_file(source: Path, destination: Path, size: int) -> None:
    """Copy at most the size reserved by the expansion plan."""
    with (
        os.fdopen(os.open(source, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as reader,
        destination.open("xb") as writer,
    ):
        status = os.fstat(reader.fileno())
        if not stat.S_ISREG(status.st_mode) or status.st_size != size:
            raise ValueError(f"FOMOD source changed during installation: {source}")
        remaining = size
        while data := reader.read(min(1024 * 1024, remaining + 1)):
            remaining -= len(data)
            if remaining < 0:
                raise ValueError(f"FOMOD source grew during installation: {source}")
            writer.write(data)
        if remaining:
            raise ValueError(f"FOMOD source shrank during installation: {source}")
    shutil.copystat(source, destination)


def _apply_fomod_installation(
    staging_dir: Path,
    selected_installs: list[FOMODFileInstall],
    *,
    allow_missing_sources: bool = False,
    use_transaction: bool = True,
    write_outputs_manifest: bool = True,
) -> list[Path]:
    if staging_dir.is_symlink():
        raise ValueError(f"Expected a regular staging directory: {staging_dir}")
    if not staging_dir.exists():
        raise FileNotFoundError(f"Staging directory does not exist: {staging_dir}")

    if len(selected_installs) > MAX_FOMOD_MAPPINGS:
        raise ValueError("FOMOD expansion exceeds mapping count limit")

    plan = _FOMODExpansion(staging_dir)
    missing_sources: list[str] = []
    for item in sorted(selected_installs, key=lambda install: install.priority):
        plan.visit()
        source = plan.find_source(item.source)
        if source is None or not source.exists():
            if allow_missing_sources:
                logger.warning("FOMOD source item not found: %s in %s", item.source, staging_dir)
                continue
            if item.source not in missing_sources:
                missing_sources.append(item.source)
            continue
        if len(os.fsencode(item.destination)) > _MAX_RELATIVE_PATH_BYTES:
            raise ValueError("FOMOD destination path exceeds size limit")
        destination = Path(os.path.normpath(item.destination))
        if destination.is_absolute() or ".." in destination.parts:
            raise ValueError(f"Path traversal detected in FOMOD destination: {item.destination}")
        reject_manager_metadata_path(item.destination)
        if item.is_folder or source.is_dir():
            plan.add_folder(source, destination)
        else:
            plan.add_file(source, destination)

    if missing_sources:
        raise MissingFOMODSourceError(missing_sources)

    fomod_dir = plan.find_source("fomod")
    for marker in _staging_metadata_files(staging_dir):
        plan.add_file(marker, Path(marker.name), marker=True)
    if fomod_dir is None or not fomod_dir.is_dir():
        fomod_dir = staging_dir / ".dmm_fomod"
    if fomod_dir.is_dir():
        if fomod_dir.is_symlink():
            raise ValueError(f"FOMOD metadata must be a regular directory: {fomod_dir}")
        plan.add_folder(fomod_dir, Path(".dmm_fomod"), cache=True)

    operation_dir = Path(tempfile.mkdtemp(prefix=".dmm_fomod.", dir=staging_dir.parent))
    temp_staging = operation_dir / "candidate"

    deployed: list[Path] = []

    try:
        temp_staging.mkdir()
        for directory in sorted(plan.directories, key=lambda path: len(path.parts)):
            (temp_staging / directory).mkdir(exist_ok=True)

        copy_size = 0

        def copy_reserved(source: Path, destination: Path) -> None:
            _copy_fomod_file(source, destination, copy_size)

        clone_file = contained_file_cloner(staging_dir, temp_staging, copy_file=copy_reserved)
        for operation in plan.clones:
            copy_size = operation.size
            target = temp_staging / operation.destination
            if operation.manager_metadata:
                copy_reserved(operation.source, target)
            else:
                clone_file(operation.source, target)
            status = target.lstat()
            if not stat.S_ISREG(status.st_mode) or status.st_size != operation.size:
                raise ValueError(f"FOMOD source changed during installation: {operation.source}")
            if operation.installed_payload:
                deployed.append(target)
        for source, target_dir in reversed(plan.cache_directories):
            shutil.copystat(source, temp_staging / target_dir)

        if write_outputs_manifest:
            record_fomod_outputs_manifest(temp_staging, deployed)

        if use_transaction:
            # Safe atomic replacement of staging_dir with temp_staging, participating in
            # any enclosing deployment transaction so downstream enable/DB failures roll back.
            with deployment_transaction() as transaction:
                moved = transaction.preserve_replace_dir(staging_dir, root=staging_dir.parent)
                if not moved and staging_dir.exists():
                    safe_rmtree(staging_dir)
                temp_staging.rename(staging_dir)
        else:
            # Private preparation directories stay outside the enclosing transaction journal
            # so temporary cleanup never invalidates or leaks rollback entries.
            trash_dir: Path | None = None
            if staging_dir.exists():
                trash_dir = staging_dir.with_name(
                    f"{staging_dir.name}.trash.{uuid.uuid4().hex[:8]}"
                )
                staging_dir.rename(trash_dir)
            try:
                temp_staging.rename(staging_dir)
            except OSError:
                if trash_dir is not None and trash_dir.exists() and not staging_dir.exists():
                    trash_dir.rename(staging_dir)
                raise
            if trash_dir is not None and trash_dir.exists():
                safe_rmtree(trash_dir, ignore_errors=True)

        return [staging_dir / path.relative_to(temp_staging) for path in deployed]
    finally:
        safe_rmtree(operation_dir, ignore_errors=True)
