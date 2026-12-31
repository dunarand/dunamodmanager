from pathlib import Path

import pytest

from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentRule
from dunamodmanager.core.plugins.registry import (
    GamePluginRegistry,
    plugin_registry,
)
from dunamodmanager.core.plugins.strategies import (
    CopyStrategy,
    HardlinkStrategy,
    IgnoreStrategy,
    SymlinkStrategy,
)
from dunamodmanager.core.services.tool_config_loader import ToolConfigLoader
from dunamodmanager.core.troubleshooting.context import TroubleshootingContext
from dunamodmanager.core.troubleshooting.engine import TroubleshootingEngine
from dunamodmanager.core.troubleshooting.models import StepResult, TroubleshootNodeType

BUNDLED_PLUGIN_DOMAINS = sorted(
    path.parent.name
    for path in (Path(__file__).parents[1] / "src/dunamodmanager/configs/plugins").glob(
        "*/game.yaml"
    )
)


def test_cyberpunk_plugin_strategy_routing() -> None:
    cp = plugin_registry.get_plugin("cyberpunk2077")

    # CET mod files use HardlinkStrategy by default, CopyStrategy as fallback
    cet_path = Path("bin/x64/plugins/cyber_engine_tweaks/mods/test/init.lua")
    strat = cp.get_deployment_strategy(cet_path, can_hardlink=True)
    assert isinstance(strat, HardlinkStrategy)
    strat_fallback = cp.get_deployment_strategy(cet_path, can_hardlink=False)
    assert isinstance(strat_fallback, CopyStrategy)

    # Standard archive files use HardlinkStrategy by default, SymlinkStrategy as fallback
    arc_path = Path("archive/pc/mod/pants.archive")
    strat2 = cp.get_deployment_strategy(arc_path, can_hardlink=True)
    assert isinstance(strat2, HardlinkStrategy)
    strat2_fallback = cp.get_deployment_strategy(arc_path, can_hardlink=False)
    assert isinstance(strat2_fallback, SymlinkStrategy)

    # Reds files use HardlinkStrategy by default, SymlinkStrategy as fallback
    reds_path = Path("r6/scripts/core.reds")
    strat3 = cp.get_deployment_strategy(reds_path, can_hardlink=True)
    assert isinstance(strat3, HardlinkStrategy)
    strat3_fallback = cp.get_deployment_strategy(reds_path, can_hardlink=False)
    assert isinstance(strat3_fallback, SymlinkStrategy)


def test_cyberpunk_plugin_structure_validation(tmp_path: Path) -> None:
    cp = plugin_registry.get_plugin("cyberpunk2077")

    staged = tmp_path / "staged_mod_00000000-0000-4000-8000-000000000101"
    staged.mkdir()

    # Valid structure
    (staged / "archive" / "pc" / "mod").mkdir(parents=True)
    (staged / "archive" / "pc" / "mod" / "test.archive").write_text("arc")
    (staged / "r6" / "scripts").mkdir(parents=True)
    (staged / "r6" / "scripts" / "test.reds").write_text("reds")

    unrec = cp.validate_mod_structure(staged)
    assert unrec == []

    # Add unrecognized item and nested zip
    (staged / "RandomFolder").mkdir()
    (staged / "RandomFolder" / "unknown.bin").write_bytes(b"unknown")
    (staged / "r6" / "scripts" / "Nested.zip").write_text("zip")
    (staged / "extra_root_file.bin").write_text("text")

    unrec2 = cp.validate_mod_structure(staged)
    assert "RandomFolder" in unrec2
    assert "Nested.zip" in unrec2
    assert "extra_root_file.bin" in unrec2


def test_check_mod_issues_fomod_and_variants(tmp_path: Path) -> None:
    cp = plugin_registry.get_plugin("cyberpunk2077")

    # 1. FOMOD mod
    fomod_dir = tmp_path / "fomod_mod"
    fomod_dir.mkdir()
    (fomod_dir / "fomod").mkdir()
    (fomod_dir / "fomod" / "ModuleConfig.xml").write_text("<config/>")
    (fomod_dir / "00 Main" / "archive" / "pc" / "mod").mkdir(parents=True)

    issues1 = cp.check_mod_issues(fomod_dir)
    assert issues1["is_fomod"] is True

    # 2. Variant archives mod
    variant_dir = tmp_path / "variant_mod"
    variant_dir.mkdir()
    (variant_dir / "variant_angel.zip").write_text("dummy zip")
    (variant_dir / "variant_solo.zip").write_text("dummy zip")

    issues2 = cp.check_mod_issues(variant_dir)
    assert issues2["is_fomod"] is False
    assert "variant_angel.zip" in issues2["nested_archives"]
    assert "variant_solo.zip" in issues2["nested_archives"]

    # 3. Standard mod with docs
    standard_dir = tmp_path / "standard_mod"
    standard_dir.mkdir()
    (standard_dir / "archive" / "pc" / "mod").mkdir(parents=True)
    (standard_dir / "archive" / "pc" / "mod" / "mesh.archive").write_text("bin")
    (standard_dir / "codes.txt").write_text("codes")

    issues3 = cp.check_mod_issues(standard_dir)
    assert issues3["is_fomod"] is False
    assert len(issues3["nested_archives"]) == 0
    assert issues3["has_deployable_files"] is True
    assert len(issues3["unrecognized_items"]) == 0

    # 4. Mod with .dmm_fomod metadata cache directory
    fomod_cached_dir = tmp_path / "fomod_cached_mod"
    fomod_cached_dir.mkdir()
    (fomod_cached_dir / "archive" / "pc" / "mod").mkdir(parents=True)
    (fomod_cached_dir / "archive" / "pc" / "mod" / "part.archive").write_text("bin")
    (fomod_cached_dir / ".dmm_fomod" / "bumpers").mkdir(parents=True)
    (fomod_cached_dir / ".dmm_fomod" / "bumpers" / "extra.archive").write_text("extra")
    (fomod_cached_dir / ".dmm_fomod" / "ModuleConfig.xml").write_text("<config/>")

    issues4 = cp.check_mod_issues(fomod_cached_dir)
    assert issues4["is_fomod"] is False
    assert len(issues4["nested_archives"]) == 0
    assert issues4["has_deployable_files"] is True
    assert len(issues4["unrecognized_items"]) == 0


def test_plugin_serialization_roundtrip() -> None:
    plugin = BaseGamePlugin(
        game_id="TestGame",
        domain_name="testgame",
        display_name="Test Game",
        deployment_root=Path("/opt/games/test"),
        exe_names=["game.exe"],
        cover_url="https://example.com/cover.jpg",
        deployment_rules=[
            DeploymentRule(pattern="data/scripts/**", strategy="copy"),
            DeploymentRule(pattern="**", strategy="symlink"),
        ],
        allowed_custom_folders=["extra"],
        game_log_dirs=["%LOCALAPPDATA%/TestGame/Logs"],
        mod_log_dirs=["data/logs"],
        internal_version=1,
    )

    data = plugin.to_dict()
    assert data["domain_name"] == "testgame"
    assert data["deployment_root"] == "/opt/games/test"
    assert data["game_log_dirs"] == ["%LOCALAPPDATA%/TestGame/Logs"]
    assert data["mod_log_dirs"] == ["data/logs"]

    restored = BaseGamePlugin.from_dict(data)
    assert restored.game_id == "TestGame"
    assert restored.domain_name == "testgame"
    assert restored.deployment_root == Path("/opt/games/test")
    assert len(restored.deployment_rules) == 2
    assert restored.deployment_rules[0].strategy == "copy"
    assert restored.game_log_dirs == ["%LOCALAPPDATA%/TestGame/Logs"]
    assert restored.mod_log_dirs == ["data/logs"]


