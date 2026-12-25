"""Integration tests for plugin-list integrity, recovery, revisions, and profile rollback."""

from __future__ import annotations

import errno
import json
import os
import sqlite3
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.models import ModStatus
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentManifest, DeploymentRecord
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.bethesda.models import (
    BethesdaPluginHeader,
    IncompletePluginDiscoveryError,
    LoadOrderValidationError,
    PendingRecoveryError,
    PluginDecodingError,
    PluginStateReadError,
)
from dunamodmanager.core.services.bethesda.plugins_txt_service import PluginsTxtSyncService
from dunamodmanager.core.services.game_launcher_service import GameLauncherService
from dunamodmanager.core.services.profile_service import ProfileService
from tests.test_doubles import create_bethesda_mod_uid, create_synthetic_bethesda_plugin


class _StubHeaderParser:
    """Metadata-driven header parser stub for synthetic plugin fixtures."""

    def __init__(self, masters_map: dict[str, tuple[str, ...]] | None = None) -> None:
        self.masters_map = {k.lower(): v for k, v in (masters_map or {}).items()}

    def parse_header_with_error(
        self, path: Path, header_format: str | None = None
    ) -> tuple[BethesdaPluginHeader | None, str | None]:
        if not path.is_file():
            return None, f"File does not exist: {path}"
        lower = path.name.lower()
        is_master = lower.endswith((".esm", ".esl"))
        return (
            BethesdaPluginHeader(
                filename=path.name,
                is_master=is_master,
                is_light=lower.endswith(".esl"),
                is_medium=False,
                header_flags=0x0001 if is_master else 0,
                masters=self.masters_map.get(lower, ()),
            ),
            None,
        )


def _setup_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    *,
    prefix_active_asterisk: bool = True,
    sync_file_timestamps: bool = False,
    hardcoded_masters: list[str] | None = None,
    backup_retention: int = 2,
    masters_map: dict[str, tuple[str, ...]] | None = None,
) -> tuple[DatabaseManager, BaseGamePlugin, PluginsTxtSyncService, Path, Path, Path]:
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_root = tmp_path / "staging"
    staging_root.mkdir(parents=True)
    downloads_root = tmp_path / "downloads"
    downloads_root.mkdir(parents=True)
    data_home = tmp_path / "dmm_data"
    data_home.mkdir(parents=True)

    monkeypatch.setattr(config, "get_game_staging_dir", lambda _g: staging_root)
    monkeypatch.setattr(config, "get_game_download_dir", lambda _g: downloads_root)
    monkeypatch.setattr(config, "data_dir", data_home, raising=False)

    db = DatabaseManager(tmp_path / "state.db")
    request.addfinalizer(db.close)

    plugin = create_synthetic_bethesda_plugin(
        game_dir,
        staging_root,
        domain_name="test_game",
        prefix_active_asterisk=prefix_active_asterisk,
        sync_file_timestamps=sync_file_timestamps,
        hardcoded_masters=hardcoded_masters if hardcoded_masters is not None else [],
        backup_retention=backup_retention,
    )
    plugin.deploy_order.strategy = "plugins_txt"
    plugin.deploy_order.plugins_txt_path = str(game_dir / "plugins.txt")
    plugin.deploy_order.loadorder_txt_path = str(game_dir / "loadorder.txt")
    plugin.deploy_order.ccc_file_path = str(game_dir / "test_game.ccc")
    monkeypatch.setattr(
        plugin_registry,
        "find_plugin",
        lambda key: plugin if key == plugin.domain_name else None,
    )

    # Create synthetic baseline plugins
    for fname in ("A.esp", "B.esp", "C.esp"):
        (data_dir / fname).write_bytes(b"synthetic")

    parser = _StubHeaderParser(masters_map)
    svc = PluginsTxtSyncService(db=db, header_parser=parser)
    return db, plugin, svc, game_dir, data_dir, staging_root


def _row_state(db: DatabaseManager, domain: str, profile_id: str = "default") -> dict[str, dict]:
    return {
        str(r["plugin_name"]).lower(): dict(r)
        for r in db.deploy_order.get_plugin_load_orders(domain, profile_id)
    }


def _seed_baseline(
    db: DatabaseManager,
    plugin: BaseGamePlugin,
    svc: PluginsTxtSyncService,
    game_dir: Path,
    *,
    plugins_content: str = "*A.esp\r\nB.esp\r\n*C.esp\r\n",
) -> None:
    (game_dir / "plugins.txt").write_text(plugins_content, encoding="utf-8")
    svc.import_from_plugins_txt(plugin)
    svc.sync_plugins_txt(plugin)


