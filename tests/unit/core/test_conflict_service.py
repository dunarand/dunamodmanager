"""Unit tests for ConflictService: collision classification, DAG resolution,
and supersede checking.
"""

import gc
import weakref
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.events import EventBus, ProfileActivated
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import (
    DeploymentManifest,
    DeploymentRecord,
    DeployOrderConfig,
)
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.conflict_service import (
    CollisionType,
    ConflictService,
)
from tests.unit.identity_support import seed_identity


def test_conflict_context_unsubscribes_when_the_operation_raises(monkeypatch):
    bus = EventBus()
    monkeypatch.setattr("dunamodmanager.core.services.conflict_service.event_bus", bus)
    activation = MagicMock()
    event = ProfileActivated("test_game", "other-profile")
    with pytest.raises(RuntimeError, match="operation failed"), ConflictService(None) as service:
        monkeypatch.setattr(service, "_on_profile_activated", activation)
        bus.publish(event)
        raise RuntimeError("operation failed")

    bus.publish(event)
    activation.assert_called_once_with(event)
    service.close()


def test_abandoned_conflict_service_removes_its_subscription(monkeypatch):
    bus = EventBus()
    unsubscribed = MagicMock(wraps=bus.unsubscribe)
    monkeypatch.setattr(bus, "unsubscribe", unsubscribed)
    monkeypatch.setattr("dunamodmanager.core.services.conflict_service.event_bus", bus)

    service = ConflictService(None)
    ref = weakref.ref(service)
    del service
    if ref() is not None:
        for gen in (0, 1, 2):
            gc.collect(gen)
            if ref() is None:
                break

    assert ref() is None
    unsubscribed.assert_called_once()
    assert unsubscribed.call_args.args[0] is ProfileActivated


@pytest.fixture
def temp_env(isolated_db, tmp_path: Path):
    db = isolated_db
    game_domain = "test_game"
    profile_id = "default"
    for uid in [
        "153ecf59-97ac-5c42-9fa9-29638db9b038",
        "26434c48-2304-57b7-9f3a-5b7d3dc85fbd",
        "2c5c693b-4f34-5055-8fc2-821d3e072cb0",
        "2df141d1-4517-5148-8259-ba73a581f972",
        "3238d760-078c-506e-872d-5e4a22fab35c",
        "33f71111-8876-55e2-895c-521dce7eb1b6",
        "40689e5a-7d46-5d47-8d0a-054b57c8de99",
        "4e393b32-8d39-59d9-af99-1afd8007d080",
        "4ea76f38-6721-5363-9a1c-4a94e04ffdc9",
        "592fb159-6f0c-5700-8700-4f28d2ff7baf",
        "61ffe138-8d96-571f-91bf-ca3f13f378d6",
        "6dcf3a00-ca67-5330-b45d-a0288305979e",
        "71a5c5c7-bd45-5775-ad0c-3240ab3a5204",
        "71b95046-ef28-52af-8368-b0b06a9fc459",
        "7611bb1f-8a6a-56b7-aea3-9195dcd2ba40",
        "8d5699c8-8534-5c29-9f9f-17eb2662aae8",
        "9843189b-edb8-51dc-be40-602089fb1754",
        "a1b65669-75ed-522b-8ac5-91fa2fe4a90d",
        "c2408a40-9ab7-5be3-a727-eee836d96fe0",
        "caabb8d5-2e7d-5b6f-802a-2091e2c87f20",
        "ec315445-b95c-5fc3-ae13-0bb26c6e3cdf",
        "f2f48260-7aa4-526e-bb3d-3ac25d1bee50",
        "ff03c1f3-f448-5b0a-9c7d-a85e1760d108",
    ]:
        seed_identity(db, uid, game_domain)
    db.profiles.ensure_default_profile(game_domain)

    # Set up dummy mock plugin
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=tmp_path / "game",
        staging_root=tmp_path / "staging",
    )
    plugin.deploy_order = DeployOrderConfig(
        enabled=True,
        strategy="prefix_rename",
        rule="last_wins",
        target_patterns=["archive/pc/mod/*.archive"],
        prefix_format="{index:04d}_",
        step_size=10,
    )

    staging_dir = tmp_path / "staging" / "Test Game"
    staging_dir.mkdir(parents=True, exist_ok=True)
    (tmp_path / "game").mkdir(parents=True, exist_ok=True)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(plugin_registry, "find_plugin", lambda d: plugin if d == game_domain else None)
        yield {
            "db": db,
            "plugin": plugin,
            "tmp_path": tmp_path,
            "staging_dir": staging_dir,
            "game_dir": tmp_path / "game",
            "game_domain": game_domain,
            "profile_id": profile_id,
        }


def test_resolve_winner_dag(temp_env):
    db: DatabaseManager = temp_env["db"]
    game_id = temp_env["game_domain"]
    profile_id = temp_env["profile_id"]
    service = ConflictService(db)

    # Empty and single
    assert service.resolve_winner([], game_id, profile_id) is None
    assert (
        service.resolve_winner(["2df141d1-4517-5148-8259-ba73a581f972"], game_id, profile_id)
        == "2df141d1-4517-5148-8259-ba73a581f972"
    )

    # Unresolved between 2 competitors
    assert (
        service.resolve_winner(
            ["2df141d1-4517-5148-8259-ba73a581f972", "c2408a40-9ab7-5be3-a727-eee836d96fe0"],
            game_id,
            profile_id,
        )
        is None
    )

    # Set overwrite rule: A > B
    db.overwrites.set_mod_overwrite(
        game_id,
        profile_id,
        "2df141d1-4517-5148-8259-ba73a581f972",
        "c2408a40-9ab7-5be3-a727-eee836d96fe0",
    )
    assert (
        service.resolve_winner(
            ["2df141d1-4517-5148-8259-ba73a581f972", "c2408a40-9ab7-5be3-a727-eee836d96fe0"],
            game_id,
            profile_id,
        )
        == "2df141d1-4517-5148-8259-ba73a581f972"
    )
    assert (
        service.resolve_winner(
            ["c2408a40-9ab7-5be3-a727-eee836d96fe0", "2df141d1-4517-5148-8259-ba73a581f972"],
            game_id,
            profile_id,
        )
        == "2df141d1-4517-5148-8259-ba73a581f972"
    )

    # Dict format compatibility
    mods_dict = [
        {"mod_uid": "c2408a40-9ab7-5be3-a727-eee836d96fe0"},
        {"mod_uid": "2df141d1-4517-5148-8259-ba73a581f972"},
    ]
    assert (
        service.resolve_winner(mods_dict, game_id, profile_id)
        == "2df141d1-4517-5148-8259-ba73a581f972"
    )

    # Transitive chain: A > B > C
    db.overwrites.set_mod_overwrite(
        game_id,
        profile_id,
        "c2408a40-9ab7-5be3-a727-eee836d96fe0",
        "71b95046-ef28-52af-8368-b0b06a9fc459",
    )
    assert (
        service.resolve_winner(
            [
                "71b95046-ef28-52af-8368-b0b06a9fc459",
                "2df141d1-4517-5148-8259-ba73a581f972",
                "c2408a40-9ab7-5be3-a727-eee836d96fe0",
            ],
            game_id,
            profile_id,
        )
        == "2df141d1-4517-5148-8259-ba73a581f972"
    )
    assert (
        service.resolve_winner(
            ["c2408a40-9ab7-5be3-a727-eee836d96fe0", "71b95046-ef28-52af-8368-b0b06a9fc459"],
            game_id,
            profile_id,
        )
        == "c2408a40-9ab7-5be3-a727-eee836d96fe0"
    )

    # Incomplete chain: A > B, but D is unrelated
    assert (
        service.resolve_winner(
            [
                "2df141d1-4517-5148-8259-ba73a581f972",
                "c2408a40-9ab7-5be3-a727-eee836d96fe0",
                "caabb8d5-2e7d-5b6f-802a-2091e2c87f20",
            ],
            game_id,
            profile_id,
        )
        is None
    )


