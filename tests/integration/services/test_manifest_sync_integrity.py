"""Integration and unit tests for manifest publication integrity and external edit handling."""

from __future__ import annotations

import errno
import json
import os
import sys
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.db.repositories.mod_identities_repo import ModIdentitiesRepository
from dunamodmanager.core.models.enums import ModSourceType, ModStatus
from dunamodmanager.core.models.mod_identity import ProviderModReference
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import (
    DeploymentManifest,
    DeploymentRecord,
    DeploymentRule,
    DeployOrderConfig,
)
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.deploy_order_service import DeployOrderService
from dunamodmanager.core.services.game_launcher_service import GameLauncherService
from dunamodmanager.core.services.load_order_sync import sync_deployment_load_order
from dunamodmanager.core.services.manifest import (
    LsxManifestWriter,
    ManifestEntry,
    ManifestImportResult,
    ManifestImportStatus,
    ManifestSerializationError,
    ManifestStaleOperationError,
    ManifestSyncResult,
    ManifestSyncService,
    ManifestSyncStatus,
    TxtLinesManifestWriter,
    XmlListManifestWriter,
)
from dunamodmanager.core.services.manifest import base as manifest_base
from dunamodmanager.core.services.manifest.lsx_writer import GUSTAV_X_UUID
from dunamodmanager.core.utils import fs as fs_utils
from dunamodmanager.core.utils.fs import exchange_paths, rename_without_replacing


def _make_uid(db: DatabaseManager, domain: str, provider_id: str) -> str:
    return (
        ModIdentitiesRepository(db.conn_mgr)
        .get_or_create(ProviderModReference(domain, ModSourceType.NEXUS, provider_id))
        .mod_uid
    )


def _setup_manifest_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    strategy: str = "text_lines",
    output_file: str = "Mods/order.txt",
    target_patterns: list[str] | None = None,
    entry_mapping: dict[str, Any] | None = None,
    backup_retention: int = 3,
    mod_letters: tuple[str, ...] = ("A", "B", "C"),
    seed_tiered_orders: bool = True,
) -> dict[str, Any]:
    """Create an isolated DB, game directory, staging dirs, and registered test plugin."""
    domain = "test_game"
    game_dir = tmp_path / "game"
    mods_dir = game_dir / "Mods"
    mods_dir.mkdir(parents=True, exist_ok=True)
    staging_root = tmp_path / "staging"
    staging_dir = staging_root / domain
    staging_dir.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "data" / "app.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)

    exe_path = game_dir / "game_bin"
    exe_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    exe_path.chmod(0o755)

    plugin = BaseGamePlugin(
        game_id=domain,
        domain_name=domain,
        display_name="Test Game",
        deployment_root=game_dir,
        staging_root=staging_dir,
        exe_names=["game_bin"],
        launch_method="direct",
        deployment_rules=[
            DeploymentRule(
                pattern="Mods/**/*",
                strategy="copy",
            )
        ],
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy=strategy,
            output_file=output_file,
            target_patterns=target_patterns if target_patterns is not None else ["Mods/**"],
            step_size=10,
            backup_retention=backup_retention,
            entry_mapping=entry_mapping or {},
        ),
    )

    from dunamodmanager.core.config import config

    monkeypatch.setattr(config, "staging_root", staging_root)
    monkeypatch.setattr(config, "data_dir", db_path.parent)
    monkeypatch.setattr(config, "db_path", db_path)
    monkeypatch.setattr(plugin_registry, "_plugins", {domain: plugin})

    db = DatabaseManager(db_path)
    with db.conn_mgr.get_connection() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO mod_profiles
                (game_id, profile_id, name, is_active, created_timestamp, updated_timestamp)
            VALUES (?, 'default', 'Default', 1, 1, 1)
            """,
            (domain,),
        )

    mods: dict[str, dict[str, Any]] = {}
    for idx, letter in enumerate(mod_letters, start=1):
        uid = _make_uid(db, domain, str(100 + idx))
        file_name = f"{letter}.zip"
        mod_stage = staging_dir / f"{letter}_{uid}"
        sub_dir = mod_stage / "Mods" / letter
        sub_dir.mkdir(parents=True, exist_ok=True)
        (mod_stage / ".dmm_staged").write_text(file_name, encoding="utf-8")
        payload_rel = f"Mods/{letter}/{letter}.txt"
        (mod_stage / payload_rel).write_text(letter, encoding="utf-8")

        dest_sub = game_dir / "Mods" / letter
        dest_sub.mkdir(parents=True, exist_ok=True)
        (game_dir / payload_rel).write_text(letter, encoding="utf-8")

        DeploymentManifest(
            mod_uid=uid,
            file_name=file_name,
            deployed_files=[
                DeploymentRecord(
                    rel_path=payload_rel,
                    strategy="copy",
                    target_root="game_root",
                    source_rel_path=payload_rel,
                )
            ],
        ).save(mod_stage / ".dmm_manifest.json")

        with db.conn_mgr.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO local_files (game_id, mod_uid, file_name, status)
                VALUES (?, ?, ?, ?)
                """,
                (domain, uid, file_name, ModStatus.ENABLED),
            )
            conn.execute(
                """
                INSERT INTO mod_metadata (game_id, mod_uid, name)
                VALUES (?, ?, ?)
                """,
                (domain, uid, letter),
            )
            conn.execute(
                """
                INSERT INTO mod_profile_states (game_id, profile_id, mod_uid, file_name, status)
                VALUES (?, 'default', ?, ?, ?)
                """,
                (domain, uid, file_name, ModStatus.ENABLED),
            )

        mods[letter] = {
            "uid": uid,
            "file_name": file_name,
            "staging_dir": mod_stage,
            "deployed_path": game_dir / payload_rel,
        }

    if seed_tiered_orders and len(mod_letters) == 3:
        a, b, c = (mods[k]["uid"] for k in mod_letters)
        db.deploy_order.set_mod_order(domain, "default", a, 100, "HEAD", 1)
        db.deploy_order.set_mod_order(domain, "default", b, 1020, "BODY", 1)
        db.deploy_order.set_mod_order(domain, "default", c, 9100, "TAIL", 1)

    target_path = game_dir / output_file
    return {
        "domain": domain,
        "plugin": plugin,
        "db": db,
        "db_path": db_path,
        "game_dir": game_dir,
        "staging_dir": staging_dir,
        "target_path": target_path,
        "mods": mods,
    }