def test_plugin_registry_crud(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    registry = GamePluginRegistry(plugins_dir=plugins_dir)

    # Builtin Cyberpunk is present
    cp = registry.get_plugin("Cyberpunk 2077")
    assert cp.domain_name == "cyberpunk2077"

    # Generic is excluded from get_all_plugins
    all_plugins = registry.get_all_plugins()
    domain_names = [p.domain_name.lower() for p in all_plugins]
    assert "generic" not in domain_names
    assert "cyberpunk2077" in domain_names

    # Save a custom user plugin
    custom_plugin = BaseGamePlugin(
        game_id="Witcher 3",
        domain_name="witcher3",
        display_name="The Witcher 3",
        deployment_rules=[
            DeploymentRule(pattern="mods/**", strategy="hardlink"),
            DeploymentRule(pattern="content/**", strategy="hardlink"),
        ],
    )
    saved_path = registry.save_plugin(custom_plugin)
    assert saved_path.exists()

    # Retrieve custom plugin
    w3 = registry.get_plugin("witcher3")
    assert w3.display_name == "The Witcher 3"

    # Delete custom plugin
    deleted = registry.delete_plugin("witcher3")
    assert deleted is True
    assert not saved_path.exists()


def test_plugin_registry_save_plugin_path_traversal_prevention(tmp_path: Path) -> None:
    import pytest

    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    registry = GamePluginRegistry(plugins_dir=plugins_dir)

    original_entries = set(tmp_path.iterdir())
    original_plugins = registry.get_all_plugins(include_templates=True)
    malicious_plugin = BaseGamePlugin(
        game_id="Hacked",
        domain_name="../unregistered",
        display_name="Hacked Game",
    )
    with pytest.raises(ValueError, match="Invalid plugin domain name"):
        registry.save_plugin(malicious_plugin)

    assert list(plugins_dir.iterdir()) == []
    assert set(tmp_path.iterdir()) == original_entries
    assert registry.get_all_plugins(include_templates=True) == original_plugins
    assert registry.find_plugin(malicious_plugin.domain_name) is None


def test_plugin_registry_templates() -> None:
    template = plugin_registry.get_template("generic")
    assert template.domain_name == "generic"
    assert any(r.pattern == "**" for r in template.deployment_rules)

    new_game = plugin_registry.create_from_template(
        game_id="Skyrim SE",
        domain_name="skyrimspecialedition",
        display_name="Skyrim Special Edition",
        template_name="generic",
    )
    assert new_game.game_id == "Skyrim SE"
    assert new_game.domain_name == "skyrimspecialedition"
    assert new_game.display_name == "Skyrim Special Edition"
    assert new_game.deployment_root is None
    assert any(r.pattern == "**" for r in new_game.deployment_rules)
    assert len(new_game.deployment_rules) >= 1


def test_cyberpunk_plugin_disallows_archive_pc_mod_subdirectories(
    tmp_path: Path,
) -> None:
    """
    archive/pc/mod/<directory> is invalid; only direct archives/xl files
    are allowed.
    """
    cp = plugin_registry.get_plugin("cyberpunk2077")

    staged = tmp_path / "staged_mod_00000000-0000-4000-8000-000000000101"
    staged.mkdir()

    # Valid archive, xl, and archive.xl
    (staged / "archive" / "pc" / "mod").mkdir(parents=True)
    (staged / "archive" / "pc" / "mod" / "valid.archive").write_text("arc")
    (staged / "archive" / "pc" / "mod" / "valid.xl").write_text("xl")
    (staged / "archive" / "pc" / "mod" / "valid.archive.xl").write_text("axl")

    assert cp.validate_mod_structure(staged) == []

    # Invalid: directory inside archive/pc/mod/
    nested_dir = staged / "archive" / "pc" / "mod" / "invalid_subfolder"
    nested_dir.mkdir()
    (nested_dir / "bad.archive").write_text("bad")

    unrec = cp.validate_mod_structure(staged)
    assert len(unrec) > 0
    assert any("invalid_subfolder" in item for item in unrec)


def test_match_glob_pattern() -> None:
    """Verify match_glob_pattern handles single and recursive wildcards."""
    from dunamodmanager.core.plugins.base import match_glob_pattern

    assert match_glob_pattern("archive/pc/mod/a.archive", "archive/pc/mod/*.archive")
    assert match_glob_pattern("archive/pc/mod/a.xl", "archive/pc/mod/*.xl")
    assert match_glob_pattern("archive/pc/mod/a.archive.xl", "archive/pc/mod/*.archive.xl")
    assert not match_glob_pattern("archive/pc/mod/sub/a.archive", "archive/pc/mod/*.archive")
    assert match_glob_pattern("bin/x64/plugins/cet/init.lua", "bin/x64/**")
    assert match_glob_pattern("README.txt", "*.txt")
    assert not match_glob_pattern("sub/README.txt", "*.txt")


def test_subaru_wrx_colors_subdirectory_not_deployed(tmp_path: Path) -> None:
    """
    Mods like Subaru WRX STI Colors with archive/pc/mod/Wrx_Colors/...
    are ignored by deployment and marked as unrecognized items.
    """
    from dunamodmanager.core.plugins.strategies import IgnoreStrategy
    from dunamodmanager.core.staging import stage_mod

    cp = plugin_registry.get_plugin("cyberpunk2077")

    staged = tmp_path / "staged_00000000-0000-4000-8000-000000000101"
    staged.mkdir()
    deploy_root = tmp_path / "game_root"
    deploy_root.mkdir()

    color_file = (
        staged
        / "archive"
        / "pc"
        / "mod"
        / "Wrx_Colors"
        / "Okrasha_Subaru_Wrx_Sti_2008_Blue.archive"
    )
    color_file.parent.mkdir(parents=True)
    color_file.write_text("blue archive")

    # Strategy must be IgnoreStrategy
    rel_path = color_file.relative_to(staged)
    strat = cp.get_deployment_strategy(rel_path)
    assert isinstance(strat, IgnoreStrategy)

    # Issues must report 0 deployable files
    issues = cp.check_mod_issues(staged)
    assert issues["has_deployable_files"] is False
    assert len(issues["unrecognized_items"]) > 0

    # Staging must deploy 0 files
    deployed = stage_mod(staged, deploy_root, plugin=cp)
    assert len(deployed) == 0


def test_user_overlay_preserves_custom_fields_with_bundled_defaults(
    tmp_path: Path,
) -> None:
    """User sparse overlay preserves user fields while inheriting bundled defaults."""
    import yaml

    from dunamodmanager.core.plugins.registry import GamePluginRegistry

    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()

    # Write user sparse overlay
    user_overlay_data = {
        "deployment_root": "/custom/user/path",
        "allowed_custom_folders": ["my_custom_folder"],
    }
    target_file = plugins_dir / "cyberpunk2077.yaml"
    target_file.write_text(yaml.safe_dump(user_overlay_data))

    registry = GamePluginRegistry(plugins_dir=plugins_dir)

    plugin = registry.get_plugin("cyberpunk2077")
    # Inherited from bundled defaults
    assert any("archive/pc/mod/*.archive" in r.pattern for r in plugin.deployment_rules)
    # Preserved user fields
    assert plugin.deployment_root == Path("/custom/user/path")
    assert "my_custom_folder" in plugin.allowed_custom_folders


def test_base_game_plugin_is_configured(tmp_path: Path) -> None:
    """BaseGamePlugin.is_configured evaluates True only when deployment_root exists on disk."""
    from dunamodmanager.core.plugins.base import BaseGamePlugin

    # 1. No deployment root
    p_none = BaseGamePlugin(
        game_id="Test", domain_name="test", display_name="Test Game", deployment_root=None
    )
    assert not p_none.is_configured

    # 2. Non-existent deployment root
    p_missing = BaseGamePlugin(
        game_id="Test",
        domain_name="test",
        display_name="Test Game",
        deployment_root=tmp_path / "non_existent_folder",
    )
    assert not p_missing.is_configured

    # 3. Existing deployment root
    existing_dir = tmp_path / "existing_game_folder"
    existing_dir.mkdir()
    p_exists = BaseGamePlugin(
        game_id="Test",
        domain_name="test",
        display_name="Test Game",
        deployment_root=existing_dir,
    )
    assert p_exists.is_configured


def test_troubleshooting_engine_dual_yaml_resolution(tmp_path: Path) -> None:
    """Verify that TroubleshootingEngine loads either troubleshoot.yaml or troubleshooting.yaml."""

    bundled_dir = tmp_path / "bundled"
    user_dir = tmp_path / "user"
    bundled_dir.mkdir()
    user_dir.mkdir()

    # Create a game plugin with troubleshooting.yaml (alternate name)
    alt_game = bundled_dir / "mygame"
    alt_game.mkdir()
    yaml_content = (
        "schema_version: 1\n"
        "game_id: 'mygame'\n"
        "entry_point: 'step_one'\n"
        "steps:\n"
        "  step_one:\n"
        "    type: 'question'\n"
    )
    (alt_game / "troubleshooting.yaml").write_text(yaml_content, encoding="utf-8")

    engine = TroubleshootingEngine(bundled_dir=bundled_dir, user_dir=user_dir)
    config = engine.load_config("mygame")
    assert config.game_id == "mygame"
    assert config.entry_point == "step_one"
    assert "step_one" in config.steps


def test_bepinex_bundled_plugins_doorstop_and_subfolder_routing(tmp_path: Path) -> None:
    """Verify BepInEx plugins (HK, Silksong, Valheim) deploy Doorstop and route subfolders."""
    from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine

    doorstop_symlink_files = [
        "winhttp.dll",
        ".doorstop_version",
        "doorstop_libs/x64/doorstop.dll",
        "libdoorstop_x64.so",
        "run_bepinex.sh",
        "start_game_bepinex.sh",
        "start_server_bepinex.sh",
        "unstripped_corlib/mscorlib.dll",
        "BepInEx/core/BepInEx.dll",
        "BepInEx/plugins/mod.dll",
        "BepInEx/patchers/patcher.dll",
    ]
    doorstop_copy_files = [
        "doorstop_config.ini",
        "BepInEx/config/cfg.ini",
    ]

    for domain in (
        "hollowknight",
        "hollowknightsilksong",
        "lethalcompany",
        "subnautica",
        "valheim",
        "vrising",
        "riskofrain2",
        "subnauticabelowzero",
        "dysonsphereprogram",
        "repo",
        "contentwarning",
        "ultrakill",
        "inscryption",
        "cultofthelamb",
        "timberborn",
        "outward",
        "slimerancher",
        "rainworld",
        "citiesskylines2",
    ):
        plugin = plugin_registry.get_plugin(domain)

        # 1. Verify Doorstop & BepInEx files deploy with HardlinkStrategy and expected fallbacks
        expected_version_cls = CopyStrategy if domain == "hollowknightsilksong" else SymlinkStrategy
        assert isinstance(
            plugin.get_deployment_strategy(Path("version.dll"), can_hardlink=False),
            expected_version_cls,
        )
        for rel in doorstop_symlink_files:
            strat = plugin.get_deployment_strategy(Path(rel), can_hardlink=True)
            assert isinstance(strat, HardlinkStrategy), (
                f"{domain}: {rel} should resolve to HardlinkStrategy"
            )
            strat_fb = plugin.get_deployment_strategy(Path(rel), can_hardlink=False)
            assert isinstance(strat_fb, SymlinkStrategy), (
                f"{domain}: {rel} should fallback to SymlinkStrategy"
            )
        for rel in doorstop_copy_files:
            strat = plugin.get_deployment_strategy(Path(rel), can_hardlink=True)
            assert isinstance(strat, HardlinkStrategy), (
                f"{domain}: {rel} should resolve to HardlinkStrategy"
            )
            strat_fb = plugin.get_deployment_strategy(Path(rel), can_hardlink=False)
            assert isinstance(strat_fb, CopyStrategy), (
                f"{domain}: {rel} should fallback to CopyStrategy"
            )

        # 2. Verify recipe transform on mod with both plugins/ and patchers/ (e.g. Enemy Health Bar)
        staging = tmp_path / f"staging_{domain}"
        (staging / "plugins" / "Sub").mkdir(parents=True)
        (staging / "plugins" / "Sub" / "mod.dll").write_bytes(b"dll")
        (staging / "patchers" / "PatcherSub").mkdir(parents=True)
        (staging / "patchers" / "PatcherSub" / "patcher.dll").write_bytes(b"patcher")

        engine = ArchiveTransformEngine()
        recipe = engine.evaluate_transforms(
            staging_dir=staging,
            plugin=plugin,
            mod_uid="00000000-0000-4000-8000-000000000101",
            mod_title="Multi Folder Mod",
        )
        assert recipe is not None, f"Expected recipe for {domain}"
        assert recipe.folder_mappings == {
            "plugins": "BepInEx/plugins",
            "patchers": "BepInEx/patchers",
        }, f"Failed folder mappings for {domain}"


@pytest.fixture(scope="module")
def bundled_plugin_env(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[GamePluginRegistry, ToolConfigLoader, TroubleshootingEngine]:
    empty_dir = tmp_path_factory.mktemp("bundled_plugin_env")
    return (
        GamePluginRegistry(plugins_dir=empty_dir),
        ToolConfigLoader(user_dir=empty_dir),
        TroubleshootingEngine(user_dir=empty_dir),
    )


@pytest.mark.parametrize("domain", BUNDLED_PLUGIN_DOMAINS)
def test_bundled_plugin_loads_and_round_trips(
    domain: str,
    bundled_plugin_env: tuple[GamePluginRegistry, ToolConfigLoader, TroubleshootingEngine],
) -> None:
    from dunamodmanager.core.troubleshooting.models import TroubleshootConfig

    registry, tool_loader, troubleshooting_engine = bundled_plugin_env
    plugin = registry.find_plugin(domain)
    assert plugin is not None
    assert plugin.domain_name == domain
    assert plugin.display_name
    assert plugin.deployment_rules
    serialized = plugin.to_dict()
    assert BaseGamePlugin.from_dict(serialized).to_dict() == serialized

    tools = tool_loader.load_config(domain)
    assert "uninstall.exe" in tools.ignored_exe_names
    expected_tools_by_domain = {
        "cyberpunk2077": {"cybercat", "wolvenkit", "wolvenkit_cli", "redmod", "archive_conflict"},
        "skyrimspecialedition": {
            "sseedit",
            "sseedit_qac",
            "bodyslide",
            "outfit_studio",
            "pandora",
            "nemesis",
            "fnis",
            "dyndolod",
            "texgen",
            "xlodgen",
            "loot",
            "wrye_bash",
            "synthesis",
            "bethini_pie",
            "cao",
            "pgpatcher",
            "fallrimtools_resaver",
            "creation_kit",
        },
        "fallout4": {
            "fo4edit",
            "bodyslide",
            "outfit_studio",
            "wrye_bash",
            "loot",
            "bethini",
            "bethini_pie",
            "cm_toolkit",
            "synthesis",
            "xlodgen",
            "fallrimtools_resaver",
            "creation_kit",
        },
        "newvegas": {
            "fnv_4gb_patcher",
            "fnvedit",
            "fnvlodgen",
            "wrye_flash",
            "loot",
            "bethini_pie",
        },
        "fallout3": {
            "fo3_anniversary_patcher",
            "fo3edit",
            "wrye_flash",
            "fo3lodgen",
            "loot",
        },
        "skyrim": {
            "tes5edit",
            "fnis",
            "bodyslide",
            "outfit_studio",
            "wrye_bash",
            "dyndolod",
            "texgen",
            "bethini",
            "loot",
        },
        "oblivion": {
            "tes4edit",
            "wrye_bash",
            "tes4lodgen",
            "oblivion_4gb_patch",
            "loot",
            "boss",
        },
        "starfield": {"sf1edit", "loot", "wrye_bash", "bethini_pie", "synthesis", "creation_kit"},
        "enderalspecialedition": {
            "enderalseedit",
            "pandora",
            "bodyslide",
            "dyndolod",
            "texgen",
            "xlodgen",
            "wrye_bash",
            "loot",
            "bethini_pie",
            "cao",
        },
        "oblivionremastered": {"magicloader2", "tes4redit", "loot", "wrye_bash"},
        "witcher3": {"script_merger", "menu_filelist_updater", "wolvenkit"},
        "baldursgate3": {"lslib_converter", "lslib_divine", "bg3_modders_multitool", "bg3_toolkit"},
        "divinityoriginalsin2definitiveedition": {"lslib_converter", "lslib_divine"},
        "americantrucksimulator": {"scs_extractor"},
        "eurotrucksimulator2": {"scs_extractor"},
        "hades": {"modimporter"},
        "devilmaycry5": {"retool"},
        "residentevil22019": {"retool"},
        "residentevil32020": {"retool"},
        "residentevil42023": {"retool"},
        "residentevil7": {"retool"},
        "residentevilvillage": {"retool"},
        "monsterhunterrise": {"retool"},
        "monsterhunterwilds": {"retool"},
        "dragonsdogma2": {"retool"},
        "eldenring": {"smithbox", "uxm_selective_unpacker", "witchybnd", "elden_ring_save_copier"},
        "darksouls3": {"smithbox", "uxm_selective_unpacker", "witchybnd"},
        "sekiro": {"smithbox", "uxm", "witchybnd"},
        "rimworld": {"rimsort_linux", "rimsort_windows"},
        "thesims4": {"sims4studio", "sims4_tray_importer"},
        "dragonage": {"chargenmorph_compiler", "daupdater"},
        "reddeadredemption2": {"rdr2_save_editor", "lml_mod_manager_ui"},
    }
    assert {tool.id for tool in tools.tools} == expected_tools_by_domain.get(domain, set())

    troubleshooting = troubleshooting_engine.load_config(domain)
    bundled_workflow = troubleshooting_engine.bundled_dir / domain / "troubleshoot.yaml"
    expected_graph = domain if bundled_workflow.is_file() else "generic"
    assert troubleshooting.game_id == expected_graph
    assert (
        TroubleshootConfig.from_dict(troubleshooting.to_dict()).to_dict()
        == troubleshooting.to_dict()
    )
    assert troubleshooting.localized() == troubleshooting


@pytest.mark.parametrize(
    ("domain", "community"),
    [
        ("hollowknightsilksong", "hollow-knight-silksong"),
        ("lethalcompany", "lethal-company"),
        ("subnautica", "subnautica"),
        ("valheim", "valheim"),
        ("vrising", "v-rising"),
        ("riskofrain2", "riskofrain2"),
        ("subnauticabelowzero", "subnautica-below-zero"),
        ("dysonsphereprogram", "dyson-sphere-program"),
        ("repo", "repo"),
        ("contentwarning", "content-warning"),
        ("ultrakill", "ultrakill"),
        ("inscryption", "inscryption"),
        ("cultofthelamb", "cult-of-the-lamb"),
        ("timberborn", "timberborn"),
        ("outward", "outward"),
        ("citiesskylines2", "cities-skylines-ii"),
    ],
)
def test_bepinex_metadata_and_non_deployable_files(domain: str, community: str) -> None:
    plugin = plugin_registry.get_plugin(domain)
    assert plugin.thunderstore_community == community
    assert len(plugin.proxy_overrides) == 1
    rule = plugin.proxy_overrides[0]
    assert (rule.id, rule.target_dll, rule.override_type) == (
        "bepinex",
        "winhttp",
        "native,builtin",
    )
    assert set(rule.probe_patterns) == {"winhttp.dll", "BepInEx/core/BepInEx.dll"}
    onboarding = plugin.framework_onboarding
    assert onboarding.enabled
    assert onboarding.rule_id == rule.id
    assert onboarding.title and onboarding.description
    assert onboarding.docs_url == rule.url and onboarding.docs_url.startswith("https://")

    for name in ("manifest.json", "icon.png", "README.txt", "unrecognized.bin"):
        for can_hardlink in (True, False):
            strategy = plugin.get_deployment_strategy(Path(name), can_hardlink=can_hardlink)
            assert isinstance(strategy, IgnoreStrategy), (domain, name, can_hardlink)


def test_cyberpunk_proxy_overrides_reference_supported_loaders() -> None:
    plugin = plugin_registry.get_plugin("cyberpunk2077")
    assert {
        rule.id: (rule.target_dll, rule.override_type, rule.probe_patterns, rule.nexus_mod_ids)
        for rule in plugin.proxy_overrides
    } == {
        "cet": ("version", "native,builtin", ["bin/x64/version.dll"], ["107"]),
        "red4ext": ("winmm", "native,builtin", ["bin/x64/winmm.dll"], ["2380"]),
        "reshade": ("dxgi", "native,builtin", ["bin/x64/dxgi.dll"], []),
    }
    assert not plugin.framework_onboarding.enabled
    assert plugin.thunderstore_community is None


@pytest.mark.parametrize("domain", ["generic", "cyberpunk2077"])
def test_bundled_troubleshooting_graph_reaches_resolutions(domain: str, tmp_path: Path) -> None:

    config = TroubleshootingEngine(user_dir=tmp_path).load_config(domain)
    assert config.entry_point == "select_symptom"
    entry = config.steps[config.entry_point]
    assert entry.type is TroubleshootNodeType.QUESTION
    if domain == "cyberpunk2077":
        expected_choices = {
            "startup": "startup_error",
            "load_save": "save_test",
            "gameplay": "gameplay_test",
            "mods_broken": "mod_symptom",
        }
    else:
        expected_choices = {
            "crash_startup": "start_bisection",
            "crash_gameplay": "start_bisection",
            "conflict_logic": "start_conflict_bisection",
            "missing_content": "run_deployment_check",
        }
    assert len(entry.options) == len(expected_choices)
    assert {option.id: option.next for option in entry.options} == expected_choices
    expected_preflights = ["staging_integrity", "dependency_check", "conflict_check"]
    if domain == "cyberpunk2077":
        expected_preflights.append("gamelogs_parser")
    assert [check.id for check in config.preflight_checks] == expected_preflights

    transitions = {
        step_id: {
            target
            for target in (
                step.next,
                step.default_next,
                step.on_complete,
                step.fallback_next,
                *(option.next for option in step.options),
                *(condition.next for condition in step.conditions),
            )
            if target
        }
        for step_id, step in config.steps.items()
    }
    resolutions = {
        step_id
        for step_id, step in config.steps.items()
        if step.type is TroubleshootNodeType.RESOLUTION
    }
    assert "show_bisection_resolution" in resolutions

    reachable = set()
    pending = [config.entry_point]
    while pending:
        step_id = pending.pop()
        assert step_id in config.steps
        if step_id not in reachable:
            reachable.add(step_id)
            pending.extend(transitions[step_id] - reachable)
    assert reachable == config.steps.keys()

    can_finish = set(resolutions)
    for _ in config.steps:
        can_finish.update(
            step_id for step_id, targets in transitions.items() if targets & can_finish
        )
    assert can_finish == reachable
    for step_id in resolutions:
        assert config.steps[step_id].actions
        assert not transitions[step_id]


def test_bepinex_bundled_plugins_exe_names_dual_platform() -> None:
    """Verify BepInEx bundled plugins declare both Windows and Linux native executables."""
    hk = plugin_registry.get_plugin("hollowknight")
    assert "hollow_knight.exe" in hk.exe_names
    assert "hollow_knight.x86_64" in hk.exe_names

    silksong = plugin_registry.get_plugin("hollowknightsilksong")
    assert "Hollow Knight Silksong.exe" in silksong.exe_names
    assert "Silksong.exe" in silksong.exe_names
    assert "Hollow Knight Silksong" in silksong.exe_names

    valheim = plugin_registry.get_plugin("valheim")
    assert "valheim.exe" in valheim.exe_names
    assert "valheim.x86_64" in valheim.exe_names


def test_cyberpunk2077_bundled_deploy_order_configuration() -> None:
    plugin = plugin_registry.get_plugin("cyberpunk2077")

    assert plugin is not None
    assert plugin.deploy_order.enabled is True
    assert plugin.deploy_order.strategy == "prefix_rename"
    assert plugin.deploy_order.rule == "first_wins"
    assert plugin.deploy_order.target_patterns == [
        "archive/pc/mod/*.archive",
        "archive/pc/mod/*.xl",
    ]
    assert plugin.deploy_order.prefix_format == "{index:04d}_"
    assert plugin.deploy_order.step_size == 1
    assert plugin.deploy_order.conflicting_order_files == [
        "archive/pc/mod/modlist.txt",
    ]

    # Ensure format_prefix produces expected zero-padded prefixes
    assert plugin.deploy_order.format_prefix(1) == "0001_"
    assert plugin.deploy_order.format_prefix(2) == "0002_"


def test_cyberpunk_tool_provider_identity_does_not_claim_unrelated_package(tmp_path) -> None:
    from dunamodmanager.core.services.tool_config_loader import ToolConfigLoader
    from dunamodmanager.core.services.tool_detection_snapshot import ToolDetectionSnapshot

    presets = ToolConfigLoader(user_dir=tmp_path).load_config("cyberpunk2077").tools
    editor = next(preset for preset in presets if preset.id == "wolvenkit")
    for provider_id, expected in [("2201", True), ("3349", False)]:
        snapshot = ToolDetectionSnapshot(
            "cyberpunk2077",
            (),
            ({"mod_uid": "package", "title": "Utility"},),
            (),
            {"package": provider_id},
            None,
        )
        state = snapshot.state_for(editor)
        assert state.downloaded is expected
        assert not state.registered
        assert not state.runnable


def test_cyberpunk_tool_packages_resolve_distinct_documented_entry_points(
    tmp_path, request
) -> None:
    from dunamodmanager.core.db import DatabaseManager
    from dunamodmanager.core.models.enums import ModSourceType
    from dunamodmanager.core.models.mod_identity import ProviderModReference
    from dunamodmanager.core.services.tool_config_loader import ToolConfigLoader
    from dunamodmanager.core.services.tool_discovery_service import ToolDiscoveryService

    loader = ToolConfigLoader(user_dir=tmp_path / "overrides")
    db = DatabaseManager(tmp_path / "library.sqlite")
    request.addfinalizer(db.close)
    service = ToolDiscoveryService(loader, db)
    for package_name, nexus_id, executables, expected in [
        (
            "WolvenKit",
            "2201",
            ["WolvenKit.exe", "WolvenKit.CLI.exe", "helper.exe"],
            {"WolvenKit.exe": True, "WolvenKit.CLI.exe": False},
        ),
        (
            "SaveEditor",
            "718",
            ["CP2077SaveEditor.exe", "helper.exe"],
            {"CP2077SaveEditor.exe": True},
        ),
        (
            "Archive utility",
            "11126",
            ["red4-conflicts.exe", "helper.exe"],
            {"red4-conflicts.exe": True},
        ),
    ]:
        uid = db.identities.get_or_create(
            ProviderModReference("cyberpunk2077", ModSourceType.NEXUS, nexus_id)
        ).mod_uid
        package = tmp_path / package_name
        package.mkdir()
        for name in executables:
            (package / name).write_bytes(b"MZfixture")
        found = service.discover_tools_in_staging(
            "cyberpunk2077", uid, package_name, package, has_deployable_files=False
        )
        assert {tool.executable_path: tool.auto_register for tool in found} == expected
        assert all(tool.deployment_strategy.value == "isolated" for tool in found)
        if package_name == "WolvenKit":
            (package / "WolvenKit.exe").unlink()
            found = service.discover_tools_in_staging(
                "cyberpunk2077", uid, package_name, package, has_deployable_files=False
            )
            assert [tool.executable_path for tool in found] == ["WolvenKit.CLI.exe"]


def test_cyberpunk_internal_compiler_is_never_a_user_tool(tmp_path, request) -> None:
    from dunamodmanager.core.db import DatabaseManager
    from dunamodmanager.core.models.enums import ModSourceType
    from dunamodmanager.core.models.mod_identity import ProviderModReference
    from dunamodmanager.core.services.tool_config_loader import ToolConfigLoader
    from dunamodmanager.core.services.tool_discovery_service import ToolDiscoveryService

    package = tmp_path / "compiler"
    package.mkdir()
    (package / "scc.exe").write_bytes(b"MZfixture")
    db = DatabaseManager(tmp_path / "library.sqlite")
    request.addfinalizer(db.close)
    service = ToolDiscoveryService(ToolConfigLoader(user_dir=tmp_path / "overrides"), db)
    assert (
        service.discover_tools_in_staging(
            "cyberpunk2077", "", "Compiler", package, has_deployable_files=False
        )
        == []
    )
    (package / "helper.exe").write_bytes(b"MZfixture")
    identity = db.identities.get_or_create(
        ProviderModReference("cyberpunk2077", ModSourceType.NEXUS, "1511")
    )
    assert (
        service.discover_tools_in_staging(
            "cyberpunk2077", identity.mod_uid, "Compiler", package, has_deployable_files=False
        )
        == []
    )


def test_cyberpunk_dlc_discovery_registration_and_deployment_preserve_store_files(
    tmp_path,
    monkeypatch,
    request,
) -> None:
    from dunamodmanager.core.config import config
    from dunamodmanager.core.db import DatabaseManager
    from dunamodmanager.core.services.tool_config_loader import ToolConfigLoader
    from dunamodmanager.core.services.tool_discovery_service import ToolDiscoveryService
    from dunamodmanager.core.services.tool_runner_service import ToolRunnerService
    from dunamodmanager.core.staging import stage_mod

    plugin = plugin_registry.get_plugin("cyberpunk2077")
    root = tmp_path / "game root"
    plugin.deployment_root = root
    executable = root / "tools/redmod/bin/redMod.exe"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"MZstore-owned")
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _: tmp_path / "staging")
    db = DatabaseManager(tmp_path / "library.sqlite")
    request.addfinalizer(db.close)
    loader = ToolConfigLoader(user_dir=tmp_path / "overrides")
    service = ToolDiscoveryService(loader, db)
    found = service.discover_all_staged_tools(plugin.domain_name)
    assert len(found) == 1
    tool = found[0]
    assert tool.tool_id == "game_local_redmod"
    assert tool.mod_uid is None
    assert Path(tool.executable_path) == executable
    assert tool.command_args == "deploy -root={game_dir_windows}"
    snapshot = service.create_detection_snapshot(plugin.domain_name)
    state = service.get_tool_detection_states(plugin.domain_name, snapshot=snapshot)["redmod"]
    assert state.game_local_available and not state.registered
    assert "redmod" in [p.id for p in service.get_uninstalled_recommended_tools(plugin.domain_name)]
    db.tools.save_tool(tool)
    runner = ToolRunnerService()
    request.addfinalizer(runner.close)
    assert runner.resolve_executable_path(tool, root) == executable
    assert db.get_installed_mod_summaries(plugin.domain_name) == []

    staged = tmp_path / "package_00000000-0000-4000-8000-000000000101"
    replacement = staged / "tools/redmod/bin/redMod.exe"
    replacement.parent.mkdir(parents=True)
    replacement.write_bytes(b"MZdownloaded-replacement")
    archive = staged / "mods/test_mod/archives/test.archive"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"archive")
    deployed = stage_mod(staged, root, plugin=plugin)
    assert deployed
    assert (root / archive.relative_to(staged)).read_bytes() == b"archive"
    assert executable.read_bytes() == b"MZstore-owned"
    assert not executable.is_symlink()
    executable.unlink()
    with pytest.raises(FileNotFoundError):
        runner.launch_tool(tool, root, plugin=plugin)
    assert not executable.exists()
    assert (root / archive.relative_to(staged)).read_bytes() == b"archive"


def test_cyberpunk_modded_target_has_required_preparation_and_explicit_game_flag(tmp_path) -> None:
    from dunamodmanager.core.services.game_launcher_service import GameLauncherService

    plugin = plugin_registry.get_plugin("cyberpunk2077")
    plugin.deployment_root = tmp_path
    executable = tmp_path / "bin/x64/Cyberpunk2077.exe"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"MZfixture")
    launcher = GameLauncherService()
    vanilla, path, fallback, _ = launcher.resolve_launch_target(plugin)
    assert vanilla.runner == "steam" and path is None and not fallback
    modded, path, fallback, _ = launcher.resolve_launch_target(plugin, "redmod")
    assert path == executable and not fallback
    assert modded.runner == "proton"
    assert modded.command_args == "-modded"
    assert modded.pre_launch_tools == ["redmod"]
    assert modded.working_dir == "bin/x64"
    executable.unlink()
    with pytest.raises(FileNotFoundError):
        launcher.resolve_launch_target(plugin, "redmod")


