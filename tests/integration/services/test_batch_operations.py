"""Integration tests for batch mod operations and state transitions.

Verifies correctness, transactional consistency, and observable filesystem state transitions
across batch staging, deployment, collision detection, DAG sorting, and tag operations
without machine-specific wall-clock timing constraints.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from docker.scenarios.scenario_lib.stress_generator import generate_stress_catalog
from dunamodmanager.core.config import config
from dunamodmanager.core.db.connection import ConnectionManager
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.db.repositories.tags_repo import TagsRepository
from dunamodmanager.core.db.schema import init_schema
from dunamodmanager.core.models.enums import DeployOrderTier, ModStatus
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentRule, DeployOrderConfig
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.plugins.strategies import SymlinkStrategy
from dunamodmanager.core.services.batch_mod_service import BatchModService
from dunamodmanager.core.services.conflict_service import ConflictService
from dunamodmanager.core.services.dependency.graph_builder import GraphBuilder
from dunamodmanager.core.services.mod_service import ModService
from dunamodmanager.core.staging import disable_mod, stage_mod
from tests.integration.identity_helpers import arrange_mod_identity as _arrange_identity


class SyntheticGamePlugin(BaseGamePlugin):
    """Game plugin configured for deterministic batch testing."""

    def __init__(self, game_dir: Path) -> None:
        deploy_cfg = DeployOrderConfig(enabled=True)
        super().__init__(
            game_id="testgame",
            domain_name="testgame",
            display_name="Test Game",
            exe_names=["test.exe"],
            deployment_root=game_dir,
            deploy_order=deploy_cfg,
        )

    def get_deployment_strategy(
        self, rel_path: Path, can_hardlink: bool = False
    ) -> SymlinkStrategy:
        return SymlinkStrategy()


@pytest.fixture
def batch_env(tmp_path: Path, request):
    """Fixture providing initialized database, staging, and plugin environments."""
    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True)
    db_file = tmp_path / "batch.sqlite"

    conn_mgr = ConnectionManager(db_file)
    request.addfinalizer(conn_mgr.close_all)
    init_schema(conn_mgr)
    db_mgr = DatabaseManager(db_file)
    request.addfinalizer(db_mgr.close)
    plugin = SyntheticGamePlugin(game_dir)
    conflict_service = ConflictService(db_mgr)
    request.addfinalizer(conflict_service.close)

    return {
        "tmp_path": tmp_path,
        "game_dir": game_dir,
        "staging_dir": staging_dir,
        "cache_dir": cache_dir,
        "conn_mgr": conn_mgr,
        "db_mgr": db_mgr,
        "plugin": plugin,
        "conflict_svc": conflict_service,
        "tags_repo": TagsRepository(conn_mgr),
    }


def test_batch_staging_and_deployment_lifecycle(batch_env) -> None:
    """Verify batch staging, symlink deployment, and status transitions."""
    db_mgr: DatabaseManager = batch_env["db_mgr"]
    plugin: SyntheticGamePlugin = batch_env["plugin"]
    staging_dir: Path = batch_env["staging_dir"]
    game_dir: Path = batch_env["game_dir"]

    catalog = generate_stress_catalog(count=5, game_domain="testgame")
    test_mods = catalog.mods
    staged_dirs: dict[int, Path] = {}

    # Stage mods
    for mod in test_mods:
        rev = mod.get_revision("installed")
        f_obj = rev.files[0]
        uid = _mod_identity(db_mgr, "testgame", str(mod.mod_id))
        mod_staged = staging_dir / f"{mod.name}_{uid}"
        mod_staged.mkdir(parents=True, exist_ok=True)
        for rel_path in f_obj.layout:
            dest = mod_staged / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text("test payload")
        staged_dirs[mod.mod_id] = mod_staged
        db_mgr.save_local_file(
            "testgame",
            uid,
            f_obj.file_name,
            status=ModStatus.STAGED,
        )

    # Enable and deploy mods
    deployed_links: list[Path] = []
    for mod in test_mods:
        deployed = stage_mod(
            mod_dir=staged_dirs[mod.mod_id],
            deployment_root=game_dir,
            plugin=plugin,
        )
        assert len(deployed) > 0
        deployed_links.extend(deployed)
        db_mgr.update_local_file_status(
            "testgame",
            mod.get_revision("installed").files[0].file_name,
            ModStatus.ENABLED,
        )

    # Verify all symlinks exist
    assert len(deployed_links) > 0
    for link in deployed_links:
        assert link.is_symlink() and link.exists()

    # Disable and undeploy mods
    for mod in test_mods:
        disable_mod(
            mod_dir=staged_dirs[mod.mod_id],
            deployment_root=game_dir,
            plugin=plugin,
        )
        db_mgr.update_local_file_status(
            "testgame",
            mod.get_revision("installed").files[0].file_name,
            ModStatus.DISABLED,
        )

    # Verify symlinks are removed
    for link in deployed_links:
        assert not link.exists()


def test_batch_conflict_detection(batch_env, monkeypatch) -> None:
    """Verify conflict detection accurately identifies multi-mod file collisions."""
    parent_1 = _fixture_uid("8001")
    parent_2 = _fixture_uid("8002")
    conflict_svc: ConflictService = batch_env["conflict_svc"]
    plugin: SyntheticGamePlugin = batch_env["plugin"]
    staging_dir: Path = batch_env["staging_dir"]
    game_dir: Path = batch_env["game_dir"]
    db_mgr: DatabaseManager = batch_env["db_mgr"]
    _arrange_identity(db_mgr, parent_1, "testgame", "8001")
    _arrange_identity(db_mgr, parent_2, "testgame", "8002")

    monkeypatch.setattr(
        plugin_registry, "find_plugin", lambda d: plugin if d == "testgame" else None
    )

    stage_dirs: dict[str, Path] = {}
    collision_path = "archive/pc/mod/shared_texture.archive"
    for mod_uid in (parent_1, parent_2):
        mod_staging = staging_dir / f"TextureMod_{mod_uid}"
        mod_staging.mkdir(parents=True)
        stage_dirs[mod_uid] = mod_staging
        dest = mod_staging / collision_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(f"content from {mod_uid}")
        stage_mod(mod_staging, game_dir, plugin)
        db_mgr.save_local_file("testgame", mod_uid, f"tex_{mod_uid}.zip", ModStatus.ENABLED)

    def _mock_staging(game, mid, title="", staging_index=None, file_name=None):
        return stage_dirs[mid]

    monkeypatch.setattr(
        "dunamodmanager.core.staging.get_mod_staging_dir",
        _mock_staging,
    )

    local_mods = [
        {
            "mod_uid": parent_1,
            "title": "TextureMod_8001",
            "active_file_name": "tex_8001.zip",
            "active_status": ModStatus.ENABLED,
        },
        {
            "mod_uid": parent_2,
            "title": "TextureMod_8002",
            "active_file_name": "tex_8002.zip",
            "active_status": ModStatus.ENABLED,
        },
    ]

    report = conflict_svc.scan_for_collisions("testgame", local_mods=local_mods)
    assert len(report.physical_collisions) > 0
    assert any("shared_texture.archive" in c.rel_path for c in report.physical_collisions)


def test_batch_dependency_dag_resolution(batch_env) -> None:
    """Verify dependency graph builds directed edges and resolves hierarchies."""
    parent_1 = _fixture_uid("102")
    parent_2 = _fixture_uid("103")
    parent_3 = _fixture_uid("101")
    db_mgr: DatabaseManager = batch_env["db_mgr"]
    _arrange_identity(db_mgr, parent_1, "testgame", "102")
    _arrange_identity(db_mgr, parent_2, "testgame", "103")
    _arrange_identity(db_mgr, parent_3, "testgame", "101")

    local_mods = []
    # Mod 1 is root framework; Mod 2 depends on 1; Mod 3 depends on 2
    for mid, mname in ((parent_3, "Framework"), (parent_1, "ScriptExtension"), (parent_2, "UI")):
        db_mgr.save_mod_metadata("testgame", mid, {"name": mname, "version": "1.0.0"})
        db_mgr.save_local_file("testgame", mid, f"{mname}.zip", ModStatus.ENABLED)
        local_mods.append({"mod_uid": mid, "title": mname, "status": ModStatus.ENABLED})

    db_mgr.save_mod_requirements(
        "testgame",
        parent_1,
        [{"req_mod_uid": parent_3, "req_mod_name": "Framework", "is_external": False}],
        [],
    )
    db_mgr.save_mod_requirements(
        "testgame",
        parent_2,
        [{"req_mod_uid": parent_1, "req_mod_name": "ScriptExtension", "is_external": False}],
        [],
    )

    builder = GraphBuilder(db=db_mgr, get_local_mods_fn=lambda _: local_mods)
    graph = builder.get_library_dependency_graph("testgame")
    assert len(graph["nodes"]) >= 3
    assert len(graph["edges"]) >= 2

    # Verify edge connectivity (dependents point to prerequisites)
    edge_pairs = [(e["source"], e["target"]) for e in graph["edges"]]
    assert any(s == parent_1 and t == parent_3 for s, t in edge_pairs)
    assert any(s == parent_2 and t == parent_1 for s, t in edge_pairs)


def test_batch_tags_operations(batch_env) -> None:
    """Verify batch creation, bulk assignment, and removal of user tags."""
    tags_repo: TagsRepository = batch_env["tags_repo"]

    tag_id = tags_repo.create_tag("testgame", "BatchCategory", description="Group test")
    mod_uids = [_mod_identity(batch_env["db_mgr"], "testgame", str(raw)) for raw in range(901, 906)]

    # Bulk assign
    tags_repo.add_mod_tags_batch("testgame", mod_uids, tag_id)
    all_assigned = tags_repo.get_all_mod_tags_for_game("testgame")
    assert len(all_assigned) == len(mod_uids)
    for mid in mod_uids:
        assert any(t["tag_id"] == tag_id for t in all_assigned.get(mid, []))

    # Bulk remove
    tags_repo.remove_mod_tags_batch("testgame", mod_uids, tag_id)
    cleared = tags_repo.get_all_mod_tags_for_game("testgame")
    assert not any(mid in cleared for mid in mod_uids)


def test_enable_mods_batch_preserves_head_and_tail_prefixes(
    batch_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that enable_mods_batch preserves HEAD and TAIL prefixes."""
    profile_id = "default"
    db_mgr: DatabaseManager = batch_env["db_mgr"]
    game_dir: Path = batch_env["game_dir"]
    staging_dir: Path = batch_env["staging_dir"]

    # Configure plugin with prefix rename
    deploy_cfg = DeployOrderConfig(
        enabled=True,
        strategy="prefix_rename",
        rule="last_wins",
        target_patterns=["mods/*.pak"],
        prefix_format="{index:04d}_",
        step_size=10,
    )
    plugin = BaseGamePlugin(
        game_id="testgame",
        domain_name="testgame",
        display_name="Test Game",
        deployment_root=game_dir,
        deployment_rules=[DeploymentRule(pattern="**", strategy="symlink")],
        deploy_order=deploy_cfg,
    )
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda g: plugin)
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda g: plugin)

    # Set up staging for 3 mods
    staging_game = staging_dir / "testgame"
    staging_game.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "get_game_staging_dir", lambda g: staging_game)

    mods_data = [
        ("1", "ModHead", "head.zip", DeployOrderTier.HEAD, 1, 100),
        ("2", "ModBody", "body.zip", DeployOrderTier.BODY, 1, 1000),
        ("3", "ModTail", "tail.zip", DeployOrderTier.TAIL, 1, 9000),
    ]

    mods_data = [
        (_mod_identity(db_mgr, "testgame", mid), title, fname, tier, tidx, oidx)
        for mid, title, fname, tier, tidx, oidx in mods_data
    ]
    items = []
    for mid, title, fname, tier, tidx, oidx in mods_data:
        mdir = staging_game / f"{title}_{mid}"
        (mdir / "mods").mkdir(parents=True, exist_ok=True)
        (mdir / "mods" / f"{title}.pak").write_text(f"content_{title}", encoding="utf-8")
        (mdir / ".dmm_staged").write_text(fname, encoding="utf-8")
        db_mgr.save_local_file(
            "testgame",
            mid,
            fname,
            status=ModStatus.STAGED,
        )
        items.append({"mod_uid": mid, "title": title, "file_name": fname})

    # Save orders into default profile
    db_mgr.profiles.ensure_default_profile("testgame")
    db_mgr.deploy_order.set_batch_mod_orders(
        "testgame",
        profile_id,
        [(mid, tier, tidx, oidx) for mid, _, _, tier, tidx, oidx in mods_data],
    )

    mod_svc = ModService(db_mgr)
    batch_svc = BatchModService(mod_service=mod_svc)

    res = batch_svc.enable_mods_batch("testgame", items)
    assert len(res.successful) == 3
    assert len(res.failed) == 0

    # Verify deployed files in game_dir
    head_file = game_dir / "mods" / "0100_ModHead.pak"
    body_file = game_dir / "mods" / "ModBody.pak"
    tail_file = game_dir / "mods" / "~9000_ModTail.pak"

    assert head_file.is_symlink() and head_file.resolve().exists()
    assert body_file.is_symlink() and body_file.resolve().exists()
    assert tail_file.is_symlink() and tail_file.resolve().exists()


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
