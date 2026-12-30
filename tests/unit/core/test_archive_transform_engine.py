"""Unit tests for ArchiveTransformEngine declarative archive restructuring."""

from __future__ import annotations

from pathlib import Path

from dunamodmanager.core.models.recipe import RecipeType
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import (
    ArchiveTransformCondition,
    ArchiveTransformMapping,
    ArchiveTransformRule,
    DeploymentRule,
    ProxyOverrideRule,
)
from dunamodmanager.core.services.archive_transform_service import (
    ArchiveTransformEngine,
    sanitize_path_token,
)


def _create_mock_plugin(
    domain: str = "test_game",
    deployment_rules: list[DeploymentRule] | None = None,
    archive_transforms: list[ArchiveTransformRule] | None = None,
    proxy_overrides: list[ProxyOverrideRule] | None = None,
    exe_names: list[str] | None = None,
) -> BaseGamePlugin:
    dep_rules = deployment_rules or [
        DeploymentRule(pattern=f"{domain}/Content/Paks/**", strategy="symlink"),
        DeploymentRule(pattern="Data/**", strategy="symlink"),
        DeploymentRule(pattern="BepInEx/**", strategy="symlink"),
        DeploymentRule(pattern="**", strategy="ignore"),
    ]
    return BaseGamePlugin(
        game_id=domain,
        domain_name=domain,
        display_name="Test Game",
        deployment_rules=dep_rules,
        archive_transforms=archive_transforms or [],
        proxy_overrides=proxy_overrides or [],
        exe_names=exe_names or ["game.exe"],
    )


def test_sanitize_path_token() -> None:
    """Verify dynamic token sanitization prevents traversal, illegals, and empty paths."""
    assert sanitize_path_token("My Mod: Advanced Edition") == "My Mod Advanced Edition"
    assert sanitize_path_token("../../evil/path") == "evil_path"
    assert sanitize_path_token('Mod<>:"|?*Chars') == "ModChars"
    assert sanitize_path_token("   ...   ", fallback="fallback_mod") == "fallback_mod"
    assert sanitize_path_token("", fallback="default_id") == "default_id"


def test_evaluates_unreal_bare_paks(tmp_path: Path) -> None:
    """Verify bare root .pak, .utoc, .ucas, and .sig files route to ~mods."""
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    (staging_dir / "mod.pak").write_bytes(b"pak data")
    (staging_dir / "mod.utoc").write_bytes(b"utoc data")
    (staging_dir / "mod.ucas").write_bytes(b"ucas data")
    (staging_dir / "mod.sig").write_bytes(b"sig data")

    ue_rule = ArchiveTransformRule(
        id="ue_pak_routing",
        name="Unreal Pak Routing",
        when=ArchiveTransformCondition(
            has_any=["**/*.pak", "**/*.utoc", "**/*.ucas"],
            missing_all=["test_game/Content/Paks/**"],
        ),
        route=[
            ArchiveTransformMapping(match="*.pak", to="test_game/Content/Paks/~mods"),
            ArchiveTransformMapping(match="*.utoc", to="test_game/Content/Paks/~mods"),
            ArchiveTransformMapping(match="*.ucas", to="test_game/Content/Paks/~mods"),
            ArchiveTransformMapping(match="*.sig", to="test_game/Content/Paks/~mods"),
        ],
    )
    plugin = _create_mock_plugin(archive_transforms=[ue_rule])
    engine = ArchiveTransformEngine()

    recipe = engine.evaluate_transforms(
        staging_dir=staging_dir,
        plugin=plugin,
        mod_uid="8d5699c8-8534-5c29-9f9f-17eb2662aae8",
        mod_title="Awesome Mod",
    )

    assert recipe is not None
    assert recipe.recipe_type == RecipeType.FOLDER_MAP
    assert recipe.auto_transform_id == "ue_pak_routing"
    assert recipe.root_subfolder is None
    assert recipe.folder_mappings == {
        "mod.pak": "test_game/Content/Paks/~mods",
        "mod.utoc": "test_game/Content/Paks/~mods",
        "mod.ucas": "test_game/Content/Paks/~mods",
        "mod.sig": "test_game/Content/Paks/~mods",
    }