@pytest.mark.parametrize("returncode", [0, 17])
def test_cyberpunk_dlc_hook_builds_deploy_command_with_windows_root(
    tmp_path,
    monkeypatch,
    returncode,
    request,
) -> None:
    import shlex
    import threading
    from types import SimpleNamespace

    from dunamodmanager.core.db import DatabaseManager
    from dunamodmanager.core.models.process_execution import ProcessSnapshot, ProcessState
    from dunamodmanager.core.services.game_hook_service import GameHookService, HookExecutionError
    from dunamodmanager.core.services.tool_runner_service import ToolRunnerService

    plugin = plugin_registry.get_plugin("cyberpunk2077")
    root = tmp_path / "library with spaces" / "game root"
    plugin.deployment_root = root
    executable = root / "tools/redmod/bin/redMod.exe"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"MZfixture")
    prefix = tmp_path / "prefix"
    drives = prefix / "dosdevices"
    drives.mkdir(parents=True)
    (drives / "r:").symlink_to(tmp_path)
    monkeypatch.setattr(
        "dunamodmanager.core.services.tool_arguments.find_proton_prefix", lambda *a, **k: prefix
    )
    monkeypatch.setattr(
        "dunamodmanager.core.services.proton.execution.shutil.which",
        lambda name: "/test/protontricks-launch" if name == "protontricks-launch" else None,
    )
    monkeypatch.setattr(ToolRunnerService, "get_tool_log_dir", lambda: tmp_path / "logs")
    db = DatabaseManager(tmp_path / "library.sqlite")
    request.addfinalizer(db.close)
    runner = ToolRunnerService()
    commands = []

    def dispatch(key, app_id, path, cwd, **kwargs):
        commands.append(runner.proton_service.build_proton_command(app_id, path, kwargs["args"]))
        assert cwd == executable.parent
        kwargs["on_state_callback"](
            ProcessSnapshot(
                key,
                ProcessState.EXITED if returncode == 0 else ProcessState.FAILED,
                tmp_path / "log",
                pid=42,
                returncode=returncode,
            )
        )
        return SimpleNamespace(pid=42)

    monkeypatch.setattr(runner.proton_service, "launch_proton_executable", dispatch)
    hooks = GameHookService(db, runner)
    tools = hooks.resolve_required_tools(plugin, ["redmod"])
    assert len(tools) == 1 and tools[0].mod_uid is None
    try:
        if returncode:
            with pytest.raises(HookExecutionError):
                hooks.run(plugin, tools, threading.Event())
        else:
            assert hooks.run(plugin, tools, threading.Event()) == [tools[0].name]
        assert commands == [
            [
                "/test/protontricks-launch",
                "--appid",
                plugin.steam_app_id,
                str(executable),
                "deploy",
                "-root=R:\\library with spaces\\game root",
            ]
        ]
        assert shlex.split(tools[0].command_args) == ["deploy", "-root={game_dir_windows}"]
        assert db.tools.list_tools(plugin.domain_name) == []
        assert executable.read_bytes() == b"MZfixture"
    finally:
        runner.close()


@pytest.mark.parametrize(
    ("choices", "action_type", "target"),
    [
        (("startup", "redscript_error", "review_redscript"), "navigate_view", "game_logs"),
        (("startup", "missing_scripts"), "open_url", None),
        (("startup", "missing_archives", "baseline_fail"), "open_url", None),
        (("startup", "red4ext_incompatible"), "navigate_view", "game_logs"),
        (("load_save", "new_game_starts"), "navigate_view", "game_logs"),
        (("gameplay", "intermittent"), "navigate_view", "game_logs"),
        (("mods_broken", "cet_missing"), "navigate_view", "game_logs"),
        (("mods_broken", "redmod_missing"), "open_url", None),
        (("mods_broken", "content_missing"), "navigate_view", "deployment_health"),
    ],
)
def test_cyberpunk_troubleshooting_answers_offer_relevant_actions(
    tmp_path: Path, choices: tuple[str, ...], action_type: str, target: str | None
) -> None:

    engine = TroubleshootingEngine(user_dir=tmp_path)
    config = engine.load_config("cyberpunk2077")
    context = TroubleshootingContext(game_id=config.game_id, game_path=tmp_path)
    step_id = config.entry_point
    for choice in choices:
        next_step = engine.execute_step(config, step_id, context, user_input=choice).next_step_id
        assert next_step is not None
        step_id = next_step

    result = engine.execute_step(config, step_id, context)
    assert result.is_resolution
    assert result.resolution_title and not result.resolution_title.startswith("i18n:")
    action = result.resolution_actions[0]
    assert action.type == action_type
    assert action.target == target
    assert engine.execute_resolution_action(action, context)["success"]


def test_cyberpunk_startup_routes_a_fresh_compiler_failure_to_script_isolation(
    tmp_path: Path,
) -> None:
    from unittest.mock import MagicMock

    from dunamodmanager.core.services.logging.diagnostic import LogDiagnosticService
    from dunamodmanager.core.services.logging.discovery import LogDiscoveryService

    engine = TroubleshootingEngine(user_dir=tmp_path)
    config = engine.load_config("cyberpunk2077")
    log_path = tmp_path / "framework.log"
    log_path.write_text("[info] Compiler started\n", encoding="utf-8")
    discovery = MagicMock(spec=LogDiscoveryService)
    discovery.discover_logs.return_value = ([log_path], None, [])
    logs = LogDiagnosticService(discovery_service=discovery)
    context = TroubleshootingContext(game_id=config.game_id, game_path=tmp_path, logs=logs)

    preflight = next(check for check in config.preflight_checks if check.tool == "gamelogs_parser")
    assert engine.run_preflight_check(preflight, context)["status"] == "pass"
    log_path.write_text(
        "[warning] scc invocation failed with an error: REDScript compilation has failed\n",
        encoding="utf-8",
    )

    scan = engine.execute_step(config, "analyze_startup_logs", context)
    assert scan.next_step_id is not None
    diagnosis = engine.execute_step(config, scan.next_step_id, context)
    assert diagnosis.next_step_id == "redscript_triage"
    scope = engine.execute_step(
        config, diagnosis.next_step_id, context, user_input="bisect_redscript"
    )
    assert scope.next_step_id is not None
    isolation = engine.execute_step(config, scope.next_step_id, context)
    assert isolation.data["type"] == "bisector"
    assert isolation.data["path_patterns"] == ["*.reds"]
    assert isolation.data["preserve_dependencies"] is True


@pytest.mark.parametrize(
    ("loader_states", "missing", "expect_resolution"),
    [
        (
            {"cet": "missing", "red4ext": "missing"},
            ["version=native,builtin", "winmm=native,builtin"],
            True,
        ),
        ({"cet": "satisfied_steam", "red4ext": "missing"}, ["winmm=native,builtin"], True),
        ({"cet": "satisfied_prefix", "red4ext": "ignored", "reshade": "missing"}, [], False),
        ({}, [], False),
        (None, [], False),
    ],
)
def test_cyberpunk_startup_hook_checks_deployed_proton_loaders(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    loader_states: dict[str, str] | None,
    missing: list[str],
    expect_resolution: bool,
) -> None:
    from dunamodmanager.core.models.enums import OverrideStatus, ProtonPrefixState
    from dunamodmanager.core.services.proton.environment import OverrideEvaluationResult

    engine = TroubleshootingEngine(user_dir=tmp_path)
    config = engine.load_config("cyberpunk2077")
    plugin = plugin_registry.get_plugin(config.game_id)
    context = TroubleshootingContext(game_id=config.game_id, game_path=tmp_path)

    def evaluate_overrides() -> list[OverrideEvaluationResult]:
        if loader_states is None:
            raise PermissionError("Cannot read test DLL settings")
        return [
            OverrideEvaluationResult(
                rule=rule,
                status=OverrideStatus(loader_states[rule.id]),
                prefix_state=ProtonPrefixState.READY,
            )
            for rule in plugin.proxy_overrides
            if rule.id in loader_states
        ]

    monkeypatch.setattr(context.system, "evaluate_game_overrides", evaluate_overrides)
    branch = engine.execute_step(config, "evaluate_startup_logs", context)
    assert branch.next_step_id is not None
    result = engine.execute_step(config, branch.next_step_id, context)
    assert result.is_resolution == expect_resolution
    if expect_resolution:
        assert result.resolution_description is not None
        for rule in plugin.proxy_overrides:
            override = f"{rule.target_dll}={rule.override_type}"
            assert (override in result.resolution_description) == (override in missing)
        assert result.resolution_actions[0].target == "game_logs"
    else:
        assert result.next_step_id == "startup_baseline"


def test_skyrimse_plugin_deploy_order_and_launch_targets(tmp_path: Path) -> None:
    """Verify Skyrim SE uses plugins_txt load order, SKSE64 Proton target, and vanilla fallback."""
    from dunamodmanager.core.services.game_launcher_service import GameLauncherService

    plugin = plugin_registry.get_plugin("skyrimspecialedition")
    assert plugin.steam_app_id == "489830"
    assert plugin.cover_url is None
    assert "SkyrimSE.exe" in plugin.exe_names
    assert "skse64_loader.exe" in plugin.exe_names

    order = plugin.deploy_order
    assert order.enabled is True
    assert order.is_bethesda_strategy is True
    assert order.uses_prefix_rename is False
    assert order.rule == "last_wins"
    assert order.prefix_active_asterisk is True
    assert order.sync_file_timestamps is False
    assert order.light_plugins_supported is True
    assert order.ccc_file_path == "Skyrim.ccc"
    assert order.hardcoded_masters == [
        "Skyrim.esm",
        "Update.esm",
        "Dawnguard.esm",
        "HearthFires.esm",
        "Dragonborn.esm",
    ]
    assert order.is_orderable_path(Path("Data/MyMod.esp")) is True
    assert order.is_orderable_path(Path("Data/MyMod.esl")) is True
    assert order.is_orderable_path(Path("Data/MyMod.esm")) is True
    assert order.is_orderable_path(Path("Data/meshes/sword.nif")) is False

    # Launch target resolution: falls back to vanilla when skse64_loader.exe is absent
    plugin.deployment_root = tmp_path
    launcher = GameLauncherService()
    target, exe_path, used_fallback, _ = launcher.resolve_launch_target(plugin)
    assert target.id == "vanilla"
    assert target.runner == "steam"
    assert exe_path is None
    assert used_fallback is True

    # Once skse64_loader.exe is present, default resolves to SKSE64 Proton target
    loader = tmp_path / "skse64_loader.exe"
    loader.write_bytes(b"MZfixture")
    target_skse, exe_path_skse, used_fallback_skse, _ = launcher.resolve_launch_target(plugin)
    assert target_skse.id == "skse"
    assert target_skse.runner == "proton"
    assert exe_path_skse == loader
    assert used_fallback_skse is False


def test_skyrimse_plugin_deployment_rules_and_proxy_overrides() -> None:
    """Verify Skyrim SE deployment strategies and proxy DLL override definitions."""
    plugin = plugin_registry.get_plugin("skyrimspecialedition")

    # SKSE plugins use hardlink with copy fallback
    skse_plugin_path = Path("Data/SKSE/Plugins/EngineFixes.dll")
    assert isinstance(
        plugin.get_deployment_strategy(skse_plugin_path, can_hardlink=True), HardlinkStrategy
    )
    assert isinstance(
        plugin.get_deployment_strategy(skse_plugin_path, can_hardlink=False), CopyStrategy
    )

    # Standard Data/ assets use hardlink with symlink fallback
    for rel in (
        "Data/MyMod.esp",
        "Data/MyMod.bsa",
        "Data/meshes/actors/hero.nif",
        "skse64_loader.exe",
        "skse64_1_6_1170.dll",
        "d3dx9_42.dll",
        "tbb.dll",
        "enbseries/enbeffect.fx",
    ):
        assert isinstance(
            plugin.get_deployment_strategy(Path(rel), can_hardlink=True), HardlinkStrategy
        ), rel
        assert isinstance(
            plugin.get_deployment_strategy(Path(rel), can_hardlink=False), SymlinkStrategy
        ), rel

    # Ignored packaging and documentation files
    for ignored in ("README.txt", "src/skse64/main.cpp", "fomod/ModuleConfig.xml", "unknown.bin"):
        assert isinstance(
            plugin.get_deployment_strategy(Path(ignored), can_hardlink=True), IgnoreStrategy
        ), ignored

    assert {
        rule.id: (rule.target_dll, rule.override_type, rule.probe_patterns)
        for rule in plugin.proxy_overrides
    } == {
        "engine_fixes": ("d3dx9_42", "native,builtin", ["d3dx9_42.dll"]),
        "enb": ("d3d11", "native,builtin", ["d3d11.dll"]),
        "reshade": ("dxgi", "native,builtin", ["dxgi.dll"]),
    }
    assert not plugin.framework_onboarding.enabled


def test_skyrimse_archive_transforms_elevate_data_and_preserve_root_loaders(
    tmp_path: Path,
) -> None:
    """Verify Skyrim SE Data/ elevation and root loader immunity across common archive layouts."""
    from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine

    plugin = plugin_registry.get_plugin("skyrimspecialedition")
    engine = ArchiveTransformEngine()
    mod_uid = "00000000-0000-4000-8000-000000000201"

    # 1. Flat Data contents at archive root (ESP + meshes + README)
    flat_dir = tmp_path / "flat_mod"
    (flat_dir / "meshes" / "weapons").mkdir(parents=True)
    (flat_dir / "meshes" / "weapons" / "blade.nif").write_bytes(b"nif")
    (flat_dir / "Blade.esp").write_bytes(b"esp")
    (flat_dir / "README.txt").write_text("docs")

    flat_recipe = engine.evaluate_transforms(flat_dir, plugin, mod_uid, "Flat Mod")
    assert flat_recipe is not None
    assert flat_recipe.root_subfolder is None
    assert flat_recipe.folder_mappings == {
        "Blade.esp": "Data",
        "meshes": "Data/meshes",
    }

    # 2. Single SKSE/ folder at root must map to Data/SKSE rather than unwrapping SKSE/
    skse_plugin_dir = tmp_path / "skse_plugin_mod"
    (skse_plugin_dir / "SKSE" / "Plugins").mkdir(parents=True)
    (skse_plugin_dir / "SKSE" / "Plugins" / "CustomPlugin.dll").write_bytes(b"dll")

    skse_plugin_recipe = engine.evaluate_transforms(
        skse_plugin_dir, plugin, mod_uid, "SKSE Plugin Mod"
    )
    assert skse_plugin_recipe is not None
    assert skse_plugin_recipe.root_subfolder is None
    assert skse_plugin_recipe.folder_mappings == {"SKSE": "Data/SKSE"}

    # 3. Single wrapper folder around flat Data contents produces hybrid unwrap + Data/ elevation
    wrapped_flat = tmp_path / "wrapped_flat"
    (wrapped_flat / "MyMod_v1.0" / "textures").mkdir(parents=True)
    (wrapped_flat / "MyMod_v1.0" / "textures" / "tex.dds").write_bytes(b"dds")
    (wrapped_flat / "MyMod_v1.0" / "MyMod.esp").write_bytes(b"esp")

    wrapped_recipe = engine.evaluate_transforms(wrapped_flat, plugin, mod_uid, "Wrapped Mod")
    assert wrapped_recipe is not None
    assert wrapped_recipe.root_subfolder == "MyMod_v1.0"
    assert wrapped_recipe.folder_mappings == {
        "MyMod.esp": "Data",
        "textures": "Data/textures",
    }

    # 4. Wrapped SKSE64 archive unwraps outer folder without elevating into Data/
    skse_archive = tmp_path / "skse_archive"
    (skse_archive / "skse64_2_02_06" / "Data" / "Scripts").mkdir(parents=True)
    (skse_archive / "skse64_2_02_06" / "Data" / "Scripts" / "SKSE.pex").write_bytes(b"pex")
    (skse_archive / "skse64_2_02_06" / "skse64_loader.exe").write_bytes(b"MZ")
    (skse_archive / "skse64_2_02_06" / "skse64_1_6_1170.dll").write_bytes(b"MZ")

    skse_recipe = engine.evaluate_transforms(skse_archive, plugin, mod_uid, "SKSE64")
    assert skse_recipe is not None
    assert skse_recipe.root_subfolder == "skse64_2_02_06"
    assert skse_recipe.folder_mappings == {}

    # 5. Root preloaders (Engine Fixes Part 2) and ENB presets remain at game root
    ef_part2 = tmp_path / "engine_fixes_part2"
    ef_part2.mkdir()
    (ef_part2 / "d3dx9_42.dll").write_bytes(b"MZ")
    (ef_part2 / "tbb.dll").write_bytes(b"MZ")
    assert engine.evaluate_transforms(ef_part2, plugin, mod_uid, "Engine Fixes Part 2") is None

    enb_preset = tmp_path / "enb_preset"
    (enb_preset / "enbseries").mkdir(parents=True)
    (enb_preset / "enbseries" / "enbeffect.fx").write_text("fx")
    (enb_preset / "enbseries.ini").write_text("[GLOBAL]")
    assert engine.evaluate_transforms(enb_preset, plugin, mod_uid, "ENB Preset") is None


def test_all_bundled_non_generic_plugins_follow_packaging_invariants() -> None:
    """Bundled non-generic plugins use local Steam artwork, unique App IDs, and clean defaults."""
    seen_app_ids: set[str] = set()
    for domain in BUNDLED_PLUGIN_DOMAINS:
        bundled = plugin_registry.overlay_loader.load_bundled_raw(domain)
        assert bundled is not None and "custom_icon_path" in bundled, domain
        plugin = plugin_registry.get_plugin(domain)
        assert plugin.cover_url is None, domain
        assert plugin.custom_icon_path is None, domain
        assert plugin.deployment_root is None, domain
        assert plugin.staging_root is None, domain
        if domain == "generic":
            continue
        assert plugin.exe_names, domain
        assert plugin.steam_app_id, domain
        assert plugin.steam_app_id not in seen_app_ids, (domain, plugin.steam_app_id)
        seen_app_ids.add(plugin.steam_app_id)


