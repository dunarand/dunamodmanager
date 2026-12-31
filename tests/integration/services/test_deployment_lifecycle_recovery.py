"""Behavioral integration tests for coordinated deployment state, lock serialization,
rollback consistency, and interruption recovery across order setters, conflict winners,
profile activation, batch deployment, cleanup, and game launch.
"""

from __future__ import annotations

import errno
import os
import subprocess
import sys
import textwrap
import threading
import zipfile
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

from dunamodmanager.core.cleanup import run_deferred_cleanup_pipeline
from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.db.repositories.mod_identities_repo import ModIdentitiesRepository
from dunamodmanager.core.events import DeployOrderUpdated, ProfileActivated, event_bus
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import DeployOrderTier, ModSourceType, ModStatus
from dunamodmanager.core.models.mod_identity import ProviderModReference
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import (
    DeploymentManifest,
    DeploymentRule,
    DeployOrderConfig,
    LaunchTarget,
)
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.plugins.strategies import (
    CopyStrategy,
    SymlinkStrategy,
)
from dunamodmanager.core.services.conflict_service import CollisionType, ConflictService
from dunamodmanager.core.services.deploy_order_service import DeployOrderService
from dunamodmanager.core.services.game_launcher_service import LaunchResult
from dunamodmanager.core.staging import stage_mod
from dunamodmanager.core.verifier import compute_file_sha256


class _SimulatedProcessKill(BaseException):
    """Simulates abrupt process termination outside `except Exception` handlers."""


def _allocate_mod_uid(db: DatabaseManager, game_domain: str, provider_id: str) -> str:
    return (
        ModIdentitiesRepository(db.conn_mgr)
        .get_or_create(ProviderModReference(game_domain, ModSourceType.NEXUS, provider_id))
        .mod_uid
    )


def _make_prefix_plugin(
    game_dir: Path,
    *,
    strategy: str = "symlink",
    order_strategy: str = "prefix_rename",
    rule: str = "last_wins",
    launch_targets: list[LaunchTarget] | None = None,
) -> BaseGamePlugin:
    if order_strategy == "sequential_index":
        order_cfg = DeployOrderConfig(
            enabled=True,
            strategy="sequential_index",
            rule=rule,
            target_patterns=["archive/pc/mod/*.archive"],
            sequence_format="data{index}.archive",
            auto_detect_base_index=False,
            default_start_index=0,
            step_size=10,
        )
    else:
        order_cfg = DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            rule=rule,
            target_patterns=["archive/pc/mod/*.archive"],
            prefix_format="{index:04d}_",
            tail_prefix_format="~{index:04d}_",
            step_size=10,
        )

    return BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        deployment_rules=[DeploymentRule(pattern="**", strategy=strategy)],  # type: ignore[arg-type]
        deploy_order=order_cfg,
        launch_targets=launch_targets or [],
    )


def _assert_deployed_provider(
    deployed_path: Path,
    staging_source: Path,
    expected_payload: str,
    strategy: str,
) -> None:
    if strategy == "symlink":
        assert deployed_path.is_symlink()
        assert deployed_path.resolve() == staging_source.resolve()
    elif strategy == "hardlink":
        assert deployed_path.is_file() and not deployed_path.is_symlink()
        assert os.path.samefile(deployed_path, staging_source)
    else:
        assert deployed_path.is_file() and not deployed_path.is_symlink()
        assert not os.path.samefile(deployed_path, staging_source)
    assert deployed_path.read_text(encoding="utf-8") == expected_payload


def _write_zip_archive(zip_path: Path, files: dict[str, str]) -> None:
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "w") as zf:
        for rel_name, content in files.items():
            zf.writestr(rel_name, content)


@pytest.fixture
def isolated_test_game_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> Generator[dict[str, Any], None, None]:
    staging_base = tmp_path / "staging"
    staging_root = staging_base / "test_game"
    downloads_root = tmp_path / "downloads" / "test_game"
    game_dir = tmp_path / "game_dir"
    staging_root.mkdir(parents=True, exist_ok=True)
    downloads_root.mkdir(parents=True, exist_ok=True)
    game_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(config, "staging_root", staging_base)
    monkeypatch.setattr(config, "downloads_dir", tmp_path / "downloads")
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _g: staging_root)
    monkeypatch.setattr(config, "get_game_download_dir", lambda _g: downloads_root)

    prior_plugin = plugin_registry.find_plugin("test_game")
    db = DatabaseManager(tmp_path / "lifecycle_recovery.sqlite")
    request.addfinalizer(db.close)
    db.profiles.ensure_default_profile("test_game")

    try:
        yield {
            "tmp_path": tmp_path,
            "db": db,
            "staging_root": staging_root,
            "downloads_root": downloads_root,
            "game_dir": game_dir,
        }
    finally:
        if prior_plugin is not None:
            plugin_registry.register(prior_plugin)
        else:
            plugin_registry._plugins.pop("test_game", None)


