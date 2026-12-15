"""Automated detection, executable scanning, and Nexus domain resolution for games."""

import logging
import os
import re
from pathlib import Path
from typing import Any

from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentRule
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.steam import find_steam_app_by_path

logger = logging.getLogger(__name__)

# Excluded binary filenames and patterns (crash handlers, installers, redists, helpers, etc.)
EXCLUDED_EXE_PATTERNS = [
    re.compile(r"unitycrashhandler", re.IGNORECASE),
    re.compile(r"crashreport", re.IGNORECASE),
    re.compile(r"crashreporter", re.IGNORECASE),
    re.compile(r"bugsplat", re.IGNORECASE),
    re.compile(r"vcredist", re.IGNORECASE),
    re.compile(r"dxsetup", re.IGNORECASE),
    re.compile(r"dotnet", re.IGNORECASE),
    re.compile(r"runtime", re.IGNORECASE),
    re.compile(r"^unins", re.IGNORECASE),
    re.compile(r"installer", re.IGNORECASE),
    re.compile(r"setup", re.IGNORECASE),
    re.compile(r"update(r)?\.exe$", re.IGNORECASE),
    re.compile(r"driverversionchecker", re.IGNORECASE),
    re.compile(r"layerschecker", re.IGNORECASE),
    re.compile(r"larilauncher", re.IGNORECASE),
    re.compile(r"prerequisites", re.IGNORECASE),
    re.compile(r"benchmark", re.IGNORECASE),
]

EXCLUDED_DIR_NAMES = {
    "__pycache__",
    ".git",
    "_commonredist",
    "directx",
    "installers",
    "support",
    "easyanticheat",
    "battleye",
    "data",
    "content",
    "mods",
    "localization",
    "locales",
    "locale",
    "sound",
    "audio",
    "video",
    "videos",
    "textures",
    "dotnetcore",
    "dotnet",
    "mono",
    "redist",
    "prerequisites",
    "driver",
    "launcher",
    "layers",
    "docs",
    "documentation",
    "tools",
    "editor",
}


def _is_binary_executable(file_path: Path) -> bool:
    """Determine if a file is a valid binary executable (.exe, .x86_64, or Linux ELF)."""
    name_lower = file_path.name.lower()

    if name_lower.endswith((".exe", ".x86_64", ".x86", ".bin")):
        return True

    # Check for Linux ELF binary signature (magic bytes 0x7F 'E' 'L' 'F')
    # and ensure file has no non-binary extension
    if "." not in file_path.name and os.access(file_path, os.X_OK):
        try:
            with open(file_path, "rb") as f:
                magic = f.read(4)
                if magic == b"\x7fELF":
                    return True
        except Exception as e:
            logger.debug("Failed to read potential ELF binary %s: %s", file_path, e)

    return False


def scan_executables(deployment_root: Path, max_depth: int = 3) -> list[str]:
    """
    Scan deployment root for executable files (.exe, .x86_64, Linux binaries).
    Returns list of paths relative to deployment root, filtering out installers and crash handlers.
    """
    if not deployment_root.exists() or not deployment_root.is_dir():
        return []

    executables: list[str] = []
    root_resolved = deployment_root.resolve()

    try:
        for current_root, dirs, files in os.walk(root_resolved):
            cur_path = Path(current_root)
            depth = len(cur_path.relative_to(root_resolved).parts)
            if depth > max_depth:
                dirs.clear()
                continue

            # Skip common non-game and asset subdirectories
            dirs[:] = [d for d in dirs if d.lower() not in EXCLUDED_DIR_NAMES]

            for file in files:
                file_path = cur_path / file

                # Check if it's an excluded executable pattern
                if any(pat.search(file) for pat in EXCLUDED_EXE_PATTERNS):
                    continue

                if _is_binary_executable(file_path):
                    rel = file_path.relative_to(root_resolved).as_posix()
                    executables.append(rel)
    except Exception as e:
        logger.debug("Error scanning executables in %s: %s", deployment_root, e)

    # Prioritize root or bin/ executables
    def _sort_key(p: str) -> tuple[int, str]:
        parts = p.split("/")
        if len(parts) == 1:
            return (0, p)
        if parts[0].lower() == "bin":
            return (1, p)
        return (len(parts), p)

    return sorted(executables, key=_sort_key)


def standardize_nexus_domain(game_name: str) -> str:
    """
    Standardize a game name to a candidate Nexus Mods domain slug.
    Strips special characters, removes spaces, and lowercases.
    """
    slug = re.sub(r"[^a-zA-Z0-9]", "", game_name).lower()
    return slug


