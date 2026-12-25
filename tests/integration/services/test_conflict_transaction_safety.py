"""Conflict transactions preserve providers, order, and recoverable state on failure."""

from __future__ import annotations

import errno
import json
import os
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import DeployOrderTier, ModStatus
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentRule, DeployOrderConfig
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services import relink_transaction
from dunamodmanager.core.services.conflict_service import CollisionType, ConflictService
from dunamodmanager.core.services.deploy_order_service import DeployOrderService
from dunamodmanager.core.staging import stage_mod
from tests.unit.identity_support import seed_identity


@dataclass
class ConflictEnvironment:
    db: DatabaseManager
    plugin: BaseGamePlugin
    service: ConflictService
    stages: dict[str, Path]
    root: Path
    alpha: str
    beta: str

    def resolve(self) -> None:
        self.service.apply_conflict_resolution(
            game_id=self.plugin.domain_name,
            profile_id="default",
            dominant_id=self.alpha,
            competing_selectors=list(self.stages),
            stage_dir_getter=self.stages.get,
            collision_type=CollisionType.PHYSICAL,
        )

    def manifests(self) -> dict[str, str]:
        return {
            uid: (directory / ".dmm_manifest.json").read_text()
            for uid, directory in self.stages.items()
        }

    def assert_manifests_restored(self, before: dict[str, str]) -> None:
        after = self.manifests()
        assert set(after) == set(before)
        for uid, raw_before in before.items():
            data_before = json.loads(raw_before)
            data_after = json.loads(after[uid])
            files_before = data_before.pop("deployed_files")
            files_after = data_after.pop("deployed_files")
            assert data_after == data_before
            assert len(files_after) == len(files_before)
            for rec_before, rec_after in zip(files_before, files_after, strict=True):
                if rec_before["strategy"] == "copy" and "dest_ino" in rec_before:
                    if rec_after["dest_ino"] != rec_before["dest_ino"]:
                        live = os.lstat(self.root / rec_after["rel_path"])
                        assert (rec_after["dest_dev"], rec_after["dest_ino"]) == (
                            live.st_dev,
                            live.st_ino,
                        ), f"{uid} {rec_after['rel_path']}"
                        for key in ("dest_dev", "dest_ino", "dest_size", "dest_mtime_ns"):
                            rec_before.pop(key, None)
                            rec_after.pop(key, None)
                assert rec_after == rec_before


@pytest.fixture
def conflict_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request):
    root = tmp_path / "game"
    root.mkdir()
    staging = tmp_path / "staging"
    staging.mkdir()
    domain = "test_game"
    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    db.profiles.ensure_default_profile(domain)
    plugin = BaseGamePlugin(
        game_id=domain,
        domain_name=domain,
        display_name="Test Game",
        deployment_root=root,
        deployment_rules=[DeploymentRule(pattern="**", strategy="copy")],
        deploy_order=DeployOrderConfig(
            enabled=True,
            target_patterns=["assets/*.pak"],
            prefix_format="{index:04d}_",
            tail_prefix_format="~{index:04d}_",
        ),
    )
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _: staging)
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda _: plugin)
    service = ConflictService(db)
    request.addfinalizer(service.close)
    alpha = "2df141d1-4517-5148-8259-ba73a581f972"
    beta = "c2408a40-9ab7-5be3-a727-eee836d96fe0"
    stages = {}
    for uid, title in [(alpha, "Alpha"), (beta, "Beta")]:
        seed_identity(db, uid, domain)
        directory = staging / f"{title}_{uid}"
        for relative in ["assets/asset.pak", "config/settings.ini"]:
            source = directory / relative
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text(title)
        (directory / ".dmm_staged").write_text(f"{title}.zip")
        db.save_local_file(domain, uid, f"{title}.zip", status=ModStatus.ENABLED)
        db.save_mod_metadata(domain, uid, {"name": title})
        stages[uid] = directory
    db.deploy_order.set_batch_mod_orders(
        domain,
        "default",
        [(alpha, DeployOrderTier.HEAD, 1, 10), (beta, DeployOrderTier.TAIL, 1, 20)],
    )
    for uid, index, tier in [(alpha, 10, DeployOrderTier.HEAD), (beta, 20, DeployOrderTier.TAIL)]:
        stage_mod(stages[uid], root, plugin=plugin, order_index=index, tier=tier)
    db.overwrites.set_mod_overwrite(domain, "default", beta, alpha)
    env = ConflictEnvironment(db, plugin, service, stages, root, alpha, beta)
    return env


