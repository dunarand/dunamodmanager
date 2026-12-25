"""Integration tests for DeployOrderService and symlink prefix relinking engine."""

import errno
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.models.enums import DeployOrderTier, ModStatus
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import (
    DeploymentManifest,
    DeploymentRule,
    DeployOrderConfig,
)
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services import relink_transaction
from dunamodmanager.core.services.deploy_order_service import DeployOrderService
from dunamodmanager.core.services.profile_service import ProfileService
from dunamodmanager.core.staging import disable_mod, stage_mod


def _create_prefix_test_plugin(deployment_root: Path) -> BaseGamePlugin:
    return BaseGamePlugin(
        game_id="Test Game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=deployment_root,
        deployment_rules=[
            DeploymentRule(pattern="**", strategy="symlink"),
        ],
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            rule="last_wins",
            target_patterns=[
                "archive/pc/mod/*.archive",
                "archive/pc/mod/*.xl",
            ],
            prefix_format="{index:04d}_",
            step_size=10,
        ),
    )


def test_staging_symlink_prefixing_and_invariants(tmp_path: Path) -> None:
    deployment_root = tmp_path / "game_dir"
    deployment_root.mkdir(parents=True, exist_ok=True)

    staging_dir = tmp_path / "staging" / "Test Game" / f"TextureMod_{_fixture_uid('101')}"
    staging_dir.mkdir(parents=True, exist_ok=True)

    # 1. Create orderable assets (.archive and .xl)
    archive_file = staging_dir / "archive" / "pc" / "mod" / "textures.archive"
    archive_file.parent.mkdir(parents=True, exist_ok=True)
    archive_file.write_text("ARCHIVE_BINARY_DATA", encoding="utf-8")

    xl_file = staging_dir / "archive" / "pc" / "mod" / "tweaks.xl"
    xl_file.write_text("XL_METADATA", encoding="utf-8")

    # 2. Create non-orderable assets (.dll and .reds)
    dll_file = staging_dir / "bin" / "x64" / "plugins" / "plugin.dll"
    dll_file.parent.mkdir(parents=True, exist_ok=True)
    dll_file.write_text("DLL_DATA", encoding="utf-8")

    reds_file = staging_dir / "r6" / "scripts" / "script.reds"
    reds_file.parent.mkdir(parents=True, exist_ok=True)
    reds_file.write_text("REDS_SCRIPT", encoding="utf-8")

    plugin = _create_prefix_test_plugin(deployment_root)

    # Stage mod with order_index=10
    deployed = stage_mod(staging_dir, deployment_root, plugin=plugin, order_index=10)
    assert len(deployed) == 4

    # Verify symlink prefixing invariant in deployment_root
    dep_archive = deployment_root / "archive" / "pc" / "mod" / "0010_textures.archive"
    dep_xl = deployment_root / "archive" / "pc" / "mod" / "0010_tweaks.xl"
    dep_dll = deployment_root / "bin" / "x64" / "plugins" / "plugin.dll"
    dep_reds = deployment_root / "r6" / "scripts" / "script.reds"

    assert dep_archive.is_symlink()
    assert dep_archive.resolve() == archive_file.resolve()

    assert dep_xl.is_symlink()
    assert dep_xl.resolve() == xl_file.resolve()

    # Non-orderable files must NOT receive prefix
    assert dep_dll.is_symlink()
    assert dep_dll.resolve() == dll_file.resolve()

    assert dep_reds.is_symlink()
    assert dep_reds.resolve() == reds_file.resolve()

    # CRITICAL INVARIANT: Staging directory files must remain completely pristine and un-prefixed
    assert (staging_dir / "archive" / "pc" / "mod" / "textures.archive").exists()
    assert (staging_dir / "archive" / "pc" / "mod" / "tweaks.xl").exists()
    assert not (staging_dir / "archive" / "pc" / "mod" / "0010_textures.archive").exists()

    # Disable mod and verify clean undeploy
    disable_mod(staging_dir, deployment_root)
    assert not dep_archive.exists()
    assert not dep_xl.exists()
    assert not dep_dll.exists()
    assert not dep_reds.exists()

    # Staging storage still pristine
    assert archive_file.exists()
    assert xl_file.exists()


def test_staging_tail_and_unordered_prefixing(tmp_path: Path) -> None:
    deployment_root = tmp_path / "game_dir"
    deployment_root.mkdir(parents=True, exist_ok=True)

    staging_dir = tmp_path / "staging" / "Test Game" / f"TailMod_{_fixture_uid('102')}"
    archive_file = staging_dir / "archive" / "pc" / "mod" / "override.archive"
    archive_file.parent.mkdir(parents=True, exist_ok=True)
    archive_file.write_text("TAIL_DATA", encoding="utf-8")

    plugin = _create_prefix_test_plugin(deployment_root)

    # 1. TAIL tier uses ~ prefix
    deployed_tail = stage_mod(
        staging_dir,
        deployment_root,
        plugin=plugin,
        order_index=5,
        tier=DeployOrderTier.TAIL,
    )
    assert len(deployed_tail) == 1
    dep_tail = deployment_root / "archive" / "pc" / "mod" / "~0005_override.archive"
    assert dep_tail.is_symlink()
    assert dep_tail.resolve() == archive_file.resolve()

    disable_mod(staging_dir, deployment_root)
    assert not dep_tail.exists()

    # 2. UNORDERED tier preserves original name without prefix
    deployed_unordered = stage_mod(
        staging_dir,
        deployment_root,
        plugin=plugin,
        order_index=5,
        tier=DeployOrderTier.UNORDERED,
    )
    assert len(deployed_unordered) == 1
    dep_unordered = deployment_root / "archive" / "pc" / "mod" / "override.archive"
    assert dep_unordered.is_symlink()
    assert dep_unordered.resolve() == archive_file.resolve()

    disable_mod(staging_dir, deployment_root)


def test_deploy_order_service_orderable_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    staging_base = tmp_path / "staging" / "test_game"
    staging_base.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "get_game_staging_dir", lambda g: staging_base)

    # Mod without orderable files (only r6/scripts)
    script_mod = staging_base / f"ScriptMod_{parent_1}"
    (script_mod / "r6" / "scripts").mkdir(parents=True, exist_ok=True)
    (script_mod / "r6" / "scripts" / "test.reds").write_text("reds", encoding="utf-8")

    # Mod with orderable files (archive/pc/mod/test.archive)
    archive_mod = staging_base / f"ArchiveMod_{parent_2}"
    (archive_mod / "archive" / "pc" / "mod").mkdir(parents=True, exist_ok=True)
    (archive_mod / "archive" / "pc" / "mod" / "test.archive").write_text(
        "archive", encoding="utf-8"
    )

    deployment_root = tmp_path / "game_dir"
    plugin = _create_prefix_test_plugin(deployment_root)
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda g: plugin)

    deploy_svc = DeployOrderService(db)

    assert deploy_svc.has_orderable_files("test_game", parent_1, "ScriptMod") is False
    assert deploy_svc.has_orderable_files("test_game", parent_2, "ArchiveMod") is True

    # A later extraction becomes visible only after explicit invalidation.
    archive_folder = script_mod / "archive" / "pc" / "mod"
    archive_folder.mkdir(parents=True)
    (archive_folder / "new.archive").write_text("new archive")
    assert deploy_svc.has_orderable_files("test_game", parent_1, "ScriptMod") is False
    deploy_svc.clear_orderable_cache()
    assert deploy_svc.has_orderable_files("test_game", parent_1, "ScriptMod") is True


def test_get_ordered_mods_reuses_orderable_files_cache_until_cleared(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """get_ordered_mods should read each mod manifest once and reuse cached orderable lists."""
    from dunamodmanager.core.plugins.models import DeploymentRecord

    db = DatabaseManager(tmp_path / "test_orderable_list_cache.sqlite")
    request.addfinalizer(db.close)
    db.profiles.ensure_default_profile("test_game")
    uid = _mod_identity(db, "test_game", "205")
    staging_base = tmp_path / "staging" / "test_game"
    mod_dir = staging_base / f"CachedMod_{uid}"
    (mod_dir / "archive" / "pc" / "mod").mkdir(parents=True)
    (mod_dir / "archive" / "pc" / "mod" / "a.archive").write_text("a", encoding="utf-8")
    (mod_dir / ".dmm_staged").write_text("cached.zip", encoding="utf-8")
    DeploymentManifest(
        mod_uid=uid,
        file_name="cached.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="archive/pc/mod/a.archive",
                source_rel_path="archive/pc/mod/a.archive",
                strategy="symlink",
            )
        ],
    ).save(mod_dir / ".dmm_manifest.json")

    db.save_local_file("test_game", uid, "cached.zip", status=ModStatus.ENABLED)
    db.profiles.update_single_profile_state(
        "test_game", "default", uid, "cached.zip", ModStatus.ENABLED
    )

    monkeypatch.setattr(config, "get_game_staging_dir", lambda _g: staging_base)
    plugin = _create_prefix_test_plugin(tmp_path / "game_dir")
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda _g: plugin)

    mock_mgr = MagicMock()
    mock_mgr.get_local_mods.return_value = [
        {"mod_uid": uid, "title": "CachedMod", "active_status": ModStatus.ENABLED}
    ]
    deploy_svc = DeployOrderService(db, manager=mock_mgr)

    load_calls = 0
    orig_load = DeploymentManifest.load

    def counted_load(path: Path):
        nonlocal load_calls
        load_calls += 1
        return orig_load(path)

    monkeypatch.setattr(DeploymentManifest, "load", staticmethod(counted_load))

    first = deploy_svc.get_ordered_mods("test_game")
    assert len(first) == 1
    assert first[0]["orderable_files"] == ["archive/pc/mod/a.archive"]
    assert load_calls == 1

    second = deploy_svc.get_ordered_mods("test_game")
    assert second[0]["orderable_files"] == ["archive/pc/mod/a.archive"]
    assert load_calls == 1

    deploy_svc.clear_orderable_cache()
    third = deploy_svc.get_ordered_mods("test_game")
    assert third[0]["orderable_files"] == ["archive/pc/mod/a.archive"]
    assert load_calls == 2


def test_deploy_order_service_relink_and_reorder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    monkeypatch.setattr(
        config, "get_game_staging_dir", lambda g: tmp_path / "staging" / "Test Game"
    )
    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    deployment_root = tmp_path / "game_dir"
    deployment_root.mkdir(parents=True, exist_ok=True)

    game_domain = "test_game"
    profile_id = "default"
    db.profiles.create_profile(game_domain, profile_id, "Default Profile")
    db.profiles.set_active_profile(game_domain, profile_id)

    plugin = _create_prefix_test_plugin(deployment_root)
    plugin_registry.register(plugin)

    # Set up staging for Mod 1
    staging_root = tmp_path / "staging" / "Test Game"
    mod1_dir = staging_root / f"ModA_{parent_1}"
    mod1_dir.mkdir(parents=True, exist_ok=True)
    f1 = mod1_dir / "archive" / "pc" / "mod" / "shared.archive"
    f1.parent.mkdir(parents=True, exist_ok=True)
    f1.write_text("MOD_A_CONTENT", encoding="utf-8")
    (mod1_dir / ".dmm_staged").write_text("modA.zip", encoding="utf-8")

    # Set up staging for Mod 2
    mod2_dir = staging_root / f"ModB_{parent_2}"
    mod2_dir.mkdir(parents=True, exist_ok=True)
    f2 = mod2_dir / "archive" / "pc" / "mod" / "shared.archive"
    f2.parent.mkdir(parents=True, exist_ok=True)
    f2.write_text("MOD_B_CONTENT", encoding="utf-8")
    (mod2_dir / ".dmm_staged").write_text("modB.zip", encoding="utf-8")

    service = DeployOrderService(db)

    service.apply_deploy_orders(
        game_domain,
        [(parent_1, DeployOrderTier.HEAD, 1, 100), (parent_2, DeployOrderTier.HEAD, 2, 110)],
        profile_id=profile_id,
        auto_relink=False,
    )

    # Mark both as enabled in DB and deploy
    db.save_local_file(game_domain, parent_1, "modA.zip", status=ModStatus.ENABLED)
    db.save_local_file(game_domain, parent_2, "modB.zip", status=ModStatus.ENABLED)

    stage_mod(mod1_dir, deployment_root, plugin=plugin, order_index=100, tier=DeployOrderTier.HEAD)
    stage_mod(mod2_dir, deployment_root, plugin=plugin, order_index=110, tier=DeployOrderTier.HEAD)

    dep1 = deployment_root / "archive" / "pc" / "mod" / "0100_shared.archive"
    dep2 = deployment_root / "archive" / "pc" / "mod" / "0110_shared.archive"
    assert dep1.is_symlink() and dep1.resolve() == f1.resolve()
    assert dep2.is_symlink() and dep2.resolve() == f2.resolve()

    # The second archive initially wins by sorting later.
    assert dep1.name < dep2.name

    # Now reorder: place Mod 2 first (index 10), Mod 1 second (index 20)
    service.reorder_mods(game_domain, [parent_2, parent_1], profile_id=profile_id, auto_relink=True)

    # Assert new order indices
    assert service.get_mod_order_index(game_domain, parent_2) == 10
    assert service.get_mod_order_index(game_domain, parent_1) == 20

    # Verify that symlink positions swapped target files
    # Position 0010_ now belongs to Mod 2 (f2)
    # Position 0020_ now belongs to Mod 1 (f1)
    new_dep2 = deployment_root / "archive" / "pc" / "mod" / "0010_shared.archive"
    new_dep1 = deployment_root / "archive" / "pc" / "mod" / "0020_shared.archive"
    assert new_dep2.is_symlink() and new_dep2.resolve() == f2.resolve()
    assert new_dep1.is_symlink() and new_dep1.resolve() == f1.resolve()
    assert not dep1.exists()
    assert not dep2.exists()

    # Verify staging files remain 100% pristine
    assert f1.read_text(encoding="utf-8") == "MOD_A_CONTENT"
    assert f2.read_text(encoding="utf-8") == "MOD_B_CONTENT"


def test_profile_duplicate_clones_deploy_order(tmp_path: Path, request) -> None:
    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    game_domain = "test_game"
    source_prof = "profile_main"
    db.profiles.create_profile(game_domain, source_prof, "Main Profile")

    service = DeployOrderService(db)
    service.set_mod_order(game_domain, parent_1, 100, profile_id=source_prof, auto_relink=False)
    service.set_mod_order(game_domain, parent_2, 110, profile_id=source_prof, auto_relink=False)

    prof_service = ProfileService(db)
    cloned_prof_id = prof_service.duplicate_profile(game_domain, source_prof, "Cloned Profile")

    # Cloned profile must contain identical mod priorities
    cloned_orders = db.deploy_order.get_ordered_mods(game_domain, cloned_prof_id)
    assert len(cloned_orders) == 2
    assert [row["mod_uid"] for row in cloned_orders] == [parent_1, parent_2]
    assert [row["order_index"] for row in cloned_orders] == [100, 110]


def test_deploy_order_service_filters_non_orderable_mods(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Test get_ordered_mods only populates and returns enabled mods
    matching deploy order target patterns.
    """
    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    parent_3 = _mod_identity(db, "test_game", "102")
    game_domain = "test_game"
    db.profiles.ensure_default_profile(game_domain)

    deployment_root = tmp_path / "game"
    plugin = _create_prefix_test_plugin(deployment_root)
    plugin_registry.register(plugin)

    staging_root = tmp_path / "staging"
    monkeypatch.setattr(
        "dunamodmanager.core.config.config.get_game_staging_dir",
        lambda _: staging_root,
    )

    # 1. Mod A: enabled with archive file (orderable)
    mod_a_dir = staging_root / f"ModA_{parent_1}"
    (mod_a_dir / "archive" / "pc" / "mod").mkdir(parents=True)
    (mod_a_dir / "archive" / "pc" / "mod" / "a.archive").write_text("archive data")
    (mod_a_dir / ".dmm_staged").write_text("ModA.zip")

    # 2. Mod B: enabled with pure script / CET file (NOT orderable)
    mod_b_dir = staging_root / f"ModB_{parent_2}"
    (mod_b_dir / "bin" / "x64" / "plugins" / "test_script_framework" / "mods" / "b").mkdir(
        parents=True
    )
    (
        mod_b_dir / "bin" / "x64" / "plugins" / "test_script_framework" / "mods" / "b" / "init.lua"
    ).write_text("lua")
    (mod_b_dir / ".dmm_staged").write_text("ModB.zip")

    # 3. Mod C: disabled with archive file (NOT enabled)
    mod_c_dir = staging_root / f"ModC_{parent_3}"
    (mod_c_dir / "archive" / "pc" / "mod").mkdir(parents=True)
    (mod_c_dir / "archive" / "pc" / "mod" / "c.archive").write_text("archive data")
    (mod_c_dir / ".dmm_staged").write_text("ModC.zip")

    mock_mgr = MagicMock()
    mock_mgr.get_local_mods.return_value = [
        {"mod_uid": parent_1, "name": "Mod A", "active_status": ModStatus.ENABLED},
        {"mod_uid": parent_2, "name": "Mod B", "active_status": ModStatus.ENABLED},
        {"mod_uid": parent_3, "name": "Mod C", "active_status": ModStatus.DOWNLOADED},
    ]

    service = DeployOrderService(db, manager=mock_mgr)
    ordered = service.get_ordered_mods(game_domain, populate_missing=True)

    # Only Mod A should be returned
    assert len(ordered) == 1
    assert ordered[0]["mod_uid"] == parent_1
    assert ordered[0]["title"] == "Mod A"


def test_deploy_order_service_pruning_and_contiguous_compaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Test get_ordered_mods and renumber_orders prune stale/non-orderable mods from DB
    and compact remaining orders so that there are no gaps or missing numbers.
    """
    db = DatabaseManager(tmp_path / "test_compact.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    parent_3 = _mod_identity(db, "test_game", "102")
    parent_4 = _mod_identity(db, "test_game", "103")
    parent_5 = _mod_identity(db, "test_game", "104")
    game_domain = "test_game"
    db.profiles.ensure_default_profile(game_domain)

    deployment_root = tmp_path / "game"
    deployment_root.mkdir(parents=True, exist_ok=True)
    plugin = _create_prefix_test_plugin(deployment_root)
    plugin.deploy_order.step_size = 1
    plugin_registry.register(plugin)

    staging_root = tmp_path / "staging"
    monkeypatch.setattr(
        "dunamodmanager.core.config.config.get_game_staging_dir",
        lambda _: staging_root,
    )

    # Mod 1: Non-orderable (e.g. CET)
    mod1_dir = staging_root / f"Mod1_{parent_1}"
    (mod1_dir / "bin" / "x64" / "plugins" / "test_script_framework").mkdir(parents=True)
    (mod1_dir / "bin" / "x64" / "plugins" / "test_script_framework" / "init.lua").write_text("lua")
    (mod1_dir / ".dmm_staged").write_text("mod1.zip")

    # Mod 2: Orderable (TestVehicle 1)
    mod2_dir = staging_root / f"TestVehicle1_{parent_2}"
    (mod2_dir / "archive" / "pc" / "mod").mkdir(parents=True)
    (mod2_dir / "archive" / "pc" / "mod" / "vehicle1.archive").write_text("archive")
    (mod2_dir / ".dmm_staged").write_text("mod2.zip")

    # Mod 3: Orderable (TestVehicle 2)
    mod3_dir = staging_root / f"TestVehicle2_{parent_3}"
    (mod3_dir / "archive" / "pc" / "mod").mkdir(parents=True)
    (mod3_dir / "archive" / "pc" / "mod" / "vehicle2.archive").write_text("archive")
    (mod3_dir / ".dmm_staged").write_text("mod3.zip")

    # Mod 4: Non-orderable (TestScript)
    mod4_dir = staging_root / f"Mod4_{parent_4}"
    (mod4_dir / "r6" / "scripts").mkdir(parents=True)
    (mod4_dir / "r6" / "scripts" / "init.reds").write_text("reds")
    (mod4_dir / ".dmm_staged").write_text("mod4.zip")

    # Mod 6: Orderable (Airdrops)
    mod6_dir = staging_root / f"Airdrops_{parent_5}"
    (mod6_dir / "archive" / "pc" / "mod").mkdir(parents=True)
    (mod6_dir / "archive" / "pc" / "mod" / "airdrops.archive").write_text("archive")
    (mod6_dir / ".dmm_staged").write_text("mod6.zip")

    # Pre-populate DB with gap-ridden orders:
    # 1: Mod 1 (CET)
    # 2: Mod 2 (TestVehicle 1)
    # 3: Mod 3 (TestVehicle 2)
    # 4: Mod 4 (TestScript)
    # 6: Mod 6 (Airdrops)
    db.deploy_order.set_mod_order(game_domain, "default", parent_1, 1)
    db.deploy_order.set_mod_order(game_domain, "default", parent_2, 2)
    db.deploy_order.set_mod_order(game_domain, "default", parent_3, 3)
    db.deploy_order.set_mod_order(game_domain, "default", parent_4, 4)
    db.deploy_order.set_mod_order(game_domain, "default", parent_5, 6)

    # Register local file records in DB with status ENABLED
    db.save_local_file(game_domain, parent_1, "mod1.zip", status=ModStatus.ENABLED)
    db.save_local_file(game_domain, parent_2, "mod2.zip", status=ModStatus.ENABLED)
    db.save_local_file(game_domain, parent_3, "mod3.zip", status=ModStatus.ENABLED)
    db.save_local_file(game_domain, parent_4, "mod4.zip", status=ModStatus.ENABLED)
    db.save_local_file(game_domain, parent_5, "mod6.zip", status=ModStatus.ENABLED)

    mock_mgr = MagicMock()
    mock_mgr.get_local_mods.return_value = [
        {"mod_uid": parent_1, "name": "Mod1", "title": "Mod1", "active_status": ModStatus.ENABLED},
        {
            "mod_uid": parent_2,
            "name": "TestVehicle1",
            "title": "TestVehicle1",
            "active_status": ModStatus.ENABLED,
        },
        {
            "mod_uid": parent_3,
            "name": "TestVehicle2",
            "title": "TestVehicle2",
            "active_status": ModStatus.ENABLED,
        },
        {"mod_uid": parent_4, "name": "Mod4", "title": "Mod4", "active_status": ModStatus.ENABLED},
        {
            "mod_uid": parent_5,
            "name": "Airdrops",
            "title": "Airdrops",
            "active_status": ModStatus.ENABLED,
        },
    ]

    service = DeployOrderService(db, manager=mock_mgr)

    # get_ordered_mods is a pure read query: it returns active orderable mods 2, 3, 6
    # without mutating the database or erasing rows for 1 and 4
    ordered = service.get_ordered_mods(game_domain, populate_missing=True)

    assert len(ordered) == 3
    assert [m["mod_uid"] for m in ordered] == [parent_2, parent_3, parent_5]
    assert [m["order_index"] for m in ordered] == [2, 3, 6]

    # Verify read query did not delete records 1 and 4 from DB
    assert db.deploy_order.get_mod_order_index(game_domain, "default", parent_1) == 1
    assert db.deploy_order.get_mod_order_index(game_domain, "default", parent_4) == 4

    # Verify progress callback during relink_all_orders
    progress_calls: list[tuple[int, int, str]] = []
    service.relink_all_orders(
        game_domain,
        progress_callback=lambda cur, tot, item: progress_calls.append((cur, tot, item)),
    )
    assert len(progress_calls) == 3
    assert progress_calls[-1] == (3, 3, parent_5)


def test_deploy_order_service_apply_deploy_orders(tmp_path: Path, request) -> None:
    """Test apply_deploy_orders sets batch orders and triggers relink."""
    db = DatabaseManager(tmp_path / "test_apply.sqlite")
    request.addfinalizer(db.close)
    game_domain = "test_game"
    db.profiles.ensure_default_profile(game_domain)

    deployment_root = tmp_path / "game"
    deployment_root.mkdir(parents=True, exist_ok=True)
    plugin = _create_prefix_test_plugin(deployment_root)
    plugin_registry.register(plugin)

    parent_1 = _mod_identity(db, game_domain, "101")
    parent_2 = _mod_identity(db, game_domain, "202")
    service = DeployOrderService(db)
    orders = [(parent_1, 1), (parent_2, 2)]
    service.apply_deploy_orders(game_domain, orders, auto_relink=False)

    assert service.get_mod_order_index(game_domain, parent_1) == 1
    assert service.get_mod_order_index(game_domain, parent_2) == 2


def test_deploy_order_service_tiered_and_conflict_dag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Verify tiered placement, DAG topological sorting, and cycle detection."""
    from dunamodmanager.core.models.enums import DeployOrderTier
    from dunamodmanager.core.services.conflict_service import ConflictService

    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    parent_3 = _mod_identity(db, "test_game", "102")
    parent_4 = _mod_identity(db, "test_game", "103")
    parent_5 = _mod_identity(db, "test_game", "104")
    parent_6 = _mod_identity(db, "test_game", "105")
    parent_7 = _mod_identity(db, "test_game", "106")
    deployment_root = tmp_path / "game_dir"
    deployment_root.mkdir(parents=True)
    game_domain = "test_game"

    plugin = _create_prefix_test_plugin(deployment_root)
    plugin.domain_name = game_domain
    plugin.game_id = game_domain
    plugin.deploy_order.strategy = "sequential_index"
    plugin_registry.register(plugin)

    service = DeployOrderService(db)
    conflict_service = ConflictService(db)
    request.addfinalizer(conflict_service.close)

    # Populate 3 mods in BODY
    db.deploy_order.set_mod_order(
        game_domain, parent_7, parent_1, 1010, tier=DeployOrderTier.BODY, tier_index=1
    )
    db.deploy_order.set_mod_order(
        game_domain, parent_7, parent_2, 1020, tier=DeployOrderTier.BODY, tier_index=2
    )
    db.deploy_order.set_mod_order(
        game_domain, parent_7, parent_3, 1030, tier=DeployOrderTier.BODY, tier_index=3
    )

    # Move mod_a to HEAD and mod_c to TAIL
    service.set_mod_tier(game_domain, parent_1, DeployOrderTier.HEAD, auto_relink=False)
    service.set_mod_tier(game_domain, parent_3, DeployOrderTier.TAIL, auto_relink=False)

    ordered = service.get_ordered_mods(game_domain, populate_missing=False)
    assert [(item["mod_uid"], item["tier"]) for item in ordered] == [
        (parent_1, DeployOrderTier.HEAD),
        (parent_2, DeployOrderTier.BODY),
        (parent_3, DeployOrderTier.TAIL),
    ]

    # Now test conflict topological sorting within BODY:
    # Add mod_x, mod_y, mod_z into BODY
    db.deploy_order.set_mod_order(
        game_domain, parent_7, parent_4, 1010, tier=DeployOrderTier.BODY, tier_index=1
    )
    db.deploy_order.set_mod_order(
        game_domain, parent_7, parent_5, 1020, tier=DeployOrderTier.BODY, tier_index=2
    )
    db.deploy_order.set_mod_order(
        game_domain, parent_7, parent_6, 1030, tier=DeployOrderTier.BODY, tier_index=3
    )

    # In last_wins rule (last loads wins): mod_x dominates mod_y -> mod_x must load AFTER mod_y
    # And mod_y dominates mod_z -> mod_y must load AFTER mod_z
    # Expected order: mod_z, mod_y, mod_x
    db.overwrites.set_mod_overwrite(game_domain, parent_7, parent_4, parent_5)
    db.overwrites.set_mod_overwrite(game_domain, parent_7, parent_5, parent_6)

    # Verify cycle detection: mod_z dominating mod_x would cause a cycle!
    assert conflict_service.would_create_cycle(game_domain, parent_7, parent_6, parent_4) is True
    assert conflict_service.would_create_cycle(game_domain, parent_7, parent_4, parent_6) is False

    # Calling sort_body_by_conflicts on sparse prefix plugin raises ValueError:
    plugin.deploy_order.strategy = "prefix_rename"
    with pytest.raises(ValueError, match="Sparse prefix ordering"):
        service.sort_body_by_conflicts(game_domain, auto_relink=False)

    # In a linear strategy plugin (e.g. sequential_index), sort_body_by_conflicts succeeds:
    plugin.deploy_order.strategy = "sequential_index"
    service.sort_body_by_conflicts(game_domain, auto_relink=False)
    body_rows = db.deploy_order.get_mods_by_tier(game_domain, parent_7, DeployOrderTier.BODY)
    body_ids = [r["mod_uid"] for r in body_rows]
    # mod_z must appear before mod_y, and mod_y before mod_x
    assert body_ids.index(parent_6) < body_ids.index(parent_5) < body_ids.index(parent_4)


def test_unordered_by_default_and_zero_db_bloat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Verify mods default to UNORDERED without DB records or numeric prefixes."""
    deployment_root = tmp_path / "game_dir"
    deployment_root.mkdir(parents=True, exist_ok=True)
    staging_base = tmp_path / "staging" / "test_game"
    staging_base.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "get_game_staging_dir", lambda g: staging_base)

    plugin = _create_prefix_test_plugin(deployment_root)
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda g: plugin)

    db = DatabaseManager(tmp_path / "test_unordered.sqlite")
    request.addfinalizer(db.close)
    parent_2 = _mod_identity(db, "test_game", "101")
    mod_dir = staging_base / f"NormalMod_{parent_2}"
    archive_file = mod_dir / "archive" / "pc" / "mod" / "normal.archive"
    archive_file.parent.mkdir(parents=True, exist_ok=True)
    archive_file.write_text("DATA", encoding="utf-8")

    game_domain = "test_game"
    db.profiles.ensure_default_profile(game_domain)

    mock_mgr = MagicMock()
    mock_mgr.get_local_mods.return_value = [
        {
            "mod_uid": parent_2,
            "name": "NormalMod",
            "title": "NormalMod",
            "active_status": ModStatus.ENABLED,
        }
    ]

    service = DeployOrderService(db, manager=mock_mgr)

    # 1. get_ordered_mods returns mod in UNORDERED tier with order_index=None
    ordered = service.get_ordered_mods(game_domain, populate_missing=True)
    assert len(ordered) == 1
    assert ordered[0]["mod_uid"] == parent_2
    assert ordered[0]["tier"] == DeployOrderTier.UNORDERED
    assert ordered[0]["order_index"] is None

    # 2. Database table mod_deploy_order must remain COMPLETELY EMPTY!
    assert db.deploy_order.get_ordered_mods(game_domain, "default") == []

    # 3. stage_mod with UNORDERED tier creates symlink with original name
    deployed = stage_mod(
        mod_dir,
        deployment_root,
        plugin=plugin,
        order_index=None,
        tier=DeployOrderTier.UNORDERED,
    )
    assert len(deployed) == 1
    expected_link = deployment_root / "archive" / "pc" / "mod" / "normal.archive"
    assert expected_link.is_symlink()
    assert expected_link.resolve() == archive_file.resolve()


