"""Integration tests for conflict service and deployment health integration.

Tests cover:
- Non-prefix strategies (plugins_txt) classified as PHYSICAL, not LOAD_ORDER.
- Native resolution for LOAD_ORDER collisions (distinct tiers and relinking).
- Topological sort incorporating mod_overwrites and mod_requirements with step_size.
"""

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
from dunamodmanager.core.services.conflict_service import CollisionType, ConflictService
from dunamodmanager.core.services.deploy_order_service import DeployOrderService
from dunamodmanager.core.staging import stage_mod


def _create_test_plugin(
    deployment_root: Path,
    strategy: str = "prefix_rename",
    rule: str = "last_wins",
    step_size: int = 10,
) -> BaseGamePlugin:
    patterns = ["Data/*.esp"] if strategy == "plugins_txt" else ["archive/pc/mod/*.archive"]
    return BaseGamePlugin(
        game_id="TestGame",
        domain_name="testgame",
        display_name="Test Game",
        deployment_root=deployment_root,
        deployment_rules=[
            DeploymentRule(pattern="**", strategy="symlink"),
        ],
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy=strategy,
            rule=rule,
            target_patterns=patterns,
            prefix_format="{index:04d}_",
            tail_prefix_format="~{index:04d}_",
            step_size=step_size,
        ),
    )


