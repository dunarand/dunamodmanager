"""Synthetic fixtures and mock data generators for development and UI simulation."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from dunamodmanager.core.models.enums import DownloadStatus

if TYPE_CHECKING:
    from dunamodmanager.core.downloader import DownloadJob

# Preview records are process-local simulations, never persisted library keys.
# Reuse allocations across refreshes and related fixtures without deriving UUIDs
# from upstream IDs, files or versions.
_preview_uids: dict[tuple[str, str], str] = {}
_preview_lock = threading.Lock()


def _preview_uid(game_domain: str, label: str) -> str:
    with _preview_lock:
        key = (game_domain, label)
        if key not in _preview_uids:
            _preview_uids[key] = str(uuid4())
        return _preview_uids[key]


TEST_UNMANAGED_NXM_URI: str = "nxm://unmanaged_game/mods/999/files/1001"
TEST_UNMANAGED_ROR2MM_URI: str = "ror2mm://v1/install/thunderstore.io/author/unmanaged_mod/1.0.0/"


def get_test_nxm_uri(
    game_domain: str = "unmanaged_game",
    mod_id: str = "999",
    file_id: str = "1001",
) -> str:
    """Generate a synthetic NXM URI for testing unmanaged game or mod download flows."""
    return f"nxm://{game_domain}/mods/{mod_id}/files/{file_id}"


def get_test_ror2mm_uri(
    namespace: str = "denikson",
    name: str = "BepInExPack_Valheim",
    version: str = "5.4.2351",
) -> str:
    """Generate a synthetic ror2mm:// protocol URI for testing 1-click install flows."""
    return f"ror2mm://v1/install/thunderstore.io/{namespace}/{name}/{version}/"


def create_fake_download_jobs() -> list[DownloadJob]:
    """Generate synthetic multi-gigabyte download jobs for testing queues and progress bars."""
    from dunamodmanager.core.downloader import DownloadJob

    size_5gb = 5 * 1024 * 1024 * 1024  # 5 GB
    size_25gb = 25 * 1024 * 1024 * 1024  # 25 GB

    job_5gb = DownloadJob(
        game_domain="test_game",
        mod_uid=_preview_uid("test_game", "download_1"),
        file_id="dev_10001",
        url="https://example.com/dev/fake_download_5gb.zip",
        title="Simulated Texture Pack 4K (5 GB)",
        status=DownloadStatus.DOWNLOADING,
        downloaded_bytes=1024 * 1024 * 1024,  # 1 GB completed
        total_bytes=size_5gb,
        speed_bytes_per_sec=28.5 * 1024 * 1024,  # ~28.5 MB/s
        expected_filename="dev_textures_4k.zip",
        timestamp=int(time.time()),
        start_time=time.time() - 36.0,
    )

    job_25gb = DownloadJob(
        game_domain="test_game",
        mod_uid=_preview_uid("test_game", "download_2"),
        file_id="dev_10002",
        url="https://example.com/dev/fake_download_25gb.zip",
        title="Simulated Total Overhaul Mod (25 GB)",
        status=DownloadStatus.QUEUED,
        downloaded_bytes=0,
        total_bytes=size_25gb,
        speed_bytes_per_sec=0.0,
        expected_filename="dev_total_overhaul.zip",
        timestamp=int(time.time()),
        start_time=0.0,
    )

    return [job_5gb, job_25gb]


