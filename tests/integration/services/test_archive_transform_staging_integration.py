"""Integration tests for declarative archive transforms in staging pipeline."""

from __future__ import annotations

import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.fomod import FOMODFileInstall
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.models.recipe import RecipeType, StagingRecipe
from dunamodmanager.core.models.tool import Tool
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import (
    ArchiveTransformCondition,
    ArchiveTransformMapping,
    ArchiveTransformRule,
    DeploymentRule,
)
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.mod_service import ModService
from dunamodmanager.core.staging import get_mod_staging_dir


@pytest.fixture
def game_setup(tmp_path: Path, request):
    """Set up an isolated test game plugin and manager instance."""
    domain = "test_game"
    deployment_root = tmp_path / "game_install"
    deployment_root.mkdir(parents=True, exist_ok=True)

    rule = ArchiveTransformRule(
        id="test_pak_rule",
        name="Test Pak Routing",
        description="Routes root .pak into Content/Paks/~mods.",
        unwrap_single_folder=True,
        when=ArchiveTransformCondition(
            has_any=["*.pak"],
            missing_all=["Content/**"],
        ),
        route=[
            ArchiveTransformMapping(match="*.pak", to="Content/Paks/~mods"),
        ],
    )

    plugin = BaseGamePlugin(
        game_id=domain,
        domain_name=domain,
        display_name="Test Game",
        deployment_root=deployment_root,
        archive_transforms=[rule],
        deployment_rules=[
            DeploymentRule(pattern="Content/**", strategy="symlink"),
            DeploymentRule(pattern="**", strategy="ignore"),
        ],
        exe_names=["game.exe"],
    )
    plugin_registry.register(plugin)

    dl_dir = config.get_game_download_dir(domain)
    dl_dir.mkdir(parents=True, exist_ok=True)

    staging_dir = config.get_game_staging_dir(domain)
    staging_dir.mkdir(parents=True, exist_ok=True)

    manager = ModManager()
    request.addfinalizer(manager.close)
    return manager, domain, dl_dir, staging_dir, deployment_root


def test_stage_mod_applies_auto_transform(game_setup):
    """Verify stage_mod creates concrete staging recipe and transforms files on disk."""
    manager, domain, dl_dir, _, _ = game_setup
    parent_1 = _mod_identity(manager.db, domain, "101")
    mod_uid = parent_1
    title = "Test Armor Mod"
    file_name = "test_armor.zip"

    # Create archive with bare root .pak file
    zip_path = dl_dir / file_name
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("armor.pak", "pak binary data")
        zf.writestr("readme.txt", "readme text")

    manager.db.save_mod_metadata(domain, mod_uid, {"name": title, "version": "1.0.0"})
    manager.db.save_local_file(domain, mod_uid, file_name, status=ModStatus.DOWNLOADED)

    replaced = manager.stage_mod(domain, mod_uid, title, file_name)
    assert replaced == []

    # Verify recipe was persisted
    recipe = manager.resolve_staging_recipe(domain, mod_uid, title=title, file_name=file_name)
    assert recipe is not None
    assert recipe.is_auto_transformed is True
    assert recipe.auto_transform_id == "test_pak_rule"
    assert recipe.recipe_type == RecipeType.FOLDER_MAP
    assert recipe.folder_mappings == {"armor.pak": "Content/Paks/~mods"}

    # Verify files on disk
    mod_staging = get_mod_staging_dir(domain, mod_uid, title, file_name=file_name)
    assert (mod_staging / "Content" / "Paks" / "~mods" / "armor.pak").exists()
    assert not (mod_staging / "armor.pak").exists()
    assert (mod_staging / "readme.txt").exists()


def test_fomod_installation_routes_selected_payload_before_enabling(game_setup):
    manager, domain, downloads, _, deployment_root = game_setup
    uid = _mod_identity(manager.db, domain, "401")
    title, filename = "Test Installer Mod", "installer.zip"
    with zipfile.ZipFile(downloads / filename, "w") as archive:
        archive.writestr(
            "fomod/ModuleConfig.xml",
            '<config><requiredInstallFiles><folder source="payload" destination=""/>'
            "</requiredInstallFiles></config>",
        )
        archive.writestr("payload/selected.pak", "selected content")
    manager.db.save_mod_metadata(domain, uid, {"name": title})
    manager.db.save_local_file(domain, uid, filename, status=ModStatus.DOWNLOADED)
    manager.stage_mod(domain, uid, title, filename)
    staged = get_mod_staging_dir(domain, uid, title, file_name=filename)

    ModService.apply_fomod_installation_transaction(
        manager,
        domain,
        uid,
        title,
        filename,
        staged,
        [FOMODFileInstall("payload", "", is_folder=True)],
        fomod_selections={},
    )

    destination = deployment_root / "Content/Paks/~mods/selected.pak"
    assert destination.read_text() == "selected content"
    assert not (staged / "selected.pak").exists()
    saved = manager.resolve_staging_recipe(domain, uid, title=title, file_name=filename)
    assert saved is not None and saved.recipe_type == RecipeType.FOMOD
    assert saved.fomod_selections == {}
    assert not saved.is_auto_transformed
    (staged / "Content/Paks/~mods/selected.pak").unlink()
    assert manager.repair_mod(domain, uid, title)
    assert destination.read_text() == "selected content"