def test_evaluates_unreal_partial_hierarchy(tmp_path: Path) -> None:
    """Verify partial ~mods/ folder replaces directory prefix into canonical path."""
    staging_dir = tmp_path / "staging"
    partial_dir = staging_dir / "~mods"
    partial_dir.mkdir(parents=True)
    (partial_dir / "mod.pak").write_bytes(b"pak data")

    ue_rule = ArchiveTransformRule(
        id="ue_pak_routing",
        name="Unreal Pak Routing",
        when=ArchiveTransformCondition(
            has_any=["**/*.pak"],
            missing_all=["test_game/Content/Paks/**"],
        ),
        route=[
            ArchiveTransformMapping(match="~mods/**", to="test_game/Content/Paks/~mods"),
            ArchiveTransformMapping(match="*.pak", to="test_game/Content/Paks/~mods"),
        ],
    )
    plugin = _create_mock_plugin(archive_transforms=[ue_rule])
    engine = ArchiveTransformEngine()

    recipe = engine.evaluate_transforms(
        staging_dir=staging_dir,
        plugin=plugin,
        mod_uid="9843189b-edb8-51dc-be40-602089fb1754",
        mod_title="Partial Mod",
    )

    assert recipe is not None
    assert recipe.recipe_type == RecipeType.FOLDER_MAP
    assert recipe.folder_mappings == {"~mods": "test_game/Content/Paks/~mods"}


def test_evaluates_unreal_wrapped_bare_pak(tmp_path: Path) -> None:
    """Verify single wrapper enclosing a bare pak creates HYBRID recipe with root_subfolder."""
    staging_dir = tmp_path / "staging"
    wrapper_dir = staging_dir / "Author-Mod-1.0"
    wrapper_dir.mkdir(parents=True)
    (wrapper_dir / "mod.pak").write_bytes(b"pak data")
    (staging_dir / "README.txt").write_text("readme")

    ue_rule = ArchiveTransformRule(
        id="ue_pak_routing",
        name="Unreal Pak Routing",
        unwrap_single_folder=True,
        when=ArchiveTransformCondition(
            has_any=["**/*.pak"],
            missing_all=["test_game/Content/Paks/**"],
        ),
        route=[
            ArchiveTransformMapping(match="*.pak", to="test_game/Content/Paks/~mods"),
        ],
    )
    plugin = _create_mock_plugin(archive_transforms=[ue_rule])
    engine = ArchiveTransformEngine()

    recipe = engine.evaluate_transforms(
        staging_dir=staging_dir,
        plugin=plugin,
        mod_uid="71a5c5c7-bd45-5775-ad0c-3240ab3a5204",
        mod_title="Wrapped Pak",
    )

    assert recipe is not None
    assert recipe.recipe_type == RecipeType.HYBRID
    assert recipe.root_subfolder == "Author-Mod-1.0"
    assert recipe.auto_transform_id == "ue_pak_routing"
    assert recipe.folder_mappings == {"mod.pak": "test_game/Content/Paks/~mods"}


def test_double_nesting_prevention_canonical_root(tmp_path: Path) -> None:
    """Verify archive with already canonical game paths triggers missing_all and returns None."""
    staging_dir = tmp_path / "staging"
    canonical_dir = staging_dir / "test_game" / "Content" / "Paks" / "~mods"
    canonical_dir.mkdir(parents=True)
    (canonical_dir / "mod.pak").write_bytes(b"pak")

    ue_rule = ArchiveTransformRule(
        id="ue_pak_routing",
        name="Unreal Pak Routing",
        when=ArchiveTransformCondition(
            has_any=["**/*.pak"],
            missing_all=["test_game/Content/Paks/**"],
        ),
        route=[
            ArchiveTransformMapping(match="*.pak", to="test_game/Content/Paks/~mods"),
        ],
    )
    plugin = _create_mock_plugin(archive_transforms=[ue_rule])
    engine = ArchiveTransformEngine()

    recipe = engine.evaluate_transforms(
        staging_dir=staging_dir,
        plugin=plugin,
        mod_uid="4e393b32-8d39-59d9-af99-1afd8007d080",
        mod_title="Canonical Pak",
    )
    assert recipe is None


def test_double_nesting_prevention_wrapped_canonical_root(tmp_path: Path) -> None:
    """Verify wrapper around canonical path produces FILE_FILTER, never double-nesting."""
    staging_dir = tmp_path / "staging"
    canonical_dir = staging_dir / "Mod_v1.0" / "test_game" / "Content" / "Paks" / "~mods"
    canonical_dir.mkdir(parents=True)
    (canonical_dir / "mod.pak").write_bytes(b"pak")

    ue_rule = ArchiveTransformRule(
        id="ue_pak_routing",
        name="Unreal Pak Routing",
        unwrap_single_folder=True,
        when=ArchiveTransformCondition(
            has_any=["**/*.pak"],
            missing_all=["test_game/Content/Paks/**"],
        ),
        route=[
            ArchiveTransformMapping(match="*.pak", to="test_game/Content/Paks/~mods"),
        ],
    )
    plugin = _create_mock_plugin(archive_transforms=[ue_rule])
    engine = ArchiveTransformEngine()

    recipe = engine.evaluate_transforms(
        staging_dir=staging_dir,
        plugin=plugin,
        mod_uid="2c5c693b-4f34-5055-8fc2-821d3e072cb0",
        mod_title="Wrapped Canonical",
    )

    assert recipe is not None
    assert recipe.recipe_type == RecipeType.FILE_FILTER
    assert recipe.root_subfolder == "Mod_v1.0"
    assert recipe.auto_transform_id == "unwrap_single_folder"
    assert recipe.folder_mappings == {}