def create_fake_activity_feed(game_id: str = "test_game") -> list[dict[str, Any]]:
    """Generate realistic timestamped activity feed records for UI development."""
    now = int(time.time())
    one_hour = 3600
    one_day = 86400

    return [
        {
            "file_id": "dev_act_101",
            "mod_uid": _preview_uid(game_id, "library_1"),
            "activity_uid": _preview_uid(game_id, "activity_1"),
            "source": "offsite",
            "provider_mod_id": None,
            "game_id": game_id,
            "mod_title": "Simulated Framework",
            "file_name": "framework_v2.0.zip",
            "version": "2.0.0",
            "category_name": "UPDATE",
            "category_id": 1,
            "file_size": 45_000_000,
            "description": "Major engine compatibility updates and memory optimizations.",
            "uploaded_timestamp": now - (2 * one_hour),
            "is_dismissed": 0,
        },
        {
            "file_id": "dev_act_102",
            "mod_uid": _preview_uid(game_id, "library_2"),
            "activity_uid": _preview_uid(game_id, "activity_2"),
            "source": "offsite",
            "provider_mod_id": None,
            "game_id": game_id,
            "mod_title": "Simulated Script Extender",
            "file_name": "script_extender_v1.5.zip",
            "version": "1.5.0",
            "category_name": "MAIN",
            "category_id": 1,
            "file_size": 12_500_000,
            "description": "New native hooks and dynamic plugin loader.",
            "uploaded_timestamp": now - (5 * one_hour),
            "is_dismissed": 0,
        },
        {
            "file_id": "dev_act_103",
            "mod_uid": _preview_uid(game_id, "library_3"),
            "activity_uid": _preview_uid(game_id, "activity_3"),
            "source": "offsite",
            "provider_mod_id": None,
            "game_id": game_id,
            "mod_title": "Simulated Shader Overhaul",
            "file_name": "shaders_remastered.zip",
            "version": "3.1.0",
            "category_name": "NEW_MAIN_BRANCH",
            "category_id": 1,
            "file_size": 150_000_000,
            "description": "Branch split with enhanced HDR and ambient occlusion presets.",
            "uploaded_timestamp": now - one_day,
            "is_dismissed": 0,
        },
        {
            "file_id": "dev_act_104",
            "mod_uid": _preview_uid(game_id, "library_4"),
            "activity_uid": _preview_uid(game_id, "activity_4"),
            "source": "offsite",
            "provider_mod_id": None,
            "game_id": game_id,
            "mod_title": "Simulated Deprecated Engine Patch",
            "file_name": "engine_patch_legacy.zip",
            "version": "0.9.4",
            "category_name": "FILE_DEMOTED",
            "category_id": 4,
            "file_size": 5_000_000,
            "description": "Superseded by v1.0. Marked as demoted by mod author.",
            "uploaded_timestamp": now - (2 * one_day),
            "is_dismissed": 0,
        },
        {
            "file_id": "dev_act_105",
            "mod_uid": _preview_uid(game_id, "library_5"),
            "activity_uid": _preview_uid(game_id, "activity_5"),
            "source": "offsite",
            "provider_mod_id": None,
            "game_id": game_id,
            "mod_title": "Simulated Archived Addon",
            "file_name": "addon_classic.zip",
            "version": "1.0.1",
            "category_name": "FILE_ARCHIVED",
            "category_id": 5,
            "file_size": 2_000_000,
            "description": "Archived release preserved for historical compatibility.",
            "uploaded_timestamp": now - (4 * one_day),
            "is_dismissed": 0,
        },
    ]