def test_get_ordered_mods_read_purity_disabled_mods(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Verify get_ordered_mods is a pure read query and never deletes DB rows for disabled mods."""
    db = DatabaseManager(tmp_path / "test_read_purity.sqlite")
    request.addfinalizer(db.close)
    parent_2 = _mod_identity(db, "test_game", "101")
    parent_3 = _mod_identity(db, "test_game", "102")
    parent_4 = _mod_identity(db, "test_game", "103")
    game_domain = "test_game"
    db.profiles.ensure_default_profile(game_domain)

    deployment_root = tmp_path / "game"
    deployment_root.mkdir(parents=True, exist_ok=True)
    plugin = _create_prefix_test_plugin(deployment_root)
    plugin.domain_name = game_domain
    plugin_registry.register(plugin)

    staging_root = tmp_path / "staging"
    monkeypatch.setattr(
        "dunamodmanager.core.config.config.get_game_staging_dir",
        lambda _: staging_root,
    )

    # Mod 1: Orderable, explicitly in HEAD (100)
    mod1_dir = staging_root / f"Mod1_{parent_2}"
    (mod1_dir / "archive" / "pc" / "mod").mkdir(parents=True)
    (mod1_dir / "archive" / "pc" / "mod" / "mod1.archive").write_text("mod1")
    (mod1_dir / ".dmm_staged").write_text("mod1.zip")

    # Mod 2: Orderable, explicitly in BODY (1000)
    mod2_dir = staging_root / f"Mod2_{parent_3}"
    (mod2_dir / "archive" / "pc" / "mod").mkdir(parents=True)
    (mod2_dir / "archive" / "pc" / "mod" / "mod2.archive").write_text("mod2")
    (mod2_dir / ".dmm_staged").write_text("mod2.zip")

    # Mod 3: Orderable, explicitly in TAIL (9000)
    mod3_dir = staging_root / f"Mod3_{parent_4}"
    (mod3_dir / "archive" / "pc" / "mod").mkdir(parents=True)
    (mod3_dir / "archive" / "pc" / "mod" / "mod3.archive").write_text("mod3")
    (mod3_dir / ".dmm_staged").write_text("mod3.zip")

    # Persist explicit tiered orders in DB
    db.deploy_order.set_batch_mod_orders(
        game_domain,
        "default",
        [
            (parent_2, DeployOrderTier.HEAD, 1, 100),
            (parent_3, DeployOrderTier.BODY, 1, 1000),
            (parent_4, DeployOrderTier.TAIL, 1, 9000),
        ],
    )

    # Initial state: Mod 1 is DISABLED, Mods 2 and 3 are ENABLED
    mock_mgr = MagicMock()
    mock_mgr.get_local_mods.return_value = [
        {
            "mod_uid": parent_2,
            "name": "Mod1",
            "title": "Mod1",
            "active_status": ModStatus.DOWNLOADED,
        },
        {"mod_uid": parent_3, "name": "Mod2", "title": "Mod2", "active_status": ModStatus.ENABLED},
        {"mod_uid": parent_4, "name": "Mod3", "title": "Mod3", "active_status": ModStatus.ENABLED},
    ]

    service = DeployOrderService(db, manager=mock_mgr)

    # 1. Query deploy order: Mod 1 should be excluded from active returned results
    ordered = service.get_ordered_mods(game_domain, populate_missing=True)
    assert len(ordered) == 2
    assert [m["mod_uid"] for m in ordered] == [parent_3, parent_4]

    # 2. Database records for Mod 1 must NOT be deleted or mutated!
    mod1_info = db.deploy_order.get_mod_tier_info(game_domain, "default", parent_2)
    assert mod1_info is not None
    assert mod1_info["tier"] == DeployOrderTier.HEAD
    assert mod1_info["order_index"] == 100

    # 3. Re-enable Mod 1: its HEAD placement must be fully preserved and restored
    mock_mgr.get_local_mods.return_value = [
        {"mod_uid": parent_2, "name": "Mod1", "title": "Mod1", "active_status": ModStatus.ENABLED},
        {"mod_uid": parent_3, "name": "Mod2", "title": "Mod2", "active_status": ModStatus.ENABLED},
        {"mod_uid": parent_4, "name": "Mod3", "title": "Mod3", "active_status": ModStatus.ENABLED},
    ]
    restored_ordered = service.get_ordered_mods(game_domain, populate_missing=True)
    assert len(restored_ordered) == 3
    tier_by_id = {m["mod_uid"]: (m["tier"], m["order_index"]) for m in restored_ordered}
    assert tier_by_id[parent_2] == (DeployOrderTier.HEAD, 100)
    assert tier_by_id[parent_3] == (DeployOrderTier.BODY, 1000)
    assert tier_by_id[parent_4] == (DeployOrderTier.TAIL, 9000)


def test_relink_mod_preserves_non_orderable_links(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Test surgical relinking updates only orderable links, leaving others untouched."""
    deployment_root = tmp_path / "game_dir"
    deployment_root.mkdir(parents=True, exist_ok=True)
    staging_base = tmp_path / "staging" / "test_game"
    staging_base.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "get_game_staging_dir", lambda g: staging_base)

    plugin = BaseGamePlugin(
        game_id="Test Game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=deployment_root,
        deployment_rules=[
            DeploymentRule(pattern="**", strategy="symlink"),
        ],
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            rule="last_wins",
            target_patterns=["mods/*.pak"],
            prefix_format="{index:04d}_",
            step_size=10,
        ),
    )
    plugin_registry.register(plugin)

    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    uid = _mod_identity(db, "test_game", "101")
    mod_dir = staging_base / f"MyMod_{uid}"
    (mod_dir / "mods").mkdir(parents=True, exist_ok=True)
    (mod_dir / "bin").mkdir(parents=True, exist_ok=True)

    orderable_src = mod_dir / "mods" / "assets.pak"
    orderable_src.write_text("PAK_CONTENT", encoding="utf-8")
    non_orderable_src = mod_dir / "bin" / "engine.dll"
    non_orderable_src.write_text("DLL_CONTENT", encoding="utf-8")
    (mod_dir / ".dmm_staged").write_text("mod101.zip", encoding="utf-8")

    # Initial stage with HEAD prefix 0100_
    stage_mod(mod_dir, deployment_root, plugin=plugin, order_index=100, tier="HEAD")

    deployed_pak = deployment_root / "mods" / "0100_assets.pak"
    deployed_dll = deployment_root / "bin" / "engine.dll"
    assert deployed_pak.is_symlink() and deployed_pak.resolve() == orderable_src.resolve()
    assert deployed_dll.is_symlink() and deployed_dll.resolve() == non_orderable_src.resolve()

    # Record the inode of the non-orderable symlink
    dll_stat_before = deployed_dll.lstat()

    manifest_path = mod_dir / ".dmm_manifest.json"
    assert manifest_path.exists()
    manifest_before = DeploymentManifest.load(manifest_path)
    pak_records = [r for r in manifest_before.deployed_files if "assets.pak" in r.rel_path]
    dll_records = [r for r in manifest_before.deployed_files if "engine.dll" in r.rel_path]
    assert len(pak_records) == 1 and pak_records[0].rel_path == "mods/0100_assets.pak"
    assert len(dll_records) == 1 and dll_records[0].rel_path == "bin/engine.dll"

    service = DeployOrderService(db)
    db.save_local_file("test_game", uid, "mod101.zip", status=ModStatus.ENABLED)
    db.deploy_order.set_mod_order("test_game", "default", uid, 110, tier=DeployOrderTier.HEAD)

    # Surgically relink to new prefix 0110_
    touched = service.relink_mod("test_game", uid, profile_id="default", staging_dir=mod_dir)
    new_deployed_pak = deployment_root / "mods" / "0110_assets.pak"
    assert touched == [new_deployed_pak]
    assert not deployed_pak.exists()
    assert new_deployed_pak.is_symlink() and new_deployed_pak.resolve() == orderable_src.resolve()

    # Non-orderable symlink must NOT have been unlinked or touched
    assert deployed_dll.exists()
    assert deployed_dll.lstat().st_ino == dll_stat_before.st_ino

    # Manifest must reflect the new path for orderable while preserving non-orderable file
    manifest_after = DeploymentManifest.load(manifest_path)
    pak_after = [r for r in manifest_after.deployed_files if "assets.pak" in r.rel_path]
    dll_after = [r for r in manifest_after.deployed_files if "engine.dll" in r.rel_path]
    assert len(pak_after) == 1 and pak_after[0].rel_path == "mods/0110_assets.pak"
    assert len(dll_after) == 1 and dll_after[0].rel_path == "bin/engine.dll"


def test_standalone_deploy_order_service_db_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Verify standalone DeployOrderService(db) without manager filters disabled mods and
    resolves enabled orderable mods via database fallback (local_files / mod_profile_states).
    """
    db = DatabaseManager(tmp_path / "test_standalone.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "testgame", "100")
    parent_2 = _mod_identity(db, "testgame", "101")
    parent_3 = _mod_identity(db, "testgame", "102")
    parent_4 = _mod_identity(db, "testgame", "103")
    game_domain = "testgame"
    profile_id = "default"
    db.profiles.ensure_default_profile(game_domain)

    deployment_root = tmp_path / "game_dir"
    deployment_root.mkdir(parents=True)
    staging_root = tmp_path / "staging" / "testgame"
    staging_root.mkdir(parents=True)

    monkeypatch.setattr(config, "get_game_staging_dir", lambda _: staging_root)

    plugin = BaseGamePlugin(
        game_id="TestGame",
        domain_name=game_domain,
        display_name="Test Game",
        deployment_root=deployment_root,
        deployment_rules=[DeploymentRule(pattern="**", strategy="symlink")],
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            target_patterns=["archive/*.pak"],
            step_size=10,
        ),
    )
    plugin_registry.register(plugin)

    # Mod 1: Enabled in local_files with orderable file
    mod1_dir = staging_root / f"Mod1_{parent_1}"
    (mod1_dir / "archive").mkdir(parents=True)
    (mod1_dir / "archive" / "mod1.pak").write_text("PAK1")
    (mod1_dir / ".dmm_staged").write_text("mod1.zip")
    db.save_local_file(game_domain, parent_1, "mod1.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata(game_domain, parent_1, {"name": "Mod 1"})

    # Mod 2: Disabled in local_files (DOWNLOADED) with orderable file
    mod2_dir = staging_root / f"Mod2_{parent_2}"
    (mod2_dir / "archive").mkdir(parents=True)
    (mod2_dir / "archive" / "mod2.pak").write_text("PAK2")
    (mod2_dir / ".dmm_staged").write_text("mod2.zip")
    db.save_local_file(game_domain, parent_2, "mod2.zip", status=ModStatus.DOWNLOADED)
    db.save_mod_metadata(game_domain, parent_2, {"name": "Mod 2"})

    # Mod 3: Enabled in local_files but overridden as DOWNLOADED in mod_profile_states
    mod3_dir = staging_root / f"Mod3_{parent_3}"
    (mod3_dir / "archive").mkdir(parents=True)
    (mod3_dir / "archive" / "mod3.pak").write_text("PAK3")
    (mod3_dir / ".dmm_staged").write_text("mod3.zip")
    db.save_local_file(game_domain, parent_3, "mod3.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata(game_domain, parent_3, {"name": "Mod 3"})
    db.profiles.update_single_profile_state(
        game_domain, profile_id, parent_3, "mod3.zip", ModStatus.DOWNLOADED
    )

    # Mod 4: Disabled in local_files but overridden as ENABLED in mod_profile_states
    mod4_dir = staging_root / f"Mod4_{parent_4}"
    (mod4_dir / "archive").mkdir(parents=True)
    (mod4_dir / "archive" / "mod4.pak").write_text("PAK4")
    (mod4_dir / ".dmm_staged").write_text("mod4.zip")
    db.save_local_file(game_domain, parent_4, "mod4.zip", status=ModStatus.DOWNLOADED)
    db.save_mod_metadata(game_domain, parent_4, {"name": "Mod 4"})
    db.profiles.update_single_profile_state(
        game_domain, profile_id, parent_4, "mod4.zip", ModStatus.ENABLED
    )

    service = DeployOrderService(db, manager=None)
    ordered = service.get_ordered_mods(game_domain, profile_id=profile_id, populate_missing=True)

    returned_ids = [m["mod_uid"] for m in ordered]
    assert parent_1 in returned_ids
    assert parent_4 in returned_ids
    assert parent_2 not in returned_ids
    assert parent_3 not in returned_ids


def test_get_enabled_staging_dirs_requires_enabled_profile_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_db: DatabaseManager
) -> None:
    game_domain = "test_game"
    profile_id = "default"
    mod_uid = _mod_identity(isolated_db, game_domain, "101")
    isolated_db.profiles.ensure_default_profile(game_domain)
    staging_root = tmp_path / "staging"
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _: staging_root)
    staging_dir = staging_root / f"SampleMod_{mod_uid}"
    staging_dir.mkdir(parents=True)
    file_name = "sample.zip"
    (staging_dir / ".dmm_staged").write_text(file_name, encoding="utf-8")
    (staging_dir / "asset.pak").write_text("asset", encoding="utf-8")
    service = DeployOrderService(isolated_db)

    assert service.get_enabled_staging_dirs(game_domain, mod_uid, profile_id) == []

    isolated_db.save_local_file(game_domain, mod_uid, file_name, status=ModStatus.ENABLED)
    assert service.get_enabled_staging_dirs(game_domain, mod_uid, profile_id) == [staging_dir]

    isolated_db.profiles.update_single_profile_state(
        game_domain, profile_id, mod_uid, file_name, ModStatus.DISABLED
    )
    assert service.get_enabled_staging_dirs(game_domain, mod_uid, profile_id) == []


def test_get_enabled_staging_dirs_propagates_database_error(
    monkeypatch: pytest.MonkeyPatch, isolated_db: DatabaseManager
) -> None:
    error = sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(isolated_db, "get_connection", MagicMock(side_effect=error))

    with pytest.raises(sqlite3.OperationalError) as exc_info:
        DeployOrderService(isolated_db).get_enabled_staging_dirs(
            "test_game", _fixture_uid("101"), profile_id="default"
        )

    assert exc_info.value is error


def test_get_ordered_mods_chronological_tiers_and_linear_indices(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Verify get_ordered_mods returns strict chronological tier order (HEAD -> BODY -> TAIL)
    and assigns non-None order_index and sequential tier_index for BODY mods in linear mode.
    """
    db = DatabaseManager(tmp_path / "test_linear.sqlite")
    request.addfinalizer(db.close)
    game_domain = "testlinear"
    profile_id = "default"
    db.profiles.ensure_default_profile(game_domain)

    deployment_root = tmp_path / "game_dir"
    deployment_root.mkdir(parents=True)
    staging_root = tmp_path / "staging" / "testlinear"
    staging_root.mkdir(parents=True)

    monkeypatch.setattr(config, "get_game_staging_dir", lambda _: staging_root)

    plugin = BaseGamePlugin(
        game_id="TestLinear",
        domain_name=game_domain,
        display_name="Test Linear",
        deployment_root=deployment_root,
        deployment_rules=[DeploymentRule(pattern="**", strategy="symlink")],
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="plugins_txt",
            target_patterns=["Data/*.esp"],
            step_size=10,
        ),
    )
    plugin_registry.register(plugin)

    head, first, second, tail = [
        _mod_identity(db, game_domain, raw) for raw in ("10", "20", "30", "90")
    ]

    # 4 orderable mods
    for mid, name in [
        (head, "HeadMod"),
        (first, "Body1Mod"),
        (second, "Body2Mod"),
        (tail, "TailMod"),
    ]:
        d = staging_root / f"{name}_{mid}"
        (d / "Data").mkdir(parents=True)
        (d / "Data" / f"{name}.esp").write_text("ESP")
        (d / ".dmm_staged").write_text(f"{name}.zip")
        db.save_local_file(game_domain, mid, f"{name}.zip", status=ModStatus.ENABLED)
        db.save_mod_metadata(game_domain, mid, {"name": name})

    # Persist Head (100), Body1 (1000), Tail (9000). Leave Body2 UNPERSISTED.
    db.deploy_order.set_batch_mod_orders(
        game_domain,
        profile_id,
        [
            (head, DeployOrderTier.HEAD, 1, 100),
            (first, DeployOrderTier.BODY, 1, 1000),
            (tail, DeployOrderTier.TAIL, 1, 9000),
        ],
    )

    service = DeployOrderService(db, manager=None)
    ordered = service.get_ordered_mods(game_domain, profile_id=profile_id, populate_missing=True)

    # Strict chronological tier order: HEAD -> BODY -> TAIL
    returned_ids = [m["mod_uid"] for m in ordered]
    assert returned_ids == [head, first, second, tail]

    by_id = {m["mod_uid"]: m for m in ordered}
    assert by_id[head]["tier"] == DeployOrderTier.HEAD
    assert by_id[head]["order_index"] == 100
    assert by_id[head]["tier_index"] == 1

    assert by_id[first]["tier"] == DeployOrderTier.BODY
    assert by_id[first]["order_index"] == 1000
    assert by_id[first]["tier_index"] == 1

    # Unpersisted Body2 must have non-None order_index and sequential tier_index
    assert by_id[second]["tier"] == DeployOrderTier.BODY
    assert by_id[second]["order_index"] == 1010
    assert by_id[second]["tier_index"] == 2

    assert by_id[tail]["tier"] == DeployOrderTier.TAIL
    assert by_id[tail]["order_index"] == 9000
    assert by_id[tail]["tier_index"] == 1

    # Zero DB bloat invariant: unpersisted mod 30 was NOT written to DB during query
    assert db.deploy_order.get_mod_tier_info(game_domain, profile_id, second) is None


