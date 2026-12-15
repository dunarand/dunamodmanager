"""Integration tests for enumerating enabled components, modules, and physical winners."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from dunamodmanager.core.config import config
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import (
    DeploymentManifest,
    DeploymentRecord,
    DeployOrderConfig,
)
from dunamodmanager.core.services.bethesda.header_parser import FLAG_MASTER
from dunamodmanager.core.services.bethesda.plugins_txt_service import PluginsTxtSyncService
from dunamodmanager.core.services.deploy_order_service import DeployOrderService
from dunamodmanager.core.services.manifest.sync_service import ManifestSyncService
from tests.test_doubles import create_bethesda_mod_uid as _create_mod_uid
from tests.test_doubles import create_synthetic_bethesda_plugin
from tests.unit.core.test_bethesda_header_parser import _build_tes4_record


def _create_synthetic_bethesda_plugin(game_dir: Path, staging_dir: Path) -> BaseGamePlugin:
    return create_synthetic_bethesda_plugin(
        game_dir,
        staging_dir,
        game_id="test_game",
        domain_name="test_domain",
        display_name="Test Engine",
        exe_names=["test.exe"],
    )


def _create_synthetic_manifest_plugin(
    game_dir: Path, staging_dir: Path, out_file: str = "loadorder.txt"
) -> BaseGamePlugin:
    return BaseGamePlugin(
        game_id="test_game",
        domain_name="test_domain",
        display_name="Test Engine",
        deployment_root=game_dir,
        staging_root=staging_dir,
        exe_names=["test.exe"],
        launch_method="direct",
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="text_lines",
            output_file=out_file,
            entry_mapping={"folder": "folder", "uuid": "uuid"},
        ),
    )


def test_bethesda_component_inventory_and_profile_isolation(
    isolated_db, tmp_path: Path, monkeypatch
) -> None:
    """Verify 2 enabled components + 1 disabled alternative discover correctly per profile."""
    domain = "test_domain"
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    monkeypatch.setattr(config, "get_game_staging_dir", lambda g: staging_dir)
    monkeypatch.setattr(config, "staging_root", staging_dir.parent)

    plugin = _create_synthetic_bethesda_plugin(game_dir, staging_dir)
    from dunamodmanager.core.plugins.registry import plugin_registry

    monkeypatch.setattr(
        plugin_registry,
        "find_plugin",
        lambda d: plugin if d in (domain, plugin.game_id) else None,
    )
    monkeypatch.setattr(
        plugin_registry,
        "get_plugin",
        lambda d: plugin if d in (domain, plugin.game_id) else None,
    )
    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    parent_uid = _create_mod_uid(isolated_db, domain, "parent_mod")
    comp1_name = "component_1.zip"
    comp2_name = "component_2.zip"
    comp3_name = "component_3.zip"

    # Register 3 components in local_files
    isolated_db.mods.save_local_file(domain, parent_uid, comp1_name, ModStatus.ENABLED)
    isolated_db.mods.save_local_file(domain, parent_uid, comp2_name, ModStatus.ENABLED)
    isolated_db.mods.save_local_file(domain, parent_uid, comp3_name, ModStatus.DISABLED)

    # Initialize profiles
    isolated_db.profiles.ensure_default_profile(domain)
    isolated_db.profiles.create_profile(domain, "profile_a", "Profile A")
    isolated_db.profiles.create_profile(domain, "profile_b", "Profile B")
    # Profile A: comp1=Enabled, comp2=Enabled, comp3=Disabled
    isolated_db.profiles.update_single_profile_state(
        domain, "profile_a", parent_uid, comp1_name, ModStatus.ENABLED
    )
    isolated_db.profiles.update_single_profile_state(
        domain, "profile_a", parent_uid, comp2_name, ModStatus.ENABLED
    )
    isolated_db.profiles.update_single_profile_state(
        domain, "profile_a", parent_uid, comp3_name, ModStatus.DISABLED
    )

    # Profile B: comp1=Enabled, comp2=Disabled, comp3=Enabled
    isolated_db.profiles.update_single_profile_state(
        domain, "profile_b", parent_uid, comp1_name, ModStatus.ENABLED
    )
    isolated_db.profiles.update_single_profile_state(
        domain, "profile_b", parent_uid, comp2_name, ModStatus.DISABLED
    )
    isolated_db.profiles.update_single_profile_state(
        domain, "profile_b", parent_uid, comp3_name, ModStatus.ENABLED
    )

    # Staging dirs on disk
    dir1 = staging_dir / f"Comp1_{parent_uid}"
    dir1.mkdir(parents=True)
    (dir1 / ".dmm_staged").write_text(comp1_name, encoding="utf-8")
    (dir1 / "FirstPlugin.esp").write_bytes(_build_tes4_record(flags=0))

    dir2 = staging_dir / f"Comp2_{parent_uid}"
    dir2.mkdir(parents=True)
    (dir2 / ".dmm_staged").write_text(comp2_name, encoding="utf-8")
    (dir2 / "SecondPlugin.esp").write_bytes(_build_tes4_record(flags=0))

    dir3 = staging_dir / f"Comp3_{parent_uid}"
    dir3.mkdir(parents=True)
    (dir3 / ".dmm_staged").write_text(comp3_name, encoding="utf-8")
    (dir3 / "ThirdPlugin.esp").write_bytes(_build_tes4_record(flags=0))

    deploy_svc = DeployOrderService(db=isolated_db)
    deploy_svc.set_mod_order(domain, parent_uid, 1000, profile_id="profile_a", auto_relink=False)
    deploy_svc.set_mod_order(domain, parent_uid, 1000, profile_id="profile_b", auto_relink=False)

    sync_svc = PluginsTxtSyncService(db=isolated_db, deploy_order_service=deploy_svc)

    # 1. Profile A: Should discover FirstPlugin and SecondPlugin, NOT ThirdPlugin
    active_a = sync_svc.discover_active_plugins(plugin, profile_id="profile_a")
    names_a = [p["filename"] for p in active_a]
    assert "FirstPlugin.esp" in names_a
    assert "SecondPlugin.esp" in names_a
    assert "ThirdPlugin.esp" not in names_a
    for p in active_a:
        if p["filename"] in ("FirstPlugin.esp", "SecondPlugin.esp"):
            assert p["mod_uid"] == parent_uid
            assert p["order_index"] == 1000

    # 2. Profile B: Should discover FirstPlugin and ThirdPlugin, NOT SecondPlugin
    active_b = sync_svc.discover_active_plugins(plugin, profile_id="profile_b")
    names_b = [p["filename"] for p in active_b]
    assert "FirstPlugin.esp" in names_b
    assert "ThirdPlugin.esp" in names_b
    assert "SecondPlugin.esp" not in names_b
    for p in active_b:
        if p["filename"] in ("FirstPlugin.esp", "ThirdPlugin.esp"):
            assert p["mod_uid"] == parent_uid
            assert p["order_index"] == 1000


def test_bethesda_physical_winner_and_superseded_reconciled(
    isolated_db, tmp_path: Path, monkeypatch
) -> None:
    """Verify physical winner on disk wins without duplication across symlink/hardlink/copy."""
    domain = "test_domain"
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    monkeypatch.setattr(config, "get_game_staging_dir", lambda g: staging_dir)
    monkeypatch.setattr(config, "staging_root", staging_dir.parent)

    plugin = _create_synthetic_bethesda_plugin(game_dir, staging_dir)
    from dunamodmanager.core.plugins.registry import plugin_registry

    monkeypatch.setattr(
        plugin_registry,
        "find_plugin",
        lambda d: plugin if d in (domain, plugin.game_id) else None,
    )
    monkeypatch.setattr(
        plugin_registry,
        "get_plugin",
        lambda d: plugin if d in (domain, plugin.game_id) else None,
    )
    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    uid_a = _create_mod_uid(isolated_db, domain, "provider_a")
    uid_b = _create_mod_uid(isolated_db, domain, "provider_b")

    # Mod A staging
    dir_a = staging_dir / f"ModA_{uid_a}"
    dir_a.mkdir(parents=True)
    (dir_a / ".dmm_staged").write_text("mod_a.zip", encoding="utf-8")
    src_a = dir_a / "Conflict.esp"
    src_a.write_bytes(_build_tes4_record(flags=0, masters=["BaseMaster.esm"]))

    # Mod B staging (distinct bytes)
    dir_b = staging_dir / f"ModB_{uid_b}"
    dir_b.mkdir(parents=True)
    (dir_b / ".dmm_staged").write_text("mod_b.zip", encoding="utf-8")
    src_b = dir_b / "Conflict.esp"
    src_b.write_bytes(_build_tes4_record(flags=0, masters=[]))

    isolated_db.mods.save_local_file(domain, uid_a, "mod_a.zip", ModStatus.ENABLED)
    isolated_db.mods.save_local_file(domain, uid_b, "mod_b.zip", ModStatus.ENABLED)

    deploy_svc = DeployOrderService(db=isolated_db)
    deploy_svc.set_mod_order(domain, uid_a, 1000, profile_id="default", auto_relink=False)
    deploy_svc.set_mod_order(domain, uid_b, 2000, profile_id="default", auto_relink=False)

    sync_svc = PluginsTxtSyncService(db=isolated_db, deploy_order_service=deploy_svc)
    dest_path = data_dir / "Conflict.esp"

    # Case 1: Symlink deployment - Mod B is physically deployed at Data/Conflict.esp
    dest_path.unlink(missing_ok=True)
    dest_path.symlink_to(src_b)

    active_symlink = sync_svc.discover_active_plugins(plugin, profile_id="default")
    names_sym = [p["filename"] for p in active_symlink]
    assert names_sym.count("Conflict.esp") == 1
    winner_sym = next(p for p in active_symlink if p["filename"] == "Conflict.esp")
    assert winner_sym["mod_uid"] == uid_b
    assert winner_sym["order_index"] == 2000

    # Case 2: Hardlink deployment - Mod A is physically deployed at Data/Conflict.esp
    dest_path.unlink(missing_ok=True)
    os.link(src_a, dest_path)

    active_hardlink = sync_svc.discover_active_plugins(plugin, profile_id="default")
    names_hl = [p["filename"] for p in active_hardlink]
    assert names_hl.count("Conflict.esp") == 1
    winner_hl = next(p for p in active_hardlink if p["filename"] == "Conflict.esp")
    assert winner_hl["mod_uid"] == uid_a
    assert winner_hl["order_index"] == 1000

    # Case 3: Copy deployment - Mod B is physically deployed at Data/Conflict.esp
    dest_path.unlink(missing_ok=True)
    shutil.copy2(src_b, dest_path)

    active_copy = sync_svc.discover_active_plugins(plugin, profile_id="default")
    names_cp = [p["filename"] for p in active_copy]
    assert names_cp.count("Conflict.esp") == 1
    winner_cp = next(p for p in active_copy if p["filename"] == "Conflict.esp")
    assert winner_cp["mod_uid"] == uid_b
    assert winner_cp["order_index"] == 2000


def test_bethesda_unmanaged_scan_skips_managed_staging_hardlinks(
    isolated_db, tmp_path: Path, monkeypatch
) -> None:
    """Verify Data/ unmanaged scan does not misclassify managed staging hardlinks as unmanaged."""
    domain = "test_domain"
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    monkeypatch.setattr(config, "get_game_staging_dir", lambda g: staging_dir)
    monkeypatch.setattr(config, "staging_root", staging_dir.parent)

    plugin = _create_synthetic_bethesda_plugin(game_dir, staging_dir)
    from dunamodmanager.core.plugins.registry import plugin_registry

    monkeypatch.setattr(
        plugin_registry,
        "find_plugin",
        lambda d: plugin if d in (domain, plugin.game_id) else None,
    )
    monkeypatch.setattr(
        plugin_registry,
        "get_plugin",
        lambda d: plugin if d in (domain, plugin.game_id) else None,
    )
    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    uid = _create_mod_uid(isolated_db, domain, "disabled_managed")
    dir_managed = staging_dir / f"DisabledMod_{uid}"
    dir_managed.mkdir(parents=True)
    (dir_managed / ".dmm_staged").write_text("mod.zip", encoding="utf-8")
    src_file = dir_managed / "DisabledPlugin.esp"
    src_file.write_bytes(_build_tes4_record(flags=0))

    # Mod is disabled in DB
    isolated_db.mods.save_local_file(domain, uid, "mod.zip", ModStatus.DISABLED)

    # Hardlink left in Data/
    dest_path = data_dir / "DisabledPlugin.esp"
    os.link(src_file, dest_path)

    # True unmanaged file in Data/
    (data_dir / "TrueUnmanaged.esp").write_bytes(_build_tes4_record(flags=0))

    deploy_svc = DeployOrderService(db=isolated_db)
    sync_svc = PluginsTxtSyncService(db=isolated_db, deploy_order_service=deploy_svc)

    active = sync_svc.discover_active_plugins(plugin, profile_id="default")
    names = [p["filename"] for p in active]

    # True unmanaged plugin should be discovered as unmanaged
    assert "TrueUnmanaged.esp" in names
    unm_item = next(p for p in active if p["filename"] == "TrueUnmanaged.esp")
    assert unm_item["is_unmanaged"] is True

    # Disabled managed hardlink should NOT be misclassified as unmanaged plugin
    assert "DisabledPlugin.esp" not in names


def test_manifest_component_inventory_and_profile_isolation(
    isolated_db, tmp_path: Path, monkeypatch
) -> None:
    """Verify manifest entries reflect enabled components per profile."""
    domain = "test_domain"
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()

    monkeypatch.setattr(config, "get_game_staging_dir", lambda g: staging_dir)
    monkeypatch.setattr(config, "staging_root", staging_dir.parent)

    plugin = _create_synthetic_manifest_plugin(game_dir, staging_dir)
    from dunamodmanager.core.plugins.registry import plugin_registry

    monkeypatch.setattr(
        plugin_registry,
        "find_plugin",
        lambda d: plugin if d in (domain, plugin.game_id) else None,
    )
    monkeypatch.setattr(
        plugin_registry,
        "get_plugin",
        lambda d: plugin if d in (domain, plugin.game_id) else None,
    )

    parent_uid = _create_mod_uid(isolated_db, domain, "parent_manifest_mod")
    comp1_name = "manifest_comp1.zip"
    comp2_name = "manifest_comp2.zip"
    comp3_name = "manifest_comp3.zip"

    isolated_db.mods.save_local_file(domain, parent_uid, comp1_name, ModStatus.ENABLED)
    isolated_db.mods.save_local_file(domain, parent_uid, comp2_name, ModStatus.ENABLED)
    isolated_db.mods.save_local_file(domain, parent_uid, comp3_name, ModStatus.DISABLED)

    isolated_db.profiles.ensure_default_profile(domain)
    isolated_db.profiles.create_profile(domain, "profile_a", "Profile A")
    isolated_db.profiles.create_profile(domain, "profile_b", "Profile B")
    # Profile A: comp1 and comp2 enabled
    isolated_db.profiles.update_single_profile_state(
        domain, "profile_a", parent_uid, comp1_name, ModStatus.ENABLED
    )
    isolated_db.profiles.update_single_profile_state(
        domain, "profile_a", parent_uid, comp2_name, ModStatus.ENABLED
    )
    isolated_db.profiles.update_single_profile_state(
        domain, "profile_a", parent_uid, comp3_name, ModStatus.DISABLED
    )

    # Profile B: comp1 and comp3 enabled
    isolated_db.profiles.update_single_profile_state(
        domain, "profile_b", parent_uid, comp1_name, ModStatus.ENABLED
    )
    isolated_db.profiles.update_single_profile_state(
        domain, "profile_b", parent_uid, comp2_name, ModStatus.DISABLED
    )
    isolated_db.profiles.update_single_profile_state(
        domain, "profile_b", parent_uid, comp3_name, ModStatus.ENABLED
    )

    dir1 = staging_dir / f"Comp1_{parent_uid}"
    dir1.mkdir()
    (dir1 / ".dmm_staged").write_text(comp1_name, encoding="utf-8")
    (dir1 / "info.json").write_text(
        json.dumps({"mods": [{"Name": "Mod One", "Folder": "ModOne", "UUID": "uuid-1"}]}),
        encoding="utf-8",
    )

    dir2 = staging_dir / f"Comp2_{parent_uid}"
    dir2.mkdir()
    (dir2 / ".dmm_staged").write_text(comp2_name, encoding="utf-8")
    (dir2 / "info.json").write_text(
        json.dumps({"mods": [{"Name": "Mod Two", "Folder": "ModTwo", "UUID": "uuid-2"}]}),
        encoding="utf-8",
    )

    dir3 = staging_dir / f"Comp3_{parent_uid}"
    dir3.mkdir()
    (dir3 / ".dmm_staged").write_text(comp3_name, encoding="utf-8")
    (dir3 / "info.json").write_text(
        json.dumps({"mods": [{"Name": "Mod Three", "Folder": "ModThree", "UUID": "uuid-3"}]}),
        encoding="utf-8",
    )

    deploy_svc = DeployOrderService(db=isolated_db)
    deploy_svc.set_mod_order(domain, parent_uid, 500, profile_id="profile_a")
    deploy_svc.set_mod_order(domain, parent_uid, 500, profile_id="profile_b")

    manifest_svc = ManifestSyncService(db=isolated_db, deploy_order_service=deploy_svc)

    # Profile A
    entries_a = manifest_svc.build_manifest_entries(plugin, profile_id="profile_a")
    folders_a = [e.folder_name for e in entries_a]
    assert folders_a == ["ModOne", "ModTwo"]
    for e in entries_a:
        assert e.mod_uid == parent_uid
        assert e.order_index == 500

    # Profile B
    entries_b = manifest_svc.build_manifest_entries(plugin, profile_id="profile_b")
    folders_b = [e.folder_name for e in entries_b]
    assert folders_b == ["ModOne", "ModThree"]
    for e in entries_b:
        assert e.mod_uid == parent_uid
        assert e.order_index == 500


def test_manifest_multiple_modules_in_one_package(isolated_db, tmp_path: Path, monkeypatch) -> None:
    """Verify info.json with multiple mods in mods list emits all modules with parent order."""
    domain = "test_domain"
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()

    monkeypatch.setattr(config, "get_game_staging_dir", lambda g: staging_dir)
    monkeypatch.setattr(config, "staging_root", staging_dir.parent)

    plugin = _create_synthetic_manifest_plugin(game_dir, staging_dir)
    from dunamodmanager.core.plugins.registry import plugin_registry

    monkeypatch.setattr(
        plugin_registry,
        "find_plugin",
        lambda d: plugin if d in (domain, plugin.game_id) else None,
    )
    monkeypatch.setattr(
        plugin_registry,
        "get_plugin",
        lambda d: plugin if d in (domain, plugin.game_id) else None,
    )
    parent_uid = _create_mod_uid(isolated_db, domain, "multi_module_pkg")

    mod_dir = staging_dir / f"MultiPkg_{parent_uid}"
    mod_dir.mkdir()
    (mod_dir / ".dmm_staged").write_text("package.zip", encoding="utf-8")
    (mod_dir / "info.json").write_text(
        json.dumps(
            {
                "mods": [
                    {
                        "Name": "Core Module",
                        "Folder": "CoreMod",
                        "UUID": "11111111-1111-1111-1111-111111111111",
                        "Version64": "36028797018963968",
                    },
                    {
                        "Name": "Addon Module",
                        "Folder": "AddonMod",
                        "UUID": "22222222-2222-2222-2222-222222222222",
                        "Version64": "36028797018963968",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    isolated_db.mods.save_local_file(domain, parent_uid, "package.zip", ModStatus.ENABLED)
    deploy_svc = DeployOrderService(db=isolated_db)
    deploy_svc.set_mod_order(domain, parent_uid, 120, profile_id="default")

    manifest_svc = ManifestSyncService(db=isolated_db, deploy_order_service=deploy_svc)
    entries = manifest_svc.build_manifest_entries(plugin, profile_id="default")

    assert len(entries) == 2
    assert entries[0].name == "Core Module"
    assert entries[0].folder_name == "CoreMod"
    assert entries[0].uuid == "11111111-1111-1111-1111-111111111111"
    assert entries[0].mod_uid == parent_uid
    assert entries[0].order_index == 120

    assert entries[1].name == "Addon Module"
    assert entries[1].folder_name == "AddonMod"
    assert entries[1].uuid == "22222222-2222-2222-2222-222222222222"
    assert entries[1].mod_uid == parent_uid
    assert entries[1].order_index == 120


def test_manifest_physical_winner_across_strategies(
    isolated_db, tmp_path: Path, monkeypatch
) -> None:
    """Verify physical winner on disk retains module without duplicate or superseded entries."""
    domain = "test_domain"
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()

    monkeypatch.setattr(config, "get_game_staging_dir", lambda g: staging_dir)
    monkeypatch.setattr(config, "staging_root", staging_dir.parent)

    plugin = _create_synthetic_manifest_plugin(game_dir, staging_dir)
    from dunamodmanager.core.plugins.registry import plugin_registry

    monkeypatch.setattr(
        plugin_registry,
        "find_plugin",
        lambda d: plugin if d in (domain, plugin.game_id) else None,
    )
    monkeypatch.setattr(
        plugin_registry,
        "get_plugin",
        lambda d: plugin if d in (domain, plugin.game_id) else None,
    )

    uid_a = _create_mod_uid(isolated_db, domain, "man_prov_a")
    uid_b = _create_mod_uid(isolated_db, domain, "man_prov_b")

    shared_uuid = "33333333-3333-3333-3333-333333333333"

    # Mod A staging
    dir_a = staging_dir / f"ModA_{uid_a}"
    dir_a.mkdir()
    (dir_a / ".dmm_staged").write_text("mod_a.zip", encoding="utf-8")
    (dir_a / "info.json").write_text(
        json.dumps(
            {"mods": [{"Name": "Shared Mod A", "Folder": "SharedMod", "UUID": shared_uuid}]}
        ),
        encoding="utf-8",
    )
    src_a = dir_a / "data.pak"
    src_a.write_text("version-a", encoding="utf-8")
    DeploymentManifest(
        mod_uid=uid_a,
        file_name="mod_a.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="Mods/data.pak", source_rel_path="data.pak", strategy="symlink"
            )
        ],
    ).save(dir_a / ".dmm_manifest.json")

    # Mod B staging
    dir_b = staging_dir / f"ModB_{uid_b}"
    dir_b.mkdir()
    (dir_b / ".dmm_staged").write_text("mod_b.zip", encoding="utf-8")
    (dir_b / "info.json").write_text(
        json.dumps(
            {"mods": [{"Name": "Shared Mod B", "Folder": "SharedMod", "UUID": shared_uuid}]}
        ),
        encoding="utf-8",
    )
    src_b = dir_b / "data.pak"
    src_b.write_text("version-b", encoding="utf-8")
    DeploymentManifest(
        mod_uid=uid_b,
        file_name="mod_b.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="Mods/data.pak", source_rel_path="data.pak", strategy="symlink"
            )
        ],
    ).save(dir_b / ".dmm_manifest.json")

    isolated_db.mods.save_local_file(domain, uid_a, "mod_a.zip", ModStatus.ENABLED)
    isolated_db.mods.save_local_file(domain, uid_b, "mod_b.zip", ModStatus.ENABLED)

    deploy_svc = DeployOrderService(db=isolated_db)
    deploy_svc.set_mod_order(domain, uid_a, 100, profile_id="default", auto_relink=False)
    deploy_svc.set_mod_order(domain, uid_b, 200, profile_id="default", auto_relink=False)

    manifest_svc = ManifestSyncService(db=isolated_db, deploy_order_service=deploy_svc)
    dest_dir = game_dir / "Mods"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_file = dest_dir / "data.pak"

    # Case 1: Symlink - Mod B physically deployed
    dest_file.unlink(missing_ok=True)
    dest_file.symlink_to(src_b)

    entries_sym = manifest_svc.build_manifest_entries(plugin, profile_id="default")
    assert len(entries_sym) == 1
    assert entries_sym[0].mod_uid == uid_b
    assert entries_sym[0].name == "Shared Mod B"

    # Case 2: Hardlink - Mod A physically deployed
    dest_file.unlink(missing_ok=True)
    os.link(src_a, dest_file)

    entries_hl = manifest_svc.build_manifest_entries(plugin, profile_id="default")
    assert len(entries_hl) == 1
    assert entries_hl[0].mod_uid == uid_a
    assert entries_hl[0].name == "Shared Mod A"

    # Case 3: Copy - Mod B physically deployed
    dest_file.unlink(missing_ok=True)
    shutil.copy2(src_b, dest_file)

    entries_cp = manifest_svc.build_manifest_entries(plugin, profile_id="default")
    assert len(entries_cp) == 1
    assert entries_cp[0].mod_uid == uid_b
    assert entries_cp[0].name == "Shared Mod B"
