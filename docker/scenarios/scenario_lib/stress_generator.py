"""Procedural stress collection generator for simulating massive modlists (~2,500 mods).

Generates realistic, schema-compliant ScenarioCatalog topologies mocking large collections
(like 'Welcome to Night City' or 'Nolvus') with ~50-100 GB logical size and <100 MB physical disk.
"""

from __future__ import annotations

import random
import time
import uuid
from typing import TYPE_CHECKING, Any
from xml.sax.saxutils import escape

from docker.scenarios.scenario_lib.identities import scenario_mod_uid

if TYPE_CHECKING:
    from dunamodmanager.core.db.manager import DatabaseManager

from dunamodmanager.core.dev.catalog import (
    ModRequirement,
    ModRevision,
    ScenarioCatalog,
    ScenarioFile,
    ScenarioMod,
)

# Shared collision hotspots for asset mods (empirical collision paths)
COLLISION_HOTSPOTS: list[str] = [
    "archive/pc/mod/base_world_textures.archive",
    "archive/pc/mod/cyber_hud_overhaul.archive",
    "archive/pc/mod/weather_lighting_effects.archive",
    "archive/pc/mod/character_skin_normals.archive",
    "archive/pc/mod/vehicle_handling_physics.archive",
    "archive/pc/mod/radio_extended_soundtrack.archive",
    "archive/pc/mod/ui_fonts_and_icons.archive",
    "archive/pc/mod/neon_city_reflections.archive",
    "archive/pc/mod/hair_mesh_collection.archive",
    "archive/pc/mod/eye_textures_hd.archive",
    "r6/tweaks/shared_vehicle_physics.yaml",
    "r6/tweaks/weather_params.yaml",
    "r6/scripts/core_hud_widgets.reds",
    "bin/x64/plugins/cyber_engine_tweaks/mods/shared_ui/theme.json",
    "bin/x64/plugins/cyber_engine_tweaks/mods/shared_ui/bindings.lua",
]

FRAMEWORK_TEMPLATES: list[dict[str, Any]] = [
    {
        "name": "Z01 · RED4ext Core Framework",
        "author": "RED4ext Team",
        "files": [
            ("red4ext/plugins/red4ext.dll", "<bytes:2048>"),
            ("red4ext/version.json", "<bytes:512>"),
        ],
        "size_bytes": 15 * 1024 * 1024,
    },
    {
        "name": "Z02 · Cyber Engine Tweaks",
        "author": "yamashi & CET Team",
        "files": [
            ("bin/x64/plugins/cyber_engine_tweaks/cyber_engine_tweaks.asi", "<bytes:4096>"),
            ("bin/x64/plugins/cyber_engine_tweaks/LICENSE.txt", "<bytes:256>"),
        ],
        "size_bytes": 25 * 1024 * 1024,
    },
    {
        "name": "Z03 · ArchiveXL Resource Extension",
        "author": "psiberx",
        "files": [
            ("red4ext/plugins/ArchiveXL/ArchiveXL.dll", "<bytes:2048>"),
            ("red4ext/plugins/ArchiveXL/ArchiveXL.ini", "<bytes:256>"),
        ],
        "depends_on": [800001],
        "size_bytes": 8 * 1024 * 1024,
    },
    {
        "name": "Z04 · TweakXL Database Extension",
        "author": "psiberx",
        "files": [
            ("red4ext/plugins/TweakXL/TweakXL.dll", "<bytes:2048>"),
            ("red4ext/plugins/TweakXL/TweakXL.ini", "<bytes:256>"),
        ],
        "depends_on": [800001],
        "size_bytes": 6 * 1024 * 1024,
    },
    {
        "name": "Z05 · Codeware System Primitives",
        "author": "psiberx",
        "files": [
            ("red4ext/plugins/Codeware/Codeware.dll", "<bytes:2048>"),
        ],
        "depends_on": [800001],
        "size_bytes": 10 * 1024 * 1024,
    },
    {
        "name": "Z06 · Equipment-EX",
        "author": "psiberx",
        "files": [
            ("red4ext/plugins/EquipmentEX/EquipmentEX.dll", "<bytes:2048>"),
        ],
        "depends_on": [800001, 800003, 800004, 800005],
        "size_bytes": 12 * 1024 * 1024,
    },
    {
        "name": "Z07 · Appearance Menu Mod",
        "author": "MaximiliumM",
        "files": [
            ("bin/x64/plugins/cyber_engine_tweaks/mods/AMM/init.lua", "<bytes:4096>"),
            ("bin/x64/plugins/cyber_engine_tweaks/mods/AMM/AMM.lua", "<bytes:8192>"),
        ],
        "depends_on": [800002],
        "size_bytes": 35 * 1024 * 1024,
    },
    {
        "name": "Z08 · Virtual Atelier",
        "author": "Pacings",
        "files": [
            ("r6/scripts/virtual_atelier/atelier.reds", "<bytes:4096>"),
        ],
        "depends_on": [800001, 800003],
        "size_bytes": 2 * 1024 * 1024,
    },
    {
        "name": "Z09 · Native Settings UI",
        "author": "jackhumbert",
        "files": [
            ("bin/x64/plugins/cyber_engine_tweaks/mods/nativeSettings/init.lua", "<bytes:2048>"),
        ],
        "depends_on": [800002],
        "size_bytes": 4 * 1024 * 1024,
    },
    {
        "name": "Z10 · Input Loader",
        "author": "jackhumbert",
        "files": [
            ("red4ext/plugins/input_loader/input_loader.dll", "<bytes:1024>"),
        ],
        "depends_on": [800001],
        "size_bytes": 3 * 1024 * 1024,
    },
]