def test_sort_body_by_conflicts_unpersisted_active_mods(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Sort unpersisted BODY mods using both overwrite and dependency order."""
    db = DatabaseManager(tmp_path / "test_sort_unpersisted.sqlite")
    request.addfinalizer(db.close)
    game_domain = "testsort"
    profile_id = "default"
    db.profiles.ensure_default_profile(game_domain)

    deployment_root = tmp_path / "game_dir"
    deployment_root.mkdir(parents=True)
    staging_root = tmp_path / "staging" / "testsort"
    staging_root.mkdir(parents=True)

    monkeypatch.setattr(config, "get_game_staging_dir", lambda _: staging_root)

    plugin = BaseGamePlugin(
        game_id="TestSort",
        domain_name=game_domain,
        display_name="Test Sort",
        deployment_root=deployment_root,
        deployment_rules=[DeploymentRule(pattern="**", strategy="symlink")],
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="plugins_txt",
            rule="last_wins",
            target_patterns=["Data/*.esp"],
            step_size=20,
        ),
    )
    plugin_registry.register(plugin)

    first = _mod_identity(db, game_domain, "101")
    second = _mod_identity(db, game_domain, "102")
    required = _mod_identity(db, game_domain, "103")

    for mid, name in [(first, "ModA"), (second, "ModB"), (required, "ModC")]:
        d = staging_root / f"{name}_{mid}"
        (d / "Data").mkdir(parents=True)
        (d / "Data" / f"{name}.esp").write_text("ESP")
        (d / ".dmm_staged").write_text(f"{name}.zip")
        db.save_local_file(game_domain, mid, f"{name}.zip", status=ModStatus.ENABLED)
        db.save_mod_metadata(game_domain, mid, {"name": name})

    # Mod B dominates Mod A: in last_wins, Mod A loads first, Mod B loads second
    db.overwrites.set_mod_overwrite(game_domain, profile_id, second, first)
    db.requirements.save_mod_requirements(
        game_domain, first, [{"req_mod_uid": required, "req_mod_name": "ModC"}]
    )

    # mod_deploy_order is initially completely empty
    assert len(db.deploy_order.get_ordered_mods(game_domain, profile_id)) == 0

    service = DeployOrderService(db, manager=None)
    service.sort_body_by_conflicts(game_domain, profile_id=profile_id, auto_relink=False)

    body_rows = db.deploy_order.get_mods_by_tier(game_domain, profile_id, DeployOrderTier.BODY)
    assert [r["mod_uid"] for r in body_rows] == [required, first, second]
    assert [int(r["order_index"]) for r in body_rows] == [1020, 1040, 1060]


def test_enable_mod_persists_body_order_in_linear_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Verify ModService.enable_mod assigns and persists BODY order index for unpersisted
    orderable mods in Total Linear Mode (not uses_prefix_rename).
    """
    from dunamodmanager.core.services.mod_service import ModService

    db = DatabaseManager(tmp_path / "test_enable_linear.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "testlinear_enable", "100")
    game_domain = "testlinear_enable"
    profile_id = "default"
    db.profiles.ensure_default_profile(game_domain)

    deployment_root = tmp_path / "game_dir"
    deployment_root.mkdir(parents=True)
    staging_root = tmp_path / "staging" / "testlinear_enable"
    staging_root.mkdir(parents=True)

    monkeypatch.setattr(config, "get_game_staging_dir", lambda _: staging_root)

    plugin = BaseGamePlugin(
        game_id="TestLinearEnable",
        domain_name=game_domain,
        display_name="Test Linear Enable",
        deployment_root=deployment_root,
        deployment_rules=[DeploymentRule(pattern="**", strategy="symlink")],
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="plugins_txt",
            target_patterns=["Data/*.esp"],
            step_size=15,
        ),
    )
    plugin_registry.register(plugin)

    mod_dir = staging_root / f"LinearMod_{parent_1}"
    (mod_dir / "Data").mkdir(parents=True)
    from tests.unit.core.test_bethesda_header_parser import _build_tes4_record

    (mod_dir / "Data" / "plugin.esp").write_bytes(_build_tes4_record())
    (mod_dir / ".dmm_staged").write_text("mod201.zip")
    db.save_local_file(game_domain, parent_1, "mod201.zip", status=ModStatus.DOWNLOADED)

    mod_svc = ModService(db)
    mod_svc.enable_mod(game_domain, parent_1, "LinearMod", "mod201.zip", profile_id=profile_id)

    # Verify BODY order was persisted
    tier_info = db.deploy_order.get_mod_tier_info(game_domain, profile_id, parent_1)
    assert tier_info is not None
    assert tier_info["tier"] == DeployOrderTier.BODY
    assert tier_info["order_index"] == 1015
    assert tier_info["tier_index"] == 1


def test_apply_profile_loadout_surgically_relinks_without_reloading_non_orderable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Verify ProfileService.apply_profile_loadout surgically relinks orderable files in to_reorder
    without disabling/re-enabling non-orderable files.
    """
    from unittest.mock import MagicMock

    from dunamodmanager.core.services.profile_service import ProfileService

    db = DatabaseManager(tmp_path / "test_prof_relink.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "testgame", "100")
    game_domain = "testgame"
    profile_a = "prof_a"
    profile_b = "prof_b"
    db.profiles.create_profile(game_domain, profile_a, "Profile A")
    db.profiles.create_profile(game_domain, profile_b, "Profile B")
    db.profiles.set_active_profile(game_domain, profile_a)

    deployment_root = tmp_path / "game_dir"
    deployment_root.mkdir(parents=True)
    staging_root = tmp_path / "staging" / "testgame"
    staging_root.mkdir(parents=True)

    monkeypatch.setattr(config, "get_game_staging_dir", lambda _: staging_root)

    plugin = BaseGamePlugin(
        game_id="TestGame",
        domain_name=game_domain,
        display_name="Test Game",
        deployment_root=deployment_root,
        deployment_rules=[DeploymentRule(pattern="**", strategy="symlink")],
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            target_patterns=["archive/*.pak"],
            prefix_format="{index:04d}_",
            tail_prefix_format="~{index:04d}_",
            step_size=10,
        ),
    )
    plugin_registry.register(plugin)

    # Mod 1 has orderable file archive/mod1.pak and non-orderable file bin/engine.dll
    mod1_dir = staging_root / f"Mod1_{parent_1}"
    (mod1_dir / "archive").mkdir(parents=True)
    (mod1_dir / "archive" / "mod1.pak").write_text("PAK_DATA")
    (mod1_dir / "bin").mkdir(parents=True)
    (mod1_dir / "bin" / "engine.dll").write_text("DLL_DATA")
    (mod1_dir / ".dmm_staged").write_text("mod1.zip")

    # In Profile A: Mod 1 is ENABLED with HEAD index 100
    db.save_local_file(game_domain, parent_1, "mod1.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata(game_domain, parent_1, {"name": "Mod 1"})
    db.profiles.update_single_profile_state(
        game_domain, profile_a, parent_1, "mod1.zip", ModStatus.ENABLED
    )
    db.deploy_order.set_mod_tier(
        game_domain, profile_a, parent_1, tier=DeployOrderTier.HEAD, tier_index=1, order_index=100
    )

    # In Profile B: Mod 1 is also ENABLED but with HEAD index 200
    db.profiles.update_single_profile_state(
        game_domain, profile_b, parent_1, "mod1.zip", ModStatus.ENABLED
    )
    db.deploy_order.set_mod_tier(
        game_domain, profile_b, parent_1, tier=DeployOrderTier.HEAD, tier_index=2, order_index=200
    )

    # Stage mod 1 to disk with manifest
    stage_mod(
        mod1_dir,
        deployment_root,
        plugin=plugin,
        order_index=100,
        tier="HEAD",
        game_id=game_domain,
        profile_id=profile_a,
    )
    assert (deployment_root / "archive" / "0100_mod1.pak").exists()
    assert (deployment_root / "bin" / "engine.dll").exists()

    engine_dll = deployment_root / "bin" / "engine.dll"
    engine_dll_mtime = engine_dll.stat().st_mtime_ns

    # Mock mod_manager to spy on disable_mod and enable_mod
    mock_mgr = MagicMock()
    mock_mgr.deploy_order_service = DeployOrderService(db, manager=mock_mgr)
    mock_mgr.get_local_mods.return_value = [
        {
            "mod_uid": parent_1,
            "title": "Mod 1",
            "active_file_name": "mod1.zip",
            "active_status": ModStatus.ENABLED,
        }
    ]

    prof_service = ProfileService(db, manager=mock_mgr)
    results = prof_service.apply_profile_loadout(game_domain, profile_b, mod_manager=mock_mgr)

    # Verify:
    # 1. disable_mod and enable_mod were NEVER called for mod 1!
    mock_mgr.disable_mod.assert_not_called()
    mock_mgr.enable_mod.assert_not_called()

    # 2. Results show 1 reordered, 0 disabled, 0 enabled
    assert results["reordered"] == 1
    assert results["disabled"] == 0
    assert results["enabled"] == 0

    # 3. Old prefix removed, new prefix deployed
    assert not (deployment_root / "archive" / "0100_mod1.pak").exists()
    assert (deployment_root / "archive" / "0200_mod1.pak").exists()

    # 4. Non-orderable file was untouched
    assert engine_dll.exists()
    assert engine_dll.stat().st_mtime_ns == engine_dll_mtime


def test_relink_mod_preserves_hardlink_and_copy_strategies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Relinking preserves hardlink and copy strategies on disk and in the manifest."""
    import os
    import shutil

    from dunamodmanager.core.plugins.models import DeploymentRecord

    game_dir = tmp_path / "game_dir"
    game_dir.mkdir(parents=True)
    staging_root = tmp_path / "staging" / "testgame"
    staging_root.mkdir(parents=True)

    db = DatabaseManager(tmp_path / "test_hl.sqlite")
    request.addfinalizer(db.close)
    deploy_svc = DeployOrderService(db)

    plugin = BaseGamePlugin(
        game_id="TestGame",
        domain_name="testgame",
        display_name="Test Game",
        deployment_root=game_dir,
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            target_patterns=["archive/*.pak"],
        ),
    )
    plugin_registry.register(plugin)

    # 1. Hardlink mod
    hl_uid = _mod_identity(db, "testgame", "101")
    hl_dir = staging_root / f"HardlinkMod_{hl_uid}"
    (hl_dir / "archive").mkdir(parents=True)
    hl_src = hl_dir / "archive" / "data.pak"
    hl_src.write_text("HARDLINK_CONTENT")

    (game_dir / "archive").mkdir(parents=True, exist_ok=True)
    hl_dest = game_dir / "archive" / "0100_data.pak"
    os.link(hl_src, hl_dest)

    hl_manifest = DeploymentManifest(
        mod_uid=hl_uid,
        file_name="mod1.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="archive/0100_data.pak",
                source_rel_path="archive/data.pak",
                strategy="hardlink",
            )
        ],
    )
    hl_manifest.save(hl_dir / ".dmm_manifest.json")

    # Relink hardlink file to new prefix "0200_"
    (hl_dir / ".dmm_staged").write_text("mod1.zip", encoding="utf-8")
    db.save_local_file("testgame", hl_uid, "mod1.zip", status=ModStatus.ENABLED)
    db.deploy_order.set_mod_order("testgame", "default", hl_uid, 200, tier=DeployOrderTier.HEAD)
    deploy_svc.relink_mod("testgame", hl_uid, profile_id="default", staging_dir=hl_dir)

    # Verify old file unlinked, new hardlink exists
    assert not hl_dest.exists()
    new_hl_dest = game_dir / "archive" / "0200_data.pak"
    assert new_hl_dest.exists()
    assert not new_hl_dest.is_symlink()
    assert new_hl_dest.stat().st_ino == hl_src.stat().st_ino

    # Verify manifest preserved strategy
    loaded_hl_manifest = DeploymentManifest.load(hl_dir / ".dmm_manifest.json")
    assert loaded_hl_manifest is not None
    assert loaded_hl_manifest.deployed_files[0].strategy == "hardlink"
    assert loaded_hl_manifest.deployed_files[0].rel_path == "archive/0200_data.pak"

    # 2. Copy mod
    cp_uid = _mod_identity(db, "testgame", "102")
    cp_dir = staging_root / f"CopyMod_{cp_uid}"
    (cp_dir / "archive").mkdir(parents=True)
    cp_src = cp_dir / "archive" / "texture.pak"
    cp_src.write_text("COPY_CONTENT")

    cp_dest = game_dir / "archive" / "0100_texture.pak"
    shutil.copy2(cp_src, cp_dest)

    cp_manifest = DeploymentManifest(
        mod_uid=cp_uid,
        file_name="mod2.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="archive/0100_texture.pak",
                source_rel_path="archive/texture.pak",
                strategy="copy",
            )
        ],
    )
    cp_manifest.save(cp_dir / ".dmm_manifest.json")

    # Relink copy file to new prefix "0300_"
    (cp_dir / ".dmm_staged").write_text("mod2.zip", encoding="utf-8")
    db.save_local_file("testgame", cp_uid, "mod2.zip", status=ModStatus.ENABLED)
    db.deploy_order.set_mod_order("testgame", "default", cp_uid, 300, tier=DeployOrderTier.HEAD)
    deploy_svc.relink_mod("testgame", cp_uid, profile_id="default", staging_dir=cp_dir)

    # Verify old file unlinked, new copy exists
    assert not cp_dest.exists()
    new_cp_dest = game_dir / "archive" / "0300_texture.pak"
    assert new_cp_dest.exists()
    assert not new_cp_dest.is_symlink()
    assert new_cp_dest.read_text() == "COPY_CONTENT"

    # Verify manifest preserved strategy
    loaded_cp_manifest = DeploymentManifest.load(cp_dir / ".dmm_manifest.json")
    assert loaded_cp_manifest is not None
    assert loaded_cp_manifest.deployed_files[0].strategy == "copy"
    assert loaded_cp_manifest.deployed_files[0].rel_path == "archive/0300_texture.pak"


def test_scan_for_collisions_prefix_rename_body_vs_head_tail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Verify ConflictService.scan_for_collisions in prefix_rename mode:
    - Two BODY mods (both with formatted prefix '') are classified as PATH_OVERWRITE (PHYSICAL),
      even when both have order_index in mod_deploy_order.
    - HEAD/TAIL mods with distinct formatted prefixes are classified as DEPLOY_ORDER (LOAD_ORDER).
    """
    from dunamodmanager.core.services.conflict_service import CollisionType, ConflictService

    game_dir = tmp_path / "game_dir"
    game_dir.mkdir(parents=True)
    staging_root = tmp_path / "staging" / "testgame"
    staging_root.mkdir(parents=True)

    monkeypatch.setattr(config, "get_game_staging_dir", lambda _: staging_root)

    db = DatabaseManager(tmp_path / "test_conflict.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "testgame", "100")
    parent_2 = _mod_identity(db, "testgame", "101")
    cs = ConflictService(db)
    request.addfinalizer(cs.close)

    plugin = BaseGamePlugin(
        game_id="TestGame",
        domain_name="testgame",
        display_name="Test Game",
        deployment_root=game_dir,
        deployment_rules=[DeploymentRule(pattern="**", strategy="symlink")],
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            target_patterns=["archive/*.pak"],
            prefix_format="{index:04d}_",
            tail_prefix_format="~{index:04d}_",
            step_size=10,
        ),
    )
    plugin_registry.register(plugin)

    # Mod 1 and Mod 2 both stage archive/common.pak
    mod1_dir = staging_root / f"Mod1_{parent_1}"
    (mod1_dir / "archive").mkdir(parents=True)
    (mod1_dir / "archive" / "common.pak").write_text("PAK1")
    (mod1_dir / ".dmm_staged").write_text("mod1.zip")
    db.save_local_file("testgame", parent_1, "mod1.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata("testgame", parent_1, {"name": "Mod 1"})

    mod2_dir = staging_root / f"Mod2_{parent_2}"
    (mod2_dir / "archive").mkdir(parents=True)
    (mod2_dir / "archive" / "common.pak").write_text("PAK2")
    (mod2_dir / ".dmm_staged").write_text("mod2.zip")
    db.save_local_file("testgame", parent_2, "mod2.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata("testgame", parent_2, {"name": "Mod 2"})

    # Case A: Both mods are in tier BODY (indices 1010 and 1020)
    db.deploy_order.set_mod_tier(
        "testgame", "default", parent_1, tier=DeployOrderTier.BODY, tier_index=1, order_index=1010
    )
    db.deploy_order.set_mod_tier(
        "testgame", "default", parent_2, tier=DeployOrderTier.BODY, tier_index=2, order_index=1020
    )

    report_body = cs.scan_for_collisions("testgame", profile_id="default")
    assert len(report_body.order_collisions) == 0
    assert len(report_body.physical_collisions) == 1
    assert report_body.physical_collisions[0].collision_type == CollisionType.PATH_OVERWRITE
    assert report_body.physical_collisions[0].collision_type == CollisionType.PHYSICAL

    # Case B: Mod 1 in HEAD (prefix "0100_") and Mod 2 in TAIL (prefix "~9000_")
    db.deploy_order.set_mod_tier(
        "testgame", "default", parent_1, tier=DeployOrderTier.HEAD, tier_index=1, order_index=100
    )
    db.deploy_order.set_mod_tier(
        "testgame", "default", parent_2, tier=DeployOrderTier.TAIL, tier_index=1, order_index=9000
    )

    report_tiered = cs.scan_for_collisions("testgame", profile_id="default")
    assert len(report_tiered.physical_collisions) == 0
    assert len(report_tiered.order_collisions) == 1
    assert report_tiered.order_collisions[0].collision_type == CollisionType.DEPLOY_ORDER
    assert report_tiered.order_collisions[0].collision_type == CollisionType.LOAD_ORDER
    assert report_tiered.order_collisions[0].is_resolved is True


def test_find_highest_base_index_managed_paths_skips_deployed_archives(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    game_root = tmp_path / "game_dir"
    pkg_dir = game_root / "packages"
    pkg_dir.mkdir(parents=True, exist_ok=True)

    (pkg_dir / "patch_000.pak").write_text("vanilla0", encoding="utf-8")
    (pkg_dir / "patch_001.pak").write_text("vanilla1", encoding="utf-8")

    deployed_mod_pak = pkg_dir / "patch_002.pak"
    deployed_mod_pak.write_text("mod_content", encoding="utf-8")

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="testgame",
        display_name="Test Game",
        deployment_root=game_root,
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="sequential_index",
            sequence_format="patch_{index:03d}.pak",
            target_patterns=["packages/*.pak"],
            default_start_index=0,
            auto_detect_base_index=True,
        ),
    )

    db = DatabaseManager(tmp_path / "test.db")
    request.addfinalizer(db.close)
    service = DeployOrderService(db)

    raw_highest = service.find_highest_base_index(game_root, plugin)
    assert raw_highest == 2

    filtered_highest = service.find_highest_base_index(
        game_root, plugin, managed_paths={deployed_mod_pak}
    )
    assert filtered_highest == 1


def test_manifest_strategy_auto_sync_on_relink_and_mod_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    staging_base = tmp_path / "staging" / "testgame"
    monkeypatch.setattr(config, "get_game_staging_dir", lambda g: staging_base)
    game_root = tmp_path / "game_dir"
    game_root.mkdir(parents=True, exist_ok=True)
    manifest_file = game_root / "loadorder.txt"

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="testgame",
        display_name="Test Game",
        deployment_root=game_root,
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="text_lines",
            output_file=str(manifest_file),
            target_patterns=["*.txt"],
            step_size=10,
        ),
    )
    plugin_registry.register(plugin)
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda g: plugin)
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda g: plugin)

    db = DatabaseManager(tmp_path / "test.db")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "testgame", "100")
    mod_dir = staging_base / f"MyMod_{parent_1}"
    mod_dir.mkdir(parents=True)
    (mod_dir / "test.txt").write_text("mod", encoding="utf-8")
    (mod_dir / "info.json").write_text('{"Folder":"MyMod"}', encoding="utf-8")

    db.save_local_file("testgame", parent_1, "mymod.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata("testgame", parent_1, {"name": "MyMod"})
    db.deploy_order.set_mod_tier(
        "testgame", "default", parent_1, tier="BODY", tier_index=1, order_index=1010
    )

    service = DeployOrderService(db)
    mock_mgr = MagicMock()
    mock_mgr.get_local_mods.return_value = [
        {"mod_uid": parent_1, "name": "MyMod", "title": "MyMod", "active_status": ModStatus.ENABLED}
    ]
    service._manager = mock_mgr

    # 1. Test relink_all_orders auto-syncs manifest
    service.relink_all_orders("testgame", profile_id="default")
    assert manifest_file.exists()
    assert "MyMod\n" in manifest_file.read_text(encoding="utf-8")

    # 2. Test relink_mod auto-syncs manifest
    manifest_file.unlink()
    assert not manifest_file.exists()
    service.relink_mod("testgame", parent_1, profile_id="default")
    assert manifest_file.exists()
    assert "MyMod\n" in manifest_file.read_text(encoding="utf-8")


def test_relink_rejects_parent_symlink_escape_single_and_bulk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Parent symlink escaping target root is rejected before any unlink or write."""
    staging_root = tmp_path / "staging" / "test_game"
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _g: staging_root)
    game_dir = tmp_path / "game_dir"
    game_dir.mkdir(parents=True)
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir(parents=True)

    db = DatabaseManager(tmp_path / "test_escape.sqlite")
    request.addfinalizer(db.close)
    uid = _mod_identity(db, "test_game", "301")
    db.profiles.ensure_default_profile("test_game")

    plugin = _create_prefix_test_plugin(game_dir)
    plugin_registry.register(plugin)

    mod_dir = staging_root / f"EscapeMod_{uid}"
    src_file = mod_dir / "archive" / "pc" / "mod" / "alpha.archive"
    src_file.parent.mkdir(parents=True)
    src_file.write_text("MANAGED_ALPHA", encoding="utf-8")
    (mod_dir / ".dmm_staged").write_text("escape.zip", encoding="utf-8")
    db.save_local_file("test_game", uid, "escape.zip", status=ModStatus.ENABLED)
    db.deploy_order.set_mod_order(
        "test_game", "default", uid, 200, tier=DeployOrderTier.HEAD, tier_index=1
    )

    stage_mod(mod_dir, game_dir, plugin=plugin, order_index=100, tier=DeployOrderTier.HEAD)

    mod_subdir = game_dir / "archive" / "pc" / "mod"
    moved_subdir = game_dir / "archive" / "pc" / "original_mod"
    mod_subdir.rename(moved_subdir)
    mod_subdir.symlink_to(outside_dir, target_is_directory=True)

    outside_old = outside_dir / "0100_alpha.archive"
    outside_old.write_text("OUTSIDE_OLD_SENTINEL", encoding="utf-8")
    outside_new = outside_dir / "0200_alpha.archive"
    outside_new.write_text("OUTSIDE_NEW_SENTINEL", encoding="utf-8")

    service = DeployOrderService(db)

    with pytest.raises(ValueError, match="symlink"):
        service.relink_mod("test_game", uid, profile_id="default", staging_dir=mod_dir)

    with pytest.raises(ValueError, match="symlink"):
        service.relink_all_orders("test_game", profile_id="default", plugin=plugin)

    assert outside_old.read_text(encoding="utf-8") == "OUTSIDE_OLD_SENTINEL"
    assert outside_new.read_text(encoding="utf-8") == "OUTSIDE_NEW_SENTINEL"
    loaded = DeploymentManifest.load(mod_dir / ".dmm_manifest.json")
    assert loaded is not None
    assert loaded.deployed_files[0].rel_path == "archive/pc/mod/0100_alpha.archive"


def test_relink_rejects_traversal_absolute_and_symlinked_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Traversal/absolute manifest paths and symlinked sources fail before mutation."""
    from dunamodmanager.core.plugins.models import DeploymentRecord

    staging_root = tmp_path / "staging" / "test_game"
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _g: staging_root)
    game_dir = tmp_path / "game_dir"
    game_dir.mkdir(parents=True)
    outside_file = tmp_path / "outside_secret.archive"
    outside_file.write_text("OUTSIDE_SECRET", encoding="utf-8")

    db = DatabaseManager(tmp_path / "test_manifest_source.sqlite")
    request.addfinalizer(db.close)
    uid = _mod_identity(db, "test_game", "302")
    db.profiles.ensure_default_profile("test_game")

    plugin = _create_prefix_test_plugin(game_dir)
    plugin_registry.register(plugin)

    mod_dir = staging_root / f"SourceMod_{uid}"
    src_dir = mod_dir / "archive" / "pc" / "mod"
    src_dir.mkdir(parents=True)
    src_file = src_dir / "alpha.archive"
    src_file.symlink_to(outside_file)
    (mod_dir / ".dmm_staged").write_text("src.zip", encoding="utf-8")
    db.save_local_file("test_game", uid, "src.zip", status=ModStatus.ENABLED)
    db.deploy_order.set_mod_order(
        "test_game", "default", uid, 200, tier=DeployOrderTier.HEAD, tier_index=1
    )

    manifest = DeploymentManifest(
        mod_uid=uid,
        file_name="src.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="archive/pc/mod/0100_alpha.archive",
                source_rel_path="archive/pc/mod/alpha.archive",
                strategy="symlink",
            )
        ],
    )
    manifest.save(mod_dir / ".dmm_manifest.json")
    service = DeployOrderService(db)

    # 1. Symlinked source file rejected on single and bulk relink
    with pytest.raises(ValueError, match="must not be a symlink"):
        service.relink_mod("test_game", uid, profile_id="default", staging_dir=mod_dir)

    with pytest.raises(ValueError, match="must not be a symlink"):
        service.relink_all_orders("test_game", profile_id="default", plugin=plugin)

    assert not (game_dir / "archive" / "pc" / "mod" / "0200_alpha.archive").exists()

    # 2. In-memory traversal and absolute paths rejected on single relink
    src_file.unlink()
    src_file.write_text("SAFE_SOURCE", encoding="utf-8")
    bad_traversal_manifest = DeploymentManifest(
        mod_uid=uid,
        file_name="src.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="../outside_secret.archive",
                source_rel_path="archive/pc/mod/alpha.archive",
                strategy="symlink",
            )
        ],
    )
    with pytest.raises(ValueError, match="traversal"):
        service.relink_service.relink_orderable_files(
            mod_dir, game_dir, plugin, new_prefix="0200_", manifest=bad_traversal_manifest
        )

    bad_abs_manifest = DeploymentManifest(
        mod_uid=uid,
        file_name="src.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path=str(outside_file),
                source_rel_path="archive/pc/mod/alpha.archive",
                strategy="symlink",
            )
        ],
    )
    with pytest.raises(ValueError, match="relative|absolute"):
        service.relink_service.relink_orderable_files(
            mod_dir, game_dir, plugin, new_prefix="0200_", manifest=bad_abs_manifest
        )

    # 3. Persisted traversal manifest rejected on bulk relink
    (mod_dir / ".dmm_manifest.json").write_text(
        '{"mod_uid": "' + uid + '", "file_name": "src.zip", "deployed_files": '
        '[{"rel_path": "../outside_secret.archive", '
        '"source_rel_path": "archive/pc/mod/alpha.archive", "strategy": "symlink"}]}',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="traversal"):
        service.relink_all_orders("test_game", profile_id="default", plugin=plugin)

    assert outside_file.read_text(encoding="utf-8") == "OUTSIDE_SECRET"


def test_relink_unresolved_target_root_causes_zero_mutations_single_and_bulk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Unresolved named roots fail before any write in both single and bulk relinks."""
    from dunamodmanager.core.plugins.models import DeploymentRecord, TargetRootConfig

    staging_root = tmp_path / "staging" / "test_game"
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _g: staging_root)
    game_dir = tmp_path / "game_dir"
    game_dir.mkdir(parents=True)
    docs_dir = tmp_path / "docs_dir"
    docs_dir.mkdir(parents=True)

    db = DatabaseManager(tmp_path / "test_unresolved_roots.sqlite")
    request.addfinalizer(db.close)
    uid_valid = _mod_identity(db, "test_game", "501")
    uid_missing = _mod_identity(db, "test_game", "502")
    db.profiles.ensure_default_profile("test_game")

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        target_roots={
            "game_root": TargetRootConfig(id="game_root", label="Game", default=True),
            "documents_mods": TargetRootConfig(
                id="documents_mods", label="Docs", path=str(docs_dir)
            ),
        },
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            rule="last_wins",
            target_patterns=["packs/*.pak"],
            prefix_format="{index:04d}_",
            step_size=10,
        ),
    )
    plugin_registry.register(plugin)

    # Mod 1 uses valid external named root 'documents_mods'
    mod1_dir = staging_root / f"ValidRoot_{uid_valid}"
    (mod1_dir / "packs").mkdir(parents=True)
    src1 = mod1_dir / "packs" / "alpha.pak"
    src1.write_text("ALPHA_DOCS", encoding="utf-8")
    (mod1_dir / ".dmm_staged").write_text("m1.zip", encoding="utf-8")
    (docs_dir / "packs").mkdir(parents=True)
    old_doc_link = docs_dir / "packs" / "0100_alpha.pak"
    old_doc_link.symlink_to(src1)
    DeploymentManifest(
        mod_uid=uid_valid,
        file_name="m1.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="packs/0100_alpha.pak",
                source_rel_path="packs/alpha.pak",
                strategy="symlink",
                target_root="documents_mods",
            )
        ],
    ).save(mod1_dir / ".dmm_manifest.json")

    # Mod 2 references unresolved 'appdata' root
    mod2_dir = staging_root / f"MissingRoot_{uid_missing}"
    (mod2_dir / "packs").mkdir(parents=True)
    src2 = mod2_dir / "packs" / "beta.pak"
    src2.write_text("BETA_APPDATA", encoding="utf-8")
    (mod2_dir / ".dmm_staged").write_text("m2.zip", encoding="utf-8")
    DeploymentManifest(
        mod_uid=uid_missing,
        file_name="m2.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="packs/0110_beta.pak",
                source_rel_path="packs/beta.pak",
                strategy="symlink",
                target_root="appdata",
            )
        ],
    ).save(mod2_dir / ".dmm_manifest.json")

    db.save_local_file("test_game", uid_valid, "m1.zip", status=ModStatus.ENABLED)
    db.save_local_file("test_game", uid_missing, "m2.zip", status=ModStatus.ENABLED)
    db.deploy_order.set_mod_order(
        "test_game", "default", uid_valid, 200, tier=DeployOrderTier.HEAD, tier_index=1
    )
    db.deploy_order.set_mod_order(
        "test_game", "default", uid_missing, 210, tier=DeployOrderTier.HEAD, tier_index=2
    )

    service = DeployOrderService(db)

    # Single-mod relink on unresolved root fails before writing to game_dir
    with pytest.raises(RuntimeError, match="appdata"):
        service.relink_mod("test_game", uid_missing, profile_id="default", staging_dir=mod2_dir)

    # Bulk relink fails in preflight before mutating Mod 1 in docs_dir or writing Mod 2 to game_dir
    with pytest.raises(RuntimeError, match="appdata"):
        service.relink_all_orders("test_game", profile_id="default", plugin=plugin)

    assert not (game_dir / "packs").exists()
    assert old_doc_link.is_symlink() and old_doc_link.resolve() == src1.resolve()
    assert not (docs_dir / "packs" / "0200_alpha.pak").exists()
    m1_after = DeploymentManifest.load(mod1_dir / ".dmm_manifest.json")
    m2_after = DeploymentManifest.load(mod2_dir / ".dmm_manifest.json")
    assert m1_after is not None and m1_after.deployed_files[0].rel_path == "packs/0100_alpha.pak"
    assert m2_after is not None and m2_after.deployed_files[0].rel_path == "packs/0110_beta.pak"

    # Once Mod 2 is disabled, bulk relink succeeds for valid external root 'documents_mods'
    db.update_local_file_status("test_game", "m2.zip", ModStatus.DISABLED)
    service.relink_all_orders("test_game", profile_id="default", plugin=plugin)
    assert not old_doc_link.exists()
    new_doc_link = docs_dir / "packs" / "0200_alpha.pak"
    assert new_doc_link.is_symlink() and new_doc_link.resolve() == src1.resolve()