def create_synthetic_mod_archive(target_path: Path, files: dict[str, bytes] | None = None) -> Path:
    """Create a synthetic mod zip archive with customizable or standard file payload."""
    import zipfile

    target_path.parent.mkdir(parents=True, exist_ok=True)
    payload = files or {
        "bin/x64/plugins/synthetic_mod.dll": b"MOCK_PE_HEADER_SYNTHETIC_BINARY",
        "engine/config/synthetic_settings.ini": b"[Settings]\nEnableFastRendering=true\n",
        "readme.txt": b"Simulated mod installation payload for developer testing.\n",
    }
    with zipfile.ZipFile(target_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel_path, data in payload.items():
            zf.writestr(rel_path, data)
    return target_path


def create_synthetic_fomod_archive(
    target_path: Path, mod_name: str = "Simulated FOMOD Mod"
) -> Path:
    """Create a complete synthetic FOMOD zip archive with multiple steps, groups, and options."""
    import zipfile

    target_path.parent.mkdir(parents=True, exist_ok=True)
    module_config_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<config xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
    <moduleName>{mod_name}</moduleName>
    <installSteps order="Explicit">
        <installStep name="Step 1: Texture Quality">
            <group name="Resolution Presets" type="SelectExactlyOne">
                <plugins order="Explicit">
                    <plugin name="Standard Quality (2K)">
                        <description>Optimized textures for standard displays.</description>
                        <files>
                            <file source="payload/standard.bin"
                                  destination="textures/diffuse.bin" priority="0"/>
                        </files>
                        <typeDescriptor>
                            <type name="Recommended"/>
                        </typeDescriptor>
                    </plugin>
                    <plugin name="High Quality (4K)">
                        <description>Ultra-detailed 4K textures.</description>
                        <files>
                            <file source="payload/high.bin"
                                  destination="textures/diffuse.bin" priority="0"/>
                        </files>
                        <typeDescriptor>
                            <type name="Optional"/>
                        </typeDescriptor>
                    </plugin>
                </plugins>
            </group>
        </installStep>
        <installStep name="Step 2: Optional Components">
            <group name="Audio &amp; Shaders" type="SelectAny">
                <plugins order="Explicit">
                    <plugin name="Remastered Sound Effects">
                        <description>High dynamic range audio replacement.</description>
                        <files>
                            <file source="payload/audio.bin"
                                  destination="audio/sfx.bin" priority="1"/>
                        </files>
                        <typeDescriptor>
                            <type name="Optional"/>
                        </typeDescriptor>
                    </plugin>
                </plugins>
            </group>
        </installStep>
    </installSteps>
</config>
"""
    info_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<fomod>
    <Name>{mod_name}</Name>
    <Author>Sample Mod Author</Author>
    <Version>1.0.0</Version>
    <Description>Synthetic multi-step FOMOD installer for GUI testing.</Description>
</fomod>
"""
    with zipfile.ZipFile(target_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("fomod/ModuleConfig.xml", module_config_xml.encode("utf-8"))
        zf.writestr("fomod/info.xml", info_xml.encode("utf-8"))
        zf.writestr("payload/standard.bin", b"STANDARD_TEXTURE_PAYLOAD_BYTES")
        zf.writestr("payload/high.bin", b"HIGH_RESOLUTION_TEXTURE_PAYLOAD_BYTES")
        zf.writestr("payload/audio.bin", b"SYNTHETIC_AUDIO_PAYLOAD_BYTES")

    return target_path


def create_synthetic_mod_library(count: int, game_id: str = "test_game") -> list[dict[str, Any]]:
    """Generate N synthetic mod records for library stress testing and UI virtualization."""
    from dunamodmanager.core.models.enums import ModStatus
    from dunamodmanager.core.parser import get_game_domain

    game_domain = get_game_domain(game_id)
    categories = [
        (1, "Visuals"),
        (2, "Gameplay"),
        (3, "Audio"),
        (4, "User Interface"),
        (5, "Weapons"),
        (6, "Vehicles"),
        (7, "Utilities"),
        (8, "Clothing"),
    ]
    prefixes = [
        "Enhanced",
        "Ultimate",
        "Immersive",
        "HD",
        "Realistic",
        "Advanced",
        "Custom",
        "Dynamic",
        "Minimalist",
        "Expanded",
    ]
    themes = [
        "Lighting",
        "Textures",
        "Combat",
        "Vehicles",
        "Audio",
        "Cyberware",
        "Weather",
        "UI",
        "Inventory",
        "Soundtrack",
        "Hair",
        "Animation",
    ]
    suffixes = [
        "Overhaul",
        "Redux",
        "Expansion",
        "Pack",
        "Tweaks",
        "Rebalance",
        "Fixes",
        "Collection",
        "Edition",
    ]

    mods: list[dict[str, Any]] = []

    for i in range(1, count + 1):
        mod_uid = _preview_uid(game_domain, f"library_{i}")
        cat_id, cat_name = categories[(i - 1) % len(categories)]
        prefix = prefixes[(i * 3) % len(prefixes)]
        theme = themes[(i * 5) % len(themes)]
        suffix = suffixes[(i * 7) % len(suffixes)]
        title = f"{prefix} {theme} {suffix} #{i}"

        # Status distribution: 60% enabled, 25% disabled, 15% downloaded
        status_bucket = i % 20
        if status_bucket < 12:
            status = "1 Enabled"
            active_status = ModStatus.ENABLED
        elif status_bucket < 17:
            status = "1 Disabled"
            active_status = ModStatus.DISABLED
        else:
            status = "1 Downloaded"
            active_status = ModStatus.DOWNLOADED

        is_tool = i % 25 == 0
        is_outdated = (i % 12 == 0) and not is_tool
        update_file_id = f"dev_file_up_{i}" if is_outdated else ""
        file_name = f"{prefix}_{theme}_v1.0.zip".replace(" ", "_")
        update_date = f"2024-06-15T12:00:{i % 60:02d}Z"
        download_date = update_date

        user_tags: list[dict[str, str]] = []
        if i % 7 == 0:
            user_tags.append({"name": "Favorite", "color": "#e05252"})
        if i % 11 == 0:
            user_tags.append({"name": "Testing", "color": "#4a90e2"})

        mod_dict: dict[str, Any] = {
            "mod_uid": mod_uid,
            "source": "offsite",
            "provider_mod_id": None,
            "title": title,
            "author": f"DevAuthor_{(i % 15) + 1}",
            "categories": cat_name,
            "category_id": cat_id,
            "description": (
                f"Synthetic stress test mod #{i} for performance benchmarking and UI "
                "virtualization."
            ),
            "status": status,
            "active_status": active_status,
            "publish_date": "2024-01-01T00:00:00Z",
            "update_date": update_date,
            "download_date": download_date,
            "url": "",
            "picture_url": "",
            "is_outdated": is_outdated,
            "update_file_id": update_file_id,
            "active_file_name": file_name,
            "tags": f"{cat_name}, Dev, Synthetic",
            "user_tags": user_tags,
            "update_ignored": False,
            "is_unavailable": False,
            "is_tool": is_tool,
            "is_isolated_tool": False,
            "tool_strategy": None,
            "needs_repair": False,
            "version": "1.0.0",
            "local_version": "1.0.0",
            "files": [
                {
                    "file_name": file_name,
                    "file_id": f"dev_file_{i}",
                    "status": active_status,
                    "version": "1.0.0",
                    "local_version": "1.0.0",
                    "is_outdated": is_outdated,
                    "update_file_id": update_file_id,
                    "size": 1024 * 1024 * ((i % 50) + 1),
                }
            ],
        }
        mods.append(mod_dict)

    return mods


def create_synthetic_conflict_mods(game_id: str = "test_game") -> list[dict[str, Any]]:
    """Return synthetic mod records matching the conflict topology fixtures."""
    from dunamodmanager.core.models.enums import ModStatus
    from dunamodmanager.core.parser import get_game_domain

    game_domain = get_game_domain(game_id)
    return [
        {
            "mod_uid": _preview_uid(game_domain, "dev_conflict_mod_a"),
            "source": "offsite",
            "provider_mod_id": None,
            "title": "Ultra Graphics HD (Pack A)",
            "author": "DevStudio",
            "categories": "Visuals",
            "category_id": 1,
            "description": "High definition graphics overhaul with engine config tweaks.",
            "status": "1 Enabled",
            "active_status": ModStatus.ENABLED,
            "publish_date": "2024-01-01T00:00:00Z",
            "update_date": "2024-06-15T12:00:00Z",
            "download_date": "2024-06-15T12:00:00Z",
            "url": "",
            "picture_url": "",
            "is_outdated": False,
            "update_file_id": "",
            "active_file_name": "ultra_graphics_hd.zip",
            "tags": "Visuals, Graphics, Dev",
            "user_tags": [],
            "update_ignored": False,
            "is_unavailable": False,
            "is_tool": False,
            "is_isolated_tool": False,
            "tool_strategy": None,
            "needs_repair": False,
            "version": "1.0.0",
            "local_version": "1.0.0",
            "files": [
                {
                    "file_name": "ultra_graphics_hd.zip",
                    "file_id": "dev_file_ca",
                    "status": ModStatus.ENABLED,
                    "version": "1.0.0",
                    "local_version": "1.0.0",
                    "size": 50_000_000,
                }
            ],
        },
        {
            "mod_uid": _preview_uid(game_domain, "dev_conflict_mod_b"),
            "source": "offsite",
            "provider_mod_id": None,
            "title": "Photorealistic Lighting FX (Pack B)",
            "author": "DevStudio",
            "categories": "Visuals",
            "category_id": 1,
            "description": "Photorealistic lighting engine override configuration.",
            "status": "1 Enabled",
            "active_status": ModStatus.ENABLED,
            "publish_date": "2024-01-01T00:00:00Z",
            "update_date": "2024-06-15T12:00:00Z",
            "download_date": "2024-06-15T12:00:00Z",
            "url": "",
            "picture_url": "",
            "is_outdated": False,
            "update_file_id": "",
            "active_file_name": "photoreal_lighting.zip",
            "tags": "Visuals, Lighting, Dev",
            "user_tags": [],
            "update_ignored": False,
            "is_unavailable": False,
            "is_tool": False,
            "is_isolated_tool": False,
            "tool_strategy": None,
            "needs_repair": False,
            "version": "1.0.0",
            "local_version": "1.0.0",
            "files": [
                {
                    "file_name": "photoreal_lighting.zip",
                    "file_id": "dev_file_cb",
                    "status": ModStatus.ENABLED,
                    "version": "1.0.0",
                    "local_version": "1.0.0",
                    "size": 35_000_000,
                }
            ],
        },
        {
            "mod_uid": _preview_uid(game_domain, "dev_variant_mod"),
            "source": "offsite",
            "provider_mod_id": None,
            "title": "Street Textures Overhaul",
            "author": "DevTextureLab",
            "categories": "Visuals",
            "category_id": 1,
            "description": "Multi-variant street texture replacements with resolution packs.",
            "status": "1 Enabled",
            "active_status": ModStatus.ENABLED,
            "publish_date": "2024-01-01T00:00:00Z",
            "update_date": "2024-06-15T12:00:00Z",
            "download_date": "2024-06-15T12:00:00Z",
            "url": "",
            "picture_url": "",
            "is_outdated": False,
            "update_file_id": "",
            "active_file_name": "street_textures_pack.zip",
            "tags": "Visuals, Textures, Dev",
            "user_tags": [],
            "update_ignored": False,
            "is_unavailable": False,
            "is_tool": False,
            "is_isolated_tool": False,
            "tool_strategy": None,
            "needs_repair": False,
            "version": "1.0.0",
            "local_version": "1.0.0",
            "files": [
                {
                    "file_name": "street_textures_pack.zip",
                    "file_id": "dev_file_var",
                    "status": ModStatus.ENABLED,
                    "version": "1.0.0",
                    "local_version": "1.0.0",
                    "size": 120_000_000,
                }
            ],
        },
    ]


def create_synthetic_conflict_report(
    game_id: str = "test_game",
    profile_id: str = "default",
    conflict_service: Any | None = None,
) -> Any:
    """Generate synthetic DeploymentHealthReport with intentional collisions."""
    from dunamodmanager.core.parser import get_game_domain
    from dunamodmanager.core.services.conflict_service import (
        CollisionType,
        DeploymentHealthReport,
        FileCollision,
    )

    game_domain = get_game_domain(game_id)

    # 1. Physical Collision: two mods overriding the exact same script/config
    phys_mods = [
        _preview_uid(game_domain, "dev_conflict_mod_a"),
        _preview_uid(game_domain, "dev_conflict_mod_b"),
    ]
    phys_titles = {
        _preview_uid(game_domain, "dev_conflict_mod_a"): "Ultra Graphics HD (Pack A)",
        _preview_uid(game_domain, "dev_conflict_mod_b"): "Photorealistic Lighting FX (Pack B)",
    }
    phys_winner = (
        conflict_service.resolve_winner(phys_mods, game_domain, profile_id)
        if conflict_service
        else None
    )
    physical_collision = FileCollision(
        rel_path="engine/config/graphics_override.ini",
        collision_type=CollisionType.PHYSICAL,
        competing_selectors=phys_mods,
        competing_titles=phys_titles,
        winning_selector=phys_winner,
        is_resolved=phys_winner is not None,
        source_folders=["dev_conflict_mod_a_stage", "dev_conflict_mod_b_stage"],
    )

    # 2. Variant Collision: mutually exclusive variants of the same mod
    var_mods = [
        f"{_preview_uid(game_domain, 'dev_variant_mod')}::4k_pack",
        f"{_preview_uid(game_domain, 'dev_variant_mod')}::2k_pack",
    ]
    var_titles = {
        f"{_preview_uid(game_domain, 'dev_variant_mod')}::4k_pack": "Street Textures (4K Pack)",
        f"{_preview_uid(game_domain, 'dev_variant_mod')}::2k_pack": "Street Textures (2K Pack)",
        _preview_uid(game_domain, "dev_variant_mod"): "Street Textures Overhaul",
    }
    var_winner = (
        conflict_service.resolve_winner(var_mods, game_domain, profile_id)
        if conflict_service
        else None
    )
    variant_collision = FileCollision(
        rel_path="textures/surfaces/street_asphalt.dds",
        collision_type=CollisionType.VARIANT,
        competing_selectors=var_mods,
        competing_titles=var_titles,
        winning_selector=var_winner,
        is_resolved=var_winner is not None,
        source_folders=["4k_pack", "2k_pack"],
    )

    # 3. Load Order Collision: orderable archives
    order_mods = [
        _preview_uid(game_domain, "dev_audio_mod_1"),
        _preview_uid(game_domain, "dev_audio_mod_2"),
    ]
    order_titles = {
        _preview_uid(game_domain, "dev_audio_mod_1"): "Dynamic Combat Music",
        _preview_uid(game_domain, "dev_audio_mod_2"): "Immersive Ambient Audio",
    }
    order_collision = FileCollision(
        rel_path="archive/pc/mod/soundtrack_overhaul.archive",
        collision_type=CollisionType.LOAD_ORDER,
        competing_selectors=order_mods,
        competing_titles=order_titles,
        winning_selector=_preview_uid(game_domain, "dev_audio_mod_2"),
        is_resolved=True,
        source_folders=["dev_audio_mod_1_stage", "dev_audio_mod_2_stage"],
    )

    return DeploymentHealthReport(
        game_id=game_domain,
        profile_id=profile_id,
        physical_collisions=[physical_collision],
        variant_collisions=[variant_collision],
        order_collisions=[order_collision],
        checksum_mismatches=[],
        missing_links=[],
        is_healthy=False,
    )


def create_synthetic_staged_conflicts(
    staging_root: Path, game_domain: str = "test_game"
) -> list[Path]:
    """Create physical synthetic staged mod directories with overlapping files."""
    from dunamodmanager.core.plugins.models import DeploymentManifest, DeploymentRecord

    staging_root.mkdir(parents=True, exist_ok=True)

    # Mod A
    mod_a_dir = staging_root / "dev_conflict_mod_a_stage"
    mod_a_dir.mkdir(parents=True, exist_ok=True)
    file_a = mod_a_dir / "engine" / "config" / "graphics_override.ini"
    file_a.parent.mkdir(parents=True, exist_ok=True)
    file_a.write_text("[Graphics]\nQuality=Ultra\nShadows=4096\n", encoding="utf-8")

    manifest_a = DeploymentManifest(
        mod_uid=_preview_uid(game_domain, "dev_conflict_mod_a"),
        file_name="ultra_graphics_hd.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="engine/config/graphics_override.ini",
                strategy="copy",
                source_rel_path="engine/config/graphics_override.ini",
                sha256="aaa111",
            )
        ],
    )
    (mod_a_dir / ".dmm_manifest.json").write_text(manifest_a.to_json(), encoding="utf-8")

    # Mod B
    mod_b_dir = staging_root / "dev_conflict_mod_b_stage"
    mod_b_dir.mkdir(parents=True, exist_ok=True)
    file_b = mod_b_dir / "engine" / "config" / "graphics_override.ini"
    file_b.parent.mkdir(parents=True, exist_ok=True)
    file_b.write_text("[Graphics]\nQuality=High\nLighting=Photoreal\n", encoding="utf-8")

    manifest_b = DeploymentManifest(
        mod_uid=_preview_uid(game_domain, "dev_conflict_mod_b"),
        file_name="photoreal_lighting.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="engine/config/graphics_override.ini",
                strategy="copy",
                source_rel_path="engine/config/graphics_override.ini",
                sha256="bbb222",
            )
        ],
    )
    (mod_b_dir / ".dmm_manifest.json").write_text(manifest_b.to_json(), encoding="utf-8")

    return [mod_a_dir, mod_b_dir]