# Preferential attachment weights matching empirical in-degree ranking across framework hubs
# Calibrated against real-world metrics: ArchiveXL (61%), TweakXL (52%), RED4ext (38%),
# Equipment-EX (28%), CET (27%), Codeware (27%)
HUB_WEIGHTS: list[int] = [38, 27, 61, 52, 27, 28, 15, 12, 7, 5]


def sample_file_count(rng: random.Random) -> int:
    """Sample files per mod from empirical piecewise quantiles (inflated for HD packs)."""
    u = rng.random()
    if u < 0.12:
        return 1
    if u < 0.23:
        return 2
    if u < 0.49:
        return 3
    if u < 0.80:
        return rng.randint(4, 5)
    if u < 0.88:
        return rng.randint(6, 10)
    if u < 0.92:
        return rng.randint(11, 20)
    if u < 0.97:
        return rng.randint(21, 50)
    if u < 0.994:
        return rng.randint(51, 132)
    # Inflated HD texture pack tail (0.6% chance of heavy asset distributions up to 1,200 files)
    return rng.randint(133, 1200)


def sample_dep_count(rng: random.Random) -> int:
    """Sample dependency out-degree per mod from empirical piecewise quantiles."""
    u = rng.random()
    if u < 0.25:
        return 0
    if u < 0.50:
        return rng.randint(1, 3)
    if u < 0.75:
        return rng.randint(3, 5)
    if u < 0.90:
        return rng.randint(5, 8)
    if u < 0.99:
        return rng.randint(9, 13)
    return rng.randint(14, 20)


ASSET_PREFIXES = [
    "HD",
    "Ultimate",
    "Photorealistic",
    "Enhanced",
    "4K",
    "Immersive",
    "Custom",
    "Advanced",
]
ASSET_TYPES = [
    "Textures",
    "Meshes",
    "Lighting",
    "Atmosphere",
    "Audio",
    "Vehicles",
    "Cyberware",
    "Clothing",
]
SCRIPT_PREFIXES = [
    "Dynamic",
    "Auto",
    "Simple",
    "Smart",
    "Combat",
    "Economy",
    "Stealth",
    "Fast",
    "Clean",
]
SCRIPT_TYPES = [
    "Tweaks",
    "Rebalance",
    "Fixes",
    "Integration",
    "Overrides",
    "Scripts",
    "Presets",
]