def test_bepinex_flat_plugin_with_companion_assets(tmp_path: Path) -> None:
    """Verify bare DLL and companions route to BepInEx/plugins/{mod_title} sans metadata."""
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    (staging_dir / "AwesomeMod.dll").write_bytes(b"dll payload")
    (staging_dir / "assets.bundle").write_bytes(b"bundle payload")
    (staging_dir / "config.json").write_text("{}")
    (staging_dir / "manifest.json").write_text('{"name": "test"}')
    (staging_dir / "icon.png").write_bytes(b"png")
    (staging_dir / "README.md").write_text("# Readme")

    bep_rule = ArchiveTransformRule(
        id="bepinex_flat_plugin_routing",
        name="BepInEx Flat Plugin Routing",
        when=ArchiveTransformCondition(
            has_any=["*.dll"],
            missing_all=["BepInEx/**", "plugins/**", "*.exe", "winhttp.dll"],
        ),
        route=[
            ArchiveTransformMapping(
                match="*",
                to="BepInEx/plugins/{mod_title}",
                exclude=["manifest.json", "icon.png", "*.txt", "*.md", "*.pdf", "*.url"],
            )
        ],
    )
    plugin = _create_mock_plugin(archive_transforms=[bep_rule])
    engine = ArchiveTransformEngine()

    recipe = engine.evaluate_transforms(
        staging_dir=staging_dir,
        plugin=plugin,
        mod_uid="15d1ed71-0276-5632-8a50-73447bf8d6fb",
        mod_title="Awesome Plugin",
    )

    assert recipe is not None
    assert recipe.folder_mappings == {
        "AwesomeMod.dll": "BepInEx/plugins/Awesome Plugin",
        "assets.bundle": "BepInEx/plugins/Awesome Plugin",
        "config.json": "BepInEx/plugins/Awesome Plugin",
    }
    assert "manifest.json" not in recipe.folder_mappings
    assert "icon.png" not in recipe.folder_mappings
    assert "README.md" not in recipe.folder_mappings


def test_bepinex_thunderstore_subfolders(tmp_path: Path) -> None:
    """Verify Thunderstore plugins/, config/, and patchers/ folders map to BepInEx."""
    staging_dir = tmp_path / "staging"
    (staging_dir / "plugins" / "Sub").mkdir(parents=True)
    (staging_dir / "plugins" / "Sub" / "mod.dll").write_bytes(b"dll")
    (staging_dir / "config").mkdir(parents=True)
    (staging_dir / "config" / "cfg.ini").write_text("cfg")

    bep_rule = ArchiveTransformRule(
        id="bepinex_subfolder_routing",
        name="BepInEx Subfolder Routing",
        when=ArchiveTransformCondition(
            has_any=["plugins/**", "patchers/**"],
            missing_all=["BepInEx/**"],
        ),
        route=[
            ArchiveTransformMapping(match="plugins/**", to="BepInEx/plugins"),
            ArchiveTransformMapping(match="config/**", to="BepInEx/config"),
        ],
    )
    plugin = _create_mock_plugin(archive_transforms=[bep_rule])
    engine = ArchiveTransformEngine()

    recipe = engine.evaluate_transforms(
        staging_dir=staging_dir,
        plugin=plugin,
        mod_uid="31b31562-6b59-5acc-bb3f-89c86a2a9dae",
        mod_title="Thunderstore Mod",
    )

    assert recipe is not None
    assert recipe.folder_mappings == {
        "plugins": "BepInEx/plugins",
        "config": "BepInEx/config",
    }


