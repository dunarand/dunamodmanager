"""Loader for modular tool configurations across bundled plugins and user overrides."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import yaml

from dunamodmanager.core.models.tool_config import (
    PreconfiguredTool,
    ToolConfig,
    validate_tools_config,
)


def _deep_merge_tools_dict(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Deep merges two tools.yaml dictionaries."""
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

    # Merge tools section (keyed by tool id)
    tools_by_id: dict[str, dict[str, Any]] = {}
    for t in base.get("tools", []):
        if isinstance(t, dict) and t.get("id"):
            tools_by_id[str(t["id"])] = dict(t)

    for t in override.get("tools", []):
        if isinstance(t, dict) and t.get("id"):
            tid = str(t["id"])
            if tid in tools_by_id:
                existing = tools_by_id[tid]
                nested = {
                    key: {**existing.get(key, {}), **t.get(key, {})} for key in ("config", "match")
                }
                existing.update(t)
                existing.update(nested)
            else:
                tools_by_id[tid] = dict(t)

    result["tools"] = list(tools_by_id.values())
    return result


class ToolConfigLoader:
    """Loads, merges, and caches game-specific and generic tools.yaml configurations."""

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
            self.user_dir = Path.home() / ".config" / "dunamodmanager" / "plugins"
        else:
            self.user_dir = user_dir

        self._lock = threading.RLock()
        self._cache: dict[str, ToolConfig] = {}

    def clear_cache(self) -> None:
        """Clears the in-memory tool config cache."""
        with self._lock:
            self._cache.clear()

    def has_game_config(self, game_id: str) -> bool:
        """Checks if a game-specific tools.yaml exists (bundled or user override)."""
        from dunamodmanager.core.parser import get_game_domain

        domain = get_game_domain(game_id)
        candidates = [cid for cid in (game_id, domain, game_id.lower().replace(" ", "")) if cid]

        for cid in candidates:
            if (self.bundled_dir / cid / "tools.yaml").is_file():
                return True
            if (self.user_dir / cid / "tools.yaml").is_file():
                return True
        return False

    def is_configured_for_game(self, game_id: str) -> bool:
        """Checks if game has game-specific tools.yaml with tools defined."""
        if not self.has_game_config(game_id):
            return False

        tool_cfg = self.load_config(game_id)
        return len(tool_cfg.tools) > 0

    def load_config(self, game_id: str) -> ToolConfig:
        """
        Loads the merged ToolConfig for the specified game_id.
        Merges generic baseline + bundled game tools.yaml + user override tools.yaml.
        Raises ValueError with the source path for unreadable or invalid input;
        rejected input is never cached or replaced with bundled defaults.
        """
        from dunamodmanager.core.parser import get_game_domain

        domain = get_game_domain(game_id)
        cache_key = domain or game_id.lower().strip()

        with self._lock:
            if cache_key in self._cache:
                return self._cache[cache_key]

        candidates = [cid for cid in (game_id, domain, game_id.lower().replace(" ", "")) if cid]

        # 1. Bundled game tools.yaml
        bundled_game_yaml: Path | None = None
        for cid in candidates:
            cand_path = self.bundled_dir / cid / "tools.yaml"
            if cand_path.is_file():
                bundled_game_yaml = cand_path
                break

        # 2. Bundled generic tools.yaml
        generic_yaml = self.bundled_dir / "generic" / "tools.yaml"

        # 3. User override tools.yaml
        user_yaml: Path | None = None
        for cid in candidates:
            cand_user = self.user_dir / cid / "tools.yaml"
            if cand_user.is_file():
                user_yaml = cand_user
                break

        base_data: dict[str, Any] = {}

        for path in (generic_yaml, bundled_game_yaml, user_yaml):
            if path is None or not path.is_file():
                continue
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, yaml.YAMLError) as error:
                raise ValueError(f"Cannot load tool configuration {path}: {error}") from error
            errors = validate_tools_config(data, partial=path == user_yaml)
            if errors:
                raise ValueError(f"Invalid tool configuration {path}: {'; '.join(errors)}")
            base_data = _deep_merge_tools_dict(base_data, data)

        errors = validate_tools_config(base_data)
        if errors:
            detail = "; ".join(errors)
            raise ValueError(f"Invalid merged tool configuration for {game_id}: {detail}")

        # Convert to typed ToolConfig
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
                parsed_tools.append(PreconfiguredTool.from_dict(t))

        config = ToolConfig(
            ignored_nexus_mod_ids=ignored_nexus_mod_ids,
            ignored_exe_names=ignored_exe_names,
            tools=parsed_tools,
        )

        with self._lock:
            self._cache[cache_key] = config

        return config