def test_collision_classification_physical(temp_env, monkeypatch):
    db: DatabaseManager = temp_env["db"]
    game_id = temp_env["game_domain"]
    profile_id = temp_env["profile_id"]
    service = ConflictService(db)

    # Create 2 staging directories with manifests providing the same physical path
    stage_a = temp_env["staging_dir"] / "2df141d1-4517-5148-8259-ba73a581f972"
    stage_a.mkdir(parents=True, exist_ok=True)
    manifest_a = DeploymentManifest(
        mod_uid="2df141d1-4517-5148-8259-ba73a581f972",
        file_name="mod_a.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="mods/scripts/SampleFramework/SampleFramework.script",
                strategy="symlink",
                source_rel_path="mods/scripts/SampleFramework/SampleFramework.script",
                sha256="hash_a",
            )
        ],
    )
    manifest_a.save(stage_a / ".dmm_manifest.json")

    stage_b = temp_env["staging_dir"] / "c2408a40-9ab7-5be3-a727-eee836d96fe0"
    stage_b.mkdir(parents=True, exist_ok=True)
    manifest_b = DeploymentManifest(
        mod_uid="c2408a40-9ab7-5be3-a727-eee836d96fe0",
        file_name="mod_b.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="mods/scripts/SampleFramework/SampleFramework.script",
                strategy="symlink",
                source_rel_path="mods/scripts/SampleFramework/SampleFramework.script",
                sha256="hash_b",
            )
        ],
    )
    manifest_b.save(stage_b / ".dmm_manifest.json")

    local_mods = [
        {
            "mod_uid": "2df141d1-4517-5148-8259-ba73a581f972",
            "title": "Mod A",
            "active_file_name": "mod_a.zip",
            "active_status": ModStatus.ENABLED,
        },
        {
            "mod_uid": "c2408a40-9ab7-5be3-a727-eee836d96fe0",
            "title": "Mod B",
            "active_file_name": "mod_b.zip",
            "active_status": ModStatus.ENABLED,
        },
    ]

    # Monkeypatch get_mod_staging_dir to return stage_a and stage_b
    def mock_get_staging_dir(game, mid, title="", staging_index=None, file_name=None):
        if mid == "2df141d1-4517-5148-8259-ba73a581f972":
            return stage_a
        return stage_b

    monkeypatch.setattr("dunamodmanager.core.staging.get_mod_staging_dir", mock_get_staging_dir)

    # 1. Unresolved physical collision
    report = service.scan_for_collisions(game_id, profile_id, local_mods=local_mods)
    assert len(report.physical_collisions) == 1
    assert len(report.order_collisions) == 0
    assert len(report.variant_collisions) == 0

    col = report.physical_collisions[0]
    assert col.collision_type == CollisionType.PHYSICAL
    assert col.rel_path == "mods/scripts/SampleFramework/SampleFramework.script"
    assert set(col.competing_selectors) == {
        "2df141d1-4517-5148-8259-ba73a581f972",
        "c2408a40-9ab7-5be3-a727-eee836d96fe0",
    }
    assert col.winning_selector is None
    assert col.is_resolved is False
    assert report.is_healthy is False
    assert report.unresolved_physical_count == 1

    # 2. Resolve via overwrite rule: A > B
    db.overwrites.set_mod_overwrite(
        game_id,
        profile_id,
        "2df141d1-4517-5148-8259-ba73a581f972",
        "c2408a40-9ab7-5be3-a727-eee836d96fe0",
    )
    report_resolved = service.scan_for_collisions(game_id, profile_id, local_mods=local_mods)
    col_resolved = report_resolved.physical_collisions[0]
    assert col_resolved.winning_selector == "2df141d1-4517-5148-8259-ba73a581f972"
    assert col_resolved.is_resolved is True
    assert report_resolved.is_healthy is True
    assert report_resolved.unresolved_physical_count == 0


def test_collision_classification_load_order(temp_env, monkeypatch):
    db: DatabaseManager = temp_env["db"]
    game_id = temp_env["game_domain"]
    profile_id = temp_env["profile_id"]
    service = ConflictService(db)

    # Create 2 mods with orderable archive paths
    stage_1 = temp_env["staging_dir"] / "7611bb1f-8a6a-56b7-aea3-9195dcd2ba40"
    stage_1.mkdir(parents=True, exist_ok=True)
    manifest_1 = DeploymentManifest(
        mod_uid="7611bb1f-8a6a-56b7-aea3-9195dcd2ba40",
        file_name="mod_1.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="archive/pc/mod/mod.archive",
                strategy="symlink",
                source_rel_path="archive/pc/mod/mod.archive",
                sha256="hash_1",
            )
        ],
    )
    manifest_1.save(stage_1 / ".dmm_manifest.json")

    stage_2 = temp_env["staging_dir"] / "40689e5a-7d46-5d47-8d0a-054b57c8de99"
    stage_2.mkdir(parents=True, exist_ok=True)
    manifest_2 = DeploymentManifest(
        mod_uid="40689e5a-7d46-5d47-8d0a-054b57c8de99",
        file_name="mod_2.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="archive/pc/mod/mod.archive",
                strategy="symlink",
                source_rel_path="archive/pc/mod/mod.archive",
                sha256="hash_2",
            )
        ],
    )
    manifest_2.save(stage_2 / ".dmm_manifest.json")

    # Set deploy order indexes
    db.deploy_order.set_mod_order(game_id, profile_id, "7611bb1f-8a6a-56b7-aea3-9195dcd2ba40", 10)
    db.deploy_order.set_mod_order(game_id, profile_id, "40689e5a-7d46-5d47-8d0a-054b57c8de99", 20)

    local_mods = [
        {
            "mod_uid": "7611bb1f-8a6a-56b7-aea3-9195dcd2ba40",
            "title": "Mod 1",
            "active_file_name": "mod_1.zip",
            "active_status": ModStatus.ENABLED,
        },
        {
            "mod_uid": "40689e5a-7d46-5d47-8d0a-054b57c8de99",
            "title": "Mod 2",
            "active_file_name": "mod_2.zip",
            "active_status": ModStatus.ENABLED,
        },
    ]

    monkeypatch.setattr(
        "dunamodmanager.core.staging.get_mod_staging_dir",
        lambda g, mid, *args, **kwargs: (
            stage_1 if mid == "7611bb1f-8a6a-56b7-aea3-9195dcd2ba40" else stage_2
        ),
    )

    report = service.scan_for_collisions(game_id, profile_id, local_mods=local_mods)
    assert len(report.order_collisions) == 1
    assert len(report.physical_collisions) == 0

    col = report.order_collisions[0]
    assert col.collision_type == CollisionType.LOAD_ORDER
    # "last_wins" rule -> mod_2 with index 20 wins
    assert col.winning_selector == "40689e5a-7d46-5d47-8d0a-054b57c8de99"
    assert col.is_resolved is True


def test_collision_classification_variant(temp_env, monkeypatch):
    db: DatabaseManager = temp_env["db"]
    game_id = temp_env["game_domain"]
    profile_id = temp_env["profile_id"]
    service = ConflictService(db)

    # 2 active sub-folders of the SAME mod_uid staging the same file with different content
    stage_base = temp_env["staging_dir"] / "mod_base"
    stage_base.mkdir(parents=True, exist_ok=True)
    manifest_base = DeploymentManifest(
        mod_uid="ff03c1f3-f448-5b0a-9c7d-a85e1760d108",
        file_name="base.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="r6/tweaks/variant.yaml",
                strategy="symlink",
                source_rel_path="r6/tweaks/variant.yaml",
                sha256="sha_base",
            )
        ],
    )
    manifest_base.save(stage_base / ".dmm_manifest.json")

    stage_ex = temp_env["staging_dir"] / "mod_ex"
    stage_ex.mkdir(parents=True, exist_ok=True)
    manifest_ex = DeploymentManifest(
        mod_uid="ff03c1f3-f448-5b0a-9c7d-a85e1760d108",
        file_name="ex.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="r6/tweaks/variant.yaml",
                strategy="symlink",
                source_rel_path="r6/tweaks/variant.yaml",
                sha256="sha_ex",
            )
        ],
    )
    manifest_ex.save(stage_ex / ".dmm_manifest.json")

    local_mods = [
        {
            "mod_uid": "ff03c1f3-f448-5b0a-9c7d-a85e1760d108",
            "title": "Base Variant",
            "active_file_name": "base.zip",
            "active_status": ModStatus.ENABLED,
        },
        {
            "mod_uid": "ff03c1f3-f448-5b0a-9c7d-a85e1760d108",
            "title": "EX Variant",
            "active_file_name": "ex.zip",
            "active_status": ModStatus.ENABLED,
        },
    ]

    monkeypatch.setattr(
        "dunamodmanager.core.staging.get_mod_staging_dir",
        lambda g, mid, title="", file_name=None, *args, **kwargs: (
            stage_base if file_name == "base.zip" or "Base" in title else stage_ex
        ),
    )

    report = service.scan_for_collisions(game_id, profile_id, local_mods=local_mods)
    assert len(report.variant_collisions) == 1
    assert len(report.physical_collisions) == 0

    col = report.variant_collisions[0]
    assert col.collision_type == CollisionType.VARIANT
    assert col.rel_path == "r6/tweaks/variant.yaml"
    assert col.is_resolved is False
    assert report.is_healthy is False