def test_full_and_partial_directory_scan_failure_preserves_saved_choices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """Full and partial Data scan denials abort sync without wiping saved activation rows."""
    db, plugin, svc, game_dir, data_dir, _ = _setup_fixture(tmp_path, monkeypatch, request)
    _seed_baseline(db, plugin, svc, game_dir)
    plugins_txt = game_dir / "plugins.txt"
    loadorder_txt = game_dir / "loadorder.txt"
    orig_plugins = plugins_txt.read_bytes()
    orig_lo = loadorder_txt.read_bytes()
    orig_rows = _row_state(db, plugin.domain_name)
    assert orig_rows["b.esp"]["enabled"] == 0

    # Full EACCES on iterdir
    real_iterdir = Path.iterdir

    def _deny_all(self: Path):
        if self == data_dir:
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", _deny_all)
    with pytest.raises(IncompletePluginDiscoveryError):
        svc.sync_plugins_txt(plugin)
    assert plugins_txt.read_bytes() == orig_plugins
    assert loadorder_txt.read_bytes() == orig_lo
    assert _row_state(db, plugin.domain_name)["b.esp"]["enabled"] == 0

    # Partial EACCES mid-iterdir with A.esp configured as required master
    plugin.deploy_order.hardcoded_masters = ["A.esp"]

    def _deny_mid(self: Path):
        if self == data_dir:
            yield data_dir / "A.esp"
            raise PermissionError(errno.EACCES, "Interrupted directory scan")
        yield from real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", _deny_mid)
    with pytest.raises(IncompletePluginDiscoveryError):
        svc.sync_plugins_txt(plugin)
    assert plugins_txt.read_bytes() == orig_plugins
    assert loadorder_txt.read_bytes() == orig_lo
    assert _row_state(db, plugin.domain_name)["b.esp"]["enabled"] == 0

    # Restore normal access and retry: B.esp stays disabled
    monkeypatch.setattr(Path, "iterdir", real_iterdir)
    svc.sync_plugins_txt(plugin)
    assert _row_state(db, plugin.domain_name)["b.esp"]["enabled"] == 0
    assert "*B.esp" not in plugins_txt.read_text(encoding="utf-8")


def test_missing_data_dir_and_temporary_plugin_absence_preserve_disabled_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """Missing Data dir refuses sync; temporary absence keeps disabled rows until removed."""
    db, plugin, svc, game_dir, data_dir, _ = _setup_fixture(tmp_path, monkeypatch, request)
    _seed_baseline(db, plugin, svc, game_dir)
    plugins_txt = game_dir / "plugins.txt"
    orig_plugins = plugins_txt.read_bytes()

    # Move Data directory aside
    moved_dir = tmp_path / "Data_moved"
    data_dir.rename(moved_dir)
    with pytest.raises(IncompletePluginDiscoveryError):
        svc.sync_plugins_txt(plugin)
    assert plugins_txt.read_bytes() == orig_plugins
    assert _row_state(db, plugin.domain_name)["b.esp"]["enabled"] == 0

    # Restore Data directory and temporarily remove disabled B.esp
    moved_dir.rename(data_dir)
    b_path = data_dir / "B.esp"
    b_backup = tmp_path / "B.esp.away"
    b_path.rename(b_backup)

    svc.sync_plugins_txt(plugin)
    assert _row_state(db, plugin.domain_name)["b.esp"]["enabled"] == 0

    # Return B.esp and sync again: saved disabled choice survives
    b_backup.rename(b_path)
    svc.sync_plugins_txt(plugin)
    assert _row_state(db, plugin.domain_name)["b.esp"]["enabled"] == 0
    assert "*B.esp" not in plugins_txt.read_text(encoding="utf-8")

    # Intentional removal deletes the row cleanly
    removed = db.deploy_order.delete_plugin_load_orders(plugin.domain_name, "default", ["B.esp"])
    assert removed == 1
    assert "b.esp" not in _row_state(db, plugin.domain_name)


def test_ownership_checked_rollback_preserves_newer_edits_on_both_lists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """Rollback refuses to overwrite live lists modified after publication."""
    db, plugin, svc, game_dir, data_dir, _ = _setup_fixture(tmp_path, monkeypatch, request)
    _seed_baseline(db, plugin, svc, game_dir)
    (data_dir / "E.esp").write_bytes(b"synthetic")

    plugins_txt = game_dir / "plugins.txt"
    loadorder_txt = game_dir / "loadorder.txt"
    orig_set = db.deploy_order.set_plugin_load_orders

    def _edit_and_fail(*args, **kwargs):
        plugins_txt.write_text("*LATER.esp\r\n", encoding="utf-8")
        loadorder_txt.write_text("LATER.esp\r\n", encoding="utf-8")
        raise OSError(errno.EIO, "Simulated DB write failure")

    monkeypatch.setattr(db.deploy_order, "set_plugin_load_orders", _edit_and_fail)
    with pytest.raises(RuntimeError, match="incomplete recovery"):
        svc.sync_plugins_txt(plugin)

    monkeypatch.setattr(db.deploy_order, "set_plugin_load_orders", orig_set)
    # Newer live edits MUST be preserved untouched!
    assert plugins_txt.read_bytes() == b"*LATER.esp\r\n"
    assert loadorder_txt.read_bytes() == b"LATER.esp\r\n"
    # Recovery ledger must exist with pinned snapshots
    ledgers = svc.get_pending_recovery_ledgers(plugin)
    assert len(ledgers) == 1
    ledger_data = json.loads(ledgers[0].read_text(encoding="utf-8"))
    assert len(ledger_data["ownership_conflicts"]) == 2
    assert ledger_data["snapshot_dir"] is not None
    assert Path(ledger_data["snapshot_dir"]).is_dir()


def test_ownership_checked_rollback_preserves_edited_newly_created_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """Editing a newly created primary list prevents rollback from unlinking it."""
    db, plugin, svc, game_dir, _, _ = _setup_fixture(tmp_path, monkeypatch, request)
    plugins_txt = game_dir / "plugins.txt"
    loadorder_txt = game_dir / "loadorder.txt"
    assert not plugins_txt.exists()

    real_replace = os.replace

    def _edit_new_and_fail_second(src, dst):
        if Path(dst) == loadorder_txt:
            plugins_txt.write_text("*USER_NEW.esp\r\n", encoding="utf-8")
            raise OSError(errno.EIO, "Companion replace failed")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _edit_new_and_fail_second)
    with pytest.raises(RuntimeError, match="incomplete recovery"):
        svc.sync_plugins_txt(plugin)

    assert plugins_txt.exists()
    assert plugins_txt.read_bytes() == b"*USER_NEW.esp\r\n"