def test_version_update_reevaluation_prunes_stale_recipe(game_setup):
    """Verify version update re-evaluates transforms and prunes recipe when no longer needed."""
    manager, domain, dl_dir, _, _ = game_setup
    parent_1 = _mod_identity(manager.db, domain, "102")
    mod_uid = parent_1
    title = "Test Weapon Mod"
    v1_file = "weapon_v1.zip"
    v2_file = "weapon_v2.zip"

    # v1 has bare .pak
    with zipfile.ZipFile(dl_dir / v1_file, "w") as zf:
        zf.writestr("weapon.pak", "v1 binary")

    manager.db.save_mod_metadata(domain, mod_uid, {"name": title, "version": "1.0"})
    manager.db.save_local_file(domain, mod_uid, v1_file, status=ModStatus.DOWNLOADED)

    manager.stage_mod(domain, mod_uid, title, v1_file)
    recipe_v1 = manager.resolve_staging_recipe(domain, mod_uid, title=title, file_name=v1_file)
    assert recipe_v1 is not None
    assert recipe_v1.is_auto_transformed is True

    # v2 author fixed archive layout into canonical Content/Paks/~mods
    with zipfile.ZipFile(dl_dir / v2_file, "w") as zf:
        zf.writestr("Content/Paks/~mods/weapon.pak", "v2 binary")

    manager.db.save_local_file(domain, mod_uid, v2_file, status=ModStatus.DOWNLOADED)

    manager.stage_mod(domain, mod_uid, title, v2_file)

    # Stale auto-recipe should be pruned because new archive is already canonical
    recipe_v2 = manager.resolve_staging_recipe(domain, mod_uid, title=title, file_name=v2_file)
    assert recipe_v2 is None

    # Files on disk should match v2 canonical layout
    mod_staging = get_mod_staging_dir(domain, mod_uid, title, file_name=v2_file)
    assert (mod_staging / "Content" / "Paks" / "~mods" / "weapon.pak").exists()


def test_opt_out_persistence_prevents_retransform(game_setup):
    """Verify opted-out mods (auto_transform_id='disabled') are not auto-transformed."""
    manager, domain, dl_dir, _, _ = game_setup
    parent_1 = _mod_identity(manager.db, domain, "103")
    mod_uid = parent_1
    title = "Test Vehicle Mod"
    file_name = "vehicle.zip"

    with zipfile.ZipFile(dl_dir / file_name, "w") as zf:
        zf.writestr("vehicle.pak", "vehicle binary")

    manager.db.save_mod_metadata(domain, mod_uid, {"name": title, "version": "1.0"})
    manager.db.save_local_file(domain, mod_uid, file_name, status=ModStatus.DOWNLOADED)

    # User previously opted out
    opt_out_recipe = StagingRecipe(
        game_id=domain,
        mod_uid=mod_uid,
        auto_transform_id=StagingRecipe.AUTO_TRANSFORM_DISABLED,
        source_archive_name=file_name,
    )
    manager.save_staging_recipe(opt_out_recipe)

    manager.stage_mod(domain, mod_uid, title, file_name)

    # Recipe should remain disabled
    persisted = manager.resolve_staging_recipe(domain, mod_uid, title=title, file_name=file_name)
    assert persisted is not None
    assert persisted.is_auto_transform_disabled is True

    # Disk files remain raw
    mod_staging = get_mod_staging_dir(domain, mod_uid, title, file_name=file_name)
    assert (mod_staging / "vehicle.pak").exists()
    assert not (mod_staging / "Content" / "Paks" / "~mods" / "vehicle.pak").exists()