def test_relink_preserves_foreign_destinations_and_user_replaced_old_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Foreign destination files, user-replaced hardlinks/copies, vanilla sequential files,
    and non-vacating competing providers retain their bytes and raise FileExistsError.
    """
    import os
    import shutil

    from dunamodmanager.core.plugins.models import DeploymentRecord
    from dunamodmanager.core.plugins.strategies import compute_file_sha256

    staging_root = tmp_path / "staging" / "test_game"
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _g: staging_root)
    game_dir = tmp_path / "game_dir"
    (game_dir / "archive" / "pc" / "mod").mkdir(parents=True)

    db = DatabaseManager(tmp_path / "test_foreign_destination.sqlite")
    request.addfinalizer(db.close)
    uid_a = _mod_identity(db, "test_game", "401")
    uid_b = _mod_identity(db, "test_game", "402")
    db.profiles.ensure_default_profile("test_game")

    plugin = _create_prefix_test_plugin(game_dir)
    plugin_registry.register(plugin)
    service = DeployOrderService(db)

    # 1. Unrelated foreign file at new destination is preserved on single and bulk relink
    mod_a = staging_root / f"ModA_{uid_a}"
    src_a = mod_a / "archive" / "pc" / "mod" / "alpha.archive"
    src_a.parent.mkdir(parents=True)
    src_a.write_text("MANAGED_A", encoding="utf-8")
    (mod_a / ".dmm_staged").write_text("a.zip", encoding="utf-8")
    db.save_local_file("test_game", uid_a, "a.zip", status=ModStatus.ENABLED)
    db.deploy_order.set_mod_order(
        "test_game", "default", uid_a, 200, tier=DeployOrderTier.HEAD, tier_index=1
    )

    old_a = game_dir / "archive" / "pc" / "mod" / "0100_alpha.archive"
    old_a.symlink_to(src_a)
    DeploymentManifest(
        mod_uid=uid_a,
        file_name="a.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="archive/pc/mod/0100_alpha.archive",
                source_rel_path="archive/pc/mod/alpha.archive",
                strategy="symlink",
            )
        ],
    ).save(mod_a / ".dmm_manifest.json")

    foreign_dest = game_dir / "archive" / "pc" / "mod" / "0200_alpha.archive"
    foreign_dest.write_text("UNMANAGED_SENTINEL", encoding="utf-8")

    with pytest.raises(FileExistsError):
        service.relink_mod("test_game", uid_a, profile_id="default", staging_dir=mod_a)

    with pytest.raises(FileExistsError):
        service.relink_all_orders("test_game", profile_id="default", plugin=plugin)

    assert not foreign_dest.is_symlink()
    assert foreign_dest.read_text(encoding="utf-8") == "UNMANAGED_SENTINEL"
    assert old_a.is_symlink() and old_a.resolve() == src_a.resolve()

    # 2. Competing conflict provider at new_path (not vacating) is preserved
    foreign_dest.unlink()
    mod_b = staging_root / f"ModB_{uid_b}"
    src_b = mod_b / "archive" / "pc" / "mod" / "alpha.archive"
    src_b.parent.mkdir(parents=True)
    src_b.write_text("MANAGED_B", encoding="utf-8")
    (mod_b / ".dmm_staged").write_text("b.zip", encoding="utf-8")
    db.save_local_file("test_game", uid_b, "b.zip", status=ModStatus.ENABLED)
    db.deploy_order.set_mod_order(
        "test_game", "default", uid_b, 200, tier=DeployOrderTier.HEAD, tier_index=1
    )
    competing_dest = game_dir / "archive" / "pc" / "mod" / "0200_alpha.archive"
    competing_dest.symlink_to(src_b)
    DeploymentManifest(
        mod_uid=uid_b,
        file_name="b.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="archive/pc/mod/0200_alpha.archive",
                source_rel_path="archive/pc/mod/alpha.archive",
                strategy="symlink",
            )
        ],
    ).save(mod_b / ".dmm_manifest.json")

    with pytest.raises(FileExistsError):
        service.relink_mod("test_game", uid_a, profile_id="default", staging_dir=mod_a)

    with pytest.raises(FileExistsError):
        service.relink_all_orders("test_game", profile_id="default", plugin=plugin)

    assert competing_dest.is_symlink() and competing_dest.resolve() == src_b.resolve()
    assert old_a.is_symlink() and old_a.resolve() == src_a.resolve()

    # 3. Legitimate two-mod swap (Mod A 0100 <-> Mod B 0200) succeeds for hardlinks and copies
    competing_dest.unlink()
    old_a.unlink()
    os.link(src_a, old_a)
    shutil.copy2(src_b, competing_dest)
    DeploymentManifest(
        mod_uid=uid_a,
        file_name="a.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="archive/pc/mod/0100_alpha.archive",
                source_rel_path="archive/pc/mod/alpha.archive",
                strategy="hardlink",
            )
        ],
    ).save(mod_a / ".dmm_manifest.json")
    DeploymentManifest(
        mod_uid=uid_b,
        file_name="b.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="archive/pc/mod/0200_alpha.archive",
                source_rel_path="archive/pc/mod/alpha.archive",
                strategy="copy",
                sha256=compute_file_sha256(src_b),
            )
        ],
    ).save(mod_b / ".dmm_manifest.json")

    db.deploy_order.set_mod_order(
        "test_game", "default", uid_b, 100, tier=DeployOrderTier.HEAD, tier_index=1
    )
    db.deploy_order.set_mod_order(
        "test_game", "default", uid_a, 200, tier=DeployOrderTier.HEAD, tier_index=2
    )
    service.relink_all_orders("test_game", profile_id="default", plugin=plugin)

    assert os.path.samefile(competing_dest, src_a)
    assert old_a.read_text(encoding="utf-8") == "MANAGED_B"
    assert not os.path.samefile(old_a, src_b)

    # 4. User-replaced old hardlink (different inode) and user-modified old copy retain bytes
    competing_dest.unlink()
    competing_dest.write_text("USER_REPLACED_HARDLINK", encoding="utf-8")
    db.deploy_order.set_mod_order(
        "test_game", "default", uid_a, 300, tier=DeployOrderTier.HEAD, tier_index=2
    )
    with pytest.raises(FileExistsError):
        service.relink_mod("test_game", uid_a, profile_id="default", staging_dir=mod_a)
    assert competing_dest.read_text(encoding="utf-8") == "USER_REPLACED_HARDLINK"

    old_a.write_text("USER_MODIFIED_COPY", encoding="utf-8")
    db.deploy_order.set_mod_order(
        "test_game", "default", uid_b, 400, tier=DeployOrderTier.HEAD, tier_index=1
    )
    with pytest.raises(FileExistsError):
        service.relink_mod("test_game", uid_b, profile_id="default", staging_dir=mod_b)
    assert old_a.read_text(encoding="utf-8") == "USER_MODIFIED_COPY"

    # 5. Vanilla sequential file collision protection when base auto-detection is disabled
    seq_game_dir = tmp_path / "seq_game"
    (seq_game_dir / "packages").mkdir(parents=True)
    vanilla_pak = seq_game_dir / "packages" / "data0.pak"
    vanilla_pak.write_text("VANILLA_DATA_0", encoding="utf-8")

    seq_plugin = BaseGamePlugin(
        game_id="test_seq",
        domain_name="test_seq",
        display_name="Test Seq",
        deployment_root=seq_game_dir,
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="sequential_index",
            target_patterns=["packages/*.pak"],
            sequence_format="data{index}.pak",
            auto_detect_base_index=False,
            default_start_index=0,
        ),
    )
    plugin_registry.register(seq_plugin)

    uid_seq = _mod_identity(db, "test_seq", "403")
    db.profiles.ensure_default_profile("test_seq")
    seq_mod_dir = staging_root / f"SeqMod_{uid_seq}"
    seq_src = seq_mod_dir / "packages" / "mod.pak"
    seq_src.parent.mkdir(parents=True)
    seq_src.write_text("MOD_SEQ_BYTES", encoding="utf-8")
    (seq_mod_dir / ".dmm_staged").write_text("seq.zip", encoding="utf-8")
    old_seq = seq_game_dir / "packages" / "data5.pak"
    old_seq.symlink_to(seq_src)
    DeploymentManifest(
        mod_uid=uid_seq,
        file_name="seq.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="packages/data5.pak",
                source_rel_path="packages/mod.pak",
                strategy="symlink",
            )
        ],
    ).save(seq_mod_dir / ".dmm_manifest.json")
    db.save_local_file("test_seq", uid_seq, "seq.zip", status=ModStatus.ENABLED)
    db.deploy_order.set_mod_order(
        "test_seq", "default", uid_seq, 1000, tier=DeployOrderTier.BODY, tier_index=1
    )

    with pytest.raises(FileExistsError):
        service.relink_all_orders("test_seq", profile_id="default", plugin=seq_plugin)

    assert not vanilla_pak.is_symlink()
    assert vanilla_pak.read_text(encoding="utf-8") == "VANILLA_DATA_0"
    assert old_seq.is_symlink() and old_seq.resolve() == seq_src.resolve()


def test_relink_missing_or_vanished_source_fails_without_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Missing or vanished staged sources raise FileNotFoundError before mutation
    across single, mod, and bulk relinks without deleting old entries or creating broken links.
    """
    staging_root = tmp_path / "staging" / "test_game"
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _g: staging_root)
    game_dir = tmp_path / "game_dir"
    game_dir.mkdir(parents=True)

    db = DatabaseManager(tmp_path / "test_missing_sources.sqlite")
    request.addfinalizer(db.close)
    uid_a = _mod_identity(db, "test_game", "601")
    uid_b = _mod_identity(db, "test_game", "602")
    db.profiles.ensure_default_profile("test_game")

    plugin = _create_prefix_test_plugin(game_dir)
    plugin_registry.register(plugin)

    mod_a = staging_root / f"ModAlpha_{uid_a}"
    src_a1 = mod_a / "archive" / "pc" / "mod" / "alpha.archive"
    src_a2 = mod_a / "archive" / "pc" / "mod" / "alpha.xl"
    src_a1.parent.mkdir(parents=True)
    src_a1.write_text("ALPHA_ONE", encoding="utf-8")
    src_a2.write_text("ALPHA_TWO", encoding="utf-8")
    (mod_a / ".dmm_staged").write_text("alpha.zip", encoding="utf-8")

    mod_b = staging_root / f"ModBeta_{uid_b}"
    src_b = mod_b / "archive" / "pc" / "mod" / "beta.archive"
    src_b.parent.mkdir(parents=True)
    src_b.write_text("BETA_ONE", encoding="utf-8")
    (mod_b / ".dmm_staged").write_text("beta.zip", encoding="utf-8")

    db.save_local_file("test_game", uid_a, "alpha.zip", status=ModStatus.ENABLED)
    db.save_local_file("test_game", uid_b, "beta.zip", status=ModStatus.ENABLED)

    stage_mod(mod_a, game_dir, plugin=plugin, order_index=100, tier=DeployOrderTier.HEAD)
    stage_mod(mod_b, game_dir, plugin=plugin, order_index=110, tier=DeployOrderTier.HEAD)

    old_a1 = game_dir / "archive" / "pc" / "mod" / "0100_alpha.archive"
    old_a2 = game_dir / "archive" / "pc" / "mod" / "0100_alpha.xl"
    old_b = game_dir / "archive" / "pc" / "mod" / "0110_beta.archive"
    assert old_a1.is_symlink() and old_a2.is_symlink() and old_b.is_symlink()

    db.deploy_order.set_mod_order(
        "test_game", "default", uid_a, 200, tier=DeployOrderTier.HEAD, tier_index=1
    )
    db.deploy_order.set_mod_order(
        "test_game", "default", uid_b, 210, tier=DeployOrderTier.HEAD, tier_index=2
    )

    service = DeployOrderService(db)

    # 1. Remove staged source before relink: preflight rejects before any filesystem mutation
    src_b.unlink()
    in_mem_manifest = DeploymentManifest.load(mod_b / ".dmm_manifest.json")
    assert in_mem_manifest is not None

    with pytest.raises(FileNotFoundError, match="beta.archive"):
        service.relink_service.relink_orderable_files(
            mod_b, game_dir, plugin, new_prefix="0210_", manifest=in_mem_manifest
        )

    with pytest.raises(FileNotFoundError, match="beta.archive"):
        service.relink_mod("test_game", uid_b, profile_id="default")

    with pytest.raises(FileNotFoundError, match="beta.archive"):
        service.relink_all_orders("test_game", profile_id="default", plugin=plugin)

    # Prior deployed symlinks (even broken old_b link) and ModAlpha's live deployment untouched
    assert old_a1.is_symlink() and old_a1.resolve() == src_a1.resolve()
    assert old_a2.is_symlink() and old_a2.resolve() == src_a2.resolve()
    assert old_b.is_symlink()
    assert not (game_dir / "archive" / "pc" / "mod" / "0200_alpha.archive").exists()
    assert not (game_dir / "archive" / "pc" / "mod" / "0210_beta.archive").is_symlink()
    assert in_mem_manifest.deployed_files[0].rel_path == "archive/pc/mod/0110_beta.archive"
    persisted_a = DeploymentManifest.load(mod_a / ".dmm_manifest.json")
    persisted_b = DeploymentManifest.load(mod_b / ".dmm_manifest.json")
    assert persisted_a is not None
    assert persisted_b is not None
    assert sorted(r.rel_path for r in persisted_a.deployed_files) == [
        "archive/pc/mod/0100_alpha.archive",
        "archive/pc/mod/0100_alpha.xl",
    ]
    assert persisted_b.deployed_files[0].rel_path == "archive/pc/mod/0110_beta.archive"

    # 2. Restore src_b, then make src_b vanish mid-Phase-1 after ModAlpha's items are prepared
    src_b.write_text("BETA_RESTORED", encoding="utf-8")
    orig_deploy = service.relink_service._deploy_single_file
    deploy_calls = 0

    def vanish_before_beta(s_file: Path, d_path: Path, strat: str) -> str:
        nonlocal deploy_calls
        deploy_calls += 1
        if s_file == src_b:
            src_b.unlink()
        return orig_deploy(s_file, d_path, strat)

    monkeypatch.setattr(service.relink_service, "_deploy_single_file", vanish_before_beta)
    with pytest.raises(FileNotFoundError, match="beta.archive"):
        service.relink_all_orders("test_game", profile_id="default", plugin=plugin)

    assert deploy_calls >= 3
    assert old_a1.is_symlink() and old_a1.resolve() == src_a1.resolve()
    assert old_a2.is_symlink() and old_a2.resolve() == src_a2.resolve()
    assert old_b.is_symlink()
    # Zero dangling symlinks or .dmm_relink_* temp files left behind
    mod_entries = sorted(p.name for p in (game_dir / "archive" / "pc" / "mod").iterdir())
    assert mod_entries == ["0100_alpha.archive", "0100_alpha.xl", "0110_beta.archive"]