def test_interrupted_publication_journal_reconciles_all_three_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """Interrupted multi-target publications roll back cleanly on next call."""
    for boundary in ("after_first_list", "after_second_list", "before_db_legacy"):
        sub = tmp_path / boundary
        legacy = boundary == "before_db_legacy"
        db, plugin, svc, game_dir, data_dir, _ = _setup_fixture(
            sub,
            monkeypatch,
            request,
            prefix_active_asterisk=not legacy,
            sync_file_timestamps=legacy,
        )
        initial_content = "A.esp\r\nC.esp\r\n" if legacy else "*A.esp\r\nB.esp\r\n*C.esp\r\n"
        _seed_baseline(db, plugin, svc, game_dir, plugins_content=initial_content)
        plugins_txt = game_dir / "plugins.txt"
        loadorder_txt = game_dir / "loadorder.txt"
        orig_plugins = plugins_txt.read_bytes()
        orig_lo = loadorder_txt.read_bytes()

        if legacy:
            os.utime(data_dir / "A.esp", (100.0, 100.0))
            os.utime(data_dir / "C.esp", (200.0, 200.0))
            # Record exact baseline mtimes before adding E.esp
        (data_dir / "E.esp").write_bytes(b"synthetic")

        # Simulate abrupt interruption bypassing Python rollback handlers
        journal_path = game_dir / ".dmm_bethesda_publication_journal.json"
        saved_journal: dict[str, bytes] = {}
        real_replace = os.replace
        real_set_orders = db.deploy_order.set_plugin_load_orders

        class _SimulatedCrash(BaseException):
            pass

        def _crash_on_boundary(src, dst):
            if boundary == "after_first_list" and Path(dst) == loadorder_txt:
                saved_journal["bytes"] = journal_path.read_bytes()
                raise _SimulatedCrash()
            real_replace(src, dst)
            if boundary == "after_second_list" and Path(dst) == loadorder_txt:
                saved_journal["bytes"] = journal_path.read_bytes()
                raise _SimulatedCrash()

        def _crash_before_db(*args, **kwargs):
            if boundary == "before_db_legacy":
                saved_journal["bytes"] = journal_path.read_bytes()
                raise _SimulatedCrash()
            return real_set_orders(*args, **kwargs)

        monkeypatch.setattr(os, "replace", _crash_on_boundary)
        monkeypatch.setattr(db.deploy_order, "set_plugin_load_orders", _crash_before_db)

        try:
            with pytest.raises(_SimulatedCrash):
                svc.sync_plugins_txt(plugin)
        finally:
            monkeypatch.setattr(os, "replace", real_replace)
            monkeypatch.setattr(db.deploy_order, "set_plugin_load_orders", real_set_orders)

        # Wait: Python's except Exception didn't catch _SimulatedCrash, so the journal
        # and partial mutations remain on disk just like after SIGKILL!
        assert journal_path.is_file()

        # Reconcile directly: coherent old state restored before consuming mixed inputs
        reconciled = svc.reconcile_pending_operations(plugin)
        assert reconciled is True
        assert not journal_path.exists()
        assert plugins_txt.read_bytes() == orig_plugins
        assert loadorder_txt.read_bytes() == orig_lo
        assert "e.esp" not in _row_state(db, plugin.domain_name)
        assert not list(game_dir.glob("*.dmm_new.*"))
        if legacy:
            assert (data_dir / "A.esp").stat().st_mtime == pytest.approx(100.0, abs=0.01)
            assert (data_dir / "C.esp").stat().st_mtime == pytest.approx(200.0, abs=0.01)


def test_pinned_recovery_artifacts_survive_repeated_syncs_and_block_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """Unresolved recovery pins originals outside rotating slots and blocks later publications."""
    db, plugin, svc, game_dir, data_dir, _ = _setup_fixture(
        tmp_path, monkeypatch, request, backup_retention=2
    )
    _seed_baseline(db, plugin, svc, game_dir)
    plugins_txt = game_dir / "plugins.txt"
    distinctive = b"*A.esp\r\nB.esp\r\n*C.esp\r\n"
    assert plugins_txt.read_bytes() == distinctive
    (data_dir / "E.esp").write_bytes(b"synthetic")

    real_replace = os.replace
    real_atomic_bytes = __import__(
        "dunamodmanager.core.services.bethesda.plugins_txt_service",
        fromlist=["atomic_write_bytes"],
    ).atomic_write_bytes

    def _fail_second_and_rollback(src, dst):
        if Path(dst) == game_dir / "loadorder.txt":
            raise OSError(errno.EIO, "Companion replace error")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _fail_second_and_rollback)
    monkeypatch.setattr(
        "dunamodmanager.core.services.bethesda.plugins_txt_service.atomic_write_bytes",
        lambda p, d: (
            (_ for _ in ()).throw(OSError(errno.ENOSPC, "Disk full during rollback"))
            if Path(p) == plugins_txt
            else real_atomic_bytes(p, d)
        ),
    )

    with pytest.raises(RuntimeError, match="incomplete recovery"):
        svc.sync_plugins_txt(plugin)

    monkeypatch.setattr(os, "replace", real_replace)
    monkeypatch.setattr(
        "dunamodmanager.core.services.bethesda.plugins_txt_service.atomic_write_bytes",
        real_atomic_bytes,
    )

    ledgers = svc.get_pending_recovery_ledgers(plugin)
    assert len(ledgers) == 1

    # Repeated sync attempts beyond configured backup_retention=2 MUST be gated
    for _ in range(3):
        with pytest.raises(PendingRecoveryError):
            svc.sync_plugins_txt(plugin)

    # Pinned original snapshot remains intact and recoverable
    ledger_data = json.loads(ledgers[0].read_text(encoding="utf-8"))
    snap_dir = Path(ledger_data["snapshot_dir"])
    orig_entry = next(t for t in ledger_data["targets"] if t["path"] == str(plugins_txt))
    assert (snap_dir / orig_entry["original_snapshot"]).read_bytes() == distinctive

    # Verified reconciliation restores original and retires ledger
    assert svc.reconcile_recovery_ledger(plugin, ledgers[0], restore_originals=True) is True
    assert not svc.get_pending_recovery_ledgers(plugin)
    assert plugins_txt.read_bytes() == distinctive