@pytest.mark.parametrize(
    ("domain", "files", "expected"),
    [
        (
            "slaythespire",
            [
                "Sample.jar",
                "release/Companion.jar",
                "release/ModTheSpire.jar",
                "mods/beta/Beta.jar",
                "desktop-1.0.jar",
                "mts-launcher.jar",
                "README.md",
            ],
            {
                "mods/Sample.jar",
                "mods/Companion.jar",
                "ModTheSpire.jar",
                "mods/beta/Beta.jar",
            },
        ),
        (
            "slaythespire2",
            ["sample.json", "sample.pck", "sample.dll", "README.md", "support/data.bin"],
            {
                "mods/00000000-0000-4000-8000-000000000123/sample.json",
                "mods/00000000-0000-4000-8000-000000000123/sample.pck",
                "mods/00000000-0000-4000-8000-000000000123/sample.dll",
                "mods/00000000-0000-4000-8000-000000000123/support/data.bin",
            },
        ),
        (
            "slaythespire2",
            ["release/Mods/Sample/sample.json", "release/Mods/Sample/sample.pck", "README.md"],
            {"mods/Sample/sample.json", "mods/Sample/sample.pck"},
        ),
        (
            "slaythespire2",
            ["mods/Sample/sample.json", "mods/Sample/sample.dll", "SlayTheSpire2.exe"],
            {"mods/Sample/sample.json", "mods/Sample/sample.dll"},
        ),
        (
            "slaythespire2",
            ["sample.json"],
            {"mods/00000000-0000-4000-8000-000000000123/sample.json"},
        ),
        ("slaythespire2", ["sample.pck", "README.md"], set()),
        (
            "webfishing",
            [
                "GDWeave/mods/Sample.Mod/manifest.json",
                "GDWeave/mods/Sample.Mod/sample.pck",
                "manifest.json",
                "icon.png",
            ],
            {"GDWeave/mods/Sample.Mod/manifest.json", "GDWeave/mods/Sample.Mod/sample.pck"},
        ),
        (
            "webfishing",
            ["Sample.Mod/manifest.json", "Sample.Mod/sample.dll", "README.md"],
            {"GDWeave/mods/Sample.Mod/manifest.json", "GDWeave/mods/Sample.Mod/sample.dll"},
        ),
        (
            "webfishing",
            ["mods/Sample.Mod/manifest.json", "mods/Sample.Mod/sample.pck"],
            {"GDWeave/mods/Sample.Mod/manifest.json", "GDWeave/mods/Sample.Mod/sample.pck"},
        ),
        (
            "webfishing",
            ["release/winmm.dll", "release/GDWeave/core/GDWeave.dll", "release/README.md"],
            {"winmm.dll", "GDWeave/core/GDWeave.dll"},
        ),
        (
            "hades",
            ["release/Content/Mods/Sample/modfile.txt", "release/Content/Mods/Sample/main.lua"],
            {"Content/Mods/Sample/modfile.txt", "Content/Mods/Sample/main.lua"},
        ),
        (
            "hades",
            ["Mods/Sample/modfile.txt", "Mods/Sample/main.lua", "Content/Scripts/base.lua"],
            {
                "Content/Mods/Sample/modfile.txt",
                "Content/Mods/Sample/main.lua",
                "Content/Scripts/base.lua",
            },
        ),
        (
            "hades",
            ["OriginalName/modfile.txt", "OriginalName/assets/patch.sjson", "README.md"],
            {
                "Content/Mods/OriginalName/modfile.txt",
                "Content/Mods/OriginalName/assets/patch.sjson",
            },
        ),
        (
            "hades",
            ["modfile.txt", "main.lua", "scripts/helper.lua", "README.md"],
            {
                "Content/Mods/Sample/modfile.txt",
                "Content/Mods/Sample/main.lua",
                "Content/Mods/Sample/scripts/helper.lua",
            },
        ),
        (
            "hades2",
            ["release/d3d12.dll", "release/ReturnOfModding/plugins/Team-Sample/manifest.json"],
            {"Ship/d3d12.dll", "Ship/ReturnOfModding/plugins/Team-Sample/manifest.json"},
        ),
        (
            "hades2",
            ["Ship/d3d12.dll", "Ship/ReturnOfModding/plugins/Team-Sample/manifest.json"],
            {"Ship/d3d12.dll", "Ship/ReturnOfModding/plugins/Team-Sample/manifest.json"},
        ),
        (
            "hades2",
            ["Team-Sample/manifest.json", "Team-Sample/main.lua"],
            {
                "Ship/ReturnOfModding/plugins/Team-Sample/manifest.json",
                "Ship/ReturnOfModding/plugins/Team-Sample/main.lua",
            },
        ),
        ("hades2", ["manifest.json", "main.lua"], set()),
        ("hades2", ["Content/Mods/Sample/modfile.txt", "Content/Mods/Sample/main.lua"], set()),
    ],
)
def test_bundled_loader_mod_package_routing(
    tmp_path: Path, domain: str, files: list[str], expected: set[str]
) -> None:
    from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine
    from dunamodmanager.core.services.recipe_plan import build_transformation_plan

    plugin = plugin_registry.get_plugin(domain)
    staging_dir = tmp_path / "staging"
    for filename in files:
        path = staging_dir / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    recipe = ArchiveTransformEngine().evaluate_transforms(
        staging_dir, plugin, "00000000-0000-4000-8000-000000000123", "Sample"
    )
    destinations = (
        build_transformation_plan(files, recipe, staging_dir=staging_dir).resulting_files
        if recipe
        else files
    )
    deployed = {
        name
        for name in destinations
        if isinstance(plugin.get_deployment_strategy(Path(name), can_hardlink=False), CopyStrategy)
    }
    assert deployed == expected


@pytest.mark.parametrize("root_dir", ["mods", "MODS"])
def test_slaythespire2_canonical_mods_directory_is_idempotent(
    tmp_path: Path, root_dir: str
) -> None:
    """Already-canonical mods/ and MODS/ archives are not re-transformed."""
    from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine

    plugin = plugin_registry.get_plugin("slaythespire2")
    staging_dir = tmp_path / "staging"
    for rel in [f"{root_dir}/Sample/sample.json", f"{root_dir}/Sample/sample.dll"]:
        path = staging_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    recipe = ArchiveTransformEngine().evaluate_transforms(
        staging_dir, plugin, "00000000-0000-4000-8000-000000000123", "Sample"
    )
    assert recipe is None


def test_slaythespire2_unwraps_wrapped_mods_and_ignores_macosx_junk(tmp_path: Path) -> None:
    """Single-folder wrapped mods/ unwraps cleanly without routing __MACOSX resource forks."""
    from dunamodmanager.core.models.recipe import RecipeType
    from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine
    from dunamodmanager.core.services.recipe_plan import build_transformation_plan

    plugin = plugin_registry.get_plugin("slaythespire2")
    staging_dir = tmp_path / "staging"
    files = [
        "MyDeckMod-1.0.0/mods/MyMod/mod.json",
        "MyDeckMod-1.0.0/mods/MyMod/MyMod.pck",
        "__MACOSX/mods/MyMod/._mod_manifest.json",
        "README.txt",
    ]
    for rel in files:
        path = staging_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    recipe = ArchiveTransformEngine().evaluate_transforms(
        staging_dir, plugin, "00000000-0000-4000-8000-000000000123", "MyDeckMod"
    )
    assert recipe is not None
    assert recipe.auto_transform_id == "unwrap_single_folder"
    assert recipe.recipe_type == RecipeType.FILE_FILTER
    assert recipe.root_subfolder == "MyDeckMod-1.0.0"

    plan = build_transformation_plan(files, recipe, staging_dir=staging_dir)
    deployed = {
        name
        for name in plan.resulting_files
        if isinstance(plugin.get_deployment_strategy(Path(name), can_hardlink=False), CopyStrategy)
    }
    assert deployed == {"mods/MyMod/mod.json", "mods/MyMod/MyMod.pck"}


def test_slaythespire2_competing_multi_variant_mods_returns_none(tmp_path: Path) -> None:
    """Competing multi-variant archives are left untransformed for manual variant selection."""
    from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine

    plugin = plugin_registry.get_plugin("slaythespire2")
    staging_dir = tmp_path / "staging"
    files = [
        "Option A - Standard/mods/Std/mod.json",
        "Option A - Standard/mods/Std/Std.pck",
        "Option B - HardMode/mods/Hard/mod.json",
        "Option B - HardMode/mods/Hard/Hard.pck",
    ]
    for rel in files:
        path = staging_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    recipe = ArchiveTransformEngine().evaluate_transforms(
        staging_dir, plugin, "00000000-0000-4000-8000-000000000123", "MultiVariant"
    )
    assert recipe is None


def test_slaythespire2_repo_junk_does_not_trigger_manifest_routing(tmp_path: Path) -> None:
    """Developer repo junk with nested .json files does not route into mods/."""
    from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine
    from dunamodmanager.core.services.recipe_plan import build_transformation_plan

    plugin = plugin_registry.get_plugin("slaythespire2")
    staging_dir = tmp_path / "staging"
    files = [
        ".git/HEAD",
        ".gitignore",
        ".vscode/settings.json",
        "obj/Debug/temp.pdb",
    ]
    for rel in files:
        path = staging_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    recipe = ArchiveTransformEngine().evaluate_transforms(
        staging_dir, plugin, "00000000-0000-4000-8000-000000000123", "RepoJunk"
    )
    assert recipe is None

    destinations = (
        build_transformation_plan(files, recipe, staging_dir=staging_dir).resulting_files
        if recipe
        else files
    )
    deployed = {
        name
        for name in destinations
        if isinstance(plugin.get_deployment_strategy(Path(name), can_hardlink=False), CopyStrategy)
    }
    assert deployed == set()


def test_slaythespire2_all_transform_rules_are_reachable(tmp_path: Path) -> None:
    """Every declared archive transform rule in slaythespire2 is reachable."""
    from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine

    plugin = plugin_registry.get_plugin("slaythespire2")
    declared_ids = {rule.id for rule in plugin.archive_transforms}
    assert declared_ids == {"slaythespire2_manifest_routing"}

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    (staging_dir / "sample.json").touch()

    recipe = ArchiveTransformEngine().evaluate_transforms(
        staging_dir, plugin, "00000000-0000-4000-8000-000000000123", "Sample"
    )
    assert recipe is not None
    assert recipe.auto_transform_id in declared_ids


@pytest.mark.parametrize("registered", [False, True])
def test_hell2modding_routes_thunderstore_identity(
    tmp_path: Path, isolated_db, registered: bool
) -> None:
    from dunamodmanager.core.models import ModSourceType, ProviderModReference
    from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine
    from dunamodmanager.core.services.recipe_plan import build_transformation_plan

    plugin = plugin_registry.get_plugin("hades2")
    mod_uid = "00000000-0000-4000-8000-000000000123"
    archive = "Test_Team-Sample__Mod-2.1.0.zip"
    if registered:
        identity = isolated_db.identities.get_or_create(
            ProviderModReference(
                plugin.domain_name, ModSourceType.THUNDERSTORE, "Test_Team/Sample__Mod"
            )
        )
        mod_uid = identity.mod_uid
        archive = "renamed.zip"

    files = [
        "manifest.json",
        "plugins/main.lua",
        "plugins/code/helper.lua",
        "plugins_data/assets/example.pkg",
        "config/Example.cfg",
        "icon.png",
    ]
    for filename in files:
        path = tmp_path / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    recipe = ArchiveTransformEngine(isolated_db).evaluate_transforms(
        tmp_path, plugin, mod_uid, "Edited display title", file_name=archive
    )
    assert recipe is not None
    plan = build_transformation_plan(files, recipe, staging_dir=tmp_path)
    assert set(plan.resulting_files) == {
        "Ship/ReturnOfModding/plugins/Test_Team-Sample__Mod/manifest.json",
        "Ship/ReturnOfModding/plugins/Test_Team-Sample__Mod/main.lua",
        "Ship/ReturnOfModding/plugins/Test_Team-Sample__Mod/code/helper.lua",
        "Ship/ReturnOfModding/plugins_data/Test_Team-Sample__Mod/assets/example.pkg",
        "Ship/ReturnOfModding/config/Test_Team-Sample__Mod/Example.cfg",
        "icon.png",
    }


def test_webfishing_recognizes_the_deployed_gdweave_loader(tmp_path: Path) -> None:
    from dunamodmanager.core.services.proton.detector import ProxyDllDetector

    plugin = plugin_registry.get_plugin("webfishing")
    detector = ProxyDllDetector()
    assert plugin.thunderstore_community == "webfishing"
    (rule,) = plugin.proxy_overrides
    assert rule.target_dll == "winmm"
    assert rule.override_type == "native,builtin"
    assert not detector.are_all_probes_present(rule, tmp_path)

    (tmp_path / "winmm.dll").touch()
    assert not detector.are_all_probes_present(rule, tmp_path)

    core = tmp_path / "GDWeave/core"
    core.mkdir(parents=True)
    (core / "GDWeave.dll").touch()
    assert detector.are_all_probes_present(rule, tmp_path)


@pytest.mark.parametrize(
    ("domain", "loader_exe", "asterisk", "mtime", "light", "medium", "default_loader"),
    [
        ("skyrimspecialedition", "skse64_loader.exe", True, False, True, False, True),
        ("fallout4", "f4se_loader.exe", True, False, True, False, True),
        ("starfield", "sfse_loader.exe", True, False, True, True, True),
        ("enderalspecialedition", "skse64_loader.exe", True, False, True, False, True),
        ("newvegas", "nvse_loader.exe", False, True, False, False, True),
        ("fallout3", "fose_loader.exe", False, True, False, False, True),
        ("skyrim", "skse_loader.exe", False, True, False, False, True),
        ("oblivion", "obse_loader.exe", False, True, False, False, False),
    ],
)
def test_bethesda_family_plugins_order_and_loader_fallback(
    tmp_path: Path,
    bundled_plugin_env: tuple[GamePluginRegistry, ToolConfigLoader, TroubleshootingEngine],
    domain: str,
    loader_exe: str,
    asterisk: bool,
    mtime: bool,
    light: bool,
    medium: bool,
    default_loader: bool,
) -> None:
    """Verify Bethesda family plugins configure plugins_txt flags and script-extender fallback."""
    from dataclasses import replace

    from dunamodmanager.core.services.game_launcher_service import GameLauncherService

    registry, _, _ = bundled_plugin_env
    game_dir = tmp_path / domain
    game_dir.mkdir()
    plugin = replace(registry.get_plugin(domain), deployment_root=game_dir)
    order = plugin.deploy_order
    assert order.is_bethesda_strategy is True
    assert order.uses_prefix_rename is False
    assert order.prefix_active_asterisk is asterisk
    assert order.sync_file_timestamps is mtime
    assert order.light_plugins_supported is light
    assert order.medium_plugins_supported is medium
    assert order.hardcoded_masters

    launcher = GameLauncherService()
    if default_loader:
        fallback_target, _, used_fallback, _ = launcher.resolve_launch_target(plugin)
        assert fallback_target.id == "vanilla"
        assert used_fallback is True

        (game_dir / loader_exe).write_bytes(b"MZ")
        loader_target, exe_path, used_fallback_loader, _ = launcher.resolve_launch_target(plugin)
        assert loader_target.runner == "proton"
        assert exe_path == game_dir / loader_exe
        assert used_fallback_loader is False
    else:
        default_target, _, used_default_fallback, _ = launcher.resolve_launch_target(plugin)
        assert default_target.id == "vanilla"
        assert used_default_fallback is False

        with pytest.raises(FileNotFoundError):
            launcher.resolve_launch_target(plugin, target_id="obse")

        (game_dir / loader_exe).write_bytes(b"MZ")
        loader_target, exe_path, used_fallback_loader, _ = launcher.resolve_launch_target(
            plugin, target_id="obse"
        )
        assert loader_target.runner == "proton"
        assert exe_path == game_dir / loader_exe
        assert used_fallback_loader is False


def test_rimworld_uses_a_manifest_for_each_runtime() -> None:
    plugin = plugin_registry.get_plugin("rimworld")
    subpath = "Ludeon Studios/RimWorld by Ludeon Studios/Config/ModsConfig.xml"
    assert plugin.deploy_order.strategy == "xml_manifest"
    assert plugin.deploy_order.native_output_file == f"$XDG_CONFIG_HOME/unity3d/{subpath}"
    assert plugin.deploy_order.proton_output_file == f"%USERPROFILE%/AppData/LocalLow/{subpath}"
    assert plugin.steam_native_depot == "294103"


def test_larian_family_plugins_targets_lsx_and_se_routing(tmp_path: Path) -> None:
    """Verify BG3 LSX manifest + AppData target + SE routing and DOS2 Documents target."""
    from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine

    engine = ArchiveTransformEngine()
    mod_uid = "00000000-0000-4000-8000-000000000202"

    bg3 = plugin_registry.get_plugin("baldursgate3")
    assert bg3.deploy_order.enabled is True
    assert bg3.deploy_order.strategy == "lsx_manifest"
    larian_data = "Larian Studios/Baldur's Gate 3"
    manifest = f"{larian_data}/PlayerProfiles/Public/modsettings.lsx"
    assert bg3.deploy_order.proton_output_file == f"%LOCALAPPDATA%/{manifest}"
    assert bg3.deploy_order.native_output_file == f"$XDG_DATA_HOME/{manifest}"
    pak_rule = bg3.get_deployment_rule(Path("MyMod.pak"))
    assert pak_rule is not None and pak_rule.target_root == "appdata_mods"
    proton_mods = bg3.target_roots[pak_rule.target_root]
    assert proton_mods.proton_path == f"%LOCALAPPDATA%/{larian_data}/Mods"
    assert proton_mods.native_target is not None
    assert bg3.target_roots[proton_mods.native_target].path == f"$XDG_DATA_HOME/{larian_data}/Mods"
    assert bg3.steam_native_depot == "2330359"
    assert any(r.target_dll == "dwrite" for r in bg3.proxy_overrides)

    se_dir = tmp_path / "bg3se"
    se_dir.mkdir()
    (se_dir / "DWrite.dll").write_bytes(b"MZ")
    se_recipe = engine.evaluate_transforms(se_dir, bg3, mod_uid, "BG3SE")
    assert se_recipe is not None
    assert se_recipe.folder_mappings == {"DWrite.dll": "bin"}

    # Canonical root .pak deploys directly without transform.
    canonical_pak_dir = tmp_path / "bg3_canonical"
    canonical_pak_dir.mkdir()
    (canonical_pak_dir / "Sample.pak").write_bytes(b"pak")
    assert engine.evaluate_transforms(canonical_pak_dir, bg3, mod_uid, "Canonical") is None

    # Single wrapper around root .pak unwraps cleanly via unwrap_single_folder.
    single_wrapped_dir = tmp_path / "bg3_single_wrapper"
    (single_wrapped_dir / "MyMod_v1").mkdir(parents=True)
    (single_wrapped_dir / "MyMod_v1" / "Sample.pak").write_bytes(b"pak")
    single_recipe = engine.evaluate_transforms(single_wrapped_dir, bg3, mod_uid, "SingleWrapped")
    assert single_recipe is not None
    assert single_recipe.auto_transform_id == "unwrap_single_folder"
    assert single_recipe.root_subfolder == "MyMod_v1"
    assert single_recipe.folder_mappings == {}

    # Mods/*.pak and single-wrapped Mods/*.pak flatten to root.
    mods_dir = tmp_path / "bg3_mods_folder"
    (mods_dir / "Mods").mkdir(parents=True)
    (mods_dir / "Mods" / "Sample.pak").write_bytes(b"pak")
    mods_recipe = engine.evaluate_transforms(mods_dir, bg3, mod_uid, "ModsFolder")
    assert mods_recipe is not None
    assert mods_recipe.root_subfolder == "Mods"
    assert mods_recipe.folder_mappings == {}

    wrapped_mods_dir = tmp_path / "bg3_wrapped_mods_folder"
    (wrapped_mods_dir / "MyMod_v1" / "Mods").mkdir(parents=True)
    (wrapped_mods_dir / "MyMod_v1" / "Mods" / "Sample.pak").write_bytes(b"pak")
    wrapped_mods_recipe = engine.evaluate_transforms(
        wrapped_mods_dir, bg3, mod_uid, "WrappedModsFolder"
    )
    assert wrapped_mods_recipe is not None
    assert wrapped_mods_recipe.auto_transform_id == "bg3_wrapped_pak_routing"
    assert wrapped_mods_recipe.root_subfolder == "MyMod_v1"
    assert wrapped_mods_recipe.folder_mappings == {"Mods/Sample.pak": "."}

    # Multi-variant non-FOMOD .pak folders must NOT be flattened blindly.
    multi_variant_dir = tmp_path / "bg3_multi_variant"
    (multi_variant_dir / "01 Vanilla Stats").mkdir(parents=True)
    (multi_variant_dir / "01 Vanilla Stats" / "VanillaMod.pak").write_bytes(b"pak")
    (multi_variant_dir / "02 Rebalanced").mkdir(parents=True)
    (multi_variant_dir / "02 Rebalanced" / "RebalancedMod.pak").write_bytes(b"pak")
    assert engine.evaluate_transforms(multi_variant_dir, bg3, mod_uid, "MultiVariant") is None

    dos2 = plugin_registry.get_plugin("divinityoriginalsin2definitiveedition")
    assert dos2.deploy_order.enabled is False
    dos2_pak = dos2.get_deployment_rule(Path("Campaign.pak"))
    assert dos2_pak is not None and dos2_pak.target_root == "documents_mods"
    assert any(r.target_dll == "dxgi" for r in dos2.proxy_overrides)