def test_non_prefix_strategy_classifies_as_physical_collision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Strategies that do not rename files classify same-path collisions as PHYSICAL."""
    game_dir = tmp_path / "game_dir"
    game_dir.mkdir(parents=True)
    staging_root = tmp_path / "staging" / "testgame"
    staging_root.mkdir(parents=True)

    monkeypatch.setattr(config, "get_game_staging_dir", lambda _: staging_root)

    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "testgame", "100")
    parent_2 = _mod_identity(db, "testgame", "101")
    cs = ConflictService(db)
    request.addfinalizer(cs.close)

    # 1. Register a plugin using 'plugins_txt' strategy (manifest-driven, no filename mutations)
    plugin = _create_test_plugin(game_dir, strategy="plugins_txt")
    plugin_registry.register(plugin)

    # Mod 1 stages Data/Patch.esp
    mod1_dir = staging_root / f"Mod1_{parent_1}"
    mod1_dir.mkdir(parents=True)
    (mod1_dir / "Data").mkdir(parents=True)
    (mod1_dir / "Data" / "Patch.esp").write_text("MOD1_ESP")
    (mod1_dir / ".dmm_staged").write_text("mod1.zip")
    db.save_local_file("testgame", parent_1, "mod1.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata("testgame", parent_1, {"name": "Mod 1"})
    stage_mod(mod1_dir, game_dir, plugin=plugin, conflict_service=cs, game_id="testgame")

    # Mod 2 stages Data/Patch.esp
    mod2_dir = staging_root / f"Mod2_{parent_2}"
    mod2_dir.mkdir(parents=True)
    (mod2_dir / "Data").mkdir(parents=True)
    (mod2_dir / "Data" / "Patch.esp").write_text("MOD2_ESP")
    (mod2_dir / ".dmm_staged").write_text("mod2.zip")
    db.save_local_file("testgame", parent_2, "mod2.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata("testgame", parent_2, {"name": "Mod 2"})
    stage_mod(mod2_dir, game_dir, plugin=plugin, conflict_service=cs, game_id="testgame")

    report = cs.scan_for_collisions("testgame", profile_id="default")
    # For plugins_txt, same destination file is a PHYSICAL collision because files physically clash
    assert len(report.order_collisions) == 0
    assert len(report.physical_collisions) == 1
    assert report.physical_collisions[0].collision_type == CollisionType.PHYSICAL
    assert report.physical_collisions[0].rel_path == "Data/Patch.esp"


def test_prefix_rename_strategy_classifies_as_load_order_collision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Strategies that rename files classify orderable collisions as LOAD_ORDER."""
    game_dir = tmp_path / "game_dir"
    game_dir.mkdir(parents=True)
    staging_root = tmp_path / "staging" / "testgame"
    staging_root.mkdir(parents=True)

    monkeypatch.setattr(config, "get_game_staging_dir", lambda _: staging_root)

    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "testgame", "100")
    parent_2 = _mod_identity(db, "testgame", "101")
    cs = ConflictService(db)
    request.addfinalizer(cs.close)

    # Register a plugin using 'prefix_rename'
    plugin = _create_test_plugin(game_dir, strategy="prefix_rename")
    plugin_registry.register(plugin)

    # Both mods provide archive/pc/mod/conflict.archive
    mod1_dir = staging_root / f"Mod1_{parent_1}"
    mod1_dir.mkdir(parents=True)
    (mod1_dir / "archive" / "pc" / "mod").mkdir(parents=True)
    (mod1_dir / "archive" / "pc" / "mod" / "conflict.archive").write_text("ARCHIVE_1")
    (mod1_dir / ".dmm_staged").write_text("mod1.zip")
    db.save_local_file("testgame", parent_1, "mod1.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata("testgame", parent_1, {"name": "Mod 1"})
    stage_mod(mod1_dir, game_dir, plugin=plugin, conflict_service=cs, game_id="testgame")

    mod2_dir = staging_root / f"Mod2_{parent_2}"
    mod2_dir.mkdir(parents=True)
    (mod2_dir / "archive" / "pc" / "mod").mkdir(parents=True)
    (mod2_dir / "archive" / "pc" / "mod" / "conflict.archive").write_text("ARCHIVE_2")
    (mod2_dir / ".dmm_staged").write_text("mod2.zip")
    db.save_local_file("testgame", parent_2, "mod2.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata("testgame", parent_2, {"name": "Mod 2"})
    stage_mod(mod2_dir, game_dir, plugin=plugin, conflict_service=cs, game_id="testgame")

    report = cs.scan_for_collisions("testgame", profile_id="default")
    assert len(report.physical_collisions) == 0
    assert len(report.order_collisions) == 1
    assert report.order_collisions[0].collision_type == CollisionType.LOAD_ORDER
    assert report.order_collisions[0].is_resolved is False


def test_load_order_collision_resolution_and_coexistence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """LOAD_ORDER resolution promotes to TAIL/HEAD and keeps both files deployed."""
    game_dir = tmp_path / "game_dir"
    game_dir.mkdir(parents=True)
    staging_root = tmp_path / "staging" / "testgame"
    staging_root.mkdir(parents=True)

    monkeypatch.setattr(config, "get_game_staging_dir", lambda _: staging_root)

    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "testgame", "100")
    parent_2 = _mod_identity(db, "testgame", "101")
    parent_3 = _mod_identity(db, "testgame", "102")
    mock_mgr = MagicMock()
    mock_mgr.db = db
    service = DeployOrderService(db, manager=mock_mgr)
    mock_mgr.deploy_order_service = service
    cs = ConflictService(db, manager=mock_mgr)
    request.addfinalizer(cs.close)
    mock_mgr.conflict_service = cs

    plugin = _create_test_plugin(game_dir, strategy="prefix_rename", rule="last_wins")
    plugin_registry.register(plugin)

    # Mod 201 (subordinate) and Mod 202 (dominant)
    mod1_dir = staging_root / f"ModA_{parent_1}"
    mod1_dir.mkdir(parents=True)
    (mod1_dir / "archive" / "pc" / "mod").mkdir(parents=True)
    src_a = mod1_dir / "archive" / "pc" / "mod" / "common.archive"
    src_a.write_text("ARCHIVE_A")
    (mod1_dir / ".dmm_staged").write_text("moda.zip")
    db.save_local_file("testgame", parent_1, "moda.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata("testgame", parent_1, {"name": "Mod A"})

    mod2_dir = staging_root / f"ModB_{parent_2}"
    mod2_dir.mkdir(parents=True)
    (mod2_dir / "archive" / "pc" / "mod").mkdir(parents=True)
    src_b = mod2_dir / "archive" / "pc" / "mod" / "common.archive"
    src_b.write_text("ARCHIVE_B")
    (mod2_dir / ".dmm_staged").write_text("modb.zip")
    db.save_local_file("testgame", parent_2, "modb.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata("testgame", parent_2, {"name": "Mod B"})

    # Stage both initially (both UNORDERED, prefix "")
    stage_mod(mod1_dir, game_dir, plugin=plugin, conflict_service=cs, game_id="testgame")
    stage_mod(mod2_dir, game_dir, plugin=plugin, conflict_service=cs, game_id="testgame")

    # Initial scan reports unresolved LOAD_ORDER collision
    rep_initial = cs.scan_for_collisions("testgame", profile_id=parent_3)
    assert len(rep_initial.order_collisions) == 1
    assert rep_initial.order_collisions[0].is_resolved is False

    # Resolve conflict: declare Mod 202 as the winner
    stage_map = {parent_1: mod1_dir, parent_2: mod2_dir}
    cs.apply_conflict_resolution(
        game_id="testgame",
        profile_id=parent_3,
        dominant_id=parent_2,
        competing_selectors=[parent_1, parent_2],
        stage_dir_getter=lambda m: stage_map.get(m),
        collision_type=CollisionType.LOAD_ORDER,
    )

    # 1. Verify tiers assigned in DB
    tier_202 = db.deploy_order.get_mod_tier_info("testgame", parent_3, parent_2)
    tier_201 = db.deploy_order.get_mod_tier_info("testgame", parent_3, parent_1)
    assert tier_202 is not None and tier_202["tier"] == DeployOrderTier.TAIL
    assert tier_201 is not None and tier_201["tier"] == DeployOrderTier.HEAD

    # 2. Verify on-disk coexistence: BOTH files exist on disk with their respective prefixes
    deployed_head = game_dir / "archive" / "pc" / "mod" / "0100_common.archive"
    deployed_tail = game_dir / "archive" / "pc" / "mod" / "~9000_common.archive"
    assert deployed_head.is_symlink() and deployed_head.resolve() == src_a.resolve()
    assert deployed_tail.is_symlink() and deployed_tail.resolve() == src_b.resolve()

    # 3. Subordinate mod manifest must NOT be marked as 'superseded'
    manifest_a = DeploymentManifest.load(mod1_dir / ".dmm_manifest.json")
    assert manifest_a is not None
    assert manifest_a.deployed_files[0].strategy == "symlink"
    assert manifest_a.deployed_files[0].overridden_by is None
    assert manifest_a.deployed_files[0].rel_path == "archive/pc/mod/0100_common.archive"

    # 4. resolve_order_winner confirms Mod 202 as winner
    winner = cs.resolve_order_winner([parent_1, parent_2], "testgame", parent_3)
    assert winner == parent_2

    # 5. scan_for_collisions confirms resolved status
    rep_resolved = cs.scan_for_collisions("testgame", profile_id=parent_3)
    assert len(rep_resolved.order_collisions) == 1
    assert rep_resolved.order_collisions[0].is_resolved is True
    assert rep_resolved.order_collisions[0].winning_selector == parent_2

    # 6. Test Inversion: invert winner so Mod 201 becomes the dominant mod
    cs.apply_conflict_resolution(
        game_id="testgame",
        profile_id=parent_3,
        dominant_id=parent_1,
        competing_selectors=[parent_1, parent_2],
        stage_dir_getter=lambda m: stage_map.get(m),
        collision_type=CollisionType.LOAD_ORDER,
    )

    # Mod 201 is now TAIL, Mod 202 is now HEAD
    tier_201_inv = db.deploy_order.get_mod_tier_info("testgame", parent_3, parent_1)
    tier_202_inv = db.deploy_order.get_mod_tier_info("testgame", parent_3, parent_2)
    assert tier_201_inv is not None and tier_201_inv["tier"] == DeployOrderTier.TAIL
    assert tier_202_inv is not None and tier_202_inv["tier"] == DeployOrderTier.HEAD

    # Files swapped prefixes on disk
    deployed_201_tail = game_dir / "archive" / "pc" / "mod" / "~9000_common.archive"
    deployed_202_head = game_dir / "archive" / "pc" / "mod" / "0100_common.archive"
    assert deployed_201_tail.is_symlink() and deployed_201_tail.resolve() == src_a.resolve()
    assert deployed_202_head.is_symlink() and deployed_202_head.resolve() == src_b.resolve()

    rep_inv = cs.scan_for_collisions("testgame", profile_id=parent_3)
    assert rep_inv.order_collisions[0].winning_selector == parent_1


def test_topological_auto_sort_incorporates_dependencies_and_overwrites(
    tmp_path: Path, request
) -> None:
    """sort_body_by_conflicts incorporates requirements and overwrites with step_size."""
    deployment_root = tmp_path / "game_dir"
    deployment_root.mkdir(parents=True)
    game_domain = "testgame"

    plugin = _create_test_plugin(
        deployment_root, strategy="sequential_index", rule="last_wins", step_size=25
    )
    plugin_registry.register(plugin)

    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "testgame", "100")
    parent_2 = _mod_identity(db, "testgame", "101")
    parent_3 = _mod_identity(db, "testgame", "102")
    parent_4 = _mod_identity(db, "testgame", "103")
    parent_5 = _mod_identity(db, "testgame", "104")
    service = DeployOrderService(db)

    # Sparse prefix strategy honestly rejects auto-sorting BODY
    sparse_plugin = _create_test_plugin(
        deployment_root, strategy="prefix_rename", rule="last_wins", step_size=25
    )
    plugin_registry.register(sparse_plugin)
    with pytest.raises(ValueError, match="Sparse prefix ordering"):
        service.sort_body_by_conflicts(game_domain, profile_id=parent_5, auto_relink=False)
    # Restore sequential plugin
    plugin_registry.register(plugin)

    # 4 mods in BODY: initial arbitrary order
    db.deploy_order.set_mod_order(
        game_domain, parent_5, parent_1, 1010, tier=DeployOrderTier.BODY, tier_index=1
    )
    db.deploy_order.set_mod_order(
        game_domain, parent_5, parent_2, 1020, tier=DeployOrderTier.BODY, tier_index=2
    )
    db.deploy_order.set_mod_order(
        game_domain, parent_5, parent_3, 1030, tier=DeployOrderTier.BODY, tier_index=3
    )
    db.deploy_order.set_mod_order(
        game_domain, parent_5, parent_4, 1040, tier=DeployOrderTier.BODY, tier_index=4
    )

    # Rule 1: Dependency — mod_2 requires mod_1 (mod_1 must load BEFORE mod_2)
    db.requirements.save_mod_requirements(
        game_id=game_domain,
        mod_uid=parent_3,
        requirements=[{"req_mod_uid": parent_4, "req_mod_name": "Mod 1", "notes": ""}],
        dlc_reqs=[],
    )

    # Rule 2: Overwrite — mod_3 dominates mod_2 (in last_wins, mod_2 must load BEFORE mod_3)
    db.overwrites.set_mod_overwrite(game_domain, parent_5, parent_2, parent_3)

    # Rule 3: Dependency — mod_4 requires mod_3 (mod_3 must load BEFORE mod_4)
    db.requirements.save_mod_requirements(
        game_id=game_domain,
        mod_uid=parent_1,
        requirements=[{"req_mod_uid": parent_2, "req_mod_name": "Mod 3", "notes": ""}],
        dlc_reqs=[],
    )

    # Execute auto-sort
    service.sort_body_by_conflicts(game_domain, profile_id=parent_5, auto_relink=False)

    body_rows = db.deploy_order.get_mods_by_tier(game_domain, parent_5, DeployOrderTier.BODY)
    body_ids = [r["mod_uid"] for r in body_rows]
    order_indices = [r["order_index"] for r in body_rows]

    # Required sequence: mod_1 -> mod_2 -> mod_3 -> mod_4
    assert body_ids == [parent_4, parent_3, parent_2, parent_1]

    # Step size of 25: 1000 + (1 * 25) = 1025, 1050, 1075, 1100
    assert order_indices == [1025, 1050, 1075, 1100]


def test_topological_auto_sort_cycle_resilience(tmp_path: Path, request) -> None:
    """sort_body_by_conflicts gracefully terminates on circular dependency graphs."""
    deployment_root = tmp_path / "game_dir"
    deployment_root.mkdir(parents=True)
    game_domain = "testgame"

    plugin = _create_test_plugin(deployment_root, strategy="sequential_index", step_size=10)
    plugin_registry.register(plugin)

    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "testgame", "100")
    parent_2 = _mod_identity(db, "testgame", "101")
    parent_3 = _mod_identity(db, "testgame", "102")
    service = DeployOrderService(db)

    db.deploy_order.set_mod_order(
        game_domain, parent_3, parent_1, 1010, tier=DeployOrderTier.BODY, tier_index=1
    )
    db.deploy_order.set_mod_order(
        game_domain, parent_3, parent_2, 1020, tier=DeployOrderTier.BODY, tier_index=2
    )

    # Circular overwrite: mod_a dominates mod_b AND mod_b dominates mod_a
    # (or conflicting requirement + overwrite)
    db.overwrites.set_mod_overwrite(game_domain, parent_3, parent_1, parent_2)
    db.requirements.save_mod_requirements(
        game_id=game_domain,
        mod_uid=parent_1,
        requirements=[{"req_mod_uid": parent_2, "req_mod_name": "Mod B", "notes": ""}],
        dlc_reqs=[],
    )

    # Must complete safely without infinite loop or exception
    service.sort_body_by_conflicts(game_domain, profile_id=parent_3, auto_relink=False)
    body_rows = db.deploy_order.get_mods_by_tier(game_domain, parent_3, DeployOrderTier.BODY)
    assert len(body_rows) == 2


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