@pytest.mark.parametrize("prefix_asterisk", [True, False])
def test_common_revision_keeps_imported_order_across_enable_and_companion_edits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    prefix_asterisk: bool,
) -> None:
    """Import refreshes companion loadorder.txt so later enable cannot reverse imported order."""
    db, plugin, svc, game_dir, data_dir, _ = _setup_fixture(
        tmp_path, monkeypatch, request, prefix_active_asterisk=prefix_asterisk
    )
    baseline = "*A.esp\r\nB.esp\r\n*C.esp\r\n" if prefix_asterisk else "A.esp\r\nC.esp\r\n"
    _seed_baseline(db, plugin, svc, game_dir, plugins_content=baseline)

    # Edit only primary list to reverse C before A
    edited = "*C.esp\r\nB.esp\r\n*A.esp\r\n" if prefix_asterisk else "C.esp\r\nA.esp\r\n"
    (game_dir / "plugins.txt").write_text(edited, encoding="utf-8")
    assert svc.check_external_modification(plugin) is True

    svc.import_from_plugins_txt(plugin)
    # Companion loadorder.txt MUST have refreshed transactionally
    lo_lines = [
        line.strip()
        for line in (game_dir / "loadorder.txt").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert lo_lines == ["C.esp", "A.esp"]
    assert svc.check_external_modification(plugin) is False

    # Companion-only edit MUST be detected by check_external_modification
    (game_dir / "loadorder.txt").write_text("A.esp\r\nC.esp\r\n", encoding="utf-8")
    assert svc.check_external_modification(plugin) is True
    (game_dir / "loadorder.txt").write_text("C.esp\r\nA.esp\r\n", encoding="utf-8")

    # Enabling a new mod D immediately after import preserves C before A
    uid_d = create_bethesda_mod_uid(db, plugin.domain_name, 5001)
    archive = config.get_game_download_dir(plugin.domain_name) / "mod_d.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("Data/D.esp", b"synthetic")
    db.save_downloaded_archive(
        plugin.domain_name, uid_d, "Mod D", archive.name, archive.stat().st_size, ""
    )
    db.save_local_file(plugin.domain_name, uid_d, archive.name, ModStatus.DOWNLOADED)

    state = svc.capture_deployment_state(plugin, frozenset({uid_d}))
    (data_dir / "D.esp").write_bytes(b"synthetic")
    svc.sync_plugins_txt(plugin, previous_state=state)

    final_lo = [
        line.strip()
        for line in (game_dir / "loadorder.txt").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert final_lo.index("C.esp") < final_lo.index("A.esp")


def test_saved_order_db_read_failure_blocks_sync_without_enabling_disabled_plugin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """Propagate get_plugin_load_orders failures instead of enabling loose plugins."""
    db, plugin, svc, game_dir, _, _ = _setup_fixture(tmp_path, monkeypatch, request)
    _seed_baseline(db, plugin, svc, game_dir)
    plugins_txt = game_dir / "plugins.txt"
    orig_plugins = plugins_txt.read_bytes()
    orig_get = db.deploy_order.get_plugin_load_orders

    def _fail_read(*args, **kwargs):
        raise OSError(errno.EIO, "SQLite read I/O error")

    monkeypatch.setattr(db.deploy_order, "get_plugin_load_orders", _fail_read)
    with pytest.raises(OSError) as exc_info:
        svc.sync_plugins_txt(plugin)
    assert exc_info.value.errno == errno.EIO
    assert plugins_txt.read_bytes() == orig_plugins

    monkeypatch.setattr(db.deploy_order, "get_plugin_load_orders", orig_get)
    svc.sync_plugins_txt(plugin)
    assert _row_state(db, plugin.domain_name)["b.esp"]["enabled"] == 0


def test_bidirectional_external_marker_reconciliation_and_unreadable_file_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """Deployment reconciles both external enable and disable changes, rejecting EACCES."""
    # Case 1: Marker mode - externally star B.esp and verify it stays enabled
    db, plugin, svc, game_dir, data_dir, _ = _setup_fixture(tmp_path / "star", monkeypatch, request)
    _seed_baseline(db, plugin, svc, game_dir, plugins_content="*A.esp\r\nB.esp\r\n*C.esp\r\n")
    (game_dir / "plugins.txt").write_text("*A.esp\r\n*B.esp\r\n*C.esp\r\n", encoding="utf-8")

    state = svc.capture_deployment_state(plugin, frozenset({"mod_d"}))
    (data_dir / "D.esp").write_bytes(b"synthetic")
    svc.sync_plugins_txt(plugin, previous_state=state)
    assert _row_state(db, plugin.domain_name)["b.esp"]["enabled"] == 1
    assert "*B.esp" in (game_dir / "plugins.txt").read_text(encoding="utf-8")

    # Case 2: Marker mode - externally unstar B.esp and verify it stays disabled
    (game_dir / "plugins.txt").write_text(
        "*A.esp\r\nB.esp\r\n*C.esp\r\n*D.esp\r\n", encoding="utf-8"
    )
    state2 = svc.capture_deployment_state(plugin, frozenset({"mod_e"}))
    (data_dir / "E.esp").write_bytes(b"synthetic")
    svc.sync_plugins_txt(plugin, previous_state=state2)
    assert _row_state(db, plugin.domain_name)["b.esp"]["enabled"] == 0

    # Case 3: Transient EACCES reading activation file raises PluginStateReadError
    real_read_bytes = Path.read_bytes

    def _deny_plugins(self: Path):
        if self == game_dir / "plugins.txt":
            raise PermissionError(errno.EACCES, "Cannot read plugins.txt")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _deny_plugins)
    with pytest.raises(PluginStateReadError):
        svc.capture_deployment_state(plugin, frozenset())
    monkeypatch.setattr(Path, "read_bytes", real_read_bytes)

    # Case 4: Legacy mode - changing A/C to C/B enables B, omits A, and adds managed D
    db_l, plugin_l, svc_l, game_l, data_l, staging_l = _setup_fixture(
        tmp_path / "legacy", monkeypatch, request, prefix_active_asterisk=False
    )
    _seed_baseline(db_l, plugin_l, svc_l, game_l, plugins_content="A.esp\r\nC.esp\r\n")
    uid_dl = create_bethesda_mod_uid(db_l, plugin_l.domain_name, 6001)
    mod_dl_dir = staging_l / uid_dl
    mod_dl_dir.mkdir()
    (mod_dl_dir / "D.esp").write_bytes(b"synthetic")
    (data_l / "D.esp").write_bytes(b"synthetic")
    DeploymentManifest(
        mod_uid=uid_dl,
        file_name="mod_d.zip",
        deployed_files=[
            DeploymentRecord(rel_path="D.esp", source_rel_path="D.esp", strategy="copy")
        ],
    ).save(mod_dl_dir / ".dmm_manifest.json")
    deploy_svc_l = MagicMock()
    deploy_svc_l.get_ordered_mods.return_value = [
        {"mod_uid": uid_dl, "order_index": 1000, "tier": "BODY", "enabled": True}
    ]
    deploy_svc_l.get_enabled_staging_dirs.return_value = [mod_dl_dir]
    svc_lm = PluginsTxtSyncService(
        db=db_l, deploy_order_service=deploy_svc_l, header_parser=svc_l.header_parser
    )
    (game_l / "plugins.txt").write_text("C.esp\r\nB.esp\r\n", encoding="utf-8")
    state_l = svc_lm.capture_deployment_state(plugin_l, frozenset({uid_dl}))
    svc_lm.sync_plugins_txt(plugin_l, previous_state=state_l)
    legacy_lines = [
        line.strip()
        for line in (game_l / "plugins.txt").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert legacy_lines == ["C.esp", "B.esp", "D.esp"]


def test_profile_activation_failure_restores_both_profiles_and_exact_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """Failed profile switch restores both profiles' plugin rows and exact edited list files."""
    db, plugin, svc, game_dir, data_dir, _ = _setup_fixture(tmp_path, monkeypatch, request)
    _seed_baseline(db, plugin, svc, game_dir)
    profile_svc = ProfileService(db)
    profile_svc.create_profile(plugin.domain_name, "other", "Other")
    other_pid = "other"
    (game_dir / "plugins.txt").write_text(
        "*C.esp\r\nB.esp\r\n*A.esp\r\n*Gone.esp\r\n", encoding="utf-8"
    )
    svc.import_from_plugins_txt(plugin, profile_id=other_pid)

    # Restore distinctive edited live files on default and add loose E.esp
    edited_plugins = b"*A.esp\r\nB.esp\r\n*C.esp\r\n"
    edited_lo = b"C.esp\r\nA.esp\r\n"
    (game_dir / "plugins.txt").write_bytes(edited_plugins)
    (game_dir / "loadorder.txt").write_bytes(edited_lo)
    (data_dir / "E.esp").write_bytes(b"synthetic")

    default_before = _row_state(db, plugin.domain_name, "default")
    other_before = _row_state(db, plugin.domain_name, other_pid)
    assert "gone.esp" in other_before

    mock_mgr = MagicMock()
    mock_mgr.get_local_mods.return_value = []
    mock_mgr.deploy_order_service = None

    monkeypatch.setattr(
        db.profiles,
        "set_active_profile",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            OSError(errno.EIO, "Profile pointer write failed")
        ),
    )

    with pytest.raises(RuntimeError, match="Rollback completed"):
        profile_svc.apply_profile_loadout(plugin.domain_name, other_pid, mock_mgr)

    assert (game_dir / "plugins.txt").read_bytes() == edited_plugins
    assert (game_dir / "loadorder.txt").read_bytes() == edited_lo
    assert "e.esp" not in _row_state(db, plugin.domain_name, "default")
    assert "e.esp" not in _row_state(db, plugin.domain_name, other_pid)
    assert _row_state(db, plugin.domain_name, "default") == default_before
    assert _row_state(db, plugin.domain_name, other_pid) == other_before


def test_legacy_timestamp_rollback_failure_is_recorded_and_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """Persistent timestamp rollback failures create a ledger and restore exact mtimes on retry."""
    db, plugin, svc, game_dir, data_dir, _ = _setup_fixture(
        tmp_path,
        monkeypatch,
        request,
        prefix_active_asterisk=False,
        sync_file_timestamps=True,
    )
    _seed_baseline(db, plugin, svc, game_dir, plugins_content="A.esp\r\nC.esp\r\n")
    a_path = data_dir / "A.esp"
    c_path = data_dir / "C.esp"
    os.utime(a_path, (100.0, 100.0))
    os.utime(c_path, (200.0, 200.0))
    (data_dir / "E.esp").write_bytes(b"synthetic")

    real_utime = os.utime
    calls = 0

    def _fail_after_first(path, times):
        nonlocal calls
        calls += 1
        if calls >= 2:
            raise PermissionError(errno.EACCES, "Cannot update timestamp")
        real_utime(path, times)

    monkeypatch.setattr(os, "utime", _fail_after_first)
    with pytest.raises(RuntimeError, match="Timestamp restore failed"):
        svc.sync_plugins_txt(plugin)

    monkeypatch.setattr(os, "utime", real_utime)
    ledgers = svc.get_pending_recovery_ledgers(plugin)
    assert len(ledgers) == 1
    assert svc.reconcile_recovery_ledger(plugin, ledgers[0], restore_originals=True) is True
    assert not svc.get_pending_recovery_ledgers(plugin)
    assert a_path.stat().st_mtime == pytest.approx(100.0, abs=0.01)
    assert c_path.stat().st_mtime == pytest.approx(200.0, abs=0.01)
    assert a_path.stat().st_mtime < c_path.stat().st_mtime


def test_unified_implicit_activation_for_installed_creation_dependency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """Installing a .ccc creation enables it consistently without enabling unrelated plugins."""
    db, plugin, svc, game_dir, data_dir, _ = _setup_fixture(
        tmp_path,
        monkeypatch,
        request,
        masters_map={"A.esp": ("B.esp",)},
    )
    (data_dir / "U.esp").write_bytes(b"synthetic")
    # Import omitting both B and U
    (game_dir / "plugins.txt").write_text("*A.esp\r\n*C.esp\r\n", encoding="utf-8")
    svc.import_from_plugins_txt(plugin)
    assert _row_state(db, plugin.domain_name)["b.esp"]["enabled"] == 0
    assert _row_state(db, plugin.domain_name)["u.esp"]["enabled"] == 0

    # Declare B as an installed Creation Club plugin; validation and sync now accept A -> B
    (game_dir / "test_game.ccc").write_text("B.esp\r\n", encoding="utf-8")
    svc.sync_plugins_txt(plugin)
    rows = _row_state(db, plugin.domain_name)
    assert rows["b.esp"]["enabled"] == 1
    assert rows["b.esp"]["tier"] == "HEAD"
    assert rows["u.esp"]["enabled"] == 0

    # Remove B from Data and verify unrelated U remains disabled
    (data_dir / "B.esp").unlink()
    svc_no_dep = PluginsTxtSyncService(db=db, header_parser=_StubHeaderParser())
    svc_no_dep.sync_plugins_txt(plugin)
    assert _row_state(db, plugin.domain_name)["u.esp"]["enabled"] == 0


def test_strict_decoding_rejects_malformed_input_and_accepts_utf8_bom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """Strict UTF-8 decoding rejects invalid Latin-1 bytes while supporting UTF-8 BOM."""
    db, plugin, svc, game_dir, data_dir, _ = _setup_fixture(tmp_path, monkeypatch, request)
    accented = data_dir / "Cé.esp"
    (data_dir / "C.esp").rename(accented)

    # Valid UTF-8 with BOM succeeds
    plugins_txt = game_dir / "plugins.txt"
    plugins_txt.write_bytes(b"\xef\xbb\xbf" + "*A.esp\r\nB.esp\r\n*Cé.esp\r\n".encode("utf-8"))
    count = svc.import_from_plugins_txt(plugin)
    assert count == 3
    before_rows = _row_state(db, plugin.domain_name)
    assert "cé.esp" in before_rows

    # Malformed Latin-1 0xE9 byte MUST fail before mutating DB or creating replacement names
    bad_bytes = b"*A.esp\r\nB.esp\r\n*C\xe9.esp\r\n"
    plugins_txt.write_bytes(bad_bytes)
    with pytest.raises(PluginDecodingError):
        svc.import_from_plugins_txt(plugin)

    assert plugins_txt.read_bytes() == bad_bytes
    after_rows = _row_state(db, plugin.domain_name)
    assert after_rows == before_rows
    assert not any("\ufffd" in name for name in after_rows)


def test_active_profile_sqlite_row_and_launch_guard_preserve_external_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """sqlite3.Row active profile resolves properly and launch preserves unimported edits."""
    db, plugin, svc, game_dir, _, _ = _setup_fixture(tmp_path, monkeypatch, request)
    _seed_baseline(db, plugin, svc, game_dir)
    profile_svc = ProfileService(db)
    profile_svc.create_profile(plugin.domain_name, "other", "Other")
    other_pid = "other"
    (game_dir / "plugins.txt").write_text("*C.esp\r\n*B.esp\r\nA.esp\r\n", encoding="utf-8")
    svc.import_from_plugins_txt(plugin, profile_id=other_pid)
    db.profiles.set_active_profile(plugin.domain_name, other_pid)

    # Verify sqlite3.Row resolves to other_pid instead of falling back to "default"
    active_row = db.profiles.get_active_profile(plugin.domain_name)
    assert isinstance(active_row, sqlite3.Row)
    assert svc._get_active_profile_id(plugin.domain_name) == other_pid

    # External edit present before launch is preserved instead of overwritten
    unimported = "*B.esp\r\n*C.esp\r\n*A.esp\r\n"
    (game_dir / "plugins.txt").write_bytes(unimported.encode("utf-8"))

    exe = game_dir / "test_game"
    exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    exe.chmod(0o755)
    plugin.exe_names = ["test_game"]
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda key: plugin)
    launcher = GameLauncherService(db=db)
    mock_exec = MagicMock()
    monkeypatch.setattr(launcher, "_launch_executable", mock_exec)
    monkeypatch.setattr(
        "dunamodmanager.core.services.bethesda.plugins_txt_service.PluginsTxtSyncService",
        lambda *_a, **_kw: svc,
    )
    launcher.launch_game(plugin.domain_name, db=db)
    assert mock_exec.called
    assert (game_dir / "plugins.txt").read_bytes() == unimported.encode("utf-8")


