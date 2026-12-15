"""Steam library discovery, manifest parsing, and game detection."""

import logging
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def find_steam_roots() -> list[Path]:
    """Return list of existing Steam installation root directories on Linux."""
    home = Path.home()
    candidates = [
        home / ".local" / "share" / "Steam",
        home / ".steam" / "steam",
        home / ".steam" / "root",
        home / ".var" / "app" / "com.valvesoftware.Steam" / "data" / "Steam",
        home / ".var" / "app" / "com.valvesoftware.Steam" / ".local" / "share" / "Steam",
    ]
    roots: list[Path] = []
    seen: set[str] = set()

    for cand in candidates:
        try:
            if cand.exists() and cand.is_dir():
                resolved = cand.resolve()
                res_str = str(resolved)
                if res_str not in seen:
                    seen.add(res_str)
                    roots.append(resolved)
        except Exception as e:
            logger.debug("Error checking Steam root candidate %s: %s", cand, e)

    return roots


# Excluded Steam tool and runtime patterns (Proton, Steam Linux Runtime, Steamworks, etc.)
EXCLUDED_STEAM_TOOL_PATTERNS = [
    re.compile(r"^proton\s*(\d|\b|exp|hotfix|community|next|bleeding)", re.IGNORECASE),
    re.compile(r"^steam\s*linux\s*runtime", re.IGNORECASE),
    re.compile(r"^steamlinuxruntime", re.IGNORECASE),
    re.compile(r"^steamworks\s*common\s*redistributables", re.IGNORECASE),
    re.compile(r"^steam\s*controller\s*configs", re.IGNORECASE),
    re.compile(r"^steamvr\b", re.IGNORECASE),
    re.compile(r"proton.*(easyanticheat|battleye|runtime)", re.IGNORECASE),
]


def find_steam_libraries(include_ignored: bool = False) -> list[Path]:
    """
    Return all Steam library directories (folders containing a `steamapps/` subdirectory).
    Includes the default root library and secondary libraries defined in `libraryfolders.vdf`.
    Filters out any library path listed in `config.ignored_steam_libraries`.
    """
    from dunamodmanager.core.config import config

    libraries: list[Path] = []
    seen: set[str] = set()
    ignored = (
        {str(Path(x).resolve()) for x in getattr(config, "ignored_steam_libraries", [])}
        if not include_ignored
        else set()
    )

    for root in find_steam_roots():
        root_resolved = root.resolve()
        res_str = str(root_resolved)
        root_steamapps = root_resolved / "steamapps"
        if root_steamapps.exists() and res_str not in seen and res_str not in ignored:
            seen.add(res_str)
            libraries.append(root_resolved)

        # Parse libraryfolders.vdf
        vdf_path = root_steamapps / "libraryfolders.vdf"
        if vdf_path.exists():
            try:
                content = vdf_path.read_text(encoding="utf-8", errors="ignore")
                for match in re.finditer(r'"path"\s+"([^"]+)"', content, re.IGNORECASE):
                    lib_path_str = match.group(1).replace(r"\\", "/")
                    lib_path = Path(lib_path_str)
                    if lib_path.exists() and lib_path.is_dir():
                        resolved = lib_path.resolve()
                        res_str = str(resolved)
                        if res_str not in seen and res_str not in ignored:
                            seen.add(res_str)
                            libraries.append(resolved)
            except Exception as e:
                logger.debug("Error parsing libraryfolders.vdf at %s: %s", vdf_path, e)

    # Check user-configured custom steam libraries
    try:
        for custom_path_str in getattr(config, "custom_steam_libraries", []):
            custom_p = Path(custom_path_str)
            if custom_p.exists() and custom_p.is_dir():
                resolved = custom_p.resolve()
                res_str = str(resolved)
                if res_str not in seen and res_str not in ignored:
                    seen.add(res_str)
                    libraries.append(resolved)
    except Exception as e:
        logger.debug("Error checking custom Steam libraries: %s", e)

    # Check filesystem mounts and external drives (/media, /run/media, /mnt)
    mount_roots = [Path("/media"), Path("/run/media"), Path("/mnt")]
    for mroot in mount_roots:
        if not mroot.exists() or not mroot.is_dir():
            continue
        try:
            for entry in mroot.iterdir():
                candidates = [
                    entry,
                    entry / "SteamLibrary",
                    entry / "Steam",
                    entry / "Games" / "Steam",
                    entry / "Games" / "SteamLibrary",
                ]
                if entry.is_dir():
                    try:
                        for sub in entry.iterdir():
                            if sub.is_dir():
                                candidates.extend(
                                    [
                                        sub,
                                        sub / "SteamLibrary",
                                        sub / "Steam",
                                        sub / "Games" / "Steam",
                                    ]
                                )
                    except Exception as e:
                        logger.debug("Failed scanning mount entry subdirectory '%s': %s", entry, e)
                for cand in candidates:
                    try:
                        if (cand / "steamapps").exists() and cand.is_dir():
                            resolved = cand.resolve()
                            res_str = str(resolved)
                            if res_str not in seen and res_str not in ignored:
                                seen.add(res_str)
                                libraries.append(resolved)
                    except Exception as e:
                        logger.debug("Failed resolving candidate library '%s': %s", cand, e)
        except Exception as e:
            logger.debug("Error scanning mount root %s: %s", mroot, e)

    return libraries