def test_candidate_tool_immunity_skips_auto_transform(game_setup):
    """Verify mods recognized as candidate tools are immune to archive transforms."""
    manager, domain, dl_dir, _, _ = game_setup
    parent_1 = _mod_identity(manager.db, domain, "104")
    mod_uid = parent_1
    title = "Modding Tool"
    file_name = "tool.zip"

    with zipfile.ZipFile(dl_dir / file_name, "w") as zf:
        zf.writestr("tool.pak", "tool binary")
        zf.writestr("tool.exe", "tool executable")

    manager.db.save_mod_metadata(domain, mod_uid, {"name": title, "version": "1.0"})
    manager.db.save_local_file(domain, mod_uid, file_name, status=ModStatus.DOWNLOADED)

    mock_tool = Tool(
        tool_id="test_editor",
        game_id=domain,
        mod_uid=mod_uid,
        name="Modding Tool",
        executable_path="tool.exe",
        auto_register=True,
    )
    with patch.object(
        manager,
        "discover_candidate_tools_for_mod",
        return_value=[mock_tool],
    ):
        manager.stage_mod(domain, mod_uid, title, file_name)

    # No auto-recipe generated
    recipe = manager.resolve_staging_recipe(domain, mod_uid, title=title, file_name=file_name)
    assert recipe is None

    # Disk files untouched
    mod_staging = get_mod_staging_dir(domain, mod_uid, title, file_name=file_name)
    assert (mod_staging / "tool.pak").exists()


def test_enable_mod_applies_auto_transform(game_setup):
    """Verify enable_mod extracts and auto-transforms when mod was not staged yet."""
    manager, domain, dl_dir, _, deployment_root = game_setup
    parent_1 = _mod_identity(manager.db, domain, "105")
    mod_uid = parent_1
    title = "Test Shield Mod"
    file_name = "test_shield.zip"

    # Create archive with bare root .pak file
    zip_path = dl_dir / file_name
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("shield.pak", "pak binary data")

    manager.db.save_mod_metadata(domain, mod_uid, {"name": title, "version": "1.0.0"})
    manager.db.save_local_file(domain, mod_uid, file_name, status=ModStatus.DOWNLOADED)

    replaced = manager.mod_service.enable_mod(domain, mod_uid, title, file_name)
    assert replaced == []
    assert manager.db.get_local_file_status(domain, file_name) == ModStatus.ENABLED

    # Verify recipe was persisted
    recipe = manager.resolve_staging_recipe(domain, mod_uid, title=title, file_name=file_name)
    assert recipe is not None
    assert recipe.is_auto_transformed is True
    assert recipe.auto_transform_id == "test_pak_rule"

    # Verify deployed symlink in deployment_root
    assert (deployment_root / "Content" / "Paks" / "~mods" / "shield.pak").exists()


def test_reevaluate_auto_transformed_mods_updates_eligible_and_protects_manual(game_setup):
    """Re-evaluation updates auto-transformed mods while protecting manual and opt-out recipes."""
    manager, domain, dl_dir, _, _ = game_setup
    plugin = plugin_registry.find_plugin(domain)
    assert plugin is not None

    # 1. Auto-transformed mod (has archive on disk)
    uid_auto = _mod_identity(manager.db, domain, "201")
    auto_file = "auto_mod.zip"
    with zipfile.ZipFile(dl_dir / auto_file, "w") as zf:
        zf.writestr("auto.pak", "auto data")
    manager.db.save_mod_metadata(domain, uid_auto, {"name": "Auto Mod", "version": "1.0"})
    manager.db.save_local_file(domain, uid_auto, auto_file, status=ModStatus.DOWNLOADED)
    manager.db.mods.set_active_file(domain, uid_auto, "Auto Mod", auto_file)
    manager.stage_mod(domain, uid_auto, "Auto Mod", auto_file)

    # 2. Manual recipe mod (must never be touched)
    uid_manual = _mod_identity(manager.db, domain, "202")
    manual_file = "manual_mod.zip"
    with zipfile.ZipFile(dl_dir / manual_file, "w") as zf:
        zf.writestr("manual.pak", "manual data")
    manager.db.save_mod_metadata(domain, uid_manual, {"name": "Manual Mod", "version": "1.0"})
    manager.db.save_local_file(domain, uid_manual, manual_file, status=ModStatus.DOWNLOADED)
    manager.db.mods.set_active_file(domain, uid_manual, "Manual Mod", manual_file)
    manual_recipe = StagingRecipe(
        game_id=domain,
        mod_uid=uid_manual,
        variant_key=StagingRecipe.make_variant_key("Manual Mod", manual_file),
        recipe_type=RecipeType.FOLDER_MAP,
        folder_mappings={"manual.pak": "Content/CustomManual"},
        auto_transform_id=None,
    )
    manager.save_staging_recipe(manual_recipe)
    manager.stage_mod(domain, uid_manual, "Manual Mod", manual_file)

    # 3. Auto-transformed mod whose cached download archive was removed (must skip safely)
    uid_missing_arch = _mod_identity(manager.db, domain, "203")
    missing_file = "gone_mod.zip"
    with zipfile.ZipFile(dl_dir / missing_file, "w") as zf:
        zf.writestr("gone.pak", "gone data")
    manager.db.save_mod_metadata(domain, uid_missing_arch, {"name": "Gone Mod", "version": "1.0"})
    manager.db.save_local_file(domain, uid_missing_arch, missing_file, status=ModStatus.DOWNLOADED)
    manager.db.mods.set_active_file(domain, uid_missing_arch, "Gone Mod", missing_file)
    manager.stage_mod(domain, uid_missing_arch, "Gone Mod", missing_file)
    (dl_dir / missing_file).unlink()

    # Change rule destination from ~mods to ~custom_mods
    plugin.archive_transforms[0].route[0].to = "Content/Paks/~custom_mods"
    plugin_registry.register(plugin)

    summary = manager.staging_recipe_service.reevaluate_auto_transformed_mods(domain)
    assert summary.updated == 1
    assert summary.skipped_manual == 1
    assert summary.skipped_missing_archive == 1
    assert summary.failed == 0

    auto_staging = get_mod_staging_dir(domain, uid_auto, "Auto Mod", file_name=auto_file)
    assert (auto_staging / "Content" / "Paks" / "~custom_mods" / "auto.pak").is_file()

    # Manual recipe untouched
    manual_resolved = manager.resolve_staging_recipe(
        domain, uid_manual, title="Manual Mod", file_name=manual_file
    )
    assert manual_resolved is not None
    assert manual_resolved.folder_mappings == {"manual.pak": "Content/CustomManual"}

    # Disable rule completely -> re-evaluation restores auto mod to pristine & clears auto-recipe
    plugin.archive_transforms[0].enabled = False
    plugin_registry.register(plugin)
    summary2 = manager.staging_recipe_service.reevaluate_auto_transformed_mods(domain)
    assert summary2.updated == 1
    assert (auto_staging / "auto.pak").is_file()
    assert (
        manager.resolve_staging_recipe(domain, uid_auto, title="Auto Mod", file_name=auto_file)
        is None
    )