def test_missing_deployed_managed_plugin_fails_validation_even_if_staged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """Deleting only the deployed copy of a managed plugin blocks sync when depended upon."""
    db, plugin, svc, game_dir, data_dir, staging_root = _setup_fixture(
        tmp_path,
        monkeypatch,
        request,
        masters_map={"C.esp": ("D.esp",)},
    )
    uid_d = create_bethesda_mod_uid(db, plugin.domain_name, 7001)
    mod_dir = staging_root / uid_d
    mod_dir.mkdir()
    staged_d = mod_dir / "D.esp"
    staged_d.write_bytes(b"synthetic")
    deployed_d = data_dir / "D.esp"
    deployed_d.write_bytes(b"synthetic")
    DeploymentManifest(
        mod_uid=uid_d,
        file_name="mod_d.zip",
        deployed_files=[
            DeploymentRecord(rel_path="D.esp", source_rel_path="D.esp", strategy="copy")
        ],
    ).save(mod_dir / ".dmm_manifest.json")

    deploy_svc = MagicMock()
    deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid_d, "order_index": 1000, "tier": "BODY", "enabled": True}
    ]
    deploy_svc.get_enabled_staging_dirs.return_value = [mod_dir]
    svc_m = PluginsTxtSyncService(
        db=db, deploy_order_service=deploy_svc, header_parser=svc.header_parser
    )

    # Delete ONLY the deployed copy in Data/, leaving staging intact
    deployed_d.unlink()
    assert staged_d.is_file()

    with pytest.raises(LoadOrderValidationError) as exc_info:
        svc_m.sync_plugins_txt(plugin)
    assert exc_info.value.report.has_fatal_errors is True
    assert "D.esp" in exc_info.value.report.malformed_headers or (
        "D.esp" in exc_info.value.report.missing_masters.get("C.esp", [])
    )