def _backup_contents(target_path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in target_path.parent.iterdir():
        if p.name.startswith(f"{target_path.name}.dmm.bak"):
            out[p.name] = p.read_text(encoding="utf-8")
    return out


# ---------------------------------------------------------------------------
# 1. Zero-loss publication & revision-bound import
# ---------------------------------------------------------------------------


def test_exchange_paths_raises_cleanly_when_unsupported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path_a = tmp_path / "a.txt"
    path_b = tmp_path / "b.txt"
    path_a.write_text("a", encoding="utf-8")
    path_b.write_text("b", encoding="utf-8")

    fake_libc = SimpleNamespace(renameat2=lambda *args: -1)
    monkeypatch.setattr(fs_utils.ctypes, "CDLL", lambda *a, **kw: fake_libc)
    monkeypatch.setattr(fs_utils.ctypes, "get_errno", lambda: errno.ENOSYS)
    with pytest.raises(OSError) as exc_info:
        exchange_paths(path_a, path_b)
    assert exc_info.value.errno == errno.ENOSYS


def test_export_restores_late_concurrent_edit_without_data_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_manifest_env(tmp_path, monkeypatch)
    target: Path = env["target_path"]
    plugin = env["plugin"]
    svc = ManifestSyncService(env["db"])

    assert svc.sync_manifest(plugin) is True
    target.write_text("C\nB\nA\n", encoding="utf-8")
    backups_before = _backup_contents(target)

    injected = False

    def late_save_before_exchange(path_a: Path, path_b: Path) -> None:
        nonlocal injected
        if not injected and Path(path_b) == target:
            injected = True
            late_tmp = target.with_name(".late_writer.tmp")
            late_tmp.write_text("LATE\n", encoding="utf-8")
            os.replace(late_tmp, target)
        exchange_paths(path_a, path_b)

    monkeypatch.setattr(manifest_base, "exchange_paths", late_save_before_exchange)

    result = svc.sync_manifest(plugin, return_result=True)
    assert isinstance(result, ManifestSyncResult)
    assert result.success is False
    assert result.status == ManifestSyncStatus.CONFLICT
    assert isinstance(result.error, ManifestStaleOperationError)
    assert target.read_text(encoding="utf-8") == "LATE\n"
    assert _backup_contents(target) == backups_before


def test_export_retains_recovery_copy_when_target_changes_again_during_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_manifest_env(tmp_path, monkeypatch)
    target: Path = env["target_path"]
    plugin = env["plugin"]
    svc = ManifestSyncService(env["db"])

    assert svc.sync_manifest(plugin) is True
    target.write_text("C\nB\nA\n", encoding="utf-8")
    backups_before = _backup_contents(target)

    swapped_once = False
    real_capture = manifest_base.capture_manifest_revision

    def late_save_and_second_edit(path_a: Path, path_b: Path) -> None:
        nonlocal swapped_once
        if not swapped_once and Path(path_b) == target:
            swapped_once = True
            late_tmp = target.with_name(".late_writer.tmp")
            late_tmp.write_text("LATE\n", encoding="utf-8")
            os.replace(late_tmp, target)
        exchange_paths(path_a, path_b)

    def overwrite_during_verify(path: Path) -> manifest_base.ManifestRevision:
        if swapped_once and path == target:
            newer_tmp = target.with_name(".newer_writer.tmp")
            newer_tmp.write_text("NEWER\n", encoding="utf-8")
            os.replace(newer_tmp, target)
        return real_capture(path)

    monkeypatch.setattr(manifest_base, "exchange_paths", late_save_and_second_edit)
    monkeypatch.setattr(manifest_base, "capture_manifest_revision", overwrite_during_verify)

    result = svc.sync_manifest(plugin, return_result=True)
    assert isinstance(result, ManifestSyncResult)
    assert result.success is False
    assert result.status == ManifestSyncStatus.CONFLICT
    assert isinstance(result.error, ManifestStaleOperationError)
    assert result.error.recovery_path is not None
    assert result.error.recovery_path.read_text(encoding="utf-8") == "LATE\n"
    assert target.read_text(encoding="utf-8") == "NEWER\n"
    assert _backup_contents(target) == backups_before


def test_export_does_not_clobber_concurrent_new_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_manifest_env(tmp_path, monkeypatch)
    target: Path = env["target_path"]
    plugin = env["plugin"]
    svc = ManifestSyncService(env["db"])

    assert not target.exists()

    def create_newcomer(src: Path, dst: Path) -> None:
        if Path(dst) == target:
            target.write_text("NEWCOMER\n", encoding="utf-8")
        rename_without_replacing(src, dst)

    monkeypatch.setattr(manifest_base, "rename_without_replacing", create_newcomer)
    result = svc.sync_manifest(plugin, return_result=True)
    assert isinstance(result, ManifestSyncResult)
    assert result.success is False
    assert result.status == ManifestSyncStatus.CONFLICT
    assert target.read_text(encoding="utf-8") == "NEWCOMER\n"


def test_import_rejects_stale_target_changed_during_preparation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_manifest_env(tmp_path, monkeypatch)
    target: Path = env["target_path"]
    plugin = env["plugin"]
    db: DatabaseManager = env["db"]
    svc = ManifestSyncService(db)

    target.write_text("C\nB\nA\n", encoding="utf-8")
    before_rows = [
        (r["mod_uid"], r["tier"], r["order_index"])
        for r in db.deploy_order.get_ordered_mods(env["domain"], "default")
    ]
    real_build = svc.build_manifest_entries

    def mutate_target_after_read(*args: Any, **kwargs: Any) -> list[ManifestEntry]:
        entries = real_build(*args, **kwargs)
        target.write_text("B\nA\nC\n", encoding="utf-8")
        return entries

    monkeypatch.setattr(svc, "build_manifest_entries", mutate_target_after_read)
    imp = svc.import_from_manifest(plugin, return_result=True)
    assert isinstance(imp, ManifestImportResult)
    assert imp.success is False
    assert imp.status == ManifestImportStatus.STALE_TARGET

    after_rows = [
        (r["mod_uid"], r["tier"], r["order_index"])
        for r in db.deploy_order.get_ordered_mods(env["domain"], "default")
    ]
    assert after_rows == before_rows
    assert target.read_text(encoding="utf-8") == "B\nA\nC\n"


# ---------------------------------------------------------------------------
# 2. Active profile resolution
# ---------------------------------------------------------------------------


def test_launch_preserves_selected_profile_order_with_identical_enabled_mods(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_manifest_env(tmp_path, monkeypatch)
    domain = env["domain"]
    plugin = env["plugin"]
    db: DatabaseManager = env["db"]
    target: Path = env["target_path"]
    mods = env["mods"]

    # Sync default profile (A/B/C)
    assert ManifestSyncService(db).sync_manifest(plugin, profile_id="default") is True
    assert target.read_text(encoding="utf-8") == "A\nB\nC\n"

    # Create a second profile with identical enabled mods in opposite order (C/B/A)
    copy_id = "profile_copy"
    with db.conn_mgr.get_connection() as conn:
        conn.execute(
            """
            INSERT INTO mod_profiles
                (game_id, profile_id, name, is_active, created_timestamp, updated_timestamp)
            VALUES (?, ?, 'Copy', 0, 1, 1)
            """,
            (domain, copy_id),
        )
        for letter in ("A", "B", "C"):
            conn.execute(
                """
                INSERT INTO mod_profile_states (game_id, profile_id, mod_uid, file_name, status)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    domain,
                    copy_id,
                    mods[letter]["uid"],
                    mods[letter]["file_name"],
                    ModStatus.ENABLED,
                ),
            )
    db.deploy_order.set_mod_order(domain, copy_id, mods["C"]["uid"], 1010, "BODY", 1)
    db.deploy_order.set_mod_order(domain, copy_id, mods["B"]["uid"], 1020, "BODY", 2)
    db.deploy_order.set_mod_order(domain, copy_id, mods["A"]["uid"], 1030, "BODY", 3)

    # Activate copy profile and publish its order
    with db.conn_mgr.get_connection() as conn:
        conn.execute("UPDATE mod_profiles SET is_active = 0 WHERE game_id = ?", (domain,))
        conn.execute(
            "UPDATE mod_profiles SET is_active = 1 WHERE game_id = ? AND profile_id = ?",
            (domain, copy_id),
        )
    assert ManifestSyncService(db).sync_manifest(plugin, profile_id=copy_id) is True
    assert target.read_text(encoding="utf-8") == "C\nB\nA\n"

    # Reopen fresh DB and launch — must preserve C/B/A and never fall back to default A/B/C
    reopened_db = DatabaseManager(env["db_path"])
    mock_proton = MagicMock()
    mock_proton.is_steam_running.return_value = True
    launcher = GameLauncherService(db=reopened_db, proton_service=mock_proton)

    with patch("subprocess.Popen") as mock_popen:
        mock_popen.return_value = MagicMock()
        launcher.launch_game(domain, db=reopened_db)
        mock_popen.assert_called_once()

    assert target.read_text(encoding="utf-8") == "C\nB\nA\n"
    fresh_svc = ManifestSyncService(reopened_db)
    assert fresh_svc.check_sync_state(plugin) == ManifestSyncStatus.SYNCED
    assert fresh_svc.check_sync_state(plugin, profile_id=copy_id) == ManifestSyncStatus.SYNCED


# ---------------------------------------------------------------------------
# 3. External edit persistence, detection & unmanaged preservation
# ---------------------------------------------------------------------------


def test_external_edits_and_unmanaged_placement_preserved_across_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_manifest_env(tmp_path, monkeypatch)
    domain = env["domain"]
    plugin = env["plugin"]
    target: Path = env["target_path"]

    assert ManifestSyncService(env["db"]).sync_manifest(plugin) is True
    assert target.read_text(encoding="utf-8") == "A\nB\nC\n"

    # Save external reversal C/B/A and reopen fresh DB/service
    target.write_text("C\nB\nA\n", encoding="utf-8")
    reopened_db = DatabaseManager(env["db_path"])
    fresh_svc = ManifestSyncService(reopened_db)
    report = fresh_svc.inspect_sync_state(plugin)
    assert report.status == ManifestSyncStatus.EXTERNAL_CHANGES
    assert report.external_changes_detected is True

    # Launch must not overwrite C/B/A
    mock_proton = MagicMock()
    mock_proton.is_steam_running.return_value = True
    launcher = GameLauncherService(db=reopened_db, proton_service=mock_proton)
    with patch("subprocess.Popen") as mock_popen:
        mock_popen.return_value = MagicMock()
        launcher.launch_game(domain, db=reopened_db)
    assert target.read_text(encoding="utf-8") == "C\nB\nA\n"

    # Automatic sync_manifest(preserve_external=True) also preserves C/B/A
    auto_res = fresh_svc.sync_manifest(plugin, preserve_external=True, return_result=True)
    assert isinstance(auto_res, ManifestSyncResult)
    assert auto_res.success is False
    assert auto_res.status == ManifestSyncStatus.EXTERNAL_CHANGES
    assert target.read_text(encoding="utf-8") == "C\nB\nA\n"

    # Explicit export still works
    explicit_res = fresh_svc.sync_manifest(plugin, preserve_external=False, return_result=True)
    assert isinstance(explicit_res, ManifestSyncResult)
    assert explicit_res.success is True
    assert target.read_text(encoding="utf-8") == "A\nB\nC\n"

    # Save unmanaged X between A and B — launch preserves X's placement
    target.write_text("A\nX\nB\nC\n", encoding="utf-8")
    reopened_db2 = DatabaseManager(env["db_path"])
    launcher2 = GameLauncherService(db=reopened_db2, proton_service=mock_proton)
    with patch("subprocess.Popen") as mock_popen:
        mock_popen.return_value = MagicMock()
        launcher2.launch_game(domain, db=reopened_db2)
    assert target.read_text(encoding="utf-8") == "A\nX\nB\nC\n"


def test_disable_after_external_reversal_preserves_remaining_external_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_manifest_env(tmp_path, monkeypatch)
    domain = env["domain"]
    plugin = env["plugin"]
    db: DatabaseManager = env["db"]
    target: Path = env["target_path"]

    assert ManifestSyncService(db).sync_manifest(plugin) is True
    target.write_text("C\nB\nA\n", encoding="utf-8")

    # Disable mod B in profile DB, then run deployment load-order sync
    with db.conn_mgr.get_connection() as conn:
        conn.execute(
            "UPDATE local_files SET status = ? WHERE game_id = ? AND mod_uid = ?",
            (ModStatus.DISABLED, domain, env["mods"]["B"]["uid"]),
        )
        conn.execute(
            "UPDATE mod_profile_states SET status = ? WHERE game_id = ? AND mod_uid = ?",
            (ModStatus.DISABLED, domain, env["mods"]["B"]["uid"]),
        )

    sync_deployment_load_order(plugin, domain, db, None, "default")
    assert target.read_text(encoding="utf-8") == "C\nA\n"
    assert ManifestSyncService(db).check_sync_state(plugin) == ManifestSyncStatus.CONFLICT


# ---------------------------------------------------------------------------
# 4. Import matching & priority preservation
# ---------------------------------------------------------------------------


def test_import_unmanaged_only_and_appended_unmanaged_preserve_tiers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_manifest_env(tmp_path, monkeypatch)
    domain = env["domain"]
    plugin = env["plugin"]
    db: DatabaseManager = env["db"]
    target: Path = env["target_path"]
    svc = ManifestSyncService(db)

    expected_rows = [
        (r["mod_uid"], r["tier"], r["tier_index"], r["order_index"])
        for r in db.deploy_order.get_ordered_mods(domain, "default")
    ]

    # X-only input must return NO_MATCHES without changing any DB row
    target.write_text("X\n", encoding="utf-8")
    res_x = svc.import_from_manifest(plugin, return_result=True)
    assert isinstance(res_x, ManifestImportResult)
    assert res_x.success is False
    assert res_x.status == ManifestImportStatus.NO_MATCHES
    assert [
        (r["mod_uid"], r["tier"], r["tier_index"], r["order_index"])
        for r in db.deploy_order.get_ordered_mods(domain, "default")
    ] == expected_rows

    # Appended X after unchanged A/B/C must return NO_CHANGES without changing any DB row
    target.write_text("A\nB\nC\nX\n", encoding="utf-8")
    res_appended = svc.import_from_manifest(plugin, return_result=True)
    assert isinstance(res_appended, ManifestImportResult)
    assert res_appended.success is False
    assert res_appended.status == ManifestImportStatus.NO_CHANGES
    assert [
        (r["mod_uid"], r["tier"], r["tier_index"], r["order_index"])
        for r in db.deploy_order.get_ordered_mods(domain, "default")
    ] == expected_rows

    # Supported reorder C/B/A commits and round-trips after reopen
    target.write_text("C\nB\nA\n", encoding="utf-8")
    res_reorder = svc.import_from_manifest(plugin, return_result=True)
    assert isinstance(res_reorder, ManifestImportResult)
    assert res_reorder.success is True
    assert res_reorder.status == ManifestImportStatus.IMPORTED

    reopened_db = DatabaseManager(env["db_path"])
    reopened_svc = ManifestSyncService(reopened_db)
    entries = reopened_svc.build_manifest_entries(plugin)
    assert [e.name for e in entries] == ["C", "B", "A"]


# ---------------------------------------------------------------------------
# 5. Disabled mod identity & intentional empty removal
# ---------------------------------------------------------------------------


def test_disabling_each_mod_including_last_removes_managed_and_preserves_unmanaged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_manifest_env(tmp_path, monkeypatch)
    domain = env["domain"]
    plugin = env["plugin"]
    db: DatabaseManager = env["db"]
    target: Path = env["target_path"]
    svc = ManifestSyncService(db)

    assert svc.sync_manifest(plugin) is True
    target.write_text("A\nX\nB\nC\n", encoding="utf-8")

    for letter, expected_text in [
        ("B", "A\nX\nC\n"),
        ("A", "X\nC\n"),
        ("C", "X\n"),
    ]:
        uid = env["mods"][letter]["uid"]
        with db.conn_mgr.get_connection() as conn:
            conn.execute(
                "UPDATE local_files SET status = ? WHERE game_id = ? AND mod_uid = ?",
                (ModStatus.DISABLED, domain, uid),
            )
            conn.execute(
                "UPDATE mod_profile_states SET status = ? WHERE game_id = ? AND mod_uid = ?",
                (ModStatus.DISABLED, domain, uid),
            )
        assert svc.sync_manifest(plugin) is True
        assert target.read_text(encoding="utf-8") == expected_text

    # Unverified empty scan with non-builtin entries on disk must still be refused
    monkeypatch.setattr(svc, "build_manifest_entries", lambda *a, **kw: [])
    empty_res = svc.sync_manifest(plugin, return_result=True)
    assert isinstance(empty_res, ManifestSyncResult)
    assert empty_res.success is False
    assert empty_res.status == ManifestSyncStatus.EMPTY_DISCOVERY
    assert target.read_text(encoding="utf-8") == "X\n"


def test_nested_wildcard_pattern_discovers_disabled_loose_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_manifest_env(
        tmp_path,
        monkeypatch,
        strategy="lsx_manifest",
        output_file="Mods/modsettings.lsx",
        target_patterns=["Mods/**"],
        mod_letters=("A", "B"),
        seed_tiered_orders=False,
    )
    domain = env["domain"]
    db: DatabaseManager = env["db"]
    for letter in ("A", "B"):
        mod_stage: Path = env["mods"][letter]["staging_dir"]
        # Remove deployment manifest to force filesystem scan fallback under Mods/**
        (mod_stage / ".dmm_manifest.json").unlink()
        (mod_stage / "Mods" / letter / "info.json").write_text(
            json.dumps(
                {
                    "mods": [
                        {
                            "Name": f"Mod{letter}",
                            "Folder": letter,
                            "UUID": str(uuid.uuid4()),
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )

    dos = DeployOrderService(db)
    orderable = dos.get_orderable_files(
        domain,
        env["mods"]["A"]["uid"],
        staging_dir=env["mods"]["A"]["staging_dir"],
    )
    assert "Mods/A/info.json" in orderable


# ---------------------------------------------------------------------------
# 6. Incomplete discovery visibility
# ---------------------------------------------------------------------------


def test_missing_deployed_copy_and_staging_dir_report_incomplete_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_manifest_env(tmp_path, monkeypatch)
    plugin = env["plugin"]
    target: Path = env["target_path"]
    svc = ManifestSyncService(env["db"])

    assert svc.sync_manifest(plugin) is True
    assert target.read_text(encoding="utf-8") == "A\nB\nC\n"

    # Case 1: Delete only B's deployed copy while staging remains intact
    deployed_b: Path = env["mods"]["B"]["deployed_path"]
    backup_b_bytes = deployed_b.read_bytes()
    deployed_b.unlink()
    assert svc.check_sync_state(plugin) == ManifestSyncStatus.INCOMPLETE_DISCOVERY
    res_missing_dep = svc.sync_manifest(plugin, return_result=True)
    assert isinstance(res_missing_dep, ManifestSyncResult)
    assert res_missing_dep.success is False
    assert res_missing_dep.status == ManifestSyncStatus.INCOMPLETE_DISCOVERY
    assert target.read_text(encoding="utf-8") == "A\nB\nC\n"

    # Restore B's deployed copy -> verified sync succeeds
    deployed_b.write_bytes(backup_b_bytes)
    assert svc.check_sync_state(plugin) == ManifestSyncStatus.SYNCED

    # Case 2: Move B's staging directory aside while B stays Enabled in profile DB
    staging_b: Path = env["mods"]["B"]["staging_dir"]
    parked_b = tmp_path / "parked_b"
    staging_b.rename(parked_b)
    assert svc.check_sync_state(plugin) == ManifestSyncStatus.INCOMPLETE_DISCOVERY
    res_missing_stg = svc.sync_manifest(plugin, return_result=True)
    assert isinstance(res_missing_stg, ManifestSyncResult)
    assert res_missing_stg.success is False
    assert res_missing_stg.status == ManifestSyncStatus.INCOMPLETE_DISCOVERY
    assert target.read_text(encoding="utf-8") == "A\nB\nC\n"

    # Restore B's staging directory -> verified 3-entry sync succeeds
    parked_b.rename(staging_b)
    ok_res = svc.sync_manifest(plugin, return_result=True)
    assert isinstance(ok_res, ManifestSyncResult)
    assert ok_res.success is True
    assert ok_res.status == ManifestSyncStatus.SYNCED
    assert ok_res.entries_written == 3
    assert target.read_text(encoding="utf-8") == "A\nB\nC\n"


# ---------------------------------------------------------------------------
# 7. LSX representability validation
# ---------------------------------------------------------------------------


def test_lsx_import_declines_interleaved_and_accepts_contiguous_groups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_manifest_env(
        tmp_path,
        monkeypatch,
        strategy="lsx_manifest",
        output_file="Mods/modsettings.lsx",
        seed_tiered_orders=True,
    )
    plugin = env["plugin"]
    db: DatabaseManager = env["db"]
    target: Path = env["target_path"]
    domain = env["domain"]

    uuid_101 = "00000000-0000-4000-8000-000000000101"
    uuid_102 = "00000000-0000-4000-8000-000000000102"
    uuid_103 = "00000000-0000-4000-8000-000000000103"
    uuid_104 = "00000000-0000-4000-8000-000000000104"

    (env["mods"]["A"]["staging_dir"] / "Mods" / "A" / "info.json").write_text(
        json.dumps(
            {
                "mods": [
                    {"Name": "A1", "Folder": "A1", "UUID": uuid_101},
                    {"Name": "A2", "Folder": "A2", "UUID": uuid_104},
                ]
            }
        ),
        encoding="utf-8",
    )
    (env["mods"]["B"]["staging_dir"] / "Mods" / "B" / "info.json").write_text(
        json.dumps({"mods": [{"Name": "B", "Folder": "B", "UUID": uuid_102}]}),
        encoding="utf-8",
    )
    (env["mods"]["C"]["staging_dir"] / "Mods" / "C" / "info.json").write_text(
        json.dumps({"mods": [{"Name": "C", "Folder": "C", "UUID": uuid_103}]}),
        encoding="utf-8",
    )

    def _write_lsx(uuids: list[str]) -> str:
        nodes = "\n".join(
            f'          <node id="ModuleShortDesc">\n'
            f'            <attribute id="Folder" value="F{i}" type="LSString"/>\n'
            f'            <attribute id="MD5" value="" type="LSString"/>\n'
            f'            <attribute id="Name" value="N{i}" type="LSString"/>\n'
            f'            <attribute id="PublishHandle" value="0" type="uint64"/>\n'
            f'            <attribute id="UUID" value="{u}" type="guid"/>\n'
            f'            <attribute id="Version64" value="1" type="int64"/>\n'
            f"          </node>"
            for i, u in enumerate([GUSTAV_X_UUID, *uuids])
        )
        content = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<save><version major="4" minor="8" revision="0" build="700"/>'
            '<region id="ModuleSettings"><node id="root"><children>'
            '<node id="Mods"><children>\n'
            f"{nodes}\n"
            "</children></node></children></node></region></save>\n"
        )
        target.write_text(content, encoding="utf-8")
        return content

    svc = ManifestSyncService(db)
    interleaved_content = _write_lsx([uuid_101, uuid_102, uuid_104, uuid_103])
    before_rows = db.deploy_order.get_ordered_mods(domain, "default")
    imp_bad = svc.import_from_manifest(plugin, return_result=True)
    assert isinstance(imp_bad, ManifestImportResult)
    assert imp_bad.success is False
    assert imp_bad.status == ManifestImportStatus.UNREPRESENTABLE
    assert db.deploy_order.get_ordered_mods(domain, "default") == before_rows
    assert target.read_text(encoding="utf-8") == interleaved_content

    # Contiguous group 102, 101, 104, 103 (B, A, C) is representable and imports cleanly
    _write_lsx([uuid_102, uuid_101, uuid_104, uuid_103])
    imp_ok = svc.import_from_manifest(plugin, return_result=True)
    assert isinstance(imp_ok, ManifestImportResult)
    assert imp_ok.success is True
    assert imp_ok.status == ManifestImportStatus.IMPORTED
    assert LsxManifestWriter().parse_content(
        LsxManifestWriter().generate_content(svc.build_manifest_entries(plugin), plugin)
    ) == [GUSTAV_X_UUID, uuid_102, uuid_101, uuid_104, uuid_103]


# ---------------------------------------------------------------------------
# 8. XML scoping & round-trip preservation
# ---------------------------------------------------------------------------


def test_xml_ignores_history_and_preserves_attributes_nested_subtrees_and_siblings() -> None:
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="xml_manifest",
            output_file="ModsConfig.xml",
            entry_mapping={
                "root_tag": "ModsConfigData",
                "container_tag": "activeMods",
                "item_tag": "li",
                "id_field": "folder_name",
            },
        ),
    )
    writer = XmlListManifestWriter(entry_mapping=plugin.deploy_order.entry_mapping)
    existing = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        "<ModsConfigData>\n"
        "  <history><li>C</li></history>\n"
        '  <activeMods flag="true">\n'
        "    <li>A</li>\n"
        '    <li custom="1">X<extra><value>note</value></extra></li>\n'
        "    <li>B</li>\n"
        "    <li>C</li>\n"
        "  </activeMods>\n"
        "  <other>keep</other>\n"
        "</ModsConfigData>\n"
    )
    # Must ignore <history><li>C</li></history>
    assert writer.parse_content(existing, plugin=plugin) == ["A", "X", "B", "C"]

    entries = [
        ManifestEntry(mod_uid="u-a", name="A", folder_name="A", enabled=True),
        ManifestEntry(mod_uid="u-b", name="B", folder_name="B", enabled=True),
        ManifestEntry(mod_uid="u-c", name="C", folder_name="C", enabled=True),
    ]
    output = writer.generate_content(entries, plugin, existing_content=existing)
    root = ET.fromstring(output)
    active = root.find("activeMods")
    assert active is not None
    assert active.get("flag") == "true"
    assert [child.text.strip() if child.text else "" for child in active] == ["A", "X", "B", "C"]
    x_elem = list(active)[1]
    assert x_elem.get("custom") == "1"
    nested = x_elem.find("extra/value")
    assert nested is not None and nested.text == "note"
    other = root.find("other")
    assert other is not None and other.text == "keep"
    history = root.find("history/li")
    assert history is not None and history.text == "C"

    with pytest.raises(ManifestSerializationError):
        writer.generate_content(entries, plugin, existing_content="<ModsConfigData><broken>")


# ---------------------------------------------------------------------------
# 9. Post-write readback verification
# ---------------------------------------------------------------------------


def test_post_write_readback_detects_concurrent_overwrite_without_false_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_manifest_env(tmp_path, monkeypatch)
    target: Path = env["target_path"]
    plugin = env["plugin"]
    svc = ManifestSyncService(env["db"])

    real_read_text = Path.read_text

    def overwrite_before_readback(path: Path, *args: Any, **kwargs: Any) -> str:
        # Intercept only the post-write readback (after target exists with A\nB\nC\n).
        if path == target and target.exists():
            content = real_read_text(path, *args, **kwargs)
            if content == "A\nB\nC\n":
                target.write_text("NEW\n", encoding="utf-8")
                return real_read_text(path, *args, **kwargs)
        return real_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", overwrite_before_readback)
    res = svc.sync_manifest(plugin, return_result=True)
    assert isinstance(res, ManifestSyncResult)
    assert res.success is False
    assert res.status == ManifestSyncStatus.UNVERIFIED
    assert target.read_text(encoding="utf-8") == "NEW\n"
    assert svc._state_store.get_baseline(target, env["domain"], "default") is None


def test_post_write_readback_io_error_reports_unverified_without_false_external_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_manifest_env(tmp_path, monkeypatch)
    target: Path = env["target_path"]
    plugin = env["plugin"]
    svc = ManifestSyncService(env["db"])

    real_read_text = Path.read_text
    calls = 0

    def fail_post_write_readback(path: Path, *args: Any, **kwargs: Any) -> str:
        nonlocal calls
        if path == target and target.exists():
            calls += 1
            if calls == 1:
                raise OSError(errno.EIO, "readback I/O error")
        return real_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_post_write_readback)
    res = svc.sync_manifest(plugin, return_result=True)
    assert isinstance(res, ManifestSyncResult)
    assert res.success is False
    assert res.status == ManifestSyncStatus.UNVERIFIED
    assert res.external_changes_detected is False
    assert target.read_text(encoding="utf-8") == "A\nB\nC\n"
    assert svc._state_store.get_baseline(target, env["domain"], "default") is None


# ---------------------------------------------------------------------------
# 10. Clean-view Sync toast accuracy & transient EACCES
# ---------------------------------------------------------------------------


@pytest.mark.gui
def test_deploy_order_view_sync_toast_accuracy_and_transient_eacces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
        pytest.importorskip("gi")
    from dunamodmanager.gui.views import deploy_order_view

    env = _setup_manifest_env(tmp_path, monkeypatch)
    domain = env["domain"]
    plugin = env["plugin"]
    db: DatabaseManager = env["db"]
    target: Path = env["target_path"]

    assert ManifestSyncService(db).sync_manifest(plugin) is True

    toasts: list[str] = []
    loaded: list[bool] = []
    fake_view = SimpleNamespace(
        current_game=domain,
        _is_dirty=False,
        _load_request_id=1,
        manager=SimpleNamespace(db=db),
        _get_target_profile_id=lambda: "default",
        _is_stale_request=lambda *a, **kw: False,
        _show_toast=lambda msg: toasts.append(msg),
        load_orders=lambda: loaded.append(True),
        _check_manifest_sync_state=lambda *a, **kw: None,
    )

    def sync_bg(task: Any, on_success: Any, on_error: Any) -> None:
        try:
            on_success(task())
        except Exception as err:
            on_error(err)

    monkeypatch.setattr(deploy_order_view, "run_in_background", sync_bg)

    # 1. Transient EACCES on first target read must NOT fall through to export
    target.write_text("C\nB\nA\n", encoding="utf-8")
    real_read_text = Path.read_text
    eacces_fired = False

    def deny_first_read(path: Path, *args: Any, **kwargs: Any) -> str:
        nonlocal eacces_fired
        if path == target and not eacces_fired:
            eacces_fired = True
            raise PermissionError(errno.EACCES, "permission denied")
        return real_read_text(path, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "read_text", deny_first_read)
        deploy_order_view.DeployOrderPane._on_sync_manifest(fake_view)  # type: ignore[arg-type]
    assert target.read_text(encoding="utf-8") == "C\nB\nA\n"
    assert toasts and "imported successfully" not in toasts[-1].lower()
    assert "synchronized" not in toasts[-1].lower()

    # 2. Empty file -> no success toast
    toasts.clear()
    target.write_text("", encoding="utf-8")
    deploy_order_view.DeployOrderPane._on_sync_manifest(fake_view)  # type: ignore[arg-type]
    assert toasts and "empty" in toasts[-1].lower()
    assert "imported successfully" not in toasts[-1].lower()

    # 3. Unmatched X-only file -> no success toast
    toasts.clear()
    target.write_text("X\n", encoding="utf-8")
    deploy_order_view.DeployOrderPane._on_sync_manifest(fake_view)  # type: ignore[arg-type]
    assert toasts and "matched" in toasts[-1].lower()
    assert "imported successfully" not in toasts[-1].lower()

    # 4. Valid reorder C/B/A -> success toast and reload
    toasts.clear()
    loaded.clear()
    target.write_text("C\nB\nA\n", encoding="utf-8")
    deploy_order_view.DeployOrderPane._on_sync_manifest(fake_view)  # type: ignore[arg-type]
    assert toasts and "imported successfully" in toasts[-1].lower()
    assert loaded == [True]


# ---------------------------------------------------------------------------
# 11. Text comment/annotation preservation
# ---------------------------------------------------------------------------


def test_txt_writer_preserves_leading_interleaved_and_trailing_comments() -> None:
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="text_lines",
            output_file="order.txt",
        ),
    )
    writer = TxtLinesManifestWriter()
    entries_abc = [
        ManifestEntry(mod_uid="u-a", name="A", folder_name="A", enabled=True),
        ManifestEntry(mod_uid="u-b", name="B", folder_name="B", enabled=True),
        ManifestEntry(mod_uid="u-c", name="C", folder_name="C", enabled=True),
    ]
    existing = "# header\nA\n# note before X\nX\n# note before B\nB\nC\n# trailing note\n"

    once = writer.generate_content(entries_abc, plugin, existing_content=existing)
    assert once == existing
    twice = writer.generate_content(entries_abc, plugin, existing_content=once)
    assert twice == existing

    entries_cba = [entries_abc[2], entries_abc[1], entries_abc[0]]
    reordered = writer.generate_content(entries_cba, plugin, existing_content=twice)
    assert "# header\n" in reordered
    assert "# note before X\nX\n" in reordered
    assert "# note before B\nB\n" in reordered
    assert reordered.endswith("# trailing note\n")
    assert writer.parse_content(reordered) == ["C", "B", "A", "X"]


@pytest.mark.parametrize("unsupported_errno", [errno.ENOSYS, errno.EOPNOTSUPP])
def test_write_checked_falls_back_safely_when_exchange_unsupported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unsupported_errno: int
) -> None:
    target = tmp_path / "order.txt"
    target.write_text("A\n", encoding="utf-8")
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="text_lines",
            output_file="order.txt",
        ),
    )
    writer = TxtLinesManifestWriter()
    entries = [
        ManifestEntry(mod_uid="u-a", name="A", folder_name="A", enabled=True),
        ManifestEntry(mod_uid="u-b", name="B", folder_name="B", enabled=True),
    ]

    def _raise_unsupported(_src: Path, _dst: Path) -> None:
        raise OSError(unsupported_errno, os.strerror(unsupported_errno))

    monkeypatch.setattr(manifest_base, "exchange_paths", _raise_unsupported)

    receipt = writer.write_checked(entries, target, plugin, retention=2)
    assert target.read_text(encoding="utf-8") == receipt.content
    assert "B" in receipt.content
    backups = _backup_contents(target)
    assert backups
    assert "A\n" in backups.values()

    # Concurrent external edit before fallback os.replace is rejected cleanly.
    concurrent_entries = [
        ManifestEntry(mod_uid="u-c", name="C", folder_name="C", enabled=True),
    ]

    def _concurrent_edit_then_unsupported(_src: Path, dst: Path) -> None:
        dst.write_text("EXTERNAL\n", encoding="utf-8")
        raise OSError(unsupported_errno, os.strerror(unsupported_errno))

    monkeypatch.setattr(manifest_base, "exchange_paths", _concurrent_edit_then_unsupported)

    with pytest.raises(ManifestStaleOperationError, match="Concurrent external edit"):
        writer.write_checked(concurrent_entries, target, plugin, retention=2)
    assert target.read_text(encoding="utf-8") == "EXTERNAL\n"