def test_reevaluate_handles_deployed_opt_out_unconfigured_and_corrupt_archive(game_setup):
    """Re-evaluation updates deployed/unconfigured mods, skips opt-out, and isolates bad zips."""
    manager, domain, dl_dir, _, deployment_root = game_setup
    plugin = plugin_registry.find_plugin(domain)
    assert plugin is not None

    # 1. Enabled / deployed auto-transformed mod
    uid_deployed = _mod_identity(manager.db, domain, "301")
    dep_file = "deployed_mod.zip"
    with zipfile.ZipFile(dl_dir / dep_file, "w") as zf:
        zf.writestr("dep.pak", "deployed pak")
    manager.db.save_mod_metadata(domain, uid_deployed, {"name": "Deployed Mod", "version": "1.0"})
    manager.db.save_local_file(domain, uid_deployed, dep_file, status=ModStatus.DOWNLOADED)
    manager.db.mods.set_active_file(domain, uid_deployed, "Deployed Mod", dep_file)
    manager.mod_service.enable_mod(domain, uid_deployed, "Deployed Mod", dep_file)
    assert (deployment_root / "Content" / "Paks" / "~mods" / "dep.pak").exists()

    # 2. Opted-out mod (AUTO_TRANSFORM_DISABLED) — must never be re-transformed
    uid_optout = _mod_identity(manager.db, domain, "302")
    opt_file = "optout_mod.zip"
    with zipfile.ZipFile(dl_dir / opt_file, "w") as zf:
        zf.writestr("opt.pak", "optout pak")
    manager.db.save_mod_metadata(domain, uid_optout, {"name": "OptOut Mod", "version": "1.0"})
    manager.db.save_local_file(domain, uid_optout, opt_file, status=ModStatus.DOWNLOADED)
    manager.db.mods.set_active_file(domain, uid_optout, "OptOut Mod", opt_file)
    optout_recipe = StagingRecipe(
        game_id=domain,
        mod_uid=uid_optout,
        variant_key=StagingRecipe.make_variant_key("OptOut Mod", opt_file),
        auto_transform_id=StagingRecipe.AUTO_TRANSFORM_DISABLED,
    )
    manager.save_staging_recipe(optout_recipe)
    manager.stage_mod(domain, uid_optout, "OptOut Mod", opt_file)

    # 3. Unconfigured mod (staged before a matching .lua rule existed)
    uid_unconf = _mod_identity(manager.db, domain, "303")
    unconf_file = "unconf_mod.zip"
    with zipfile.ZipFile(dl_dir / unconf_file, "w") as zf:
        zf.writestr("script.lua", "print('hi')")
    manager.db.save_mod_metadata(domain, uid_unconf, {"name": "Unconf Mod", "version": "1.0"})
    manager.db.save_local_file(domain, uid_unconf, unconf_file, status=ModStatus.DOWNLOADED)
    manager.db.mods.set_active_file(domain, uid_unconf, "Unconf Mod", unconf_file)
    manager.stage_mod(domain, uid_unconf, "Unconf Mod", unconf_file)
    assert (
        manager.resolve_staging_recipe(
            domain, uid_unconf, title="Unconf Mod", file_name=unconf_file
        )
        is None
    )

    # 4. Auto-transformed mod whose archive becomes corrupt before re-evaluation
    uid_corrupt = _mod_identity(manager.db, domain, "304")
    corrupt_file = "corrupt_mod.zip"
    with zipfile.ZipFile(dl_dir / corrupt_file, "w") as zf:
        zf.writestr("bad.pak", "good before corruption")
    manager.db.save_mod_metadata(domain, uid_corrupt, {"name": "Corrupt Mod", "version": "1.0"})
    manager.db.save_local_file(domain, uid_corrupt, corrupt_file, status=ModStatus.DOWNLOADED)
    manager.db.mods.set_active_file(domain, uid_corrupt, "Corrupt Mod", corrupt_file)
    manager.stage_mod(domain, uid_corrupt, "Corrupt Mod", corrupt_file)
    (dl_dir / corrupt_file).write_bytes(b"not a valid zip archive")

    # Update pak rule target and add a new lua rule
    plugin.archive_transforms[0].route[0].to = "Content/Paks/~retargeted"
    plugin.archive_transforms.append(
        ArchiveTransformRule(
            id="test_lua_rule",
            name="Test Lua Rule",
            when=ArchiveTransformCondition(has_any=["*.lua"], missing_all=["Content/**"]),
            route=[ArchiveTransformMapping(match="*.lua", to="Content/Scripts")],
        )
    )
    plugin_registry.register(plugin)

    summary = manager.staging_recipe_service.reevaluate_auto_transformed_mods(domain)
    assert summary.updated == 2  # deployed mod + unconfigured lua mod
    assert summary.skipped_manual == 1  # opted-out mod
    assert summary.failed == 1  # corrupt archive

    # Deployed mod's old symlink was cleaned up and new destination deployed
    assert not (deployment_root / "Content" / "Paks" / "~mods" / "dep.pak").exists()
    assert (deployment_root / "Content" / "Paks" / "~retargeted" / "dep.pak").exists()

    # Opted-out mod remained untouched
    opt_staging = get_mod_staging_dir(domain, uid_optout, "OptOut Mod", file_name=opt_file)
    assert (opt_staging / "opt.pak").is_file()
    opt_resolved = manager.resolve_staging_recipe(
        domain, uid_optout, title="OptOut Mod", file_name=opt_file
    )
    assert opt_resolved is not None and opt_resolved.is_auto_transform_disabled

    # Unconfigured mod received the new lua transform
    unconf_staging = get_mod_staging_dir(domain, uid_unconf, "Unconf Mod", file_name=unconf_file)
    assert (unconf_staging / "Content" / "Scripts" / "script.lua").is_file()

    # Corrupt archive mod preserved its prior staging and recipe intact
    corrupt_staging = get_mod_staging_dir(
        domain, uid_corrupt, "Corrupt Mod", file_name=corrupt_file
    )
    assert (corrupt_staging / "Content" / "Paks" / "~mods" / "bad.pak").is_file()