def test_bepinex_multi_subfolder_plugins_and_patchers(tmp_path: Path) -> None:
    """Verify mods with both plugins/ and patchers/ map simultaneously to BepInEx/."""
    staging_dir = tmp_path / "staging"
    (staging_dir / "plugins" / "EnemyHealthBar").mkdir(parents=True)
    (staging_dir / "plugins" / "EnemyHealthBar" / "EnemyHealthBar.dll").write_bytes(b"dll")
    (staging_dir / "patchers" / "HealthBarPatcher").mkdir(parents=True)
    (staging_dir / "patchers" / "HealthBarPatcher" / "Patcher.dll").write_bytes(b"patcher")

    bep_rule = ArchiveTransformRule(
        id="bepinex_subfolder_routing",
        name="BepInEx Subfolder Routing",
        when=ArchiveTransformCondition(
            has_any=["plugins/**", "patchers/**", "config/**", "monomod/**"],
            missing_all=["BepInEx/**"],
        ),
        route=[
            ArchiveTransformMapping(match="plugins/**", to="BepInEx/plugins"),
            ArchiveTransformMapping(match="patchers/**", to="BepInEx/patchers"),
            ArchiveTransformMapping(match="config/**", to="BepInEx/config"),
            ArchiveTransformMapping(match="monomod/**", to="BepInEx/monomod"),
        ],
    )
    plugin = _create_mock_plugin(archive_transforms=[bep_rule])
    engine = ArchiveTransformEngine()

    recipe = engine.evaluate_transforms(
        staging_dir=staging_dir,
        plugin=plugin,
        mod_uid="53041a4c-9650-5c0e-9c21-1aca0ee00dc1",
        mod_title="Enemy Health Bar with Damage Number",
    )

    assert recipe is not None
    assert recipe.folder_mappings == {
        "plugins": "BepInEx/plugins",
        "patchers": "BepInEx/patchers",
    }


def test_bethesda_data_elevation_directory_preservation(tmp_path: Path) -> None:
    """Verify wildcard routing to Data preserves directory names for meshes and textures."""
    staging_dir = tmp_path / "staging"
    (staging_dir / "meshes").mkdir(parents=True)
    (staging_dir / "meshes" / "armor.nif").write_bytes(b"nif")
    (staging_dir / "textures").mkdir(parents=True)
    (staging_dir / "textures" / "armor.dds").write_bytes(b"dds")
    (staging_dir / "ArmorMod.esp").write_bytes(b"esp")
    (staging_dir / "info.txt").write_text("info")

    beth_rule = ArchiveTransformRule(
        id="bethesda_data_routing",
        name="Bethesda Data Elevation",
        when=ArchiveTransformCondition(
            has_any=["*.esp", "meshes/**", "textures/**"],
            missing_all=["Data/**", "*.exe"],
        ),
        route=[
            ArchiveTransformMapping(
                match="*",
                to="Data",
                exclude=["*.txt", "*.md", "*.pdf"],
            )
        ],
    )
    plugin = _create_mock_plugin(archive_transforms=[beth_rule])
    engine = ArchiveTransformEngine()

    recipe = engine.evaluate_transforms(
        staging_dir=staging_dir,
        plugin=plugin,
        mod_uid="53041a4c-9650-5c0e-9c21-1aca0ee00dc1",
        mod_title="Armor Mod",
    )

    assert recipe is not None
    assert recipe.folder_mappings == {
        "ArmorMod.esp": "Data",
        "meshes": "Data/meshes",
        "textures": "Data/textures",
    }
    assert "info.txt" not in recipe.folder_mappings


def test_fomod_installer_immunity(tmp_path: Path) -> None:
    """Verify archives containing a FOMOD installer are unconditionally skipped."""
    staging_dir = tmp_path / "staging"
    fomod_dir = staging_dir / "fomod"
    fomod_dir.mkdir(parents=True)
    (fomod_dir / "ModuleConfig.xml").write_text("<config></config>")
    (staging_dir / "mod.pak").write_bytes(b"pak")

    ue_rule = ArchiveTransformRule(
        id="ue_pak_routing",
        name="Unreal Pak Routing",
        when=ArchiveTransformCondition(has_any=["**/*.pak"]),
        route=[ArchiveTransformMapping(match="*.pak", to="test_game/Content/Paks/~mods")],
    )
    plugin = _create_mock_plugin(archive_transforms=[ue_rule])
    engine = ArchiveTransformEngine()

    recipe = engine.evaluate_transforms(
        staging_dir=staging_dir,
        plugin=plugin,
        mod_uid="6994247e-5bb5-5ef4-9f18-e6106c75a9e0",
        mod_title="FOMOD Pak",
    )
    assert recipe is None


def test_protected_proxy_dll_immunity(tmp_path: Path) -> None:
    """Verify root proxy DLLs trip missing_all guards and are protected from wildcard remapping."""
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    (staging_dir / "winhttp.dll").write_bytes(b"doorstop proxy")
    (staging_dir / "plugin.dll").write_bytes(b"plugin payload")

    bep_rule = ArchiveTransformRule(
        id="bepinex_flat_plugin_routing",
        name="BepInEx Flat Plugin Routing",
        when=ArchiveTransformCondition(
            has_any=["*.dll"],
            missing_all=["winhttp.dll"],
        ),
        route=[
            ArchiveTransformMapping(match="*", to="BepInEx/plugins/{mod_title}"),
        ],
    )
    plugin = _create_mock_plugin(archive_transforms=[bep_rule])
    engine = ArchiveTransformEngine()

    recipe = engine.evaluate_transforms(
        staging_dir=staging_dir,
        plugin=plugin,
        mod_uid="1f3c7c0a-a383-59d2-bfcb-09ded1c0666b",
        mod_title="Doorstop Package",
    )
    assert recipe is None


