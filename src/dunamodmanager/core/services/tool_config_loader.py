"""Loader for modular tool configurations across bundled plugins and user overrides."""

from __future__ import annotations

import os
import stat
import threading
import weakref
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from dunamodmanager.core.i18n.owners import MessageSource, game_owner
from dunamodmanager.core.models.tool_config import (
    PreconfiguredTool,
    ToolConfig,
    validate_tools_config,
)
from dunamodmanager.core.plugin_fields import TOOL_FIELDS


def _deep_merge_tools_dict(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Deep merges two tools.yaml dictionaries, normalizing tool IDs before merging."""
    result = dict(base)

    # Merge ignored section
    base_ignored = dict(base.get("ignored", {}))
    over_ignored = override.get("ignored", {})

    merged_mod_ids = list(base_ignored.get("mod_ids", [])) + list(over_ignored.get("mod_ids", []))
    merged_exe_names = list(base_ignored.get("exe_names", [])) + list(
        over_ignored.get("exe_names", [])
    )

    result["ignored"] = {
        "mod_ids": list(dict.fromkeys(merged_mod_ids)),
        "exe_names": list(dict.fromkeys(merged_exe_names)),
    }

    # Merge tools section (keyed by stripped tool id)
    tools_by_id: dict[str, dict[str, Any]] = {}
    for t in base.get("tools", []):
        if isinstance(t, dict) and t.get("id") is not None:
            tid = str(t["id"]).strip()
            if tid:
                entry = dict(t)
                entry["id"] = tid
                tools_by_id[tid] = entry

    for t in override.get("tools", []):
        if isinstance(t, dict) and t.get("id") is not None:
            tid = str(t["id"]).strip()
            if not tid:
                continue
            if tid in tools_by_id:
                existing = tools_by_id[tid]
                nested = {
                    key: {**existing.get(key, {}), **t.get(key, {})} for key in ("config", "match")
                }
                existing.update(t)
                existing["id"] = tid
                existing.update(nested)
            else:
                entry = dict(t)
                entry["id"] = tid
                tools_by_id[tid] = entry

    result["tools"] = list(tools_by_id.values())
    return result


def _is_safe_segment(cid: str) -> bool:
    """Return True if cid is a single directory segment without path traversal."""
    return (
        bool(cid)
        and cid not in (".", "..")
        and "/" not in cid
        and "\\" not in cid
        and "\x00" not in cid
    )


def _safe_tools_yaml(base_dir: Path, cid: str) -> Path | None:
    """Return base_dir / cid / tools.yaml only when strictly contained within base_dir."""
    if not _is_safe_segment(cid):
        return None
    candidate = base_dir / cid / "tools.yaml"
    try:
        base_resolved = base_dir.resolve(strict=False)
        cand_resolved = candidate.resolve(strict=False)
    except OSError, ValueError:
        return None
    if not cand_resolved.is_relative_to(base_resolved):
        return None
    if cand_resolved.parent.parent != base_resolved:
        return None
    return candidate if candidate.is_file() else None


def _find_game_tools_yaml(base_dir: Path, game_id: str, domain: str) -> Path | None:
    """Resolve a game's tools.yaml deterministically across normalized aliases."""
    explicit_candidates = [
        cid
        for cid in (
            domain,
            game_id,
            game_id.lower().replace(" ", ""),
            domain.replace("_", ""),
        )
        if cid
    ]
    seen: set[str] = set()
    for cid in explicit_candidates:
        if cid in seen:
            continue
        seen.add(cid)
        found = _safe_tools_yaml(base_dir, cid)
        if found is not None:
            return found

    if not base_dir.is_dir():
        return None

    from dunamodmanager.core.parser import get_game_domain

    norm_compact = (domain or game_id.lower().strip()).replace("_", "").replace(" ", "")
    if not norm_compact:
        return None
    try:
        children = sorted(base_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return None
    for child in children:
        if not child.is_dir() or not _is_safe_segment(child.name):
            continue
        child_domain = get_game_domain(child.name)
        child_compact = child.name.lower().replace("_", "").replace(" ", "")
        if (domain and child_domain == domain) or child_compact == norm_compact:
            found = _safe_tools_yaml(base_dir, child.name)
            if found is not None:
                return found
    return None


def _is_contained_regular_tools_yaml(user_dir_resolved: Path, child: Path) -> Path | None:
    """Return child / tools.yaml only when neither child nor file is a symlink escaping user_dir."""
    if not _is_safe_segment(child.name):
        return None
    try:
        child_mode = child.lstat().st_mode
    except OSError:
        return None
    if not stat.S_ISDIR(child_mode):
        return None
    candidate = child / "tools.yaml"
    try:
        cand_mode = candidate.lstat().st_mode
    except OSError:
        return None
    if not stat.S_ISREG(cand_mode):
        return None
    try:
        cand_resolved = candidate.resolve(strict=True)
    except OSError, ValueError:
        return None
    if not cand_resolved.is_relative_to(user_dir_resolved):
        return None
    if cand_resolved.parent.parent != user_dir_resolved:
        return None
    return cand_resolved


def find_user_tools_yamls(user_dir: Path, identifiers: tuple[str, ...]) -> list[Path]:
    """Discover user <domain>/tools.yaml files matching identifiers without following symlinks."""
    try:
        user_dir_resolved = user_dir.resolve(strict=True)
    except OSError:
        return []
    if not user_dir_resolved.is_dir():
        return []

    from dunamodmanager.core.parser import get_game_domain

    domains: set[str] = set()
    compact_keys: set[str] = set()
    exact_keys: set[str] = set()
    for ident in identifiers:
        if not ident:
            continue
        exact_keys.add(ident.casefold())
        dom = get_game_domain(ident)
        if dom:
            domains.add(dom.casefold())
            compact = dom.lower().replace("_", "").replace(" ", "")
            if compact:
                compact_keys.add(compact)
        compact_id = ident.lower().replace("_", "").replace(" ", "")
        if compact_id:
            compact_keys.add(compact_id)

    if not exact_keys and not domains and not compact_keys:
        return []

    try:
        with os.scandir(user_dir_resolved) as entries:
            children = sorted((Path(entry.path) for entry in entries), key=lambda p: p.name.lower())
    except OSError:
        return []

    found: list[Path] = []
    seen: set[Path] = set()
    for child in children:
        if not _is_safe_segment(child.name):
            continue
        child_domain = get_game_domain(child.name).casefold()
        child_compact = child.name.lower().replace("_", "").replace(" ", "")
        matches = (
            child.name.casefold() in exact_keys
            or (child_domain and child_domain in domains)
            or (child_compact and child_compact in compact_keys)
        )
        if not matches:
            continue
        resolved_yaml = _is_contained_regular_tools_yaml(user_dir_resolved, child)
        if resolved_yaml is not None and resolved_yaml not in seen:
            seen.add(resolved_yaml)
            found.append(resolved_yaml)
    return found


def _file_signature(path: Path | None) -> tuple[str, int, int] | None:
    """Return (path_str, mtime_ns, size) for cache validation, or None if missing."""
    if path is None:
        return None
    try:
        st = path.stat()
        return (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return None


@dataclass
class _Definition:
    merged: dict[str, Any]
    sources: dict[tuple[str, str], MessageSource]
    override: dict[str, Any]


class ToolConfigLoader:
    """Loads, merges, and caches game-specific and generic tools.yaml configurations."""

    _instances_lock = threading.Lock()
    _instances: weakref.WeakSet[ToolConfigLoader] = weakref.WeakSet()

    def __init__(
        self,
        bundled_dir: Path | None = None,
        user_dir: Path | None = None,
    ) -> None:
        if bundled_dir is None:
            self.bundled_dir = Path(__file__).parent.parent.parent / "configs" / "plugins"
        else:
            self.bundled_dir = bundled_dir

        if user_dir is None:
            from dunamodmanager.core.config import config

            self.user_dir = config.config_dir / "plugins"
        else:
            self.user_dir = user_dir

        self._lock = threading.RLock()
        self._cache: dict[str, tuple[tuple[tuple[str, int, int] | None, ...], _Definition]] = {}
        with ToolConfigLoader._instances_lock:
            ToolConfigLoader._instances.add(self)

    @classmethod
    def clear_all_caches(cls) -> None:
        """Clear in-memory tool config caches across all live loader instances."""
        with cls._instances_lock:
            loaders = list(cls._instances)
        for loader in loaders:
            loader.clear_cache()

    def clear_cache(self) -> None:
        """Clears the in-memory tool config cache."""
        with self._lock:
            self._cache.clear()

    def has_game_config(self, game_id: str) -> bool:
        """Checks if a game-specific tools.yaml exists (bundled or user override)."""
        from dunamodmanager.core.parser import get_game_domain

        domain = get_game_domain(game_id)
        if _find_game_tools_yaml(self.bundled_dir, game_id, domain) is not None:
            return True
        if _find_game_tools_yaml(self.user_dir, game_id, domain) is not None:
            return True
        return False

    def is_configured_for_game(self, game_id: str) -> bool:
        """Checks if game has game-specific tools.yaml with tools defined."""
        if not self.has_game_config(game_id):
            return False

        return bool(self._load_definition(game_id).merged.get("tools"))

    def _load_definition(self, game_id: str) -> _Definition:
        """
        Loads the merged ToolConfig for the specified game_id.
        Merges generic baseline + bundled game tools.yaml + user override tools.yaml.
        Raises ValueError with the source path for unreadable or invalid input;
        rejected input is never cached or replaced with bundled defaults.
        """
        from dunamodmanager.core.parser import get_game_domain

        domain = get_game_domain(game_id)
        cache_key = (domain or game_id.lower().strip()).replace(" ", "")

        # 1. Resolve bundled, generic, and user override files deterministically
        bundled_game_yaml = _find_game_tools_yaml(self.bundled_dir, game_id, domain)
        generic_yaml = _safe_tools_yaml(self.bundled_dir, "generic")
        user_yaml = _find_game_tools_yaml(self.user_dir, game_id, domain)

        signature = (
            _file_signature(generic_yaml),
            _file_signature(bundled_game_yaml),
            _file_signature(user_yaml),
        )

        with self._lock:
            cached = self._cache.get(cache_key)
            if cached is not None and cached[0] == signature:
                return cached[1]

        base_data: dict[str, Any] = {}
        sources: dict[tuple[str, str], MessageSource] = {}
        override: dict[str, Any] = {}

        for path in (generic_yaml, bundled_game_yaml, user_yaml):
            if path is None or not path.is_file():
                continue
            try:
                loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
                data = yaml.load(path.read_text(encoding="utf-8"), Loader=loader)
            except (OSError, UnicodeError, yaml.YAMLError) as error:
                raise ValueError(f"Cannot load tool configuration {path}: {error}") from error
            errors = validate_tools_config(data, partial=path == user_yaml)
            if errors:
                raise ValueError(f"Invalid tool configuration {path}: {'; '.join(errors)}")
            declaration = path
            if path == user_yaml:
                override = data
                declaration = bundled_game_yaml or path
            source = MessageSource(self.bundled_dir, game_owner(declaration.parent.name))
            for tool in data.get("tools", []):
                for field in TOOL_FIELDS:
                    if field in tool:
                        sources[tool["id"].strip(), field] = source
            base_data = _deep_merge_tools_dict(base_data, data)

        errors = validate_tools_config(base_data)
        if errors:
            detail = "; ".join(errors)
            raise ValueError(f"Invalid merged tool configuration for {game_id}: {detail}")

        definition = _Definition(base_data, sources, override)
        with self._lock:
            self._cache[cache_key] = (signature, definition)
        return definition

    def load_override(self, game_id: str) -> dict[str, Any]:
        """Editable sparse source, without merged defaults or translated prose."""
        return deepcopy(self._load_definition(game_id).override)

    def load_config(self, game_id: str) -> ToolConfig:
        """Materialize a fresh display copy from cached, source-bound definitions."""
        definition = self._load_definition(game_id)
        base_data = definition.merged
        ignored_section = base_data.get("ignored", {})
        ignored_nexus_mod_ids = {
            str(m).strip() for m in ignored_section.get("mod_ids", []) if str(m).strip()
        }
        ignored_exe_names = {
            str(e).strip().lower() for e in ignored_section.get("exe_names", []) if str(e).strip()
        }

        parsed_tools: list[PreconfiguredTool] = []
        for t in base_data.get("tools", []):
            if isinstance(t, dict) and t.get("name"):
                preset = PreconfiguredTool.from_dict(t)
                for field in TOOL_FIELDS:
                    raw = t.get(field, "").strip()
                    if not raw.startswith("i18n:"):
                        continue
                    source = definition.sources[preset.id, field]
                    if field == "name":
                        preset.name = source.english(raw)
                    else:
                        preset.description = source.resolve(raw)
                        preset.registration_description = source.english(raw)
                parsed_tools.append(preset)

        return ToolConfig(
            ignored_nexus_mod_ids=ignored_nexus_mod_ids,
            ignored_exe_names=ignored_exe_names,
            tools=parsed_tools,
        )