def test_reevaluate_skips_candidate_and_registered_tools(game_setup):
    """Re-evaluation must skip both candidate and registered modding tools."""
    manager, domain, dl_dir, _, _ = game_setup

    # 1. Candidate tool (discovered dynamically, not saved in db.tools)
    uid_cand = _mod_identity(manager.db, domain, "401")
    cand_title = "Candidate Tool"
    cand_file = "candidate_tool.zip"
    with zipfile.ZipFile(dl_dir / cand_file, "w") as zf:
        zf.writestr("cand.pak", "candidate tool data")
        zf.writestr("cand_tool.exe", "exe")
    manager.db.save_mod_metadata(domain, uid_cand, {"name": cand_title, "version": "1.0"})
    manager.db.save_local_file(domain, uid_cand, cand_file, status=ModStatus.DOWNLOADED)
    manager.db.mods.set_active_file(domain, uid_cand, cand_title, cand_file)

    cand_tool = Tool(
        tool_id="cand_tool_id",
        game_id=domain,
        mod_uid=uid_cand,
        name=cand_title,
        executable_path="cand_tool.exe",
        auto_register=False,
    )

    def _discover_only_cand(_game_id, mod_uid, _title, **_kwargs):
        return [cand_tool] if mod_uid == uid_cand else []

    with patch.object(manager, "discover_candidate_tools_for_mod", side_effect=_discover_only_cand):
        manager.stage_mod(domain, uid_cand, cand_title, cand_file)

    # 2. Registered tool (saved in db.tools, no longer returned by candidate discovery)
    uid_reg = _mod_identity(manager.db, domain, "402")
    reg_title = "Registered Tool"
    reg_file = "registered_tool.zip"
    with zipfile.ZipFile(dl_dir / reg_file, "w") as zf:
        zf.writestr("reg.pak", "registered tool data")
        zf.writestr("reg_tool.exe", "exe")
    manager.db.save_mod_metadata(domain, uid_reg, {"name": reg_title, "version": "1.0"})
    manager.db.save_local_file(domain, uid_reg, reg_file, status=ModStatus.DOWNLOADED)
    manager.db.mods.set_active_file(domain, uid_reg, reg_title, reg_file)
    reg_tool = Tool(
        tool_id="reg_tool_id",
        game_id=domain,
        mod_uid=uid_reg,
        name=reg_title,
        executable_path="reg_tool.exe",
        auto_register=True,
    )
    with patch.object(manager, "discover_candidate_tools_for_mod", return_value=[reg_tool]):
        manager.stage_mod(domain, uid_reg, reg_title, reg_file)
    manager.db.tools.save_tool(reg_tool)

    # Re-evaluate with candidate discovery returning only uid_cand
    with patch.object(manager, "discover_candidate_tools_for_mod", side_effect=_discover_only_cand):
        summary = manager.staging_recipe_service.reevaluate_auto_transformed_mods(domain)

    assert summary.skipped_manual == 2
    assert summary.evaluated == 0
    assert summary.updated == 0
    assert summary.failed == 0

    cand_staging = get_mod_staging_dir(domain, uid_cand, cand_title, file_name=cand_file)
    assert (cand_staging / "cand.pak").is_file()
    assert not (cand_staging / "Content" / "Paks" / "~mods" / "cand.pak").exists()
    assert (
        manager.resolve_staging_recipe(domain, uid_cand, title=cand_title, file_name=cand_file)
        is None
    )

    reg_staging = get_mod_staging_dir(domain, uid_reg, reg_title, file_name=reg_file)
    assert (reg_staging / "reg.pak").is_file()
    assert not (reg_staging / "Content" / "Paks" / "~mods" / "reg.pak").exists()
    assert (
        manager.resolve_staging_recipe(domain, uid_reg, title=reg_title, file_name=reg_file) is None
    )