def test_is_path_superseded(temp_env, monkeypatch):
    db: DatabaseManager = temp_env["db"]
    game_id = temp_env["game_domain"]
    profile_id = temp_env["profile_id"]
    service = ConflictService(db)

    # Staging dirs
    stage_dom = temp_env["staging_dir"] / "26434c48-2304-57b7-9f3a-5b7d3dc85fbd"
    stage_dom.mkdir(parents=True, exist_ok=True)
    dom_file = stage_dom / "r6/scripts/target.reds"
    dom_file.parent.mkdir(parents=True, exist_ok=True)
    dom_file.write_text("dominant code", encoding="utf-8")

    stage_sub = temp_env["staging_dir"] / "4ea76f38-6721-5363-9a1c-4a94e04ffdc9"
    stage_sub.mkdir(parents=True, exist_ok=True)
    sub_file = stage_sub / "r6/scripts/target.reds"
    sub_file.parent.mkdir(parents=True, exist_ok=True)
    sub_file.write_text("subordinate code", encoding="utf-8")

    # Deployed file in game dir matching dominant mod
    deployed_file = temp_env["game_dir"] / "r6/scripts/target.reds"
    deployed_file.parent.mkdir(parents=True, exist_ok=True)
    deployed_file.symlink_to(dom_file.resolve())

    # Set overwrite rule: dom > sub
    db.overwrites.set_mod_overwrite(
        game_id,
        profile_id,
        "26434c48-2304-57b7-9f3a-5b7d3dc85fbd",
        "4ea76f38-6721-5363-9a1c-4a94e04ffdc9",
    )

    local_mods = [
        {
            "mod_uid": "26434c48-2304-57b7-9f3a-5b7d3dc85fbd",
            "title": "Dominant Mod",
            "active_file_name": "dom.zip",
            "active_status": ModStatus.ENABLED,
        },
        {
            "mod_uid": "4ea76f38-6721-5363-9a1c-4a94e04ffdc9",
            "title": "Subordinate Mod",
            "active_file_name": "sub.zip",
            "active_status": ModStatus.ENABLED,
        },
    ]

    monkeypatch.setattr(
        "dunamodmanager.core.staging.get_mod_staging_dir",
        lambda g, mid, *args, **kwargs: (
            stage_dom if mid == "26434c48-2304-57b7-9f3a-5b7d3dc85fbd" else stage_sub
        ),
    )
    monkeypatch.setattr(service, "_get_active_mods", lambda g, p: local_mods)

    # Subordinate file is superseded because active dominant mod deployed its version
    assert (
        service.is_path_superseded(
            game_domain=game_id,
            profile_id=profile_id,
            mod_uid="4ea76f38-6721-5363-9a1c-4a94e04ffdc9",
            rel_path="r6/scripts/target.reds",
            actual_deployed_path=deployed_file,
        )
        is True
    )

    # If deployed file is corrupted / points elsewhere
    corrupt_file = temp_env["game_dir"] / "r6/scripts/corrupt.reds"
    corrupt_file.write_text("corrupted", encoding="utf-8")
    assert (
        service.is_path_superseded(
            game_domain=game_id,
            profile_id=profile_id,
            mod_uid="4ea76f38-6721-5363-9a1c-4a94e04ffdc9",
            rel_path="r6/scripts/target.reds",
            actual_deployed_path=corrupt_file,
        )
        is False
    )

    # Dominant file itself is NOT superseded
    assert (
        service.is_path_superseded(
            game_domain=game_id,
            profile_id=profile_id,
            mod_uid="26434c48-2304-57b7-9f3a-5b7d3dc85fbd",
            rel_path="r6/scripts/target.reds",
            actual_deployed_path=deployed_file,
        )
        is False
    )


def test_get_active_providers_for_path(temp_env, monkeypatch):
    db: DatabaseManager = temp_env["db"]
    game_id = temp_env["game_domain"]
    profile_id = temp_env["profile_id"]
    service = ConflictService(db)

    stage_a = temp_env["staging_dir"] / "2df141d1-4517-5148-8259-ba73a581f972"
    stage_a.mkdir(parents=True, exist_ok=True)
    (stage_a / "r6/scripts/foo.reds").parent.mkdir(parents=True, exist_ok=True)
    (stage_a / "r6/scripts/foo.reds").write_text("code A", encoding="utf-8")

    stage_b = temp_env["staging_dir"] / "c2408a40-9ab7-5be3-a727-eee836d96fe0"
    stage_b.mkdir(parents=True, exist_ok=True)
    (stage_b / "r6/scripts/foo.reds").parent.mkdir(parents=True, exist_ok=True)
    (stage_b / "r6/scripts/foo.reds").write_text("code B", encoding="utf-8")

    local_mods = [
        {
            "mod_uid": "2df141d1-4517-5148-8259-ba73a581f972",
            "title": "Mod A",
            "active_file_name": "a.zip",
            "active_status": ModStatus.ENABLED,
        },
        {
            "mod_uid": "c2408a40-9ab7-5be3-a727-eee836d96fe0",
            "title": "Mod B",
            "active_file_name": "b.zip",
            "active_status": ModStatus.ENABLED,
        },
    ]

    monkeypatch.setattr(
        "dunamodmanager.core.staging.get_mod_staging_dir",
        lambda g, mid, *args, **kwargs: (
            stage_a if mid == "2df141d1-4517-5148-8259-ba73a581f972" else stage_b
        ),
    )
    monkeypatch.setattr(service, "_get_active_mods", lambda g, p: local_mods)

    providers = service.get_active_providers_for_path(
        game_name=game_id,
        rel_path="r6/scripts/foo.reds",
        exclude_mod_uid="2df141d1-4517-5148-8259-ba73a581f972",
        profile_id=profile_id,
    )
    assert len(providers) == 1
    assert providers[0]["mod_uid"] == "c2408a40-9ab7-5be3-a727-eee836d96fe0"
    assert providers[0]["source_rel_path"] == "r6/scripts/foo.reds"