def test_path_traversal_route_target_rejection(tmp_path: Path) -> None:
    """Verify route destination with path traversal escape sequences is rejected."""
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    (staging_dir / "mod.pak").write_bytes(b"pak")

    malicious_rule = ArchiveTransformRule(
        id="malicious_rule",
        name="Malicious Rule",
        when=ArchiveTransformCondition(has_any=["*.pak"]),
        route=[
            ArchiveTransformMapping(match="*.pak", to="../../etc"),
        ],
    )
    plugin = _create_mock_plugin(archive_transforms=[malicious_rule])
    engine = ArchiveTransformEngine()

    recipe = engine.evaluate_transforms(
        staging_dir=staging_dir,
        plugin=plugin,
        mod_uid="bf13f875-f9b3-5740-a695-3697c2cd6de9",
        mod_title="Hax Mod",
    )
    assert recipe is None


def test_bepinex_subfolder_routing_with_existing_bepinex_folder(tmp_path: Path) -> None:
    """Verify BepInEx subfolder routing evaluates even when BepInEx/ already exists in staging."""
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    # Partially staged: plugins already in BepInEx/plugins, but patchers remains at root
    (staging_dir / "BepInEx" / "plugins").mkdir(parents=True)
    (staging_dir / "BepInEx" / "plugins" / "ExistingPlugin.dll").write_bytes(b"existing")
    (staging_dir / "patchers").mkdir(parents=True)
    (staging_dir / "patchers" / "Patcher.dll").write_bytes(b"patcher")

    bep_rule = ArchiveTransformRule(
        id="test_bepinex_subfolder_routing",
        name="BepInEx Subfolder Routing",
        when=ArchiveTransformCondition(
            has_any=[
                "plugins/**",
                "patchers/**",
                "config/**",
                "monomod/**",
            ],
            missing_all=[],  # BepInEx/** must NOT be in missing_all!
        ),
        route=[
            ArchiveTransformMapping(match="plugins/**", to="BepInEx/plugins"),
            ArchiveTransformMapping(match="patchers/**", to="BepInEx/patchers"),
            ArchiveTransformMapping(match="config/**", to="BepInEx/config"),
            ArchiveTransformMapping(match="monomod/**", to="BepInEx/monomod"),
        ],
    )
    plugin = _create_mock_plugin(archive_transforms=[bep_rule])
    engine = ArchiveTransformEngine()

    recipe = engine.evaluate_transforms(
        staging_dir=staging_dir,
        plugin=plugin,
        mod_uid="a43cdf6a-33d0-569d-99b6-776ca885e1cf",
        mod_title="Enemy Health Bar with Damage Number",
    )
    assert recipe is not None
    assert recipe.recipe_type == RecipeType.FOLDER_MAP
    assert recipe.folder_mappings == {"patchers": "BepInEx/patchers"}


def test_dot_root_target_flattening_and_directory_mapping(tmp_path: Path) -> None:
    """Verify to='.' flattens nested files and preserves clean directory names without './'."""
    staging_dir = tmp_path / "staging"
    (staging_dir / "SubA").mkdir(parents=True)
    (staging_dir / "SubA" / "mod.pak").write_bytes(b"pak")
    (staging_dir / "Outer" / "InnerDir").mkdir(parents=True)
    (staging_dir / "Outer" / "InnerDir" / "payload.bin").write_bytes(b"bin")

    rule = ArchiveTransformRule(
        id="root_flatten",
        name="Root Flatten",
        when=ArchiveTransformCondition(
            has_any=["**/*.pak"],
            missing_all=["*.pak"],
        ),
        route=[
            ArchiveTransformMapping(match="**/*.pak", to="."),
            ArchiveTransformMapping(match="Outer/InnerDir", to="."),
        ],
    )
    plugin = _create_mock_plugin(archive_transforms=[rule])
    engine = ArchiveTransformEngine()

    recipe = engine.evaluate_transforms(
        staging_dir=staging_dir,
        plugin=plugin,
        mod_uid="7f847c1d-5616-434e-a58c-cf159e690b7e",
        mod_title="Nested Mod",
    )
    assert recipe is not None
    assert recipe.folder_mappings == {
        "SubA/mod.pak": ".",
        "Outer/InnerDir": "InnerDir",
    }