@pytest.mark.parametrize(
    ("domain", "project_dir", "has_iostore"),
    [
        ("clairobscurexpedition33", "Sandfall", True),
        ("palworld", "Pal", True),
        ("pacificdrive", "PenDriverPro", True),
        ("hogwartslegacy", "Phoenix", True),
        ("blackmythwukong", "b1", True),
        ("stalker2heartofchornobyl", "Stalker2", True),
        ("silenthill22024", "SHProto", True),
        ("liesofp", "LiesofP", False),
        ("manorlords", "ManorLords", True),
        ("finalfantasy7remake", "End", False),
        ("finalfantasy7rebirth", "End", True),
        ("readyornot", "ReadyOrNot", True),
        ("starwarsjedifallenorder", "SwGame", False),
        ("starwarsjedisurvivor", "SwGame", True),
        ("borderlands3", "OakGame", False),
        ("dragonballsparkingzero", "SparkingZERO", True),
        ("stellarblade", "SB", True),
        ("sifu", "Sifu", False),
        ("stray", "Hk_project", False),
        ("codevein", "CodeVein", False),
        ("acecombat7skiesunknown", "Game", False),
        ("mechwarrior5mercs", "MW5Mercs", False),
        ("abioticfactor", "AbioticFactor", True),
        ("satisfactory", "FactoryGame", True),
        ("deeprockgalactic", "FSD", False),
    ],
)
def test_unreal_engine_family_pak_routing_and_iostore_order(
    tmp_path: Path, domain: str, project_dir: str, has_iostore: bool
) -> None:
    """Verify UE4/UE5 plugins route bare paks/IoStore triplets into ~mods/ and order companions."""
    from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine

    plugin = plugin_registry.get_plugin(domain)
    order = plugin.deploy_order
    assert order.uses_prefix_rename is True
    assert order.rule == "last_wins"
    assert order.is_orderable_path(Path(f"{project_dir}/Content/Paks/~mods/Test_P.pak")) is True
    if has_iostore:
        assert (
            order.is_orderable_path(Path(f"{project_dir}/Content/Paks/~mods/Test_P.utoc")) is True
        )
        assert (
            order.is_orderable_path(Path(f"{project_dir}/Content/Paks/~mods/Test_P.ucas")) is True
        )

    staging = tmp_path / domain
    staging.mkdir()
    (staging / "Custom_P.pak").write_bytes(b"pak")
    (staging / "Custom_P.sig").write_bytes(b"sig")

    engine = ArchiveTransformEngine()
    recipe = engine.evaluate_transforms(
        staging, plugin, "00000000-0000-4000-8000-000000000203", "UE Mod"
    )
    assert recipe is not None
    assert recipe.folder_mappings == {
        "Custom_P.pak": f"{project_dir}/Content/Paks/~mods",
        "Custom_P.sig": f"{project_dir}/Content/Paks/~mods",
    }


@pytest.mark.parametrize(
    "domain",
    [
        "residentevil7",
        "residentevil22019",
        "residentevil32020",
        "residentevilvillage",
        "devilmaycry5",
        "residentevil42023",
        "monsterhunterrise",
        "monsterhunterwilds",
        "dragonsdogma2",
    ],
)
def test_re_engine_family_sequential_paks_and_reframework(tmp_path: Path, domain: str) -> None:
    """Verify RE Engine plugins configure sequential paks, REFramework override, and transforms."""
    from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine

    plugin = plugin_registry.get_plugin(domain)
    assert plugin.deploy_order.is_sequential_strategy is True
    expected_fmt = (
        "re_chunk_000.pak.sub_000.pak.patch_{index:03d}.pak"
        if domain == "monsterhunterwilds"
        else "re_chunk_000.pak.patch_{index:03d}.pak"
    )
    assert plugin.deploy_order.sequence_format == expected_fmt
    assert plugin.framework_onboarding.enabled is True
    assert plugin.framework_onboarding.rule_id == "reframework"
    assert any(r.target_dll == "dinput8" for r in plugin.proxy_overrides)

    staging = tmp_path / f"{domain}_lua"
    (staging / "autorun").mkdir(parents=True)
    (staging / "autorun" / "mod.lua").write_text("return true")
    recipe = ArchiveTransformEngine().evaluate_transforms(
        staging, plugin, "00000000-0000-4000-8000-000000000204", "Lua Mod"
    )
    assert recipe is not None
    assert recipe.folder_mappings == {"autorun": "reframework/autorun"}


def test_fromsoftware_manifest_native_and_multitarget_plugins(tmp_path: Path) -> None:
    """Verify FromSoftware, RimWorld, KCD II, Bannerlord, Stardew, ETS2/ATS, Sims 4, and MHW."""
    from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine
    from dunamodmanager.core.services.game_launcher_service import GameLauncherService

    engine = ArchiveTransformEngine()
    mod_uid = "00000000-0000-4000-8000-000000000205"

    # FromSoftware titles fall back to vanilla when loader missing and route parts/ -> mod/
    for domain, expected_target_id, expected_exe in (
        ("darksouls3", "modengine2", "modengine2_launcher.exe"),
        ("eldenring", "modengine2", "modengine2_launcher.exe"),
        ("eldenringnightreign", "me3", "me3-launcher.exe"),
    ):
        plugin = plugin_registry.get_plugin(domain)
        game_dir = tmp_path / f"game_{domain}"
        game_dir.mkdir()
        plugin.deployment_root = game_dir
        target, _, used_fallback, _ = GameLauncherService().resolve_launch_target(plugin)
        assert target.id == "vanilla" and used_fallback is True

        (game_dir / expected_exe).write_bytes(b"MZ")
        resolved, exe_path, used_fb2, _ = GameLauncherService().resolve_launch_target(plugin)
        assert resolved.id == expected_target_id
        assert exe_path == game_dir / expected_exe
        assert used_fb2 is False

        stg = tmp_path / f"stg_{domain}"
        (stg / "parts").mkdir(parents=True)
        (stg / "parts" / "armor.dcx").write_bytes(b"dcx")
        recipe = engine.evaluate_transforms(stg, plugin, mod_uid, "Armor Mod")
        assert recipe is not None and recipe.folder_mappings == {"parts": "mod/parts"}

    # RimWorld: xml_manifest + About/About.xml routing
    rimworld = plugin_registry.get_plugin("rimworld")
    assert rimworld.deploy_order.strategy == "xml_manifest"
    assert rimworld.deploy_order.hardcoded_masters == ["ludeon.rimworld"]
    rw_stg = tmp_path / "rw_mod"
    (rw_stg / "CoolMod" / "About").mkdir(parents=True)
    (rw_stg / "CoolMod" / "About" / "About.xml").write_text("<ModMetaData/>")
    rw_recipe = engine.evaluate_transforms(rw_stg, rimworld, mod_uid, "CoolMod")
    assert rw_recipe is not None and rw_recipe.folder_mappings == {"CoolMod": "Mods/CoolMod"}

    # KCD II: text_lines mod_order.txt + mod.manifest routing
    kcd2 = plugin_registry.get_plugin("kingdomcomedeliverance2")
    assert kcd2.deploy_order.strategy == "text_lines"
    assert kcd2.deploy_order.output_file == "Mods/mod_order.txt"
    kcd_stg = tmp_path / "kcd_mod"
    (kcd_stg / "fast_save").mkdir(parents=True)
    (kcd_stg / "fast_save" / "mod.manifest").write_text("<kcd_mod/>")
    kcd_recipe = engine.evaluate_transforms(kcd_stg, kcd2, mod_uid, "Fast Save")
    assert kcd_recipe is not None and kcd_recipe.folder_mappings == {"fast_save": "Mods/fast_save"}

    # Bannerlord: SubModule.xml routing + Documents Configs target root
    bannerlord = plugin_registry.get_plugin("mountandblade2bannerlord")
    cfg_rule = bannerlord.get_deployment_rule(Path("Configs/ModConfig.xml"))
    assert cfg_rule is not None and cfg_rule.target_root == "documents_root"
    bl_stg = tmp_path / "bl_mod"
    (bl_stg / "Harmony").mkdir(parents=True)
    (bl_stg / "Harmony" / "SubModule.xml").write_text("<Module/>")
    bl_recipe = engine.evaluate_transforms(bl_stg, bannerlord, mod_uid, "Harmony")
    assert bl_recipe is not None and bl_recipe.folder_mappings == {"Harmony": "Modules/Harmony"}

    # Stardew Valley: SMAPI manifest.json routing
    stardew = plugin_registry.get_plugin("stardewvalley")
    sdv_stg = tmp_path / "sdv_mod"
    (sdv_stg / "Automate").mkdir(parents=True)
    (sdv_stg / "Automate" / "manifest.json").write_text("{}")
    sdv_recipe = engine.evaluate_transforms(sdv_stg, stardew, mod_uid, "Automate")
    assert sdv_recipe is not None and sdv_recipe.folder_mappings == {"Automate": "Mods/Automate"}

    # ETS2 & ATS: keep the native target ID and give Proton its own physical root.
    for domain, depot in (("eurotrucksimulator2", "227303"), ("americantrucksimulator", "270883")):
        truck = plugin_registry.get_plugin(domain)
        scs_rule = truck.get_deployment_rule(Path("promods.scs"))
        assert scs_rule is not None and scs_rule.target_root == "user_mods"
        mods = truck.target_roots[scs_rule.target_root]
        assert mods.native_path == f"$XDG_DATA_HOME/{truck.display_name}/mod"
        assert mods.proton_target is not None
        assert truck.target_roots[mods.proton_target].path == (
            f"%USERPROFILE%/Documents/{truck.display_name}/mod"
        )
        assert truck.steam_native_depot == depot

    # The Sims 4: Mods vs Tray target roots
    sims4 = plugin_registry.get_plugin("thesims4")
    pkg_rule = sims4.get_deployment_rule(Path("hair.package"))
    script_rule = sims4.get_deployment_rule(Path("mccc/mc.ts4script"))
    tray_rule = sims4.get_deployment_rule(Path("house.trayitem"))
    assert pkg_rule is not None and pkg_rule.target_root == "documents_mods"
    assert script_rule is not None and script_rule.target_root == "documents_mods"
    assert isinstance(
        sims4.get_deployment_strategy(Path("mccc/mc.ts4script"), can_hardlink=False), CopyStrategy
    )
    assert tray_rule is not None and tray_rule.target_root == "documents_tray"

    # Monster Hunter: World: Stracker's Loader onboarding + nativePC routing
    mhw = plugin_registry.get_plugin("monsterhunterworld")
    assert mhw.framework_onboarding.enabled is True
    assert mhw.framework_onboarding.rule_id == "strackers_loader"
    mhw_stg = tmp_path / "mhw_mod"
    (mhw_stg / "pl" / "f_equip").mkdir(parents=True)
    (mhw_stg / "pl" / "f_equip" / "armor.mod3").write_bytes(b"m3")
    mhw_recipe = engine.evaluate_transforms(mhw_stg, mhw, mod_uid, "Armor")
    assert mhw_recipe is not None and mhw_recipe.folder_mappings == {"pl": "nativePC/pl"}


def test_expanded_hybrid_unity_loader_and_roadmap_plugins(tmp_path: Path) -> None:
    """Verify Oblivion Remastered, SoD2, 7DtD, MelonLoader, UMM, RedLoader, and roadmap titles."""
    from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine

    engine = ArchiveTransformEngine()
    mod_uid = "00000000-0000-4000-8000-000000000206"

    # Oblivion Remastered: hybrid plugins_txt + Data/ & UE5 ~mods/ routing
    obl_rem = plugin_registry.get_plugin("oblivionremastered")
    assert obl_rem.deploy_order.is_bethesda_strategy is True
    assert obl_rem.deploy_order.data_subdir == "OblivionRemastered/Content/Dev/ObvData/Data"
    obl_data_stg = tmp_path / "obl_data"
    (obl_data_stg / "Data").mkdir(parents=True)
    (obl_data_stg / "Data" / "Patch.esp").write_bytes(b"esp")
    obl_data_recipe = engine.evaluate_transforms(obl_data_stg, obl_rem, mod_uid, "Patch")
    assert obl_data_recipe is not None
    assert obl_data_recipe.folder_mappings == {
        "Data": "OblivionRemastered/Content/Dev/ObvData/Data"
    }

    # State of Decay 2: AppData Saved target root for Paks/**
    sod2 = plugin_registry.get_plugin("stateofdecay2")
    sod2_rule = sod2.get_deployment_rule(Path("Paks/Mod.pak"))
    assert sod2_rule is not None and sod2_rule.target_root == "appdata_saved"

    # 7 Days to Die: ModInfo.xml modlets route into Mods/ (not flattened)
    sdtd = plugin_registry.get_plugin("7daystodie")
    modlet_rule = sdtd.get_deployment_rule(Path("Mods/Sample/ModInfo.xml"))
    loader_rule = sdtd.get_deployment_rule(Path("BepInEx/plugins/loader.dll"))
    assert modlet_rule is not None and modlet_rule.target_root == "user_modlets"
    assert loader_rule is not None and loader_rule.target_root == "game_root"
    root = sdtd.target_roots[modlet_rule.target_root]
    assert root.native_path == "$XDG_DATA_HOME/7DaysToDie"
    assert root.proton_target is not None
    assert sdtd.target_roots[root.proton_target].path == "%APPDATA%/7DaysToDie"
    assert sdtd.steam_native_depot == "251578"
    sdtd_stg = tmp_path / "sdtd_mod"
    (sdtd_stg / "BetterUI" / "Config").mkdir(parents=True)
    (sdtd_stg / "BetterUI" / "ModInfo.xml").write_text("<xml/>")
    (sdtd_stg / "BetterUI" / "Config" / "windows.xml").write_text("<windows/>")
    sdtd_recipe = engine.evaluate_transforms(sdtd_stg, sdtd, mod_uid, "BetterUI")
    assert sdtd_recipe is not None and sdtd_recipe.folder_mappings == {"BetterUI": "Mods/BetterUI"}

    # Schedule I & Slime Rancher 2: MelonLoader Plugins/ is not hijacked into BepInEx/plugins
    for domain in ("schedule1", "slimerancher2"):
        ml = plugin_registry.get_plugin(domain)
        assert ml.framework_onboarding.rule_id == "melonloader"
        ml_stg = tmp_path / f"{domain}_ml"
        (ml_stg / "Mods").mkdir(parents=True)
        (ml_stg / "Plugins").mkdir(parents=True)
        (ml_stg / "Mods" / "Core.dll").write_bytes(b"dll")
        (ml_stg / "Plugins" / "Preload.dll").write_bytes(b"dll")
        assert engine.evaluate_transforms(ml_stg, ml, mod_uid, "ML Mod") is None

    # UnityModManager, Blade & Sorcery, Sons of the Forest, Cities: Skylines
    rt = plugin_registry.get_plugin("warhammer40kroguetrader")
    rt_rule = rt.get_deployment_rule(Path("UnityModManager/ToyBox/Info.json"))
    assert rt_rule is not None and rt_rule.target_root == "locallow_mods"
    sotf = plugin_registry.get_plugin("sonsoftheforest")
    assert sotf.thunderstore_community == "sons-of-the-forest"
    assert any(r.target_dll == "version" for r in sotf.proxy_overrides)
    cs1 = plugin_registry.get_plugin("citiesskylines")
    cs1_asset = cs1.get_deployment_rule(Path("Park.crp"))
    assert cs1_asset is not None and cs1_asset.target_root == "addons_assets"
    assert cs1.steam_native_depot == "255713"
    for target, folder in (("addons_mods", "Mods"), ("addons_assets", "Assets")):
        root = cs1.target_roots[target]
        subpath = f"Colossal Order/Cities_Skylines/Addons/{folder}"
        assert root.native_path == f"$XDG_DATA_HOME/{subpath}"
        assert root.proton_target is not None
        assert cs1.target_roots[root.proton_target].path == f"%LOCALAPPDATA%/{subpath}"

    # Dying Light 2: G8 sequential data{index}.pak
    dl2 = plugin_registry.get_plugin("dyinglight2")
    assert dl2.deploy_order.is_sequential_strategy is True
    assert dl2.deploy_order.sequence_format == "data{index}.pak"

    # The Witcher 3: mod* -> mods/ and dlc* -> dlc/
    w3 = plugin_registry.get_plugin("witcher3")
    w3_stg = tmp_path / "w3_mod"
    (w3_stg / "modFastTravel" / "content").mkdir(parents=True)
    (w3_stg / "modFastTravel" / "content" / "blob0.bundle").write_bytes(b"b")
    w3_recipe = engine.evaluate_transforms(w3_stg, w3, mod_uid, "FastTravel")
    assert w3_recipe is not None
    assert w3_recipe.folder_mappings == {"modFastTravel": "mods/modFastTravel"}

    # Kingdom Come: Deliverance (I): text_lines Mods/mod_order.txt
    kcd1 = plugin_registry.get_plugin("kingdomcomedeliverance")
    assert kcd1.deploy_order.strategy == "text_lines"
    assert kcd1.deploy_order.output_file == "Mods/mod_order.txt"

    # Dragon Age: Origins: Documents override target root
    dao = plugin_registry.get_plugin("dragonage")
    dao_rule = dao.get_deployment_rule(Path("override/item.uti"))
    assert dao_rule is not None and dao_rule.target_root == "documents_override"


def test_existing_plugins_copy_fallbacks_transforms_and_ignores(tmp_path: Path) -> None:
    """Verify upgraded generic, Cyberpunk 2077, Hollow Knight, and Silksong behaviors."""
    from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine

    engine = ArchiveTransformEngine()
    mod_uid = "00000000-0000-4000-8000-000000000301"

    generic = plugin_registry.get_plugin("generic")
    for ignored_name in ("nested.zip", "nested.7z", "nested.rar", "dir/.DS_Store", "__MACOSX/x"):
        assert isinstance(generic.get_deployment_strategy(Path(ignored_name)), IgnoreStrategy)
    assert isinstance(generic.get_deployment_strategy(Path("mods/my_file.bin")), HardlinkStrategy)

    cp = plugin_registry.get_plugin("cyberpunk2077")
    redmod_target = next(t for t in cp.launch_targets if t.id == "redmod")
    assert redmod_target.requires_steam is True
    for cp_copy in (
        "bin/x64/ReShade.ini",
        "bin/x64/ReShadePreset.ini",
        "bin/x64/ReShade64.json",
        "bin/x64/plugins/cyber_engine_tweaks/mods/foo/init.lua",
        "red4ext/plugins/example/example.dll",
    ):
        assert isinstance(
            cp.get_deployment_strategy(Path(cp_copy), can_hardlink=False), CopyStrategy
        )
    cet_stg = tmp_path / "cp_cet"
    cet_stg.mkdir()
    (cet_stg / "init.lua").write_text("-- cet mod")
    cet_recipe = engine.evaluate_transforms(cet_stg, cp, mod_uid, "Quick CET")
    assert cet_recipe is not None
    assert cet_recipe.folder_mappings == {
        "init.lua": "bin/x64/plugins/cyber_engine_tweaks/mods/Quick CET"
    }

    hk = plugin_registry.get_plugin("hollowknight")
    assert hk.thunderstore_community is None
    assert any("ModLog.txt" in d for d in hk.mod_log_dirs)
    assert isinstance(
        hk.get_deployment_strategy(Path("hollow_knight_Data/Managed/Mods/Mod.dll"), False),
        CopyStrategy,
    )
    hk_stg = tmp_path / "hk_mod"
    (hk_stg / "Managed" / "Mods").mkdir(parents=True)
    (hk_stg / "Managed" / "Mods" / "CustomKnight.dll").write_bytes(b"dll")
    hk_recipe = engine.evaluate_transforms(hk_stg, hk, mod_uid, "CustomKnight")
    assert hk_recipe is not None
    assert hk_recipe.folder_mappings == {"Managed": "hollow_knight_Data/Managed"}

    ss = plugin_registry.get_plugin("hollowknightsilksong")
    assert "MelonLoader/Latest.log" in ss.mod_log_dirs
    assert isinstance(ss.get_deployment_strategy(Path("dobby.dll"), False), CopyStrategy)
    ss_stg = tmp_path / "ss_ml"
    (ss_stg / "Mods").mkdir(parents=True)
    (ss_stg / "Plugins").mkdir(parents=True)
    (ss_stg / "Mods" / "Core.dll").write_bytes(b"dll")
    (ss_stg / "Plugins" / "Lib.dll").write_bytes(b"dll")
    assert engine.evaluate_transforms(ss_stg, ss, mod_uid, "ML Mod") is None