def generate_stress_catalog(
    count: int = 2500,
    game_domain: str | None = None,
    seed: int = 42,
) -> ScenarioCatalog:
    """Generate a high-scale synthetic ScenarioCatalog representing a large collection.

    Empirically calibrated topology matching real-world mod libraries:
    - Framework hubs: Clustered root nodes with high in-degree and preferential attachment.
    - Category splits: 35% Equipment/Vehicles, 40% Scripts/Tweaks, 15% Overhauls, 10% FOMODs.
    - File counts: Sampled from piecewise empirical quantiles (~8-15 files/mod, heavy right tail).
    - Dependencies: Sampled from piecewise empirical quantiles (~3.5 deps/mod) with scale-free
      hub clustering.
    - Collisions: Overhauls target empirical collision hotspots (~15-25 collisions across lists).

    Logical file sizes are specified via `<sparse_bytes:N>` so that total logical size sums to
    50-100 GB while physical disk consumption in mock archives is < 100 MB.
    """
    rng = random.Random(seed)
    mods: list[ScenarioMod] = []

    framework_count = min(count, len(FRAMEWORK_TEMPLATES))
    remaining = count - framework_count

    asset_count = int(remaining * 0.35)
    script_count = int(remaining * 0.40)
    overhaul_count = int(remaining * 0.15)
    fomod_count = remaining - asset_count - script_count - overhaul_count

    base_mod_id = 800000
    base_file_id = 8000000
    mod_index = 0

    # 1. Generate Core Framework Hubs
    framework_ids: list[int] = []
    for i in range(framework_count):
        mod_index += 1
        m_id = base_mod_id + mod_index
        framework_ids.append(m_id)
        f_id = base_file_id + mod_index

        tmpl = FRAMEWORK_TEMPLATES[i]
        name = tmpl["name"]
        author = tmpl["author"]
        layout_entries = tmpl["files"]
        size_bytes = tmpl["size_bytes"]
        depends = tmpl.get("depends_on", [])

        layout = {path: spec for path, spec in layout_entries}
        requirements = [
            ModRequirement(
                mod_id=dep_id,
                mod_name=f"Dependency {dep_id}",
                notes="Core prerequisite",
                is_optional=False,
            )
            for dep_id in depends
            if dep_id != m_id and dep_id in framework_ids
        ]

        file_obj = ScenarioFile(
            file_id=f_id,
            version="1.0.0",
            file_name=f"framework_{m_id}_v1.0.0.zip",
            category="MAIN",
            is_primary=True,
            size_in_bytes=size_bytes,
            description="Core system framework prerequisite.",
            layout=layout,
        )

        rev = ModRevision(
            version="1.0.0",
            summary=f"Core framework module {name}",
            description=f"Prerequisite framework component.\nMod ID: {m_id}",
            files=[file_obj],
            requirements=requirements,
            author=author,
        )

        mod = ScenarioMod(
            mod_id=m_id,
            name=name,
            author=author,
            install=[f_id],
            revisions={"installed": rev},
        )
        mods.append(mod)

    # Helper for sampling dependencies with preferential attachment
    def sample_requirements(current_mod_id: int) -> list[ModRequirement]:
        n_deps = sample_dep_count(rng)
        if n_deps == 0:
            return []
        chosen_ids: set[int] = set()
        for _ in range(n_deps):
            if framework_ids and rng.random() < 0.85:
                picked_idx = rng.choices(
                    range(len(framework_ids)),
                    weights=HUB_WEIGHTS[: len(framework_ids)],
                    k=1,
                )[0]
                dep_id = framework_ids[picked_idx]
            elif len(mods) > len(framework_ids):
                earlier_mod = rng.choice(mods[len(framework_ids) :])
                dep_id = earlier_mod.mod_id
            elif framework_ids:
                dep_id = rng.choice(framework_ids)
            else:
                continue

            if dep_id != current_mod_id:
                chosen_ids.add(dep_id)

        return [
            ModRequirement(
                mod_id=did,
                mod_name=f"Dependency {did}",
                notes="Prerequisite",
                is_optional=False,
            )
            for did in sorted(chosen_ids)
        ]

    # 2. Equipment, Outfits & Vehicles (35%)
    for i in range(asset_count):
        mod_index += 1
        m_id = base_mod_id + mod_index
        f_id = base_file_id + mod_index
        n_files = sample_file_count(rng)

        name = f"V{i + 1:04d} · Custom Equipment & Vehicle #{i + 1}"
        author = f"Creator_{rng.randint(1, 60)}"
        size_bytes = rng.randint(8, 45) * 1024 * 1024

        layout: dict[str, str] = {
            f"archive/pc/mod/equipment_{m_id}.archive": f"<sparse_bytes:{size_bytes}>",
            f"archive/pc/mod/equipment_{m_id}.xl": "yaml: true\n",
            f"r6/tweaks/equipment_{m_id}.yaml": "Items:\n",
        }
        for k in range(3, n_files):
            layout[f"archive/pc/mod/subpart_{m_id}_{k}.archive"] = "<bytes:2048>"

        file_obj = ScenarioFile(
            file_id=f_id,
            version="1.0.0",
            file_name=f"equipment_{m_id}_v1.0.0.zip",
            category="MAIN",
            is_primary=True,
            size_in_bytes=size_bytes,
            description="High quality equipment and vehicle mod.",
            layout=layout,
        )

        rev = ModRevision(
            version="1.0.0",
            summary=f"Equipment package {name}",
            description=f"Standalone vehicle and outfit package.\nMod ID: {m_id}",
            files=[file_obj],
            requirements=sample_requirements(m_id),
            author=author,
        )
        mods.append(
            ScenarioMod(
                mod_id=m_id,
                name=name,
                author=author,
                install=[f_id],
                revisions={"installed": rev},
            )
        )

    # 3. Scripts & Tweaks (40%)
    for i in range(script_count):
        mod_index += 1
        m_id = base_mod_id + mod_index
        f_id = base_file_id + mod_index
        n_files = sample_file_count(rng)

        name = f"S{i + 1:04d} · Gameplay Script & Tweaks #{i + 1}"
        author = f"Scripter_{rng.randint(1, 80)}"
        size_bytes = rng.randint(20, 500) * 1024

        layout: dict[str, str] = {
            f"r6/scripts/script_{m_id}/main.reds": "// redscript\n",
            f"r6/tweaks/tweak_{m_id}.yaml": "tweaks:\n",
        }
        for k in range(2, n_files):
            if k % 2 == 0:
                layout[f"r6/scripts/script_{m_id}/part_{k}.reds"] = "// reds component\n"
            else:
                layout[f"bin/x64/plugins/cyber_engine_tweaks/mods/mod_{m_id}/sub_{k}.lua"] = (
                    "-- lua\n"
                )

        file_obj = ScenarioFile(
            file_id=f_id,
            version="1.0.0",
            file_name=f"script_{m_id}_v1.0.0.zip",
            category="MAIN",
            is_primary=True,
            size_in_bytes=size_bytes,
            description="Core gameplay and engine adjustments.",
            layout=layout,
        )

        rev = ModRevision(
            version="1.0.0",
            summary=f"Script enhancement {name}",
            description=f"Dynamic gameplay tweaks and hooks.\nMod ID: {m_id}",
            files=[file_obj],
            requirements=sample_requirements(m_id),
            author=author,
        )
        mods.append(
            ScenarioMod(
                mod_id=m_id,
                name=name,
                author=author,
                install=[f_id],
                revisions={"installed": rev},
            )
        )

    # 4. Heavy Overhauls & Texture Packs (15%, collision targets)
    for i in range(overhaul_count):
        mod_index += 1
        m_id = base_mod_id + mod_index
        f_id = base_file_id + mod_index
        n_files = sample_file_count(rng)

        name = f"O{i + 1:04d} · HD Graphics & World Overhaul #{i + 1}"
        author = f"Artist_{rng.randint(1, 40)}"
        # HD texture pack sizing calibrated to dataset (p95: 174MB, p99: 382MB, max: 1GB)
        if rng.random() < 0.05:
            size_bytes = rng.randint(450, 950) * 1024 * 1024
        else:
            size_bytes = rng.randint(50, 180) * 1024 * 1024

        layout: dict[str, str] = {}
        # Inflated collision rate for asset overhauls to stress load order conflicts (~8-10%)
        if rng.random() < 0.50:
            hotspot = rng.choice(COLLISION_HOTSPOTS)
            layout[hotspot] = f"<sparse_bytes:{size_bytes}>"

        layout[f"archive/pc/mod/overhaul_{m_id}.archive"] = f"<sparse_bytes:{size_bytes}>"
        for k in range(len(layout), n_files):
            layout[f"archive/pc/mod/tex_{m_id}_{k}.archive"] = "<bytes:4096>"

        file_obj = ScenarioFile(
            file_id=f_id,
            version="1.0.0",
            file_name=f"overhaul_{m_id}_v1.0.0.zip",
            category="MAIN",
            is_primary=True,
            size_in_bytes=size_bytes,
            description="High definition texture and model replacer.",
            layout=layout,
        )

        rev = ModRevision(
            version="1.0.0",
            summary=f"Graphics overhaul {name}",
            description=f"Texture pack replacer.\nMod ID: {m_id}",
            files=[file_obj],
            requirements=sample_requirements(m_id),
            author=author,
        )
        mods.append(
            ScenarioMod(
                mod_id=m_id,
                name=name,
                author=author,
                install=[f_id],
                revisions={"installed": rev},
            )
        )

    # 5. Multi-Option FOMODs (10%)
    for i in range(fomod_count):
        mod_index += 1
        m_id = base_mod_id + mod_index
        f_id = base_file_id + mod_index
        n_files = sample_file_count(rng)

        name = f"F{i + 1:04d} · Modular Configurable Overhaul #{i + 1}"
        author = f"Modder_{rng.randint(1, 30)}"
        size_bytes = rng.randint(15, 45) * 1024 * 1024

        escaped_name = escape(name)
        fomod_xml = (
            "<config>"
            f"<moduleName>{escaped_name}</moduleName>"
            "<installSteps>"
            '<installStep name="Resolution">'
            "<optionalFileGroups>"
            '<group name="Textures" type="SelectExactlyOne">'
            "<plugins>"
            '<plugin name="2K Textures">'
            "<files>"
            f'<file source="2k/mod_{m_id}_2k.archive" '
            f'destination="archive/pc/mod/mod_{m_id}.archive" />'
            "</files>"
            "</plugin>"
            '<plugin name="4K Textures">'
            "<files>"
            f'<file source="4k/mod_{m_id}_4k.archive" '
            f'destination="archive/pc/mod/mod_{m_id}.archive" />'
            "</files>"
            "</plugin>"
            "</plugins>"
            "</group>"
            "</optionalFileGroups>"
            "</installStep>"
            "</installSteps>"
            "</config>"
        )

        layout: dict[str, str] = {
            "fomod/ModuleConfig.xml": fomod_xml,
            f"2k/mod_{m_id}_2k.archive": f"<sparse_bytes:{size_bytes}>",
            f"4k/mod_{m_id}_4k.archive": f"<sparse_bytes:{size_bytes * 2}>",
        }
        for k in range(3, n_files):
            layout[f"options/opt_{m_id}_{k}.archive"] = "<bytes:2048>"

        file_obj = ScenarioFile(
            file_id=f_id,
            version="1.0.0",
            file_name=f"fomod_{m_id}_v1.0.0.zip",
            category="MAIN",
            is_primary=True,
            size_in_bytes=size_bytes,
            description="Configurable package with resolution options.",
            layout=layout,
        )

        rev = ModRevision(
            version="1.0.0",
            summary=f"Modular overhaul {name}",
            description=f"Modular configurable installer.\nMod ID: {m_id}",
            files=[file_obj],
            requirements=sample_requirements(m_id),
            author=author,
        )
        mods.append(
            ScenarioMod(
                mod_id=m_id,
                name=name,
                author=author,
                install=[f_id],
                revisions={"installed": rev},
            )
        )

    return ScenarioCatalog(
        scenario="stress",
        game_domain=game_domain or "",
        mods=mods,
        hooks=[],
    )