@pytest.mark.parametrize("strategy", ["symlink", "hardlink", "copy"])
def test_order_setters_restore_db_order_manifests_and_providers_across_strategies(
    isolated_test_game_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    strategy: str,
) -> None:
    """Every DeployOrderService order setter rolls back mod_deploy_order, manifests, and
    deployed files on first/later write, unlink, manifest save, missing source, or commit failure,
    and suppresses DeployOrderUpdated until commit succeeds.
    """
    db: DatabaseManager = isolated_test_game_env["db"]
    staging_root: Path = isolated_test_game_env["staging_root"]
    game_dir: Path = isolated_test_game_env["game_dir"]
    mod_out = game_dir / "archive" / "pc" / "mod"
    mod_out.mkdir(parents=True, exist_ok=True)

    plugin = _make_prefix_plugin(game_dir, strategy=strategy)
    plugin_registry.register(plugin)

    uid_a = _allocate_mod_uid(db, "test_game", "101")
    uid_b = _allocate_mod_uid(db, "test_game", "102")
    uid_c = _allocate_mod_uid(db, "test_game", "103")

    mod_a = staging_root / f"ModAlpha_{uid_a}"
    src_a = mod_a / "archive" / "pc" / "mod" / "shared.archive"
    src_a.parent.mkdir(parents=True)
    src_a.write_text("ALPHA_SHARED", encoding="utf-8")
    (mod_a / ".dmm_staged").write_text("alpha.zip", encoding="utf-8")

    mod_b = staging_root / f"ModBeta_{uid_b}"
    src_b = mod_b / "archive" / "pc" / "mod" / "shared.archive"
    src_b.parent.mkdir(parents=True)
    src_b.write_text("BETA_SHARED", encoding="utf-8")
    (mod_b / ".dmm_staged").write_text("beta.zip", encoding="utf-8")

    mod_c = staging_root / f"ModGamma_{uid_c}"
    src_c = mod_c / "archive" / "pc" / "mod" / "extra.archive"
    src_c.parent.mkdir(parents=True)
    src_c.write_text("GAMMA_EXTRA", encoding="utf-8")
    (mod_c / ".dmm_staged").write_text("gamma.zip", encoding="utf-8")

    for uid, zip_name, title in (
        (uid_a, "alpha.zip", "Mod Alpha"),
        (uid_b, "beta.zip", "Mod Beta"),
        (uid_c, "gamma.zip", "Mod Gamma"),
    ):
        db.save_local_file("test_game", uid, zip_name, status=ModStatus.ENABLED)
        db.save_mod_metadata("test_game", uid, {"name": title})

    db.deploy_order.set_mod_tier(
        "test_game", "default", uid_a, tier=DeployOrderTier.HEAD, tier_index=1, order_index=100
    )
    db.deploy_order.set_mod_tier(
        "test_game", "default", uid_b, tier=DeployOrderTier.HEAD, tier_index=2, order_index=200
    )
    db.deploy_order.set_mod_tier(
        "test_game", "default", uid_c, tier=DeployOrderTier.TAIL, tier_index=1, order_index=9010
    )

    stage_mod(mod_a, game_dir, plugin=plugin, order_index=100, tier=DeployOrderTier.HEAD)
    stage_mod(mod_b, game_dir, plugin=plugin, order_index=200, tier=DeployOrderTier.HEAD)
    stage_mod(mod_c, game_dir, plugin=plugin, order_index=9010, tier=DeployOrderTier.TAIL)

    service = DeployOrderService(db)

    emitted_events: list[DeployOrderUpdated] = []
    unsub = event_bus.subscribe(DeployOrderUpdated, emitted_events.append)

    def _order_tuples() -> list[tuple[str, str, int, int]]:
        return [
            (str(r["mod_uid"]), str(r["tier"]), int(r["tier_index"]), int(r["order_index"]))
            for r in db.deploy_order.get_ordered_mods("test_game", "default")
        ]

    expected_initial_orders = [
        (uid_a, DeployOrderTier.HEAD, 1, 100),
        (uid_b, DeployOrderTier.HEAD, 2, 200),
        (uid_c, DeployOrderTier.TAIL, 1, 9010),
    ]

    def _assert_initial_state() -> None:
        assert _order_tuples() == expected_initial_orders
        assert sorted(p.name for p in mod_out.iterdir()) == [
            "0100_shared.archive",
            "0200_shared.archive",
            "~9010_extra.archive",
        ]
        _assert_deployed_provider(mod_out / "0100_shared.archive", src_a, "ALPHA_SHARED", strategy)
        _assert_deployed_provider(mod_out / "0200_shared.archive", src_b, "BETA_SHARED", strategy)
        _assert_deployed_provider(mod_out / "~9010_extra.archive", src_c, "GAMMA_EXTRA", strategy)
        for s_dir, expected_rel in (
            (mod_a, "archive/pc/mod/0100_shared.archive"),
            (mod_b, "archive/pc/mod/0200_shared.archive"),
            (mod_c, "archive/pc/mod/~9010_extra.archive"),
        ):
            m = DeploymentManifest.load(s_dir / ".dmm_manifest.json")
            assert m is not None
            assert m.deployed_files[0].rel_path == expected_rel
            assert m.deployed_files[0].strategy == strategy
            if strategy == "copy":
                assert m.deployed_files[0].sha256 == compute_file_sha256(
                    s_dir / (m.deployed_files[0].source_rel_path or "")
                )
            assert list(s_dir.glob(".dmm_relink_*")) == []

    try:
        _assert_initial_state()

        # 1. set_mod_order + first write failure (ENOSPC)
        orig_deploy_single = service.relink_service._deploy_single_file

        def fail_first_deploy(*_a: object, **_kw: object) -> str | None:
            raise OSError(errno.ENOSPC, "No space left on first write")

        with monkeypatch.context() as mp:
            mp.setattr(service.relink_service, "_deploy_single_file", fail_first_deploy)
            with pytest.raises(OSError, match="first write"):
                service.set_mod_order("test_game", uid_a, 300, profile_id="default")
        assert emitted_events == []
        _assert_initial_state()

        # 2. reorder_mods swap (uid_b <-> uid_a) + later write failure (ENOSPC on 2nd deploy)
        deploy_count = 0

        def fail_second_deploy(*args: Any, **kwargs: Any) -> str | None:
            nonlocal deploy_count
            deploy_count += 1
            if deploy_count == 2:
                raise OSError(errno.ENOSPC, "No space left on second swap write")
            return orig_deploy_single(*args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(service.relink_service, "_deploy_single_file", fail_second_deploy)
            with pytest.raises(OSError, match="second swap write"):
                service.reorder_mods(
                    "test_game", [uid_b, uid_a, uid_c], profile_id="default", auto_relink=True
                )
        assert emitted_events == []
        _assert_initial_state()

        # 3. apply_deploy_orders (mixed swap + unpin uid_c) + vacated unlink failure (EACCES)
        orig_unlink = Path.unlink

        def fail_old_unlink(self_p: Path, missing_ok: bool = False) -> None:
            if self_p.name == "~9010_extra.archive":
                raise PermissionError(errno.EACCES, "Permission denied unlinking vacated archive")
            orig_unlink(self_p, missing_ok=missing_ok)

        with monkeypatch.context() as mp:
            mp.setattr(Path, "unlink", fail_old_unlink)
            with pytest.raises(PermissionError, match="unlinking vacated archive"):
                service.apply_deploy_orders(
                    "test_game",
                    [
                        (uid_b, DeployOrderTier.HEAD, 1, 100),
                        (uid_a, DeployOrderTier.HEAD, 2, 200),
                        (uid_c, DeployOrderTier.UNORDERED, 0, None),
                    ],
                    profile_id="default",
                )
        assert emitted_events == []
        _assert_initial_state()

        # 4. set_mod_tier (moves uid_a to TAIL AND compacts peer uid_b in HEAD!)
        #    + manifest save failure
        orig_save = DeploymentManifest.save
        save_calls = 0

        def fail_second_manifest_save(self_m: DeploymentManifest, m_path: Path) -> None:
            nonlocal save_calls
            save_calls += 1
            if save_calls == 2:
                raise OSError(errno.ENOSPC, "Disk full saving peer manifest")
            orig_save(self_m, m_path)

        with monkeypatch.context() as mp:
            mp.setattr(DeploymentManifest, "save", fail_second_manifest_save)
            with pytest.raises(OSError, match="saving peer manifest"):
                service.set_mod_tier(
                    "test_game", uid_a, DeployOrderTier.TAIL, profile_id="default", auto_relink=True
                )
        assert emitted_events == []
        _assert_initial_state()

        # 5. Applying a HEAD reorder with a missing staging source restores DB and disk
        stashed_src = isolated_test_game_env["tmp_path"] / "stashed_beta.archive"
        src_b.replace(stashed_src)
        try:
            with pytest.raises(FileNotFoundError):
                service.apply_deploy_orders(
                    "test_game",
                    [(uid_b, DeployOrderTier.HEAD, 1, 100), (uid_a, DeployOrderTier.HEAD, 2, 110)],
                    profile_id="default",
                )
            assert emitted_events == []
        finally:
            stashed_src.replace(src_b)
        _assert_initial_state()

        # 6. renumber_orders + manifest failure rolls back DB order and deployed files
        with monkeypatch.context() as mp:
            save_calls = 0
            mp.setattr(DeploymentManifest, "save", fail_second_manifest_save)
            with pytest.raises(OSError, match="saving peer manifest"):
                service.renumber_orders("test_game", profile_id="default", step_size=50)
        assert emitted_events == []
        _assert_initial_state()

        # 6b. If DB order restoration ALSO fails during rollback, journal is retained for recovery
        with monkeypatch.context() as mp:
            mp.setattr(service.relink_service, "_deploy_single_file", fail_first_deploy)

            def fail_db_restore(*_a: object, **_kw: object) -> None:
                raise RuntimeError("Simulated SQLite lock during order rollback")

            mp.setattr(db.deploy_order, "restore_profile_orders", fail_db_restore)
            with pytest.raises(OSError, match="first write") as exc_info:
                service.set_mod_order("test_game", uid_a, 350, profile_id="default")
            assert any(
                "Database order rollback failed" in n
                for n in getattr(exc_info.value, "__notes__", [])
            )
            retained_txns = [
                p for s_d in (mod_a, mod_b, mod_c) for p in s_d.glob(".dmm_relink_txn_*.json")
            ]
            assert len(retained_txns) == 1
        assert emitted_events == []
        # Next operation replays the retained journal's db_rollback before running, restoring 100!
        assert service.recover_game_interrupted_relinks("test_game") == 1
        _assert_initial_state()

        # 7. Unpatched apply_deploy_orders swap + unpin commits cleanly and emits once
        service.apply_deploy_orders(
            "test_game",
            [
                (uid_b, DeployOrderTier.HEAD, 1, 100),
                (uid_a, DeployOrderTier.HEAD, 2, 200),
                (uid_c, DeployOrderTier.UNORDERED, 0, None),
            ],
            profile_id="default",
        )
        assert len(emitted_events) == 1
        assert emitted_events[0].game_id == "test_game"
        assert _order_tuples() == [
            (uid_b, DeployOrderTier.HEAD, 1, 100),
            (uid_a, DeployOrderTier.HEAD, 2, 200),
        ]
        _assert_deployed_provider(mod_out / "0100_shared.archive", src_b, "BETA_SHARED", strategy)
        _assert_deployed_provider(mod_out / "0200_shared.archive", src_a, "ALPHA_SHARED", strategy)
        _assert_deployed_provider(mod_out / "extra.archive", src_c, "GAMMA_EXTRA", strategy)
    finally:
        unsub()


def test_sequential_sort_body_and_order_commit_failure_rolls_back_deployed_files(
    isolated_test_game_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """sort_body_by_conflicts and relink_all_orders to_persist DB commit failures roll back
    sequential deployed files and manifests without emitting DeployOrderUpdated.
    """
    db: DatabaseManager = isolated_test_game_env["db"]
    staging_root: Path = isolated_test_game_env["staging_root"]
    game_dir: Path = isolated_test_game_env["game_dir"]
    mod_out = game_dir / "archive" / "pc" / "mod"
    mod_out.mkdir(parents=True, exist_ok=True)

    seq_plugin = _make_prefix_plugin(game_dir, order_strategy="sequential_index")
    plugin_registry.register(seq_plugin)

    uid_a = _allocate_mod_uid(db, "test_game", "201")
    uid_b = _allocate_mod_uid(db, "test_game", "202")

    mod_a = staging_root / f"SeqAlpha_{uid_a}"
    src_a = mod_a / "archive" / "pc" / "mod" / "data0.archive"
    src_a.parent.mkdir(parents=True)
    src_a.write_text("SEQ_ALPHA", encoding="utf-8")
    (mod_a / ".dmm_staged").write_text("seq_a.zip", encoding="utf-8")

    mod_b = staging_root / f"SeqBeta_{uid_b}"
    src_b = mod_b / "archive" / "pc" / "mod" / "data0.archive"
    src_b.parent.mkdir(parents=True)
    src_b.write_text("SEQ_BETA", encoding="utf-8")
    (mod_b / ".dmm_staged").write_text("seq_b.zip", encoding="utf-8")

    db.save_local_file("test_game", uid_a, "seq_a.zip", status=ModStatus.ENABLED)
    db.save_local_file("test_game", uid_b, "seq_b.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata("test_game", uid_a, {"name": "Seq Alpha"})
    db.save_mod_metadata("test_game", uid_b, {"name": "Seq Beta"})

    # Deploy initial sequential files (data0 = Alpha, data1 = Beta) with empty mod_deploy_order
    # so relink_all_orders exercises its `to_persist` DB order commit hook!
    stage_mod(mod_a, game_dir, plugin=seq_plugin, order_index=0, tier=DeployOrderTier.BODY)
    m_a = DeploymentManifest.load(mod_a / ".dmm_manifest.json")
    assert m_a is not None
    # Deploy Beta at data1 so both coexist cleanly
    dest_b_init = mod_out / "data1.archive"
    dest_b_init.symlink_to(src_b)
    m_b = DeploymentManifest(
        mod_uid=uid_b,
        file_name="seq_b.zip",
        deployed_files=[
            type(m_a.deployed_files[0])(
                rel_path="archive/pc/mod/data1.archive",
                source_rel_path="archive/pc/mod/data0.archive",
                strategy="symlink",
                target_root="game_root",
            )
        ],
    )
    m_b.save(mod_b / ".dmm_manifest.json")

    service = DeployOrderService(db)
    emitted: list[DeployOrderUpdated] = []
    unsub = event_bus.subscribe(DeployOrderUpdated, emitted.append)

    try:
        # 1. Inject DB failure inside set_batch_mod_orders during relink_all_orders commit_hook
        # while reordering (Beta before Alpha via uid_b at HEAD 100, uid_a missing -> to_persist)
        db.deploy_order.set_mod_tier(
            "test_game", "default", uid_b, tier=DeployOrderTier.HEAD, tier_index=1, order_index=100
        )

        def fail_batch_commit(*_a: object, **_kw: object) -> None:
            raise RuntimeError("Simulated SQLite commit failure in to_persist")

        with monkeypatch.context() as mp:
            mp.setattr(db.deploy_order, "set_batch_mod_orders", fail_batch_commit)
            with pytest.raises(RuntimeError, match="to_persist"):
                service.relink_all_orders("test_game", profile_id="default", plugin=seq_plugin)

        # Filesystem swap (data0<-Beta, data1<-Alpha) was rolled back completely!
        assert (mod_out / "data0.archive").resolve() == src_a.resolve()
        assert (mod_out / "data1.archive").resolve() == src_b.resolve()
        assert [
            str(r["mod_uid"]) for r in db.deploy_order.get_ordered_mods("test_game", "default")
        ] == [uid_b]

        # 2. Seed BODY order [uid_a, uid_b] and overwrite edge uid_a > uid_b (under last_wins,
        # sort_body_by_conflicts reorders BODY to [uid_b, uid_a]); inject manifest failure!
        db.deploy_order.set_batch_mod_orders(
            "test_game",
            "default",
            [
                (uid_a, DeployOrderTier.BODY, 1, 1000),
                (uid_b, DeployOrderTier.BODY, 2, 1010),
            ],
        )
        db.overwrites.set_mod_overwrite("test_game", "default", uid_a, uid_b)

        orig_save = DeploymentManifest.save
        saves = 0

        def fail_second_save(self_m: DeploymentManifest, m_path: Path) -> None:
            nonlocal saves
            saves += 1
            if saves == 2:
                raise OSError(errno.ENOSPC, "No space during sort_body_by_conflicts")
            orig_save(self_m, m_path)

        with monkeypatch.context() as mp:
            mp.setattr(DeploymentManifest, "save", fail_second_save)
            with pytest.raises(OSError, match="sort_body_by_conflicts"):
                service.sort_body_by_conflicts("test_game", profile_id="default")

        assert emitted == []
        assert [
            (str(r["mod_uid"]), int(r["order_index"]))
            for r in db.deploy_order.get_ordered_mods("test_game", "default")
        ] == [(uid_a, 1000), (uid_b, 1010)]
        assert (mod_out / "data0.archive").resolve() == src_a.resolve()
        assert (mod_out / "data1.archive").resolve() == src_b.resolve()

        # Unpatched sort_body_by_conflicts commits cleanly and emits once
        service.sort_body_by_conflicts("test_game", profile_id="default")
        assert [
            str(r["mod_uid"]) for r in db.deploy_order.get_ordered_mods("test_game", "default")
        ] == [uid_b, uid_a]
        assert len(emitted) == 1
        assert (mod_out / "data0.archive").resolve() == src_b.resolve()
        assert (mod_out / "data1.archive").resolve() == src_a.resolve()
    finally:
        unsub()


def test_load_order_conflict_winner_change_rolls_back_orders_overwrites_and_suppresses_signal(
    isolated_test_game_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """ConflictService.apply_conflict_resolution (LOAD_ORDER) restores mod_deploy_order,
    mod_overwrites, manifests, and deployed prefixes (including shifted tier peers) on failure
    without emitting DeployOrderUpdated.
    """
    db: DatabaseManager = isolated_test_game_env["db"]
    staging_root: Path = isolated_test_game_env["staging_root"]
    game_dir: Path = isolated_test_game_env["game_dir"]
    plugin = _make_prefix_plugin(game_dir, strategy="copy", rule="last_wins")
    plugin_registry.register(plugin)

    manager = ModManager(db=db)
    request.addfinalizer(manager.close)
    cs = manager.conflict_service

    uid_a = _allocate_mod_uid(db, "test_game", "301")
    uid_b = _allocate_mod_uid(db, "test_game", "302")
    uid_peer = _allocate_mod_uid(db, "test_game", "303")

    mod_a = staging_root / f"ConfAlpha_{uid_a}"
    src_a = mod_a / "archive" / "pc" / "mod" / "shared.archive"
    src_a.parent.mkdir(parents=True)
    src_a.write_text("CONF_ALPHA", encoding="utf-8")
    (mod_a / ".dmm_staged").write_text("ca.zip", encoding="utf-8")

    mod_b = staging_root / f"ConfBeta_{uid_b}"
    src_b = mod_b / "archive" / "pc" / "mod" / "shared.archive"
    src_b.parent.mkdir(parents=True)
    src_b.write_text("CONF_BETA", encoding="utf-8")
    (mod_b / ".dmm_staged").write_text("cb.zip", encoding="utf-8")

    mod_peer = staging_root / f"ConfPeer_{uid_peer}"
    src_peer = mod_peer / "archive" / "pc" / "mod" / "peer.archive"
    src_peer.parent.mkdir(parents=True)
    src_peer.write_text("CONF_PEER", encoding="utf-8")
    (mod_peer / ".dmm_staged").write_text("cp.zip", encoding="utf-8")

    for uid, zname, title in (
        (uid_a, "ca.zip", "Conf Alpha"),
        (uid_b, "cb.zip", "Conf Beta"),
        (uid_peer, "cp.zip", "Conf Peer"),
    ):
        db.save_local_file("test_game", uid, zname, status=ModStatus.ENABLED)
        db.save_mod_metadata("test_game", uid, {"name": title})

    # Pre-state: uid_a at TAIL 9010 (winner), uid_b at HEAD 100, uid_peer at HEAD 200,
    # plus a pre-existing overwrite edge uid_a > uid_b that LOAD_ORDER resolution clears.
    db.deploy_order.set_batch_mod_orders(
        "test_game",
        "default",
        [
            (uid_b, DeployOrderTier.HEAD, 1, 100),
            (uid_peer, DeployOrderTier.HEAD, 2, 200),
            (uid_a, DeployOrderTier.TAIL, 1, 9010),
        ],
    )
    db.overwrites.set_mod_overwrite("test_game", "default", uid_a, uid_b)

    stage_mod(mod_b, game_dir, plugin=plugin, order_index=100, tier=DeployOrderTier.HEAD)
    stage_mod(mod_peer, game_dir, plugin=plugin, order_index=200, tier=DeployOrderTier.HEAD)
    stage_mod(mod_a, game_dir, plugin=plugin, order_index=9010, tier=DeployOrderTier.TAIL)

    mod_out = game_dir / "archive" / "pc" / "mod"
    stage_map = {uid_a: mod_a, uid_b: mod_b, uid_peer: mod_peer}

    emitted: list[DeployOrderUpdated] = []
    unsub = event_bus.subscribe(DeployOrderUpdated, emitted.append)
    orig_save = DeploymentManifest.save
    saves = 0

    def fail_on_second_save(self_m: DeploymentManifest, m_path: Path) -> None:
        nonlocal saves
        saves += 1
        if saves == 2:
            raise OSError(errno.ENOSPC, "Simulated disk full mid conflict relink")
        orig_save(self_m, m_path)

    try:
        with monkeypatch.context() as mp:
            mp.setattr(DeploymentManifest, "save", fail_on_second_save)
            with pytest.raises(OSError, match="mid conflict relink"):
                cs.apply_conflict_resolution(
                    game_id="test_game",
                    profile_id="default",
                    dominant_id=uid_b,
                    competing_selectors=[uid_a, uid_b],
                    stage_dir_getter=stage_map.get,
                    collision_type=CollisionType.LOAD_ORDER,
                )

        assert emitted == []
        # Both mod_deploy_order and mod_overwrites are 100% restored!
        assert [
            (str(r["mod_uid"]), str(r["tier"]), int(r["tier_index"]), int(r["order_index"]))
            for r in db.deploy_order.get_ordered_mods("test_game", "default")
        ] == [
            (uid_b, DeployOrderTier.HEAD, 1, 100),
            (uid_peer, DeployOrderTier.HEAD, 2, 200),
            (uid_a, DeployOrderTier.TAIL, 1, 9010),
        ]
        assert db.overwrites.snapshot_profile_overwrites("test_game", "default") == [
            [uid_a, uid_b, "", ""]
        ]
        assert sorted(p.name for p in mod_out.iterdir()) == [
            "0100_shared.archive",
            "0200_peer.archive",
            "~9010_shared.archive",
        ]
        assert (mod_out / "0100_shared.archive").read_text(encoding="utf-8") == "CONF_BETA"
        assert (mod_out / "0200_peer.archive").read_text(encoding="utf-8") == "CONF_PEER"
        assert (mod_out / "~9010_shared.archive").read_text(encoding="utf-8") == "CONF_ALPHA"

        # Unpatched call succeeds, compacts uid_peer to HEAD 100 (0100_peer.archive), and emits once
        cs.apply_conflict_resolution(
            game_id="test_game",
            profile_id="default",
            dominant_id=uid_b,
            competing_selectors=[uid_a, uid_b],
            stage_dir_getter=stage_map.get,
            collision_type=CollisionType.LOAD_ORDER,
        )
        assert len(emitted) == 1
        assert db.overwrites.snapshot_profile_overwrites("test_game", "default") == []
        assert (mod_out / "0100_peer.archive").read_text(encoding="utf-8") == "CONF_PEER"
        assert (mod_out / "0110_shared.archive").read_text(encoding="utf-8") == "CONF_ALPHA"
        assert (mod_out / "~9000_shared.archive").read_text(encoding="utf-8") == "CONF_BETA"
    finally:
        unsub()


@pytest.mark.parametrize("strategy", ["symlink", "copy"])
def test_physical_conflict_winner_change_rolls_back_deployed_winner_manifests_and_overwrites(
    isolated_test_game_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    strategy: str,
    request,
) -> None:
    """ConflictService.apply_conflict_resolution (PHYSICAL) restores the prior deployed winner,
    manifests, and mod_overwrites when restaging the new dominant mod fails mid-flight.
    """
    db: DatabaseManager = isolated_test_game_env["db"]
    staging_root: Path = isolated_test_game_env["staging_root"]
    game_dir: Path = isolated_test_game_env["game_dir"]
    plugin = _make_prefix_plugin(game_dir, strategy=strategy)
    plugin_registry.register(plugin)

    cs = ConflictService(db)
    request.addfinalizer(cs.close)
    uid_a = _allocate_mod_uid(db, "test_game", "401")
    uid_b = _allocate_mod_uid(db, "test_game", "402")

    # Mod A has BOTH shared.reds and zzz_extra.reds so failing on the 2nd file in stage_mod
    # triggers stage_mod's partial cleanup AFTER shared.reds was already overwritten!
    mod_a = staging_root / f"PhysAlpha_{uid_a}"
    (mod_a / "r6" / "scripts").mkdir(parents=True)
    src_a_shared = mod_a / "r6" / "scripts" / "shared.reds"
    src_a_extra = mod_a / "r6" / "scripts" / "zzz_extra.reds"
    src_a_shared.write_text("ALPHA_SCRIPT", encoding="utf-8")
    src_a_extra.write_text("ALPHA_EXTRA", encoding="utf-8")
    (mod_a / ".dmm_staged").write_text("pa.zip", encoding="utf-8")

    mod_b = staging_root / f"PhysBeta_{uid_b}"
    (mod_b / "r6" / "scripts").mkdir(parents=True)
    src_b_shared = mod_b / "r6" / "scripts" / "shared.reds"
    src_b_shared.write_text("BETA_WINNER_SCRIPT", encoding="utf-8")
    (mod_b / ".dmm_staged").write_text("pb.zip", encoding="utf-8")

    db.save_local_file("test_game", uid_a, "pa.zip", status=ModStatus.ENABLED)
    db.save_local_file("test_game", uid_b, "pb.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata("test_game", uid_a, {"name": "Phys Alpha"})
    db.save_mod_metadata("test_game", uid_b, {"name": "Phys Beta"})

    stage_map = {uid_a: mod_a, uid_b: mod_b}
    # Initial winner: uid_b > uid_a (established via apply_conflict_resolution so manifests match)
    stage_mod(
        mod_a,
        game_dir,
        plugin=plugin,
        conflict_service=cs,
        game_id="test_game",
        profile_id="default",
    )
    stage_mod(
        mod_b,
        game_dir,
        plugin=plugin,
        conflict_service=cs,
        game_id="test_game",
        profile_id="default",
    )
    cs.apply_conflict_resolution(
        game_id="test_game",
        profile_id="default",
        dominant_id=uid_b,
        competing_selectors=[uid_a, uid_b],
        stage_dir_getter=stage_map.get,
        collision_type=CollisionType.PHYSICAL,
    )

    deployed_shared = game_dir / "r6" / "scripts" / "shared.reds"
    assert deployed_shared.read_text(encoding="utf-8") == "BETA_WINNER_SCRIPT"

    strategy_cls = SymlinkStrategy if strategy == "symlink" else CopyStrategy
    orig_deploy = strategy_cls.deploy

    def fail_on_alpha_extra(self_s: Any, src: Path, dst: Path, *args: Any, **kwargs: Any) -> None:
        if src.resolve() == src_a_extra.resolve():
            raise OSError(errno.ENOSPC, "Disk full deploying second file of dominant mod")
        orig_deploy(self_s, src, dst, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(strategy_cls, "deploy", fail_on_alpha_extra)
        with pytest.raises(OSError, match="second file of dominant mod"):
            cs.apply_conflict_resolution(
                game_id="test_game",
                profile_id="default",
                dominant_id=uid_a,
                competing_selectors=[uid_a, uid_b],
                stage_dir_getter=stage_map.get,
                collision_type=CollisionType.PHYSICAL,
            )

    # Prior winner (Mod B), manifests, and mod_overwrites are completely intact!
    assert deployed_shared.exists()
    _assert_deployed_provider(deployed_shared, src_b_shared, "BETA_WINNER_SCRIPT", strategy)
    assert db.overwrites.snapshot_profile_overwrites("test_game", "default") == [
        [uid_b, uid_a, "", ""]
    ]
    mb_after = DeploymentManifest.load(mod_b / ".dmm_manifest.json")
    ma_after = DeploymentManifest.load(mod_a / ".dmm_manifest.json")
    assert mb_after is not None and ma_after is not None
    assert mb_after.deployed_files[0].overridden_by is None
    shared_rec_a = next(
        r for r in ma_after.deployed_files if r.rel_path == "r6/scripts/shared.reds"
    )
    assert shared_rec_a.overridden_by == uid_b
    assert list(mod_a.glob(".dmm_relink_*")) == []
    assert list(mod_b.glob(".dmm_relink_*")) == []


def test_activate_profile_without_loadout_relinks_orders_strips_unordered_prefixes_and_rolls_back(
    isolated_test_game_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """ModManager.activate_profile(..., apply_loadout=False) relinks target profile orders
    (including stripping stale prefixes for UNORDERED mods), rejects missing profiles cleanly,
    and rolls back without emitting ProfileActivated on either relink or DB failure.
    """
    db: DatabaseManager = isolated_test_game_env["db"]
    staging_root: Path = isolated_test_game_env["staging_root"]
    game_dir: Path = isolated_test_game_env["game_dir"]
    plugin = _make_prefix_plugin(game_dir)
    plugin_registry.register(plugin)

    manager = ModManager(db=db)
    request.addfinalizer(manager.close)
    uid_a = _allocate_mod_uid(db, "test_game", "501")
    uid_b = _allocate_mod_uid(db, "test_game", "502")

    mod_a = staging_root / f"ProfAlpha_{uid_a}"
    src_a = mod_a / "archive" / "pc" / "mod" / "alpha.archive"
    src_a.parent.mkdir(parents=True)
    src_a.write_text("PROF_ALPHA", encoding="utf-8")
    (mod_a / ".dmm_staged").write_text("pa.zip", encoding="utf-8")

    mod_b = staging_root / f"ProfBeta_{uid_b}"
    src_b = mod_b / "archive" / "pc" / "mod" / "beta.archive"
    src_b.parent.mkdir(parents=True)
    src_b.write_text("PROF_BETA", encoding="utf-8")
    (mod_b / ".dmm_staged").write_text("pb.zip", encoding="utf-8")

    db.save_local_file("test_game", uid_a, "pa.zip", status=ModStatus.ENABLED)
    db.save_local_file("test_game", uid_b, "pb.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata("test_game", uid_a, {"name": "Prof Alpha"})
    db.save_mod_metadata("test_game", uid_b, {"name": "Prof Beta"})

    # Profile 'default': uid_a at HEAD 100 (0100_alpha.archive),
    # uid_b at TAIL 9010 (~9010_beta.archive)
    db.deploy_order.set_batch_mod_orders(
        "test_game",
        "default",
        [
            (uid_a, DeployOrderTier.HEAD, 1, 100),
            (uid_b, DeployOrderTier.TAIL, 1, 9010),
        ],
    )
    stage_mod(mod_a, game_dir, plugin=plugin, order_index=100, tier=DeployOrderTier.HEAD)
    stage_mod(mod_b, game_dir, plugin=plugin, order_index=9010, tier=DeployOrderTier.TAIL)

    # Profile 'alt_order': uid_a at HEAD 200 (0200_alpha.archive), uid_b UNORDERED (beta.archive)
    manager.create_profile("test_game", "alt_order", "Alt Order")
    db.deploy_order.set_batch_mod_orders(
        "test_game",
        "alt_order",
        [(uid_a, DeployOrderTier.HEAD, 1, 200)],
    )

    mod_out = game_dir / "archive" / "pc" / "mod"
    activated_events: list[ProfileActivated] = []
    unsub = event_bus.subscribe(ProfileActivated, activated_events.append)

    try:
        # 1. Missing profile raises ValueError without clearing 'default' active flag
        with pytest.raises(ValueError, match="does not exist"):
            manager.activate_profile("test_game", "nonexistent_profile", apply_loadout=False)
        active = manager.get_active_profile("test_game")
        assert active is not None and active["profile_id"] == "default"
        assert activated_events == []

        # 2. Relink failure aborts before DB profile activation and suppresses ProfileActivated
        def fail_save(_self_m: DeploymentManifest, _m_path: Path) -> None:
            raise OSError(errno.ENOSPC, "Disk full relinking for alt_order")

        with monkeypatch.context() as mp:
            mp.setattr(DeploymentManifest, "save", fail_save)
            with pytest.raises(OSError, match="relinking for alt_order"):
                manager.activate_profile("test_game", "alt_order", apply_loadout=False)

        active = manager.get_active_profile("test_game")
        assert active is not None and active["profile_id"] == "default"
        assert activated_events == []
        assert sorted(p.name for p in mod_out.iterdir()) == [
            "0100_alpha.archive",
            "~9010_beta.archive",
        ]

        # 3. DB set_active_profile failure AFTER relinking rolls deployed files back to 'default'!
        def fail_db_activate(*_a: object, **_kw: object) -> None:
            raise RuntimeError("Simulated DB error setting active profile")

        with monkeypatch.context() as mp:
            mp.setattr(db.profiles, "set_active_profile", fail_db_activate)
            with pytest.raises(RuntimeError, match="setting active profile"):
                manager.activate_profile("test_game", "alt_order", apply_loadout=False)

        active = manager.get_active_profile("test_game")
        assert active is not None and active["profile_id"] == "default"
        assert activated_events == []
        assert sorted(p.name for p in mod_out.iterdir()) == [
            "0100_alpha.archive",
            "~9010_beta.archive",
        ]

        # 4. Unpatched switch succeeds, strips ~9010_ prefix on uid_b,
        #    and emits ProfileActivated once
        manager.activate_profile("test_game", "alt_order", apply_loadout=False)
        active = manager.get_active_profile("test_game")
        assert active is not None and active["profile_id"] == "alt_order"
        assert [e.profile_id for e in activated_events] == ["alt_order"]
        assert sorted(p.name for p in mod_out.iterdir()) == [
            "0200_alpha.archive",
            "beta.archive",
        ]
    finally:
        unsub()


def test_apply_profile_loadout_rolls_back_multi_step_switch_preserving_source_profile(
    isolated_test_game_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """ProfileService.apply_profile_loadout (and ModManager.activate_profile(apply_loadout=True))
    executes multi-mod prefix reorders atomically, rolls back disables/enables/reorders on failure,
    preserves the source profile's saved mod_profile_states and mod_deploy_order, and never emits
    ProfileActivated for the failed target profile.
    """
    db: DatabaseManager = isolated_test_game_env["db"]
    downloads_root: Path = isolated_test_game_env["downloads_root"]
    game_dir: Path = isolated_test_game_env["game_dir"]
    plugin = _make_prefix_plugin(game_dir)
    plugin_registry.register(plugin)

    manager = ModManager(db=db)
    request.addfinalizer(manager.close)
    uid_a = _allocate_mod_uid(db, "test_game", "601")
    uid_b = _allocate_mod_uid(db, "test_game", "602")
    uid_c = _allocate_mod_uid(db, "test_game", "603")

    _write_zip_archive(downloads_root / "moda.zip", {"archive/pc/mod/a.archive": "PAYLOAD_A"})
    _write_zip_archive(downloads_root / "modb.zip", {"archive/pc/mod/b.archive": "PAYLOAD_B"})
    _write_zip_archive(downloads_root / "modc.zip", {"archive/pc/mod/c.archive": "PAYLOAD_C"})

    for uid, zname, title in (
        (uid_a, "moda.zip", "Mod A"),
        (uid_b, "modb.zip", "Mod B"),
        (uid_c, "modc.zip", "Mod C"),
    ):
        db.save_local_file("test_game", uid, zname, status=ModStatus.DOWNLOADED)
        db.save_mod_metadata("test_game", uid, {"name": title})
        db.set_active_file("test_game", uid, title, zname)

    # Default profile: Mod A (HEAD 100) + Mod B (HEAD 200) enabled, Mod C downloaded
    db.deploy_order.set_batch_mod_orders(
        "test_game",
        "default",
        [
            (uid_a, DeployOrderTier.HEAD, 1, 100),
            (uid_b, DeployOrderTier.HEAD, 2, 200),
        ],
    )
    manager.enable_mod("test_game", uid_a, "Mod A", "moda.zip", profile_id="default")
    manager.enable_mod("test_game", uid_b, "Mod B", "modb.zip", profile_id="default")
    manager.profile_service.save_current_loadout_to_profile(
        "test_game", "default", manager.get_local_mods("test_game")
    )

    default_states_before = dict(manager.profile_service.get_profile_states("test_game", "default"))
    default_orders_before = db.deploy_order.snapshot_profile_orders("test_game", "default")

    # Target profile: Mod A disabled, Mod B enabled at HEAD 300 (reorder!),
    # Mod C enabled at TAIL 9010
    manager.create_profile("test_game", "target_prof", "Target Profile")
    manager.profile_service.save_current_loadout_to_profile(
        "test_game",
        "target_prof",
        [
            {"mod_uid": uid_a, "file_name": "moda.zip", "status": ModStatus.DISABLED},
            {"mod_uid": uid_b, "file_name": "modb.zip", "status": ModStatus.ENABLED},
            {"mod_uid": uid_c, "file_name": "modc.zip", "status": ModStatus.ENABLED},
        ],
    )
    db.deploy_order.set_batch_mod_orders(
        "test_game",
        "target_prof",
        [
            (uid_b, DeployOrderTier.HEAD, 1, 300),
            (uid_c, DeployOrderTier.TAIL, 1, 9010),
        ],
    )

    mod_out = game_dir / "archive" / "pc" / "mod"
    activated_events: list[ProfileActivated] = []
    unsub = event_bus.subscribe(ProfileActivated, activated_events.append)

    try:
        # 1. Fail during Step 4 (to_reorder) after Mod A was disabled and Mod C was enabled
        orig_relink_mods = manager.deploy_order_service.relink_mods

        def fail_reorder_step(*_a: object, **_kw: object) -> dict[str, list[Path]]:
            raise OSError(errno.ENOSPC, "Disk full during profile to_reorder")

        with monkeypatch.context() as mp:
            mp.setattr(manager.deploy_order_service, "relink_mods", fail_reorder_step)
            with pytest.raises(RuntimeError, match="Failed switching to profile 'target_prof'"):
                manager.activate_profile("test_game", "target_prof", apply_loadout=True)

        assert activated_events == []
        active = manager.get_active_profile("test_game")
        assert active is not None and active["profile_id"] == "default"
        assert sorted(p.name for p in mod_out.iterdir()) == [
            "0100_a.archive",
            "0200_b.archive",
        ]
        assert (
            manager.profile_service.get_profile_states("test_game", "default")
            == default_states_before
        )
        assert (
            db.deploy_order.snapshot_profile_orders("test_game", "default") == default_orders_before
        )

        # 2. Fail during final set_active_profile AFTER Step 4 (to_reorder) moved Mod B to 0300_
        def fail_final_activate(*_a: object, **_kw: object) -> None:
            raise RuntimeError("DB failure committing profile activation")

        with monkeypatch.context() as mp:
            mp.setattr(db.profiles, "set_active_profile", fail_final_activate)
            with pytest.raises(RuntimeError, match="DB failure committing profile activation"):
                manager.activate_profile("test_game", "target_prof", apply_loadout=True)

        assert activated_events == []
        active = manager.get_active_profile("test_game")
        assert active is not None and active["profile_id"] == "default"
        assert sorted(p.name for p in mod_out.iterdir()) == [
            "0100_a.archive",
            "0200_b.archive",
        ]
        assert (
            manager.profile_service.get_profile_states("test_game", "default")
            == default_states_before
        )

        # 3. Unpatched profile switch succeeds cleanly
        res = manager.activate_profile("test_game", "target_prof", apply_loadout=True)
        assert res is not None
        assert res["disabled"] == 1 and res["enabled"] == 1 and res["reordered"] == 1
        assert [e.profile_id for e in activated_events] == ["target_prof"]
        assert sorted(p.name for p in mod_out.iterdir()) == [
            "0300_b.archive",
            "~9010_c.archive",
        ]
        assert orig_relink_mods is not None
    finally:
        unsub()


def test_apply_profile_loadout_sequential_post_switch_sync_failure_propagates_and_rolls_back(
    isolated_test_game_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Under sequential_index strategy, _sync_post_switch relink_all_orders errors propagate,
    roll back applied enables/disables, preserve the active profile, and suppress ProfileActivated.
    """
    db: DatabaseManager = isolated_test_game_env["db"]
    downloads_root: Path = isolated_test_game_env["downloads_root"]
    game_dir: Path = isolated_test_game_env["game_dir"]
    seq_plugin = _make_prefix_plugin(game_dir, order_strategy="sequential_index")
    plugin_registry.register(seq_plugin)

    manager = ModManager(db=db)
    request.addfinalizer(manager.close)
    uid_a = _allocate_mod_uid(db, "test_game", "651")
    uid_b = _allocate_mod_uid(db, "test_game", "652")
    _write_zip_archive(downloads_root / "seqa.zip", {"archive/pc/mod/alpha.archive": "SEQ_A"})
    _write_zip_archive(downloads_root / "seqb.zip", {"archive/pc/mod/beta.archive": "SEQ_B"})

    for uid, zname, title in (
        (uid_a, "seqa.zip", "Seq A"),
        (uid_b, "seqb.zip", "Seq B"),
    ):
        db.save_local_file("test_game", uid, zname, status=ModStatus.DOWNLOADED)
        db.save_mod_metadata("test_game", uid, {"name": title})
        db.set_active_file("test_game", uid, title, zname)

    db.deploy_order.set_batch_mod_orders(
        "test_game",
        "default",
        [
            (uid_a, DeployOrderTier.HEAD, 1, 100),
            (uid_b, DeployOrderTier.HEAD, 2, 200),
        ],
    )
    manager.enable_mod("test_game", uid_a, "Seq A", "seqa.zip", profile_id="default")
    manager.enable_mod("test_game", uid_b, "Seq B", "seqb.zip", profile_id="default")
    manager.deploy_order_service.relink_all_orders("test_game", profile_id="default")
    manager.profile_service.save_current_loadout_to_profile(
        "test_game", "default", manager.get_local_mods("test_game")
    )
    default_states_before = dict(manager.profile_service.get_profile_states("test_game", "default"))

    manager.create_profile("test_game", "seq_prof", "Sequential Profile")
    manager.profile_service.save_current_loadout_to_profile(
        "test_game",
        "seq_prof",
        [
            {"mod_uid": uid_a, "file_name": "seqa.zip", "status": ModStatus.DISABLED},
            {"mod_uid": uid_b, "file_name": "seqb.zip", "status": ModStatus.ENABLED},
        ],
    )
    db.deploy_order.set_batch_mod_orders(
        "test_game",
        "seq_prof",
        [(uid_b, DeployOrderTier.HEAD, 2, 200)],
    )

    mod_out = game_dir / "archive" / "pc" / "mod"
    activated_events: list[ProfileActivated] = []
    unsub = event_bus.subscribe(ProfileActivated, activated_events.append)
    orig_relink_all = manager.deploy_order_service.relink_all_orders

    def fail_sync_relink_all(*args: Any, **kwargs: Any) -> dict[str, list[Path]]:
        if kwargs.get("profile_id") == "seq_prof":
            raise OSError(errno.ENOSPC, "Disk full in _sync_post_switch sequential relink")
        return orig_relink_all(*args, **kwargs)

    try:
        with monkeypatch.context() as mp:
            mp.setattr(manager.deploy_order_service, "relink_all_orders", fail_sync_relink_all)
            with pytest.raises(
                RuntimeError, match="_sync_post_switch sequential relink"
            ) as seq_exc:
                manager.activate_profile("test_game", "seq_prof", apply_loadout=True)
            assert isinstance(seq_exc.value.__cause__, OSError)

        assert activated_events == []
        active_seq = manager.get_active_profile("test_game")
        assert active_seq is not None and active_seq["profile_id"] == "default"
        assert (
            manager.profile_service.get_profile_states("test_game", "default")
            == default_states_before
        )
        assert sorted(p.name for p in mod_out.iterdir()) == ["data0.archive", "data1.archive"]
    finally:
        unsub()


def test_per_game_deployment_lock_serializes_concurrent_lifecycle_callers_without_batch_deadlock(
    isolated_test_game_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """ModManager._get_deployment_lock(game) is shared with standalone services on the same DB,
    allows BatchModService worker pools to complete without deadlocking, and strictly serializes
    concurrent order-setter, conflict-winner, and profile-switch operations.
    """
    db: DatabaseManager = isolated_test_game_env["db"]
    downloads_root: Path = isolated_test_game_env["downloads_root"]
    staging_root: Path = isolated_test_game_env["staging_root"]
    game_dir: Path = isolated_test_game_env["game_dir"]
    plugin = _make_prefix_plugin(game_dir)
    plugin_registry.register(plugin)

    manager = ModManager(db=db)
    request.addfinalizer(manager.close)
    standalone_order_svc = DeployOrderService(db)
    assert manager._get_deployment_lock("test_game") is db.get_deployment_lock("test_game")

    uid_a = _allocate_mod_uid(db, "test_game", "701")
    uid_b = _allocate_mod_uid(db, "test_game", "702")
    _write_zip_archive(downloads_root / "lock_a.zip", {"archive/pc/mod/shared.archive": "LOCK_A"})
    _write_zip_archive(downloads_root / "lock_b.zip", {"archive/pc/mod/shared.archive": "LOCK_B"})

    for uid, zname, title in (
        (uid_a, "lock_a.zip", "Lock A"),
        (uid_b, "lock_b.zip", "Lock B"),
    ):
        db.save_local_file("test_game", uid, zname, status=ModStatus.DOWNLOADED)
        db.save_mod_metadata("test_game", uid, {"name": title})
        db.set_active_file("test_game", uid, title, zname)

    db.deploy_order.set_batch_mod_orders(
        "test_game",
        "default",
        [
            (uid_a, DeployOrderTier.HEAD, 1, 100),
            (uid_b, DeployOrderTier.HEAD, 2, 200),
        ],
    )

    # 1. BatchModService worker pool completes cleanly while parent thread holds game RLock
    batch_res = manager.enable_mods_batch(
        "test_game",
        [(uid_a, "Lock A", "lock_a.zip"), (uid_b, "Lock B", "lock_b.zip")],
        max_workers=2,
    )
    assert len(batch_res.successful) == 2 and batch_res.failed == []

    manager.create_profile("test_game", "prof_second", "Second Profile")
    db.deploy_order.set_batch_mod_orders(
        "test_game",
        "prof_second",
        [
            (uid_a, DeployOrderTier.HEAD, 1, 150),
            (uid_b, DeployOrderTier.HEAD, 2, 250),
        ],
    )

    # 2. Deterministic barrier serialization across set_mod_order, conflict resolution,
    #    and profile switch
    entered_order_deploy = threading.Event()
    release_order_deploy = threading.Event()
    trace: list[str] = []
    trace_lock = threading.Lock()

    from dunamodmanager.core.services.relink_service import RelinkService

    orig_deploy_single = RelinkService._deploy_single_file
    paused_once = False

    def hooked_deploy_single(
        self_svc: RelinkService,
        source_path: Path,
        dest_path: Path,
        strategy_name: str,
    ) -> str:
        nonlocal paused_once
        if not paused_once and ".dmm_new" in dest_path.name:
            paused_once = True
            with trace_lock:
                trace.append("order_deploy_inside_lock")
            entered_order_deploy.set()
            assert release_order_deploy.wait(timeout=5.0)
        return orig_deploy_single(self_svc, source_path, dest_path, strategy_name)

    monkeypatch.setattr(RelinkService, "_deploy_single_file", hooked_deploy_single)

    errors: list[BaseException] = []

    def _run_order_worker() -> None:
        try:
            standalone_order_svc.set_mod_order("test_game", uid_a, 300, profile_id="default")
            with trace_lock:
                trace.append("order_complete")
        except BaseException as exc:
            errors.append(exc)

    stage_dirs = {d.name.rsplit("_", 1)[-1]: d for d in staging_root.iterdir() if d.is_dir()}
    conflict_started = threading.Event()
    profile_started = threading.Event()

    def _run_conflict_worker() -> None:
        try:
            conflict_started.set()
            manager.conflict_service.apply_conflict_resolution(
                game_id="test_game",
                profile_id="default",
                dominant_id=uid_b,
                competing_selectors=[uid_a, uid_b],
                stage_dir_getter=stage_dirs.get,
                collision_type=CollisionType.LOAD_ORDER,
            )
            with trace_lock:
                trace.append("conflict_complete")
        except BaseException as exc:
            errors.append(exc)

    def _run_profile_worker() -> None:
        try:
            profile_started.set()
            manager.activate_profile("test_game", "prof_second", apply_loadout=True)
            with trace_lock:
                trace.append("profile_complete")
        except BaseException as exc:
            errors.append(exc)

    t_order = threading.Thread(target=_run_order_worker)
    t_conflict = threading.Thread(target=_run_conflict_worker)
    t_profile = threading.Thread(target=_run_profile_worker)
    started_threads: list[threading.Thread] = []
    try:
        t_order.start()
        started_threads.append(t_order)
        assert entered_order_deploy.wait(timeout=5.0)

        t_conflict.start()
        started_threads.append(t_conflict)
        t_profile.start()
        started_threads.append(t_profile)
        assert conflict_started.wait(timeout=5.0)
        assert profile_started.wait(timeout=5.0)
        # Conflict and profile workers cannot complete while t_order holds the per-game RLock!
        with trace_lock:
            assert trace == ["order_deploy_inside_lock"]
    finally:
        release_order_deploy.set()
        for thread in started_threads:
            thread.join(timeout=5.0)

    assert not t_order.is_alive() and not t_conflict.is_alive() and not t_profile.is_alive()
    assert errors == []
    assert trace[0] == "order_deploy_inside_lock"
    assert trace[1] == "order_complete"
    assert set(trace[2:]) == {"conflict_complete", "profile_complete"}


def test_process_interruption_recovery_restores_filesystem_and_db_across_lifecycle_entry_points(
    isolated_test_game_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Abrupt mid-commit process termination (bypassing `except Exception`) during:
      (1) DeployOrderService.apply_deploy_orders -> replayed by launch_game
      (2) ConflictService.apply_conflict_resolution (LOAD_ORDER) -> replayed by cleanup pipeline
      (3) ConflictService.apply_conflict_resolution (PHYSICAL) -> replayed by activate_profile
    restores deployed files, manifests, mod_deploy_order, and mod_overwrites to pre-kill state.
    """
    db: DatabaseManager = isolated_test_game_env["db"]
    staging_root: Path = isolated_test_game_env["staging_root"]
    game_dir: Path = isolated_test_game_env["game_dir"]
    exe_path = game_dir / "bin" / "game_runner"
    exe_path.parent.mkdir(parents=True)
    exe_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

    target = LaunchTarget(
        id="vanilla",
        name="Test Game",
        runner="direct",
        executable="bin/game_runner",
        requires_steam=False,
    )
    plugin = _make_prefix_plugin(game_dir, strategy="copy", launch_targets=[target])
    plugin_registry.register(plugin)

    manager = ModManager(db=db)
    request.addfinalizer(manager.close)
    uid_a = _allocate_mod_uid(db, "test_game", "801")
    uid_b = _allocate_mod_uid(db, "test_game", "802")

    mod_a = staging_root / f"KillAlpha_{uid_a}"
    (mod_a / "archive" / "pc" / "mod").mkdir(parents=True)
    (mod_a / "r6" / "scripts").mkdir(parents=True)
    src_a_arch = mod_a / "archive" / "pc" / "mod" / "shared.archive"
    src_a_script = mod_a / "r6" / "scripts" / "shared.reds"
    src_a_arch.write_text("KILL_ALPHA_ARCH", encoding="utf-8")
    src_a_script.write_text("KILL_ALPHA_SCRIPT", encoding="utf-8")
    (mod_a / ".dmm_staged").write_text("ka.zip", encoding="utf-8")

    mod_b = staging_root / f"KillBeta_{uid_b}"
    (mod_b / "archive" / "pc" / "mod").mkdir(parents=True)
    (mod_b / "r6" / "scripts").mkdir(parents=True)
    src_b_arch = mod_b / "archive" / "pc" / "mod" / "shared.archive"
    src_b_script = mod_b / "r6" / "scripts" / "shared.reds"
    src_b_arch.write_text("KILL_BETA_ARCH", encoding="utf-8")
    src_b_script.write_text("KILL_BETA_SCRIPT", encoding="utf-8")
    (mod_b / ".dmm_staged").write_text("kb.zip", encoding="utf-8")

    db.save_local_file("test_game", uid_a, "ka.zip", status=ModStatus.ENABLED)
    db.save_local_file("test_game", uid_b, "kb.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata("test_game", uid_a, {"name": "Kill Alpha"})
    db.save_mod_metadata("test_game", uid_b, {"name": "Kill Beta"})

    db.deploy_order.set_batch_mod_orders(
        "test_game",
        "default",
        [
            (uid_a, DeployOrderTier.HEAD, 1, 100),
            (uid_b, DeployOrderTier.HEAD, 2, 200),
        ],
    )
    db.overwrites.set_mod_overwrite("test_game", "default", uid_b, uid_a)

    stage_mod(
        mod_a,
        game_dir,
        plugin=plugin,
        order_index=100,
        tier=DeployOrderTier.HEAD,
        conflict_service=manager.conflict_service,
        game_id="test_game",
        profile_id="default",
    )
    stage_mod(
        mod_b,
        game_dir,
        plugin=plugin,
        order_index=200,
        tier=DeployOrderTier.HEAD,
        conflict_service=manager.conflict_service,
        game_id="test_game",
        profile_id="default",
    )

    mod_out = game_dir / "archive" / "pc" / "mod"
    deployed_script = game_dir / "r6" / "scripts" / "shared.reds"
    orig_save = DeploymentManifest.save

    # --- Case 1: Abrupt kill mid-`apply_deploy_orders` -> recovered on `launch_game` ---
    saves = 0

    def kill_after_first_save(self_m: DeploymentManifest, m_path: Path) -> None:
        nonlocal saves
        saves += 1
        orig_save(self_m, m_path)
        if saves == 1:
            raise _SimulatedProcessKill("SIGKILL mid order-setter commit")

    with monkeypatch.context() as mp:
        mp.setattr(DeploymentManifest, "save", kill_after_first_save)
        with pytest.raises(_SimulatedProcessKill):
            manager.deploy_order_service.apply_deploy_orders(
                "test_game",
                [
                    (uid_b, DeployOrderTier.HEAD, 1, 100),
                    (uid_a, DeployOrderTier.HEAD, 2, 200),
                ],
                profile_id="default",
            )

    # Confirm DB has the uncommitted post-mutation rows while journal remains on disk
    assert [
        (str(r["mod_uid"]), int(r["order_index"]))
        for r in db.deploy_order.get_ordered_mods("test_game", "default")
    ] == [(uid_b, 100), (uid_a, 200)]
    assert (
        len(list(mod_a.glob(".dmm_relink_txn_*.json")) + list(mod_b.glob(".dmm_relink_txn_*.json")))
        == 1
    )

    launch_verified = False

    def fake_launch_executable(
        _plugin: Any, _dep_root: Path | None, target: LaunchTarget | None = None, **_kwargs: Any
    ) -> LaunchResult:
        nonlocal launch_verified
        # By the time the executable launches, both disk AND DB order are already restored!
        assert (mod_out / "0100_shared.archive").read_text(encoding="utf-8") == "KILL_ALPHA_ARCH"
        assert (mod_out / "0200_shared.archive").read_text(encoding="utf-8") == "KILL_BETA_ARCH"
        assert [
            (str(r["mod_uid"]), int(r["order_index"]))
            for r in db.deploy_order.get_ordered_mods("test_game", "default")
        ] == [(uid_a, 100), (uid_b, 200)]
        launch_verified = True
        return LaunchResult(game_id="test_game", target=target or LaunchTarget(id="v", name="v"))

    with monkeypatch.context() as mp:
        mp.setattr(manager.launcher_service, "_launch_executable", fake_launch_executable)
        manager.launch_game("test_game")
    assert launch_verified is True
    assert list(mod_a.glob(".dmm_relink_*")) == [] and list(mod_b.glob(".dmm_relink_*")) == []

    # --- Case 2: Abrupt kill mid-LOAD_ORDER conflict resolution -> cleanup pipeline ---
    saves = 0
    stage_map = {uid_a: mod_a, uid_b: mod_b}
    with monkeypatch.context() as mp:
        mp.setattr(DeploymentManifest, "save", kill_after_first_save)
        with pytest.raises(_SimulatedProcessKill):
            manager.conflict_service.apply_conflict_resolution(
                game_id="test_game",
                profile_id="default",
                dominant_id=uid_b,
                competing_selectors=[uid_a, uid_b],
                stage_dir_getter=stage_map.get,
                collision_type=CollisionType.LOAD_ORDER,
            )

    # Overwrite table was cleared before the kill; cleanup pipeline replays journal & restores it!
    assert db.overwrites.snapshot_profile_overwrites("test_game", "default") == []
    cleanup_summary = run_deferred_cleanup_pipeline(db, full_sweep=False)
    assert cleanup_summary["relink_journals_recovered"] == 1
    assert db.overwrites.snapshot_profile_overwrites("test_game", "default") == [
        [uid_b, uid_a, "", ""]
    ]
    assert [
        (str(r["mod_uid"]), str(r["tier"]), int(r["order_index"]))
        for r in db.deploy_order.get_ordered_mods("test_game", "default")
    ] == [
        (uid_a, DeployOrderTier.HEAD, 100),
        (uid_b, DeployOrderTier.HEAD, 200),
    ]
    assert (mod_out / "0100_shared.archive").read_text(encoding="utf-8") == "KILL_ALPHA_ARCH"
    assert (mod_out / "0200_shared.archive").read_text(encoding="utf-8") == "KILL_BETA_ARCH"

    # --- Case 3: Abrupt kill mid-PHYSICAL conflict resolution -> profile activation ---
    # A Python exception still unwinds finally blocks. Use a separate process
    # exiting without cleanup to exercise the persisted recovery journal.
    child_code = textwrap.dedent(
        """\
        import os
        import sys
        from pathlib import Path
        from dunamodmanager.core.config import config
        from dunamodmanager.core.db.manager import DatabaseManager
        from dunamodmanager.core.manager import ModManager
        from dunamodmanager.core.plugins.registry import plugin_registry
        from dunamodmanager.core.plugins.strategies import CopyStrategy
        from dunamodmanager.core.services.conflict_service import CollisionType
        from tests.integration.services.test_deployment_lifecycle_recovery import (
            _make_prefix_plugin,
        )

        db_path, staging_path, game_path, uid_a, uid_b = sys.argv[1:]
        staging_root = Path(staging_path)
        config.staging_root = staging_root.parent
        plugin_registry.register(_make_prefix_plugin(Path(game_path), strategy="copy"))
        manager = ModManager(db=DatabaseManager(Path(db_path)))
        mod_a = staging_root / f"KillAlpha_{uid_a}"
        mod_b = staging_root / f"KillBeta_{uid_b}"
        source = mod_a / "r6" / "scripts" / "shared.reds"
        original_deploy = CopyStrategy.deploy

        def exit_after_overwrite(self, src, dst, *args, **kwargs):
            original_deploy(self, src, dst, *args, **kwargs)
            if src.resolve() == source.resolve():
                os._exit(77)

        CopyStrategy.deploy = exit_after_overwrite
        manager.conflict_service.apply_conflict_resolution(
            game_id="test_game", profile_id="default", dominant_id=uid_a,
            competing_selectors=[uid_a, uid_b],
            stage_dir_getter={uid_a: mod_a, uid_b: mod_b}.get,
            collision_type=CollisionType.PHYSICAL,
        )
        """
    )
    killed = subprocess.run(
        [
            sys.executable,
            "-c",
            child_code,
            str(db.db_path),
            str(staging_root),
            str(game_dir),
            uid_a,
            uid_b,
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert killed.returncode == 77, killed.stderr

    # Confirm shared.reds and mod_overwrites were mutated before the kill
    assert deployed_script.read_text(encoding="utf-8") == "KILL_ALPHA_SCRIPT"
    assert db.overwrites.snapshot_profile_overwrites("test_game", "default") == [
        [uid_a, uid_b, "", ""]
    ]

    # Switching profile (apply_loadout=False) replays the journal FIRST,
    # restoring Beta winner + overwrites!
    manager.create_profile("test_game", "prof_after_kill", "After Kill")
    db.deploy_order.set_batch_mod_orders(
        "test_game",
        "prof_after_kill",
        [
            (uid_a, DeployOrderTier.HEAD, 1, 100),
            (uid_b, DeployOrderTier.HEAD, 2, 200),
        ],
    )
    manager.activate_profile("test_game", "prof_after_kill", apply_loadout=False)

    assert deployed_script.read_text(encoding="utf-8") == "KILL_BETA_SCRIPT"
    assert db.overwrites.snapshot_profile_overwrites("test_game", "default") == [
        [uid_b, uid_a, "", ""]
    ]
    assert list(mod_a.glob(".dmm_relink_*")) == [] and list(mod_b.glob(".dmm_relink_*")) == []


@pytest.mark.parametrize("strategy", ["symlink", "hardlink", "copy"])
def test_lifecycle_rollback_and_commit_cleanup_fail_closed_on_parent_swap(
    isolated_test_game_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    strategy: str,
    request,
) -> None:
    """Mid-operation destination parent replacement during disable rollback or commit cleanup
    preserves outside files, retains and identifies relocated backups, and releases locks cleanly.
    """
    from dunamodmanager.core.staging import disable_mod

    db: DatabaseManager = isolated_test_game_env["db"]
    tmp_path: Path = isolated_test_game_env["tmp_path"]
    staging_root: Path = isolated_test_game_env["staging_root"]
    game_dir: Path = isolated_test_game_env["game_dir"]
    plugin = _make_prefix_plugin(game_dir, strategy=strategy)
    plugin_registry.register(plugin)

    manager = ModManager(db=db)
    request.addfinalizer(manager.close)
    uid = _allocate_mod_uid(db, "test_game", "901")
    mod_dir = staging_root / f"BoundaryMod_{uid}"
    src_file = mod_dir / "archive" / "pc" / "mod" / "payload.archive"
    src_file.parent.mkdir(parents=True)
    src_file.write_bytes(b"MANAGED_LIFECYCLE_BYTES")
    (mod_dir / ".dmm_staged").write_text("boundary.zip", encoding="utf-8")
    db.save_local_file("test_game", uid, "boundary.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata("test_game", uid, {"name": "Boundary Mod"})

    stage_mod(mod_dir, game_dir, plugin=plugin)
    deployed_parent = game_dir / "archive" / "pc" / "mod"
    outside_rollback = tmp_path / "outside_rollback"
    outside_rollback.mkdir()
    outside_sentinel = outside_rollback / "payload.archive"
    outside_sentinel.write_bytes(b"OUTSIDE_SENTINEL_BYTES")

    # 1. Parent swapped to outside symlink before disable fails -> rollback fails closed.
    orig_unlink = Path.unlink
    swapped_rollback = False

    def swap_parent_on_manifest_unlink(self_p: Path, missing_ok: bool = False) -> None:
        nonlocal swapped_rollback
        if self_p == mod_dir / ".dmm_manifest.json" and not swapped_rollback:
            swapped_rollback = True
            deployed_parent.rename(game_dir / "archive" / "pc" / "mod_moved_rb")
            deployed_parent.symlink_to(outside_rollback, target_is_directory=True)
            raise OSError(errno.ENOSPC, "disk full after parent swap")
        orig_unlink(self_p, missing_ok=missing_ok)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "unlink", swap_parent_on_manifest_unlink)
        with pytest.raises(RuntimeError, match="restoration failed") as rb_exc:
            with manager._get_deployment_lock("test_game"):
                disable_mod(mod_dir, game_dir, plugin=plugin, redeploy_fallbacks=False)

    assert outside_sentinel.read_bytes() == b"OUTSIDE_SENTINEL_BYTES"
    moved_rb_dir = game_dir / "archive" / "pc" / "mod_moved_rb"
    rb_backups = list(moved_rb_dir.glob(".dmm_rollback_*"))
    assert len(rb_backups) == 1
    assert str(rb_backups[0]) in str(rb_exc.value)
    if strategy == "symlink":
        assert rb_backups[0].is_symlink()
        assert rb_backups[0].resolve() == src_file.resolve()
    else:
        assert rb_backups[0].read_bytes() == b"MANAGED_LIFECYCLE_BYTES"

    # Per-game deployment lock was released cleanly and recovery entry points remain usable.
    lock = manager._get_deployment_lock("test_game")
    assert lock.acquire(blocking=False)
    lock.release()
    assert manager.deploy_order_service.recover_game_interrupted_relinks("test_game") == 0

    # 2. Restore layout and verify commit cleanup fails closed when parent is swapped before exit.
    deployed_parent.unlink()
    for stale in rb_backups:
        stale.unlink()
    moved_rb_dir.rmdir()
    stage_mod(mod_dir, game_dir, plugin=plugin)

    outside_commit = tmp_path / "outside_commit"
    outside_commit.mkdir()
    outside_commit_sentinel = outside_commit / "keep_outside.txt"
    outside_commit_sentinel.write_bytes(b"OUTSIDE_COMMIT_BYTES")

    swapped_commit = False

    def swap_parent_on_commit_manifest_unlink(self_p: Path, missing_ok: bool = False) -> None:
        nonlocal swapped_commit
        orig_unlink(self_p, missing_ok=missing_ok)
        if self_p == mod_dir / ".dmm_manifest.json" and not swapped_commit:
            swapped_commit = True
            deployed_parent.rename(game_dir / "archive" / "pc" / "mod_moved_commit")
            deployed_parent.symlink_to(outside_commit, target_is_directory=True)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "unlink", swap_parent_on_commit_manifest_unlink)
        with pytest.raises(RuntimeError, match="commit cleanup failed") as commit_exc:
            with manager._get_deployment_lock("test_game"):
                disable_mod(mod_dir, game_dir, plugin=plugin, redeploy_fallbacks=False)

    assert outside_commit_sentinel.read_bytes() == b"OUTSIDE_COMMIT_BYTES"
    moved_commit_dir = game_dir / "archive" / "pc" / "mod_moved_commit"
    commit_backups = list(moved_commit_dir.glob(".dmm_rollback_*"))
    assert len(commit_backups) == 1
    assert str(commit_backups[0]) in str(commit_exc.value)
    assert lock.acquire(blocking=False)
    lock.release()


def test_concurrent_batch_disable_sharing_nested_empty_ancestors_commits_cleanly(
    isolated_test_game_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Parallel disable mutations settle before commit prunes their shared ancestors."""
    from dunamodmanager.core.staging import DeploymentTransaction

    db: DatabaseManager = isolated_test_game_env["db"]
    staging_root: Path = isolated_test_game_env["staging_root"]
    game_dir: Path = isolated_test_game_env["game_dir"]
    plugin = _make_prefix_plugin(game_dir, strategy="copy")
    plugin_registry.register(plugin)

    manager = ModManager(db=db)
    request.addfinalizer(manager.close)
    uid_a = _allocate_mod_uid(db, "test_game", "951")
    uid_b = _allocate_mod_uid(db, "test_game", "952")

    mod_a = staging_root / f"SharedAncA_{uid_a}"
    src_a = mod_a / "r6" / "scripts" / "shared_leaf" / "alpha.reds"
    src_a.parent.mkdir(parents=True)
    src_a.write_text("ALPHA", encoding="utf-8")
    (mod_a / ".dmm_staged").write_text("sa.zip", encoding="utf-8")

    mod_b = staging_root / f"SharedAncB_{uid_b}"
    src_b = mod_b / "r6" / "scripts" / "shared_leaf" / "beta.reds"
    src_b.parent.mkdir(parents=True)
    src_b.write_text("BETA", encoding="utf-8")
    (mod_b / ".dmm_staged").write_text("sb.zip", encoding="utf-8")

    for uid, zname, title, sdir in (
        (uid_a, "sa.zip", "SharedAncA", mod_a),
        (uid_b, "sb.zip", "SharedAncB", mod_b),
    ):
        db.save_local_file("test_game", uid, zname, status=ModStatus.ENABLED)
        db.save_mod_metadata("test_game", uid, {"name": title})
        db.set_active_file("test_game", uid, title, zname)
        stage_mod(sdir, game_dir, plugin=plugin)

    workers_settled = threading.Barrier(2)
    completed: set[str] = set()
    completed_lock = threading.Lock()
    caller_thread = threading.get_ident()
    cleanup_calls = 0
    orig_disable = manager.disable_mod
    orig_cleanup = DeploymentTransaction._cleanup_transaction_parents

    def synchronized_disable(game_name: str, uid: str, *args: Any, **kwargs: Any) -> None:
        orig_disable(game_name, uid, *args, **kwargs)
        with completed_lock:
            completed.add(uid)
        workers_settled.wait(timeout=5.0)

    def cleanup_after_workers(
        self_tx: DeploymentTransaction, errors: list[str], *args: Any, **kwargs: Any
    ) -> set[Path]:
        nonlocal cleanup_calls
        cleanup_calls += 1
        assert completed == {uid_a, uid_b}
        assert threading.get_ident() == caller_thread
        return orig_cleanup(self_tx, errors, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(manager, "disable_mod", synchronized_disable)
        mp.setattr(DeploymentTransaction, "_cleanup_transaction_parents", cleanup_after_workers)
        batch_res = manager.disable_mods_batch(
            "test_game",
            [(uid_a, "SharedAncA", "sa.zip"), (uid_b, "SharedAncB", "sb.zip")],
            max_workers=2,
        )

    assert len(batch_res.successful) == 2
    assert batch_res.failed == []
    assert cleanup_calls >= 2
    assert db.get_local_file_status("test_game", "sa.zip") == ModStatus.DISABLED
    assert db.get_local_file_status("test_game", "sb.zip") == ModStatus.DISABLED
    assert not (game_dir / "r6").exists()