def parse_acf_manifest(acf_path: Path) -> dict[str, str] | None:
    """
    Parse a Steam `appmanifest_<appid>.acf` file and return a dictionary of properties
    such as 'appid', 'name', 'installdir', 'LauncherPath', etc.
    """
    if not acf_path.exists() or not acf_path.is_file():
        return None

    try:
        content = acf_path.read_text(encoding="utf-8", errors="ignore")
        data: dict[str, str] = {}

        for match in re.finditer(r'"([^"]+)"\s+"([^"]*)"', content):
            key = match.group(1).strip()
            val = match.group(2).strip()
            data[key.lower()] = val

        if "appid" not in data:
            match_id = re.search(r"appmanifest_(\d+)\.acf", acf_path.name)
            if match_id:
                data["appid"] = match_id.group(1)

        return data
    except Exception as e:
        logger.debug("Failed to parse ACF manifest %s: %s", acf_path, e)
        return None


def _match_steam_install(steamapps: Path, selected_path: Path) -> dict[str, Any] | None:
    for acf in steamapps.glob("appmanifest_*.acf"):
        manifest = parse_acf_manifest(acf)
        if not manifest or not (installdir := manifest.get("installdir")):
            continue
        if Path(installdir).name != installdir or installdir in (".", ".."):
            continue
        if not (appid := manifest.get("appid")):
            continue
        install_path = (steamapps / "common" / installdir).resolve()
        if selected_path.is_relative_to(install_path):
            return {
                "appid": appid,
                "name": manifest.get("name") or installdir,
                "installdir": installdir,
                "path": install_path,
                "manifest_path": acf,
            }
    return None


def find_steam_app_by_path(game_path: Path) -> dict[str, Any] | None:
    """
    Given a game folder or file path, detect if it corresponds to an installed Steam game.
    Checks upward for a `steamapps/` directory, or searches across all known Steam libraries.
    """
    try:
        resolved = game_path.resolve()
        checked: set[Path] = set()
        for path in (game_path.absolute(), resolved):
            for parent in path.parents:
                if parent.name.lower() != "steamapps":
                    continue
                steamapps = parent.resolve()
                if steamapps not in checked:
                    checked.add(steamapps)
                    if match := _match_steam_install(steamapps, resolved):
                        return match
                break

        for lib in find_steam_libraries():
            steamapps = (lib / "steamapps").resolve()
            if steamapps not in checked and (match := _match_steam_install(steamapps, resolved)):
                return match
    except Exception as e:
        logger.debug("Failed to find Steam app by path %s: %s", game_path, e)

    return None