def test_reevaluate_disabling_rule_cleans_deployed_symlink_and_restores_pristine(game_setup):
    """Disabling an auto-transform rule cleans deployed symlinks and restores raw staging."""
    manager, domain, dl_dir, _, deployment_root = game_setup
    plugin = plugin_registry.find_plugin(domain)
    assert plugin is not None

    uid_dep = _mod_identity(manager.db, domain, "403")
    title = "Deployed Rule Mod"
    dep_file = "deployed_rule.zip"
    with zipfile.ZipFile(dl_dir / dep_file, "w") as zf:
        zf.writestr("dep_rule.pak", "deployed pak")
    manager.db.save_mod_metadata(domain, uid_dep, {"name": title, "version": "1.0"})
    manager.db.save_local_file(domain, uid_dep, dep_file, status=ModStatus.DOWNLOADED)
    manager.db.mods.set_active_file(domain, uid_dep, title, dep_file)
    manager.mod_service.enable_mod(domain, uid_dep, title, dep_file)

    deployed_link = deployment_root / "Content" / "Paks" / "~mods" / "dep_rule.pak"
    assert deployed_link.is_symlink()
    assert deployed_link.exists()

    plugin.archive_transforms[0].enabled = False
    plugin_registry.register(plugin)

    summary = manager.staging_recipe_service.reevaluate_auto_transformed_mods(domain)
    assert summary.updated == 1
    assert summary.failed == 0

    assert not deployed_link.exists()
    assert not deployed_link.is_symlink()

    dep_staging = get_mod_staging_dir(domain, uid_dep, title, file_name=dep_file)
    assert (dep_staging / "dep_rule.pak").is_file()
    assert not (dep_staging / "Content" / "Paks" / "~mods" / "dep_rule.pak").exists()
    assert manager.resolve_staging_recipe(domain, uid_dep, title=title, file_name=dep_file) is None