def test_conflict_service_active_providers_cache_and_clear(temp_env, monkeypatch):
    """Verify get_active_providers_for_path caches path index and clear_cache invalidates it."""
    db: DatabaseManager = temp_env["db"]
    game_id = temp_env["game_domain"]
    profile_id = temp_env["profile_id"]
    service = ConflictService(db)

    stage_a = temp_env["staging_dir"] / "2df141d1-4517-5148-8259-ba73a581f972"
    stage_a.mkdir(parents=True, exist_ok=True)
    (stage_a / "r6/scripts/foo.reds").parent.mkdir(parents=True, exist_ok=True)
    (stage_a / "r6/scripts/foo.reds").write_text("code A", encoding="utf-8")

    local_mods = [
        {
            "mod_uid": "2df141d1-4517-5148-8259-ba73a581f972",
            "title": "Mod A",
            "active_file_name": "a.zip",
            "active_status": ModStatus.ENABLED,
        },
    ]

    called = 0

    def mock_get_active(g, p):
        nonlocal called
        called += 1
        return local_mods

    monkeypatch.setattr(
        "dunamodmanager.core.staging.get_mod_staging_dir",
        lambda g, mid, *args, **kwargs: stage_a,
    )
    monkeypatch.setattr(service, "_get_active_mods", mock_get_active)

    # First call: populates cache
    p1 = service.get_active_providers_for_path(
        game_id, "r6/scripts/foo.reds", profile_id=profile_id
    )
    assert len(p1) == 1
    assert called == 1

    # Second call for another path: reuses cache without re-querying active mods
    p2 = service.get_active_providers_for_path(
        game_id, "r6/scripts/bar.reds", profile_id=profile_id
    )
    assert len(p2) == 0
    assert called == 1

    # Clear cache
    service.clear_cache()
    p3 = service.get_active_providers_for_path(
        game_id, "r6/scripts/foo.reds", profile_id=profile_id
    )
    assert len(p3) == 1
    assert called == 2


def test_conflict_service_manifest_mtime_cache_and_invalidation(temp_env):
    """Verify ConflictService caches manifests by mtime and invalidates appropriately."""
    import os
    import time

    from dunamodmanager.core.plugins.models import DeploymentManifest, DeploymentRecord

    db: DatabaseManager = temp_env["db"]
    service = ConflictService(db)

    manifest_path = (
        temp_env["staging_dir"] / "153ecf59-97ac-5c42-9fa9-29638db9b038" / ".dmm_manifest.json"
    )
    manifest_path.parent.mkdir(parents=True, exist_ok=True)

    manifest_v1 = DeploymentManifest(
        mod_uid="153ecf59-97ac-5c42-9fa9-29638db9b038",
        file_name="mod_x.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="bin/x64/test.dll",
                strategy="symlink",
                source_rel_path="bin/x64/test.dll",
            )
        ],
    )
    manifest_v1.save(manifest_path)

    # 1. Cold load: reads from disk and populates cache
    loaded_1 = service.get_manifest(manifest_path)
    assert loaded_1 is not None
    assert loaded_1.mod_uid == "153ecf59-97ac-5c42-9fa9-29638db9b038"
    assert len(loaded_1.deployed_files) == 1

    # 2. Warm load: returns cached manifest instance without reloading
    loaded_2 = service.get_manifest(manifest_path)
    assert loaded_2 is loaded_1

    # 3. Modify manifest with different mtime
    manifest_v2 = DeploymentManifest(
        mod_uid="153ecf59-97ac-5c42-9fa9-29638db9b038",
        file_name="mod_x_v2.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="bin/x64/test.dll",
                strategy="symlink",
                source_rel_path="bin/x64/test.dll",
            ),
            DeploymentRecord(
                rel_path="bin/x64/extra.dll",
                strategy="symlink",
                source_rel_path="bin/x64/extra.dll",
            ),
        ],
    )
    manifest_v2.save(manifest_path)
    new_mtime = time.time() + 2.0
    os.utime(manifest_path, (new_mtime, new_mtime))

    loaded_3 = service.get_manifest(manifest_path)
    assert loaded_3 is not None
    assert loaded_3 is not loaded_1
    assert len(loaded_3.deployed_files) == 2

    # 4. Invalidation / unlinking
    manifest_path.unlink()
    loaded_4 = service.get_manifest(manifest_path)
    assert loaded_4 is None

    # 5. Clear manifest cache
    service.cache_manifest(manifest_path, manifest_v1)
    service.clear_cache(clear_manifests=True)
    assert len(service._manifest_cache) == 0


def test_mods_repository_and_manager_get_mod_title(temp_env):
    """Test get_mod_title resolves from metadata, summaries, and fallback."""
    db: DatabaseManager = temp_env["db"]
    game_id = temp_env["game_domain"]

    # 1. No metadata or summaries -> returns None
    assert db.mods.get_mod_title(game_id, "33f71111-8876-55e2-895c-521dce7eb1b6") is None
    assert db.get_mod_title(game_id, "33f71111-8876-55e2-895c-521dce7eb1b6") is None

    # 2. Metadata present
    db.save_mod_metadata(
        game_id, "6dcf3a00-ca67-5330-b45d-a0288305979e", {"name": "Test Mod Title 100"}
    )
    assert (
        db.mods.get_mod_title(game_id, "6dcf3a00-ca67-5330-b45d-a0288305979e")
        == "Test Mod Title 100"
    )
    assert db.get_mod_title(game_id, "6dcf3a00-ca67-5330-b45d-a0288305979e") == "Test Mod Title 100"


def test_get_active_mods_db_fastpath(temp_env):
    """Verify _get_active_mods queries DB directly without calling manager.get_local_mods."""
    db: DatabaseManager = temp_env["db"]
    game_id = temp_env["game_domain"]
    profile_id = temp_env["profile_id"]

    # Insert an enabled mod in local_files
    with db.conn_mgr.get_connection() as conn:
        conn.execute(
            """
            INSERT INTO local_files (game_id, mod_uid, file_name, status)
            VALUES (?, ?, ?, ?)
            """,
            (game_id, "61ffe138-8d96-571f-91bf-ca3f13f378d6", "active.zip", "Enabled"),
        )
        conn.execute(
            """
            INSERT INTO mod_metadata (game_id, mod_uid, name)
            VALUES (?, ?, ?)
            """,
            (game_id, "61ffe138-8d96-571f-91bf-ca3f13f378d6", "Active Mod"),
        )

    mock_manager = MagicMock()
    service = ConflictService(db, manager=mock_manager)

    active = service._get_active_mods(game_id, profile_id)
    assert len(active) == 1
    assert active[0]["mod_uid"] == "61ffe138-8d96-571f-91bf-ca3f13f378d6"
    assert active[0]["title"] == "Active Mod"
    # Ensure manager.get_local_mods was NOT called (zero disk scan)
    mock_manager.get_local_mods.assert_not_called()


def test_collision_classification_variant_resolved(temp_env, monkeypatch):
    """Verify intra-mod variant collisions can be resolved via component overwrite rules."""
    db: DatabaseManager = temp_env["db"]
    game_id = temp_env["game_domain"]
    profile_id = temp_env["profile_id"]
    service = ConflictService(db)

    stage_base = temp_env["staging_dir"] / "mod_base"
    stage_base.mkdir(parents=True, exist_ok=True)
    manifest_base = DeploymentManifest(
        mod_uid="ff03c1f3-f448-5b0a-9c7d-a85e1760d108",
        file_name="base.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="r6/tweaks/variant.yaml",
                strategy="symlink",
                source_rel_path="r6/tweaks/variant.yaml",
                sha256="sha_base",
            )
        ],
    )
    manifest_base.save(stage_base / ".dmm_manifest.json")

    stage_ex = temp_env["staging_dir"] / "mod_ex"
    stage_ex.mkdir(parents=True, exist_ok=True)
    manifest_ex = DeploymentManifest(
        mod_uid="ff03c1f3-f448-5b0a-9c7d-a85e1760d108",
        file_name="ex.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="r6/tweaks/variant.yaml",
                strategy="symlink",
                source_rel_path="r6/tweaks/variant.yaml",
                sha256="sha_ex",
            )
        ],
    )
    manifest_ex.save(stage_ex / ".dmm_manifest.json")

    local_mods = [
        {
            "mod_uid": "ff03c1f3-f448-5b0a-9c7d-a85e1760d108",
            "title": "Base Variant",
            "active_file_name": "base.zip",
            "active_status": ModStatus.ENABLED,
        },
        {
            "mod_uid": "ff03c1f3-f448-5b0a-9c7d-a85e1760d108",
            "title": "EX Variant",
            "active_file_name": "ex.zip",
            "active_status": ModStatus.ENABLED,
        },
    ]

    monkeypatch.setattr(
        "dunamodmanager.core.staging.get_mod_staging_dir",
        lambda g, mid, title="", file_name=None, *args, **kwargs: (
            stage_base if file_name == "base.zip" or "Base" in title else stage_ex
        ),
    )

    # Set component overwrite rule: ex > base
    db.overwrites.set_mod_overwrite(
        game_id,
        profile_id,
        "ff03c1f3-f448-5b0a-9c7d-a85e1760d108",
        "ff03c1f3-f448-5b0a-9c7d-a85e1760d108",
        dominant_component="mod_ex",
        subordinate_component="mod_base",
    )

    report = service.scan_for_collisions(game_id, profile_id, local_mods=local_mods)
    assert len(report.variant_collisions) == 1
    col = report.variant_collisions[0]
    assert col.is_resolved is True
    assert col.winning_selector == "ff03c1f3-f448-5b0a-9c7d-a85e1760d108::mod_ex"
    assert report.is_healthy is True