def detect_game_plugin_data(deployment_root: Path) -> BaseGamePlugin:
    """
    Automatically detect game metadata, Steam App ID, cover URL, executables,
    and match internal presets for a given deployment folder.
    """
    resolved_root = deployment_root.resolve()
    folder_name = resolved_root.name

    # 1. Detect Steam App Info
    steam_info = find_steam_app_by_path(deployment_root)
    if steam_info:
        game_title = steam_info.get("name") or folder_name
        steam_app_id = str(steam_info.get("appid"))
        cover_url = f"https://cdn.cloudflare.steamstatic.com/steam/apps/{steam_app_id}/header.jpg"
    else:
        game_title = folder_name
        steam_app_id = None
        cover_url = None

    # 2. Scan Executables
    scanned_exes = scan_executables(resolved_root)

    # 3. Standardize Nexus Domain
    domain_slug = standardize_nexus_domain(game_title)

    # 4. Check for Internal Preset Match
    preset_match: BaseGamePlugin | None = None
    presets = plugin_registry.get_all_plugins(include_templates=True)
    for p in presets:
        if p.domain_name.lower() == "generic":
            continue
        if (
            p.domain_name.lower() == domain_slug
            or (steam_app_id and p.steam_app_id == steam_app_id)
            or p.display_name.lower() == game_title.lower()
        ):
            preset_match = p
            break

    if preset_match:
        data = preset_match.to_dict()
        data["deployment_root"] = str(resolved_root)
        data["steam_app_id"] = steam_app_id
        if steam_app_id is None:
            # A name-matched preset supplies rules, not evidence of a Steam install.
            for target in data["launch_targets"]:
                target["steam_app_id"] = None
        if cover_url:
            data["cover_url"] = cover_url
        if scanned_exes:
            data["exe_names"] = scanned_exes
        return BaseGamePlugin.from_dict(data)

    # Fallback to Generic Template with Autofilled Fields
    return BaseGamePlugin(
        game_id=game_title,
        domain_name=domain_slug,
        display_name=game_title,
        deployment_root=resolved_root,
        exe_names=scanned_exes,
        preferred_exe=(scanned_exes[0] if len(scanned_exes) == 1 else None),
        launch_method="steam",
        cover_url=cover_url,
        steam_app_id=steam_app_id,
        deployment_rules=[
            DeploymentRule(pattern="fomod/**", strategy="ignore"),
            DeploymentRule(pattern="*.txt", strategy="ignore"),
            DeploymentRule(pattern="*.md", strategy="ignore"),
            DeploymentRule(pattern="*.pdf", strategy="ignore"),
            DeploymentRule(pattern="*.url", strategy="ignore"),
            DeploymentRule(pattern="**", strategy="hardlink", fallback="symlink"),
        ],
        allowed_custom_folders=[],
        game_log_dirs=[],
        mod_log_dirs=[],
        internal_version=1,
    )


def get_discoverable_games(known_games: list[str] | None = None) -> list[dict[str, Any]]:
    """
    Scan Steam libraries and match installed games with bundled presets.
    Filters out already managed games (by game_id, display_name, domain_name, or deployment_root).
    Returns list of candidate dicts:
      - "name": str
      - "appid": str | None
      - "path": Path
      - "preset_matched": bool
      - "plugin": BaseGamePlugin
    Sorted with preset-matched games first, then alphabetically by name.
    """
    from dunamodmanager.core.steam import find_all_steam_apps

    known_set: set[str] = set()
    known_paths: set[str] = set()
    if known_games:
        for g in known_games:
            known_set.add(g.strip().lower())
            p = plugin_registry.find_plugin(g)
            if p:
                known_set.add(p.domain_name.strip().lower())
                known_set.add(p.display_name.strip().lower())
                if p.deployment_root:
                    known_paths.add(str(p.deployment_root).rstrip("/").lower())

    installed_apps = find_all_steam_apps()
    presets = [
        p
        for p in plugin_registry.get_all_plugins(include_templates=False)
        if p.domain_name.lower() != "generic"
    ]

    candidates: list[dict[str, Any]] = []
    seen_paths: set[str] = set()

    for app in installed_apps:
        app_path = Path(app["path"]).resolve()
        path_str = str(app_path).rstrip("/").lower()
        if path_str in known_paths or path_str in seen_paths:
            continue

        app_name = str(app.get("name", "")).strip()
        app_id = str(app.get("appid", "")).strip()

        if app_name.lower() in known_set:
            continue

        # Check for preset match
        preset_match: BaseGamePlugin | None = None
        for p in presets:
            if (
                (app_id and str(p.steam_app_id).strip() == app_id)
                or p.display_name.strip().lower() == app_name.lower()
                or p.domain_name.strip().lower() == standardize_nexus_domain(app_name)
            ):
                preset_match = p
                break

        if preset_match:
            data = preset_match.to_dict()
            data["deployment_root"] = str(app_path)
            if app_id:
                data["steam_app_id"] = app_id
            plugin = BaseGamePlugin.from_dict(data)
            display_title = preset_match.display_name or app_name
            preset_matched = True
        else:
            plugin = detect_game_plugin_data(app_path)
            display_title = plugin.display_name or app_name
            preset_matched = False

        seen_paths.add(path_str)
        candidates.append(
            {
                "name": display_title,
                "appid": app_id or None,
                "path": app_path,
                "preset_matched": preset_matched,
                "plugin": plugin,
            }
        )

    return sorted(candidates, key=lambda c: (not c["preset_matched"], c["name"].lower()))
