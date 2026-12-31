"""Build game definitions from packaged, game-independent template fragments."""

import logging
import re
from pathlib import Path
from typing import Any

import yaml

from dunamodmanager.core.constants.starters import STARTER_TYPES
from dunamodmanager.core.observation import load_mapping
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.overlay import DEFAULT_BUNDLED_PLUGINS_DIR

logger = logging.getLogger(__name__)


def valid_domain(domain: str) -> bool:
    return bool(re.fullmatch(r"[a-z0-9][a-z0-9_-]*", domain)) and domain not in {
        "tools",
        "troubleshoot",
        "troubleshooting",
    }


def game_starter(domain: str, template: str, display_name: str) -> dict[str, Any]:
    """Prepend specific rules before the generic ignores and catch-all."""
    if template not in STARTER_TYPES or not valid_domain(domain):
        raise ValueError("Invalid starter parameters")
    data = load_mapping(DEFAULT_BUNDLED_PLUGINS_DIR / "generic/game.yaml")
    data.update(game_id=domain, display_name=display_name, domain_name=domain)
    if template != "generic":
        path = DEFAULT_BUNDLED_PLUGINS_DIR.parent / "starters" / f"{template}.yaml"
        loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
        fragment = yaml.load(
            path.read_text(encoding="utf-8").replace("__DOMAIN__", domain),
            Loader=loader,
        )
        fragment["deployment_rules"].extend(data["deployment_rules"])
        data.update(fragment)
    return data


def suggest_starter_template(deployment_root: Path) -> str:
    """Heuristically suggest a starter template from top-level game directory markers."""
    try:
        entries = list(deployment_root.iterdir())
    except OSError:
        return "generic"

    dirs: dict[str, Path] = {}
    files: set[str] = set()
    for entry in entries:
        lower = entry.name.lower()
        try:
            if entry.is_dir():
                dirs[lower] = entry
            else:
                files.add(lower)
        except OSError:
            continue

    has_unity_data = any(name.endswith("_data") for name in dirs)
    has_unity_player = "unityplayer.dll" in files

    if "melonloader" in dirs:
        return "unity-melonloader-umm"
    if "bepinex" in dirs:
        return "unity-bepinex"
    if has_unity_data or has_unity_player:
        return "unity-bepinex"

    if "reframework" in dirs or any(
        name.startswith("re_chunk_") and name.endswith(".pak") for name in files
    ):
        return "re-engine"

    engine_dir = dirs.get("engine")
    if engine_dir is not None and (engine_dir / "Binaries").is_dir():
        return "unreal-engine"
    for subdir in dirs.values():
        if (subdir / "Binaries" / "Win64").is_dir() or (subdir / "Content" / "Paks").is_dir():
            return "unreal-engine"

    data_dir = dirs.get("data")
    if data_dir is not None:
        try:
            for child in data_dir.iterdir():
                if child.suffix.lower() in (".esm", ".bsa"):
                    return "bethesda-creation-engine"
        except OSError as exc:
            logger.debug("Could not inspect Data directory %s: %s", data_dir, exc)

    return "generic"


def build_starter_plugin(
    domain: str,
    template: str,
    display_name: str,
    *,
    deployment_root: Path | None = None,
    steam_app_id: str | None = None,
    cover_url: str | None = None,
    exe_names: list[str] | None = None,
    preferred_exe: str | None = None,
    domains: dict[str, str | None] | None = None,
    game_id: str | None = None,
) -> BaseGamePlugin:
    """Build a BaseGamePlugin from a starter template with user/detected metadata."""
    data = game_starter(domain, template, display_name)
    if game_id is not None:
        data["game_id"] = game_id
    if deployment_root is not None:
        data["deployment_root"] = str(deployment_root)
    if steam_app_id is not None:
        data["steam_app_id"] = steam_app_id
    if cover_url is not None:
        data["cover_url"] = cover_url
    if exe_names is not None:
        data["exe_names"] = list(exe_names)
    if preferred_exe is not None:
        data["preferred_exe"] = preferred_exe
    if domains is not None:
        data["domains"] = dict(domains)
    return BaseGamePlugin.from_dict(data)