def create_synthetic_steam_library(
    target_dir: Path,
    app_id: str = "999999",
    game_name: str = "Simulated Steam Game",
    installdir: str = "SimulatedSteamGame",
) -> Path:
    """Create a realistic Steam library structure with manifest, common dir, and Proton prefix."""
    steamapps = target_dir / "steamapps"
    steamapps.mkdir(parents=True, exist_ok=True)

    # 1. libraryfolders.vdf
    vdf_content = f""""libraryfolders"
{{
    "0"
    {{
        "path"    "{target_dir.as_posix()}"
        "label"   ""
        "contentid" "0"
        "totalsize" "100000000000"
        "apps"
        {{
            "{app_id}"    "50000000000"
        }}
    }}
}}
"""
    (steamapps / "libraryfolders.vdf").write_text(vdf_content, encoding="utf-8")

    # 2. appmanifest_<id>.acf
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
    (steamapps / f"appmanifest_{app_id}.acf").write_text(acf_content, encoding="utf-8")

    # 3. Game installation folder with simulated executable
    game_dir = steamapps / "common" / installdir
    game_dir.mkdir(parents=True, exist_ok=True)
    (game_dir / "game_executable.exe").write_bytes(b"SYNTHETIC_EXE_HEADER")

    # 4. Proton Prefix hierarchy
    pfx_dir = steamapps / "compatdata" / app_id / "pfx"
    pfx_drive_c = pfx_dir / "drive_c"
    (pfx_drive_c / "windows" / "system32").mkdir(parents=True, exist_ok=True)
    (pfx_drive_c / "users" / "steamuser" / "AppData" / "Local").mkdir(parents=True, exist_ok=True)
    (pfx_dir / "version").write_text("Proton Experimental\n", encoding="utf-8")

    return target_dir