def get_stress_summary(catalog: ScenarioCatalog) -> dict[str, Any]:
    """Calculate key topology metrics for a generated stress catalog."""
    total_mods = len(catalog.mods)
    total_internal_files = 0
    total_archives = 0
    total_logical_bytes = 0
    total_edges = 0
    collision_counts: dict[str, int] = {}

    for mod in catalog.mods:
        rev = mod.get_revision("installed")
        total_edges += len(rev.requirements)
        for f in rev.files:
            total_archives += 1
            total_internal_files += len(f.layout)
            total_logical_bytes += f.size_in_bytes
            for path in f.layout.keys():
                if path in COLLISION_HOTSPOTS:
                    collision_counts[path] = collision_counts.get(path, 0) + 1

    return {
        "mod_count": total_mods,
        "archive_count": total_archives,
        "file_count": total_internal_files,
        "total_logical_bytes": total_logical_bytes,
        "total_logical_gb": round(total_logical_bytes / (1024**3), 2),
        "dependency_edge_count": total_edges,
        "collision_hotspots": collision_counts,
    }


# Realistic templates for activity feed stress generation
ACTIVITY_BBCODE_TEMPLATES: list[str] = [
    (
        "[b]Update v{version} Highlights:[/b]\n"
        "[list]\n"
        "[*]Fixed memory leak in asset streaming buffer.\n"
        "[*]Added [url=https://www.nexusmods.com]compatibility patch[/url] for framework v2.1.\n"
        "[*]Refactored script bindings to improve 60 FPS frame pacing.\n"
        "[/list]\n"
        "[quote=Author]Please back up your existing save files before updating.[/quote]"
    ),
    (
        "[b]Revision {version} Changelog:[/b]\n"
        "[list]\n"
        "[*]Optimized texture LOD transitions across world zones.\n"
        "[*]Resolved mesh clipping with secondary equipment slots.\n"
        "[/list]\n"
        "[code]// Patch applied cleanly to engine hooks\ninit_subsystem();[/code]"
    ),
    (
        "[b]Hotfix v{version}:[/b]\n"
        "Addresses regression with item icons. "
        "Check the [url=https://nexusmods.com]forum[/url] for known conflicts.\n"
        "[list][*]Updated localization catalog[*]Optimized Cairo rendering path[/list]"
    ),
]

