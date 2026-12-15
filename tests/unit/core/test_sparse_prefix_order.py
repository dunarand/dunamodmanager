"""Unit and integration tests for honest sparse prefix ordering.

Acceptance criteria:
1. Ineffective actions (numeric BODY ordering, auto-sorting BODY by conflicts,
   moving to BODY tier, reordering BODY tier) explicitly report that they cannot
   apply (raise ValueError).
2. Distinct filenames whose lexical order contradicts requested order load and
   display in their effective on-disk ASCII order in UNORDERED tier.
3. Supported tier actions (HEAD/TAIL pinning) affect effective load order on disk
   and in service enumeration.
4. Matching filenames requiring separate coexistence collide in UNORDERED, but
   coexist safely when pinned to HEAD or TAIL with distinct prefixes.
5. GUI DeployOrderPane reflects sparse strategy: auto-sort button is disabled with
   informative tooltip, toast is shown on attempt, and UNORDERED drag is inhibited.
"""

from pathlib import Path
from unittest.mock import MagicMock, patch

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
from dunamodmanager.core.services.conflict_service import CollisionType, ConflictService
from dunamodmanager.core.services.deploy_order_service import DeployOrderService
from dunamodmanager.core.staging import stage_mod


def _create_sparse_plugin(deployment_root: Path, game_domain: str = "sparsetest") -> BaseGamePlugin:
    return BaseGamePlugin(
        game_id="SparseTest",
        domain_name=game_domain,
        display_name="Sparse Test Game",
        deployment_root=deployment_root,
        deployment_rules=[
            DeploymentRule(pattern="**", strategy="symlink"),
        ],
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            rule="first_wins",
            target_patterns=["archive/pc/mod/*.archive"],
            prefix_format="{index:04d}_",
            tail_prefix_format="~{index:04d}_",
            step_size=10,
        ),
    )


def _allocate_mod_uid(db: DatabaseManager, game_domain: str, provider_id: str) -> str:
    from dunamodmanager.core.db.repositories.mod_identities_repo import ModIdentitiesRepository
    from dunamodmanager.core.models.enums import ModSourceType
    from dunamodmanager.core.models.mod_identity import ProviderModReference

    conn = getattr(db, "conn_mgr", db)
    return (
        ModIdentitiesRepository(conn)
        .get_or_create(ProviderModReference(game_domain, ModSourceType.NEXUS, provider_id))
        .mod_uid
    )


def test_sparse_prefix_ineffective_actions_explicitly_rejected(isolated_db, tmp_path: Path) -> None:
    """Ineffective actions on sparse prefix strategy raise ValueError with clear guidance."""
    db = isolated_db
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    plugin = _create_sparse_plugin(game_dir, "sparse_reject")
    plugin_registry.register(plugin)

    mod_a = _allocate_mod_uid(db, "sparse_reject", "101")
    mod_b = _allocate_mod_uid(db, "sparse_reject", "102")
    service = DeployOrderService(db)

    # 1. sort_body_by_conflicts must raise ValueError
    with pytest.raises(
        ValueError, match="Sparse prefix ordering strategy does not support auto-sorting"
    ):
        service.sort_body_by_conflicts("sparse_reject")

    # 2. set_mod_order with BODY tier or numeric body index (1000..8999) must raise ValueError
    with pytest.raises(
        ValueError, match="Sparse prefix ordering does not support numeric BODY ordering"
    ):
        service.set_mod_order("sparse_reject", mod_a, 1010, tier=DeployOrderTier.BODY)

    with pytest.raises(
        ValueError, match="Sparse prefix ordering does not support numeric BODY ordering"
    ):
        service.set_mod_order("sparse_reject", mod_a, 1050)

    # 3. set_mod_tier to BODY must raise ValueError
    with pytest.raises(ValueError, match="Sparse prefix ordering does not support BODY tier"):
        service.set_mod_tier("sparse_reject", mod_a, DeployOrderTier.BODY)

    # Bulk apply must reject numeric priorities for standard and unpinned mods.
    for tier in (DeployOrderTier.BODY, DeployOrderTier.UNORDERED):
        with pytest.raises(
            ValueError, match="Sparse prefix ordering does not support numeric BODY ordering"
        ):
            service.apply_deploy_orders(
                "sparse_reject", [(mod_a, tier, 1, 1000), (mod_b, tier, 2, 1010)]
            )
    assert db.deploy_order.get_ordered_mods("sparse_reject", "default") == []