def test_list_staged_mods_preview_rejects_traversal_and_prefers_marker(game_setup):
    """Preview listing must contain archive paths to download_dir and prefer .dmm_staged."""
    manager, domain, dl_dir, _, _ = game_setup

    # Real archive outside download_dir that a crafted .dmm_staged attempts to reference
    outside_archive = dl_dir.parent / "outside.zip"
    with zipfile.ZipFile(outside_archive, "w") as zf:
        zf.writestr("escape.pak", "escape")

    uid_trav = _mod_identity(manager.db, domain, "404")
    trav_title = "Traversal Preview Mod"
    manager.db.save_mod_metadata(domain, uid_trav, {"name": trav_title, "version": "1.0"})
    manager.db.save_local_file(domain, uid_trav, "db_fallback.zip", status=ModStatus.DOWNLOADED)
    manager.db.mods.set_active_file(domain, uid_trav, trav_title, "db_fallback.zip")
    trav_staging = get_mod_staging_dir(domain, uid_trav, trav_title)
    trav_staging.mkdir(parents=True, exist_ok=True)
    (trav_staging / ".dmm_staged").write_text("../outside.zip", encoding="utf-8")

    # Fallback directory where .dmm_staged differs from stale active_file_name
    uid_pref = _mod_identity(manager.db, domain, "405")
    pref_title = "Marker Preferred Mod"
    actual_file = "actual_staged.zip"
    stale_file = "stale_active.zip"
    with zipfile.ZipFile(dl_dir / actual_file, "w") as zf:
        zf.writestr("actual.pak", "actual")
    with zipfile.ZipFile(dl_dir / stale_file, "w") as zf:
        zf.writestr("stale.pak", "stale")
    manager.db.save_mod_metadata(domain, uid_pref, {"name": pref_title, "version": "1.0"})
    manager.db.save_local_file(domain, uid_pref, actual_file, status=ModStatus.DOWNLOADED)
    manager.db.mods.set_active_file(domain, uid_pref, pref_title, stale_file)
    pref_staging = get_mod_staging_dir(domain, uid_pref, pref_title)
    pref_staging.mkdir(parents=True, exist_ok=True)
    (pref_staging / ".dmm_staged").write_text(actual_file, encoding="utf-8")

    candidates = manager.staging_recipe_service.list_staged_mods_for_transform_preview(domain)
    by_uid = {cand.mod_uid: cand for cand in candidates}

    assert uid_trav in by_uid
    assert by_uid[uid_trav].archive_path is None

    assert uid_pref in by_uid
    assert by_uid[uid_pref].file_name == actual_file
    assert by_uid[uid_pref].archive_path == (dl_dir / actual_file).resolve()


def test_reevaluate_removes_stale_global_legacy_variant_recipe(game_setup):
    """Updating a global legacy auto-recipe with empty variant_key deletes the stale row."""
    manager, domain, dl_dir, _, _ = game_setup
    plugin = plugin_registry.find_plugin(domain)
    assert plugin is not None

    uid_legacy = _mod_identity(manager.db, domain, "406")
    title = "Legacy Variant Mod"
    legacy_file = "legacy_mod.zip"
    with zipfile.ZipFile(dl_dir / legacy_file, "w") as zf:
        zf.writestr("legacy.pak", "legacy data")
    manager.db.save_mod_metadata(domain, uid_legacy, {"name": title, "version": "1.0"})
    manager.db.save_local_file(domain, uid_legacy, legacy_file, status=ModStatus.DOWNLOADED)
    manager.db.mods.set_active_file(domain, uid_legacy, title, legacy_file)

    manager.stage_mod(domain, uid_legacy, title, legacy_file)
    manager.staging_recipe_service.delete_all_mod_recipes(domain, uid_legacy)
    legacy_recipe = StagingRecipe(
        game_id=domain,
        mod_uid=uid_legacy,
        variant_key="",
        profile_id="",
        recipe_type=RecipeType.FOLDER_MAP,
        folder_mappings={"legacy.pak": "Content/Paks/~mods"},
        auto_transform_id="test_pak_rule",
    )
    manager.save_staging_recipe(legacy_recipe)

    plugin.archive_transforms[0].route[0].to = "Content/Paks/~updated"
    plugin_registry.register(plugin)

    summary = manager.staging_recipe_service.reevaluate_auto_transformed_mods(domain)
    assert summary.updated == 1
    assert summary.failed == 0

    assert (
        manager.staging_recipe_service.get_recipe(domain, uid_legacy, profile_id="", variant_key="")
        is None
    )
    resolved = manager.resolve_staging_recipe(
        domain, uid_legacy, title=title, file_name=legacy_file
    )
    assert resolved is not None
    assert resolved.variant_key == StagingRecipe.make_variant_key(title, legacy_file)
    assert resolved.folder_mappings == {"legacy.pak": "Content/Paks/~updated"}