ACTIVITY_MARKDOWN_TEMPLATES: list[str] = [
    (
        "### Version {version} Release Notes\n"
        "- **Fixed**: Micro-stutter during rapid weapon switching.\n"
        "- **Improved**: High-DPI icon textures and HUD readability.\n"
        "- **Added**: Experimental support for ultrawide 32:9 resolutions.\n\n"
        "> *Note*: Requires base runtime version 1.4 or higher."
    ),
    (
        "## Important Installation Steps for {version}\n"
        "1. Extract contents directly to game folder.\n"
        "2. Ensure `dunamodmanager` deploy order is set to **HEAD**.\n"
        "3. Review known conflicts on [Nexus Mods](https://www.nexusmods.com)."
    ),
    (
        "#### Patch v{version}\n"
        "- Resolved crash on loadout import\n"
        "- Cleaned orphaned cache entries\n"
        "- *Recommended*: Verify deploy recipes after install."
    ),
]

ACTIVITY_HTML_TEMPLATES: list[str] = [
    (
        "<b>Changelog for {version}:</b><br/>"
        "<ul>"
        "<li>Rebuilt shader cache for enhanced ray tracing stability.</li>"
        "<li>Fixed normal map seam artifacts under sunlight.</li>"
        "<li>Added <i>French & German</i> localized dialogue files.</li>"
        "</ul>"
        "<p>Please report any bugs on the mod page discussion tab.</p>"
    ),
    (
        "<b>Hotfix {version} Details:</b><br/>"
        "Resolved an issue where physics collision was improperly calculated.<br/>"
        "<i>Compatibility tested with all major core overhaul packs.</i>"
    ),
]