def test_sparse_prefix_effective_disk_order_and_head_tail_override(
    isolated_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Distinct filenames load in author ASCII order in UNORDERED, but obey HEAD/TAIL."""
    db = isolated_db
    staging_root = tmp_path / "staging"
    staging_root.mkdir()
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    archive_dir = game_dir / "archive" / "pc" / "mod"
    archive_dir.mkdir(parents=True)

    monkeypatch.setattr(config, "get_game_staging_dir", lambda _: staging_root)

    plugin = _create_sparse_plugin(game_dir, "sparse_effective")
    plugin_registry.register(plugin)

    cs = ConflictService(db)
    service = DeployOrderService(db)

    # Mod A has filename "zeta.archive"
    uid_a = _allocate_mod_uid(db, "sparse_effective", "201")
    mod_a_dir = staging_root / f"ModZeta_{uid_a}"
    (mod_a_dir / "archive" / "pc" / "mod").mkdir(parents=True)
    (mod_a_dir / "archive" / "pc" / "mod" / "zeta.archive").write_text("ZETA_CONTENT")
    (mod_a_dir / ".dmm_staged").write_text("moda.zip")
    db.save_local_file("sparse_effective", uid_a, "moda.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata("sparse_effective", uid_a, {"name": "ModZeta"})

    # Mod B has filename "alpha.archive"
    uid_b = _allocate_mod_uid(db, "sparse_effective", "202")
    mod_b_dir = staging_root / f"ModAlpha_{uid_b}"
    (mod_b_dir / "archive" / "pc" / "mod").mkdir(parents=True)
    (mod_b_dir / "archive" / "pc" / "mod" / "alpha.archive").write_text("ALPHA_CONTENT")
    (mod_b_dir / ".dmm_staged").write_text("modb.zip")
    db.save_local_file("sparse_effective", uid_b, "modb.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata("sparse_effective", uid_b, {"name": "ModAlpha"})

    # Deploy both mods in default UNORDERED state
    stage_mod(mod_a_dir, game_dir, plugin=plugin, conflict_service=cs, game_id="sparse_effective")
    stage_mod(mod_b_dir, game_dir, plugin=plugin, conflict_service=cs, game_id="sparse_effective")

    # In UNORDERED tier, deployed filenames are unprefixed
    deployed_files = sorted(f.name for f in archive_dir.iterdir())
    assert deployed_files == ["alpha.archive", "zeta.archive"]

    # get_ordered_mods reflects honest ASCII load order: Mod B (alpha) loads before Mod A (zeta)
    ordered = service.get_ordered_mods("sparse_effective")
    assert len(ordered) == 2
    assert ordered[0]["mod_uid"] == uid_b
    assert ordered[0]["tier"] == DeployOrderTier.UNORDERED
    assert ordered[1]["mod_uid"] == uid_a
    assert ordered[1]["tier"] == DeployOrderTier.UNORDERED

    # Supported action: Pin Mod A (zeta) to HEAD
    service.set_mod_tier("sparse_effective", uid_a, DeployOrderTier.HEAD)
    service.relink_all_orders("sparse_effective")

    # Deployed filenames now prefix Mod A to load before Mod B: "0100_zeta.archive", "alpha.archive"
    deployed_files = sorted(f.name for f in archive_dir.iterdir())
    assert deployed_files == ["0100_zeta.archive", "alpha.archive"]

    # get_ordered_mods reflects HEAD priority: Mod A (HEAD) before Mod B (UNORDERED)
    ordered = service.get_ordered_mods("sparse_effective")
    assert ordered[0]["mod_uid"] == uid_a
    assert ordered[0]["tier"] == DeployOrderTier.HEAD
    assert ordered[1]["mod_uid"] == uid_b
    assert ordered[1]["tier"] == DeployOrderTier.UNORDERED

    # Supported action: Pin Mod B (alpha) to TAIL
    service.set_mod_tier("sparse_effective", uid_b, DeployOrderTier.TAIL)
    # Remove Mod A from HEAD back to default UNORDERED
    service.set_mod_tier("sparse_effective", uid_a, DeployOrderTier.UNORDERED)
    service.relink_all_orders("sparse_effective")

    # Deployed filenames: "zeta.archive", "~9000_alpha.archive"
    deployed_files = sorted(f.name for f in archive_dir.iterdir())
    assert deployed_files == ["zeta.archive", "~9000_alpha.archive"]

    ordered = service.get_ordered_mods("sparse_effective")
    assert ordered[0]["mod_uid"] == uid_a
    assert ordered[0]["tier"] == DeployOrderTier.UNORDERED
    assert ordered[1]["mod_uid"] == uid_b
    assert ordered[1]["tier"] == DeployOrderTier.TAIL


def test_sparse_prefix_matching_filenames_coexistence(
    isolated_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Matching filenames collide in UNORDERED, but coexist when one is pinned to HEAD or TAIL."""
    db = isolated_db
    staging_root = tmp_path / "staging"
    staging_root.mkdir()
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    archive_dir = game_dir / "archive" / "pc" / "mod"
    archive_dir.mkdir(parents=True)

    monkeypatch.setattr(config, "get_game_staging_dir", lambda _: staging_root)

    plugin = _create_sparse_plugin(game_dir, "sparse_coexist")
    plugin_registry.register(plugin)

    cs = ConflictService(db)
    service = DeployOrderService(db)

    # Mod 1 and Mod 2 both provide "common.archive"
    uid_1 = _allocate_mod_uid(db, "sparse_coexist", "301")
    mod1_dir = staging_root / f"ModOne_{uid_1}"
    (mod1_dir / "archive" / "pc" / "mod").mkdir(parents=True)
    (mod1_dir / "archive" / "pc" / "mod" / "common.archive").write_text("MOD_1_CONTENT")
    (mod1_dir / ".dmm_staged").write_text("mod1.zip")
    db.save_local_file("sparse_coexist", uid_1, "mod1.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata("sparse_coexist", uid_1, {"name": "ModOne"})

    uid_2 = _allocate_mod_uid(db, "sparse_coexist", "302")
    mod2_dir = staging_root / f"ModTwo_{uid_2}"
    (mod2_dir / "archive" / "pc" / "mod").mkdir(parents=True)
    (mod2_dir / "archive" / "pc" / "mod" / "common.archive").write_text("MOD_2_CONTENT")
    (mod2_dir / ".dmm_staged").write_text("mod2.zip")
    db.save_local_file("sparse_coexist", uid_2, "mod2.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata("sparse_coexist", uid_2, {"name": "ModTwo"})

    # Stage Mod 1
    stage_mod(mod1_dir, game_dir, plugin=plugin, conflict_service=cs, game_id="sparse_coexist")
    assert (archive_dir / "common.archive").resolve() == (
        mod1_dir / "archive" / "pc" / "mod" / "common.archive"
    ).resolve()

    # Staging Mod 2 without prefixes collides with Mod 1 at "common.archive"
    stage_mod(mod2_dir, game_dir, plugin=plugin, conflict_service=cs, game_id="sparse_coexist")
    # Only one file exists on disk because they share the same unprefixed path
    assert len(list(archive_dir.iterdir())) == 1

    report = cs.scan_for_collisions("sparse_coexist")
    assert len(report.order_collisions) == 1
    assert report.order_collisions[0].collision_type == CollisionType.LOAD_ORDER
    assert report.order_collisions[0].is_resolved is False

    # Now assign Mod 1 to HEAD and Mod 2 to TAIL
    service.set_mod_tier("sparse_coexist", uid_1, DeployOrderTier.HEAD)
    service.set_mod_tier("sparse_coexist", uid_2, DeployOrderTier.TAIL)

    # Relink both orders
    service.relink_all_orders("sparse_coexist")

    # Both files now coexist cleanly on disk with distinct prefixes!
    deployed_files = sorted(f.name for f in archive_dir.iterdir())
    assert deployed_files == ["0100_common.archive", "~9000_common.archive"]
    assert (archive_dir / "0100_common.archive").resolve() == (
        mod1_dir / "archive" / "pc" / "mod" / "common.archive"
    ).resolve()
    assert (archive_dir / "~9000_common.archive").resolve() == (
        mod2_dir / "archive" / "pc" / "mod" / "common.archive"
    ).resolve()

    # Collision is now resolved on disk
    report_after = cs.scan_for_collisions("sparse_coexist")
    assert len(report_after.order_collisions) == 1
    assert report_after.order_collisions[0].is_resolved is True


@pytest.mark.gui
def test_sparse_prefix_gui_behavior(monkeypatch: pytest.MonkeyPatch) -> None:
    """GUI DeployOrderPane reflects sparse strategy: disabled auto-sort, toast, no drag."""
    from dunamodmanager.gui.views.deploy_order_view import DeployOrderPane

    mock_win = MagicMock()
    mock_win.current_game = "sparse_gui"
    mock_mgr = MagicMock()

    plugin = _create_sparse_plugin(Path("/fake/game"), "sparse_gui")
    plugin_registry.register(plugin)

    pane = DeployOrderPane(mock_win, mock_mgr)

    # Items in UNORDERED tier
    item1 = {
        "mod_uid": "uid-111",
        "title": "Mod Alpha",
        "tier": "UNORDERED",
        "order_index": None,
        "orderable_files": ["archive/pc/mod/alpha.archive"],
    }
    item2 = {
        "mod_uid": "uid-222",
        "title": "Mod Zeta",
        "tier": "UNORDERED",
        "order_index": None,
        "orderable_files": ["archive/pc/mod/zeta.archive"],
    }
    mock_mgr.get_deploy_order.return_value = [item1, item2]

    # load_orders disables auto_sort_btn for sparse mode
    pane.load_orders()
    assert pane.auto_sort_btn.get_sensitive() is False
    assert "author-defined" in (pane.auto_sort_btn.get_tooltip_text() or "").lower()

    # Triggering _on_auto_sort shows toast and does NOT dispatch task
    with patch.object(pane, "_show_toast") as mock_toast:
        pane._on_auto_sort()
        mock_toast.assert_called_once()
        assert (
            "auto-sort" in mock_toast.call_args[0][0].lower()
            or "author-defined" in mock_toast.call_args[0][0].lower()
        )

    # Drag reorder in UNORDERED tier is inhibited
    pane._items = [item1, item2]
    pane._reorder_drag(0, 1)
    # Order remains unchanged: item1, item2
    assert pane._items[0]["mod_uid"] == "uid-111"
    assert pane._items[1]["mod_uid"] == "uid-222"