def _fixture_uid(label):
    from uuid import NAMESPACE_URL, uuid5

    return str(uuid5(NAMESPACE_URL, "dmm-test:" + label))


def _mod_identity(database, game_domain, provider_id):
    """Allocate fixture parents through the real identity registry."""
    from dunamodmanager.core.db.repositories.mod_identities_repo import ModIdentitiesRepository
    from dunamodmanager.core.models.enums import ModSourceType
    from dunamodmanager.core.models.mod_identity import ProviderModReference

    connection = getattr(database, "conn_mgr", database)
    return (
        ModIdentitiesRepository(connection)
        .get_or_create(ProviderModReference(game_domain, ModSourceType.NEXUS, provider_id))
        .mod_uid
    )


def test_game_directory_tool_is_normalized_and_retains_saved_options(game_setup):
    from dunamodmanager.core.models.enums import ToolDeploymentStrategy

    manager, domain, downloads, _, deployment_root = game_setup
    plugin = plugin_registry.get_plugin(domain)
    plugin.deployment_rules.insert(0, DeploymentRule("Data/**", "copy"))
    uid = _mod_identity(manager.db, domain, "905")
    title, filename = "Animation Generator", "generator.zip"
    with zipfile.ZipFile(downloads / filename, "w") as archive:
        archive.writestr("release/Data/tools/generator.exe", b"MZtest")
        archive.writestr("release/Data/meshes/animation.bin", b"animation")
    manager.db.save_mod_metadata(domain, uid, {"name": title})
    manager.db.save_local_file(domain, uid, filename, status=ModStatus.DOWNLOADED)
    tool = Tool(
        tool_id="generator",
        game_id=domain,
        mod_uid=uid,
        name="My Generator",
        executable_path="release/Data/tools/generator.exe",
        deployment_strategy=ToolDeploymentStrategy.GAME_DIRECTORY,
        command_args="--custom",
        is_pre_launch=True,
    )
    manager.db.tools.save_tool(tool)
    with patch.object(manager, "discover_candidate_tools_for_mod", return_value=[tool]):
        manager.stage_mod(domain, uid, title, filename)
    saved = manager.db.tools.get_tool(domain, tool.tool_id)
    assert saved and saved.executable_path == "Data/tools/generator.exe"
    assert saved.command_args == "--custom" and saved.is_pre_launch
    manager.enable_mod(domain, uid, title, filename)
    assert (deployment_root / "Data/tools/generator.exe").read_bytes() == b"MZtest"
    assert (deployment_root / "Data/meshes/animation.bin").read_bytes() == b"animation"
    assert manager.db.get_local_file_status(domain, filename) == ModStatus.ACTIVE_TOOL


def test_tool_path_update_failure_restores_registration_and_status(game_setup):
    import errno

    from dunamodmanager.core.models.enums import ToolDeploymentStrategy

    manager, domain, downloads, _, _ = game_setup
    plugin_registry.get_plugin(domain).deployment_rules.insert(0, DeploymentRule("Data/**", "copy"))
    uid = _mod_identity(manager.db, domain, "906")
    title, filename = "Animation Generator", "generator.zip"
    with zipfile.ZipFile(downloads / filename, "w") as archive:
        archive.writestr("release/Data/tools/generator.exe", b"MZtest")
    manager.db.save_mod_metadata(domain, uid, {"name": title})
    manager.db.save_local_file(domain, uid, filename, status=ModStatus.DOWNLOADED)
    tool = Tool(
        tool_id="generator",
        game_id=domain,
        mod_uid=uid,
        name=title,
        executable_path="release/Data/tools/generator.exe",
        deployment_strategy=ToolDeploymentStrategy.GAME_DIRECTORY,
    )
    manager.db.tools.save_tool(tool)
    with (
        patch.object(manager, "discover_candidate_tools_for_mod", return_value=[tool]),
        patch.object(manager.db.tools, "save_tool", side_effect=OSError(errno.ENOSPC, "disk full")),
        pytest.raises(OSError),
    ):
        manager.stage_mod(domain, uid, title, filename)
    saved = manager.db.tools.get_tool(domain, tool.tool_id)
    assert saved and saved.executable_path == tool.executable_path
    assert manager.db.get_local_file_status(domain, filename) == ModStatus.DOWNLOADED
    assert not get_mod_staging_dir(domain, uid, title, file_name=filename).exists()