def test_import_preserves_unaffected_parent_mod_priority_and_tier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """Importing plugins.txt leaves unaffected parent mods' tiers and priorities intact."""
    db, plugin, svc, game_dir, data_dir, staging_root = _setup_fixture(
        tmp_path, monkeypatch, request
    )
    uid_imported = create_bethesda_mod_uid(db, plugin.domain_name, 8001)
    uid_untouched = create_bethesda_mod_uid(db, plugin.domain_name, 8002)

    mod_dir = staging_root / uid_imported
    mod_dir.mkdir()
    (mod_dir / "A.esp").write_bytes(b"synthetic")
    DeploymentManifest(
        mod_uid=uid_imported,
        file_name="imported.zip",
        deployed_files=[
            DeploymentRecord(rel_path="A.esp", source_rel_path="A.esp", strategy="copy")
        ],
    ).save(mod_dir / ".dmm_manifest.json")

    db.deploy_order.set_batch_mod_orders(
        plugin.domain_name,
        "default",
        [
            (uid_imported, "HEAD", 1, 100),
            (uid_untouched, "TAIL", 2, 9500),
        ],
    )
    deploy_svc = MagicMock()
    deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid_imported, "order_index": 100, "tier": "HEAD", "enabled": True}
    ]
    deploy_svc.get_enabled_staging_dirs.return_value = [mod_dir]
    svc_m = PluginsTxtSyncService(
        db=db, deploy_order_service=deploy_svc, header_parser=svc.header_parser
    )

    (game_dir / "plugins.txt").write_text("*C.esp\r\n*A.esp\r\n*B.esp\r\n", encoding="utf-8")
    svc_m.import_from_plugins_txt(plugin)

    rows = {
        str(r["mod_uid"]): dict(r)
        for r in db.deploy_order.get_ordered_mods(plugin.domain_name, "default")
    }
    assert rows[uid_untouched]["tier"] == "TAIL"
    assert rows[uid_untouched]["tier_index"] == 2
    assert rows[uid_untouched]["order_index"] == 9500
    assert rows[uid_imported]["tier"] == "HEAD"