def test_orderable_collision_explicit_overwrite_precedence(temp_env, monkeypatch):
    """Verify explicit overwrite rule takes precedence over load order for orderable archives."""
    db: DatabaseManager = temp_env["db"]
    game_id = temp_env["game_domain"]
    profile_id = temp_env["profile_id"]
    service = ConflictService(db)

    stage_1 = temp_env["staging_dir"] / "7611bb1f-8a6a-56b7-aea3-9195dcd2ba40"
    stage_1.mkdir(parents=True, exist_ok=True)
    manifest_1 = DeploymentManifest(
        mod_uid="7611bb1f-8a6a-56b7-aea3-9195dcd2ba40",
        file_name="mod_1.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="archive/pc/mod/mod.archive",
                strategy="symlink",
                source_rel_path="archive/pc/mod/mod.archive",
                sha256="hash_1",
            )
        ],
    )
    manifest_1.save(stage_1 / ".dmm_manifest.json")

    stage_2 = temp_env["staging_dir"] / "40689e5a-7d46-5d47-8d0a-054b57c8de99"
    stage_2.mkdir(parents=True, exist_ok=True)
    manifest_2 = DeploymentManifest(
        mod_uid="40689e5a-7d46-5d47-8d0a-054b57c8de99",
        file_name="mod_2.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="archive/pc/mod/mod.archive",
                strategy="symlink",
                source_rel_path="archive/pc/mod/mod.archive",
                sha256="hash_2",
            )
        ],
    )
    manifest_2.save(stage_2 / ".dmm_manifest.json")

    # Set deploy order indexes: mod_2 would win under load order
    db.deploy_order.set_mod_order(game_id, profile_id, "7611bb1f-8a6a-56b7-aea3-9195dcd2ba40", 10)
    db.deploy_order.set_mod_order(game_id, profile_id, "40689e5a-7d46-5d47-8d0a-054b57c8de99", 20)

    # Set explicit overwrite rule: mod_1 dominates mod_2
    db.overwrites.set_mod_overwrite(
        game_id,
        profile_id,
        "7611bb1f-8a6a-56b7-aea3-9195dcd2ba40",
        "40689e5a-7d46-5d47-8d0a-054b57c8de99",
    )

    local_mods = [
        {
            "mod_uid": "7611bb1f-8a6a-56b7-aea3-9195dcd2ba40",
            "title": "Mod 1",
            "active_file_name": "mod_1.zip",
            "active_status": ModStatus.ENABLED,
        },
        {
            "mod_uid": "40689e5a-7d46-5d47-8d0a-054b57c8de99",
            "title": "Mod 2",
            "active_file_name": "mod_2.zip",
            "active_status": ModStatus.ENABLED,
        },
    ]

    monkeypatch.setattr(
        "dunamodmanager.core.staging.get_mod_staging_dir",
        lambda g, mid, *args, **kwargs: (
            stage_1 if mid == "7611bb1f-8a6a-56b7-aea3-9195dcd2ba40" else stage_2
        ),
    )

    report = service.scan_for_collisions(game_id, profile_id, local_mods=local_mods)
    assert len(report.physical_collisions) == 1
    assert len(report.order_collisions) == 0
    col = report.physical_collisions[0]
    assert col.is_resolved is True
    assert col.winning_selector == "7611bb1f-8a6a-56b7-aea3-9195dcd2ba40"
    assert report.is_healthy is True


def test_is_path_superseded_component_keys(temp_env, monkeypatch):
    """Verify is_path_superseded resolves component-level overwrite rules."""
    db: DatabaseManager = temp_env["db"]
    game_id = temp_env["game_domain"]
    profile_id = temp_env["profile_id"]
    service = ConflictService(db)

    stage_dom = temp_env["staging_dir"] / "same_mod_color"
    stage_dom.mkdir(parents=True, exist_ok=True)
    dom_file = stage_dom / "archive/pc/mod/color.archive"
    dom_file.parent.mkdir(parents=True, exist_ok=True)
    dom_file.write_text("color pack archive", encoding="utf-8")

    stage_sub = temp_env["staging_dir"] / "same_mod_main"
    stage_sub.mkdir(parents=True, exist_ok=True)
    sub_file = stage_sub / "archive/pc/mod/color.archive"
    sub_file.parent.mkdir(parents=True, exist_ok=True)
    sub_file.write_text("main base archive", encoding="utf-8")

    deployed_file = temp_env["game_dir"] / "archive/pc/mod/color.archive"
    deployed_file.parent.mkdir(parents=True, exist_ok=True)
    deployed_file.symlink_to(dom_file.resolve())

    # Component rule: color pack dominates main file of same mod
    db.overwrites.set_mod_overwrite(
        game_id,
        profile_id,
        "ec315445-b95c-5fc3-ae13-0bb26c6e3cdf",
        "ec315445-b95c-5fc3-ae13-0bb26c6e3cdf",
        dominant_component="same_mod_color",
        subordinate_component="same_mod_main",
    )

    local_mods = [
        {
            "mod_uid": "ec315445-b95c-5fc3-ae13-0bb26c6e3cdf",
            "title": "GT40 Main",
            "active_file_name": "main.zip",
            "active_status": ModStatus.ENABLED,
        },
        {
            "mod_uid": "ec315445-b95c-5fc3-ae13-0bb26c6e3cdf",
            "title": "GT40 Color",
            "active_file_name": "color.zip",
            "active_status": ModStatus.ENABLED,
        },
    ]

    monkeypatch.setattr(service, "_get_active_mods", lambda g, p: local_mods)
    monkeypatch.setattr(
        "dunamodmanager.core.config.config.get_game_staging_dir",
        lambda g: temp_env["staging_dir"],
    )
    monkeypatch.setattr(
        "dunamodmanager.core.staging.get_mod_staging_dir",
        lambda g, mid, title="", file_name=None, *args, **kwargs: (
            stage_dom if "color" in (file_name or "") or "Color" in title else stage_sub
        ),
    )

    # Subordinate package file is superseded
    assert (
        service.is_path_superseded(
            game_domain=game_id,
            profile_id=profile_id,
            mod_uid="ec315445-b95c-5fc3-ae13-0bb26c6e3cdf",
            rel_path="archive/pc/mod/color.archive",
            actual_deployed_path=deployed_file,
            source_folder="same_mod_main",
        )
        is True
    )

    # Dominant package file is NOT superseded
    assert (
        service.is_path_superseded(
            game_domain=game_id,
            profile_id=profile_id,
            mod_uid="ec315445-b95c-5fc3-ae13-0bb26c6e3cdf",
            rel_path="archive/pc/mod/color.archive",
            actual_deployed_path=deployed_file,
            source_folder="same_mod_color",
        )
        is False
    )