def test_re_engine_wrapped_pak_and_unreal_logicmods_non_shadowing(tmp_path: Path) -> None:
    """Verify wrapped RE Engine .pak flattening to root and UE LogicMods preservation."""
    from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine

    engine = ArchiveTransformEngine()
    mod_uid = "00000000-0000-4000-8000-000000000302"

    re4 = plugin_registry.get_plugin("residentevil42023")
    re4_stg = tmp_path / "re4_wrapped"
    (re4_stg / "OptionA").mkdir(parents=True)
    (re4_stg / "OptionA" / "patch.pak").write_bytes(b"pak")
    re4_recipe = engine.evaluate_transforms(re4_stg, re4, mod_uid, "Wrapped Pak")
    assert re4_recipe is not None
    assert re4_recipe.auto_transform_id == "unwrap_single_folder"
    assert re4_recipe.root_subfolder == "OptionA"
    assert re4_recipe.folder_mappings == {}

    pal = plugin_registry.get_plugin("palworld")
    pal_stg = tmp_path / "pal_combo"
    (pal_stg / "Bundle" / "Content" / "Paks" / "LogicMods").mkdir(parents=True)
    (pal_stg / "Bundle" / "Content" / "Paks" / "LogicMods" / "BPMod.pak").write_bytes(b"pak")
    pal_recipe = engine.evaluate_transforms(pal_stg, pal, mod_uid, "BP Combo")
    assert pal_recipe is not None
    assert pal_recipe.folder_mappings == {"Content/Paks/LogicMods": "Pal/Content/Paks/LogicMods"}


def test_unity_native_and_hybrid_loader_transforms(tmp_path: Path) -> None:
    """Verify Remix, SRML, Timberborn native, and Wrath Owlcat transforms."""
    from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine

    engine = ArchiveTransformEngine()
    mod_uid = "00000000-0000-4000-8000-000000000303"

    rw = plugin_registry.get_plugin("rainworld")
    rw_stg = tmp_path / "rw_remix"
    (rw_stg / "RemixMod" / "plugins").mkdir(parents=True)
    (rw_stg / "RemixMod" / "modinfo.json").write_text("{}")
    (rw_stg / "RemixMod" / "plugins" / "RemixMod.dll").write_bytes(b"dll")
    rw_recipe = engine.evaluate_transforms(rw_stg, rw, mod_uid, "RemixMod")
    assert rw_recipe is not None
    assert rw_recipe.folder_mappings == {"RemixMod": "RainWorld_Data/StreamingAssets/mods/RemixMod"}

    sr = plugin_registry.get_plugin("slimerancher")
    sr_stg = tmp_path / "sr_srml"
    (sr_stg / "BetterSlimes").mkdir(parents=True)
    (sr_stg / "BetterSlimes" / "modinfo.json").write_text("{}")
    sr_recipe = engine.evaluate_transforms(sr_stg, sr, mod_uid, "BetterSlimes")
    assert sr_recipe is not None
    assert sr_recipe.folder_mappings == {"BetterSlimes": "SRML/Mods/BetterSlimes"}

    tb = plugin_registry.get_plugin("timberborn")
    assert isinstance(tb.get_deployment_strategy(Path("manifest.json")), IgnoreStrategy)
    mods_rule = tb.get_deployment_rule(Path("Mods/DamMod/manifest.json"))
    assert mods_rule is not None and mods_rule.target_root == "documents_mods"
    tb_stg = tmp_path / "tb_native"
    (tb_stg / "DamMod").mkdir(parents=True)
    (tb_stg / "DamMod" / "manifest.json").write_text("{}")
    tb_recipe = engine.evaluate_transforms(tb_stg, tb, mod_uid, "DamMod")
    assert tb_recipe is not None
    assert tb_recipe.folder_mappings == {"DamMod": "Mods/DamMod"}

    wrath = plugin_registry.get_plugin("pathfinderwrathoftherighteous")
    owl_stg = tmp_path / "wrath_owl"
    (owl_stg / "VisualAdj").mkdir(parents=True)
    (owl_stg / "VisualAdj" / "OwlcatModificationManifest.json").write_text("{}")
    owl_recipe = engine.evaluate_transforms(owl_stg, wrath, mod_uid, "VisualAdj")
    assert owl_recipe is not None
    assert owl_recipe.folder_mappings == {"VisualAdj": "Modifications/VisualAdj"}


def test_remediated_non_unity_transforms_and_executables(tmp_path: Path) -> None:
    """Verify BG3, Dying Light 2, The Sims 4, and Dragon Age remediations."""
    from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine

    engine = ArchiveTransformEngine()
    mod_uid = "00000000-0000-4000-8000-000000000304"

    bg3 = plugin_registry.get_plugin("baldursgate3")
    assert "bin/bg3" in bg3.exe_names
    bg3_stg = tmp_path / "bg3_wrapped"
    (bg3_stg / "Nested").mkdir(parents=True)
    (bg3_stg / "Nested" / "Faces.pak").write_bytes(b"pak")
    bg3_recipe = engine.evaluate_transforms(bg3_stg, bg3, mod_uid, "Faces")
    assert bg3_recipe is not None
    assert bg3_recipe.auto_transform_id == "unwrap_single_folder"
    assert bg3_recipe.root_subfolder == "Nested"
    assert bg3_recipe.folder_mappings == {}

    dl2 = plugin_registry.get_plugin("dyinglight2")
    assert "%USERPROFILE%/Documents/Dying Light 2/out/logs" in dl2.game_log_dirs
    dl2_stg = tmp_path / "dl2_nested"
    (dl2_stg / "ModFolder" / "Sub").mkdir(parents=True)
    (dl2_stg / "ModFolder" / "Sub" / "data3.pak").write_bytes(b"pak")
    dl2_recipe = engine.evaluate_transforms(dl2_stg, dl2, mod_uid, "DL2 Pak")
    assert dl2_recipe is not None
    assert dl2_recipe.folder_mappings == {"ModFolder/Sub/data3.pak": "ph/source"}

    sims4 = plugin_registry.get_plugin("thesims4")
    tray_stg = tmp_path / "sims4_tray"
    (tray_stg / "MyHouse" / "Tray").mkdir(parents=True)
    (tray_stg / "MyHouse" / "Tray" / "0x01.trayitem").write_bytes(b"tray")
    tray_recipe = engine.evaluate_transforms(tray_stg, sims4, mod_uid, "MyHouse")
    assert tray_recipe is not None
    assert tray_recipe.folder_mappings == {"MyHouse/Tray/0x01.trayitem": "."}

    script_stg = tmp_path / "sims4_script"
    (script_stg / "Outer" / "Inner").mkdir(parents=True)
    (script_stg / "Outer" / "Inner" / "script.ts4script").write_bytes(b"zip")
    script_recipe = engine.evaluate_transforms(script_stg, sims4, mod_uid, "Deep Script")
    assert script_recipe is not None
    assert script_recipe.folder_mappings == {"Outer/Inner/script.ts4script": "Deep Script"}

    dao = plugin_registry.get_plugin("dragonage")
    assert "bin_ship/DAOrigins.exe" in dao.exe_names
    mor_rule = dao.get_deployment_rule(Path("face.mor"))
    assert mor_rule is not None and mor_rule.target_root == "documents_override"


def test_bundled_tool_presets_discover_tools_and_filter_ignored_binaries(tmp_path: Path) -> None:
    """Verify new tools.yaml presets discover external tools and exclude loaders/installers."""
    from dunamodmanager.core.models.enums import ToolRunnerType
    from dunamodmanager.core.services.tool_config_loader import ToolConfigLoader
    from dunamodmanager.core.services.tool_discovery_service import ToolDiscoveryService

    loader = ToolConfigLoader(user_dir=tmp_path / "user")
    discovery = ToolDiscoveryService(config_loader=loader)

    sse_ignored = tmp_path / "sse_skse"
    sse_ignored.mkdir()
    (sse_ignored / "skse64_loader.exe").write_bytes(b"MZ")
    assert (
        discovery.discover_tools_in_staging(
            "skyrimspecialedition",
            "00000000-0000-4000-8000-000000000310",
            "SKSE64",
            sse_ignored,
            has_deployable_files=True,
        )
        == []
    )

    sse_edit = tmp_path / "sse_edit"
    (sse_edit / "SSEEdit").mkdir(parents=True)
    (sse_edit / "SSEEdit" / "SSEEdit.exe").write_bytes(b"MZ")
    found_sse = discovery.discover_tools_in_staging(
        "skyrimspecialedition",
        "00000000-0000-4000-8000-000000000311",
        "SSEEdit",
        sse_edit,
        has_deployable_files=False,
    )
    assert len(found_sse) == 1
    assert found_sse[0].name == "SSEEdit (SSEEdit)"
    assert found_sse[0].executable_path == "SSEEdit/SSEEdit.exe"
    assert found_sse[0].runner_type == ToolRunnerType.PROTON

    smapi = tmp_path / "smapi"
    (smapi / "internal" / "windows").mkdir(parents=True)
    (smapi / "internal" / "windows" / "SMAPI.Installer.exe").write_bytes(b"MZ")
    assert (
        discovery.discover_tools_in_staging(
            "stardewvalley",
            "00000000-0000-4000-8000-000000000312",
            "SMAPI",
            smapi,
            has_deployable_files=False,
        )
        == []
    )

    blse = tmp_path / "blse"
    (blse / "bin" / "Win64_Shipping_Client").mkdir(parents=True)
    (blse / "bin" / "Win64_Shipping_Client" / "Bannerlord.BLSE.LauncherEx.exe").write_bytes(b"MZ")
    assert (
        discovery.discover_tools_in_staging(
            "mountandblade2bannerlord",
            "00000000-0000-4000-8000-000000000313",
            "BLSE",
            blse,
            has_deployable_files=True,
        )
        == []
    )

    rim_tools = loader.load_config("rimworld").tools
    assert {t.id: t.runner_type for t in rim_tools} == {
        "rimsort_linux": ToolRunnerType.NATIVE,
        "rimsort_windows": ToolRunnerType.PROTON,
    }


def _choose_workflow_answers(
    engine: TroubleshootingEngine, context: TroubleshootingContext, *answers: str
) -> tuple[StepResult, list[str]]:
    workflow = engine.load_config(context.game_id)
    step_id = workflow.entry_point
    findings: list[str] = []

    def follow_diagnostics(current: str) -> str:
        while workflow.steps[current].type in (
            TroubleshootNodeType.ACTION,
            TroubleshootNodeType.BRANCH,
        ):
            diagnostic = engine.execute_step(workflow, current, context)
            findings.extend(diagnostic.findings)
            assert diagnostic.next_step_id
            current = diagnostic.next_step_id
        return current

    for answer in answers:
        step_id = follow_diagnostics(step_id)
        result = engine.execute_step(workflow, step_id, context, user_input=answer)
        assert result.next_step_id
        step_id = result.next_step_id
    step_id = follow_diagnostics(step_id)
    return engine.execute_step(workflow, step_id, context), findings


@pytest.mark.parametrize(
    ("domain", "answers", "view"),
    [
        ("skyrimspecialedition", ("startup", "loader_error"), "game_logs"),
        ("skyrimspecialedition", ("startup", "missing_master"), "deploy_order"),
        ("skyrimspecialedition", ("startup", "preloader_error"), "game_logs"),
        ("skyrimspecialedition", ("save_failure", "new_game_starts"), "deploy_order"),
        ("skyrimspecialedition", ("mods_broken", "animation_broken"), "modding_tools"),
        ("stardewvalley", ("no_loader",), "game_logs"),
        ("stardewvalley", ("skipped_mods",), "deployment_health"),
        ("stardewvalley", ("save_problem", "new_game_starts"), "game_logs"),
        ("stray", ("loader_problem", "loader_missing"), "game_logs"),
        ("blackmythwukong", ("pak_missing",), "deploy_order"),
        ("lethalcompany", ("no_loader", "loader_missing"), "game_logs"),
        ("lethalcompany", ("no_loader", "vanilla_fail"), "game_logs"),
        ("contentwarning", ("plugin_missing",), "dependency_analyzer"),
        ("fallout4", ("missing_master",), "deploy_order"),
        ("starfield", ("save_failure", "new_game_starts"), "deploy_order"),
        ("baldursgate3", ("pak_missing", "pak_proton"), "deploy_order"),
        ("baldursgate3", ("extender_missing", "extender_proton"), "game_logs"),
        ("baldursgate3", ("startup", "clean_fail"), "game_logs"),
        ("baldursgate3", ("save_or_multiplayer",), "deploy_order"),
        ("witcher3", ("startup", "renderer_only"), "game_logs"),
        ("witcher3", ("content_missing",), "deployment_health"),
        ("palworld", ("workshop", "workshop_loader"), "game_logs"),
        ("palworld", ("managed", "pak_missing"), "deploy_order"),
        ("palworld", ("mixed",), "game_logs"),
        ("mountandblade2bannerlord", ("launcher", "steam_works"), "game_logs"),
        ("mountandblade2bannerlord", ("module",), "dependency_analyzer"),
        ("monsterhunterwilds", ("loader",), "game_logs"),
        ("monsterhunterrise", ("plugin",), "deployment_health"),
        ("residentevil42023", ("pak",), "deploy_order"),
        ("riskofrain2", ("no_loader", "loader_missing"), "game_logs"),
    ],
)
def test_bundled_workflow_advice_opens_the_relevant_view(
    domain: str, answers: tuple[str, ...], view: str, tmp_path: Path
) -> None:
    from unittest.mock import Mock

    from dunamodmanager.core.services.logging.diagnostic import LogDiagnosticService
    from dunamodmanager.core.services.logging.discovery import LogDiscoveryService

    discovery = Mock(spec=LogDiscoveryService)
    discovery.discover_logs.return_value = ([], None, [])
    logs = LogDiagnosticService(discovery_service=discovery)
    engine = TroubleshootingEngine(user_dir=tmp_path)
    context = TroubleshootingContext(game_id=domain, game_path=tmp_path, logs=logs)
    result, _ = _choose_workflow_answers(engine, context, *answers)
    assert result.is_resolution
    action = next(action for action in result.resolution_actions if action.target == view)
    assert action.type == "navigate_view"
    assert engine.execute_resolution_action(action, context)["success"]


@pytest.mark.parametrize("log_state", ["matching", "missing", "unreadable"])
def test_skyrim_startup_routes_latest_proton_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, log_state: str
) -> None:
    from dataclasses import replace
    from types import SimpleNamespace

    from dunamodmanager.core.plugins import paths
    from dunamodmanager.core.services.logging.diagnostic import LogDiagnosticService
    from dunamodmanager.core.services.logging.discovery import LogDiscoveryService
    from dunamodmanager.core.services.logging.parser import LogParserEngine

    domain = "skyrimspecialedition"
    game = tmp_path / "game"
    game.mkdir()
    prefix = tmp_path / "pfx"
    folder = prefix / "drive_c/users/steamuser/Documents/My Games/Skyrim Special Edition/SKSE"
    folder.mkdir(parents=True)
    plugin = replace(plugin_registry.get_plugin(domain), deployment_root=game)
    monkeypatch.setattr(paths, "find_proton_prefix", lambda *args, **kwargs: prefix)
    discovery = LogDiscoveryService(
        registry=SimpleNamespace(get_plugin=lambda _: plugin), logs_dir=tmp_path / "logs"
    )
    logs = LogDiagnosticService(discovery_service=discovery)
    engine = TroubleshootingEngine(user_dir=tmp_path / "user")
    context = TroubleshootingContext(game_id=plugin.domain_name, game_path=game, logs=logs)

    log = folder / "skse64_loader.log"
    log.write_text("[error] Failed to load module TestPlugin.dll\n", encoding="utf-8")
    preflight = next(
        check
        for check in engine.load_config(domain).preflight_checks
        if check.tool == "gamelogs_parser"
    )
    assert engine.run_preflight_check(preflight, context)["status"] == "error"
    if log_state == "missing":
        log.unlink()
    elif log_state == "unreadable":

        def deny_read(path: Path, *, tail: bool) -> tuple[bytes, bool]:
            raise PermissionError(path)

        monkeypatch.setattr(LogParserEngine, "_read_bounded", staticmethod(deny_read))

    result, findings = _choose_workflow_answers(engine, context, "startup", "silent_crash")
    if log_state == "matching":
        assert result.is_resolution
        assert any(action.target == "game_logs" for action in result.resolution_actions)
        assert any("Missing DLL / Dependency" in finding for finding in findings)
    else:
        assert result.data["type"] == "question"
        assert {option["id"] for option in result.data["options"]} == {"clean_pass", "clean_fail"}
        assert not findings
        assert context.get_state("crash_signature") is None


def test_skyrim_missing_assets_reports_broken_deployment(tmp_path: Path) -> None:
    data_dir = tmp_path / "Data" / "meshes"
    data_dir.mkdir(parents=True)
    link = data_dir / "test_asset.nif"
    link.symlink_to(tmp_path / "absent_stage_asset")
    engine = TroubleshootingEngine(user_dir=tmp_path / "user")
    context = TroubleshootingContext(game_id="skyrimspecialedition", game_path=tmp_path)
    result, findings = _choose_workflow_answers(engine, context, "mods_broken", "assets_missing")
    assert result.is_resolution
    assert any(action.target == "deployment_health" for action in result.resolution_actions)
    assert findings == ["Broken symlink: Data/meshes/test_asset.nif"]
    assert link.is_symlink()


@pytest.mark.parametrize(
    ("domain", "answers", "mode", "patterns"),
    [
        (
            "skyrimspecialedition",
            ("mods_broken", "dll_repeatable", "requirements_checked"),
            "culprit",
            ["Data/SKSE/Plugins/*.dll", "SKSE/Plugins/*.dll"],
        ),
        ("stardewvalley", ("mod_problem", "repeatable"), "culprit", ["Mods/**", "manifest.json"]),
        ("blackmythwukong", ("gameplay", "repeatable"), "culprit", ["*.pak", "*.utoc", "*.ucas"]),
        ("contentwarning", ("gameplay", "interaction"), "conflict", []),
        ("fallout4", ("conflict",), "conflict", []),
        ("witcher3", ("script_error", "still_fails"), "culprit", ["*.ws"]),
        (
            "mountandblade2bannerlord",
            ("gameplay", "repeatable"),
            "culprit",
            ["Modules/**", "SubModule.xml"],
        ),
        (
            "monsterhunterwilds",
            ("gameplay", "pak_repeatable"),
            "culprit",
            ["*.pak", "*.pak.patch_*"],
        ),
    ],
)
def test_bundled_bisection_retains_dependencies_and_offers_followup(
    domain: str, answers: tuple[str, ...], mode: str, patterns: list[str], tmp_path: Path
) -> None:
    engine = TroubleshootingEngine(user_dir=tmp_path)
    context = TroubleshootingContext(game_id=domain, game_path=tmp_path)
    result, _ = _choose_workflow_answers(engine, context, *answers)
    assert result.data["type"] == "bisector"
    assert result.data["preserve_dependencies"] is True
    assert result.data["exclude_tiers"] == ["core_engine"]
    assert result.data["mode"] == mode
    assert result.data["path_patterns"] == patterns
    assert result.next_step_id
    followup = engine.execute_step(engine.load_config(domain), result.next_step_id, context)
    assert followup.is_resolution
    assert any(action.target == "list" for action in followup.resolution_actions)


@pytest.mark.parametrize("domain", ["skyrim", "valheim", "slimerancher2", "satisfactory"])
def test_other_loader_and_deployment_variants_keep_the_generic_workflow(
    domain: str, tmp_path: Path
) -> None:
    engine = TroubleshootingEngine(user_dir=tmp_path)
    assert engine.load_config(domain) == engine.load_config("generic")