ACTIVITY_PLAIN_TEMPLATES: list[str] = [
    "General bug fixes, stability improvements, and updated asset bounds for version {version}.",
    "Minor maintenance release with corrected file timestamps and manifest checksums.",
    "",
]

ACTIVITY_CATEGORY_DISTRIBUTION: list[tuple[str, int, float]] = [
    ("UPDATE", 2, 0.40),
    ("OPTIONAL", 3, 0.20),
    ("MAIN", 1, 0.15),
    ("MISCELLANEOUS", 4, 0.10),
    ("NEW_MAIN_BRANCH", 5, 0.05),
    ("FILE_ARCHIVED", 6, 0.04),
    ("FILE_DEMOTED", 7, 0.03),
    ("MOD_DELETED", 8, 0.03),
]


def generate_realistic_activity_events(
    count: int = 100,
    game_domain: str | None = None,
    catalog: ScenarioCatalog | None = None,
    seed: int = 42,
) -> list[dict[str, Any]]:
    """Generate realistic upstream mod file activity notifications for stress testing.

    Includes rich text descriptions across BBCode, Markdown, and HTML, diverse
    activity categories (UPDATE, OPTIONAL, MAIN, ARCHIVED, etc.), realistic file sizes,
    and descending chronological timestamps over the past 30 days.
    """
    rng = random.Random(seed)
    events: list[dict[str, Any]] = []

    target_domain = game_domain or (catalog.game_domain if catalog else "")

    cats = [c[0] for c in ACTIVITY_CATEGORY_DISTRIBUTION]
    cat_ids = {c[0]: c[1] for c in ACTIVITY_CATEGORY_DISTRIBUTION}
    weights = [c[2] for c in ACTIVITY_CATEGORY_DISTRIBUTION]

    now = int(time.time())
    mod_list = catalog.mods if catalog and catalog.mods else []

    preview_parents: dict[str, str] = {}
    for i in range(count):
        cat_name = rng.choices(cats, weights=weights, k=1)[0]
        cat_id = cat_ids[cat_name]

        major = rng.randint(1, 3)
        minor = rng.randint(0, 8)
        patch = rng.randint(0, 12)
        version = f"{major}.{minor}.{patch}"

        if mod_list:
            sampled_mod = mod_list[i % len(mod_list)]
            mod_id = str(sampled_mod.mod_id)
            mod_title = sampled_mod.name
        else:
            mod_num = 800000 + (i % 50)
            mod_id = str(mod_num)
            mod_title = f"Mod Overhaul #{mod_num}"

        file_id_num = 9000000 + i
        if cat_name == "FILE_ARCHIVED":
            file_id = f"archived_{file_id_num}"
        elif cat_name == "FILE_DEMOTED":
            file_id = f"demoted_{file_id_num}"
        elif cat_name == "MOD_DELETED":
            file_id = f"deleted_{file_id_num}"
        else:
            file_id = str(file_id_num)

        clean_tag = (
            "".join(c for c in mod_title if c.isalnum() or c in ("_", "-")).strip()
            or f"mod_{mod_id}"
        )
        file_name = f"{clean_tag}_{cat_name.lower()}_{i}_v{version}.zip"

        fmt_roll = rng.random()
        if fmt_roll < 0.35:
            template = rng.choice(ACTIVITY_BBCODE_TEMPLATES)
            desc = template.format(version=version)
        elif fmt_roll < 0.70:
            template = rng.choice(ACTIVITY_MARKDOWN_TEMPLATES)
            desc = template.format(version=version)
        elif fmt_roll < 0.90:
            template = rng.choice(ACTIVITY_HTML_TEMPLATES)
            desc = template.format(version=version)
        else:
            template = rng.choice(ACTIVITY_PLAIN_TEMPLATES)
            desc = template.format(version=version) if template else ""

        size_bytes = rng.randint(100 * 1024, 250 * 1024 * 1024)
        day_offset = (i * 30 * 86400) // max(count, 1)
        uploaded_ts = now - day_offset - rng.randint(0, 3600)

        events.append(
            {
                "file_id": file_id,
                "mod_uid": preview_parents.setdefault(
                    mod_id, str(uuid.UUID(int=rng.getrandbits(128)))
                ),
                "activity_uid": str(uuid.UUID(int=rng.getrandbits(128))),
                "source": "nexus",
                "provider_mod_id": mod_id,
                "game_id": target_domain,
                "mod_title": mod_title,
                "file_name": file_name,
                "version": version,
                "category_name": cat_name,
                "category_id": cat_id,
                "file_size": size_bytes,
                "description": desc,
                "uploaded_timestamp": uploaded_ts,
                "is_dismissed": 0,
            }
        )

    return events