def test_single_wrapper_unwraps_when_root_only_has_explicitly_ignored_metadata(
    tmp_path: Path,
) -> None:
    """Thunderstore-style root metadata (manifest.json, icon.png) does not block unwrapping."""
    staging_dir = tmp_path / "staging"
    inner = staging_dir / "FrameworkPack_TestGame"
    (inner / "BepInEx" / "core").mkdir(parents=True)
    (inner / "BepInEx" / "core" / "BepInEx.dll").write_bytes(b"dll")
    (inner / "start_game_bepinex.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (staging_dir / "manifest.json").write_text('{"name": "FrameworkPack"}', encoding="utf-8")
    (staging_dir / "icon.png").write_bytes(b"png")
    (staging_dir / "README.md").write_text("# Readme", encoding="utf-8")

    plugin = _create_mock_plugin(
        deployment_rules=[
            DeploymentRule(pattern="BepInEx/**", strategy="hardlink"),
            DeploymentRule(pattern="start_game_bepinex.sh", strategy="hardlink"),
            DeploymentRule(pattern="manifest.json", strategy="ignore"),
            DeploymentRule(pattern="icon.png", strategy="ignore"),
            DeploymentRule(pattern="**", strategy="ignore"),
        ]
    )
    engine = ArchiveTransformEngine()

    recipe = engine.evaluate_transforms(
        staging_dir=staging_dir,
        plugin=plugin,
        mod_uid="7f847c1d-5616-434e-a58c-cf159e690b7e",
        mod_title="FrameworkPack TestGame",
    )
    assert recipe is not None
    assert recipe.root_subfolder == "FrameworkPack_TestGame"
    assert recipe.auto_transform_id == "unwrap_single_folder"


def test_single_wrapper_preserves_mod_when_root_manifest_is_not_ignored(tmp_path: Path) -> None:
    """Non-ignored root manifest.json (e.g. SMAPI-style mods) prevents false unwrapping."""
    staging_dir = tmp_path / "staging"
    (staging_dir / "assets").mkdir(parents=True)
    (staging_dir / "assets" / "data.json").write_text("{}", encoding="utf-8")
    (staging_dir / "manifest.json").write_text('{"Name": "SampleMod"}', encoding="utf-8")

    plugin = _create_mock_plugin(
        deployment_rules=[
            DeploymentRule(pattern="**", strategy="hardlink"),
        ]
    )
    engine = ArchiveTransformEngine()

    recipe = engine.evaluate_transforms(
        staging_dir=staging_dir,
        plugin=plugin,
        mod_uid="7f847c1d-5616-434e-a58c-cf159e690b7e",
        mod_title="Manifest Mod",
    )
    assert recipe is None


def test_disabled_rule_is_skipped_in_evaluation_and_preview(tmp_path: Path) -> None:
    """Disabled archive transform rules must not trigger in evaluate or preview."""
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    (staging_dir / "mod.pak").write_bytes(b"pak")

    disabled_rule = ArchiveTransformRule(
        id="disabled_pak",
        name="Disabled Pak Rule",
        enabled=False,
        when=ArchiveTransformCondition(has_any=["*.pak"], missing_all=["test_game/**"]),
        route=[ArchiveTransformMapping(match="*.pak", to="test_game/Content/Paks/~mods")],
    )
    fallback_rule = ArchiveTransformRule(
        id="fallback_pak",
        name="Fallback Pak Rule",
        enabled=True,
        when=ArchiveTransformCondition(has_any=["*.pak"], missing_all=["test_game/**"]),
        route=[ArchiveTransformMapping(match="*.pak", to="test_game/Content/Paks/Fallback")],
    )
    plugin = _create_mock_plugin(archive_transforms=[disabled_rule, fallback_rule])
    engine = ArchiveTransformEngine()

    recipe = engine.evaluate_transforms(
        staging_dir=staging_dir,
        plugin=plugin,
        mod_uid="7f847c1d-5616-434e-a58c-cf159e690b7e",
        mod_title="Sample Mod",
    )
    assert recipe is not None
    assert recipe.auto_transform_id == "fallback_pak"
    assert recipe.folder_mappings == {"mod.pak": "test_game/Content/Paks/Fallback"}

    # Preview with only disabled rule yields no_match
    preview_none = engine.preview_transforms(
        staging_dir,
        plugin,
        rules_override=[disabled_rule],
    )
    assert not preview_none.matched
    assert preview_none.skipped_reason == "no_match"
    assert preview_none.evaluated_files == 1

    # Preview with draft rules override returns exact match metadata
    preview_hit = engine.preview_transforms(
        staging_dir,
        plugin,
        rules_override=[disabled_rule, fallback_rule],
    )
    assert preview_hit.matched
    assert preview_hit.matched_rule_id == "fallback_pak"
    assert preview_hit.matched_rule_name == "Fallback Pak Rule"
    assert preview_hit.folder_mappings == {"mod.pak": "test_game/Content/Paks/Fallback"}


def test_preview_transforms_reports_fomod_missing_and_unwrap_only(tmp_path: Path) -> None:
    """Verify dry-run preview distinguishes missing dirs, FOMODs, and canonical wrappers."""
    engine = ArchiveTransformEngine()
    plugin = _create_mock_plugin()

    missing = engine.preview_transforms(tmp_path / "does_not_exist", plugin)
    assert missing.skipped_reason == "missing_dir"

    fomod_dir = tmp_path / "fomod_mod"
    (fomod_dir / "fomod").mkdir(parents=True)
    (fomod_dir / "fomod" / "ModuleConfig.xml").write_text("<config/>", encoding="utf-8")
    fomod_res = engine.preview_transforms(fomod_dir, plugin)
    assert fomod_res.skipped_reason == "fomod"

    wrapped_dir = tmp_path / "wrapped_mod"
    (wrapped_dir / "OuterPack" / "Data").mkdir(parents=True)
    (wrapped_dir / "OuterPack" / "Data" / "asset.esp").write_bytes(b"esp")
    unwrap_res = engine.preview_transforms(wrapped_dir, plugin)
    assert unwrap_res.matched_rule_id == "unwrap_single_folder"
    assert unwrap_res.unwrapped_wrapper == "OuterPack"
    assert unwrap_res.folder_mappings == {}


def test_explicit_named_mod_route_precedes_canonical_wrapper_heuristic(tmp_path: Path):
    from dunamodmanager.core.services.recipe_plan import build_transformation_plan

    staging = tmp_path / "staging"
    files = ["modSample/bin/menu.xml", "modSample/content/assets.bundle"]
    for name in files:
        path = staging / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    plugin = _create_mock_plugin(
        deployment_rules=[
            DeploymentRule("mods/**", "copy"),
            DeploymentRule("bin/**", "copy"),
            DeploymentRule("**", "ignore"),
        ],
        archive_transforms=[
            ArchiveTransformRule(
                id="named_mod",
                name="Named Mod",
                unwrap_single_folder=True,
                when=ArchiveTransformCondition(has_any=["mod*/**"], missing_all=["mods/**"]),
                route=[ArchiveTransformMapping(match="mod*", to="mods")],
            )
        ],
    )
    recipe = ArchiveTransformEngine().evaluate_transforms(
        staging, plugin, "00000000-0000-4000-8000-000000000123", "Sample"
    )
    assert recipe is not None
    plan = build_transformation_plan(files, recipe, staging_dir=staging)
    assert set(plan.resulting_files) == {"mods/" + name for name in files}


def test_versioned_mod_title_route_plans_and_applies_without_collision(tmp_path: Path) -> None:
    """Routing bare files into a versioned {mod_title} directory with dots succeeds end-to-end."""
    from unittest.mock import MagicMock

    from dunamodmanager.core.services.recipe_plan import build_transformation_plan
    from dunamodmanager.core.services.staging_recipe_service import StagingRecipeService

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    (staging_dir / "init.lua").write_text("return {}", encoding="utf-8")
    (staging_dir / "config.json").write_text("{}", encoding="utf-8")

    rule = ArchiveTransformRule(
        id="script_mod_routing",
        name="Script Mod Routing",
        when=ArchiveTransformCondition(has_any=["init.lua"], missing_all=["mods/**"]),
        route=[ArchiveTransformMapping(match="*", to="mods/{mod_title}")],
    )
    plugin = _create_mock_plugin(
        deployment_rules=[
            DeploymentRule(pattern="mods/**", strategy="symlink"),
            DeploymentRule(pattern="**", strategy="ignore"),
        ],
        archive_transforms=[rule],
    )

    mod_title = "Author's HUD & [v2.0] (Fixed)"
    recipe = ArchiveTransformEngine().evaluate_transforms(
        staging_dir=staging_dir,
        plugin=plugin,
        mod_uid="8d5699c8-8534-5c29-9f9f-17eb2662aae8",
        mod_title=mod_title,
    )
    assert recipe is not None
    expected_dir = f"mods/{mod_title}"
    assert recipe.folder_mappings == {
        "config.json": expected_dir,
        "init.lua": expected_dir,
    }

    plan = build_transformation_plan(["init.lua", "config.json"], recipe, staging_dir=staging_dir)
    expected_files = sorted([f"{expected_dir}/config.json", f"{expected_dir}/init.lua"])
    assert plan.resulting_files == expected_files

    service = StagingRecipeService(MagicMock())
    actual_paths = service.apply_recipe_to_staging(staging_dir, recipe)
    actual_rels = sorted(p.relative_to(staging_dir).as_posix() for p in actual_paths)
    assert actual_rels == expected_files


def test_single_wrapper_unwraps_canonical_root_file_without_flattening_variants(
    tmp_path: Path,
) -> None:
    """Single wrapper around a root-canonical file unwraps; multi-variant folders stay untouched."""
    plugin = _create_mock_plugin(
        deployment_rules=[
            DeploymentRule(pattern="*.pak", strategy="hardlink"),
            DeploymentRule(pattern="info.json", strategy="ignore"),
            DeploymentRule(pattern="**", strategy="ignore"),
        ],
        archive_transforms=[
            ArchiveTransformRule(
                id="mods_pak_routing",
                name="Mods PAK Routing",
                unwrap_single_folder=True,
                when=ArchiveTransformCondition(has_any=["Mods/*.pak"], missing_all=["*.pak"]),
                route=[ArchiveTransformMapping(match="Mods/*.pak", to=".")],
            )
        ],
    )
    engine = ArchiveTransformEngine()
    mod_uid = "00000000-0000-4000-8000-000000000456"

    single = tmp_path / "single"
    (single / "Release_v1").mkdir(parents=True)
    (single / "Release_v1" / "Sample.pak").write_bytes(b"pak")
    (single / "info.json").write_text("{}", encoding="utf-8")
    recipe = engine.evaluate_transforms(single, plugin, mod_uid, "Single")
    assert recipe is not None
    assert recipe.recipe_type == RecipeType.FILE_FILTER
    assert recipe.auto_transform_id == "unwrap_single_folder"
    assert recipe.root_subfolder == "Release_v1"
    assert recipe.folder_mappings == {}

    variants = tmp_path / "variants"
    (variants / "Option A").mkdir(parents=True)
    (variants / "Option A" / "A.pak").write_bytes(b"pak")
    (variants / "Option B").mkdir(parents=True)
    (variants / "Option B" / "B.pak").write_bytes(b"pak")
    assert engine.evaluate_transforms(variants, plugin, mod_uid, "Variants") is None

    # Recursive non-ignore rules (e.g. **/*.dll) keep their wrapper folder intact.
    recursive_plugin = _create_mock_plugin(
        deployment_rules=[
            DeploymentRule(pattern="**/*.dll", strategy="hardlink"),
            DeploymentRule(pattern="*.dll", strategy="hardlink"),
            DeploymentRule(pattern="**", strategy="ignore"),
        ]
    )
    nested_dll = tmp_path / "nested_dll"
    (nested_dll / "PluginFolder").mkdir(parents=True)
    (nested_dll / "PluginFolder" / "Plugin.dll").write_bytes(b"dll")
    assert engine.evaluate_transforms(nested_dll, recursive_plugin, mod_uid, "DllMod") is None


def test_macosx_subtree_is_pruned_from_condition_and_mapping_scans(tmp_path: Path) -> None:
    """Metadata directories like __MACOSX are pruned before matching, mapping, or counting."""
    staging = tmp_path / "staging"
    junk = staging / "__MACOSX" / "mods" / "Pack" / "._manifest.json"
    junk.parent.mkdir(parents=True)
    junk.write_text("resource fork")

    plugin = _create_mock_plugin(
        deployment_rules=[
            DeploymentRule("mods/**", "copy"),
            DeploymentRule("**", "ignore"),
        ],
        archive_transforms=[
            ArchiveTransformRule(
                id="nested_mods",
                name="Nested Mods",
                when=ArchiveTransformCondition(has_any=["*/mods/**/*.json"]),
                route=[ArchiveTransformMapping(match="*/mods/**", to="mods")],
            )
        ],
    )
    engine = ArchiveTransformEngine()
    assert (
        engine.evaluate_transforms(
            staging, plugin, "00000000-0000-4000-8000-000000000123", "Sample"
        )
        is None
    )
    preview = engine.preview_transforms(staging, plugin)
    assert not preview.matched
    assert preview.evaluated_files == 0


def test_single_wrapper_normalizes_mismatched_canonical_root_casing(tmp_path: Path) -> None:
    """Unwrapping a single wrapper canonicalizes top-level folder casing to deployment_rules."""
    from dunamodmanager.core.services.recipe_plan import build_transformation_plan

    staging = tmp_path / "staging"
    files = ["Release/Mods/Pack/item.bin", "README.md"]
    for rel in files:
        path = staging / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    plugin = _create_mock_plugin(
        deployment_rules=[
            DeploymentRule("mods/**", "copy"),
            DeploymentRule("**", "ignore"),
        ],
        archive_transforms=[],
    )
    recipe = ArchiveTransformEngine().evaluate_transforms(
        staging, plugin, "00000000-0000-4000-8000-000000000123", "Sample"
    )
    assert recipe is not None
    assert recipe.auto_transform_id == "unwrap_single_folder"
    assert recipe.recipe_type == RecipeType.HYBRID
    assert recipe.root_subfolder == "Release"
    assert recipe.folder_mappings == {"Mods": "mods"}

    plan = build_transformation_plan(files, recipe, staging_dir=staging)
    assert set(plan.resulting_files) == {"mods/Pack/item.bin"}