@pytest.mark.parametrize(
    ("domain", "answers", "url_fragment", "other_target"),
    [
        ("baldursgate3", ("pak_missing", "pak_native"), "steam-deck-native-version", None),
        (
            "baldursgate3",
            ("extender_missing", "extender_native"),
            "steam-deck-native-version",
            None,
        ),
        ("palworld", ("workshop", "workshop_missing"), "pocketpairjp", None),
        (
            "palworld",
            ("managed", "repeatable", "managed_test_blocked"),
            "pocketpairjp",
            "game_logs",
        ),
    ],
)
def test_workflow_advice_follows_the_selected_runtime_or_source(
    domain: str,
    answers: tuple[str, ...],
    url_fragment: str,
    other_target: str | None,
    tmp_path: Path,
) -> None:
    from unittest.mock import Mock

    from dunamodmanager.core.services.logging.diagnostic import LogDiagnosticService
    from dunamodmanager.core.services.logging.discovery import LogDiscoveryService

    discovery = Mock(spec=LogDiscoveryService)
    discovery.discover_logs.return_value = ([], None, [])
    context = TroubleshootingContext(
        game_id=domain, game_path=tmp_path, logs=LogDiagnosticService(discovery_service=discovery)
    )
    engine = TroubleshootingEngine(user_dir=tmp_path)
    result, _ = _choose_workflow_answers(engine, context, *answers)
    assert result.is_resolution
    assert any(url_fragment in (action.url or "") for action in result.resolution_actions)
    assert {
        action.target for action in result.resolution_actions if action.type == "navigate_view"
    } == ({other_target} if other_target else set())


@pytest.mark.parametrize(
    ("answers", "tool_id"),
    [
        (("script_error", "needs_merge"), "script_merger"),
        (("menu_missing",), "menu_filelist_updater"),
    ],
)
def test_witcher_tool_advice_matches_a_real_preset(
    answers: tuple[str, ...], tool_id: str, tmp_path: Path
) -> None:
    from dunamodmanager.core.services.tool_config_loader import ToolConfigLoader

    overrides = tmp_path / "overrides"
    engine = TroubleshootingEngine(user_dir=overrides)
    context = TroubleshootingContext(game_id="witcher3", game_path=tmp_path)
    result, _ = _choose_workflow_answers(engine, context, *answers)
    assert result.is_resolution
    action = next(action for action in result.resolution_actions if action.type == "launch_tool")
    assert action.target == tool_id
    preset = next(
        entry
        for entry in ToolConfigLoader(user_dir=overrides).load_config(context.game_id).tools
        if entry.id == tool_id
    )
    assert action.url == preset.get_url(context.game_id)


def test_palworld_log_discovery_finds_both_loader_locations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from dunamodmanager.core.plugins import paths
    from dunamodmanager.core.services.logging.discovery import LogDiscoveryService

    monkeypatch.setattr(paths, "find_proton_prefix", lambda *args, **kwargs: None)
    plugin = replace(plugin_registry.get_plugin("palworld"), deployment_root=tmp_path)
    logs = [
        tmp_path / "Pal/Binaries/Win64/ue4ss/UE4SS.log",
        tmp_path / "Mods/NativeMods/UE4SS/UE4SS.log",
    ]
    for log in logs:
        log.parent.mkdir(parents=True)
        log.write_text("[Error] Test script failed", encoding="utf-8")
    assert set(LogDiscoveryService().scan_candidate_files(plugin)) == {(log, "mod") for log in logs}


@pytest.mark.parametrize(
    ("domain", "preset_id", "executable"),
    [
        ("divinityoriginalsin2definitiveedition", "lslib_converter", "Packed/ConverterApp.exe"),
        ("divinityoriginalsin2definitiveedition", "lslib_divine", "Packed/Tools/Divine.exe"),
        ("americantrucksimulator", "scs_extractor", "scs_extractor.exe"),
        ("eurotrucksimulator2", "scs_extractor", "scs_extractor.exe"),
        ("devilmaycry5", "retool", "REtool.exe"),
        ("residentevil22019", "retool", "REtool.exe"),
        ("residentevil32020", "retool", "REtool.exe"),
    ],
)
def test_archive_tool_presets_match_the_executable_for_manual_registration(
    domain: str, preset_id: str, executable: str, tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    from dunamodmanager.core.db import DatabaseManager
    from dunamodmanager.core.models.enums import ToolDeploymentStrategy, ToolRunnerType
    from dunamodmanager.core.services.tool_config_loader import ToolConfigLoader
    from dunamodmanager.core.services.tool_discovery_service import ToolDiscoveryService

    package = tmp_path / "tool-package"
    entry = package / executable
    entry.parent.mkdir(parents=True)
    entry.write_bytes(b"MZfixture")
    loader = ToolConfigLoader(user_dir=tmp_path / "overrides")
    db = DatabaseManager(tmp_path / "test.db")
    request.addfinalizer(db.close)
    service = ToolDiscoveryService(config_loader=loader, db=db)
    preset = next(tool for tool in loader.load_config(domain).tools if tool.id == preset_id)
    candidates = service.discover_tools_in_directory(domain, package)
    (candidate,) = candidates

    assert Path(candidate.executable_path) == entry
    assert candidate.runner_type is ToolRunnerType.PROTON
    assert candidate.deployment_strategy is ToolDeploymentStrategy.ISOLATED
    assert not candidate.is_pre_launch and not candidate.is_post_launch
    assert not candidate.auto_register
    assert preset.name and preset.description and not preset.description.startswith("i18n:")
    assert db.tools.list_tools(domain) == []
    db.tools.save_tool(candidate)
    assert service.get_preset_registrations(domain, preset_id) == (candidate,)


@pytest.mark.parametrize(
    "domain",
    [
        "valheim",
        "hollowknightsilksong",
        "7daystodie",
        "citiesskylines2",
        "contentwarning",
        "cultofthelamb",
        "dysonsphereprogram",
        "inscryption",
        "lethalcompany",
        "outward",
        "rainworld",
        "repo",
        "riskofrain2",
        "slimerancher",
        "subnautica",
        "subnauticabelowzero",
        "timberborn",
        "ultrakill",
        "vrising",
    ],
)
def test_bepinex_loose_payload_keeps_companions_and_rejects_loaders(tmp_path, domain):
    from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine
    from dunamodmanager.core.services.recipe_plan import build_transformation_plan

    plugin = plugin_registry.get_plugin(domain)
    files = [
        "Sample.dll",
        "Sample.pdb",
        "samplebundle",
        "assets/settings.json",
        "README.md",
        "LICENSE",
    ]
    for name in files:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"payload")
    engine = ArchiveTransformEngine()
    recipe = engine.evaluate_transforms(
        tmp_path, plugin, "00000000-0000-4000-8000-000000000123", "Sample"
    )
    assert recipe is not None
    planned = build_transformation_plan(files, recipe, staging_dir=tmp_path)
    for name in files[:4]:
        assert f"BepInEx/plugins/{name}" in planned.resulting_files
    assert "README.md" in planned.resulting_files and "LICENSE" in planned.resulting_files
    for proxy in ("winhttp.dll", "version.dll", "dxgi.dll", "setup.exe"):
        path = tmp_path / proxy
        path.write_bytes(b"loader")
        assert (
            engine.evaluate_transforms(
                tmp_path, plugin, "00000000-0000-4000-8000-000000000123", "Loader"
            )
            is None
        )
        path.unlink()

    payload = tmp_path / "plugins/Payload.dll"
    payload.parent.mkdir()
    payload.touch()
    (tmp_path / "winhttp.dll").write_bytes(b"loader")
    mixed_files = [*files, "plugins/Payload.dll", "winhttp.dll"]
    mixed_recipe = engine.evaluate_transforms(
        tmp_path, plugin, "00000000-0000-4000-8000-000000000123", "Mixed Package"
    )
    assert mixed_recipe is not None
    mixed_plan = build_transformation_plan(mixed_files, mixed_recipe, staging_dir=tmp_path)
    assert "winhttp.dll" in mixed_plan.resulting_files
    assert "BepInEx/plugins/winhttp.dll" not in mixed_plan.resulting_files
    assert {
        "BepInEx/plugins/Payload.dll",
        "BepInEx/plugins/Sample.dll",
        "BepInEx/plugins/Sample.pdb",
    }.issubset(mixed_plan.resulting_files)


def test_mixed_bepinex_payload_routes_loose_dll_and_preserves_existing_patchers(tmp_path):
    from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine
    from dunamodmanager.core.services.recipe_plan import build_transformation_plan

    files = ["Sample.dll", "BepInEx/patchers/Patcher/Patcher.dll", "samplebundle"]
    for name in files:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    plugin = plugin_registry.get_plugin("riskofrain2")
    recipe = ArchiveTransformEngine().evaluate_transforms(
        tmp_path, plugin, "00000000-0000-4000-8000-000000000123", "Sample"
    )
    assert recipe is not None
    assert recipe.auto_transform_id == "riskofrain2_mixed_plugin_payload"
    plan = build_transformation_plan(files, recipe, staging_dir=tmp_path)
    assert set(plan.resulting_files) == {
        "BepInEx/plugins/Sample.dll",
        "BepInEx/plugins/samplebundle",
        "BepInEx/patchers/Patcher/Patcher.dll",
    }


def test_riskofrain2_archive_transform_rules_are_all_reachable(tmp_path):
    from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine

    plugin = plugin_registry.get_plugin("riskofrain2")
    engine = ArchiveTransformEngine()
    expected_rule_ids = {rule.id for rule in plugin.archive_transforms}
    matched_rule_ids: set[str] = set()

    cases = {
        "subfolder": (
            ["plugins/Sample.dll", "patchers/Patch.dll", "config/sample.cfg"],
            "riskofrain2_bepinex_subfolder_routing",
        ),
        "bare_dll": (
            ["Sample.dll", "samplebundle", "manifest.json", "README.md"],
            "riskofrain2_bare_dll_routing",
        ),
        "mixed_bepinex": (
            ["Sample.dll", "BepInEx/patchers/Patcher/Patcher.dll", "samplebundle"],
            "riskofrain2_mixed_plugin_payload",
        ),
    }

    for case_name, (files, expected_id) in cases.items():
        case_dir = tmp_path / case_name
        for name in files:
            path = case_dir / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        recipe = engine.evaluate_transforms(
            case_dir, plugin, "00000000-0000-4000-8000-000000000123", case_name
        )
        assert recipe is not None
        assert recipe.auto_transform_id == expected_id
        matched_rule_ids.add(recipe.auto_transform_id)

    assert matched_rule_ids == expected_rule_ids


@pytest.mark.parametrize(
    ("domain", "mods_expected_strategy"),
    [
        ("hades", "copy"),
        ("hades2", "ignore"),
    ],
)
def test_hades_direct_content_overrides_deploy_cleanly(
    domain: str, mods_expected_strategy: str
) -> None:
    plugin = plugin_registry.get_plugin(domain)
    assert plugin is not None

    for rel_path, expected_fallback in (
        ("Content/Scripts/UpgradeChoiceLogic.lua", "copy"),
        ("Content/Game/Weapons/PlayerWeapons.sjson", "copy"),
        ("Content/Subtitles/en/Dialogue.csv", "copy"),
        ("Content/Audio/Desktop/Voice.bank", "symlink"),
        ("Content/Packages/GUI.pkg", "symlink"),
        ("Content/Movies/Intro.bk2", "symlink"),
        ("Content/Maps/F_Story01.map_text", "symlink"),
    ):
        rule = plugin.get_deployment_rule(Path(rel_path))
        assert rule is not None, rel_path
        assert rule.strategy == "hardlink", rel_path
        assert rule.fallback == expected_fallback, rel_path

    mods_rule = plugin.get_deployment_rule(Path("Content/Mods/Sample/modfile.txt"))
    assert mods_rule is not None
    assert mods_rule.strategy == mods_expected_strategy


def test_hades2_dual_format_thunderstore_package_is_not_a_legacy_only_mod(tmp_path):
    from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine
    from dunamodmanager.core.services.recipe_plan import build_transformation_plan

    files = ["manifest.json", "main.lua", "modfile.txt", "legacy.lua"]
    for name in files:
        (tmp_path / name).touch()
    plugin = plugin_registry.get_plugin("hades2")
    engine = ArchiveTransformEngine()
    recipe = engine.evaluate_transforms(
        tmp_path,
        plugin,
        "00000000-0000-4000-8000-000000000123",
        "Sample",
        file_name="Team-Sample-1.0.0.zip",
    )
    assert recipe is not None
    plan = build_transformation_plan(files, recipe, staging_dir=tmp_path)
    assert set(plan.resulting_files) == {
        f"Ship/ReturnOfModding/plugins/Team-Sample/{name}" for name in files
    }
    (tmp_path / "manifest.json").unlink()
    assert (
        engine.evaluate_transforms(
            tmp_path, plugin, "00000000-0000-4000-8000-000000000123", "Sample"
        )
        is None
    )


def test_bundled_plugins_use_domains_schema_and_not_deprecated_thunderstore_community() -> None:
    import yaml

    plugins_dir = Path(__file__).parents[1] / "src/dunamodmanager/configs/plugins"
    game_yamls = sorted(plugins_dir.glob("*/game.yaml"))
    assert len(game_yamls) == 100

    yaml_loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    for game_yaml in game_yamls:
        raw = yaml.load(game_yaml.read_text(encoding="utf-8"), Loader=yaml_loader)
        assert "thunderstore_community" not in raw, game_yaml
        assert isinstance(raw.get("domains"), dict), game_yaml
        assert set(raw["domains"].keys()) == {"nexus", "thunderstore"}, game_yaml


def test_bundled_storefront_domain_mappings() -> None:
    riskofrain2 = plugin_registry.get_plugin("riskofrain2")
    assert riskofrain2.nexus_domain is None
    assert riskofrain2.thunderstore_community == "riskofrain2"

    webfishing = plugin_registry.get_plugin("webfishing")
    assert webfishing.nexus_domain is None
    assert webfishing.thunderstore_community == "webfishing"

    palworld = plugin_registry.get_plugin("palworld")
    assert palworld.nexus_domain == "palworld"
    assert palworld.thunderstore_community == "palworld"

    generic = plugin_registry.get_plugin("generic")
    assert generic.nexus_domain is None
    assert generic.thunderstore_community is None