def test_collision_classification_orderable_prefixed_overlap(temp_env, monkeypatch):
    """Verify that when overlapping archives are deployed with distinct deploy order prefixes,
    ConflictService canonicalizes the path to detect the conflict and allow winner resolution."""
    db: DatabaseManager = temp_env["db"]
    game_id = temp_env["game_domain"]
    profile_id = temp_env["profile_id"]
    service = ConflictService(db)

    stage_15268 = temp_env["staging_dir"] / "mod_15268"
    stage_15268.mkdir(parents=True, exist_ok=True)
    manifest_15268 = DeploymentManifest(
        mod_uid="f2f48260-7aa4-526e-bb3d-3ac25d1bee50",
        file_name="mod_15268.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="archive/pc/mod/0095_raid_hollow_bra.archive",
                strategy="hardlink",
                source_rel_path="archive/pc/mod/raid_hollow_bra.archive",
            )
        ],
    )
    manifest_15268.save(stage_15268 / ".dmm_manifest.json")

    stage_7311 = temp_env["staging_dir"] / "mod_7311"
    stage_7311.mkdir(parents=True, exist_ok=True)
    manifest_7311 = DeploymentManifest(
        mod_uid="592fb159-6f0c-5700-8700-4f28d2ff7baf",
        file_name="mod_7311.rar",
        deployed_files=[
            DeploymentRecord(
                rel_path="archive/pc/mod/0651_raid_hollow_bra.archive",
                strategy="hardlink",
                source_rel_path="archive/pc/mod/raid_hollow_bra.archive",
            )
        ],
    )
    manifest_7311.save(stage_7311 / ".dmm_manifest.json")

    local_mods = [
        {
            "mod_uid": "f2f48260-7aa4-526e-bb3d-3ac25d1bee50",
            "title": "Clothing Component refit",
            "active_file_name": "mod_15268.zip",
            "active_status": ModStatus.ENABLED,
        },
        {
            "mod_uid": "592fb159-6f0c-5700-8700-4f28d2ff7baf",
            "title": "Clothing Component ArchiveLibrary",
            "active_file_name": "mod_7311.rar",
            "active_status": ModStatus.ENABLED,
        },
    ]

    monkeypatch.setattr(
        "dunamodmanager.core.staging.get_mod_staging_dir",
        lambda g, mid, *args, **kwargs: (
            stage_15268 if mid == "f2f48260-7aa4-526e-bb3d-3ac25d1bee50" else stage_7311
        ),
    )

    # 1. Without deploy order set for 7311 -> un-resolved order collision
    db.deploy_order.set_mod_order(game_id, profile_id, "f2f48260-7aa4-526e-bb3d-3ac25d1bee50", 95)
    report = service.scan_for_collisions(game_id, profile_id, local_mods=local_mods)
    assert len(report.order_collisions) == 1
    assert len(report.physical_collisions) == 0
    col = report.order_collisions[0]
    assert col.rel_path == "archive/pc/mod/raid_hollow_bra.archive"
    assert set(col.competing_selectors) == {
        "f2f48260-7aa4-526e-bb3d-3ac25d1bee50",
        "592fb159-6f0c-5700-8700-4f28d2ff7baf",
    }
    assert col.is_resolved is False

    # 2. With distinct deploy orders set -> resolved via plugin rule (last_wins)
    db.deploy_order.set_mod_order(game_id, profile_id, "592fb159-6f0c-5700-8700-4f28d2ff7baf", 651)
    report_ordered = service.scan_for_collisions(game_id, profile_id, local_mods=local_mods)
    col_ordered = report_ordered.order_collisions[0]
    assert col_ordered.winning_selector == "592fb159-6f0c-5700-8700-4f28d2ff7baf"
    assert col_ordered.is_resolved is True

    # 3. With explicit overwrite rule (15268 > 7311) -> promoted to resolved physical overwrite
    db.overwrites.set_mod_overwrite(
        game_id,
        profile_id,
        "f2f48260-7aa4-526e-bb3d-3ac25d1bee50",
        "592fb159-6f0c-5700-8700-4f28d2ff7baf",
    )
    report_overwritten = service.scan_for_collisions(game_id, profile_id, local_mods=local_mods)
    assert len(report_overwritten.order_collisions) == 0
    assert len(report_overwritten.physical_collisions) == 1
    col_phys = report_overwritten.physical_collisions[0]
    assert col_phys.winning_selector == "f2f48260-7aa4-526e-bb3d-3ac25d1bee50"
    assert col_phys.is_resolved is True


def test_deployment_health_report_unresolved_properties():
    """Verify DeploymentHealthReport correctly computes unresolved counts, maps, and findings."""
    from dunamodmanager.core.services.conflict_service import (
        CollisionType,
        DeploymentHealthReport,
        FileCollision,
    )

    phys_unresolved = FileCollision(
        collision_type=CollisionType.PHYSICAL,
        rel_path="r6/scripts/clash1.reds",
        competing_selectors=[
            "8d5699c8-8534-5c29-9f9f-17eb2662aae8",
            "9843189b-edb8-51dc-be40-602089fb1754",
        ],
        competing_titles={
            "8d5699c8-8534-5c29-9f9f-17eb2662aae8": "Mod Alpha",
            "9843189b-edb8-51dc-be40-602089fb1754": "Mod Beta",
        },
        winning_selector=None,
        is_resolved=False,
    )
    phys_resolved = FileCollision(
        collision_type=CollisionType.PHYSICAL,
        rel_path="r6/scripts/clash2.reds",
        competing_selectors=[
            "8d5699c8-8534-5c29-9f9f-17eb2662aae8",
            "71a5c5c7-bd45-5775-ad0c-3240ab3a5204",
        ],
        competing_titles={
            "8d5699c8-8534-5c29-9f9f-17eb2662aae8": "Mod Alpha",
            "71a5c5c7-bd45-5775-ad0c-3240ab3a5204": "Mod Gamma",
        },
        winning_selector="8d5699c8-8534-5c29-9f9f-17eb2662aae8",
        is_resolved=True,
    )
    var_resolved = FileCollision(
        collision_type=CollisionType.VARIANT,
        rel_path="r6/tweaks/var_res.yaml",
        competing_selectors=["4e393b32-8d39-59d9-af99-1afd8007d080"],
        competing_titles={"4e393b32-8d39-59d9-af99-1afd8007d080": "Mod Delta"},
        winning_selector="4e393b32-8d39-59d9-af99-1afd8007d080",
        is_resolved=True,
    )
    var_unresolved = FileCollision(
        collision_type=CollisionType.VARIANT,
        rel_path="r6/tweaks/var_unres.yaml",
        competing_selectors=["2c5c693b-4f34-5055-8fc2-821d3e072cb0"],
        competing_titles={"2c5c693b-4f34-5055-8fc2-821d3e072cb0": "Mod Epsilon"},
        winning_selector=None,
        is_resolved=False,
    )
    order_unresolved = FileCollision(
        collision_type=CollisionType.LOAD_ORDER,
        rel_path="archive/pc/mod/order.archive",
        competing_selectors=[
            "3238d760-078c-506e-872d-5e4a22fab35c",
            "a1b65669-75ed-522b-8ac5-91fa2fe4a90d",
        ],
        competing_titles={
            "3238d760-078c-506e-872d-5e4a22fab35c": "Mod Zeta",
            "a1b65669-75ed-522b-8ac5-91fa2fe4a90d": "Mod Eta",
        },
        winning_selector=None,
        is_resolved=False,
    )

    report = DeploymentHealthReport(
        game_id="test_game",
        profile_id="default",
        physical_collisions=[phys_unresolved, phys_resolved],
        variant_collisions=[var_resolved, var_unresolved],
        order_collisions=[order_unresolved],
        checksum_mismatches=[{"dummy": 1}],
        missing_links=[],
        is_healthy=False,
    )

    assert report.unresolved_physical_count == 1
    assert report.unresolved_variant_count == 1
    assert report.unresolved_order_count == 1
    assert report.unresolved_conflicts_count == 3

    assert report.unresolved_collisions == [phys_unresolved, var_unresolved, order_unresolved]
    mods_map = report.unresolved_mods_map
    assert (
        "8d5699c8-8534-5c29-9f9f-17eb2662aae8" in mods_map
        and "r6/scripts/clash1.reds" in mods_map["8d5699c8-8534-5c29-9f9f-17eb2662aae8"]
    )
    assert (
        "9843189b-edb8-51dc-be40-602089fb1754" in mods_map
        and "r6/scripts/clash1.reds" in mods_map["9843189b-edb8-51dc-be40-602089fb1754"]
    )
    assert (
        "2c5c693b-4f34-5055-8fc2-821d3e072cb0" in mods_map
        and "r6/tweaks/var_unres.yaml" in mods_map["2c5c693b-4f34-5055-8fc2-821d3e072cb0"]
    )
    assert (
        "3238d760-078c-506e-872d-5e4a22fab35c" in mods_map
        and "archive/pc/mod/order.archive" in mods_map["3238d760-078c-506e-872d-5e4a22fab35c"]
    )
    assert (
        "a1b65669-75ed-522b-8ac5-91fa2fe4a90d" in mods_map
        and "archive/pc/mod/order.archive" in mods_map["a1b65669-75ed-522b-8ac5-91fa2fe4a90d"]
    )
    assert "71a5c5c7-bd45-5775-ad0c-3240ab3a5204" not in mods_map
    assert "4e393b32-8d39-59d9-af99-1afd8007d080" not in mods_map

    findings = report.get_unresolved_findings()
    assert len(findings) == 3
    assert "File collision at 'r6/scripts/clash1.reds'" in findings[0]
    assert "Multiple variants enabled for 'Mod Epsilon'" in findings[1]
    assert "Load order collision at 'archive/pc/mod/order.archive'" in findings[2]


