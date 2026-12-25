import logging
import os
import re
import shlex
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from dunamodmanager.core.plugins.base import BaseGamePlugin

if TYPE_CHECKING:
    from dunamodmanager.core.services.steam.vdf import SteamVdfService

logger = logging.getLogger(__name__)


def resolve_compatdata_override(
    launch_options: str | None, app_id: str | int | None
) -> Path | None:
    """Read the compatdata assignment from Steam launch options without executing them."""
    raw: str | None = None
    if launch_options:
        try:
            tokens = shlex.split(launch_options)
        except ValueError as error:
            logger.debug("Could not parse Steam launch options: %s", error)
        else:
            for token in tokens:
                if token == "%command%":
                    break
                if token.startswith("STEAM_COMPAT_DATA_PATH="):
                    raw = token.split("=", 1)[1]
    if raw is None:
        return None
    if app_id is not None:
        raw = raw.replace("${STEAM_COMPAT_APP_ID}", str(app_id))
        raw = re.sub(r"\$STEAM_COMPAT_APP_ID\b", str(app_id), raw)
    return Path(os.path.expanduser(os.path.expandvars(raw)))


def find_proton_prefix(
    plugin: BaseGamePlugin,
    *,
    allow_simulation: bool = True,
    vdf_service: "SteamVdfService | None" = None,
) -> Path | None:
    """
    Locates the Wine/Proton compatdata prefix directory for a given game.
    Checks relative to deployment_root in Steam libraries, standard Steam
    paths, and common Flatpak Steam prefix paths.
    """
    app_id = plugin.steam_app_id
    dep_root = plugin.deployment_root
    launch_options = None
    if app_id:
        if vdf_service is None:
            from dunamodmanager.core.services.steam.vdf import SteamVdfService

            vdf_service = SteamVdfService()
        launch_options = vdf_service.get_launch_options(app_id)
    compatdata = resolve_compatdata_override(launch_options, app_id)
    if compatdata is not None:
        prefix = compatdata / "pfx"
        return prefix if prefix.is_absolute() and prefix.is_dir() else None

    # 1. Search relative to deployment_root if under a Steam library
    if app_id and dep_root:
        try:
            dep_path = Path(dep_root).resolve()
            for parent in dep_path.parents:
                if parent.name.lower() == "common":
                    steamapps = parent.parent
                    pfx_candidate = steamapps / "compatdata" / str(app_id) / "pfx"
                    if pfx_candidate.is_dir():
                        return pfx_candidate
        except Exception as e:
            logger.debug("Error checking relative steamapps directory: %s", e)

    # 2. Check standard and custom Steam library compatdata paths
    if app_id:
        steam_roots = [
            Path.home() / ".local" / "share" / "Steam",
            Path.home() / ".steam" / "steam",
            Path.home() / ".steam" / "root",
            Path.home() / ".var" / "app" / "com.valvesoftware.Steam" / ".local" / "share" / "Steam",
            Path.home() / ".var" / "app" / "com.valvesoftware.Steam" / "data" / "Steam",
        ]
        try:
            from dunamodmanager.core.config import config

            for raw_lib in config.custom_steam_libraries or ():
                if isinstance(raw_lib, str) and raw_lib.strip():
                    lib_path = Path(raw_lib.strip())
                    if lib_path not in steam_roots:
                        steam_roots.append(lib_path)
        except Exception as e:
            logger.debug("Could not inspect custom Steam libraries: %s", e)
        for s_root in steam_roots:
            candidates = [s_root / "steamapps" / "compatdata" / str(app_id) / "pfx"]
            if s_root.name.lower() == "steamapps":
                candidates.append(s_root / "compatdata" / str(app_id) / "pfx")
            for pfx in candidates:
                if pfx.is_dir():
                    return pfx

    # 3. Check if deployment_root itself is inside a custom Wine prefix
    if dep_root:
        try:
            dep_path = Path(dep_root).resolve()
            for parent in dep_path.parents:
                if parent.name.lower() == "drive_c":
                    return parent.parent
        except Exception as e:
            logger.debug("Failed to inspect parents for Wine drive_c: %s", e)

    if not allow_simulation:
        return None

    from dunamodmanager.core.dev import dev_harness

    if app_id and dev_harness.mock_proton:
        return dev_harness.get_mock_proton_prefix(str(app_id))

    return None


def find_wine_user_dir(prefix_dir: Path) -> Path | None:
    """Finds the primary Windows user directory inside a Wine/Proton prefix."""
    users_dir = prefix_dir / "drive_c" / "users"
    if not users_dir.is_dir():
        return None

    # Priority candidates: steamuser, current system user, defuser
    current_user = os.getenv("USER", "")
    priority = ["steamuser", current_user, "defuser"]

    for name in priority:
        if name:
            cand = users_dir / name
            if cand.is_dir():
                return cand

    # Fallback to any directory that is not 'Public'
    for child in users_dir.iterdir():
        if child.is_dir() and child.name.lower() != "public":
            return child

    return None