def test_interrupted_journal_preserves_external_edit_and_promotes_recovery_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """Reconciling an interrupted journal after an external edit preserves the newer file."""
    db, plugin, svc, game_dir, data_dir, _ = _setup_fixture(tmp_path, monkeypatch, request)
    _seed_baseline(db, plugin, svc, game_dir)
    (data_dir / "E.esp").write_bytes(b"synthetic")

    loadorder_txt = game_dir / "loadorder.txt"
    plugins_txt = game_dir / "plugins.txt"
    real_replace = os.replace

    class _SimulatedCrash(BaseException):
        pass

    def _crash_after_first(src, dst):
        if Path(dst) == loadorder_txt:
            raise _SimulatedCrash()
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _crash_after_first)
    try:
        with pytest.raises(_SimulatedCrash):
            svc.sync_plugins_txt(plugin)
    finally:
        monkeypatch.setattr(os, "replace", real_replace)

    # User edits plugins.txt while interrupted
    user_edit = b"*EXTERNAL_EDIT.esp\r\n"
    plugins_txt.write_bytes(user_edit)

    with pytest.raises(PendingRecoveryError):
        svc.sync_plugins_txt(plugin)

    assert plugins_txt.read_bytes() == user_edit
    assert len(svc.get_pending_recovery_ledgers(plugin)) == 1
    assert not (game_dir / ".dmm_bethesda_publication_journal.json").exists()