def normalize_steam_app_id(raw: Any) -> str | None:
    """Normalize a raw Steam App ID value to a trimmed string or None."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return str(raw) if raw > 0 else None
    if isinstance(raw, str):
        cleaned = raw.strip()
        return cleaned or None
    return None


def resolve_plugin_steam_app_id(plugin: Any) -> str | None:
    """Resolve the Steam App ID for a game plugin from metadata or installation path."""
    if plugin is None:
        return None

    app_id = normalize_steam_app_id(getattr(plugin, "steam_app_id", None))
    if app_id:
        return app_id

    deployment_root = getattr(plugin, "deployment_root", None)
    if not deployment_root:
        return None

    try:
        app_info = find_steam_app_by_path(Path(deployment_root))
    except (OSError, TypeError, ValueError) as err:
        logger.debug("Failed resolving Steam App ID from %s: %s", deployment_root, err)
        return None

    if isinstance(app_info, dict):
        return normalize_steam_app_id(app_info.get("appid"))
    return None


def find_steam_app_by_id(steam_app_id: str | int) -> dict[str, Any] | None:
    """
    Given a Steam App ID, locate the installed Steam game across known Steam libraries.
    Directly checks `steamapps/appmanifest_<appid>.acf` in each library without walking dirs.
    Returns app dictionary with appid, name, installdir, path, manifest_path, and installed=True.
    """
    try:
        appid_str = str(steam_app_id).strip()
        if not appid_str or not appid_str.isdigit():
            return None

        manifest_filename = f"appmanifest_{appid_str}.acf"

        for lib in find_steam_libraries():
            steamapps_dir = lib / "steamapps"
            if not steamapps_dir.exists():
                continue

            acf_path = steamapps_dir / manifest_filename
            if not acf_path.is_file():
                continue

            manifest = parse_acf_manifest(acf_path)
            if not manifest:
                continue

            appid = manifest.get("appid", appid_str)
            name = manifest.get("name")
            installdir = manifest.get("installdir")

            if not name or not installdir:
                continue

            game_path = steamapps_dir / "common" / installdir
            if not game_path.exists() or not game_path.is_dir():
                continue

            return {
                "appid": appid,
                "name": name,
                "installdir": installdir,
                "path": game_path,
                "manifest_path": acf_path,
                "installed": True,
            }
    except Exception as e:
        logger.debug("Failed to find Steam app by ID %s: %s", steam_app_id, e)

    return None


def find_all_steam_apps() -> list[dict[str, Any]]:
    """
    Scan all known Steam library directories on the system and return a list
    of all installed games with appid, display name, installdir, and path.
    Excludes Proton runtimes, Steam tools, and missing directories.
    """
    apps: list[dict[str, Any]] = []
    seen_appids: set[str] = set()

    for lib in find_steam_libraries():
        steamapps_dir = lib / "steamapps"
        if not steamapps_dir.exists():
            continue

        for acf in steamapps_dir.glob("appmanifest_*.acf"):
            manifest = parse_acf_manifest(acf)
            if not manifest:
                continue

            appid = manifest.get("appid")
            name = manifest.get("name")
            installdir = manifest.get("installdir")

            if not appid or not name or not installdir:
                continue

            if appid in seen_appids:
                continue

            # Filter out Proton versions, runtimes, and Steam system tools
            if any(p.search(name) or p.search(installdir) for p in EXCLUDED_STEAM_TOOL_PATTERNS):
                continue

            game_path = steamapps_dir / "common" / installdir
            if not game_path.exists() or not game_path.is_dir():
                continue

            seen_appids.add(appid)
            apps.append(
                {
                    "appid": appid,
                    "name": name,
                    "installdir": installdir,
                    "path": game_path,
                    "manifest_path": acf,
                    "installed": True,
                }
            )

    return sorted(apps, key=lambda a: a["name"])


def iter_steam_app_icon_paths(steam_app_id: str | None) -> Iterator[Path]:
    """Yield named icons and hashed App Icon files from the local Steam library cache."""
    app_id = (steam_app_id or "").strip()
    if not re.fullmatch(r"[0-9]+", app_id):
        return

    names = ("icon.jpg", "icon.png", "library_icon.jpg", "library_icon.png")
    for root in find_steam_roots():
        try:
            cache = (root / "appcache" / "librarycache").resolve()
            directory = cache / app_id
            candidates = [cache / f"{app_id}_icon.{ext}" for ext in ("jpg", "png")]
            if directory.resolve().is_relative_to(cache) and directory.is_dir():
                candidates[:0] = [directory / name for name in names]
                entries = sorted(directory.iterdir())
                candidates.extend(
                    entry for entry in entries if re.fullmatch(r"[0-9a-f]{40}\.jpg", entry.name)
                )
                for entry in entries:
                    if entry.is_dir() and entry.resolve().is_relative_to(cache):
                        candidates.extend(entry / name for name in names)
        except (OSError, RuntimeError) as err:
            logger.debug("Could not inspect Steam icon cache for %s: %s", app_id, err)
            continue

        for candidate in candidates:
            try:
                resolved = candidate.resolve()
                if resolved.is_relative_to(cache) and resolved.is_file():
                    yield resolved
            except (OSError, RuntimeError) as err:
                logger.debug("Could not inspect Steam icon %s: %s", candidate, err)


def find_steam_app_artwork(
    steam_app_id: str | int | None,
    *,
    prefer_high_resolution: bool = False,
    card_only: bool = False,
) -> Path | None:
    """
    Search local Steam appcache/librarycache directories for cached artwork.
    Prioritizes horizontal banner images (header, library_header, library_hero)
    over vertical portrait capsules (library_capsule, 600x900).
    Checks direct app ID folders, hashed subdirectories, and legacy flat filenames.
    With card_only, only main capsules and landscape headers are eligible.
    Returns the first matching Path or None.
    """
    if not steam_app_id:
        return None

    sid = str(steam_app_id).strip()
    if not sid:
        return None

    roots = find_steam_roots()

    # Prioritized groups:
    # 1. Primary horizontal 16:9 / wide headers (capsule_616x353 is native 16:9)
    # 2. Store and Library headers
    # 3. Hero wide banners
    # 4. Flat legacy files
    # 5. Vertical capsules (fallback only if no horizontal banner exists)
    priority_groups: list[tuple[str, ...]] = [
        ("capsule_616x353.jpg", "capsule_616x353.png"),
        ("header.jpg", "library_header.jpg", "header.png", "library_header.png"),
        ("library_hero.jpg", "library_hero.png"),
        (f"{sid}_header.jpg", f"{sid}_library_header.jpg", f"{sid}_library_hero.jpg"),
        ("library_capsule.jpg", "library_600x900.jpg"),
    ]

    if card_only:
        priority_groups = [
            *priority_groups[:2],
            (f"{sid}_header.jpg", f"{sid}_library_header.jpg"),
        ]
    elif prefer_high_resolution:
        priority_groups = [
            ("library_hero.jpg", "library_hero.png", f"{sid}_library_hero.jpg"),
            ("library_600x900.jpg", "library_capsule.jpg"),
            *priority_groups,
        ]

    directories: list[tuple[Path, list[Path]]] = []
    for root in roots:
        libcache = root / "appcache" / "librarycache"
        if not libcache.is_dir():
            continue
        app_dir = libcache / sid
        app_dirs: list[Path] = []
        if app_dir.is_dir():
            app_dirs.append(app_dir)
            try:
                app_dirs.extend(sorted(p for p in app_dir.iterdir() if p.is_dir()))
            except OSError as err:
                logger.debug("Error reading Steam artwork directory %s: %s", app_dir, err)
        directories.append((libcache, app_dirs))

    # Apply artwork priority across every Steam root, including hashed folders.
    for group in priority_groups:
        for libcache, app_dirs in directories:
            for directory in [*app_dirs, libcache]:
                for name in group:
                    candidate = directory / name
                    if candidate.is_file() and candidate.stat().st_size > 0:
                        return candidate

    if card_only:
        return None

    for _libcache, app_dirs in directories:
        for directory in app_dirs:
            try:
                for candidate in sorted(directory.iterdir()):
                    if (
                        candidate.is_file()
                        and candidate.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp")
                        and candidate.stat().st_size > 0
                        and not any(
                            x in candidate.name.lower() for x in ("blur", "32x32", "icon", "logo")
                        )
                    ):
                        return candidate
            except OSError as err:
                logger.debug("Failed listing Steam artwork files in %s: %s", directory, err)

    return None


def fetch_steam_app_thumbnail_bytes(steam_app_id: str | int | None) -> bytes | None:
    """
    Retrieve thumbnail image bytes for a Steam game without caching to disk.
    First checks local Steam appcache/librarycache. If not available on disk,
    fetches from Steam CDN directly in-memory.
    """
    if not steam_app_id:
        return None

    sid = str(steam_app_id).strip()
    if not sid:
        return None

    # 1. Check local Steam artwork
    local_path = find_steam_app_artwork(sid)
    if local_path and local_path.is_file():
        try:
            return local_path.read_bytes()
        except Exception as e:
            logger.debug("Failed reading local Steam artwork '%s': %s", local_path, e)

    # 2. In-memory fetch from Steam CDN (without writing to disk)
    try:
        import requests

        from dunamodmanager.core.constants import USER_AGENT

        urls = [
            f"https://cdn.cloudflare.steamstatic.com/steam/apps/{sid}/capsule_231x87.jpg",
            f"https://cdn.cloudflare.steamstatic.com/steam/apps/{sid}/header.jpg",
        ]

        for url in urls:
            try:
                resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=5)
                if resp.status_code == 200 and resp.content:
                    return resp.content
            except Exception as e:
                logger.debug("Failed downloading Steam thumbnail for %s from %s: %s", sid, url, e)
    except Exception as e:
        logger.debug("Failed importing requests or resolving CDN thumbnail for %s: %s", sid, e)

    return None
