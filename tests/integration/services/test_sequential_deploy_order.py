"""Integration tests for contiguous sequential file naming (G8) and co-dependent stem grouping."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.models.enums import DeployOrderTier, ModStatus
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import (
    DeploymentRule,
    DeployOrderConfig,
)
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.deploy_order_service import DeployOrderService
from dunamodmanager.core.staging import disable_mod, stage_mod


def _create_sequential_test_plugin(
    deployment_root: Path,
    strategy: str = "sequential_index",
    target_pattern: str = "packages/*.pak",
    sequence_format: str = "data{index}.pak",
) -> BaseGamePlugin:
    return BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=deployment_root,
        deployment_rules=[
            DeploymentRule(pattern="**", strategy="symlink"),
        ],
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy=strategy,
            rule="last_wins",
            target_patterns=[target_pattern],
            sequence_format=sequence_format,
            auto_detect_base_index=True,
            default_start_index=0,
            companion_extensions=[".utoc", ".ucas", ".sig"],
        ),
    )


def test_vanilla_base_index_discovery(tmp_path: Path, request) -> None:
    game_root = tmp_path / "game_dir"
    pkg_dir = game_root / "packages"
    pkg_dir.mkdir(parents=True, exist_ok=True)

    # Vanilla game files
    (pkg_dir / "data0.pak").write_text("v0", encoding="utf-8")
    (pkg_dir / "data1.pak").write_text("v1", encoding="utf-8")
    (pkg_dir / "data2.pak").write_text("v2", encoding="utf-8")
    (pkg_dir / "data3.pak").write_text("v3", encoding="utf-8")

    plugin = _create_sequential_test_plugin(game_root)
    db = DatabaseManager(tmp_path / "test.db")
    request.addfinalizer(db.close)
    service = DeployOrderService(db)

    # 1. Base index correctly identifies highest vanilla index = 3
    base_idx = service.find_highest_base_index(game_root, plugin)
    assert base_idx == 3

    # 2. DMM-managed symlinks in the same directory pointing to staging are ignored
    staging_dir = tmp_path / "staging" / "test_game" / "mod_1"
    staging_dir.mkdir(parents=True, exist_ok=True)
    staged_file = staging_dir / "packages" / "mod.pak"
    staged_file.parent.mkdir(parents=True, exist_ok=True)
    staged_file.write_text("mod", encoding="utf-8")

    mod_symlink = pkg_dir / "data4.pak"
    mod_symlink.symlink_to(staged_file)

    # Still reports 3 because data4.pak is a DMM staging symlink
    assert service.find_highest_base_index(game_root, plugin) == 3

    # 3. Fallback when auto-detection is disabled
    plugin.deploy_order.auto_detect_base_index = False
    plugin.deploy_order.default_start_index = 5
    assert service.find_highest_base_index(game_root, plugin) == 4  # 5 - 1


def test_ue_iostore_triplet_stem_grouping_prefix_rename(tmp_path: Path) -> None:
    game_root = tmp_path / "game_dir"
    game_root.mkdir(parents=True, exist_ok=True)

    staging_dir = tmp_path / "staging" / "test_game" / f"triplet_{_fixture_uid('101')}"
    mod_pkg = staging_dir / "packages"
    mod_pkg.mkdir(parents=True, exist_ok=True)

    (mod_pkg / "MyMod_P.pak").write_text("PAK_BYTES", encoding="utf-8")
    (mod_pkg / "MyMod_P.utoc").write_text("UTOC_TOC", encoding="utf-8")
    (mod_pkg / "MyMod_P.ucas").write_text("UCAS_CHUNKS", encoding="utf-8")
    (mod_pkg / "MyMod_P.sig").write_text("SIG_HASH", encoding="utf-8")

    plugin = _create_sequential_test_plugin(
        game_root,
        strategy="prefix_rename",
        target_pattern="packages/*.pak",
    )

    deployed = stage_mod(
        staging_dir,
        game_root,
        plugin=plugin,
        order_index=100,
        tier=DeployOrderTier.HEAD,
    )
    assert len(deployed) == 4

    # All companion files must share the exact same stem prefix '0100_MyMod_P'
    deployed_names = {p.name for p in deployed}
    assert deployed_names == {
        "0100_MyMod_P.pak",
        "0100_MyMod_P.utoc",
        "0100_MyMod_P.ucas",
        "0100_MyMod_P.sig",
    }


def test_sequential_indexing_multi_stem_and_triplets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    staging_base = tmp_path / "staging" / "test_game"
    monkeypatch.setattr(config, "get_game_staging_dir", lambda g: staging_base)
    game_root = tmp_path / "game_dir"
    pkg_dir = game_root / "packages"
    pkg_dir.mkdir(parents=True, exist_ok=True)

    # Vanilla packages data0.pak .. data2.pak (highest index 2 -> mod sequence starts at 3)
    (pkg_dir / "data0.pak").write_text("v0", encoding="utf-8")
    (pkg_dir / "data1.pak").write_text("v1", encoding="utf-8")
    (pkg_dir / "data2.pak").write_text("v2", encoding="utf-8")

    plugin = _create_sequential_test_plugin(game_root, strategy="sequential_index")
    plugin_registry.register(plugin)
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda g: plugin)
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda g: plugin)

    # Mod 1: Triplet container (1 stem group -> gets index 3)
    db = DatabaseManager(tmp_path / "test.db")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    staging_1 = staging_base / f"triplet_{parent_1}"
    (staging_1 / "packages").mkdir(parents=True, exist_ok=True)
    (staging_1 / "packages" / "Hero_P.pak").write_text("p1", encoding="utf-8")
    (staging_1 / "packages" / "Hero_P.utoc").write_text("u1", encoding="utf-8")
    (staging_1 / "packages" / "Hero_P.ucas").write_text("c1", encoding="utf-8")

    # Mod 2: Two distinct stems (2 stem groups -> gets indices 4 and 5)
    staging_2 = staging_base / f"multipak_{parent_2}"
    (staging_2 / "packages").mkdir(parents=True, exist_ok=True)
    (staging_2 / "packages" / "Weapons.pak").write_text("p2a", encoding="utf-8")
    (staging_2 / "packages" / "Armor.pak").write_text("p2b", encoding="utf-8")

    (staging_1 / ".dmm_staged").write_text("triplet.zip")
    (staging_2 / ".dmm_staged").write_text("multipak.zip")
    db.save_local_file("test_game", parent_1, "triplet.zip", ModStatus.ENABLED)
    db.save_local_file("test_game", parent_2, "multipak.zip", ModStatus.ENABLED)
    service = DeployOrderService(db)

    # Stage both mods initially
    stage_mod(staging_1, game_root, plugin=plugin, order_index=3)
    stage_mod(staging_2, game_root, plugin=plugin, order_index=4)

    # Set up DB deploy orders
    db.deploy_order.set_mod_order("test_game", "default", parent_1, 1000, tier="BODY")
    db.deploy_order.set_mod_order("test_game", "default", parent_2, 1010, tier="BODY")

    mock_mgr = MagicMock()
    mock_mgr.get_local_mods.return_value = [
        {"mod_uid": parent_1, "name": "triplet", "active_status": ModStatus.ENABLED},
        {"mod_uid": parent_2, "name": "multipak", "active_status": ModStatus.ENABLED},
    ]
    service._manager = mock_mgr

    # Relink all orders
    service.relink_all_orders("Test Game", profile_id="default")

    # Verify deployed files in game_dir/packages:
    # Mod 1 triplet shares index 3: data3.pak, data3.utoc, data3.ucas
    assert (pkg_dir / "data3.pak").exists()
    assert (pkg_dir / "data3.utoc").exists()
    assert (pkg_dir / "data3.ucas").exists()
    assert (pkg_dir / "data3.pak").resolve() == (staging_1 / "packages" / "Hero_P.pak").resolve()
    assert (pkg_dir / "data3.utoc").resolve() == (staging_1 / "packages" / "Hero_P.utoc").resolve()
    assert (pkg_dir / "data3.ucas").resolve() == (staging_1 / "packages" / "Hero_P.ucas").resolve()

    # Mod 2 multipak receives contiguous sequential indices 4 and 5
    assert (pkg_dir / "data4.pak").exists()
    assert (pkg_dir / "data5.pak").exists()


def test_sequential_zero_gap_invariant_on_disable_and_reorder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    staging_base = tmp_path / "staging" / "test_game"
    monkeypatch.setattr(config, "get_game_staging_dir", lambda g: staging_base)
    game_root = tmp_path / "game_dir"
    pkg_dir = game_root / "packages"
    pkg_dir.mkdir(parents=True, exist_ok=True)

    # Vanilla packages data0.pak .. data1.pak (highest index 1 -> mod sequence starts at 2)
    (pkg_dir / "data0.pak").write_text("v0", encoding="utf-8")
    (pkg_dir / "data1.pak").write_text("v1", encoding="utf-8")

    plugin = _create_sequential_test_plugin(game_root, strategy="sequential_index")
    plugin_registry.register(plugin)
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda g: plugin)
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda g: plugin)

    db = DatabaseManager(tmp_path / "test.db")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    staging_1 = staging_base / f"first_{parent_1}"
    (staging_1 / "packages").mkdir(parents=True, exist_ok=True)
    (staging_1 / "packages" / "First.pak").write_text("first", encoding="utf-8")

    staging_2 = staging_base / f"second_{parent_2}"
    (staging_2 / "packages").mkdir(parents=True, exist_ok=True)
    (staging_2 / "packages" / "Second.pak").write_text("second", encoding="utf-8")

    (staging_1 / ".dmm_staged").write_text("first.zip")
    (staging_2 / ".dmm_staged").write_text("second.zip")
    db.save_local_file("test_game", parent_1, "first.zip", ModStatus.ENABLED)
    db.save_local_file("test_game", parent_2, "second.zip", ModStatus.ENABLED)
    service = DeployOrderService(db)

    stage_mod(staging_1, game_root, plugin=plugin, order_index=2)
    stage_mod(staging_2, game_root, plugin=plugin, order_index=3)

    db.deploy_order.set_mod_order("test_game", "default", parent_1, 1000, tier="BODY")
    db.deploy_order.set_mod_order("test_game", "default", parent_2, 1010, tier="BODY")

    mock_mgr = MagicMock()
    mock_mgr.get_local_mods.return_value = [
        {"mod_uid": parent_1, "name": "first", "active_status": ModStatus.ENABLED},
        {"mod_uid": parent_2, "name": "second", "active_status": ModStatus.ENABLED},
    ]
    service._manager = mock_mgr

    service.relink_all_orders("Test Game", profile_id="default")
    assert (pkg_dir / "data2.pak").resolve() == (staging_1 / "packages" / "First.pak").resolve()
    assert (pkg_dir / "data3.pak").resolve() == (staging_2 / "packages" / "Second.pak").resolve()

    # Disable Mod 1: Mod 2 must atomically shift from data3.pak to data2.pak (zero gap invariant)
    disable_mod(staging_1, game_root, plugin=plugin)
    db.update_local_file_status("test_game", "first.zip", ModStatus.DISABLED)
    mock_mgr.get_local_mods.return_value = [
        {"mod_uid": parent_1, "name": "first", "active_status": ModStatus.DISABLED},
        {"mod_uid": parent_2, "name": "second", "active_status": ModStatus.ENABLED},
    ]

    service.relink_all_orders("Test Game", profile_id="default")

    # data2.pak is now Mod 2, and data3.pak is gone!
    assert (pkg_dir / "data2.pak").resolve() == (staging_2 / "packages" / "Second.pak").resolve()
    assert not (pkg_dir / "data3.pak").exists()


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


@pytest.mark.parametrize("strategy_name", ["symlink", "hardlink", "copy"])
def test_interleaved_legacy_and_manifest_mods_preserve_requested_sequential_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    strategy_name: str,
    request,
) -> None:
    """Interleaved legacy and manifest-backed mods keep requested order."""
    from dunamodmanager.core.staging import (
        DeploymentManifest,
        DeploymentRecord,
        compute_file_sha256,
    )

    staging_base = tmp_path / "staging" / "test_game"
    monkeypatch.setattr(config, "get_game_staging_dir", lambda g: staging_base)
    game_root = tmp_path / "game_dir"
    pkg_dir = game_root / "packages"
    pkg_dir.mkdir(parents=True, exist_ok=True)

    # Vanilla base files data0.pak and data1.pak must stay intact
    (pkg_dir / "data0.pak").write_text("vanilla-0", encoding="utf-8")
    (pkg_dir / "data1.pak").write_text("vanilla-1", encoding="utf-8")

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_root,
        deployment_rules=[
            DeploymentRule(pattern="**", strategy=strategy_name),
        ],
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="sequential_index",
            rule="last_wins",
            target_patterns=["packages/*.pak"],
            sequence_format="data{index}.pak",
            auto_detect_base_index=True,
            default_start_index=0,
            companion_extensions=[".utoc", ".ucas", ".sig"],
        ),
    )
    plugin_registry.register(plugin)
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda g: plugin)
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda g: plugin)

    db = DatabaseManager(tmp_path / "test.db")
    request.addfinalizer(db.close)
    legacy_first = _mod_identity(db, "test_game", "801")
    indexed_middle = _mod_identity(db, "test_game", "802")
    legacy_last = _mod_identity(db, "test_game", "803")

    # Component 1 (order 1000): legacy unindexed mod (no .dmm_manifest.json) with companion files
    staging_legacy_1 = staging_base / f"legacy_first_{legacy_first}"
    (staging_legacy_1 / "packages").mkdir(parents=True, exist_ok=True)
    (staging_legacy_1 / "packages" / "LegacyOne.pak").write_text("legacy-1-pak", encoding="utf-8")
    (staging_legacy_1 / "packages" / "LegacyOne.utoc").write_text("legacy-1-utoc", encoding="utf-8")
    (staging_legacy_1 / "packages" / "LegacyOne.ucas").write_text("legacy-1-ucas", encoding="utf-8")
    (staging_legacy_1 / ".dmm_staged").write_text("legacy_first.zip", encoding="utf-8")

    # Component 2 (order 1010): manifest-backed mod with two stems (Alpha, Beta)
    staging_indexed_2 = staging_base / f"indexed_mid_{indexed_middle}"
    (staging_indexed_2 / "packages").mkdir(parents=True, exist_ok=True)
    src_alpha = staging_indexed_2 / "packages" / "Alpha.pak"
    src_beta = staging_indexed_2 / "packages" / "Beta.pak"
    src_alpha.write_text("indexed-2-alpha", encoding="utf-8")
    src_beta.write_text("indexed-2-beta", encoding="utf-8")
    (staging_indexed_2 / ".dmm_staged").write_text("indexed_mid.zip", encoding="utf-8")

    # Pre-deploy indexed_middle at stale slots data2.pak and data3.pak with a valid manifest
    stale_alpha = pkg_dir / "data2.pak"
    stale_beta = pkg_dir / "data3.pak"
    if strategy_name == "symlink":
        stale_alpha.symlink_to(src_alpha)
        stale_beta.symlink_to(src_beta)
    elif strategy_name == "hardlink":
        import os

        os.link(src_alpha, stale_alpha)
        os.link(src_beta, stale_beta)
    else:
        stale_alpha.write_text(src_alpha.read_text(encoding="utf-8"), encoding="utf-8")
        stale_beta.write_text(src_beta.read_text(encoding="utf-8"), encoding="utf-8")

    manifest_2 = DeploymentManifest(
        mod_uid=indexed_middle,
        file_name="indexed_mid.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="packages/data2.pak",
                strategy=strategy_name,
                source_rel_path="packages/Alpha.pak",
                sha256=compute_file_sha256(src_alpha) if strategy_name == "copy" else None,
            ),
            DeploymentRecord(
                rel_path="packages/data3.pak",
                strategy=strategy_name,
                source_rel_path="packages/Beta.pak",
                sha256=compute_file_sha256(src_beta) if strategy_name == "copy" else None,
            ),
        ],
    )
    manifest_2.save(staging_indexed_2 / ".dmm_manifest.json")

    # Component 3 (order 1020): second legacy unindexed mod (no .dmm_manifest.json)
    staging_legacy_3 = staging_base / f"legacy_last_{legacy_last}"
    (staging_legacy_3 / "packages").mkdir(parents=True, exist_ok=True)
    (staging_legacy_3 / "packages" / "LegacyThree.pak").write_text("legacy-3-pak", encoding="utf-8")
    (staging_legacy_3 / ".dmm_staged").write_text("legacy_last.zip", encoding="utf-8")

    db.save_local_file("test_game", legacy_first, "legacy_first.zip", ModStatus.ENABLED)
    db.save_local_file("test_game", indexed_middle, "indexed_mid.zip", ModStatus.ENABLED)
    db.save_local_file("test_game", legacy_last, "legacy_last.zip", ModStatus.ENABLED)

    db.deploy_order.set_mod_order("test_game", "default", legacy_first, 1000, tier="BODY")
    db.deploy_order.set_mod_order("test_game", "default", indexed_middle, 1010, tier="BODY")
    db.deploy_order.set_mod_order("test_game", "default", legacy_last, 1020, tier="BODY")

    service = DeployOrderService(db)
    service.relink_all_orders("test_game", profile_id="default")

    # Vanilla entries must remain untouched
    assert (pkg_dir / "data0.pak").read_text(encoding="utf-8") == "vanilla-0"
    assert (pkg_dir / "data1.pak").read_text(encoding="utf-8") == "vanilla-1"

    # Requested order: [legacy_first (index 2), indexed_middle (3, 4), legacy_last (5)]
    assert (pkg_dir / "data2.pak").read_text(encoding="utf-8") == "legacy-1-pak"
    assert (pkg_dir / "data2.utoc").read_text(encoding="utf-8") == "legacy-1-utoc"
    assert (pkg_dir / "data2.ucas").read_text(encoding="utf-8") == "legacy-1-ucas"
    assert (pkg_dir / "data3.pak").read_text(encoding="utf-8") == "indexed-2-alpha"
    assert (pkg_dir / "data4.pak").read_text(encoding="utf-8") == "indexed-2-beta"
    assert (pkg_dir / "data5.pak").read_text(encoding="utf-8") == "legacy-3-pak"
    assert not (pkg_dir / "data6.pak").exists()

    # Simulate manifest loss on legacy_first while deployed at data2.{pak,utoc,ucas}
    # and reorder so indexed_middle precedes legacy_first.
    if strategy_name in ("symlink", "hardlink"):
        (staging_legacy_1 / ".dmm_manifest.json").unlink()
        db.deploy_order.set_mod_order("test_game", "default", indexed_middle, 1000, tier="BODY")
        db.deploy_order.set_mod_order("test_game", "default", legacy_first, 1010, tier="BODY")
        db.deploy_order.set_mod_order("test_game", "default", legacy_last, 1020, tier="BODY")

        service.relink_all_orders("test_game", profile_id="default")

        assert (pkg_dir / "data0.pak").read_text(encoding="utf-8") == "vanilla-0"
        assert (pkg_dir / "data1.pak").read_text(encoding="utf-8") == "vanilla-1"
        assert (pkg_dir / "data2.pak").read_text(encoding="utf-8") == "indexed-2-alpha"
        assert (pkg_dir / "data3.pak").read_text(encoding="utf-8") == "indexed-2-beta"
        assert not (pkg_dir / "data2.utoc").exists()
        assert not (pkg_dir / "data2.ucas").exists()
        assert (pkg_dir / "data4.pak").read_text(encoding="utf-8") == "legacy-1-pak"
        assert (pkg_dir / "data4.utoc").read_text(encoding="utf-8") == "legacy-1-utoc"
        assert (pkg_dir / "data4.ucas").read_text(encoding="utf-8") == "legacy-1-ucas"
        assert (pkg_dir / "data5.pak").read_text(encoding="utf-8") == "legacy-3-pak"


def test_sequential_mod_service_disable_and_enable_recompact_contiguously(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """ModService disable/enable preserves contiguous sequential order."""
    from dunamodmanager.core.services.mod_service import ModService

    staging_base = tmp_path / "staging" / "test_game"
    monkeypatch.setattr(config, "get_game_staging_dir", lambda g: staging_base)
    game_root = tmp_path / "game_dir"
    pkg_dir = game_root / "packages"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "data0.pak").write_text("vanilla-0", encoding="utf-8")

    plugin = _create_sequential_test_plugin(game_root, strategy="sequential_index")
    plugin_registry.register(plugin)
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda g: plugin)
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda g: plugin)

    db = DatabaseManager(tmp_path / "test.db")
    request.addfinalizer(db.close)
    uid_1 = _mod_identity(db, "test_game", "811")
    uid_2 = _mod_identity(db, "test_game", "812")
    uid_3 = _mod_identity(db, "test_game", "813")

    sdir_1 = staging_base / f"mod_one_{uid_1}"
    sdir_2 = staging_base / f"mod_two_{uid_2}"
    sdir_3 = staging_base / f"mod_three_{uid_3}"
    for sdir, fname, label in [
        (sdir_1, "one.zip", "one"),
        (sdir_2, "two.zip", "two"),
        (sdir_3, "three.zip", "three"),
    ]:
        (sdir / "packages").mkdir(parents=True, exist_ok=True)
        (sdir / "packages" / f"{label}.pak").write_text(f"payload-{label}", encoding="utf-8")
        (sdir / ".dmm_staged").write_text(fname, encoding="utf-8")

    for uid, fname, title, order_idx in [
        (uid_1, "one.zip", "mod_one", 1000),
        (uid_2, "two.zip", "mod_two", 1010),
        (uid_3, "three.zip", "mod_three", 1020),
    ]:
        db.save_local_file("test_game", uid, fname, ModStatus.STAGED)
        db.deploy_order.set_mod_order("test_game", "default", uid, order_idx, tier="BODY")

    deploy_order_svc = DeployOrderService(db)
    holder = MagicMock()
    holder.deploy_order_service = deploy_order_svc
    holder.conflict_service = None
    mod_service = ModService(db, manager=holder)

    mod_service.enable_mod("test_game", uid_1, "mod_one", "one.zip", profile_id="default")
    mod_service.enable_mod("test_game", uid_2, "mod_two", "two.zip", profile_id="default")
    mod_service.enable_mod("test_game", uid_3, "mod_three", "three.zip", profile_id="default")

    assert (pkg_dir / "data0.pak").read_text(encoding="utf-8") == "vanilla-0"
    assert (pkg_dir / "data1.pak").read_text(encoding="utf-8") == "payload-one"
    assert (pkg_dir / "data2.pak").read_text(encoding="utf-8") == "payload-two"
    assert (pkg_dir / "data3.pak").read_text(encoding="utf-8") == "payload-three"

    # Simulate missing manifest on mod_one before disabling via ModService
    (sdir_1 / ".dmm_manifest.json").unlink()
    mod_service.disable_mod("test_game", uid_1, "mod_one", "one.zip", profile_id="default")

    # Remaining mods (two, three) must compact contiguously to data1.pak and data2.pak
    assert (pkg_dir / "data0.pak").read_text(encoding="utf-8") == "vanilla-0"
    assert (pkg_dir / "data1.pak").read_text(encoding="utf-8") == "payload-two"
    assert (pkg_dir / "data2.pak").read_text(encoding="utf-8") == "payload-three"
    assert not (pkg_dir / "data3.pak").exists()

    # Re-enable mod_one: sequence expands contiguously back to data1..data3 in requested order
    mod_service.enable_mod("test_game", uid_1, "mod_one", "one.zip", profile_id="default")
    assert (pkg_dir / "data1.pak").read_text(encoding="utf-8") == "payload-one"
    assert (pkg_dir / "data2.pak").read_text(encoding="utf-8") == "payload-two"
    assert (pkg_dir / "data3.pak").read_text(encoding="utf-8") == "payload-three"


def test_sequential_mixed_relink_protects_vanilla_and_rolls_back_on_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Mixed legacy/indexed relink refuses unmanaged overwrite and rolls back on failure."""
    import errno
    import os

    staging_base = tmp_path / "staging" / "test_game"
    monkeypatch.setattr(config, "get_game_staging_dir", lambda g: staging_base)
    game_root = tmp_path / "game_dir"
    pkg_dir = game_root / "packages"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "data0.pak").write_text("vanilla-0", encoding="utf-8")

    plugin = _create_sequential_test_plugin(game_root, strategy="sequential_index")
    plugin_registry.register(plugin)
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda g: plugin)
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda g: plugin)

    db = DatabaseManager(tmp_path / "test.db")
    request.addfinalizer(db.close)
    uid_legacy = _mod_identity(db, "test_game", "821")
    uid_indexed = _mod_identity(db, "test_game", "822")

    sdir_legacy = staging_base / f"legacy_{uid_legacy}"
    (sdir_legacy / "packages").mkdir(parents=True, exist_ok=True)
    (sdir_legacy / "packages" / "Legacy.pak").write_text("legacy-payload", encoding="utf-8")
    (sdir_legacy / ".dmm_staged").write_text("legacy.zip", encoding="utf-8")

    sdir_indexed = staging_base / f"indexed_{uid_indexed}"
    (sdir_indexed / "packages").mkdir(parents=True, exist_ok=True)
    (sdir_indexed / "packages" / "Indexed.pak").write_text("indexed-payload", encoding="utf-8")
    (sdir_indexed / ".dmm_staged").write_text("indexed.zip", encoding="utf-8")

    # Stage indexed mod at data1.pak, leave legacy mod unindexed
    stage_mod(sdir_indexed, game_root, plugin=plugin, order_index=1)

    db.save_local_file("test_game", uid_legacy, "legacy.zip", ModStatus.ENABLED)
    db.save_local_file("test_game", uid_indexed, "indexed.zip", ModStatus.ENABLED)
    db.deploy_order.set_mod_order("test_game", "default", uid_legacy, 1000, tier="BODY")
    db.deploy_order.set_mod_order("test_game", "default", uid_indexed, 1010, tier="BODY")

    service = DeployOrderService(db)

    # Inject ENOSPC on the second os.replace call during Phase 2a
    real_replace = os.replace
    replace_calls = 0

    def _failing_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        nonlocal replace_calls
        if str(src).endswith(".dmm_new"):
            replace_calls += 1
            if replace_calls == 2:
                raise OSError(errno.ENOSPC, "No space left on device")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _failing_replace)
    with pytest.raises(OSError, match="No space left on device"):
        service.relink_all_orders("test_game", profile_id="default")

    monkeypatch.setattr(os, "replace", real_replace)

    # Vanilla data0.pak and prior indexed mod at data1.pak must remain intact
    assert (pkg_dir / "data0.pak").read_text(encoding="utf-8") == "vanilla-0"
    assert (pkg_dir / "data1.pak").read_text(encoding="utf-8") == "indexed-payload"
    assert not (pkg_dir / "data2.pak").exists()
    assert not (sdir_legacy / ".dmm_manifest.json").exists()

    # If auto_detect_base_index is disabled and unmanaged vanilla data0.pak occupies slot 0,
    # preflight must reject with FileExistsError before touching any files.
    plugin.deploy_order.auto_detect_base_index = False
    plugin.deploy_order.default_start_index = 0
    with pytest.raises(FileExistsError, match="Refusing to overwrite existing destination"):
        service.relink_all_orders("test_game", profile_id="default")
    assert (pkg_dir / "data0.pak").read_text(encoding="utf-8") == "vanilla-0"
    assert (pkg_dir / "data1.pak").read_text(encoding="utf-8") == "indexed-payload"