def test_retiring_component_preserves_other_directory_provider(temp_env, monkeypatch):
    from dunamodmanager.core.deployment_lock import hold_deployment_lock

    game = temp_env["game_domain"]
    uid = "2df141d1-4517-5148-8259-ba73a581f972"
    directories = {}
    for name, relative in [("First", "first/asset.archive"), ("Sibling", "second/asset.archive")]:
        directory = temp_env["staging_dir"] / f"{name}_{uid}"
        directories[name] = directory
        payload = directory / relative
        payload.parent.mkdir(parents=True)
        payload.write_bytes(name.encode())
    service = ConflictService(temp_env["db"])
    monkeypatch.setattr(
        service,
        "_get_active_mods",
        lambda game, profile: [{"mod_uid": uid, "title": name} for name in directories],
    )
    monkeypatch.setattr(
        service, "_staging_dir", lambda game, uid, title, **kwargs: directories[title]
    )
    try:
        with hold_deployment_lock(game, db=temp_env["db"]):
            assert service.get_active_providers_for_path(game, "missing/asset.archive") == []
            before = service.get_active_providers_for_path(game, "first/asset.archive")
            assert len(before) == 1 and before[0]["staging_dir"] == directories["First"]
            service.retire_staging_provider(game, directories["First"])
            assert service.get_active_providers_for_path(game, "first/asset.archive") == []
            after = service.get_active_providers_for_path(game, "second/asset.archive")
            assert len(after) == 1 and after[0]["staging_dir"] == directories["Sibling"]
            assert after[0]["mod_uid"] == uid
            assert (
                service.get_active_providers_for_path(
                    game,
                    "second/asset.archive",
                    exclude_mod_uid=uid,
                    exclude_source_folder=directories["First"].name,
                )
                == after
            )
    finally:
        service.close()


@pytest.mark.parametrize("manifested", [False, True])
def test_provider_lookup_is_case_insensitive_and_directory_scoped(
    temp_env, monkeypatch, manifested
):
    game = temp_env["game_domain"]
    uid = "2df141d1-4517-5148-8259-ba73a581f972"
    directory = temp_env["staging_dir"] / f"Provider_{uid}"
    relative = "archive/pc/mod/Asset.archive"
    payload = directory / relative
    payload.parent.mkdir(parents=True)
    payload.write_bytes(b"payload")
    if manifested:
        DeploymentManifest(
            mod_uid=uid,
            file_name="provider.zip",
            deployed_files=[
                DeploymentRecord(
                    rel_path="archive/pc/mod/0010_Asset.archive",
                    source_rel_path=relative,
                    strategy="symlink",
                )
            ],
        ).save(directory / ".dmm_manifest.json")
    service = ConflictService(temp_env["db"])
    monkeypatch.setattr(
        service, "_get_active_mods", lambda *_: [{"mod_uid": uid, "title": "Provider"}]
    )
    monkeypatch.setattr(service, "_staging_dir", lambda *args, **kwargs: directory)
    try:
        providers = service.get_active_providers_for_path(game, relative.upper())
        assert len(providers) == 1
        assert providers[0]["source_rel_path"] == relative
        assert (
            service.get_active_providers_for_path(game, relative, target_root="game_root")
            == providers
        )
        assert service.get_active_providers_for_path(game, relative, target_root="user_data") == []
        assert service.get_active_providers_for_path(game, "unrelated/Asset.archive") == []
        if manifested:
            assert (
                service.get_active_providers_for_path(game, "ARCHIVE/PC/MOD/0010_ASSET.ARCHIVE")
                == providers
            )
    finally:
        service.close()


@pytest.mark.parametrize("orderable", [False, True])
def test_provider_source_alias_requires_orderable_same_parent(temp_env, monkeypatch, orderable):
    game = temp_env["game_domain"]
    uid = "2df141d1-4517-5148-8259-ba73a581f972"
    directory = temp_env["staging_dir"] / f"Provider_{uid}"
    directory.mkdir()
    source = "source/Asset.archive" if orderable else "archive/pc/mod/Asset.txt"
    deployed = "archive/pc/mod/0010_Asset.archive" if orderable else "archive/pc/mod/0010_Asset.txt"
    DeploymentManifest(
        mod_uid=uid,
        file_name="provider.zip",
        deployed_files=[
            DeploymentRecord(rel_path=deployed, source_rel_path=source, strategy="symlink")
        ],
    ).save(directory / ".dmm_manifest.json")
    service = ConflictService(temp_env["db"])
    monkeypatch.setattr(
        service, "_get_active_mods", lambda *_: [{"mod_uid": uid, "title": "Provider"}]
    )
    monkeypatch.setattr(service, "_staging_dir", lambda *args, **kwargs: directory)
    try:
        assert len(service.get_active_providers_for_path(game, deployed)) == 1
        assert service.get_active_providers_for_path(game, "other/Asset.txt") == []
        if source != deployed:
            assert service.get_active_providers_for_path(game, source) == []
    finally:
        service.close()