@pytest.mark.parametrize("strategy", ["symlink", "hardlink", "copy"])
def test_relink_rollback_matrix_across_strategies_and_failure_points(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    strategy: str,
    request,
) -> None:
    """Failure at first/later write, placement replace, old-entry unlink, or
    first/later manifest save restores complete prior deployed state and manifests across
    symlink, hardlink, and copy strategies, including swapped names and shifted slots.
    """
    import errno
    import os

    from dunamodmanager.core.plugins.strategies import compute_file_sha256

    staging_root = tmp_path / "staging" / "test_game"
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _g: staging_root)
    game_dir = tmp_path / "game_dir"
    game_dir.mkdir(parents=True)

    db = DatabaseManager(tmp_path / f"test_rollback_{strategy}.sqlite")
    request.addfinalizer(db.close)
    uid_a = _mod_identity(db, "test_game", "701")
    uid_b = _mod_identity(db, "test_game", "702")
    uid_c = _mod_identity(db, "test_game", "703")
    db.profiles.ensure_default_profile("test_game")

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        deployment_rules=[DeploymentRule(pattern="**", strategy=strategy)],
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            rule="last_wins",
            target_patterns=[
                "archive/pc/mod/*.archive",
                "archive/pc/mod/*.xl",
            ],
            prefix_format="{index:04d}_",
            step_size=10,
        ),
    )
    plugin_registry.register(plugin)

    # Mod A & Mod B share 'shared.archive' (swap 0100_ <-> 0200_); Mod A has companion.xl
    mod_a = staging_root / f"ModAlpha_{uid_a}"
    src_a_arch = mod_a / "archive" / "pc" / "mod" / "shared.archive"
    src_a_xl = mod_a / "archive" / "pc" / "mod" / "companion.xl"
    src_a_dll = mod_a / "bin" / "helper.dll"
    src_a_arch.parent.mkdir(parents=True)
    src_a_dll.parent.mkdir(parents=True)
    src_a_arch.write_text("ALPHA_SHARED_PAYLOAD", encoding="utf-8")
    src_a_xl.write_text("ALPHA_XL_PAYLOAD", encoding="utf-8")
    src_a_dll.write_text("ALPHA_DLL_PAYLOAD", encoding="utf-8")
    (mod_a / ".dmm_staged").write_text("a.zip", encoding="utf-8")

    mod_b = staging_root / f"ModBeta_{uid_b}"
    src_b_arch = mod_b / "archive" / "pc" / "mod" / "shared.archive"
    src_b_arch.parent.mkdir(parents=True)
    src_b_arch.write_text("BETA_SHARED_PAYLOAD", encoding="utf-8")
    (mod_b / ".dmm_staged").write_text("b.zip", encoding="utf-8")

    # Mod C shifts 0300_extra -> 0400_extra (vacated old unlink + new-only cleanup)
    mod_c = staging_root / f"ModGamma_{uid_c}"
    src_c_arch = mod_c / "archive" / "pc" / "mod" / "extra.archive"
    src_c_arch.parent.mkdir(parents=True)
    src_c_arch.write_text("GAMMA_EXTRA_PAYLOAD", encoding="utf-8")
    (mod_c / ".dmm_staged").write_text("c.zip", encoding="utf-8")

    for uid, zname in ((uid_a, "a.zip"), (uid_b, "b.zip"), (uid_c, "c.zip")):
        db.save_local_file("test_game", uid, zname, status=ModStatus.ENABLED)

    stage_mod(mod_a, game_dir, plugin=plugin, order_index=100, tier=DeployOrderTier.HEAD)
    stage_mod(mod_b, game_dir, plugin=plugin, order_index=200, tier=DeployOrderTier.HEAD)
    stage_mod(mod_c, game_dir, plugin=plugin, order_index=300, tier=DeployOrderTier.HEAD)

    mod_out = game_dir / "archive" / "pc" / "mod"
    p_0100_shared = mod_out / "0100_shared.archive"
    p_0100_xl = mod_out / "0100_companion.xl"
    p_0200_shared = mod_out / "0200_shared.archive"
    p_0300_extra = mod_out / "0300_extra.archive"
    p_dll = game_dir / "bin" / "helper.dll"

    def _assert_strategy_match(deployed_path: Path, staged_src: Path, expected_text: str) -> None:
        assert deployed_path.read_text(encoding="utf-8") == expected_text
        if strategy == "symlink":
            assert deployed_path.is_symlink()
            assert deployed_path.resolve() == staged_src.resolve()
        elif strategy == "hardlink":
            assert not deployed_path.is_symlink()
            assert os.path.samefile(deployed_path, staged_src)
        else:
            assert not deployed_path.is_symlink()
            assert not os.path.samefile(deployed_path, staged_src)

    def _assert_initial_pre_state() -> None:
        _assert_strategy_match(p_0100_shared, src_a_arch, "ALPHA_SHARED_PAYLOAD")
        _assert_strategy_match(p_0100_xl, src_a_xl, "ALPHA_XL_PAYLOAD")
        _assert_strategy_match(p_0200_shared, src_b_arch, "BETA_SHARED_PAYLOAD")
        _assert_strategy_match(p_0300_extra, src_c_arch, "GAMMA_EXTRA_PAYLOAD")
        _assert_strategy_match(p_dll, src_a_dll, "ALPHA_DLL_PAYLOAD")
        assert sorted(p.name for p in mod_out.iterdir()) == [
            "0100_companion.xl",
            "0100_shared.archive",
            "0200_shared.archive",
            "0300_extra.archive",
        ]
        # Staging files untouched and free of leftover journals/backups
        assert src_a_arch.read_text(encoding="utf-8") == "ALPHA_SHARED_PAYLOAD"
        assert src_a_xl.read_text(encoding="utf-8") == "ALPHA_XL_PAYLOAD"
        assert src_b_arch.read_text(encoding="utf-8") == "BETA_SHARED_PAYLOAD"
        assert src_c_arch.read_text(encoding="utf-8") == "GAMMA_EXTRA_PAYLOAD"
        for sdir in (mod_a, mod_b, mod_c):
            leftovers = [p.name for p in sdir.iterdir() if p.name.startswith(".dmm_relink_")]
            assert leftovers == []

        ma = DeploymentManifest.load(mod_a / ".dmm_manifest.json")
        mb = DeploymentManifest.load(mod_b / ".dmm_manifest.json")
        mc = DeploymentManifest.load(mod_c / ".dmm_manifest.json")
        assert ma is not None and mb is not None and mc is not None
        ma_rels = sorted(r.rel_path for r in ma.deployed_files)
        assert ma_rels == [
            "archive/pc/mod/0100_companion.xl",
            "archive/pc/mod/0100_shared.archive",
            "bin/helper.dll",
        ]
        assert [r.rel_path for r in mb.deployed_files] == ["archive/pc/mod/0200_shared.archive"]
        assert [r.rel_path for r in mc.deployed_files] == ["archive/pc/mod/0300_extra.archive"]
        for m in (ma, mb, mc):
            for r in m.deployed_files:
                assert r.strategy == strategy
                if strategy == "copy":
                    assert r.sha256 is not None

    _assert_initial_pre_state()

    # Configure target swap & shift in DB: Mod B -> 100, Mod A -> 200, Mod C -> 400
    db.deploy_order.set_mod_order(
        "test_game", "default", uid_b, 100, tier=DeployOrderTier.HEAD, tier_index=1
    )
    db.deploy_order.set_mod_order(
        "test_game", "default", uid_a, 200, tier=DeployOrderTier.HEAD, tier_index=2
    )
    db.deploy_order.set_mod_order(
        "test_game", "default", uid_c, 400, tier=DeployOrderTier.HEAD, tier_index=3
    )

    service = DeployOrderService(db)
    orig_deploy = service.relink_service._deploy_single_file
    orig_replace = os.replace
    orig_unlink = Path.unlink
    orig_save = DeploymentManifest.save

    # 1. Inject ENOSPC on 1st replacement preparation
    calls = 0

    def fail_first_write(s_file: Path, d_path: Path, strat: str) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError(errno.ENOSPC, "No space left on first replacement write")
        return orig_deploy(s_file, d_path, strat)

    with monkeypatch.context() as mp:
        mp.setattr(service.relink_service, "_deploy_single_file", fail_first_write)
        with pytest.raises(OSError, match="first replacement write"):
            service.relink_all_orders("test_game", profile_id="default", plugin=plugin)
    _assert_initial_pre_state()

    # 2. Inject ENOSPC on later (3rd) replacement preparation
    calls = 0

    def fail_later_write(s_file: Path, d_path: Path, strat: str) -> str:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise OSError(errno.ENOSPC, "No space left on later replacement write")
        return orig_deploy(s_file, d_path, strat)

    with monkeypatch.context() as mp:
        mp.setattr(service.relink_service, "_deploy_single_file", fail_later_write)
        with pytest.raises(OSError, match="later replacement write"):
            service.relink_all_orders("test_game", profile_id="default", plugin=plugin)
    _assert_initial_pre_state()

    # 3. Inject EACCES during Phase 2a os.replace (after first swap target already replaced)
    replace_calls = 0

    def fail_second_placement(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        nonlocal replace_calls
        if str(src).endswith(".dmm_new"):
            replace_calls += 1
            if replace_calls == 2:
                raise PermissionError(errno.EACCES, "Permission denied placing second entry")
        orig_replace(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(os, "replace", fail_second_placement)
        with pytest.raises(PermissionError, match="placing second entry"):
            service.relink_all_orders("test_game", profile_id="default", plugin=plugin)
    _assert_initial_pre_state()

    # 4. Inject EACCES during Phase 2b vacated old-entry unlink (0300_extra.archive)
    def fail_vacated_unlink(self_path: Path, missing_ok: bool = False) -> None:
        if self_path.name == "0300_extra.archive":
            raise PermissionError(errno.EACCES, "Permission denied unlinking vacated entry")
        orig_unlink(self_path, missing_ok=missing_ok)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "unlink", fail_vacated_unlink)
        with pytest.raises(PermissionError, match="unlinking vacated entry"):
            service.relink_all_orders("test_game", profile_id="default", plugin=plugin)
    _assert_initial_pre_state()

    # 5. Inject ENOSPC on 1st DeploymentManifest.save
    save_calls = 0

    def fail_first_save(self_m: DeploymentManifest, m_path: Path) -> None:
        nonlocal save_calls
        save_calls += 1
        if save_calls == 1:
            raise OSError(errno.ENOSPC, "No space left saving first manifest")
        orig_save(self_m, m_path)

    with monkeypatch.context() as mp:
        mp.setattr(DeploymentManifest, "save", fail_first_save)
        with pytest.raises(OSError, match="saving first manifest"):
            service.relink_all_orders("test_game", profile_id="default", plugin=plugin)
    _assert_initial_pre_state()

    # 6. Inject ENOSPC on 2nd DeploymentManifest.save (also via single-mod swap relink_mod!)
    save_calls = 0

    def fail_second_save(self_m: DeploymentManifest, m_path: Path) -> None:
        nonlocal save_calls
        save_calls += 1
        if save_calls == 2:
            raise OSError(errno.ENOSPC, "No space left saving second manifest")
        orig_save(self_m, m_path)

    with monkeypatch.context() as mp:
        mp.setattr(DeploymentManifest, "save", fail_second_save)
        with pytest.raises(OSError, match="saving second manifest"):
            service.relink_mod("test_game", uid_a, profile_id="default")
    _assert_initial_pre_state()

    with monkeypatch.context() as mp:
        save_calls = 0
        mp.setattr(DeploymentManifest, "save", fail_second_save)
        with pytest.raises(OSError, match="saving second manifest"):
            service.relink_all_orders("test_game", profile_id="default", plugin=plugin)
    _assert_initial_pre_state()

    # 7. Unpatched execution commits cleanly, preserving strategies and staging files
    service.relink_all_orders("test_game", profile_id="default", plugin=plugin)

    _assert_strategy_match(p_0100_shared, src_b_arch, "BETA_SHARED_PAYLOAD")
    _assert_strategy_match(p_0200_shared, src_a_arch, "ALPHA_SHARED_PAYLOAD")
    _assert_strategy_match(mod_out / "0200_companion.xl", src_a_xl, "ALPHA_XL_PAYLOAD")
    _assert_strategy_match(mod_out / "0400_extra.archive", src_c_arch, "GAMMA_EXTRA_PAYLOAD")
    _assert_strategy_match(p_dll, src_a_dll, "ALPHA_DLL_PAYLOAD")
    assert sorted(p.name for p in mod_out.iterdir()) == [
        "0100_shared.archive",
        "0200_companion.xl",
        "0200_shared.archive",
        "0400_extra.archive",
    ]
    assert src_a_arch.read_text(encoding="utf-8") == "ALPHA_SHARED_PAYLOAD"
    assert src_b_arch.read_text(encoding="utf-8") == "BETA_SHARED_PAYLOAD"

    # 8. On EXDEV cross-device error during hardlink relink, manifest records 'copy' + sha256
    if strategy == "hardlink":
        from dunamodmanager.core.plugins.strategies import HardlinkStrategy

        def raise_exdev(*_args: object, **_kwargs: object) -> None:
            raise OSError(errno.EXDEV, "Invalid cross-device link")

        db.deploy_order.set_mod_order(
            "test_game", "default", uid_c, 500, tier=DeployOrderTier.HEAD, tier_index=3
        )
        with monkeypatch.context() as mp:
            mp.setattr(HardlinkStrategy, "deploy", raise_exdev)
            service.relink_mod("test_game", uid_c, profile_id="default", staging_dir=mod_c)

        p_0500 = mod_out / "0500_extra.archive"
        assert p_0500.is_file() and not p_0500.is_symlink()
        assert not os.path.samefile(p_0500, src_c_arch)
        mc_after = DeploymentManifest.load(mod_c / ".dmm_manifest.json")
        assert mc_after is not None
        assert mc_after.deployed_files[0].rel_path == "archive/pc/mod/0500_extra.archive"
        assert mc_after.deployed_files[0].strategy == "copy"
        assert mc_after.deployed_files[0].sha256 == compute_file_sha256(src_c_arch)


def test_relink_legacy_fallback_and_multi_component_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Unindexed legacy fallback mods and multi-component parents roll back
    deployed files and newly created manifests on failure, and succeed cleanly otherwise.
    """
    import errno

    staging_root = tmp_path / "staging" / "test_game"
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _g: staging_root)
    game_dir = tmp_path / "game_dir"
    mod_out = game_dir / "archive" / "pc" / "mod"
    mod_out.mkdir(parents=True)

    db = DatabaseManager(tmp_path / "test_fallback_rollback.sqlite")
    request.addfinalizer(db.close)
    uid_surgical = _mod_identity(db, "test_game", "801")
    uid_legacy = _mod_identity(db, "test_game", "802")
    uid_multi = _mod_identity(db, "test_game", "803")
    db.profiles.ensure_default_profile("test_game")

    plugin = _create_prefix_test_plugin(game_dir)
    plugin_registry.register(plugin)

    # 1. Surgical mod + unindexed legacy mod (no .dmm_manifest.json, unprefixed legacy symlink)
    mod_surg = staging_root / f"ModSurgical_{uid_surgical}"
    src_surg = mod_surg / "archive" / "pc" / "mod" / "surg.archive"
    src_surg.parent.mkdir(parents=True)
    src_surg.write_text("SURGICAL_CONTENT", encoding="utf-8")
    (mod_surg / ".dmm_staged").write_text("surg.zip", encoding="utf-8")
    db.save_local_file("test_game", uid_surgical, "surg.zip", status=ModStatus.ENABLED)
    stage_mod(mod_surg, game_dir, plugin=plugin, order_index=100, tier=DeployOrderTier.HEAD)

    mod_leg = staging_root / f"ModLegacy_{uid_legacy}"
    src_leg = mod_leg / "archive" / "pc" / "mod" / "legacy.archive"
    src_leg_cfg = mod_leg / "r6" / "scripts" / "legacy.reds"
    src_leg.parent.mkdir(parents=True)
    src_leg_cfg.parent.mkdir(parents=True)
    src_leg.write_text("LEGACY_ARCHIVE", encoding="utf-8")
    src_leg_cfg.write_text("LEGACY_SCRIPT", encoding="utf-8")
    (mod_leg / ".dmm_staged").write_text("legacy.zip", encoding="utf-8")
    db.save_local_file("test_game", uid_legacy, "legacy.zip", status=ModStatus.ENABLED)

    # Deploy legacy files without creating .dmm_manifest.json
    leg_old_arch = mod_out / "legacy.archive"
    leg_old_arch.symlink_to(src_leg)
    leg_old_cfg = game_dir / "r6" / "scripts" / "legacy.reds"
    leg_old_cfg.parent.mkdir(parents=True, exist_ok=True)
    leg_old_cfg.symlink_to(src_leg_cfg)
    assert not (mod_leg / ".dmm_manifest.json").exists()

    db.deploy_order.set_mod_order(
        "test_game", "default", uid_surgical, 200, tier=DeployOrderTier.HEAD, tier_index=1
    )
    db.deploy_order.set_mod_order(
        "test_game", "default", uid_legacy, 210, tier=DeployOrderTier.HEAD, tier_index=2
    )

    service = DeployOrderService(db)
    orig_save = DeploymentManifest.save

    # Fail when saving legacy fallback's new manifest: both surgical and legacy mods roll back!
    def fail_on_legacy_manifest(self_m: DeploymentManifest, m_path: Path) -> None:
        if m_path.parent == mod_leg:
            raise OSError(errno.ENOSPC, "No space saving legacy fallback manifest")
        orig_save(self_m, m_path)

    with monkeypatch.context() as mp:
        mp.setattr(DeploymentManifest, "save", fail_on_legacy_manifest)
        with pytest.raises(OSError, match="legacy fallback manifest"):
            service.relink_mod("test_game", uid_legacy, profile_id="default")

    assert leg_old_arch.is_symlink() and leg_old_arch.resolve() == src_leg.resolve()
    assert not (mod_out / "0210_legacy.archive").exists()
    assert not (mod_leg / ".dmm_manifest.json").exists()

    with monkeypatch.context() as mp:
        mp.setattr(DeploymentManifest, "save", fail_on_legacy_manifest)
        with pytest.raises(OSError, match="legacy fallback manifest"):
            service.relink_all_orders("test_game", profile_id="default", plugin=plugin)

    assert (mod_out / "0100_surg.archive").is_symlink()
    assert not (mod_out / "0200_surg.archive").exists()
    assert leg_old_arch.is_symlink() and leg_old_arch.resolve() == src_leg.resolve()
    assert leg_old_cfg.is_symlink() and leg_old_cfg.resolve() == src_leg_cfg.resolve()
    assert not (mod_out / "0210_legacy.archive").exists()
    assert not (mod_leg / ".dmm_manifest.json").exists()

    # Unpatched bulk relink migrates legacy mod cleanly and writes its manifest
    service.relink_all_orders("test_game", profile_id="default", plugin=plugin)
    assert (mod_out / "0200_surg.archive").is_symlink()
    assert (mod_out / "0210_legacy.archive").is_symlink()
    assert not leg_old_arch.exists()
    assert leg_old_cfg.is_symlink() and leg_old_cfg.resolve() == src_leg_cfg.resolve()
    leg_manifest = DeploymentManifest.load(mod_leg / ".dmm_manifest.json")
    assert leg_manifest is not None and len(leg_manifest.deployed_files) == 2

    # 2. Multi-component parent mod: failure in component 2 rolls back component 1
    comp1 = staging_root / f"MultiA_{uid_multi}"
    comp2 = staging_root / f"MultiB_{uid_multi}"
    for comp, archive_name, zip_name in (
        (comp1, "part1.archive", "part1.zip"),
        (comp2, "part2.archive", "part2.zip"),
    ):
        f_src = comp / "archive" / "pc" / "mod" / archive_name
        f_src.parent.mkdir(parents=True)
        f_src.write_text(archive_name.upper(), encoding="utf-8")
        (comp / ".dmm_staged").write_text(zip_name, encoding="utf-8")
        db.save_local_file("test_game", uid_multi, zip_name, status=ModStatus.ENABLED)
        stage_mod(comp, game_dir, plugin=plugin, order_index=300, tier=DeployOrderTier.HEAD)

    db.deploy_order.set_mod_order(
        "test_game", "default", uid_multi, 350, tier=DeployOrderTier.HEAD, tier_index=3
    )

    def fail_on_comp2_manifest(self_m: DeploymentManifest, m_path: Path) -> None:
        if m_path.parent == comp2:
            raise OSError(errno.ENOSPC, "No space saving second component manifest")
        orig_save(self_m, m_path)

    with monkeypatch.context() as mp:
        mp.setattr(DeploymentManifest, "save", fail_on_comp2_manifest)
        with pytest.raises(OSError, match="second component manifest"):
            service.relink_mod("test_game", uid_multi, profile_id="default")

    assert (mod_out / "0300_part1.archive").is_symlink()
    assert (mod_out / "0300_part2.archive").is_symlink()
    assert not (mod_out / "0350_part1.archive").exists()
    assert not (mod_out / "0350_part2.archive").exists()


def test_relink_failed_restoration_retains_identifiable_recovery_material(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If rollback itself encounters an OSError while restoring a mutated entry,
    sibling .dmm_bak backups and a .dmm_relink_recovery_<op_id>.json ledger remain on disk.
    """
    import errno
    import json
    import os

    staging_root = tmp_path / "staging" / "test_game"
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _g: staging_root)
    game_dir = tmp_path / "game_dir"
    game_dir.mkdir(parents=True)

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        deployment_rules=[DeploymentRule(pattern="**", strategy="copy")],
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            rule="last_wins",
            target_patterns=["archive/pc/mod/*.archive"],
            prefix_format="{index:04d}_",
            step_size=10,
        ),
    )

    mod_dir = staging_root / f"ModRecover_{_fixture_uid('901')}"
    src_file = mod_dir / "archive" / "pc" / "mod" / "precious.archive"
    src_file.parent.mkdir(parents=True)
    src_file.write_text("PRECIOUS_PRIOR_BYTES", encoding="utf-8")
    (mod_dir / ".dmm_staged").write_text("recover.zip", encoding="utf-8")

    stage_mod(mod_dir, game_dir, plugin=plugin, order_index=100, tier=DeployOrderTier.HEAD)
    mod_out = game_dir / "archive" / "pc" / "mod"
    old_deployed = mod_out / "0100_precious.archive"
    assert old_deployed.read_text(encoding="utf-8") == "PRECIOUS_PRIOR_BYTES"

    service = DeployOrderService(db=None)  # type: ignore[arg-type]
    orig_replace = os.replace

    def fail_save(_self_m: DeploymentManifest, _m_path: Path) -> None:
        raise OSError(errno.ENOSPC, "Manifest write failed after live swap")

    def fail_backup_restore(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if str(src).endswith(".dmm_bak") and str(dst).endswith("0100_precious.archive"):
            raise PermissionError(errno.EACCES, "Simulated permission failure during restore")
        orig_replace(src, dst)

    monkeypatch.setattr(DeploymentManifest, "save", fail_save)
    monkeypatch.setattr(os, "replace", fail_backup_restore)

    with pytest.raises(OSError, match="Manifest write failed") as exc_info:
        service.relink_service.relink_orderable_files(mod_dir, game_dir, plugin, new_prefix="0200_")

    notes = getattr(exc_info.value, "__notes__", [])
    assert any("recovery material retained" in n for n in notes)

    recovery_files = list(mod_dir.glob(".dmm_relink_recovery_*.json"))
    assert len(recovery_files) == 1
    ledger = json.loads(recovery_files[0].read_text(encoding="utf-8"))
    assert ledger["restoration_errors"]
    assert len(ledger["retained_backups"]) == 1

    retained_bak = Path(ledger["retained_backups"][0]["backup_path"])
    assert retained_bak.exists()
    assert retained_bak.suffix == ".dmm_bak"
    assert not plugin.deploy_order.is_orderable_path(retained_bak.relative_to(game_dir))
    assert retained_bak.read_text(encoding="utf-8") == "PRECIOUS_PRIOR_BYTES"


def test_relink_interrupted_commit_journal_replays_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """If a process terminates abruptly mid-commit without running in-process
    exception rollback, the persisted .dmm_relink_txn_*.json journal restores prior state
    idempotently on recovery or the next relink call.
    """
    staging_root = tmp_path / "staging" / "test_game"
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _g: staging_root)
    game_dir = tmp_path / "game_dir"
    game_dir.mkdir(parents=True)

    db = DatabaseManager(tmp_path / "test_interrupted_commit_journal.sqlite")
    request.addfinalizer(db.close)
    uid_a = _mod_identity(db, "test_game", "951")
    uid_b = _mod_identity(db, "test_game", "952")
    db.profiles.ensure_default_profile("test_game")

    plugin = _create_prefix_test_plugin(game_dir)
    plugin_registry.register(plugin)

    mod_a = staging_root / f"ModJrnA_{uid_a}"
    src_a = mod_a / "archive" / "pc" / "mod" / "shared.archive"
    src_a.parent.mkdir(parents=True)
    src_a.write_text("JOURNAL_A", encoding="utf-8")
    (mod_a / ".dmm_staged").write_text("ja.zip", encoding="utf-8")

    mod_b = staging_root / f"ModJrnB_{uid_b}"
    src_b = mod_b / "archive" / "pc" / "mod" / "shared.archive"
    src_b.parent.mkdir(parents=True)
    src_b.write_text("JOURNAL_B", encoding="utf-8")
    (mod_b / ".dmm_staged").write_text("jb.zip", encoding="utf-8")

    db.save_local_file("test_game", uid_a, "ja.zip", status=ModStatus.ENABLED)
    db.save_local_file("test_game", uid_b, "jb.zip", status=ModStatus.ENABLED)
    stage_mod(mod_a, game_dir, plugin=plugin, order_index=100, tier=DeployOrderTier.HEAD)
    stage_mod(mod_b, game_dir, plugin=plugin, order_index=200, tier=DeployOrderTier.HEAD)

    db.deploy_order.set_mod_order(
        "test_game", "default", uid_b, 100, tier=DeployOrderTier.HEAD, tier_index=1
    )
    db.deploy_order.set_mod_order(
        "test_game", "default", uid_a, 200, tier=DeployOrderTier.HEAD, tier_index=2
    )

    class _SimulatedAbruptKill(BaseException):
        """Bypasses except Exception to leave mid-commit journal and partial disk state."""

    service = DeployOrderService(db)
    orig_save = DeploymentManifest.save
    saves = 0

    def kill_after_first_manifest_save(self_m: DeploymentManifest, m_path: Path) -> None:
        nonlocal saves
        saves += 1
        orig_save(self_m, m_path)
        if saves == 1:
            raise _SimulatedAbruptKill("abrupt termination mid-Phase-3")

    with monkeypatch.context() as mp:
        mp.setattr(DeploymentManifest, "save", kill_after_first_manifest_save)
        with pytest.raises(_SimulatedAbruptKill):
            service.relink_all_orders("test_game", profile_id="default", plugin=plugin)

    # Confirm partial commit + leftover journal exist on disk
    txn_files = list(mod_b.glob(".dmm_relink_txn_*.json")) + list(
        mod_a.glob(".dmm_relink_txn_*.json")
    )
    assert len(txn_files) == 1

    # Replay journal explicitly (and verify idempotency on second call)
    recovered = service.recover_interrupted_relinks([mod_a])
    assert recovered == 1
    assert service.recover_interrupted_relinks([mod_a, mod_b]) == 0

    mod_out = game_dir / "archive" / "pc" / "mod"
    assert (mod_out / "0100_shared.archive").resolve() == src_a.resolve()
    assert (mod_out / "0200_shared.archive").resolve() == src_b.resolve()
    assert sorted(p.name for p in mod_out.iterdir()) == [
        "0100_shared.archive",
        "0200_shared.archive",
    ]
    ma_restored = DeploymentManifest.load(mod_a / ".dmm_manifest.json")
    mb_restored = DeploymentManifest.load(mod_b / ".dmm_manifest.json")
    assert ma_restored is not None and mb_restored is not None
    assert ma_restored.deployed_files[0].rel_path == "archive/pc/mod/0100_shared.archive"
    assert mb_restored.deployed_files[0].rel_path == "archive/pc/mod/0200_shared.archive"
    assert list(mod_a.glob(".dmm_relink_*")) == []
    assert list(mod_b.glob(".dmm_relink_*")) == []

    # Subsequent normal relink succeeds cleanly
    service.relink_all_orders("test_game", profile_id="default", plugin=plugin)
    assert (mod_out / "0100_shared.archive").resolve() == src_b.resolve()
    assert (mod_out / "0200_shared.archive").resolve() == src_a.resolve()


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


def test_recovery_scans_each_parent_once_and_restores_sibling_journals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request
) -> None:
    """Recovery remains sibling-aware without revisiting the same parent per mod."""
    import json

    roots = [tmp_path / "staging_a", tmp_path / "staging_b"]
    supplied = []
    targets = []
    for root in roots:
        root.mkdir()
        for i in range(8):
            directory = root / f"test_mod_{i}"
            directory.mkdir()
            if i < 7:
                supplied.append(directory)
            else:
                target = tmp_path / f"partial_{root.name}"
                target.write_text("partial deployment")
                targets.append(target)
                (directory / ".dmm_relink_txn_test.json").write_text(
                    json.dumps({"op_id": root.name, "new_only_targets": [str(target)]})
                )
    # A symlinked sibling must never participate in recovery.
    outside = tmp_path / "outside"
    outside.mkdir()
    protected = outside / "protected"
    protected.write_text("keep")
    (outside / ".dmm_relink_txn_test.json").write_text(
        json.dumps({"new_only_targets": [str(protected)]})
    )
    (roots[0] / "linked_mod").symlink_to(outside, target_is_directory=True)
    import os

    original = os.scandir
    visits = dict.fromkeys(roots, 0)

    def count_listings(path):
        resolved = Path(path)
        if resolved in visits:
            visits[resolved] += 1
        return original(path)

    monkeypatch.setattr(os, "scandir", count_listings)
    db = DatabaseManager(tmp_path / "recovery.sqlite")
    request.addfinalizer(db.close)
    service = DeployOrderService(db)
    assert service.recover_interrupted_relinks(supplied) == 2
    assert all(not target.exists() for target in targets)
    assert protected.read_text() == "keep"
    assert list(visits.values()) == [1, 1]
    assert service.recover_interrupted_relinks(supplied) == 0


def test_recovery_retries_parent_listing_after_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request
) -> None:
    """An incomplete parent scan must not suppress a later discovery attempt."""
    import json

    root = tmp_path / "staging"
    root.mkdir()
    supplied = [root / "test_mod_a", root / "test_mod_b"]
    sibling = root / "test_mod_sibling"
    for directory in [*supplied, sibling]:
        directory.mkdir()
    partial = tmp_path / "partial"
    partial.write_text("partial")
    journal = sibling / ".dmm_relink_txn_test.json"
    journal.write_text(json.dumps({"new_only_targets": [str(partial)]}))
    import os

    original = os.scandir
    attempts = 0

    def deny_first(path):
        nonlocal attempts
        if Path(path) == root:
            attempts += 1
            if attempts == 1:
                raise PermissionError("temporarily inaccessible staging parent")
        return original(path)

    monkeypatch.setattr(os, "scandir", deny_first)
    db = DatabaseManager(tmp_path / "recovery.sqlite")
    request.addfinalizer(db.close)
    service = DeployOrderService(db)
    assert service.recover_interrupted_relinks(supplied) == 1
    assert not partial.exists()
    assert not journal.exists()
    assert attempts == 2


@pytest.mark.parametrize("indexed", [False, True])
def test_sibling_discovery_scans_each_parent_once_and_finds_competing_manifests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, indexed: bool
) -> None:
    from dunamodmanager.core.plugins.models import DeploymentRecord
    from dunamodmanager.core.services.relink_service import _OwnershipLookup
    from dunamodmanager.core.staging import StagingIndex

    roots = [tmp_path / "staging_a", tmp_path / "staging_b"]
    requested, providers = [], []
    destinations = tmp_path / "game"
    destinations.mkdir()
    for root in roots:
        root.mkdir()
        for i in range(4):
            directory = root / f"provider_{i}"
            directory.mkdir()
            if i < 2:
                requested.append(directory)
                continue
            source = directory / "payload.archive"
            source.write_text(f"{root.name}-{i}")
            destination = destinations / f"{root.name}-{i}.archive"
            destination.symlink_to(source)
            DeploymentManifest(
                mod_uid=_fixture_uid(f"{root.name}-{i}"),
                file_name=f"provider_{i}.zip",
                deployed_files=[
                    DeploymentRecord(
                        rel_path=destination.name,
                        source_rel_path=source.name,
                        strategy="symlink",
                    )
                ],
            ).save(directory / ".dmm_manifest.json")
            providers.append((directory, destination))

    outside = tmp_path / "outside"
    outside.mkdir()
    manifest = providers[0][0] / ".dmm_manifest.json"
    (outside / ".dmm_manifest.json").write_bytes(manifest.read_bytes())
    (roots[0] / "linked_directory").symlink_to(outside, target_is_directory=True)
    linked_manifest = roots[1] / "linked_manifest"
    linked_manifest.mkdir()
    (linked_manifest / ".dmm_manifest.json").symlink_to(manifest)
    index = StagingIndex({}, {}, {providers[0][0], providers[2][0]}, roots[0]) if indexed else None
    original = Path.iterdir
    listings = dict.fromkeys(roots, 0)
    visits = dict.fromkeys(roots, 0)

    def counted(path):
        if path in listings:
            listings[path] += 1
        for entry in original(path):
            if path in visits:
                visits[path] += 1
            yield entry

    monkeypatch.setattr(Path, "iterdir", counted)
    db = DatabaseManager(tmp_path / "discovery.sqlite")
    service = DeployOrderService(db)
    try:
        for _ in range(2):
            discovered = service.relink_service._discover_sibling_manifests(
                requested, staging_index=index
            )
            assert set(discovered) == {directory.resolve() for directory, _ in providers}
        assert list(listings.values()) == [2, 2]
        assert list(visits.values()) == [10, 10]
        ownership = _OwnershipLookup()
        for directory, destination in providers:
            owned, owner, loaded = service.relink_service._find_competing_mod_owner(
                destination,
                requested[0],
                discovered,
                {"game_root": destinations},
                ownership_index=ownership,
            )
            assert owned and owner == directory.resolve()
            assert loaded is discovered[owner]
            # The destination index must not cache a positive ownership decision.
            destination.unlink()
            destination.write_text("replaced by user")
            assert service.relink_service._find_competing_mod_owner(
                destination,
                requested[0],
                discovered,
                {"game_root": destinations},
                ownership_index=ownership,
            ) == (False, None, None)
    finally:
        db.close()


def test_sibling_discovery_retries_parent_after_partial_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dunamodmanager.core.plugins.models import DeploymentRecord

    root = tmp_path / "staging"
    root.mkdir()
    requested = [root / f"requested_{i}" for i in range(3)]
    sibling = root / "unindexed_provider"
    for directory in [*requested, sibling]:
        directory.mkdir()
    DeploymentManifest(
        mod_uid=_fixture_uid("unindexed_provider"),
        file_name="provider.zip",
        deployed_files=[DeploymentRecord(rel_path="shared.archive", strategy="symlink")],
    ).save(sibling / ".dmm_manifest.json")
    original = Path.iterdir
    attempts = 0

    def interrupted(path):
        nonlocal attempts
        if path == root:
            attempts += 1
            if attempts == 1:
                yield requested[0]
                raise PermissionError("parent became inaccessible during enumeration")
        yield from original(path)

    monkeypatch.setattr(Path, "iterdir", interrupted)
    db = DatabaseManager(tmp_path / "discovery.sqlite")
    try:
        manifests = DeployOrderService(db).relink_service._discover_sibling_manifests(requested)
        assert set(manifests) == {sibling.resolve()}
        assert manifests[sibling.resolve()].mod_uid == _fixture_uid("unindexed_provider")
        assert attempts == 2
    finally:
        db.close()