def create_synthetic_troubleshoot_findings() -> dict[str, dict[str, Any]]:
    """Return pre-configured diagnostic issue states for troubleshooter preflight tools."""
    return {
        "gamelogs_parser": {
            "status": "fail",
            "message": "Critical crash signature detected in simulated game logs.",
            "findings": [
                "EXCEPTION_ACCESS_VIOLATION (0xC0000005) at instruction 0x7fff8921",
                "Script hook failure: null pointer dereference in VirtualMemory.reds",
            ],
            "log_path": "/tmp/simulated_crash.log",
        },
        "verify_deployments": {
            "status": "warning",
            "message": "2 altered or missing deployed files detected.",
            "findings": [
                "Checksum mismatch: engine/config/graphics_override.ini",
                "Missing deployed target: bin/x64/plugins/cyber_engine_tweaks/tweaks.json",
            ],
        },
        "check_dependencies": {
            "status": "warning",
            "message": "Missing prerequisite mod detected.",
            "findings": [
                "Mod 'Cyber City Graphics' requires 'TweakXL (v1.8.0+)' which is not installed.",
            ],
        },
        "check_conflicts": {
            "status": "warning",
            "message": "Unresolved file collisions detected in active loadout.",
            "findings": [
                "Competing overwrite: engine/config/graphics_override.ini (2 mods)",
            ],
        },
    }