def test_thesims4_package_deployment_guards_and_nested_cc_behavior(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify Sims 4 deploys nested CC/scripts while blocking FOMOD and macOS junk."""
    from dunamodmanager.core.services.staging_recipe_service import StagingRecipeService
    from dunamodmanager.core.staging import stage_mod

    sims4 = plugin_registry.get_plugin("thesims4")
    game_root = tmp_path / "game"
    mods_root = tmp_path / "documents_mods"
    tray_root = tmp_path / "documents_tray"
    for directory in (game_root, mods_root, tray_root):
        directory.mkdir()

    monkeypatch.setattr(
        sims4,
        "resolve_target_roots",
        lambda deployment_root=None: {
            "game_root": game_root,
            "documents_mods": mods_root,
            "documents_tray": tray_root,
        },
    )

    # 1. Explicit ignore rules precede recursive asset globs
    for ignored in (
        "__MACOSX/MyCC/._hair.package",
        "Wrapper/__MACOSX/._hair.package",
        "MyCC/._hair.package",
        "._hair.package",
        "MyCC/.DS_Store",
        "MyCC/Thumbs.db",
        "fomod/ModuleConfig.xml",
        "fomod/preview.package",
        "Wrapper/fomod/preview.package",
    ):
        assert isinstance(sims4.get_deployment_strategy(Path(ignored)), IgnoreStrategy), ignored

    # 2. Single-wrapper CC + __MACOSX/._* junk deploys only the real .package
    mac_mod = tmp_path / "staging" / "thesims4" / "HairCC_00000000-0000-4000-8000-000000000101"
    (mac_mod / "__MACOSX" / "MyCC").mkdir(parents=True)
    (mac_mod / "__MACOSX" / "MyCC" / "._hair.package").write_bytes(b"appledouble")
    (mac_mod / "MyCC").mkdir(parents=True)
    (mac_mod / "MyCC" / "._hair.package").write_bytes(b"appledouble")
    (mac_mod / "MyCC" / "hair.package").write_bytes(b"dbpf-hair")
    (mac_mod / ".DS_Store").write_bytes(b"ds")
    (mac_mod / "README.txt").write_text("notes", encoding="utf-8")

    deployed_mac = stage_mod(mac_mod, game_root, plugin=sims4)
    assert deployed_mac == [mods_root / "MyCC" / "hair.package"]
    assert not (mods_root / "__MACOSX").exists()
    assert not (mods_root / "MyCC" / "._hair.package").exists()

    # 3. Legitimate nested .package CC (multi-subfolder & multi-category) and 0-1 subfolder scripts
    cc_mod = tmp_path / "staging" / "thesims4" / "CreatorPack_00000000-0000-4000-8000-000000000102"
    (cc_mod / "AuthorName" / "Hair").mkdir(parents=True)
    (cc_mod / "AuthorName" / "Hair" / "style.package").write_bytes(b"hair")
    (cc_mod / "Eyes").mkdir(parents=True)
    (cc_mod / "Eyes" / "eyes.package").write_bytes(b"eyes")
    (cc_mod / "MCCC").mkdir(parents=True)
    (cc_mod / "MCCC" / "mc.ts4script").write_bytes(b"script")
    (cc_mod / "root_script.ts4script").write_bytes(b"root-script")

    deployed_cc = stage_mod(cc_mod, game_root, plugin=sims4)
    assert set(deployed_cc) == {
        mods_root / "AuthorName" / "Hair" / "style.package",
        mods_root / "Eyes" / "eyes.package",
        mods_root / "MCCC" / "mc.ts4script",
        mods_root / "root_script.ts4script",
    }

    # 4. Unconfigured FOMOD archive never deploys unselected options
    fomod_mod = tmp_path / "staging" / "thesims4" / "FomodCC_00000000-0000-4000-8000-000000000103"
    (fomod_mod / "fomod").mkdir(parents=True)
    (fomod_mod / "fomod" / "ModuleConfig.xml").write_text("<config/>", encoding="utf-8")
    (fomod_mod / "00 Main").mkdir(parents=True)
    (fomod_mod / "00 Main" / "option.package").write_bytes(b"unselected")

    deployed_unconfigured = stage_mod(fomod_mod, game_root, plugin=sims4)
    assert deployed_unconfigured == []
    assert not (mods_root / "00 Main" / "option.package").exists()

    # Once configured (.dmm_fomod cache replaces raw fomod/), selected payload deploys cleanly
    configured_fomod = (
        tmp_path / "staging" / "thesims4" / "ConfiguredFomod_00000000-0000-4000-8000-000000000104"
    )
    (configured_fomod / ".dmm_fomod").mkdir(parents=True)
    (configured_fomod / ".dmm_fomod" / "ModuleConfig.xml").write_text("<config/>", encoding="utf-8")
    (configured_fomod / "selected.package").write_bytes(b"selected")

    deployed_configured = stage_mod(configured_fomod, game_root, plugin=sims4)
    assert deployed_configured == [mods_root / "selected.package"]

    # 5. Competing multi-variant folders remain discoverable for variant selection
    variant_mod = (
        tmp_path / "staging" / "thesims4" / "Variants_00000000-0000-4000-8000-000000000105"
    )
    (variant_mod / "01 Maxis Match").mkdir(parents=True)
    (variant_mod / "01 Maxis Match" / "style.package").write_bytes(b"mm")
    (variant_mod / "02 Alpha").mkdir(parents=True)
    (variant_mod / "02 Alpha" / "style.package").write_bytes(b"alpha")

    recipe_service = StagingRecipeService.__new__(StagingRecipeService)
    assert recipe_service.detect_variant_folders(variant_mod, game_id="thesims4") == [
        "01 Maxis Match",
        "02 Alpha",
    ]


@pytest.mark.parametrize(
    ("domain", "target_prefix", "rule_id", "asset_rel"),
    [
        ("darksouls3", "mod", "ds3_mod_folder_elevation", "obj/o001000.objbnd.dcx"),
        ("monsterhunterworld", "nativePC", "mhw_nativepc_elevation", "obj/item.mod3"),
        ("sekiro", "mods", "sekiro_mods_folder_elevation", "obj/o001000.objbnd.dcx"),
    ],
)
def test_obj_elevation_ignores_repo_junk_and_deploys_valid_assets(
    tmp_path: Path,
    domain: str,
    target_prefix: str,
    rule_id: str,
    asset_rel: str,
) -> None:
    """Repo junk archives deploy zero files while legitimate obj/ asset mods still elevate."""
    from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine
    from dunamodmanager.core.services.recipe_plan import build_transformation_plan

    plugin = plugin_registry.get_plugin(domain)
    engine = ArchiveTransformEngine()
    mod_uid = "00000000-0000-4000-8000-000000000970"

    # 1. Pure developer repo junk archive (with obj/Debug/temp.pdb) must not trigger elevation
    junk_files = [
        ".git/HEAD",
        ".gitignore",
        ".vscode/settings.json",
        "obj/Debug/temp.pdb",
    ]
    junk_dir = tmp_path / f"junk_{domain}"
    for rel in junk_files:
        p = junk_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("junk", encoding="utf-8")
    (junk_dir / "empty_dir").mkdir()

    assert engine.evaluate_transforms(junk_dir, plugin, mod_uid, "RepoJunk") is None
    for rel in junk_files:
        for candidate in (Path(rel), Path(target_prefix) / rel):
            rule = plugin.get_deployment_rule(candidate)
            assert rule is not None and rule.strategy == "ignore", candidate

    # 2. Even obj/temp.pdb without Debug/ must deploy zero files
    pdb_dir = tmp_path / f"pdb_{domain}"
    pdb_files = [".git/HEAD", ".gitignore", ".vscode/settings.json", "obj/temp.pdb"]
    for rel in pdb_files:
        p = pdb_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("junk", encoding="utf-8")
    pdb_recipe = engine.evaluate_transforms(pdb_dir, plugin, mod_uid, "PdbJunk")
    pdb_paths = (
        build_transformation_plan(pdb_files, pdb_recipe, staging_dir=pdb_dir).resulting_files
        if pdb_recipe is not None
        else pdb_files
    )
    deployed_pdb = [
        rel
        for rel in pdb_paths
        if (r := plugin.get_deployment_rule(Path(rel))) is not None and r.strategy != "ignore"
    ]
    assert deployed_pdb == []

    # 3. Legitimate obj/ asset mod (even alongside stray repo metadata) elevates and deploys
    asset_dir = tmp_path / f"asset_{domain}"
    asset_path = asset_dir / asset_rel
    asset_path.parent.mkdir(parents=True, exist_ok=True)
    asset_path.write_bytes(b"asset")
    for junk in (".git/HEAD", ".gitignore", ".vscode/settings.json"):
        jp = asset_dir / junk
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text("junk", encoding="utf-8")

    recipe = engine.evaluate_transforms(asset_dir, plugin, mod_uid, "ValidObjMod")
    assert recipe is not None
    assert recipe.auto_transform_id == rule_id
    assert recipe.folder_mappings == {"obj": f"{target_prefix}/obj"}

    plan = build_transformation_plan(
        [asset_rel, ".git/HEAD", ".gitignore", ".vscode/settings.json"],
        recipe,
        staging_dir=asset_dir,
    )
    deployed_assets = [
        rel
        for rel in plan.resulting_files
        if (r := plugin.get_deployment_rule(Path(rel))) is not None and r.strategy != "ignore"
    ]
    assert deployed_assets == [f"{target_prefix}/{asset_rel}"]


def test_ats_and_dos2_preserve_multi_variant_folders_and_unwrap_single_wrappers(
    tmp_path: Path,
) -> None:
    """ATS and DOS2 unwrap single wrappers and mod/Mods dirs without flattening multi-variants."""
    from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine
    from dunamodmanager.core.services.recipe_plan import build_transformation_plan

    engine = ArchiveTransformEngine()
    mod_uid = "00000000-0000-4000-8000-000000000971"

    def _stage(name: str, files: list[str]) -> Path:
        root = tmp_path / name
        for rel in files:
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"data")
        return root

    # --- American Truck Simulator ---
    ats = plugin_registry.get_plugin("americantrucksimulator")
    ats_reached: set[str] = set()

    ats_single = _stage("ats_single", ["MyMod_v1/truck.scs", "README.txt"])
    ats_single_recipe = engine.evaluate_transforms(ats_single, ats, mod_uid, "TruckMod")
    assert ats_single_recipe is not None
    assert ats_single_recipe.auto_transform_id == "unwrap_single_folder"
    ats_single_plan = build_transformation_plan(
        ["MyMod_v1/truck.scs", "README.txt"], ats_single_recipe, staging_dir=ats_single
    )
    assert "truck.scs" in ats_single_plan.resulting_files
    assert engine.evaluate_transforms(_stage("ats_canon", ["truck.scs"]), ats, mod_uid, "T") is None

    ats_mod_dir = _stage("ats_mod_dir", ["MyMod/mod/nested_trailer.scs"])
    ats_mod_recipe = engine.evaluate_transforms(ats_mod_dir, ats, mod_uid, "TrailerMod")
    assert ats_mod_recipe is not None
    assert ats_mod_recipe.auto_transform_id == "ats_wrapped_scs_routing"
    ats_reached.add(ats_mod_recipe.auto_transform_id)
    ats_mod_plan = build_transformation_plan(
        ["MyMod/mod/nested_trailer.scs"], ats_mod_recipe, staging_dir=ats_mod_dir
    )
    assert ats_mod_plan.resulting_files == ["nested_trailer.scs"]

    ats_multi = _stage("ats_multi", ["01 Heavy Cargo/heavy.scs", "02 Light Cargo/light.scs"])
    assert engine.evaluate_transforms(ats_multi, ats, mod_uid, "CargoVariants") is None
    assert ats_reached == {r.id for r in ats.archive_transforms}

    # --- Divinity: Original Sin 2 - Definitive Edition ---
    dos2 = plugin_registry.get_plugin("divinityoriginalsin2definitiveedition")
    dos2_reached: set[str] = set()

    dos2_single = _stage("dos2_single", ["MyMod/overhaul.pak", "README.txt"])
    dos2_single_recipe = engine.evaluate_transforms(dos2_single, dos2, mod_uid, "Overhaul")
    assert dos2_single_recipe is not None
    assert dos2_single_recipe.auto_transform_id == "unwrap_single_folder"
    dos2_single_plan = build_transformation_plan(
        ["MyMod/overhaul.pak", "README.txt"], dos2_single_recipe, staging_dir=dos2_single
    )
    assert "overhaul.pak" in dos2_single_plan.resulting_files
    assert (
        engine.evaluate_transforms(_stage("dos2_canon", ["overhaul.pak"]), dos2, mod_uid, "O")
        is None
    )

    dos2_mods = _stage("dos2_mods", ["Wrapper/Mods/GiftBagMod.pak"])
    dos2_mods_recipe = engine.evaluate_transforms(dos2_mods, dos2, mod_uid, "GiftBag")
    assert dos2_mods_recipe is not None
    assert dos2_mods_recipe.auto_transform_id == "dos2_mods_pak_routing"
    dos2_reached.add(dos2_mods_recipe.auto_transform_id)
    dos2_mods_plan = build_transformation_plan(
        ["Wrapper/Mods/GiftBagMod.pak"], dos2_mods_recipe, staging_dir=dos2_mods
    )
    assert dos2_mods_plan.resulting_files == ["GiftBagMod.pak"]

    dos2_se = _stage("dos2_se", ["DXGI.dll", "OsirisExtenderSettings.json"])
    dos2_se_recipe = engine.evaluate_transforms(dos2_se, dos2, mod_uid, "SE")
    assert dos2_se_recipe is not None
    assert dos2_se_recipe.auto_transform_id == "dos2_se_bin_routing"
    dos2_reached.add(dos2_se_recipe.auto_transform_id)

    dos2_multi = _stage("dos2_multi", ["01 Classic/classic.pak", "02 Rebalance/rebalance.pak"])
    assert engine.evaluate_transforms(dos2_multi, dos2, mod_uid, "PakVariants") is None
    assert dos2_reached == {r.id for r in dos2.archive_transforms}


def test_hades_mods_directory_transform_is_idempotent_and_reachable(tmp_path: Path) -> None:
    """Hades Content/Mods/ is idempotent while Mods/, flat, and named rules remain reachable."""
    from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine
    from dunamodmanager.core.services.recipe_plan import build_transformation_plan

    hades = plugin_registry.get_plugin("hades")
    engine = ArchiveTransformEngine()
    mod_uid = "00000000-0000-4000-8000-000000000972"
    reached: set[str] = set()

    def _stage(name: str, files: list[str]) -> Path:
        root = tmp_path / name
        for rel in files:
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x", encoding="utf-8")
        return root

    # Canonical Content/Mods/<Mod>/modfile.txt must be idempotent (no transform)
    canonical = _stage(
        "hades_canonical",
        ["Content/Mods/Sample/modfile.txt", "Content/Mods/Sample/main.lua"],
    )
    assert engine.evaluate_transforms(canonical, hades, mod_uid, "Sample") is None

    # Wrapped canonical release/Content/Mods/ unwraps cleanly and becomes idempotent
    wrapped_files = ["release/Content/Mods/Sample/modfile.txt", "release/Content/Mods/Sample/a.lua"]
    wrapped = _stage("hades_wrapped", wrapped_files)
    wrapped_recipe = engine.evaluate_transforms(wrapped, hades, mod_uid, "Sample")
    assert wrapped_recipe is not None
    assert wrapped_recipe.auto_transform_id == "unwrap_single_folder"
    wrapped_plan = build_transformation_plan(wrapped_files, wrapped_recipe, staging_dir=wrapped)
    assert set(wrapped_plan.resulting_files) == {
        "Content/Mods/Sample/modfile.txt",
        "Content/Mods/Sample/a.lua",
    }

    # Mods/<Mod>/modfile.txt (including inside a single wrapper) hits hades_mods_directory
    mods_files = ["Wrapper/Mods/CoolMod/modfile.txt", "Wrapper/Mods/CoolMod/CoolMod.lua"]
    mods_dir = _stage("hades_mods", mods_files)
    mods_recipe = engine.evaluate_transforms(mods_dir, hades, mod_uid, "CoolMod")
    assert mods_recipe is not None
    assert mods_recipe.auto_transform_id == "hades_mods_directory"
    reached.add(mods_recipe.auto_transform_id)
    mods_plan = build_transformation_plan(mods_files, mods_recipe, staging_dir=mods_dir)
    assert set(mods_plan.resulting_files) == {
        "Content/Mods/CoolMod/modfile.txt",
        "Content/Mods/CoolMod/CoolMod.lua",
    }
    assert (
        engine.evaluate_transforms(
            _stage("hades_mods_rerun", mods_plan.resulting_files), hades, mod_uid, "CoolMod"
        )
        is None
    )

    # Flat modfile.txt hits hades_flat_mod
    flat_dir = _stage("hades_flat", ["modfile.txt", "MyMod.lua"])
    flat_recipe = engine.evaluate_transforms(flat_dir, hades, mod_uid, "SampleMod")
    assert flat_recipe is not None
    assert flat_recipe.auto_transform_id == "hades_flat_mod"
    reached.add(flat_recipe.auto_transform_id)

    # Named subfolder hits hades_named_mods
    named_dir = _stage("hades_named", ["NamedMod/modfile.txt", "NamedMod/init.lua"])
    named_recipe = engine.evaluate_transforms(named_dir, hades, mod_uid, "NamedMod")
    assert named_recipe is not None
    assert named_recipe.auto_transform_id == "hades_named_mods"
    reached.add(named_recipe.auto_transform_id)

    assert reached == {r.id for r in hades.archive_transforms}


def test_bannerlord_flat_module_with_bin_dll_routes_into_modules(tmp_path: Path) -> None:
    """Flat Bannerlord modules with SubModule.xml and bin/ DLLs route into Modules/<ModTitle>/."""
    from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine
    from dunamodmanager.core.services.recipe_plan import build_transformation_plan

    bannerlord = plugin_registry.get_plugin("mountandblade2bannerlord")
    engine = ArchiveTransformEngine()
    mod_uid = "00000000-0000-4000-8000-000000000973"
    reached: set[str] = set()

    def _stage(name: str, files: list[str]) -> Path:
        root = tmp_path / name
        for rel in files:
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"data")
        return root

    flat_files = ["SubModule.xml", "bin/Win64_Shipping_Client/FlatMod.dll", "README.md"]
    flat_dir = _stage("bl_flat", flat_files)
    flat_recipe = engine.evaluate_transforms(flat_dir, bannerlord, mod_uid, "SampleMod")
    assert flat_recipe is not None
    assert flat_recipe.auto_transform_id == "bannerlord_flat_module_routing"
    reached.add(flat_recipe.auto_transform_id)
    flat_plan = build_transformation_plan(flat_files, flat_recipe, staging_dir=flat_dir)
    assert "Modules/SampleMod/SubModule.xml" in flat_plan.resulting_files
    assert "Modules/SampleMod/bin/Win64_Shipping_Client/FlatMod.dll" in flat_plan.resulting_files
    # Re-evaluating the transformed canonical layout must be idempotent
    assert (
        engine.evaluate_transforms(
            _stage("bl_flat_rerun", flat_plan.resulting_files), bannerlord, mod_uid, "SampleMod"
        )
        is None
    )

    # Named module folder with bin/ DLL still preserves its folder name via module_folder_routing
    folder_files = ["Harmony/SubModule.xml", "Harmony/bin/Win64_Shipping_Client/0Harmony.dll"]
    folder_dir = _stage("bl_folder", folder_files)
    folder_recipe = engine.evaluate_transforms(folder_dir, bannerlord, mod_uid, "Harmony")
    assert folder_recipe is not None
    assert folder_recipe.auto_transform_id == "bannerlord_module_folder_routing"
    reached.add(folder_recipe.auto_transform_id)
    folder_plan = build_transformation_plan(folder_files, folder_recipe, staging_dir=folder_dir)
    assert set(folder_plan.resulting_files) == {
        "Modules/Harmony/SubModule.xml",
        "Modules/Harmony/bin/Win64_Shipping_Client/0Harmony.dll",
    }

    assert reached == {r.id for r in bannerlord.archive_transforms}


def test_slaythespire_jar_routing_idempotency_and_multi_variant_protection(tmp_path: Path) -> None:
    """Slay the Spire routing is idempotent on canonical layouts and preserves multi-variants."""
    from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine
    from dunamodmanager.core.services.recipe_plan import build_transformation_plan

    sts = plugin_registry.get_plugin("slaythespire")
    engine = ArchiveTransformEngine()
    mod_uid = "00000000-0000-4000-8000-000000000974"
    reached: set[str] = set()

    def _stage(name: str, files: list[str]) -> Path:
        root = tmp_path / name
        for rel in files:
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"jar")
        return root

    # Canonical layouts must return None (idempotent)
    for label, files in (
        ("sts_canon_full", ["mods/BaseMod.jar", "mods/beta/BetaCard.jar", "ModTheSpire.jar"]),
        ("sts_canon_mods", ["mods/WinRelic.jar", "mods/beta/WinBeta.jar"]),
        ("sts_canon_loader", ["ModTheSpire.jar"]),
    ):
        assert engine.evaluate_transforms(_stage(label, files), sts, mod_uid, "Canon") is None

    # Competing multi-variant archives must return None
    for label, files in (
        (
            "sts_multi_mods",
            ["01 Standard/mods/BalanceStd.jar", "02 Hardcore/mods/BalanceHard.jar", "README.txt"],
        ),
        (
            "sts_multi_bare",
            ["01 Standard/BalanceStd.jar", "02 Hardcore/BalanceHard.jar"],
        ),
    ):
        assert engine.evaluate_transforms(_stage(label, files), sts, mod_uid, "Variants") is None

    # Bare root .jar and single-wrapped .jar route into mods/ and become idempotent
    for label, files in (
        ("sts_bare", ["Sample.jar"]),
        ("sts_wrapped_jar", ["MyMod/Sample.jar"]),
    ):
        staged = _stage(label, files)
        recipe = engine.evaluate_transforms(staged, sts, mod_uid, "Sample")
        assert recipe is not None
        assert recipe.auto_transform_id == "slaythespire_jar_routing"
        reached.add(recipe.auto_transform_id)
        plan = build_transformation_plan(files, recipe, staging_dir=staged)
        assert plan.resulting_files == ["mods/Sample.jar"]
        assert (
            engine.evaluate_transforms(
                _stage(f"{label}_rerun", plan.resulting_files), sts, mod_uid, "Sample"
            )
            is None
        )

    # Single-wrapped bundle with ModTheSpire.jar, loose mod JAR, beta JAR, and excluded vanilla JARs
    bundle_files = [
        "MyBundle/CoolMod.jar",
        "MyBundle/ModTheSpire.jar",
        "MyBundle/mods/beta/BetaMod.jar",
        "MyBundle/desktop-1.0.jar",
        "MyBundle/SlayTheSpire.jar",
    ]
    bundle_dir = _stage("sts_bundle", bundle_files)
    bundle_recipe = engine.evaluate_transforms(bundle_dir, sts, mod_uid, "Bundle")
    assert bundle_recipe is not None
    assert bundle_recipe.auto_transform_id == "slaythespire_jar_routing"
    bundle_plan = build_transformation_plan(bundle_files, bundle_recipe, staging_dir=bundle_dir)
    deployed = {
        rel
        for rel in bundle_plan.resulting_files
        if (r := sts.get_deployment_rule(Path(rel))) is not None and r.strategy != "ignore"
    }
    assert deployed == {"mods/CoolMod.jar", "ModTheSpire.jar", "mods/beta/BetaMod.jar"}
    assert (
        engine.evaluate_transforms(
            _stage("sts_bundle_rerun", sorted(deployed)), sts, mod_uid, "Bundle"
        )
        is None
    )

    # Single-wrapped canonical mods/ with macOS junk unwraps cleanly
    mac_files = [
        "__MACOSX/SpirePack/mods/._Relic.jar",
        ".DS_Store",
        "README.txt",
        "SpirePack/mods/Relic.jar",
    ]
    mac_dir = _stage("sts_mac", mac_files)
    mac_recipe = engine.evaluate_transforms(mac_dir, sts, mod_uid, "Relic")
    assert mac_recipe is not None
    assert mac_recipe.auto_transform_id == "unwrap_single_folder"
    mac_plan = build_transformation_plan(mac_files, mac_recipe, staging_dir=mac_dir)
    assert "mods/Relic.jar" in mac_plan.resulting_files

    assert reached == {r.id for r in sts.archive_transforms}


def test_bundled_troubleshooting_workflows_route_all_steps_and_options(tmp_path: Path) -> None:
    """Every bundled troubleshoot.yaml parses cleanly and targets valid steps/actions."""
    from dunamodmanager.core.troubleshooting.engine import TroubleshootingEngine

    engine = TroubleshootingEngine(user_dir=tmp_path)
    bundled_workflows = sorted(engine.bundled_dir.glob("*/troubleshoot.yaml"))
    assert bundled_workflows, "Expected at least one bundled troubleshooting workflow"

    for workflow_path in bundled_workflows:
        domain = workflow_path.parent.name
        cfg = engine.load_config(domain)
        assert cfg.entry_point in cfg.steps, f"{domain}: entry_point {cfg.entry_point!r} missing"
        for step_id, step in cfg.steps.items():
            for opt in step.options:
                assert opt.next in cfg.steps, (
                    f"{domain}:{step_id} option {opt.id!r} targets unknown step {opt.next!r}"
                )
            for cond in step.conditions:
                next_target = (
                    cond.get("next") if isinstance(cond, dict) else getattr(cond, "next", None)
                )
                if next_target:
                    assert next_target in cfg.steps, (
                        f"{domain}:{step_id} condition targets unknown step {next_target!r}"
                    )
            for attr in ("next", "default_next", "fallback_next", "on_complete"):
                target = getattr(step, attr, None)
                if target:
                    assert target in cfg.steps, (
                        f"{domain}:{step_id}.{attr} targets unknown step {target!r}"
                    )
            if step.type == "resolution":
                assert step.actions, f"{domain}:{step_id} resolution has no actions"
                for action in step.actions:
                    if action.url:
                        assert action.url.startswith("https://")
                    else:
                        assert action.target in {
                            "list",
                            "game_logs",
                            "deployment_health",
                            "deploy_order",
                            "dependency_analyzer",
                            "downloads",
                            "modding_tools",
                            "analytics",
                            "activity_feed",
                            "logs",
                        }