def test_bulk_relink_reuses_preflight_checks_across_multi_root_and_strategies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify bulk relink reuses manifest parses and preflight validations while producing
    identical multi-root, multi-component, multi-strategy, and non-orderable outcomes.
    """
    import os
    from collections import Counter
    from typing import Any

    from dunamodmanager.core.plugins.models import DeploymentRecord

    staging_root = tmp_path / "staging" / "test_game"
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _g: staging_root)
    game_root = tmp_path / "game_dir"
    app_data_root = tmp_path / "app_data_dir"
    game_root.mkdir(parents=True)
    app_data_root.mkdir(parents=True)

    db = DatabaseManager(tmp_path / "test_preflight_reuse.sqlite")
    uid_parent = _mod_identity(db, "test_game", "801")
    uid_second = _mod_identity(db, "test_game", "802")
    uid_disabled = _mod_identity(db, "test_game", "803")
    db.profiles.ensure_default_profile("test_game")

    class _MultiRootPlugin(BaseGamePlugin):
        def resolve_target_roots(
            self,
            *,
            game_install_dir: Path | None = None,
            deployment_root: Path | None = None,
        ) -> dict[str, Path]:
            base = game_install_dir or deployment_root or self.deployment_root
            assert base is not None
            return {"game_root": base, "app_data": app_data_root}

    plugin = _MultiRootPlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_root,
        deployment_rules=[
            DeploymentRule(pattern="configs/*.ini", strategy="copy", target_root="app_data"),
            DeploymentRule(pattern="mods/hl/*.archive", strategy="hardlink"),
            DeploymentRule(pattern="**", strategy="symlink"),
        ],
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            rule="last_wins",
            target_patterns=["mods/**/*.archive", "configs/*.ini"],
            prefix_format="{index:04d}_",
            step_size=10,
        ),
    )
    plugin_registry.register(plugin)

    # Same-basename multi-component mod under uid_parent (different staging component dirs)
    comp_a = staging_root / f"Pack_PartA_{uid_parent}"
    comp_b = staging_root / f"Pack_PartB_{uid_parent}"
    mod_two = staging_root / f"CompanionMod_{uid_second}"
    mod_off = staging_root / f"DisabledMod_{uid_disabled}"

    for sdir, zname, _status in (
        (comp_a, "part_a.zip", ModStatus.ENABLED),
        (comp_b, "part_b.zip", ModStatus.ENABLED),
        (mod_two, "mod_two.zip", ModStatus.ENABLED),
        (mod_off, "mod_off.zip", ModStatus.DOWNLOADED),
    ):
        sdir.mkdir(parents=True)
        (sdir / ".dmm_staged").write_text(zname, encoding="utf-8")

    # Component A: symlink + hardlink orderables + non-orderable DLL
    (comp_a / "mods" / "sym").mkdir(parents=True)
    (comp_a / "mods" / "hl").mkdir(parents=True)
    (comp_a / "bin").mkdir(parents=True)
    (comp_a / "mods" / "sym" / "shared.archive").write_text("COMP_A_SYM", encoding="utf-8")
    (comp_a / "mods" / "hl" / "hard.archive").write_text("COMP_A_HL", encoding="utf-8")
    (comp_a / "bin" / "keep.dll").write_text("KEEP_DLL", encoding="utf-8")

    # Component B: same basename 'shared.archive' under different subdir + secondary root copy .ini
    (comp_b / "mods" / "alt").mkdir(parents=True)
    (comp_b / "configs").mkdir(parents=True)
    (comp_b / "mods" / "alt" / "shared.archive").write_text("COMP_B_SYM", encoding="utf-8")
    (comp_b / "configs" / "settings.ini").write_text("[section]\nk=v\n", encoding="utf-8")

    # Second enabled mod
    (mod_two / "mods" / "sym").mkdir(parents=True)
    (mod_two / "mods" / "sym" / "second.archive").write_text("MOD_TWO", encoding="utf-8")

    # Disabled sibling manifest on disk
    (mod_off / "mods" / "sym").mkdir(parents=True)
    (mod_off / "mods" / "sym" / "off.archive").write_text("DISABLED", encoding="utf-8")

    db.save_local_file("test_game", uid_parent, "part_a.zip", status=ModStatus.ENABLED)
    db.save_local_file("test_game", uid_parent, "part_b.zip", status=ModStatus.ENABLED)
    db.save_local_file("test_game", uid_second, "mod_two.zip", status=ModStatus.ENABLED)
    db.save_local_file("test_game", uid_disabled, "mod_off.zip", status=ModStatus.DOWNLOADED)
    db.profiles.update_single_profile_state(
        "test_game", "default", uid_parent, "part_a.zip", ModStatus.ENABLED
    )
    db.profiles.update_single_profile_state(
        "test_game", "default", uid_parent, "part_b.zip", ModStatus.ENABLED
    )
    db.profiles.update_single_profile_state(
        "test_game", "default", uid_second, "mod_two.zip", ModStatus.ENABLED
    )

    stage_mod(comp_a, game_root, plugin=plugin, order_index=100, tier="HEAD")
    stage_mod(comp_b, game_root, plugin=plugin, order_index=100, tier="HEAD")
    stage_mod(mod_two, game_root, plugin=plugin, order_index=110, tier="HEAD")
    DeploymentManifest(
        mod_uid=uid_disabled,
        file_name="mod_off.zip",
        deployed_files=[DeploymentRecord(rel_path="mods/sym/0900_off.archive", strategy="symlink")],
    ).save(mod_off / ".dmm_manifest.json")

    db.deploy_order.set_batch_mod_orders(
        "test_game",
        "default",
        [
            (uid_parent, DeployOrderTier.HEAD, 2, 120),
            (uid_second, DeployOrderTier.HEAD, 1, 130),
        ],
    )

    svc = DeployOrderService(db)
    svc.clear_orderable_cache()

    load_counts: Counter[Path] = Counter()
    src_checks: Counter[tuple[Path, str]] = Counter()
    dest_checks: Counter[tuple[Path, str, str]] = Counter()
    lexical_calls = 0

    from dunamodmanager.core.services.relink_service import RelinkService

    orig_load = DeploymentManifest.load
    orig_src_val = RelinkService._validate_source_within_staging
    orig_dst_val = RelinkService._validate_dest_within_target_root
    orig_lex = relink_transaction.lexical_path_key

    def counted_load(cls_or_path: Any, maybe_path: Any = None) -> Any:
        target = Path(maybe_path if maybe_path is not None else cls_or_path)
        load_counts[target] += 1
        return orig_load(target)

    def counted_src(
        staging_dir: Path,
        staging_dir_resolved: Path,
        src_rel_str: str,
        **kwargs: Any,
    ) -> Any:
        src_checks[(staging_dir, src_rel_str)] += 1
        return orig_src_val(staging_dir, staging_dir_resolved, src_rel_str, **kwargs)

    def counted_dst(
        target_root_dir: Path,
        target_root_resolved: Path,
        rel_str: str,
        field_name: str = "rel_path",
        **kwargs: Any,
    ) -> Any:
        dest_checks[(target_root_dir, field_name, rel_str)] += 1
        return orig_dst_val(target_root_dir, target_root_resolved, rel_str, field_name, **kwargs)

    def counted_lex(path: Path, resolved_parents: dict[Path, Path] | None = None) -> Path:
        nonlocal lexical_calls
        lexical_calls += 1
        return orig_lex(path, resolved_parents=resolved_parents)

    monkeypatch.setattr(DeploymentManifest, "load", classmethod(counted_load))
    monkeypatch.setattr(RelinkService, "_validate_source_within_staging", staticmethod(counted_src))
    monkeypatch.setattr(
        RelinkService, "_validate_dest_within_target_root", staticmethod(counted_dst)
    )
    monkeypatch.setattr(relink_transaction, "lexical_path_key", counted_lex)

    try:
        res = svc.relink_all_orders("test_game")
    finally:
        db.close()

    # Manifest parsing and source/old-destination preflight checks execute once per input
    assert all(count == 1 for count in load_counts.values()), dict(load_counts)
    assert len(src_checks) == 6
    assert all(count == 1 for count in src_checks.values()), dict(src_checks)
    old_dest_counts = {k: v for k, v in dest_checks.items() if k[1] == "rel_path"}
    new_dest_counts = {k: v for k, v in dest_checks.items() if k[1] == "expected_dest_rel"}
    assert len(old_dest_counts) == 6
    assert all(count == 1 for count in old_dest_counts.values()), old_dest_counts
    assert len(new_dest_counts) == 5
    assert all(count == 1 for count in new_dest_counts.values()), new_dest_counts
    # Phase 1/2 should not duplicate lexical resolution already computed in preflight
    assert lexical_calls <= 10

    # Physical outcomes across both roots & all strategies
    assert (game_root / "mods" / "sym" / "0120_shared.archive").is_symlink()
    assert (game_root / "mods" / "sym" / "0120_shared.archive").resolve() == (
        comp_a / "mods" / "sym" / "shared.archive"
    ).resolve()
    assert not (game_root / "mods" / "sym" / "0100_shared.archive").exists()

    assert (game_root / "mods" / "hl" / "0120_hard.archive").is_file()
    assert os.path.samefile(
        game_root / "mods" / "hl" / "0120_hard.archive",
        comp_a / "mods" / "hl" / "hard.archive",
    )
    assert not (game_root / "mods" / "hl" / "0100_hard.archive").exists()

    assert (game_root / "bin" / "keep.dll").is_symlink()
    assert (game_root / "mods" / "alt" / "0120_shared.archive").resolve() == (
        comp_b / "mods" / "alt" / "shared.archive"
    ).resolve()

    new_ini = app_data_root / "configs" / "0120_settings.ini"
    assert new_ini.is_file() and not new_ini.is_symlink()
    assert new_ini.read_text(encoding="utf-8") == "[section]\nk=v\n"
    assert not (app_data_root / "configs" / "0100_settings.ini").exists()

    assert (game_root / "mods" / "sym" / "0130_second.archive").resolve() == (
        mod_two / "mods" / "sym" / "second.archive"
    ).resolve()
    assert not (game_root / "mods" / "sym" / "0110_second.archive").exists()
    assert len(res[uid_parent]) == 5
    assert len(res[uid_second]) == 1


@pytest.mark.parametrize("strategy_mode", ["prefix_rename", "sequential"])
@pytest.mark.parametrize(
    "unsafe_case",
    ["rel_traversal", "dest_parent_symlink", "source_leaf_symlink"],
)
def test_relink_all_orders_rejects_unsafe_non_orderable_manifest_entries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    strategy_mode: str,
    unsafe_case: str,
) -> None:
    """Unsafe non-orderable manifest records must fail preflight before any sequential naming
    or filesystem mutations across all enabled mods.
    """
    staging_root = tmp_path / "staging" / "test_game"
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _g: staging_root)
    game_dir = tmp_path / "game_dir"
    game_dir.mkdir(parents=True)
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir(parents=True)
    outside_dll = outside_dir / "evil.dll"
    outside_dll.write_text("EVIL", encoding="utf-8")

    db = DatabaseManager(tmp_path / f"test_non_orderable_{strategy_mode}_{unsafe_case}.sqlite")
    uid_clean = _mod_identity(db, "test_game", "811")
    uid_bad = _mod_identity(db, "test_game", "812")
    db.profiles.ensure_default_profile("test_game")

    deploy_cfg = (
        DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            rule="last_wins",
            target_patterns=["archive/*.pak"],
            prefix_format="{index:04d}_",
            step_size=10,
        )
        if strategy_mode == "prefix_rename"
        else DeployOrderConfig(
            enabled=True,
            strategy="sequential_index",
            target_patterns=["archive/*.pak"],
            default_start_index=10,
            sequence_format="mod{index:03d}.pak",
        )
    )
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        deployment_rules=[DeploymentRule(pattern="**", strategy="symlink")],
        deploy_order=deploy_cfg,
    )
    plugin_registry.register(plugin)

    mod_clean = staging_root / f"CleanMod_{uid_clean}"
    mod_bad = staging_root / f"BadMod_{uid_bad}"
    (mod_clean / "archive").mkdir(parents=True)
    (mod_clean / "archive" / "clean.pak").write_text("CLEAN", encoding="utf-8")
    (mod_clean / ".dmm_staged").write_text("clean.zip", encoding="utf-8")

    (mod_bad / "archive").mkdir(parents=True)
    (mod_bad / "bin").mkdir(parents=True)
    (mod_bad / "archive" / "bad.pak").write_text("BAD_PAK", encoding="utf-8")
    (mod_bad / "bin" / "safe.dll").write_text("SAFE_DLL", encoding="utf-8")
    (mod_bad / ".dmm_staged").write_text("bad.zip", encoding="utf-8")

    db.save_local_file("test_game", uid_clean, "clean.zip", status=ModStatus.ENABLED)
    db.save_local_file("test_game", uid_bad, "bad.zip", status=ModStatus.ENABLED)
    db.profiles.update_single_profile_state(
        "test_game", "default", uid_clean, "clean.zip", ModStatus.ENABLED
    )
    db.profiles.update_single_profile_state(
        "test_game", "default", uid_bad, "bad.zip", ModStatus.ENABLED
    )

    stage_mod(mod_clean, game_dir, plugin=plugin, order_index=100, tier="HEAD")
    stage_mod(mod_bad, game_dir, plugin=plugin, order_index=110, tier="HEAD")

    bad_manifest = DeploymentManifest.load(mod_bad / ".dmm_manifest.json")
    assert bad_manifest is not None
    bad_pak_rel = next(
        r.rel_path for r in bad_manifest.deployed_files if r.rel_path.endswith(".pak")
    )
    non_ord_rec = next(r for r in bad_manifest.deployed_files if r.rel_path.endswith(".dll"))
    if unsafe_case == "rel_traversal":
        non_ord_rec.rel_path = "../outside/evil.dll"
    elif unsafe_case == "dest_parent_symlink":
        (game_dir / "bin" / "safe.dll").unlink()
        (game_dir / "bin").rmdir()
        (game_dir / "bin").symlink_to(outside_dir)
    elif unsafe_case == "source_leaf_symlink":
        (mod_bad / "bin" / "safe.dll").unlink()
        (mod_bad / "bin" / "safe.dll").symlink_to(outside_dll)
    bad_manifest.save(mod_bad / ".dmm_manifest.json")

    db.deploy_order.set_batch_mod_orders(
        "test_game",
        "default",
        [
            (uid_clean, DeployOrderTier.HEAD, 1, 200),
            (uid_bad, DeployOrderTier.HEAD, 2, 210),
        ],
    )

    clean_pak_before = (
        game_dir / "archive" / "0100_clean.pak"
        if strategy_mode == "prefix_rename"
        else game_dir / "archive" / "mod010.pak"
    )
    if strategy_mode == "sequential":
        clean_manifest = DeploymentManifest.load(mod_clean / ".dmm_manifest.json")
        assert clean_manifest is not None
        clean_pak_before = game_dir / clean_manifest.deployed_files[0].rel_path
    clean_manifest_before_text = (mod_clean / ".dmm_manifest.json").read_text(encoding="utf-8")
    assert clean_pak_before.is_symlink()
    before_inode = clean_pak_before.lstat().st_ino
    bad_pak_before = game_dir / bad_pak_rel
    assert bad_pak_before.is_symlink()
    bad_inode_before = bad_pak_before.lstat().st_ino

    svc = DeployOrderService(db)
    try:
        with pytest.raises(ValueError):
            svc.relink_all_orders("test_game")
        # Clean mod and valid bad-mod archive remain untouched on disk and in manifest
        assert clean_pak_before.is_symlink()
        assert clean_pak_before.lstat().st_ino == before_inode
        assert (mod_clean / ".dmm_manifest.json").read_text(
            encoding="utf-8"
        ) == clean_manifest_before_text
        assert bad_pak_before.is_symlink()
        assert bad_pak_before.lstat().st_ino == bad_inode_before
        assert outside_dll.read_text(encoding="utf-8") == "EVIL"
    finally:
        db.close()


@pytest.mark.parametrize(
    "race_point",
    [
        "phase1_existing_ancestor_symlink_before_mkdir",
        "phase1_source_parent_symlink_before_deploy",
        "phase1_external_replacement_of_old_entry",
        "phase2_concurrent_new_file_before_replace",
        "phase2_vanish_before_phase1_then_reappear_before_replace",
        "phase2_post_backup_external_edit_before_replace",
        "phase2_external_replacement_of_old_before_unlink",
        "phase2_parent_symlink_swap_before_unlink",
        "phase3_manifest_symlink_before_save",
    ],
)
def test_relink_detects_live_external_replacement_races_and_rolls_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    race_point: str,
) -> None:
    """Detect concurrent external replacements between preflight and mutation phases,
    refuse unsafe writes/unlinks/rollbacks, and roll back prior state cleanly.
    """
    staging_root = tmp_path / "staging" / "test_game"
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _g: staging_root)
    game_dir = tmp_path / "game_dir"
    game_dir.mkdir(parents=True)
    outside_dir = tmp_path / "outside_evil"
    outside_dir.mkdir(parents=True)

    db = DatabaseManager(tmp_path / f"test_race_{race_point}.sqlite")
    uid_a = _mod_identity(db, "test_game", "821")
    uid_b = _mod_identity(db, "test_game", "822")
    uid_c = _mod_identity(db, "test_game", "823")
    db.profiles.ensure_default_profile("test_game")

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        deployment_rules=[DeploymentRule(pattern="**", strategy="symlink")],
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            rule="last_wins",
            target_patterns=["mods/**/*.pak"],
            prefix_format="{index:04d}_",
            step_size=10,
        ),
    )
    plugin_registry.register(plugin)

    mod_a = staging_root / f"ModA_{uid_a}"
    mod_b = staging_root / f"ModB_{uid_b}"
    (mod_a / "mods" / "a").mkdir(parents=True)
    (mod_a / "mods" / "a" / "alpha.pak").write_text("ALPHA", encoding="utf-8")
    (mod_a / ".dmm_staged").write_text("a.zip", encoding="utf-8")

    (mod_b / "mods" / "b" / "nested").mkdir(parents=True)
    (mod_b / "mods" / "b" / "nested" / "beta.pak").write_text("BETA", encoding="utf-8")
    (mod_b / ".dmm_staged").write_text("b.zip", encoding="utf-8")

    db.save_local_file("test_game", uid_a, "a.zip", status=ModStatus.ENABLED)
    db.save_local_file("test_game", uid_b, "b.zip", status=ModStatus.ENABLED)
    db.profiles.update_single_profile_state(
        "test_game", "default", uid_a, "a.zip", ModStatus.ENABLED
    )
    db.profiles.update_single_profile_state(
        "test_game", "default", uid_b, "b.zip", ModStatus.ENABLED
    )

    stage_mod(mod_a, game_dir, plugin=plugin, order_index=100, tier="HEAD")
    stage_mod(mod_b, game_dir, plugin=plugin, order_index=110, tier="HEAD")

    old_a = game_dir / "mods" / "a" / "0100_alpha.pak"
    old_b = game_dir / "mods" / "b" / "nested" / "0110_beta.pak"
    assert old_a.is_symlink() and old_b.is_symlink()

    order_rows = [
        (uid_a, DeployOrderTier.HEAD, 1, 200),
        (uid_b, DeployOrderTier.HEAD, 2, 210),
    ]
    if race_point in {
        "phase2_vanish_before_phase1_then_reappear_before_replace",
        "phase2_post_backup_external_edit_before_replace",
    }:
        mod_c = staging_root / f"ModC_{uid_c}"
        (mod_c / "mods" / "b" / "nested").mkdir(parents=True)
        (mod_c / "mods" / "b" / "nested" / "beta.pak").write_text("GAMMA_BETA", encoding="utf-8")
        (mod_c / ".dmm_staged").write_text("c.zip", encoding="utf-8")
        db.save_local_file("test_game", uid_c, "c.zip", status=ModStatus.ENABLED)
        db.profiles.update_single_profile_state(
            "test_game", "default", uid_c, "c.zip", ModStatus.ENABLED
        )
        stage_mod(mod_c, game_dir, plugin=plugin, order_index=210, tier="HEAD")
        order_rows.append((uid_c, DeployOrderTier.HEAD, 3, 230))

    db.deploy_order.set_batch_mod_orders("test_game", "default", order_rows)

    svc = DeployOrderService(db)
    import os

    orig_deploy = svc.relink_service._deploy_single_file
    orig_replace = os.replace
    orig_save = DeploymentManifest.save
    preserved_target: Path | None = None
    preserved_extra: Path | None = None
    expected_recovery_ledger = False

    if race_point == "phase1_existing_ancestor_symlink_before_mkdir":
        # Remove beta.pak's deepest dir 'nested' so Phase 1 must create it, while mods/b exists.
        b_manifest = DeploymentManifest.load(mod_b / ".dmm_manifest.json")
        assert b_manifest is not None
        old_b.unlink()
        (game_dir / "mods" / "b" / "nested").rmdir()
        b_manifest.deployed_files[0].rel_path = "mods/a/0110_beta_missing.pak"
        b_manifest.save(mod_b / ".dmm_manifest.json")

        def inject_parent_symlink(src: Path, dest: Path, strat: str) -> str:
            res = orig_deploy(src, dest, strat)
            if src.name == "alpha.pak":
                evil_b = outside_dir / "b_dir"
                evil_b.mkdir(exist_ok=True)
                (game_dir / "mods" / "b").rmdir()
                (game_dir / "mods" / "b").symlink_to(evil_b)
            return res

        monkeypatch.setattr(svc.relink_service, "_deploy_single_file", inject_parent_symlink)
        expected_exc: type[BaseException] = ValueError

    elif race_point == "phase1_source_parent_symlink_before_deploy":
        evil_src_parent = outside_dir / "evil_nested"
        evil_src_parent.mkdir(parents=True)
        (evil_src_parent / "beta.pak").write_text("EVIL_BETA", encoding="utf-8")

        def inject_src_parent_symlink(src: Path, dest: Path, strat: str) -> str:
            res = orig_deploy(src, dest, strat)
            if src.name == "alpha.pak":
                nested_dir = mod_b / "mods" / "b" / "nested"
                (nested_dir / "beta.pak").unlink()
                nested_dir.rmdir()
                nested_dir.symlink_to(evil_src_parent)
            return res

        monkeypatch.setattr(svc.relink_service, "_deploy_single_file", inject_src_parent_symlink)
        expected_exc = ValueError

    elif race_point == "phase1_external_replacement_of_old_entry":

        def inject_external_old_edit(src: Path, dest: Path, strat: str) -> str:
            res = orig_deploy(src, dest, strat)
            if src.name == "alpha.pak":
                old_b.unlink()
                old_b.write_text("USER_CUSTOM_BETA", encoding="utf-8")
            return res

        monkeypatch.setattr(svc.relink_service, "_deploy_single_file", inject_external_old_edit)
        preserved_target = old_b
        expected_exc = FileExistsError

    elif race_point == "phase2_concurrent_new_file_before_replace":
        new_b = game_dir / "mods" / "b" / "nested" / "0210_beta.pak"

        def inject_concurrent_target(src: Path | str, dst: Path | str) -> None:
            orig_replace(src, dst)
            if Path(dst).name == "0200_alpha.pak" and not new_b.exists():
                new_b.write_text("CONCURRENT_USER_FILE", encoding="utf-8")

        monkeypatch.setattr(os, "replace", inject_concurrent_target)
        preserved_target = new_b
        expected_exc = FileExistsError

    elif race_point == "phase2_vanish_before_phase1_then_reappear_before_replace":
        new_b = game_dir / "mods" / "b" / "nested" / "0210_beta.pak"
        assert new_b.is_symlink()

        def vanish_during_phase1(src: Path, dest: Path, strat: str) -> str:
            res = orig_deploy(src, dest, strat)
            if src.name == "alpha.pak" and os.path.lexists(new_b):
                new_b.unlink()
            return res

        def reappear_during_phase2(src: Path | str, dst: Path | str) -> None:
            orig_replace(src, dst)
            if Path(dst).name == "0200_alpha.pak" and not os.path.lexists(new_b):
                new_b.write_text("CONCURRENT_RECREATED_FILE", encoding="utf-8")

        monkeypatch.setattr(svc.relink_service, "_deploy_single_file", vanish_during_phase1)
        monkeypatch.setattr(os, "replace", reappear_during_phase2)
        preserved_target = new_b
        expected_exc = FileExistsError

    elif race_point == "phase2_post_backup_external_edit_before_replace":
        new_b = game_dir / "mods" / "b" / "nested" / "0210_beta.pak"
        assert new_b.is_symlink()

        def tamper_post_backup(src: Path | str, dst: Path | str) -> None:
            orig_replace(src, dst)
            if Path(dst).name == "0200_alpha.pak":
                new_b.unlink()
                new_b.write_text("POST_BACKUP_TAMPER", encoding="utf-8")

        monkeypatch.setattr(os, "replace", tamper_post_backup)
        preserved_target = new_b
        expected_exc = FileExistsError

    elif race_point == "phase2_external_replacement_of_old_before_unlink":

        def replace_old_before_unlink(src: Path | str, dst: Path | str) -> None:
            orig_replace(src, dst)
            if Path(dst).name == "0210_beta.pak":
                old_b.unlink()
                old_b.write_text("USER_PLACED_AT_OLD", encoding="utf-8")

        monkeypatch.setattr(os, "replace", replace_old_before_unlink)
        preserved_target = old_b
        expected_exc = FileExistsError

    elif race_point == "phase2_parent_symlink_swap_before_unlink":
        evil_unlink_dir = outside_dir / "evil_unlink_target"
        evil_unlink_dir.mkdir(parents=True)
        outside_protected = evil_unlink_dir / "0110_beta.pak"
        outside_protected.write_text("PROTECTED_OUTSIDE", encoding="utf-8")
        outside_protected_new = evil_unlink_dir / "0210_beta.pak"
        outside_protected_new.write_text("PROTECTED_OUTSIDE_NEW", encoding="utf-8")

        def inject_unlink_parent_swap(src: Path | str, dst: Path | str) -> None:
            orig_replace(src, dst)
            if Path(dst).name == "0210_beta.pak":
                b_dir = game_dir / "mods" / "b" / "nested"
                b_dir.rename(outside_dir / "moved_b_nested")
                b_dir.symlink_to(evil_unlink_dir)

        monkeypatch.setattr(os, "replace", inject_unlink_parent_swap)
        preserved_target = outside_protected
        preserved_extra = outside_protected_new
        expected_recovery_ledger = True
        expected_exc = ValueError

    else:  # phase3_manifest_symlink_before_save
        outside_json = outside_dir / "hijacked_manifest.json"
        outside_json.write_text("OUTSIDE_MANIFEST", encoding="utf-8")

        def inject_manifest_symlink(self_manifest: DeploymentManifest, path: Path) -> None:
            orig_save(self_manifest, path)
            if Path(path).parent == mod_a:
                target_manifest = mod_b / ".dmm_manifest.json"
                target_manifest.unlink(missing_ok=True)
                target_manifest.symlink_to(outside_json)

        monkeypatch.setattr(DeploymentManifest, "save", inject_manifest_symlink)
        preserved_target = outside_json
        expected_recovery_ledger = True
        expected_exc = ValueError

    try:
        with pytest.raises(expected_exc):
            svc.relink_all_orders("test_game")

        if race_point == "phase1_existing_ancestor_symlink_before_mkdir":
            assert not (outside_dir / "b_dir" / "nested").exists()
        if preserved_target is not None:
            assert preserved_target.exists()
        if preserved_extra is not None:
            assert preserved_extra.exists()
            assert preserved_extra.read_text(encoding="utf-8") == "PROTECTED_OUTSIDE_NEW"
        if expected_recovery_ledger:
            ledgers = list(staging_root.rglob(".dmm_relink_recovery_*.json"))
            assert ledgers
        if race_point == "phase2_external_replacement_of_old_before_unlink":
            assert old_b.read_text(encoding="utf-8") == "USER_PLACED_AT_OLD"
        # Alpha must always remain rolled back to prior 0100_alpha.pak
        assert old_a.is_symlink()
        assert old_a.resolve() == (mod_a / "mods" / "a" / "alpha.pak").resolve()
        assert not (game_dir / "mods" / "a" / "0200_alpha.pak").exists()
        ma_after = DeploymentManifest.load(mod_a / ".dmm_manifest.json")
        assert ma_after is not None
        assert ma_after.deployed_files[0].rel_path == "mods/a/0100_alpha.pak"
    finally:
        db.close()


def test_relink_mods_orderable_files_and_concurrent_missing_chain_safety(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify relink_mods, relink_orderable_files unsafe in-memory manifests, and concurrent
    ancestor creation detection under _verify_contained_parent_chain.
    """
    staging_root = tmp_path / "staging" / "test_game"
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _g: staging_root)
    game_dir = tmp_path / "game_dir"
    game_dir.mkdir(parents=True)
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir(parents=True)
    (outside_dir / "b").mkdir()

    db = DatabaseManager(tmp_path / "test_direct_relink_callers.sqlite")
    uid_a = _mod_identity(db, "test_game", "831")
    uid_b = _mod_identity(db, "test_game", "832")
    db.profiles.ensure_default_profile("test_game")

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        deployment_rules=[DeploymentRule(pattern="**", strategy="symlink")],
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            rule="last_wins",
            target_patterns=["mods/**/*.pak"],
            prefix_format="{index:04d}_",
            step_size=10,
        ),
    )
    plugin_registry.register(plugin)

    mod_a = staging_root / f"ModA_{uid_a}"
    mod_b = staging_root / f"ModB_{uid_b}"
    (mod_a / "mods").mkdir(parents=True)
    (mod_a / "mods" / "shared.pak").write_text("ALPHA_SHARED", encoding="utf-8")
    (mod_a / ".dmm_staged").write_text("a.zip", encoding="utf-8")

    (mod_b / "mods").mkdir(parents=True)
    (mod_b / "mods" / "shared.pak").write_text("BETA_SHARED", encoding="utf-8")
    (mod_b / "bin").mkdir(parents=True)
    (mod_b / "bin" / "ext.dll").write_text("EXT_DLL", encoding="utf-8")
    (mod_b / ".dmm_staged").write_text("b.zip", encoding="utf-8")

    db.save_local_file("test_game", uid_a, "a.zip", status=ModStatus.ENABLED)
    db.save_local_file("test_game", uid_b, "b.zip", status=ModStatus.ENABLED)
    db.profiles.update_single_profile_state(
        "test_game", "default", uid_a, "a.zip", ModStatus.ENABLED
    )
    db.profiles.update_single_profile_state(
        "test_game", "default", uid_b, "b.zip", ModStatus.ENABLED
    )

    stage_mod(mod_a, game_dir, plugin=plugin, order_index=100, tier="HEAD")
    stage_mod(mod_b, game_dir, plugin=plugin, order_index=110, tier="HEAD")
    db.deploy_order.set_batch_mod_orders(
        "test_game",
        "default",
        [
            (uid_a, DeployOrderTier.HEAD, 1, 100),
            (uid_b, DeployOrderTier.HEAD, 2, 110),
        ],
    )

    svc = DeployOrderService(db)
    try:
        # 1. relink_mods swap updates destinations accurately across both mods
        db.deploy_order.set_batch_mod_orders(
            "test_game",
            "default",
            [
                (uid_a, DeployOrderTier.HEAD, 2, 110),
                (uid_b, DeployOrderTier.HEAD, 1, 100),
            ],
        )
        swapped = svc.relink_mods("test_game", [uid_a, uid_b])
        assert (game_dir / "mods" / "0110_shared.pak").resolve() == (
            mod_a / "mods" / "shared.pak"
        ).resolve()
        assert (game_dir / "mods" / "0100_shared.pak").resolve() == (
            mod_b / "mods" / "shared.pak"
        ).resolve()
        assert game_dir / "mods" / "0110_shared.pak" in swapped[uid_a]

        # 2. relink_orderable_files rejects an unsafe non-orderable in-memory manifest record
        unsafe_manifest = DeploymentManifest.load(mod_b / ".dmm_manifest.json")
        assert unsafe_manifest is not None
        dll_rec = next(r for r in unsafe_manifest.deployed_files if r.rel_path.endswith(".dll"))
        dll_rec.rel_path = "../outside/evil.dll"
        with pytest.raises(ValueError):
            svc.relink_service.relink_orderable_files(
                mod_b, game_dir, plugin, "0120_", manifest=unsafe_manifest
            )
        assert (game_dir / "mods" / "0100_shared.pak").is_symlink()

        # 3. recover_interrupted_relinks enforces target_root parent containment during replay
        import json

        evil_replay = outside_dir / "evil_replay_target"
        evil_replay.mkdir(exist_ok=True)
        outside_replay_file = evil_replay / "0120_shared.pak"
        outside_replay_file.write_text("KEEP_OUTSIDE_REPLAY", encoding="utf-8")
        replay_parent = game_dir / "replay_mods"
        replay_parent.symlink_to(evil_replay)
        replay_txn = mod_a / ".dmm_relink_txn_replaytest.json"
        replay_txn.write_text(
            json.dumps(
                {
                    "version": 1,
                    "op_id": "replaytest",
                    "staging_dirs": [str(mod_a)],
                    "target_roots": [{"root": str(game_dir), "resolved": str(game_dir.resolve())}],
                    "new_only_targets": [str(replay_parent / "0120_shared.pak")],
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(RuntimeError, match="must not be a symlink"):
            svc.recover_interrupted_relinks([mod_a])
        assert outside_replay_file.read_text(encoding="utf-8") == "KEEP_OUTSIDE_REPLAY"
        assert (mod_a / ".dmm_relink_recovery_replaytest.json").exists()
        replay_parent.unlink()

        # 4. _verify_contained_parent_chain rejects descendant appearing after missing ancestor
        import os

        orig_lstat = os.lstat
        target_parent = game_dir / "a" / "b"
        target_a = game_dir / "a"

        def inject_concurrent_symlink_descendant(path: object, *args: object, **kwargs: object):
            if Path(os.fspath(path)) == target_a:
                target_a.symlink_to(outside_dir)
                raise FileNotFoundError(str(path))
            return orig_lstat(path, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(os, "lstat", inject_concurrent_symlink_descendant)
        with pytest.raises(ValueError, match="changed concurrently"):
            relink_transaction.verify_contained_parent_chain(
                target_parent,
                game_dir,
                game_dir.resolve(),
                allow_missing=True,
                created_dirs=None,
            )
    finally:
        db.close()


def _relocate_via_symlink(anchor: Path, moved: Path) -> None:
    anchor.rename(moved)
    anchor.symlink_to(moved, target_is_directory=True)


@pytest.mark.parametrize("cache_enabled", [True, False])
def test_relink_rejects_target_root_ancestor_relocation_between_same_parent_placements(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cache_enabled: bool,
) -> None:
    """Verify ancestor relocation above target root is rejected between same-parent placements."""
    import json
    import os

    from dunamodmanager.core.plugins.models import DeploymentRecord

    container = tmp_path / "container"
    root = container / "game"
    dest_parent = root / "archive" / "pc" / "mod"
    dest_parent.mkdir(parents=True)
    moved = tmp_path / "outside_moved"

    # Also verify direct live parent cache rejects ancestor relocation above root_dir
    live_cache: dict[tuple[Path, str], tuple[tuple[int, ...], Path]] = {}
    probe_container = tmp_path / "probe_container"
    probe_root = probe_container / "game"
    probe_parent = probe_root / "mods"
    probe_parent.mkdir(parents=True)
    probe_resolved = probe_root.resolve()
    relink_transaction.verify_contained_parent_chain(
        probe_parent, probe_root, probe_resolved, verified_live_cache=live_cache
    )
    probe_moved = tmp_path / "probe_moved"
    _relocate_via_symlink(probe_container, probe_moved)
    assert not probe_parent.resolve().is_relative_to(probe_resolved)
    with pytest.raises(ValueError):
        relink_transaction.verify_contained_parent_chain(
            probe_parent, probe_root, probe_resolved, verified_live_cache=live_cache
        )

    staging = tmp_path / "staging"
    source_parent = staging / "archive" / "pc" / "mod"
    source_parent.mkdir(parents=True)
    records: list[DeploymentRecord] = []
    for name in ("a.archive", "b.archive"):
        src = source_parent / name
        src.write_text(name, encoding="utf-8")
        (dest_parent / f"0100_{name}").symlink_to(src)
        records.append(
            DeploymentRecord(
                rel_path=f"archive/pc/mod/0100_{name}",
                source_rel_path=f"archive/pc/mod/{name}",
                strategy="symlink",
            )
        )
    manifest = DeploymentManifest(
        mod_uid="00000000-0000-4000-8000-000000000001",
        file_name="test.zip",
        deployed_files=records,
    )
    manifest_path = staging / ".dmm_manifest.json"
    manifest.save(manifest_path)

    plugin = _create_prefix_test_plugin(root)
    db = DatabaseManager(tmp_path / "test_target_relocation.sqlite")
    service = DeployOrderService(db)

    if not cache_enabled:
        orig_verify = relink_transaction.verify_contained_parent_chain

        def _uncached(*args: object, **kwargs: object) -> Path:
            kwargs.pop("verified_live_cache", None)
            return orig_verify(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(relink_transaction, "verify_contained_parent_chain", _uncached)

    orig_replace = os.replace

    def _relocate_after_first_placement(source: Path | str, destination: Path | str) -> None:
        orig_replace(source, destination)
        if Path(destination) == dest_parent / "0200_a.archive":
            _relocate_via_symlink(container, moved)

    monkeypatch.setattr(os, "replace", _relocate_after_first_placement)
    try:
        with pytest.raises(ValueError):
            service.relink_service.relink_orderable_files(
                staging, root, plugin, "0200_", manifest=manifest
            )

        moved_parent = moved / "game" / "archive" / "pc" / "mod"
        # Second placement must not cross into relocated root; prior entry and backups stay safe
        assert not (moved_parent / "0200_b.archive").exists()
        assert (moved_parent / "0100_b.archive").is_symlink()
        # Rollback must not mutate or unlink inside relocated root and must retain recovery journal
        assert (moved_parent / "0200_a.archive").is_symlink()
        assert list(moved_parent.glob("*.dmm_bak"))
        ledgers = list(staging.glob(".dmm_relink_recovery_*.json"))
        assert len(ledgers) == 1
        ledger_data = json.loads(ledgers[0].read_text(encoding="utf-8"))
        assert ledger_data["retained_backups"]
        saved_manifest = DeploymentManifest.load(manifest_path)
        assert saved_manifest is not None
        assert [r.rel_path for r in saved_manifest.deployed_files] == [
            "archive/pc/mod/0100_a.archive",
            "archive/pc/mod/0100_b.archive",
        ]
    finally:
        db.close()


def test_relink_rejects_target_ancestor_relocation_before_unlink_and_during_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify target-root ancestor relocation is rejected before unlink and mid-rollback."""
    import os

    from dunamodmanager.core.plugins.models import DeploymentRecord

    # 1. Relocation between Phase 2a placement and Phase 2b unlink in same parent
    container_unlink = tmp_path / "container_unlink"
    root_unlink = container_unlink / "game"
    parent_unlink = root_unlink / "archive" / "pc" / "mod"
    parent_unlink.mkdir(parents=True)
    moved_unlink = tmp_path / "moved_unlink"

    staging_unlink = tmp_path / "staging_unlink"
    src_dir_unlink = staging_unlink / "archive" / "pc" / "mod"
    src_dir_unlink.mkdir(parents=True)
    src_a = src_dir_unlink / "a.archive"
    src_a.write_text("A_DATA", encoding="utf-8")
    (parent_unlink / "0100_a.archive").symlink_to(src_a)
    manifest_unlink = DeploymentManifest(
        mod_uid="00000000-0000-4000-8000-000000000002",
        file_name="u.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="archive/pc/mod/0100_a.archive",
                source_rel_path="archive/pc/mod/a.archive",
                strategy="symlink",
            )
        ],
    )
    manifest_unlink.save(staging_unlink / ".dmm_manifest.json")

    db = DatabaseManager(tmp_path / "test_unlink_and_rollback_reloc.sqlite")
    svc = DeployOrderService(db)
    try:
        orig_replace = os.replace

        def _relocate_before_unlink(source: Path | str, destination: Path | str) -> None:
            orig_replace(source, destination)
            if Path(destination) == parent_unlink / "0200_a.archive":
                _relocate_via_symlink(container_unlink, moved_unlink)

        with monkeypatch.context() as mp:
            mp.setattr(os, "replace", _relocate_before_unlink)
            with pytest.raises(ValueError):
                svc.relink_service.relink_orderable_files(
                    staging_unlink,
                    root_unlink,
                    _create_prefix_test_plugin(root_unlink),
                    "0200_",
                    manifest=manifest_unlink,
                )

        moved_unlink_parent = moved_unlink / "game" / "archive" / "pc" / "mod"
        assert (moved_unlink_parent / "0100_a.archive").is_symlink()
        assert list(moved_unlink_parent.glob("*.dmm_bak"))
        assert list(staging_unlink.glob(".dmm_relink_recovery_*.json"))

        # 2. Relocation mid-rollback after first item restoration warms rollback cache
        container_rb = tmp_path / "container_rb"
        root_rb = container_rb / "game"
        parent_rb = root_rb / "archive" / "pc" / "mod"
        parent_rb.mkdir(parents=True)
        moved_rb = tmp_path / "moved_rb"

        staging_rb = tmp_path / "staging_rb"
        src_dir_rb = staging_rb / "archive" / "pc" / "mod"
        src_dir_rb.mkdir(parents=True)
        rb_records: list[DeploymentRecord] = []
        for name in ("a.archive", "b.archive"):
            src_f = src_dir_rb / name
            src_f.write_text(name, encoding="utf-8")
            (parent_rb / f"0100_{name}").symlink_to(src_f)
            rb_records.append(
                DeploymentRecord(
                    rel_path=f"archive/pc/mod/0100_{name}",
                    source_rel_path=f"archive/pc/mod/{name}",
                    strategy="symlink",
                )
            )
        manifest_rb = DeploymentManifest(
            mod_uid="00000000-0000-4000-8000-000000000003",
            file_name="rb.zip",
            deployed_files=rb_records,
        )
        manifest_rb.save(staging_rb / ".dmm_manifest.json")

        def _fail_manifest_save(self_manifest: DeploymentManifest, path: Path) -> None:
            raise RuntimeError("injected Phase 3 manifest save failure")

        orig_restore = relink_transaction.restore_backup_entry
        restored_target_entries: list[Path] = []

        def _relocate_after_first_restore(backup_path: Path, target_path: Path) -> None:
            orig_restore(backup_path, target_path)
            if target_path.parent == parent_rb:
                restored_target_entries.append(target_path)
                if len(restored_target_entries) == 1:
                    _relocate_via_symlink(container_rb, moved_rb)

        with monkeypatch.context() as mp:
            mp.setattr(DeploymentManifest, "save", _fail_manifest_save)
            mp.setattr(
                relink_transaction,
                "restore_backup_entry",
                _relocate_after_first_restore,
            )
            with pytest.raises(RuntimeError, match="injected Phase 3 manifest save failure"):
                svc.relink_service.relink_orderable_files(
                    staging_rb,
                    root_rb,
                    _create_prefix_test_plugin(root_rb),
                    "0200_",
                    manifest=manifest_rb,
                )

        assert restored_target_entries == [parent_rb / "0100_a.archive"]
        moved_rb_parent = moved_rb / "game" / "archive" / "pc" / "mod"
        assert (moved_rb_parent / "0100_a.archive").is_symlink()
        assert not (moved_rb_parent / "0100_b.archive").exists()
        assert list(moved_rb_parent.glob("*.dmm_bak"))
        assert list(staging_rb.glob(".dmm_relink_recovery_*.json"))
    finally:
        db.close()


def test_relink_rejects_staging_ancestor_relocation_across_phase1_phase3_and_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify staging-root ancestor relocation is rejected in Phase 1, Phase 3, and rollback."""
    import os

    from dunamodmanager.core.plugins.models import DeploymentRecord

    db = DatabaseManager(tmp_path / "test_staging_reloc.sqlite")
    svc = DeployOrderService(db)
    try:
        # 1. Phase 1 same-parent source verification rejects staging ancestor relocation
        s_container_1 = tmp_path / "staging_container_1"
        staging_1 = s_container_1 / "mod_a"
        src_dir_1 = staging_1 / "archive" / "pc" / "mod"
        src_dir_1.mkdir(parents=True)
        moved_s_1 = tmp_path / "moved_staging_1"
        game_1 = tmp_path / "game_1"
        (game_1 / "archive" / "pc" / "mod").mkdir(parents=True)

        recs_1: list[DeploymentRecord] = []
        for name in ("a.archive", "b.archive"):
            src_f = src_dir_1 / name
            src_f.write_text(name, encoding="utf-8")
            (game_1 / "archive" / "pc" / "mod" / f"0100_{name}").symlink_to(src_f)
            recs_1.append(
                DeploymentRecord(
                    rel_path=f"archive/pc/mod/0100_{name}",
                    source_rel_path=f"archive/pc/mod/{name}",
                    strategy="symlink",
                )
            )
        manifest_1 = DeploymentManifest(
            mod_uid="00000000-0000-4000-8000-000000000004",
            file_name="s1.zip",
            deployed_files=recs_1,
        )
        manifest_1.save(staging_1 / ".dmm_manifest.json")

        orig_deploy = svc.relink_service._deploy_single_file
        deployed_names: list[str] = []

        def _relocate_after_first_src(src_file: Path, dest_file: Path, strategy: str) -> str:
            res = orig_deploy(src_file, dest_file, strategy)
            deployed_names.append(src_file.name)
            if src_file.name == "a.archive":
                _relocate_via_symlink(s_container_1, moved_s_1)
            return res

        with monkeypatch.context() as mp:
            mp.setattr(svc.relink_service, "_deploy_single_file", _relocate_after_first_src)
            with pytest.raises(ValueError):
                svc.relink_service.relink_orderable_files(
                    staging_1,
                    game_1,
                    _create_prefix_test_plugin(game_1),
                    "0200_",
                    manifest=manifest_1,
                )

        assert deployed_names == ["a.archive"]
        assert not list((game_1 / "archive" / "pc" / "mod").glob("*0200_b.archive*"))
        assert (game_1 / "archive" / "pc" / "mod" / "0100_a.archive").is_symlink()
        assert (game_1 / "archive" / "pc" / "mod" / "0100_b.archive").is_symlink()

        # 2. Phase 3 / rollback refuses to restore/unlink manifest through relocated staging dir
        s_container_2 = tmp_path / "staging_container_2"
        staging_2 = s_container_2 / "mod_b"
        src_dir_2 = staging_2 / "archive" / "pc" / "mod"
        src_dir_2.mkdir(parents=True)
        moved_s_2 = tmp_path / "moved_staging_2"
        evil_s_2 = tmp_path / "evil_staging_2"
        (evil_s_2 / "mod_b").mkdir(parents=True)
        evil_manifest = evil_s_2 / "mod_b" / ".dmm_manifest.json"
        evil_manifest.write_text('{"decoy": true}', encoding="utf-8")

        game_2 = tmp_path / "game_2"
        (game_2 / "archive" / "pc" / "mod").mkdir(parents=True)
        src_2 = src_dir_2 / "a.archive"
        src_2.write_text("S2", encoding="utf-8")
        (game_2 / "archive" / "pc" / "mod" / "0100_a.archive").symlink_to(src_2)
        manifest_2 = DeploymentManifest(
            mod_uid="00000000-0000-4000-8000-000000000005",
            file_name="s2.zip",
            deployed_files=[
                DeploymentRecord(
                    rel_path="archive/pc/mod/0100_a.archive",
                    source_rel_path="archive/pc/mod/a.archive",
                    strategy="symlink",
                )
            ],
        )
        manifest_2.save(staging_2 / ".dmm_manifest.json")

        orig_replace = os.replace

        def _relocate_staging_before_phase3(source: Path | str, destination: Path | str) -> None:
            orig_replace(source, destination)
            if Path(destination) == game_2 / "archive" / "pc" / "mod" / "0200_a.archive":
                s_container_2.rename(moved_s_2)
                s_container_2.symlink_to(evil_s_2, target_is_directory=True)

        with monkeypatch.context() as mp:
            mp.setattr(os, "replace", _relocate_staging_before_phase3)
            with pytest.raises(ValueError):
                svc.relink_service.relink_orderable_files(
                    staging_2,
                    game_2,
                    _create_prefix_test_plugin(game_2),
                    "0200_",
                    manifest=manifest_2,
                )

        # Target files rolled back safely; evil_s_2 untouched; moved_s_2 retains txn + backup
        assert (game_2 / "archive" / "pc" / "mod" / "0100_a.archive").is_symlink()
        assert not (game_2 / "archive" / "pc" / "mod" / "0200_a.archive").exists()
        assert evil_manifest.read_text(encoding="utf-8") == '{"decoy": true}'
        assert not list((evil_s_2 / "mod_b").glob(".dmm_relink_*"))
        assert list((moved_s_2 / "mod_b").glob(".dmm_relink_txn_*.json"))
        assert list((moved_s_2 / "mod_b").glob(".dmm_relink_*_manifest.dmm_bak"))
    finally:
        db.close()


def test_replay_rejects_target_and_staging_ancestor_relocation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify journal replay rejects target and staging ancestor relocations before mutation."""
    import json

    db = DatabaseManager(tmp_path / "test_replay_reloc.sqlite")
    svc = DeployOrderService(db)
    try:
        # 1. Target-root ancestor relocation mid-replay after cache warm on same parent
        t_container = tmp_path / "replay_target_container"
        t_root = t_container / "game"
        t_parent = t_root / "archive" / "pc" / "mod"
        t_parent.mkdir(parents=True)
        t_moved = tmp_path / "replay_target_moved"

        s_dir_1 = tmp_path / "replay_staging_1"
        s_dir_1.mkdir(parents=True)

        bak_a = t_parent / "0100_a.archive.dmm_bak"
        bak_b = t_parent / "0100_b.archive.dmm_bak"
        orig_a = t_parent / "0100_a.archive"
        orig_b = t_parent / "0100_b.archive"
        bak_a.write_text("BAK_A", encoding="utf-8")
        bak_b.write_text("BAK_B", encoding="utf-8")
        orig_a.write_text("NEW_A", encoding="utf-8")
        orig_b.write_text("NEW_B", encoding="utf-8")

        txn_1 = s_dir_1 / ".dmm_relink_txn_targetreloc.json"
        txn_1.write_text(
            json.dumps(
                {
                    "version": 1,
                    "op_id": "targetreloc",
                    "staging_dirs": [str(s_dir_1)],
                    "target_roots": [{"root": str(t_root), "resolved": str(t_root.resolve())}],
                    "entry_backups": [
                        {"target_path": str(orig_a), "backup_path": str(bak_a)},
                        {"target_path": str(orig_b), "backup_path": str(bak_b)},
                    ],
                }
            ),
            encoding="utf-8",
        )

        orig_restore = relink_transaction.restore_backup_entry

        def _relocate_target_on_first_replay_restore(backup_path: Path, target_path: Path) -> None:
            orig_restore(backup_path, target_path)
            if target_path == orig_a:
                _relocate_via_symlink(t_container, t_moved)

        with monkeypatch.context() as mp:
            mp.setattr(
                relink_transaction,
                "restore_backup_entry",
                _relocate_target_on_first_replay_restore,
            )
            with pytest.raises(RuntimeError, match="escapes target root"):
                svc.recover_interrupted_relinks([s_dir_1])

        moved_t_parent = t_moved / "game" / "archive" / "pc" / "mod"
        assert (moved_t_parent / "0100_a.archive").read_text(encoding="utf-8") == "BAK_A"
        assert (moved_t_parent / "0100_b.archive").read_text(encoding="utf-8") == "NEW_B"
        assert (moved_t_parent / "0100_b.archive.dmm_bak").exists()
        recovery_1 = s_dir_1 / ".dmm_relink_recovery_targetreloc.json"
        assert recovery_1.exists()
        rec_payload_1 = json.loads(recovery_1.read_text(encoding="utf-8"))
        assert len(rec_payload_1["retained_backups"]) == 1

        # 2. Staging-root ancestor relocation before replay of manifest backup
        s_container = tmp_path / "replay_staging_container"
        s_mod = s_container / "mod_a"
        s_mod.mkdir(parents=True)
        s_resolved = s_mod.resolve()
        s_moved = tmp_path / "replay_staging_moved"
        s_evil = tmp_path / "replay_staging_evil"
        (s_evil / "mod_a").mkdir(parents=True)
        (s_evil / "mod_a" / ".dmm_manifest.json").write_text('{"keep": true}', encoding="utf-8")
        (s_evil / "mod_a" / ".dmm_relink_sreloc_manifest.dmm_bak").write_text(
            '{"evil_bak": true}', encoding="utf-8"
        )

        txn_2 = s_mod / ".dmm_relink_txn_stagingreloc.json"
        txn_2.write_text(
            json.dumps(
                {
                    "version": 1,
                    "op_id": "stagingreloc",
                    "staging_dirs": [str(s_mod)],
                    "manifest_backups": [
                        {
                            "staging_dir": str(s_mod),
                            "staging_dir_resolved": str(s_resolved),
                            "manifest_path": str(s_mod / ".dmm_manifest.json"),
                            "backup_path": str(s_mod / ".dmm_relink_sreloc_manifest.dmm_bak"),
                            "prior_existed": True,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        s_container.rename(s_moved)
        s_container.symlink_to(s_evil, target_is_directory=True)

        with pytest.raises(RuntimeError, match="verify manifest"):
            svc.recover_interrupted_relinks([s_moved / "mod_a"])

        assert (s_evil / "mod_a" / ".dmm_manifest.json").read_text(
            encoding="utf-8"
        ) == '{"keep": true}'
        assert (s_evil / "mod_a" / ".dmm_relink_sreloc_manifest.dmm_bak").exists()
        recovery_2 = s_moved / "mod_a" / ".dmm_relink_recovery_stagingreloc.json"
        assert recovery_2.exists()
        rec_payload_2 = json.loads(recovery_2.read_text(encoding="utf-8"))
        assert len(rec_payload_2["retained_backups"]) == 1
    finally:
        db.close()


@pytest.mark.parametrize("err_no", [errno.ENOSPC, errno.EACCES])
@pytest.mark.parametrize("preexisting_ancestor", [False, True])
def test_relink_partial_parent_creation_failure_rolls_back_only_created_dirs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    err_no: int,
    preexisting_ancestor: bool,
) -> None:
    """Verify partial mkdir failures roll back created ancestors without losing prior dirs."""
    from dunamodmanager.core.plugins.models import DeploymentRecord

    root = tmp_path / "game"
    root.mkdir()
    preexisting_marker: Path | None = None
    if preexisting_ancestor:
        (root / "archive").mkdir()
        preexisting_marker = root / "archive" / "keep.txt"
        preexisting_marker.write_text("PREEXISTING", encoding="utf-8")

    staging = tmp_path / "staging"
    source = staging / "archive" / "pc" / "mod" / "a.archive"
    source.parent.mkdir(parents=True)
    source.write_text("source", encoding="utf-8")
    manifest = DeploymentManifest(
        mod_uid="00000000-0000-4000-8000-000000000006",
        file_name="test.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="archive/pc/mod/0100_a.archive",
                source_rel_path="archive/pc/mod/a.archive",
                strategy="symlink",
            )
        ],
    )
    manifest.save(staging / ".dmm_manifest.json")

    plugin = _create_prefix_test_plugin(root)
    db = DatabaseManager(tmp_path / "test_partial_mkdir.sqlite")
    service = DeployOrderService(db)

    fail_target = (
        root / "archive" / "pc" / "mod" if preexisting_ancestor else root / "archive" / "pc"
    )
    orig_mkdir = Path.mkdir

    def _fail_later_mkdir(path: Path, *args: object, **kwargs: object) -> None:
        if path == fail_target:
            raise OSError(err_no, "injected mkdir failure")
        orig_mkdir(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "mkdir", _fail_later_mkdir)
    try:
        with pytest.raises(OSError) as exc_info:
            service.relink_service.relink_orderable_files(
                staging, root, plugin, "0200_", manifest=manifest
            )
        assert exc_info.value.errno == err_no

        if preexisting_ancestor:
            assert (root / "archive").is_dir()
            assert preexisting_marker is not None
            assert preexisting_marker.read_text(encoding="utf-8") == "PREEXISTING"
            assert not (root / "archive" / "pc").exists()
        else:
            assert not (root / "archive").exists()
            assert root.is_dir()
    finally:
        db.close()


def test_copy_strategy_same_directory_relink_avoids_recopy_and_preserves_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verified same-directory copy prefix relinks link in place without recopying payloads,
    falling back on source edits or EPERM, rejecting unmanaged edits, and supporting crash replay.
    """
    import errno
    import os
    import shutil

    from dunamodmanager.core.plugins.strategies import compute_file_sha256

    game_dir = tmp_path / "game"
    game_dir.mkdir()
    staging = tmp_path / "staging" / "CopyMod_00000000-0000-4000-8000-000000000099"
    src_file = staging / "archive" / "pc" / "mod" / "payload.archive"
    src_file.parent.mkdir(parents=True)
    src_file.write_bytes(b"COPY_PAYLOAD_ORIGINAL_BYTES_12345")
    (staging / ".dmm_staged").write_text("copy_mod.zip", encoding="utf-8")

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        deployment_rules=[DeploymentRule(pattern="**", strategy="copy")],
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            rule="last_wins",
            target_patterns=["archive/pc/mod/*.archive"],
            prefix_format="{index:04d}_",
            step_size=10,
        ),
    )

    stage_mod(staging, game_dir, plugin=plugin, order_index=100, tier=DeployOrderTier.HEAD)
    out_dir = game_dir / "archive" / "pc" / "mod"
    p_0100 = out_dir / "0100_payload.archive"
    p_0200 = out_dir / "0200_payload.archive"
    p_0300 = out_dir / "0300_payload.archive"
    p_0400 = out_dir / "0400_payload.archive"
    assert p_0100.is_file() and not os.path.samefile(p_0100, src_file)
    orig_copy_ino = p_0100.stat().st_ino

    db = DatabaseManager(tmp_path / "copy_relink.sqlite")
    service = DeployOrderService(db)
    try:
        # 1. Unchanged copy relinks via same-directory atomic link without copying bytes.
        with monkeypatch.context() as mp:
            for copy_method in ("copy2", "copyfileobj"):
                mp.setattr(
                    shutil,
                    copy_method,
                    lambda *a, **kw: (_ for _ in ()).throw(
                        AssertionError("unexpected payload copy")
                    ),
                )
            service.relink_service.relink_orderable_files(
                staging, game_dir, plugin, new_prefix="0200_"
            )

        assert not p_0100.exists()
        assert p_0200.read_bytes() == b"COPY_PAYLOAD_ORIGINAL_BYTES_12345"
        assert p_0200.stat().st_ino == orig_copy_ino
        assert p_0200.stat().st_nlink == 1
        assert not os.path.samefile(p_0200, src_file)
        loaded = DeploymentManifest.load(staging / ".dmm_manifest.json")
        assert loaded is not None
        assert loaded.deployed_files[0].strategy == "copy"
        assert loaded.deployed_files[0].rel_path == "archive/pc/mod/0200_payload.archive"
        assert loaded.deployed_files[0].sha256 == compute_file_sha256(p_0200)

        # 2. When staged source content changes, relink falls back to copying fresh bytes
        src_file.write_bytes(b"COPY_PAYLOAD_UPDATED_STAGING_DATA")
        service.relink_service.relink_orderable_files(staging, game_dir, plugin, new_prefix="0300_")
        assert not p_0200.exists()
        assert p_0300.read_bytes() == b"COPY_PAYLOAD_UPDATED_STAGING_DATA"
        assert not os.path.samefile(p_0300, src_file)
        loaded = DeploymentManifest.load(staging / ".dmm_manifest.json")
        assert loaded is not None
        assert loaded.deployed_files[0].sha256 == compute_file_sha256(src_file)

        # 3. When same-directory hardlinks are unsupported (EPERM), falls back cleanly to copy
        orig_link = os.link
        eperm_hits = 0
        old_0300_ino = p_0300.stat().st_ino

        def deny_prep_link(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
            nonlocal eperm_hits
            if str(dst).endswith(".dmm_new"):
                eperm_hits += 1
                raise OSError(errno.EPERM, "hardlinks unsupported")
            orig_link(src, dst)

        with monkeypatch.context() as mp:
            mp.setattr(os, "link", deny_prep_link)
            service.relink_service.relink_orderable_files(
                staging, game_dir, plugin, new_prefix="0400_"
            )
        assert eperm_hits >= 1
        assert not p_0300.exists()
        assert p_0400.read_bytes() == b"COPY_PAYLOAD_UPDATED_STAGING_DATA"
        assert p_0400.stat().st_ino != old_0300_ino
        assert not os.path.samefile(p_0400, src_file)

        # 4. Unmanaged external edit at deployed destination is still rejected without data loss
        p_0400.write_bytes(b"USER_EDITED_UNMANAGED_COPY_BYTES!")
        with pytest.raises(FileExistsError):
            service.relink_service.relink_orderable_files(
                staging, game_dir, plugin, new_prefix="0500_"
            )
        assert p_0400.read_bytes() == b"USER_EDITED_UNMANAGED_COPY_BYTES!"

        # 5. Interrupted crash-recovery replay restores pre-relink same-dir linked copy cleanly
        p_0400.write_bytes(b"COPY_PAYLOAD_UPDATED_STAGING_DATA")
        # Re-align mtime with src_file so same-dir link triggers and simulate crash after Phase 2a
        st_src = src_file.stat()
        os.utime(p_0400, ns=(st_src.st_atime_ns, st_src.st_mtime_ns))

        orig_unlink = Path.unlink

        class _SimulatedHardCrash(BaseException):
            pass

        def simulate_crash_before_unlink(self_path: Path, missing_ok: bool = False) -> None:
            if self_path == p_0400:
                raise _SimulatedHardCrash("simulated hard crash")
            orig_unlink(self_path, missing_ok=missing_ok)

        with monkeypatch.context() as mp:
            mp.setattr(Path, "unlink", simulate_crash_before_unlink)
            with pytest.raises(_SimulatedHardCrash, match="simulated hard crash"):
                service.relink_service.relink_orderable_files(
                    staging, game_dir, plugin, new_prefix="0500_"
                )

        # Journal remains on disk; replay recovers p_0400 and cleans up p_0500
        assert list(staging.glob(".dmm_relink_txn_*.json"))
        recovered = service.recover_interrupted_relinks([staging])
        assert recovered == 1
        assert p_0400.read_bytes() == b"COPY_PAYLOAD_UPDATED_STAGING_DATA"
        assert p_0400.stat().st_nlink == 1
        assert not (out_dir / "0500_payload.archive").exists()
        assert not list(staging.glob(".dmm_relink_txn_*.json"))

        # 6. Same-size utime-preserving edit to staged source with equal or later destination ctime
        # must always deploy current staged bytes (no timestamp-based bypass)
        prev_stat = src_file.stat()
        src_file.write_bytes(b"COPY_PAYLOAD_UTIME_EDITED_DATA!!!")
        os.utime(src_file, ns=(prev_stat.st_atime_ns, prev_stat.st_mtime_ns))
        os.chmod(p_0400, p_0400.stat().st_mode ^ 0o020)
        assert p_0400.stat().st_size == src_file.stat().st_size
        assert p_0400.stat().st_mtime_ns == src_file.stat().st_mtime_ns
        assert p_0400.stat().st_ctime_ns >= src_file.stat().st_ctime_ns

        old_0400_ino = p_0400.stat().st_ino
        service.relink_service.relink_orderable_files(staging, game_dir, plugin, new_prefix="0600_")
        p_0600 = out_dir / "0600_payload.archive"
        assert p_0600.read_bytes() == b"COPY_PAYLOAD_UTIME_EDITED_DATA!!!"
        assert not p_0400.exists()
        assert p_0600.stat().st_ino != old_0400_ino
        assert p_0600.stat().st_nlink == 1
        assert not os.path.samefile(p_0600, src_file)
        loaded = DeploymentManifest.load(staging / ".dmm_manifest.json")
        assert loaded is not None
        assert loaded.deployed_files[0].rel_path == "archive/pc/mod/0600_payload.archive"
        assert loaded.deployed_files[0].sha256 == compute_file_sha256(src_file)
    finally:
        db.close()


def test_copy_relink_same_size_mtime_edit_with_equal_or_later_dest_ctime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request
) -> None:
    """Copy-strategy relink deploys updated staged bytes regardless of mtime/ctime ordering,
    while still reusing same-directory hardlinks when bytes are genuinely unchanged.
    """
    import os
    import shutil

    from dunamodmanager.core.plugins.strategies import compute_file_sha256

    game_dir = tmp_path / "game"
    game_dir.mkdir()
    game_domain = "test_game"
    db = DatabaseManager(tmp_path / "copy_identity.sqlite")
    request.addfinalizer(db.close)
    uid = _mod_identity(db, game_domain, "101")
    stage_file = "copy_identity.zip"
    staging = tmp_path / "staging" / f"CopyIdentity_{uid}"
    src_file = staging / "archive" / "pc" / "mod" / "payload.archive"
    src_file.parent.mkdir(parents=True)
    src_file.write_bytes(b"original")
    (staging / ".dmm_staged").write_text(stage_file, encoding="utf-8")

    plugin = BaseGamePlugin(
        game_id=game_domain,
        domain_name=game_domain,
        display_name="Test Game",
        deployment_root=game_dir,
        deployment_rules=[DeploymentRule(pattern="**", strategy="copy")],
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            rule="last_wins",
            target_patterns=["archive/pc/mod/*.archive"],
            prefix_format="{index:04d}_",
            step_size=10,
        ),
    )
    plugin_registry.register(plugin)

    stage_mod(staging, game_dir, plugin=plugin, order_index=100, tier=DeployOrderTier.HEAD)
    out_dir = game_dir / "archive" / "pc" / "mod"
    p_0100 = out_dir / "0100_payload.archive"
    p_0200 = out_dir / "0200_payload.archive"
    p_0300 = out_dir / "0300_payload.archive"
    orig_copy_ino = p_0100.stat().st_ino

    # Edit staged source to different equal-length bytes, restore mtime, and advance destination
    # metadata so destination ctime is equal to or later than source ctime.
    before = src_file.stat()
    src_file.write_bytes(b"changed!")
    os.utime(src_file, ns=(before.st_atime_ns, before.st_mtime_ns))
    os.chmod(p_0100, p_0100.stat().st_mode ^ 0o020)

    assert src_file.stat().st_size == p_0100.stat().st_size
    assert src_file.stat().st_mtime_ns == p_0100.stat().st_mtime_ns
    assert p_0100.stat().st_ctime_ns >= src_file.stat().st_ctime_ns

    service = DeployOrderService(db)
    db.save_local_file(game_domain, uid, stage_file, status=ModStatus.ENABLED)
    db.deploy_order.set_mod_order(game_domain, "default", uid, 200, tier=DeployOrderTier.HEAD)
    assert service.relink_mod(game_domain, uid, staging_dir=staging) == [p_0200]

    assert not p_0100.exists()
    assert p_0200.read_bytes() == b"changed!"
    assert p_0200.stat().st_ino != orig_copy_ino
    assert p_0200.stat().st_nlink == 1
    assert not os.path.samefile(p_0200, src_file)
    manifest = DeploymentManifest.load(staging / ".dmm_manifest.json")
    assert manifest is not None
    assert manifest.deployed_files[0].sha256 == compute_file_sha256(src_file)

    # Now that deployed and staged bytes match, subsequent relink reuses the copy inode via
    # same-directory hardlink even if destination metadata/timestamps drift.
    updated_copy_ino = p_0200.stat().st_ino
    os.chmod(p_0200, p_0200.stat().st_mode ^ 0o020)
    os.utime(src_file, ns=(before.st_atime_ns, before.st_mtime_ns - 5_000_000_000))
    db.deploy_order.set_mod_order(game_domain, "default", uid, 300, tier=DeployOrderTier.HEAD)

    with monkeypatch.context() as mp:
        for copy_method in ("copy2", "copyfileobj"):
            mp.setattr(
                shutil,
                copy_method,
                lambda *a, **kw: (_ for _ in ()).throw(AssertionError("unexpected payload copy")),
            )
        assert service.relink_mod(game_domain, uid, staging_dir=staging) == [p_0300]

    assert not p_0200.exists()
    assert p_0300.read_bytes() == b"changed!"
    assert p_0300.stat().st_ino == updated_copy_ino
    assert p_0300.stat().st_nlink == 1
    assert not os.path.samefile(p_0300, src_file)


def test_copy_relink_multi_chunk_late_byte_edit_and_exdev_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Multi-chunk copy relink detects trailing-byte same-size/mtime edits, falls back on EXDEV,
    and replays interrupted relinks cleanly back to pre-relink deployed bytes.
    """
    import errno
    import os
    import shutil

    from dunamodmanager.core.plugins.strategies import compute_file_sha256

    game_dir = tmp_path / "game"
    game_dir.mkdir()
    staging = tmp_path / "staging" / "MultiChunk_00000000-0000-4000-8000-000000000102"
    src_file = staging / "archive" / "pc" / "mod" / "large.archive"
    src_file.parent.mkdir(parents=True)
    # Exceed 2 * 256 KiB chunk boundary so trailing byte lies in the third chunk.
    original_payload = (b"A" * (512 * 1024)) + b"TAIL_OLD"
    edited_payload = (b"A" * (512 * 1024)) + b"TAIL_NEW"
    assert len(original_payload) == len(edited_payload)
    src_file.write_bytes(original_payload)
    (staging / ".dmm_staged").write_text("multi_chunk.zip", encoding="utf-8")

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        deployment_rules=[DeploymentRule(pattern="**", strategy="copy")],
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            rule="last_wins",
            target_patterns=["archive/pc/mod/*.archive"],
            prefix_format="{index:04d}_",
            step_size=10,
        ),
    )

    stage_mod(staging, game_dir, plugin=plugin, order_index=100, tier=DeployOrderTier.HEAD)
    out_dir = game_dir / "archive" / "pc" / "mod"
    p_0100 = out_dir / "0100_large.archive"
    p_0200 = out_dir / "0200_large.archive"
    p_0300 = out_dir / "0300_large.archive"

    db = DatabaseManager(tmp_path / "multi_chunk.sqlite")
    service = DeployOrderService(db)
    try:
        # 1. Trailing-byte edit with preserved size/mtime and later destination ctime must recopy
        # and crash mid-commit must replay cleanly back to original bytes.
        before = src_file.stat()
        src_file.write_bytes(edited_payload)
        os.utime(src_file, ns=(before.st_atime_ns, before.st_mtime_ns))
        os.chmod(p_0100, p_0100.stat().st_mode ^ 0o020)
        assert p_0100.stat().st_size == src_file.stat().st_size
        assert p_0100.stat().st_mtime_ns == src_file.stat().st_mtime_ns
        assert p_0100.stat().st_ctime_ns >= src_file.stat().st_ctime_ns

        orig_unlink = Path.unlink

        class _SimulatedHardCrash(BaseException):
            pass

        def crash_on_old_unlink(self_path: Path, missing_ok: bool = False) -> None:
            if self_path == p_0100:
                raise _SimulatedHardCrash("simulated crash after changed copy placement")
            orig_unlink(self_path, missing_ok=missing_ok)

        with monkeypatch.context() as mp:
            mp.setattr(Path, "unlink", crash_on_old_unlink)
            with pytest.raises(
                _SimulatedHardCrash, match="simulated crash after changed copy placement"
            ):
                service.relink_service.relink_orderable_files(
                    staging, game_dir, plugin, new_prefix="0200_"
                )

        assert list(staging.glob(".dmm_relink_txn_*.json"))
        assert service.recover_interrupted_relinks([staging]) == 1
        assert p_0100.read_bytes() == original_payload
        assert p_0100.stat().st_nlink == 1
        assert not p_0200.exists()
        restored_manifest = DeploymentManifest.load(staging / ".dmm_manifest.json")
        assert restored_manifest is not None
        assert restored_manifest.deployed_files[0].sha256 == compute_file_sha256(p_0100)

        # 2. Normal relink now deploys edited_payload cleanly on a new independent inode
        orig_ino = p_0100.stat().st_ino
        service.relink_service.relink_orderable_files(staging, game_dir, plugin, new_prefix="0200_")
        assert not p_0100.exists()
        assert p_0200.read_bytes() == edited_payload
        assert p_0200.stat().st_ino != orig_ino
        assert not os.path.samefile(p_0200, src_file)

        # 3. EXDEV on same-directory prep link falls back cleanly to copy
        orig_link = os.link
        exdev_hits = 0
        old_0200_ino = p_0200.stat().st_ino

        def exdev_prep_link(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
            nonlocal exdev_hits
            if str(dst).endswith(".dmm_new"):
                exdev_hits += 1
                raise OSError(errno.EXDEV, "cross-device link")
            orig_link(src, dst)

        with monkeypatch.context() as mp:
            mp.setattr(os, "link", exdev_prep_link)
            service.relink_service.relink_orderable_files(
                staging, game_dir, plugin, new_prefix="0300_"
            )
        assert exdev_hits >= 1
        assert not p_0200.exists()
        assert p_0300.read_bytes() == edited_payload
        assert p_0300.stat().st_ino != old_0200_ino
        assert p_0300.stat().st_nlink == 1
        assert not os.path.samefile(p_0300, src_file)

        # 4. Unmanaged same-size/mtime edit at deployed destination is still rejected
        dst_before = p_0300.stat()
        user_payload = (b"A" * (512 * 1024)) + b"USER_EDT"
        p_0300.write_bytes(user_payload)
        os.utime(p_0300, ns=(dst_before.st_atime_ns, dst_before.st_mtime_ns))
        with pytest.raises(FileExistsError):
            service.relink_service.relink_orderable_files(
                staging, game_dir, plugin, new_prefix="0400_"
            )
        assert p_0300.read_bytes() == user_payload

        # 5. Manual hardlink between staging source and deployed copy refuses shared-inode reuse
        p_0300.unlink()
        os.link(src_file, p_0300)
        assert os.path.samefile(p_0300, src_file)
        copy_calls = 0
        orig_copy = shutil.copyfileobj

        def count_copy(*args, **kwargs):
            nonlocal copy_calls
            copy_calls += 1
            return orig_copy(*args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(shutil, "copyfileobj", count_copy)
            service.relink_service.relink_orderable_files(
                staging, game_dir, plugin, new_prefix="0400_"
            )

        p_0400 = out_dir / "0400_large.archive"
        assert copy_calls >= 1
        assert not p_0300.exists()
        assert p_0400.read_bytes() == edited_payload
        assert not os.path.samefile(p_0400, src_file)
        assert p_0400.stat().st_nlink == 1
    finally:
        db.close()


def test_legacy_copy_relink_same_path_leaves_no_temp_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fallback relink on a manifestless copy mod with a same-path non-orderable file
    completes cleanly without leaking .dmm_relink_* temp files or extra hardlink counts.
    """
    import shutil

    from dunamodmanager.core.config import config
    from dunamodmanager.core.models.enums import ModSourceType
    from dunamodmanager.core.models.mod_identity import ProviderModReference

    db = DatabaseManager(tmp_path / "test.db")
    try:
        game = "test_game"
        mod_uid = db.identities.get_or_create(
            ProviderModReference(game, ModSourceType.NEXUS, "777")
        ).mod_uid
        game_dir = tmp_path / "game"
        staging_root = tmp_path / "staging" / game
        staging = staging_root / f"LegacyCopyMod_{mod_uid}"
        (staging / "archive" / "pc" / "mod").mkdir(parents=True)
        (staging / "data").mkdir(parents=True)
        (game_dir / "archive" / "pc" / "mod").mkdir(parents=True)
        (game_dir / "data").mkdir(parents=True)

        orderable_src = staging / "archive" / "pc" / "mod" / "pack.archive"
        orderable_src.write_bytes(b"LEGACY_ORDERABLE_BYTES")
        non_orderable_src = staging / "data" / "config.ini"
        non_orderable_src.write_bytes(b"setting=1\n")
        (staging / ".dmm_staged").write_text("legacy_copy.zip", encoding="utf-8")

        orderable_dst = game_dir / "archive" / "pc" / "mod" / "pack.archive"
        non_orderable_dst = game_dir / "data" / "config.ini"
        shutil.copy2(orderable_src, orderable_dst)
        shutil.copy2(non_orderable_src, non_orderable_dst)

        plugin = BaseGamePlugin(
            game_id=game,
            domain_name=game,
            display_name="Test Game",
            deployment_root=game_dir,
            deployment_rules=[DeploymentRule(pattern="**", strategy="copy")],
            deploy_order=DeployOrderConfig(
                enabled=True,
                strategy="prefix_rename",
                rule="last_wins",
                target_patterns=["archive/pc/mod/*.archive"],
                prefix_format="{index:04d}_",
                step_size=10,
            ),
        )
        db.profiles.ensure_default_profile(game)
        db.profiles.set_active_profile(game, "default")
        db.save_local_file(game, mod_uid, "legacy_copy.zip", status=ModStatus.ENABLED)
        db.deploy_order.set_mod_order(
            game, "default", mod_uid, 200, tier=DeployOrderTier.HEAD, tier_index=1
        )
        monkeypatch.setattr(plugin_registry, "get_plugin", lambda _g: plugin)
        monkeypatch.setattr(plugin_registry, "find_plugin", lambda _g: plugin)
        monkeypatch.setattr(config, "get_game_staging_dir", lambda _g: staging_root)

        service = DeployOrderService(db)
        service.relink_mod(game, mod_uid, title="LegacyCopyMod", profile_id="default")

        new_orderable = game_dir / "archive" / "pc" / "mod" / "0200_pack.archive"
        assert new_orderable.read_bytes() == b"LEGACY_ORDERABLE_BYTES"
        assert not orderable_dst.exists()
        assert non_orderable_dst.read_bytes() == b"setting=1\n"
        assert non_orderable_dst.stat().st_nlink == 1
        assert not list((game_dir / "data").glob(".dmm_relink_*"))
        assert not list((game_dir / "archive" / "pc" / "mod").glob(".dmm_relink_*"))
    finally:
        db.close()


def test_copy_relink_script_exec_bit_and_symlink_swap_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Copy relink refreshes non-executable scripts via fresh copy and fails closed if
    the deployed file is swapped into a symlink during preparation.
    """
    import os

    from dunamodmanager.core.plugins.strategies import compute_file_sha256

    game_dir = tmp_path / "game"
    game_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_secret = outside / "secret.sh"
    outside_secret.write_bytes(b"#!/bin/sh\necho secret\n")

    staging = tmp_path / "staging" / "ScriptCopy_00000000-0000-4000-8000-000000000103"
    src_script = staging / "bin" / "run.sh"
    src_script.parent.mkdir(parents=True)
    src_script.write_bytes(b"#!/bin/sh\necho ok\n")
    (staging / ".dmm_staged").write_text("script_copy.zip", encoding="utf-8")

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        deployment_rules=[DeploymentRule(pattern="**", strategy="copy")],
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            rule="last_wins",
            target_patterns=["bin/*.sh"],
            prefix_format="{index:04d}_",
            step_size=10,
        ),
    )

    stage_mod(staging, game_dir, plugin=plugin, order_index=100, tier=DeployOrderTier.HEAD)
    out_dir = game_dir / "bin"
    p_0100 = out_dir / "0100_run.sh"
    p_0200 = out_dir / "0200_run.sh"

    # Strip user execute bit from deployed copy: relink must copy fresh and restore 0o100
    os.chmod(p_0100, 0o644)
    old_ino = p_0100.stat().st_ino

    db = DatabaseManager(tmp_path / "script_copy.sqlite")
    service = DeployOrderService(db)
    try:
        service.relink_service.relink_orderable_files(staging, game_dir, plugin, new_prefix="0200_")
        assert not p_0100.exists()
        assert p_0200.read_bytes() == b"#!/bin/sh\necho ok\n"
        assert p_0200.stat().st_mode & 0o100
        assert p_0200.stat().st_ino != old_ino
        assert not os.path.samefile(p_0200, src_script)
        manifest = DeploymentManifest.load(staging / ".dmm_manifest.json")
        assert manifest is not None
        assert manifest.deployed_files[0].sha256 == compute_file_sha256(src_script)

        # Swap deployed file into a symlink to outside right before _deploy_single_file:
        # same-dir helper must refuse to follow it, and Phase 2b must abort without deleting
        # the outside target or leaking a link to it.
        orig_deploy = service.relink_service._deploy_single_file
        swapped = False

        def swap_old_to_symlink(src: Path, dest: Path, strategy: str) -> str:
            nonlocal swapped
            if not swapped and p_0200.exists():
                swapped = True
                p_0200.unlink()
                p_0200.symlink_to(outside_secret)
            return orig_deploy(src, dest, strategy)

        with monkeypatch.context() as mp:
            mp.setattr(service.relink_service, "_deploy_single_file", swap_old_to_symlink)
            with pytest.raises(FileExistsError):
                service.relink_service.relink_orderable_files(
                    staging, game_dir, plugin, new_prefix="0300_"
                )

        assert swapped
        assert outside_secret.read_bytes() == b"#!/bin/sh\necho secret\n"
        assert not (out_dir / "0300_run.sh").exists()
        # Phase 2b refused to mutate the externally swapped symlink, so rollback preserves it
        # untouched and removes all relink temp/backup artifacts.
        assert p_0200.is_symlink()
        assert p_0200.resolve() == outside_secret.resolve()
        assert not list(out_dir.glob(".dmm_relink_*"))
    finally:
        db.close()