def get_xdg_directory(var_name: str) -> Path:
    """
    Returns the resolved Path for a standard XDG directory or HOME,
    querying the live process environment first and falling back
    strictly to XDG Base Directory specification defaults.
    """
    home = Path.home()
    env_home = os.getenv("HOME")
    resolved_home = Path(env_home).expanduser() if env_home and env_home.strip() else home

    fallbacks: dict[str, Path] = {
        "XDG_DATA_HOME": resolved_home / ".local" / "share",
        "XDG_CONFIG_HOME": resolved_home / ".config",
        "XDG_STATE_HOME": resolved_home / ".local" / "state",
        "XDG_CACHE_HOME": resolved_home / ".cache",
        "HOME": resolved_home,
    }

    env_val = os.getenv(var_name)
    if env_val and env_val.strip():
        return Path(env_val).expanduser()
    return fallbacks.get(var_name, resolved_home)


def resolve_portable_path(
    path_str: str,
    prefix_dir: Path | None = None,
    deployment_root: Path | None = None,
    *,
    follow_symlinks: bool = True,
) -> Path | None:
    """
    Expands both Windows-style (%VAR%) and Linux/POSIX-style ($VAR, ${VAR})
    environment variables and resolves relative paths into absolute Linux
    filesystem paths. Returns None if the path requires Windows/Proton prefix
    resolution but no valid prefix is provided.
    """
    p_str = path_str.strip().replace("\\", "/")

    # 1. Expand Linux environment variables ($VAR and ${VAR})
    supported_posix = {
        "XDG_DATA_HOME",
        "XDG_CONFIG_HOME",
        "XDG_STATE_HOME",
        "XDG_CACHE_HOME",
        "HOME",
    }

    def _sub_posix(match: re.Match[str]) -> str:
        var = match.group(1) or match.group(2)
        if var in supported_posix:
            return str(get_xdg_directory(var))
        env_val = os.getenv(var)
        if env_val is not None:
            return env_val
        return match.group(0)

    p_str = re.sub(r"\$\{([a-zA-Z0-9_]+)\}|\$([a-zA-Z0-9_]+)", _sub_posix, p_str)

    # 2. Expand Windows environment variables (%VAR%) if a Proton prefix is provided
    has_env_var = bool(re.search(r"%[a-zA-Z0-9_]+%", p_str))
    if has_env_var and prefix_dir and prefix_dir.is_dir():
        user_dir = find_wine_user_dir(prefix_dir) or (
            prefix_dir / "drive_c" / "users" / "steamuser"
        )
        replacements = {
            "%LOCALAPPDATA%": str(user_dir / "AppData" / "Local"),
            "%APPDATA%": str(user_dir / "AppData" / "Roaming"),
            "%USERPROFILE%": str(user_dir),
            "%TEMP%": str(user_dir / "AppData" / "Local" / "Temp"),
            "%TMP%": str(user_dir / "AppData" / "Local" / "Temp"),
            "%PROGRAMDATA%": str(prefix_dir / "drive_c" / "ProgramData"),
        }

        for var, val in replacements.items():
            pattern = re.compile(re.escape(var), re.IGNORECASE)
            p_str = pattern.sub(lambda _: val, p_str)

    # 3. Handle drive letters like C:/...
    is_drive_letter = bool(re.match(r"^[a-zA-Z]:/", p_str))
    if is_drive_letter and prefix_dir and prefix_dir.is_dir():
        drive_letter = p_str[0].lower()
        sub_path = p_str[3:]
        p_str = str(prefix_dir / f"drive_{drive_letter}" / sub_path)

    # If unexpanded Windows variables or drive letters remain without a prefix, path is unresolvable
    if bool(re.search(r"%[a-zA-Z0-9_]+%", p_str)) or bool(re.match(r"^[a-zA-Z]:/", p_str)):
        return None

    # 4. If it's a relative path (does not start with / or ~)
    if not p_str.startswith("/") and not p_str.startswith("~"):
        if deployment_root is None:
            return None
        dep_base = (
            Path(deployment_root).resolve()
            if follow_symlinks
            else Path(os.path.normpath(str(Path(deployment_root).absolute())))
        )
        res = dep_base / p_str
        resolved = res.resolve() if follow_symlinks else Path(os.path.normpath(str(res.absolute())))
        if not resolved.is_relative_to(dep_base):
            logger.warning(
                "Rejected relative path '%s' escaping deployment root '%s'",
                path_str,
                dep_base,
            )
            return None
        return resolved

    res = Path(p_str).expanduser()
    return res.resolve() if follow_symlinks else Path(os.path.normpath(str(res.absolute())))