def test_transient_legacy_timestamp_failure_restores_without_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """A single timestamp failure whose undo succeeds restores exact mtimes cleanly."""
    db, plugin, svc, game_dir, data_dir, _ = _setup_fixture(
        tmp_path,
        monkeypatch,
        request,
        prefix_active_asterisk=False,
        sync_file_timestamps=True,
    )
    _seed_baseline(db, plugin, svc, game_dir, plugins_content="A.esp\r\nC.esp\r\n")
    a_path = data_dir / "A.esp"
    c_path = data_dir / "C.esp"
    os.utime(a_path, (100.0, 100.0))
    os.utime(c_path, (200.0, 200.0))
    (data_dir / "E.esp").write_bytes(b"synthetic")

    real_utime = os.utime
    failed_once = False

    def _fail_second_only(path, times):
        nonlocal failed_once
        if not failed_once and Path(path) == c_path:
            failed_once = True
            raise PermissionError(errno.EACCES, "Transient denial")
        real_utime(path, times)

    monkeypatch.setattr(os, "utime", _fail_second_only)
    with pytest.raises(PermissionError, match="Transient denial"):
        svc.sync_plugins_txt(plugin)

    assert not svc.get_pending_recovery_ledgers(plugin)
    assert a_path.stat().st_mtime == pytest.approx(100.0, abs=0.01)
    assert c_path.stat().st_mtime == pytest.approx(200.0, abs=0.01)


def test_reconcile_recovery_ledger_clears_pending_backup_journal_preserving_backups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """Reconciling a recovery ledger discards its pending backup journal and keeps backups."""
    from dunamodmanager.core.utils.atomic_io import (
        pending_backup_journal_path,
        prepare_backup_rotation,
    )

    db, plugin, svc, game_dir, data_dir, _ = _setup_fixture(
        tmp_path, monkeypatch, request, backup_retention=2
    )
    plugins_txt = game_dir / "plugins.txt"
    backup_zero = game_dir / "plugins.txt.dmm.bak"
    backup_one = game_dir / "plugins.txt.dmm.bak.1"
    distinctive = b"*A.esp\r\n*B.esp\r\n"
    _seed_baseline(db, plugin, svc, game_dir, plugins_content=distinctive.decode("utf-8"))
    backup_zero.write_bytes(b"BACKUP_GEN_0\r\n")
    backup_one.write_bytes(b"BACKUP_GEN_1\r\n")
    (data_dir / "C.esp").write_bytes(b"synthetic")

    real_replace = os.replace
    real_atomic_bytes = __import__(
        "dunamodmanager.core.utils.atomic_io", fromlist=["atomic_write_bytes"]
    ).atomic_write_bytes

    def _fail_second_and_rollback(src, dst):
        if Path(dst) == game_dir / "loadorder.txt":
            raise OSError(errno.EIO, "Companion replace error")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _fail_second_and_rollback)
    monkeypatch.setattr(
        "dunamodmanager.core.services.bethesda.plugins_txt_service.atomic_write_bytes",
        lambda p, d: (
            (_ for _ in ()).throw(OSError(errno.ENOSPC, "Disk full during rollback"))
            if Path(p) == plugins_txt
            else real_atomic_bytes(p, d)
        ),
    )

    with pytest.raises(RuntimeError, match="incomplete recovery"):
        svc.sync_plugins_txt(plugin)

    monkeypatch.setattr(os, "replace", real_replace)
    monkeypatch.setattr(
        "dunamodmanager.core.services.bethesda.plugins_txt_service.atomic_write_bytes",
        real_atomic_bytes,
    )

    ledgers = svc.get_pending_recovery_ledgers(plugin)
    assert len(ledgers) == 1

    # Simulate an orphaned pending backup rotation journal left behind before recovery.
    staged_target = game_dir / ".plugins.txt.staged.tmp"
    staged_target.write_bytes(b"STAGED_TARGET\r\n")
    plan = prepare_backup_rotation(plugins_txt, staged_target, retention=2)
    assert plan is not None
    journal_path = pending_backup_journal_path(plugins_txt)
    assert journal_path.is_file()
    assert plan.staged_backup.is_file()

    assert svc.reconcile_recovery_ledger(plugin, ledgers[0], restore_originals=True) is True
    assert not svc.get_pending_recovery_ledgers(plugin)
    assert not journal_path.exists()
    assert not plan.staged_backup.exists()
    assert plugins_txt.read_bytes() == distinctive
    assert backup_zero.read_bytes() == b"BACKUP_GEN_0\r\n"
    assert backup_one.read_bytes() == b"BACKUP_GEN_1\r\n"