def _fail_after_dominant_stage(
    env: ConflictEnvironment, monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    def deploy(directory: Path, *args: Any, **kwargs: Any):
        result = stage_mod(directory, *args, **kwargs)
        if directory == env.stages[env.alpha]:
            raise error
        return result

    monkeypatch.setattr("dunamodmanager.core.staging.stage_mod", deploy)


def test_physical_resolution_preserves_orderable_names(conflict_env: ConflictEnvironment) -> None:
    env = conflict_env
    env.resolve()
    assert (env.root / "config/settings.ini").read_text() == "Alpha"
    assert (env.root / "assets/0010_asset.pak").read_text() == "Alpha"
    assert (env.root / "assets/~0020_asset.pak").read_text() == "Beta"
    assert not (env.root / "assets/asset.pak").exists()


def test_physical_resolution_does_not_create_ignored_parent_directories(
    conflict_env: ConflictEnvironment,
) -> None:
    env = conflict_env
    env.plugin.deployment_rules.insert(0, DeploymentRule(pattern="ignored/**", strategy="ignore"))
    source = env.stages[env.alpha] / "ignored/deep/readme.txt"
    source.parent.mkdir(parents=True)
    source.write_text("ignored")
    env.resolve()
    assert not (env.root / "ignored").exists()
    assert (env.root / "config/settings.ini").read_text() == "Alpha"


def test_physical_resolution_failure_restores_files_manifests_and_created_dirs(
    conflict_env: ConflictEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = conflict_env
    before = env.manifests()
    source = env.stages[env.alpha] / "new/nested/extra.txt"
    source.parent.mkdir(parents=True)
    source.write_text("new")
    _fail_after_dominant_stage(env, monkeypatch, OSError(errno.ENOSPC, "disk full"))
    with pytest.raises(OSError, match="disk full"):
        env.resolve()
    assert (env.root / "config/settings.ini").read_text() == "Beta"
    assert (env.root / "assets/0010_asset.pak").read_text() == "Alpha"
    assert (env.root / "assets/~0020_asset.pak").read_text() == "Beta"
    env.assert_manifests_restored(before)
    assert not (env.root / "new").exists()
    assert env.db.overwrites.snapshot_profile_overwrites(env.plugin.domain_name, "default") == [
        [env.beta, env.alpha, "", ""]
    ]
    assert not list(env.root.rglob("*.dmm_bak"))
    assert not any(list(directory.glob(".dmm_relink_*")) for directory in env.stages.values())


class InterruptedDeployment(BaseException):
    """Bypass normal exception rollback to exercise the persisted transaction."""


def test_physical_journal_replay_restores_files_manifests_and_created_dirs(
    conflict_env: ConflictEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = conflict_env
    before = env.manifests()
    source = env.stages[env.alpha] / "new/nested/extra.txt"
    source.parent.mkdir(parents=True)
    source.write_text("new")
    _fail_after_dominant_stage(env, monkeypatch, InterruptedDeployment())
    with pytest.raises(InterruptedDeployment):
        env.resolve()
    assert (env.root / "config/settings.ini").read_text() == "Alpha"
    journal = next(env.stages[env.beta].glob(".dmm_relink_txn_*.json"))
    payload = json.loads(journal.read_text())
    assert payload["target_roots"] == [{"root": str(env.root), "resolved": str(env.root)}]
    assert payload["created_dirs"] == [str(env.root / "new"), str(env.root / "new/nested")]
    assert all(entry["staging_dir_resolved"] for entry in payload["manifest_backups"])
    recovery = DeployOrderService(env.db)
    assert recovery.recover_interrupted_relinks(env.stages.values()) == 1
    assert (env.root / "config/settings.ini").read_text() == "Beta"
    env.assert_manifests_restored(before)
    assert not (env.root / "new").exists()
    assert not journal.exists()
    assert recovery.recover_interrupted_relinks(env.stages.values()) == 0
    assert env.db.overwrites.snapshot_profile_overwrites(env.plugin.domain_name, "default") == [
        [env.beta, env.alpha, "", ""]
    ]


def test_physical_rollback_preserves_database_recovery_snapshot(
    conflict_env: ConflictEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = conflict_env
    _fail_after_dominant_stage(env, monkeypatch, OSError(errno.ENOSPC, "disk full"))

    def deny_restore(*_args: Any) -> None:
        raise PermissionError(errno.EACCES, "database unavailable")

    monkeypatch.setattr(env.db.overwrites, "restore_profile_overwrites", deny_restore)
    with pytest.raises(OSError, match="disk full"):
        env.resolve()
    ledger = next(env.stages[env.beta].glob(".dmm_relink_recovery_*.json"))
    payload = json.loads(ledger.read_text())
    assert payload["db_rollback"] == {
        "game_id": env.plugin.domain_name,
        "profile_id": "default",
        "overwrites": [[env.beta, env.alpha, "", ""]],
    }
    assert (env.root / "config/settings.ini").read_text() == "Beta"


def test_physical_rollback_refuses_relocated_target_root(
    conflict_env: ConflictEnvironment, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env = conflict_env
    outside = tmp_path / "outside"
    (outside / "config").mkdir(parents=True)
    sentinel = outside / "config/settings.ini"
    sentinel.write_text("external")
    moved = tmp_path / "moved_game"

    def deploy(directory: Path, *args: Any, **kwargs: Any):
        result = stage_mod(directory, *args, **kwargs)
        if directory == env.stages[env.alpha]:
            env.root.rename(moved)
            env.root.symlink_to(outside, target_is_directory=True)
            raise OSError(errno.ENOSPC, "disk full")
        return result

    monkeypatch.setattr("dunamodmanager.core.staging.stage_mod", deploy)
    with pytest.raises(OSError, match="disk full"):
        env.resolve()
    assert sentinel.read_text() == "external"
    assert list(moved.rglob("*.dmm_bak"))
    ledger = next(env.stages[env.beta].glob(".dmm_relink_recovery_*.json"))
    assert json.loads(ledger.read_text())["retained_backups"]


@pytest.mark.parametrize("initial_symlink", [False, True])
def test_physical_restage_refuses_changed_root_between_components(
    conflict_env: ConflictEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    initial_symlink: bool,
) -> None:
    env = conflict_env
    outside = tmp_path / "outside"
    (outside / "config").mkdir(parents=True)
    sentinel = outside / "config/settings.ini"
    sentinel.write_text("external")
    moved = tmp_path / "moved_game"
    if initial_symlink:
        env.root.rename(moved)
        env.root.symlink_to(moved, target_is_directory=True)
    staged = []

    def deploy(directory: Path, *args: Any, **kwargs: Any):
        staged.append(directory)
        result = stage_mod(directory, *args, **kwargs)
        if directory == env.stages[env.beta]:
            if initial_symlink:
                env.root.unlink()
            else:
                env.root.rename(moved)
            env.root.symlink_to(outside, target_is_directory=True)
        return result

    monkeypatch.setattr("dunamodmanager.core.staging.stage_mod", deploy)
    with pytest.raises(ValueError, match="escapes target root"):
        env.resolve()
    assert staged == [env.stages[env.beta]]
    assert sentinel.read_text() == "external"


def test_physical_journal_replay_refuses_symlinked_target_ancestor(
    conflict_env: ConflictEnvironment, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env = conflict_env
    _fail_after_dominant_stage(env, monkeypatch, InterruptedDeployment())
    with pytest.raises(InterruptedDeployment):
        env.resolve()
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "settings.ini"
    sentinel.write_text("external")
    moved = env.root / "saved_config"
    (env.root / "config").rename(moved)
    (env.root / "config").symlink_to(outside, target_is_directory=True)
    with pytest.raises(RuntimeError, match="must not be a symlink"):
        DeployOrderService(env.db).recover_interrupted_relinks(env.stages.values())
    assert sentinel.read_text() == "external"
    assert list(moved.glob("*.dmm_bak"))
    assert list(env.stages[env.beta].glob(".dmm_relink_recovery_*.json"))


def test_physical_replay_preserves_journal_when_staging_ancestor_moves(
    conflict_env: ConflictEnvironment, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env = conflict_env
    _fail_after_dominant_stage(env, monkeypatch, InterruptedDeployment())
    with pytest.raises(InterruptedDeployment):
        env.resolve()
    journal = next(env.stages[env.beta].glob(".dmm_relink_txn_*.json"))
    staging = env.stages[env.beta].parent
    outside = tmp_path / "outside"
    for directory in env.stages.values():
        external = outside / directory.name
        external.mkdir(parents=True)
        (external / ".dmm_manifest.json").write_text("external manifest")
    outside_journal = outside / env.stages[env.beta].name / journal.name
    outside_journal.write_text("external journal")
    saved_staging = tmp_path / "saved_staging"
    restore = relink_transaction.restore_backup_entry
    relocated = False

    def relocate_after_restore(backup: Path, target: Path) -> None:
        nonlocal relocated
        restore(backup, target)
        if not relocated:
            staging.rename(saved_staging)
            staging.symlink_to(outside, target_is_directory=True)
            relocated = True

    monkeypatch.setattr(relink_transaction, "restore_backup_entry", relocate_after_restore)
    with pytest.raises(ValueError, match="escapes staging directory"):
        DeployOrderService(env.db).recover_interrupted_relinks(env.stages.values())
    assert outside_journal.read_text() == "external journal"
    assert (saved_staging / env.stages[env.beta].name / journal.name).is_file()
    assert all(
        (outside / directory.name / ".dmm_manifest.json").read_text() == "external manifest"
        for directory in env.stages.values()
    )
    assert not list(outside.rglob(".dmm_relink_recovery_*.json"))


@pytest.mark.parametrize("single_mod", [False, True])
def test_relink_sync_failure_restores_files_orders_and_manifests(
    conflict_env: ConflictEnvironment, monkeypatch: pytest.MonkeyPatch, single_mod: bool
) -> None:
    env = conflict_env
    service = DeployOrderService(env.db)
    before = env.manifests()
    prior_orders = env.db.deploy_order.snapshot_profile_orders(env.plugin.domain_name, "default")

    def deny_sync(*_args: Any) -> None:
        assert (env.root / "assets/0050_asset.pak").read_text() == "Alpha"
        raise PermissionError(errno.EACCES, "cannot synchronize load order")

    monkeypatch.setattr(service, "_sync_order_files", deny_sync)
    with pytest.raises(PermissionError, match="cannot synchronize load order"):
        if single_mod:
            service.set_mod_order(
                env.plugin.domain_name,
                env.alpha,
                50,
                tier=DeployOrderTier.HEAD,
                profile_id="default",
            )
        else:
            service.apply_deploy_orders(
                env.plugin.domain_name,
                [(env.alpha, DeployOrderTier.HEAD, 1, 50)],
                profile_id="default",
            )
    assert (env.root / "assets/0010_asset.pak").read_text() == "Alpha"
    assert not os.path.lexists(env.root / "assets/0050_asset.pak")
    assert env.manifests() == before
    assert (
        env.db.deploy_order.snapshot_profile_orders(env.plugin.domain_name, "default")
        == prior_orders
    )


def test_replay_existing_on_disk_journal_variants_restores_fs_and_db(
    conflict_env: ConflictEnvironment,
) -> None:
    """Existing on-disk v1 journals (db-only, legacy without target_roots, and full) replay."""
    env = conflict_env
    domain = env.plugin.domain_name
    stage_alpha = env.stages[env.alpha]
    recovery = DeployOrderService(env.db)

    # 1. Pre-Phase-1 / narrowed db_rollback-only journal (omits target_roots).
    prior_orders = env.db.deploy_order.snapshot_profile_orders(domain, "default")
    prior_overwrites = env.db.overwrites.snapshot_profile_overwrites(domain, "default")
    env.db.deploy_order.set_mod_order(domain, "default", env.alpha, 99, tier=DeployOrderTier.HEAD)
    env.db.overwrites.remove_mod_overwrite(domain, "default", env.beta, env.alpha)

    db_only_journal = stage_alpha / ".dmm_relink_txn_dbonly000001.json"
    db_only_journal.write_text(
        json.dumps(
            {
                "version": 1,
                "op_id": "dbonly000001",
                "recorded_at": 1700000000.0,
                "staging_dirs": [str(stage_alpha)],
                "temp_files": [],
                "entry_backups": [],
                "new_only_targets": [],
                "manifest_backups": [],
                "created_dirs": [],
                "db_rollback": {
                    "game_id": domain,
                    "profile_id": "default",
                    "deploy_orders": prior_orders,
                    "overwrites": prior_overwrites,
                },
            }
        ),
        encoding="utf-8",
    )
    assert recovery.recover_interrupted_relinks([stage_alpha]) == 1
    assert not db_only_journal.exists()
    assert env.db.deploy_order.snapshot_profile_orders(domain, "default") == prior_orders
    assert env.db.overwrites.snapshot_profile_overwrites(domain, "default") == prior_overwrites

    # 2. Legacy journal omitting target_roots and staging_dir_resolved.
    target_file = env.root / "config" / "settings.ini"
    backup_file = env.root / "config" / ".dmm_relink_legacy000001_0000_settings.ini.dmm_bak"
    temp_file = env.root / "config" / ".dmm_relink_legacy000001_0000_settings.ini.dmm_new"
    new_only_file = env.root / "config" / "extra_new.ini"
    manifest_path = stage_alpha / ".dmm_manifest.json"
    manifest_orig = manifest_path.read_text(encoding="utf-8")
    manifest_bak = stage_alpha / ".dmm_relink_legacy000001_manifest.dmm_bak"

    backup_file.write_text("Prior Legacy Content", encoding="utf-8")
    target_file.write_text("Interrupted Write", encoding="utf-8")
    temp_file.write_text("Leftover Temp", encoding="utf-8")
    new_only_file.write_text("Orphaned New Target", encoding="utf-8")
    manifest_bak.write_text(manifest_orig, encoding="utf-8")
    manifest_path.write_text('{"corrupted": true}', encoding="utf-8")

    legacy_journal = stage_alpha / ".dmm_relink_txn_legacy000001.json"
    legacy_journal.write_text(
        json.dumps(
            {
                "version": 1,
                "op_id": "legacy000001",
                "recorded_at": 1700000001.0,
                "staging_dirs": [str(stage_alpha)],
                "temp_files": [str(temp_file)],
                "entry_backups": [
                    {"target_path": str(target_file), "backup_path": str(backup_file)}
                ],
                "new_only_targets": [str(new_only_file)],
                "manifest_backups": [
                    {
                        "staging_dir": str(stage_alpha),
                        "manifest_path": str(manifest_path),
                        "backup_path": str(manifest_bak),
                        "prior_existed": True,
                    }
                ],
                "created_dirs": [],
            }
        ),
        encoding="utf-8",
    )
    assert recovery.recover_interrupted_relinks([stage_alpha]) == 1
    assert not legacy_journal.exists()
    assert target_file.read_text(encoding="utf-8") == "Prior Legacy Content"
    assert not backup_file.exists()
    assert not temp_file.exists()
    assert not new_only_file.exists()
    assert manifest_path.read_text(encoding="utf-8") == manifest_orig
    assert not manifest_bak.exists()
    assert recovery.recover_interrupted_relinks([stage_alpha]) == 0


def _write_relink_journal(anchor: Path, op_id: str, **snapshots: Any) -> Path:
    journal = anchor / f"{relink_transaction.RELINK_TXN_PREFIX}{op_id}.json"
    payload = relink_transaction.build_relink_journal_payload(
        op_id=op_id, staging_dirs=[anchor], **snapshots
    )
    journal.write_text(json.dumps(payload), encoding="utf-8")
    return journal


def test_manager_relink_recovery_uses_replacement_database(conflict_env, tmp_path, monkeypatch):
    env = conflict_env
    domain = env.plugin.domain_name
    orders = env.db.deploy_order
    prior = orders.snapshot_profile_orders(domain, "default")
    _write_relink_journal(
        env.stages[env.alpha],
        "order_recovery",
        db_rollback={"game_id": domain, "profile_id": "default", "deploy_orders": prior},
    )
    orders.set_mod_order(domain, "default", env.alpha, 99, tier=DeployOrderTier.HEAD)
    replacement_lock = env.db.get_deployment_lock
    locked_domains = []

    def record_lock(game_domain):
        locked_domains.append(game_domain)
        return replacement_lock(game_domain)

    with closing(DatabaseManager(tmp_path / "previous.sqlite")) as previous:
        with ModManager(previous) as manager:
            manager.db = env.db
            monkeypatch.setattr(env.db, "get_deployment_lock", record_lock)
            assert manager.deploy_order_service.recover_game_interrupted_relinks(domain) == 1

        assert locked_domains and set(locked_domains) == {domain}
        assert previous.deploy_order.get_ordered_mods(domain, "default") == []
        assert orders.snapshot_profile_orders(domain, "default") == prior


@pytest.mark.parametrize("missing_db", [True, False], ids=["no-database", "no-restore-methods"])
@pytest.mark.parametrize("snapshot_key", ["deploy_orders", "overwrites"])
def test_replay_keeps_sqlite_snapshot_when_restoration_is_unavailable(
    conflict_env, missing_db, snapshot_key
):
    env = conflict_env
    domain = env.plugin.domain_name
    stage = env.stages[env.alpha]
    orders = env.db.deploy_order
    overwrites = env.db.overwrites
    if snapshot_key == "deploy_orders":
        snapshot = orders.snapshot_profile_orders
        prior = snapshot(domain, "default")
        orders.set_mod_order(domain, "default", env.alpha, 99, tier=DeployOrderTier.HEAD)
    else:
        snapshot = overwrites.snapshot_profile_overwrites
        prior = snapshot(domain, "default")
        overwrites.remove_mod_overwrite(domain, "default", env.beta, env.alpha)
    db_rollback = {"game_id": domain, "profile_id": "default", snapshot_key: prior}
    journal = _write_relink_journal(stage, "restore_orders", db_rollback=db_rollback)
    journal_before = journal.read_bytes()
    db = None if missing_db else SimpleNamespace(deploy_order=object(), overwrites=object())

    with pytest.raises(RuntimeError, match=f"restore db {snapshot_key} .*unavailable"):
        relink_transaction.replay_interrupted_relink_journals([stage], db=db)

    assert journal.read_bytes() == journal_before
    ledger = next(stage.glob(".dmm_relink_recovery_*.json"))
    assert (
        json.loads(ledger.read_text())["db_rollback"] == json.loads(journal_before)["db_rollback"]
    )
    assert snapshot(domain, "default") != prior
    assert DeployOrderService(env.db).recover_interrupted_relinks([stage]) == 1
    assert not journal.exists()
    assert snapshot(domain, "default") == prior


def test_replay_restores_other_state_and_later_journals_with_symlinked_anchor_manifest(
    conflict_env, tmp_path
):
    env = conflict_env
    domain = env.plugin.domain_name
    stage = env.stages[env.alpha]
    anchor_manifest = stage / ".dmm_manifest.json"
    external = tmp_path / "external_manifest"
    external.write_text("external content")
    anchor_manifest.unlink()
    anchor_manifest.symlink_to(external)

    other_manifest = env.stages[env.beta] / ".dmm_manifest.json"
    other_backup = other_manifest.with_suffix(".dmm_bak")
    other_manifest.rename(other_backup)
    other_before = other_backup.read_bytes()
    other_manifest.write_text("interrupted manifest")
    target = env.root / "config/settings.ini"
    backup = target.with_suffix(".dmm_bak")
    target.rename(backup)
    target.write_text("interrupted deployment")
    orders = env.db.deploy_order
    prior = orders.snapshot_profile_orders(domain, "default")
    orders.set_mod_order(domain, "default", env.alpha, 99, tier=DeployOrderTier.HEAD)
    _write_relink_journal(
        stage,
        "manifest_symlink",
        entry_backups=[(target, backup)],
        manifest_backups=[
            {"manifest_path": str(anchor_manifest), "prior_existed": False},
            {"manifest_path": str(other_manifest), "backup_path": str(other_backup)},
        ],
        db_rollback={"game_id": domain, "profile_id": "default", "deploy_orders": prior},
    )
    later_target = env.root / "config/partial.ini"
    later_target.touch()
    later_journal = _write_relink_journal(
        stage, "remove_partial_entry", new_only_targets=[later_target]
    )

    with pytest.raises(RuntimeError, match="verify manifest"):
        DeployOrderService(env.db).recover_interrupted_relinks([stage])

    assert anchor_manifest.is_symlink()
    assert external.read_text() == "external content"
    assert target.read_text() == "Beta"
    assert other_manifest.read_bytes() == other_before
    assert orders.snapshot_profile_orders(domain, "default") == prior
    assert not later_target.exists()
    assert not later_journal.exists()
    ledger = json.loads((stage / ".dmm_relink_recovery_manifest_symlink.json").read_text())
    assert len(ledger["restoration_errors"]) == 1
    assert str(anchor_manifest) in ledger["restoration_errors"][0]


@pytest.mark.parametrize("explicit_roots", [False, True], ids=["legacy", "recorded-roots"])
def test_replay_rejects_empty_paths_and_parent_components(tmp_path, explicit_roots):
    stage = tmp_path / "staging"
    stage.mkdir()
    root = tmp_path / "game"
    subdir = root / "sub"
    subdir.mkdir(parents=True)
    untouched = subdir / "original.ini"
    untouched.write_text("original")
    _write_relink_journal(
        stage,
        "invalid_paths",
        target_roots=[(root, root.resolve())] if explicit_roots else None,
        temp_files=[""],
        created_dirs=[subdir / ".."],
        entry_backups=[(untouched, subdir / ".."), (untouched, "")],
    )

    with pytest.raises(RuntimeError, match="Recovery path is empty or invalid"):
        relink_transaction.replay_interrupted_relink_journals([stage])

    ledger = json.loads((stage / ".dmm_relink_recovery_invalid_paths.json").read_text())
    errors = ledger["restoration_errors"]
    assert len(errors) == 4
    assert sum("Recovery path is empty or invalid" in error for error in errors) == 2
    assert sum("Invalid recovery path" in error for error in errors) == 2
    assert untouched.read_text() == "original"


def test_legacy_replay_leaves_entries_below_symlinked_ancestor_alone(tmp_path):
    stage = tmp_path / "staging"
    stage.mkdir()
    outside = tmp_path / "outside"
    external_file = outside / "sub/keep.ini"
    external_file.parent.mkdir(parents=True)
    external_file.write_text("outside")
    redirected = tmp_path / "old_game"
    redirected.symlink_to(outside, target_is_directory=True)
    _write_relink_journal(stage, "old_deployment", new_only_targets=[redirected / "sub/keep.ini"])

    with pytest.raises(RuntimeError, match="must not be a symlink"):
        relink_transaction.replay_interrupted_relink_journals([stage])

    assert external_file.read_text() == "outside"


def test_filesystem_only_replay_evicts_cached_manifests(conflict_env):
    env = conflict_env
    stage = env.stages[env.alpha]
    manifest_path = stage / ".dmm_manifest.json"
    cached = env.service.get_manifest(manifest_path)
    assert cached is not None and cached.deployed_files
    cached.deployed_files.clear()
    assert env.service.get_manifest(manifest_path) is cached
    partial = env.root / "config/partial.ini"
    partial.touch()
    _write_relink_journal(stage, "filesystem_only", new_only_targets=[partial])

    assert (
        relink_transaction.replay_interrupted_relink_journals([stage], conflict_service=env.service)
        == 1
    )
    assert not partial.exists()
    refreshed = env.service.get_manifest(manifest_path)
    assert refreshed is not None and refreshed.deployed_files


@pytest.fixture
def separate_journal_anchor(conflict_env, tmp_path, monkeypatch):
    stage = conflict_env.stages[conflict_env.alpha]
    anchor = stage.parent / "journal_anchor"
    anchor.mkdir()
    monkeypatch.setattr(
        relink_transaction, "build_staging_index", lambda _: SimpleNamespace(all_dirs=[anchor])
    )
    saved = tmp_path / "saved_anchor"
    outside = tmp_path / "outside_anchor"
    outside.mkdir()

    def relocate():
        journal = next(anchor.glob(".dmm_relink_txn_*.json"))
        anchor.rename(saved)
        anchor.symlink_to(outside, target_is_directory=True)
        sentinel = outside / journal.name
        sentinel.write_text("unrelated journal")
        return saved / journal.name, sentinel

    return relocate


@pytest.mark.parametrize("swap_at", ["before-write", "before-unlink"])
def test_relink_preserves_compound_journal_when_separate_anchor_is_swapped(
    conflict_env, separate_journal_anchor, monkeypatch, swap_at
):
    env = conflict_env
    domain = env.plugin.domain_name
    service = DeployOrderService(env.db)
    before = env.manifests()
    orders = env.db.deploy_order
    prior = orders.snapshot_profile_orders(domain, "default")
    relocated = []

    if swap_at == "before-write":
        create_backup = relink_transaction.create_entry_backup_with_evidence

        def backup_then_relocate(live, backup):
            evidence = create_backup(live, backup)
            if not relocated:
                relocated.extend(separate_journal_anchor())
            return evidence

        monkeypatch.setattr(
            relink_transaction, "create_entry_backup_with_evidence", backup_then_relocate
        )
    else:

        def relocate_during_sync(*_args):
            assert (env.root / "assets/0050_asset.pak").read_text() == "Alpha"
            relocated.extend(separate_journal_anchor())

        monkeypatch.setattr(service, "_sync_order_files", relocate_during_sync)

    with pytest.raises(ValueError, match="Staging directory"):
        service.set_mod_order(
            domain, env.alpha, 50, tier=DeployOrderTier.HEAD, profile_id="default"
        )

    saved_journal, outside_journal = relocated
    assert saved_journal.is_file()
    assert outside_journal.read_text() == "unrelated journal"
    assert (env.root / "assets/0010_asset.pak").read_text() == "Alpha"
    assert not (env.root / "assets/0050_asset.pak").exists()
    assert env.manifests() == before
    assert orders.snapshot_profile_orders(domain, "default") == prior


@pytest.mark.parametrize("caller", ["order", "conflict"])
@pytest.mark.parametrize("relink_fails", [False, True], ids=["no-op", "rollback"])
def test_order_and_conflict_cleanup_preserve_journal_when_anchor_is_swapped(
    conflict_env, separate_journal_anchor, monkeypatch, caller, relink_fails
):
    env = conflict_env
    domain = env.plugin.domain_name
    orders = env.db.deploy_order
    prior = orders.snapshot_profile_orders(domain, "default")
    prior_overwrites = env.db.overwrites.snapshot_profile_overwrites(domain, "default")
    relocated = []

    def relocate_without_executor(*_args, **_kwargs):
        relocated.extend(separate_journal_anchor())
        if relink_fails:
            raise PermissionError(errno.EACCES, "cannot relink")
        return {}

    monkeypatch.setattr(DeployOrderService, "relink_mods", relocate_without_executor)

    def change_order():
        if caller == "order":
            DeployOrderService(env.db).set_mod_order(
                domain, env.alpha, 50, tier=DeployOrderTier.HEAD, profile_id="default"
            )
        else:
            env.service.apply_conflict_resolution(
                game_id=domain,
                profile_id="default",
                dominant_id=env.alpha,
                competing_selectors=[env.alpha, env.beta],
                collision_type=CollisionType.LOAD_ORDER,
            )

    if relink_fails:
        with pytest.raises(PermissionError, match="cannot relink"):
            change_order()
        assert orders.snapshot_profile_orders(domain, "default") == prior
        assert env.db.overwrites.snapshot_profile_overwrites(domain, "default") == prior_overwrites
    else:
        change_order()
        assert orders.snapshot_profile_orders(domain, "default") != prior

    saved_journal, outside_journal = relocated
    assert saved_journal.is_file()
    assert outside_journal.read_text() == "unrelated journal"


def test_no_change_relink_executor_preserves_journal_when_anchor_is_swapped(
    conflict_env, separate_journal_anchor, monkeypatch
):
    env = conflict_env
    service = DeployOrderService(env.db)
    manifests_before = env.manifests()
    relocated = []

    def relocate_during_sync(*_args):
        relocated.extend(separate_journal_anchor())

    monkeypatch.setattr(service, "_sync_order_files", relocate_during_sync)
    service.set_mod_order(
        env.plugin.domain_name, env.alpha, 10, tier=DeployOrderTier.HEAD, profile_id="default"
    )

    saved_journal, outside_journal = relocated
    assert saved_journal.is_file()
    assert outside_journal.read_text() == "unrelated journal"
    assert env.manifests() == manifests_before


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(OSError(errno.ENOSPC, "disk full"), id="disk-full"),
        pytest.param(InterruptedDeployment(), id="interrupted"),
    ],
)
def test_failed_backup_copy_removes_partial_file(tmp_path, monkeypatch, error):
    live = tmp_path / "asset.pak"
    live.write_bytes(b"original asset")
    backup = tmp_path / "asset.pak.dmm_bak"

    def disallow_hardlink(*_args):
        raise OSError(errno.EXDEV, "hardlink unavailable")

    def fail_during_copy(source, destination):
        destination.write_bytes(source.read_bytes()[:4])
        raise error

    monkeypatch.setattr(relink_transaction.os, "link", disallow_hardlink)
    monkeypatch.setattr(relink_transaction.shutil, "copy2", fail_during_copy)
    with pytest.raises(type(error)) as exc:
        relink_transaction.create_entry_backup(live, backup)

    assert exc.value is error
    assert live.read_bytes() == b"original asset"
    assert not backup.exists()


def test_relink_post_commit_cleanup_leaves_backups_in_relocated_target(
    conflict_env, tmp_path, monkeypatch
):
    env = conflict_env
    assets = env.root / "assets"
    saved = tmp_path / "saved_assets"
    unlink = Path.unlink

    def relocate_after_commit(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if path.name.startswith(relink_transaction.RELINK_TXN_PREFIX):
            assets.rename(saved)
            assets.symlink_to(saved, target_is_directory=True)

    monkeypatch.setattr(Path, "unlink", relocate_after_commit)
    stage = env.stages[env.alpha]
    touched = DeployOrderService(env.db).relink_service.relink_orderable_files(
        stage, env.root, env.plugin, "0050_"
    )

    assert assets / "0050_asset.pak" in touched
    assert (saved / "0050_asset.pak").read_text() == "Alpha"
    backups = list(saved.glob("*.dmm_bak"))
    assert len(backups) == 1
    assert backups[0].read_text() == "Alpha"
    assert not list(stage.glob("*.dmm_bak"))


def test_interrupted_journal_replay_retains_recovery_ledger_when_db_restore_fails(
    conflict_env: ConflictEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = conflict_env
    domain = env.plugin.domain_name
    stage_alpha = env.stages[env.alpha]
    prior_orders = env.db.deploy_order.snapshot_profile_orders(domain, "default")
    prior_overwrites = env.db.overwrites.snapshot_profile_overwrites(domain, "default")

    journal = stage_alpha / ".dmm_relink_txn_dbfail000001.json"
    journal.write_text(
        json.dumps(
            {
                "version": 1,
                "op_id": "dbfail000001",
                "recorded_at": 1700000002.0,
                "staging_dirs": [str(stage_alpha)],
                "target_roots": [{"root": str(env.root), "resolved": str(env.root.resolve())}],
                "temp_files": [],
                "entry_backups": [],
                "new_only_targets": [],
                "manifest_backups": [],
                "created_dirs": [],
                "db_rollback": {
                    "game_id": domain,
                    "profile_id": "default",
                    "deploy_orders": prior_orders,
                    "overwrites": prior_overwrites,
                },
            }
        ),
        encoding="utf-8",
    )

    def fail_orders(*_args: Any) -> None:
        raise PermissionError(errno.EACCES, "orders table locked")

    monkeypatch.setattr(env.db.deploy_order, "restore_profile_orders", fail_orders)
    with pytest.raises(RuntimeError, match="Interrupted relink recovery failed"):
        DeployOrderService(env.db).recover_interrupted_relinks([stage_alpha])

    ledger = stage_alpha / ".dmm_relink_recovery_dbfail000001.json"
    assert ledger.is_file()
    assert not journal.exists()
    ledger_data = json.loads(ledger.read_text(encoding="utf-8"))
    assert ledger_data["source"] == "interrupted_journal_replay"
    assert ledger_data["db_rollback"]["deploy_orders"] == prior_orders
    assert any("orders table locked" in err for err in ledger_data["restoration_errors"])


def test_physical_conflict_rollback_and_replay_when_deploy_order_disabled(
    conflict_env: ConflictEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = conflict_env
    env.plugin.deploy_order.enabled = False
    before = env.manifests()

    # 1. In-process rollback restores files, manifests, and overwrites.
    _fail_after_dominant_stage(env, monkeypatch, OSError(errno.ENOSPC, "disk full"))
    with pytest.raises(OSError, match="disk full"):
        env.resolve()
    assert (env.root / "config/settings.ini").read_text() == "Beta"
    env.assert_manifests_restored(before)
    assert env.db.overwrites.snapshot_profile_overwrites(env.plugin.domain_name, "default") == [
        [env.beta, env.alpha, "", ""]
    ]
    assert not any(list(directory.glob(".dmm_relink_*")) for directory in env.stages.values())

    # 2. Interrupted journal replays cleanly even with deploy_order disabled.
    _fail_after_dominant_stage(env, monkeypatch, InterruptedDeployment())
    with pytest.raises(InterruptedDeployment):
        env.resolve()
    assert (env.root / "config/settings.ini").read_text() == "Alpha"
    assert DeployOrderService(env.db).recover_interrupted_relinks(env.stages.values()) == 1
    assert (env.root / "config/settings.ini").read_text() == "Beta"
    env.assert_manifests_restored(before)


def test_physical_conflict_phase1_backup_failure_cleans_partial_artifacts(
    conflict_env: ConflictEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = conflict_env
    before = env.manifests()
    source = env.stages[env.alpha] / "new/nested/extra.txt"
    source.parent.mkdir(parents=True)
    source.write_text("new")

    orig_backup = relink_transaction.create_entry_backup
    calls = 0

    def fail_on_target_backup(live_path: Path, backup_path: Path) -> None:
        nonlocal calls
        calls += 1
        # Allow manifest backups to succeed, then fail during target entry backup.
        if live_path.name == "settings.ini":
            raise OSError(errno.EIO, "backup I/O failure")
        orig_backup(live_path, backup_path)

    monkeypatch.setattr(relink_transaction, "create_entry_backup", fail_on_target_backup)
    with pytest.raises(OSError, match="backup I/O failure"):
        env.resolve()

    assert calls >= 2
    assert (env.root / "config/settings.ini").read_text() == "Beta"
    assert env.manifests() == before
    assert not (env.root / "new").exists()
    assert not list(env.root.rglob("*.dmm_bak"))
    assert not any(list(directory.glob(".dmm_relink_*")) for directory in env.stages.values())


def test_physical_conflict_rollback_skips_non_empty_created_dir_without_spurious_ledger(
    conflict_env: ConflictEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = conflict_env
    before = env.manifests()
    source = env.stages[env.alpha] / "new/nested/extra.txt"
    source.parent.mkdir(parents=True)
    source.write_text("new")

    def stage_with_external_sibling_and_fail(directory: Path, *args: Any, **kwargs: Any):
        result = stage_mod(directory, *args, **kwargs)
        if directory == env.stages[env.alpha]:
            # A concurrent user/external file appears inside the newly created directory.
            (env.root / "new/nested/user_note.txt").write_text("keep me", encoding="utf-8")
            raise OSError(errno.ENOSPC, "disk full")
        return result

    monkeypatch.setattr(
        "dunamodmanager.core.staging.stage_mod", stage_with_external_sibling_and_fail
    )
    with pytest.raises(OSError, match="disk full"):
        env.resolve()

    assert (env.root / "config/settings.ini").read_text() == "Beta"
    env.assert_manifests_restored(before)
    assert not (env.root / "new/nested/extra.txt").exists()
    assert (env.root / "new/nested/user_note.txt").read_text(encoding="utf-8") == "keep me"
    # Non-empty rmdir must not emit a spurious recovery ledger or leave txn journals behind.
    assert not any(list(directory.glob(".dmm_relink_*")) for directory in env.stages.values())


def test_cleanup_committed_backups_fails_closed_when_containment_missing_or_escaped(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_entry_bak = outside / "do_not_delete.dmm_bak"
    outside_entry_bak.write_text("keep", encoding="utf-8")

    staging = tmp_path / "staging"
    staging.mkdir()
    outside_manifest_bak = outside / "manifest.dmm_bak"
    outside_manifest_bak.write_text("keep manifest", encoding="utf-8")
    in_staging_bak = staging / "missing_root.dmm_bak"
    in_staging_bak.write_text("keep unresolved", encoding="utf-8")

    relink_transaction.cleanup_committed_backups(
        entry_backups=[(None, None, outside_entry_bak)],
        manifest_backups=[
            (staging, None, in_staging_bak),
            (staging, staging.resolve(), outside_manifest_bak),
        ],
        verify_containment=True,
    )

    assert outside_entry_bak.read_text(encoding="utf-8") == "keep"
    assert in_staging_bak.read_text(encoding="utf-8") == "keep unresolved"
    assert outside_manifest_bak.read_text(encoding="utf-8") == "keep manifest"


@pytest.mark.parametrize("missing_kind", ["target", "manifest"])
def test_physical_conflict_rollback_records_missing_backup_when_overwritten(
    conflict_env: ConflictEnvironment, monkeypatch: pytest.MonkeyPatch, missing_kind: str
) -> None:
    env = conflict_env

    def stage_then_vanish_backup_and_fail(directory: Path, *args: Any, **kwargs: Any):
        result = stage_mod(directory, *args, **kwargs)
        if directory == env.stages[env.alpha]:
            if missing_kind == "target":
                for bak in (env.root / "config").glob("*.dmm_bak"):
                    bak.unlink()
            else:
                for bak in env.stages[env.alpha].glob("*_manifest.dmm_bak"):
                    bak.unlink()
            raise OSError(errno.ENOSPC, "disk full")
        return result

    monkeypatch.setattr("dunamodmanager.core.staging.stage_mod", stage_then_vanish_backup_and_fail)
    with pytest.raises(OSError, match="disk full"):
        env.resolve()

    ledger = next(env.stages[env.beta].glob(".dmm_relink_recovery_*.json"))
    payload = json.loads(ledger.read_text(encoding="utf-8"))
    if missing_kind == "target":
        assert any("missing backup" in err for err in payload["restoration_errors"])
    else:
        assert any("missing manifest backup" in err for err in payload["restoration_errors"])


def test_deploy_order_service_group_orderable_stems_callable_as_staticmethod(
    conflict_env: ConflictEnvironment,
) -> None:
    env = conflict_env
    groups = DeployOrderService.group_orderable_stems(env.stages[env.alpha], env.plugin)
    assert len(groups) == 1
    assert groups[0][0] == "assets/asset"
    assert [p.name for p in groups[0][1]] == ["asset.pak"]