def get_resolved_game_logs(
    plugin: BaseGamePlugin,
    *,
    read_only: bool = False,
    include_patterns: bool = False,
) -> dict[str, list[dict[str, Any]]]:
    """
    Returns resolved game engine and mod log locations with metadata:
    - raw: Original configured path/pattern
    - path: Resolved absolute filesystem Path (or None if unresolvable)
    - exists: Boolean whether directory or file exists on disk
    When include_patterns is set, final-component globs resolve to their
    containing directory and include a separate pattern for discovery.
    """
    prefix = find_proton_prefix(plugin, allow_simulation=not read_only)
    dep_root = plugin.deployment_root

    result: dict[str, list[dict[str, Any]]] = {"engine": [], "mod": []}
    for category, locations in (("engine", plugin.game_log_dirs), ("mod", plugin.mod_log_dirs)):
        for raw in locations:
            portable = PurePosixPath(raw.strip().replace("\\", "/"))
            pattern = portable.name if any(char in portable.name for char in "*?[") else None
            if pattern and not include_patterns:
                continue
            res_path = resolve_portable_path(
                portable.parent.as_posix() if pattern else raw,
                prefix_dir=prefix,
                deployment_root=dep_root,
                follow_symlinks=not read_only,
            )
            entry = {
                "raw": raw,
                "path": res_path,
                "exists": res_path.exists() if res_path is not None else False,
            }
            if pattern:
                entry["pattern"] = pattern
            result[category].append(entry)
    return result


def to_portable_plugin_path(
    target_path: Path | str,
    plugin: BaseGamePlugin,
) -> str:
    """
    Converts an absolute filesystem path into a portable string representation:
    1. If inside plugin.deployment_root, returns posix path relative to deployment_root
       (e.g. 'r6/logs').
    2. If inside Proton prefix Windows user directories (%LOCALAPPDATA%, %APPDATA%,
       %USERPROFILE%, %TEMP%), returns Windows environment variable string
       (e.g. '%LOCALAPPDATA%/REDEngine/ReportQueue').
    3. If inside Proton prefix drive_c/ProgramData, returns '%PROGRAMDATA%/...'.
    4. If inside standard XDG directories ($XDG_CONFIG_HOME, $XDG_DATA_HOME,
       $XDG_STATE_HOME, $XDG_CACHE_HOME), returns portable POSIX token
       (e.g. '$XDG_CONFIG_HOME/unity3d/Team Cherry/Hollow Knight Silksong').
    5. Otherwise returns posix string of the path.
    """
    path = Path(target_path).resolve()

    # 1. Relative to deployment_root
    if plugin.deployment_root:
        dep_root = Path(plugin.deployment_root).resolve()
        if path.is_relative_to(dep_root):
            return path.relative_to(dep_root).as_posix()

    # 2. Relative to Proton prefix
    prefix = find_proton_prefix(plugin)
    if prefix and prefix.is_dir():
        prefix_res = prefix.resolve()
        user_dir = find_wine_user_dir(prefix_res) or (
            prefix_res / "drive_c" / "users" / "steamuser"
        )

        local_appdata = (user_dir / "AppData" / "Local").resolve()

        # Check Temp (inside Local AppData, so must be tested before Local AppData)
        temp_dir = (local_appdata / "Temp").resolve()
        if path.is_relative_to(temp_dir):
            return f"%TEMP%/{path.relative_to(temp_dir).as_posix()}"

        # Check Local AppData
        if path.is_relative_to(local_appdata):
            return f"%LOCALAPPDATA%/{path.relative_to(local_appdata).as_posix()}"

        # Check Roaming AppData
        roaming_appdata = (user_dir / "AppData" / "Roaming").resolve()
        if path.is_relative_to(roaming_appdata):
            return f"%APPDATA%/{path.relative_to(roaming_appdata).as_posix()}"

        # Check ProgramData
        prog_data = (prefix_res / "drive_c" / "ProgramData").resolve()
        if path.is_relative_to(prog_data):
            return f"%PROGRAMDATA%/{path.relative_to(prog_data).as_posix()}"

        # Check User Profile
        user_dir_res = user_dir.resolve()
        if path.is_relative_to(user_dir_res):
            return f"%USERPROFILE%/{path.relative_to(user_dir_res).as_posix()}"

    # 3. Relative to XDG directories
    config_home = get_xdg_directory("XDG_CONFIG_HOME").resolve()
    if path.is_relative_to(config_home):
        return f"$XDG_CONFIG_HOME/{path.relative_to(config_home).as_posix()}"

    data_home = get_xdg_directory("XDG_DATA_HOME").resolve()
    if path.is_relative_to(data_home):
        return f"$XDG_DATA_HOME/{path.relative_to(data_home).as_posix()}"

    state_home = get_xdg_directory("XDG_STATE_HOME").resolve()
    if path.is_relative_to(state_home):
        return f"$XDG_STATE_HOME/{path.relative_to(state_home).as_posix()}"

    cache_home = get_xdg_directory("XDG_CACHE_HOME").resolve()
    if path.is_relative_to(cache_home):
        return f"$XDG_CACHE_HOME/{path.relative_to(cache_home).as_posix()}"

    return path.as_posix()
