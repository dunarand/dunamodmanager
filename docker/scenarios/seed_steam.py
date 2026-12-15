#!/usr/bin/env python3
"""Seed synthetic Steam installations and libraries for DMM container testing.

Establishes:
1. Primary Steam root (~/.local/share/Steam) with libraryfolders.vdf
2. Secondary drive mount (/mnt/secondary_drive/SteamLibrary) referenced in VDF
3. Synthetic games with appmanifests, dummy executables, and Proton prefix structures
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def write_vdf(steamapps_dir: Path, primary_dir: Path, secondary_dir: Path) -> None:
    """Generate libraryfolders.vdf with primary and secondary storage entries."""
    vdf_content = f""""libraryfolders"
{{
    "0"
    {{
        "path"          "{primary_dir.as_posix()}"
        "label"         ""
        "contentid"     "0"
        "totalsize"     "500000000000"
        "apps"
        {{
            "1091500"   "70000000000"
        }}
    }}
    "1"
    {{
        "path"          "{secondary_dir.as_posix()}"
        "label"         "Secondary NVMe"
        "contentid"     "1"
        "totalsize"     "1000000000000"
        "apps"
        {{
            "489830"    "45000000000"
        }}
    }}
}}
"""
    vdf_file = steamapps_dir / "libraryfolders.vdf"
    vdf_file.write_text(vdf_content, encoding="utf-8")
    print(f"[seed_steam] Created VDF at {vdf_file}")


def seed_synthetic_game(
    library_dir: Path,
    app_id: str,
    game_name: str,
    installdir: str,
    exe_relative_path: str,
) -> None:
    """Create a realistic Steam app structure with manifest, dummy executable, and Proton prefix."""
    steamapps = library_dir / "steamapps"
    common = steamapps / "common"
    compatdata = steamapps / "compatdata" / app_id / "pfx"

    # 1. Manifest
    acf_content = f""""AppState"
{{
    "appid"       "{app_id}"
    "Universe"    "1"
    "name"        "{game_name}"
    "StateFlags"  "4"
    "installdir"  "{installdir}"
    "LastUpdated" "1718452800"
    "SizeOnDisk"  "50000000000"
    "buildid"     "12345678"
}}
"""
    manifest_path = steamapps / f"appmanifest_{app_id}.acf"
    manifest_path.write_text(acf_content, encoding="utf-8")

    # 2. Game folder & executable
    game_dir = common / installdir
    exe_path = game_dir / exe_relative_path
    exe_path.parent.mkdir(parents=True, exist_ok=True)
    if not exe_path.exists():
        exe_path.write_bytes(b"MZ_SYNTHETIC_PE_HEADER_DMM_CONTAINER")

    # 3. Proton Prefix
    pfx_drive_c = compatdata / "drive_c"
    (pfx_drive_c / "windows" / "system32").mkdir(parents=True, exist_ok=True)
    (pfx_drive_c / "users" / "steamuser" / "AppData" / "Local").mkdir(parents=True, exist_ok=True)
    (compatdata / "version").write_text("Proton Experimental\n", encoding="utf-8")

    print(f"[seed_steam] Seeded '{game_name}' ({app_id}) in {library_dir}")


def check_container_environment() -> None:
    """Ensure execution is strictly inside Docker container to prevent host pollution."""
    import os

    if os.environ.get("DMM_DEV_CONTAINER") != "1" and not os.environ.get("DMM_DEV_ALLOW_HOST"):
        sys.stderr.write(
            "\n[FATAL] Host Environment Protection Guard:\n"
            "seed_steam.py generates synthetic Steam installations and libraryfolders.vdf.\n"
            "It must only be executed inside the isolated Docker dev environment.\n\n"
            "To override this check for sandboxed testing, set DMM_DEV_ALLOW_HOST=1.\n\n"
        )
        sys.exit(1)


def main() -> int:
    check_container_environment()
    parser = argparse.ArgumentParser(description="Seed synthetic Steam libraries for DMM container")
    parser.add_argument(
        "--primary",
        type=Path,
        default=Path.home() / ".local" / "share" / "Steam",
        help="Primary Steam installation directory",
    )
    parser.add_argument(
        "--secondary",
        type=Path,
        default=Path("/mnt/secondary_drive/SteamLibrary"),
        help="Secondary Steam library mount point",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing Steam library configurations",
    )
    args = parser.parse_args()

    primary_steamapps = args.primary / "steamapps"
    secondary_steamapps = args.secondary / "steamapps"

    primary_steamapps.mkdir(parents=True, exist_ok=True)
    secondary_steamapps.mkdir(parents=True, exist_ok=True)

    marker = args.primary / ".dmm_seeded"
    if marker.exists() and not args.force:
        print("[seed_steam] Environment already seeded. Use --force to re-seed.")
        return 0

    print(
        f"[seed_steam] Seeding Steam environment:\n"
        f"  Primary={args.primary}\n"
        f"  Secondary={args.secondary}"
    )

    # Write unified libraryfolders.vdf to primary steamapps
    write_vdf(primary_steamapps, args.primary, args.secondary)

    # Also seed a copy in secondary so tools checking secondary VDF find it
    write_vdf(secondary_steamapps, args.primary, args.secondary)

    # Game 1: Primary Steam drive -> Cyberpunk 2077
    seed_synthetic_game(
        library_dir=args.primary,
        app_id="1091500",
        game_name="Cyberpunk 2077",
        installdir="Cyberpunk 2077",
        exe_relative_path="bin/x64/Cyberpunk2077.exe",
    )

    # Game 2: Secondary mount drive -> Skyrim Special Edition
    seed_synthetic_game(
        library_dir=args.secondary,
        app_id="489830",
        game_name="The Elder Scrolls V: Skyrim Special Edition",
        installdir="Skyrim Special Edition",
        exe_relative_path="SkyrimSE.exe",
    )

    marker.write_text("seeded\n", encoding="utf-8")
    print("[seed_steam] Seeding complete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