def seed_realistic_activity_events(
    db_mgr: DatabaseManager,
    count: int = 100,
    game_domain: str | None = None,
    catalog: ScenarioCatalog | None = None,
    seed: int = 42,
) -> list[dict[str, Any]]:
    """Seed realistic mod activity records into the database.

    Generates rich activity feed entries including BBCode, Markdown, and HTML descriptions,
    diverse categories (UPDATE, OPTIONAL, MAIN, ARCHIVED, etc.), and records them in
    mod_activity_feed.
    """
    events = generate_realistic_activity_events(
        count=count,
        game_domain=game_domain,
        catalog=catalog,
        seed=seed,
    )
    for event in events:
        event["mod_uid"] = scenario_mod_uid(db_mgr, event["game_id"], event["provider_mod_id"])
    db_mgr.record_activities(events)
    if not events:
        return events
    with db_mgr.get_connection() as conn:
        persisted = {
            (row["mod_uid"], row["file_id"]): row["activity_uid"]
            for row in conn.execute(
                "SELECT activity_uid, mod_uid, file_id FROM mod_activity_feed WHERE game_id = ?",
                (events[0]["game_id"],),
            )
        }
    for event in events:
        event["activity_uid"] = persisted[(event["mod_uid"], event["file_id"])]
    return events