def test_manifest_cache_reloads_atomic_replacement_with_preserved_mtime(temp_env):
    import os

    directory = temp_env["staging_dir"]
    path = directory / ".dmm_manifest.json"
    manifest = DeploymentManifest(
        mod_uid="2df141d1-4517-5148-8259-ba73a581f972", file_name="first.zip"
    )
    manifest.save(path)
    original_stat = path.stat()
    service = ConflictService(temp_env["db"])
    try:
        first = service.get_manifest(path)
        assert first is not None and first.file_name == "first.zip"
        manifest.file_name = "other.zip"
        manifest.save(path)
        os.utime(path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        second = service.get_manifest(path)
        assert second is not None and second.file_name == "other.zip"
        assert second is not first
    finally:
        service.close()


def test_get_manifest_strict_reuses_valid_entry_and_rejects_tampering(temp_env, monkeypatch):
    from dunamodmanager.core.plugins.models import DeploymentManifestError

    directory = temp_env["staging_dir"]
    path = directory / ".dmm_manifest.json"
    manifest = DeploymentManifest(
        mod_uid="2df141d1-4517-5148-8259-ba73a581f972", file_name="first.zip"
    )
    manifest.save(path)
    original_load_strict = DeploymentManifest.load_strict
    parse_calls = 0

    def counting_load_strict(target_path):
        nonlocal parse_calls
        parse_calls += 1
        return original_load_strict(target_path)

    monkeypatch.setattr(DeploymentManifest, "load_strict", counting_load_strict)
    service = ConflictService(temp_env["db"])
    try:
        first = service.get_manifest_strict(path)
        second = service.get_manifest_strict(path)
        assert first is not None and second is first
        assert parse_calls == 1

        # In-place overwrite with invalid JSON of identical length must fail live.
        raw = path.read_text(encoding="utf-8")
        corrupt = "{" + "x" * max(0, len(raw) - 2) + "}"
        path.write_text(corrupt, encoding="utf-8")
        with pytest.raises(DeploymentManifestError):
            service.get_manifest_strict(path)
        with pytest.raises(DeploymentManifestError):
            service.get_manifest_strict(path)

        # Symlink replacement must be rejected live and never reuse cached data.
        outside = directory.parent / "outside_manifest.json"
        manifest.save(outside)
        path.unlink()
        path.symlink_to(outside)
        with pytest.raises(DeploymentManifestError, match="symlink"):
            service.get_manifest_strict(path)

        # Removing the manifest clears cache and returns None.
        path.unlink()
        assert service.get_manifest_strict(path) is None

        # cache_manifest must ignore symlinked manifest targets.
        path.symlink_to(outside)
        service.cache_manifest(path, manifest)
        with pytest.raises(DeploymentManifestError, match="symlink"):
            service.get_manifest_strict(path)
    finally:
        service.close()


def test_conflict_service_evict_game_cache_isolates_target_game(tmp_path: Path, monkeypatch):
    """evict_game_cache removes provider/profile/manifest caches only for the target game."""
    plugin_a = BaseGamePlugin(
        game_id="game_a",
        domain_name="game_a",
        display_name="Game A",
        deployment_root=tmp_path / "deploy_a",
        staging_root=tmp_path / "staging_a",
    )
    plugin_b = BaseGamePlugin(
        game_id="game_b",
        domain_name="game_b",
        display_name="Game B",
        deployment_root=tmp_path / "deploy_b",
        staging_root=tmp_path / "staging_b",
    )
    plugins = {"game_a": plugin_a, "game_b": plugin_b}
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda key: plugins.get(key))

    manifest_a_path = tmp_path / "staging_a" / "mod_a" / ".dmm_manifest.json"
    manifest_b_path = tmp_path / "staging_b" / "mod_b" / ".dmm_manifest.json"
    manifest_a_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_b_path.parent.mkdir(parents=True, exist_ok=True)
    DeploymentManifest(
        mod_uid="153ecf59-97ac-5c42-9fa9-29638db9b038",
        file_name="mod_a.zip",
        deployed_files=[],
    ).save(manifest_a_path)
    DeploymentManifest(
        mod_uid="26434c48-2304-57b7-9f3a-5b7d3dc85fbd",
        file_name="mod_b.zip",
        deployed_files=[],
    ).save(manifest_b_path)

    service = ConflictService(None)
    try:
        service._active_profile_cache["game_a"] = "default"
        service._active_profile_cache["game_b"] = "default"
        service._providers_index_cache[("game_a", "default")] = MagicMock()
        service._providers_index_cache[("game_b", "default")] = MagicMock()
        assert service.get_manifest_strict(manifest_a_path) is not None
        assert service.get_manifest_strict(manifest_b_path) is not None

        service.evict_game_cache("game_a", clear_manifests=True)

        assert "game_a" not in service._active_profile_cache
        assert ("game_a", "default") not in service._providers_index_cache
        assert manifest_a_path not in service._manifest_cache

        assert service._active_profile_cache["game_b"] == "default"
        assert ("game_b", "default") in service._providers_index_cache
        assert manifest_b_path in service._manifest_cache
    finally:
        service.close()


@pytest.mark.parametrize("plugin_staging_mode", ["none", "equals_global"])
def test_conflict_service_evict_game_cache_handles_default_global_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plugin_staging_mode: str
) -> None:
    """Default global staging games evict only their staged manifests and sibling indices."""
    from dunamodmanager.core.config import config

    global_staging = tmp_path / "global_staging"
    global_staging.mkdir()
    monkeypatch.setattr(config, "staging_root", global_staging)

    plugin_a = BaseGamePlugin(
        game_id="game_a",
        domain_name="game_a",
        display_name="Game A",
        deployment_root=tmp_path / "deploy_a",
        staging_root=global_staging if plugin_staging_mode == "equals_global" else None,
    )
    plugin_b = BaseGamePlugin(
        game_id="game_b",
        domain_name="game_b",
        display_name="Game B",
        deployment_root=tmp_path / "deploy_b",
        staging_root=None,
    )
    plugins = {"game_a": plugin_a, "game_b": plugin_b}
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda key: plugins.get(key))

    game_a_dir = global_staging / "game_a"
    game_b_dir = global_staging / "game_b"
    manifest_a_path = game_a_dir / "mod_a" / ".dmm_manifest.json"
    manifest_b_path = game_b_dir / "mod_b" / ".dmm_manifest.json"
    manifest_a_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_b_path.parent.mkdir(parents=True, exist_ok=True)
    # Staged/disabled manifests have deployment_root=None and must match by game staging path.
    DeploymentManifest(
        mod_uid="153ecf59-97ac-5c42-9fa9-29638db9b038",
        file_name="mod_a.zip",
        deployment_root=None,
        deployed_files=[],
    ).save(manifest_a_path)
    DeploymentManifest(
        mod_uid="26434c48-2304-57b7-9f3a-5b7d3dc85fbd",
        file_name="mod_b.zip",
        deployment_root=None,
        deployed_files=[],
    ).save(manifest_b_path)

    service = ConflictService(None)
    try:
        assert service.get_manifest_strict(manifest_a_path) is not None
        assert service.get_manifest_strict(manifest_b_path) is not None
        service._sibling_manifest_indices[game_a_dir.resolve()] = MagicMock()
        service._sibling_manifest_indices[game_b_dir.resolve()] = MagicMock()

        service.evict_game_cache("game_a", clear_manifests=True)

        assert manifest_a_path not in service._manifest_cache
        assert game_a_dir.resolve() not in service._sibling_manifest_indices
        assert manifest_b_path in service._manifest_cache
        assert game_b_dir.resolve() in service._sibling_manifest_indices

        # Evicting an uncreated game must not create staging directories on disk.
        plugin_c = BaseGamePlugin(
            game_id="game_c",
            domain_name="game_c",
            display_name="Game C",
            deployment_root=tmp_path / "deploy_c",
            staging_root=None,
        )
        plugins["game_c"] = plugin_c
        service.evict_game_cache("game_c", clear_manifests=True)
        assert not (global_staging / "game_c").exists()
        assert not (global_staging / "Game C").exists()
    finally:
        service.close()


def test_conflict_service_evict_game_cache_respects_clear_manifests_and_active_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """clear_manifests=False keeps manifests; active index scope defers sibling index eviction."""
    plugin_a = BaseGamePlugin(
        game_id="game_a",
        domain_name="game_a",
        display_name="Game A",
        deployment_root=tmp_path / "deploy_a",
        staging_root=tmp_path / "staging_a",
    )
    monkeypatch.setattr(
        plugin_registry, "find_plugin", lambda key: plugin_a if key == "game_a" else None
    )

    staging_a = tmp_path / "staging_a"
    manifest_a_path = staging_a / "mod_a" / ".dmm_manifest.json"
    manifest_a_path.parent.mkdir(parents=True, exist_ok=True)
    DeploymentManifest(
        mod_uid="153ecf59-97ac-5c42-9fa9-29638db9b038",
        file_name="mod_a.zip",
        deployed_files=[],
    ).save(manifest_a_path)

    service = ConflictService(None)
    try:
        service._active_profile_cache["game_a"] = "default"
        service._providers_index_cache[("game_a", "default")] = MagicMock()
        assert service.get_manifest_strict(manifest_a_path) is not None
        sibling_key = staging_a.resolve()
        service._sibling_manifest_indices[sibling_key] = MagicMock()

        service.evict_game_cache("game_a", clear_manifests=False)
        assert "game_a" not in service._active_profile_cache
        assert ("game_a", "default") not in service._providers_index_cache
        assert manifest_a_path in service._manifest_cache
        assert sibling_key in service._sibling_manifest_indices

        service._active_profile_cache["game_a"] = "default"
        service._providers_index_cache[("game_a", "default")] = MagicMock()
        with service.manifest_provider_index_scope():
            service._sibling_manifest_indices[sibling_key] = MagicMock()
            service.evict_game_cache("game_a", clear_manifests=True)
            assert "game_a" not in service._active_profile_cache
            assert ("game_a", "default") not in service._providers_index_cache
            assert manifest_a_path not in service._manifest_cache
            assert sibling_key in service._sibling_manifest_indices
    finally:
        service.close()
