"""Behavioral regression tests for library scanning, watchers, and external file changes."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import os
import sqlite3
import uuid
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.archive import InvalidArchiveError, is_archive_file_ready
from dunamodmanager.core.archive_publication import import_archive_to_downloads
from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.downloader import DownloadJob
from dunamodmanager.core.events import LibraryRootsChanged, event_bus
from dunamodmanager.core.models.enums import (
    DownloadStatus,
    ModSourceType,
    ModStatus,
    ToolDeploymentStrategy,
    ToolRunnerType,
)
from dunamodmanager.core.models.mod_identity import ProviderModReference
from dunamodmanager.core.models.tool import Tool
from dunamodmanager.core.parser import extract_mod_info
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentManifest, DeploymentRecord
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.bethesda.models import PluginStateReadError
from dunamodmanager.core.services.bethesda.plugins_txt_service import PluginsTxtSyncService
from dunamodmanager.core.services.local_mod_scanner import LocalModScanner
from dunamodmanager.core.services.offsite_service import OffsiteModService
from dunamodmanager.core.services.relink_transaction import (
    RELINK_TXN_PREFIX,
    build_relink_journal_payload,
    capture_entry_evidence,
    create_entry_backup,
    independent_entry_backup_scope,
    replay_interrupted_relink_journals,
)
from dunamodmanager.core.staging import get_mod_staging_dir
from dunamodmanager.core.utils.atomic_io import atomic_write_json
from dunamodmanager.core.watcher import DirectoryWatcher
from tests.integration.identity_helpers import local_mod_identity

GAME = "test_game"
OTHER_GAME = "other_game"


def _write_zip(path: Path, members: dict[str, bytes]) -> tuple[int, str]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    raw = path.read_bytes()
    return len(raw), hashlib.md5(raw).hexdigest()


@pytest.fixture
def scan_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    dl_root = tmp_path / "downloads"
    st_root = tmp_path / "staging"
    game_root = tmp_path / "game"
    for directory in (dl_root / GAME, st_root / GAME, game_root):
        directory.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(config, "downloaded_mods_root", dl_root)
    monkeypatch.setattr(config, "staging_root", st_root)
    monkeypatch.setattr(config, "config_dir", tmp_path / "config")
    monkeypatch.setattr(config, "data_dir", tmp_path / "data")
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "data").mkdir(exist_ok=True)

    plugin = BaseGamePlugin(
        game_id=GAME,
        domain_name=GAME,
        display_name="Test Game",
        deployment_root=game_root,
    )
    other_plugin = BaseGamePlugin(
        game_id=OTHER_GAME,
        domain_name=OTHER_GAME,
        display_name="Other Game",
        deployment_root=tmp_path / "other_game_root",
    )
    (tmp_path / "other_game_root").mkdir(exist_ok=True)

    monkeypatch.setattr(
        plugin_registry,
        "get_plugin",
        lambda gid: plugin if gid == GAME else other_plugin,
    )
    monkeypatch.setattr(
        plugin_registry,
        "find_plugin",
        lambda gid: plugin if gid == GAME else (other_plugin if gid == OTHER_GAME else None),
    )
    monkeypatch.setattr(plugin_registry, "get_all_plugins", lambda: [plugin, other_plugin])

    db = DatabaseManager(tmp_path / "library.sqlite")
    db.profiles.create_profile(GAME, "default", "Default")
    db.profiles.set_active_profile(GAME, "default")

    class _Manager:
        def __init__(self) -> None:
            self.db = db
            self.config = config

    manager = _Manager()
    try:
        yield {
            "tmp_path": tmp_path,
            "db": db,
            "manager": manager,
            "plugin": plugin,
            "dl_dir": dl_root / GAME,
            "st_dir": st_root / GAME,
            "game_root": game_root,
        }
    finally:
        db.close()


def _register_sample_versions(env: dict) -> tuple[str, str, str]:
    db: DatabaseManager = env["db"]
    dl_dir: Path = env["dl_dir"]
    identity = db.identities.get_or_create(ProviderModReference(GAME, ModSourceType.NEXUS, "27589"))
    uid = identity.mod_uid
    db.save_mod_metadata(GAME, uid, {"name": "Sample", "version": "8", "category_id": 1})
    v7 = "Sample V07-27589-7-1700000007.zip"
    v8 = "Sample V08-27589-8-1700000008.zip"
    size7, md5_7 = _write_zip(dl_dir / v7, {"shared.bin": b"v7-payload"})
    size8, md5_8 = _write_zip(dl_dir / v8, {"shared.bin": b"v8-payload"})
    db.save_local_file(GAME, uid, v7, ModStatus.DOWNLOADED)
    db.save_local_file(GAME, uid, v8, ModStatus.DOWNLOADED)
    db.save_downloaded_archive(GAME, uid, "7001", v7, size7, md5_7, DownloadStatus.COMPLETED)
    db.save_downloaded_archive(GAME, uid, "8001", v8, size8, md5_8, DownloadStatus.COMPLETED)
    return uid, v7, v8


def _stage_and_mark_deployed(
    env: dict,
    uid: str,
    folder_name: str,
    file_name: str,
    payload: bytes,
    *,
    write_marker: bool = True,
    write_manifest: bool = True,
) -> Path:
    sdir: Path = env["st_dir"] / f"{folder_name}_{uid}"
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "shared.bin").write_bytes(payload)
    if write_marker:
        (sdir / ".dmm_staged").write_text(file_name, encoding="utf-8")
    if write_manifest:
        dest = env["game_root"] / "shared.bin"
        dest.write_bytes(payload)
        DeploymentManifest(
            mod_uid=uid,
            file_name=file_name,
            deployed_files=[DeploymentRecord("shared.bin", "copy")],
            deployment_root=str(env["game_root"]),
        ).save(sdir / ".dmm_manifest.json")
    return sdir


def test_refresh_preserves_duplicate_staged_versions_and_user_edits(scan_env):
    db: DatabaseManager = scan_env["db"]
    uid, v7, v8 = _register_sample_versions(scan_env)
    dir_v7 = _stage_and_mark_deployed(scan_env, uid, "Sample", v7, b"v7-payload")
    (dir_v7 / "personal.ini").write_text("user_setting=keep\n", encoding="utf-8")
    dir_v8 = _stage_and_mark_deployed(scan_env, uid, "Other", v8, b"v8-payload")

    db.update_local_file_status(GAME, v7, ModStatus.ENABLED)
    db.update_local_file_status(GAME, v8, ModStatus.ENABLED)
    db.set_active_file(GAME, uid, "Sample", v7)

    scanner = LocalModScanner(db, manager=scan_env["manager"])
    full_mods = scanner.scan_local_mods(GAME)
    assert len(full_mods) == 1
    assert full_mods[0]["active_file_name"] == v7
    assert full_mods[0]["has_duplicate_enabled"] is True
    assert full_mods[0]["needs_repair"] is True
    assert scanner.last_scan_incomplete is True
    assert dir_v7.exists()
    assert (dir_v7 / "personal.ini").read_text(encoding="utf-8") == "user_setting=keep\n"
    assert dir_v8.exists()
    assert (scan_env["game_root"] / "shared.bin").read_bytes() == b"v8-payload"

    targeted_mods = scanner.scan_local_mods(GAME, target_ids={uid})
    assert len(targeted_mods) == 1
    assert targeted_mods[0]["active_file_name"] == v7
    assert dir_v7.exists()
    assert (dir_v7 / "personal.ini").exists()
    assert dir_v8.exists()


@pytest.mark.parametrize("first_version", ["v7", "v8"])
def test_marker_reconstruction_prefers_manifest_regardless_of_enumeration_order(
    scan_env, monkeypatch: pytest.MonkeyPatch, first_version: str
):
    db: DatabaseManager = scan_env["db"]
    dl_dir: Path = scan_env["dl_dir"]
    uid, v7, v8 = _register_sample_versions(scan_env)
    dir_v7 = _stage_and_mark_deployed(
        scan_env, uid, "Sample", v7, b"v7-payload", write_marker=False, write_manifest=True
    )
    db.update_local_file_status(GAME, v7, ModStatus.ENABLED)
    db.update_local_file_status(GAME, v8, ModStatus.DOWNLOADED)
    db.set_active_file(GAME, uid, "Sample", v7)

    orig_iterdir = Path.iterdir

    def ordered_iterdir(self: Path):
        items = list(orig_iterdir(self))
        if self == dl_dir:
            if first_version == "v8":
                return iter(sorted(items, key=lambda p: p.name, reverse=True))
            return iter(sorted(items, key=lambda p: p.name))
        return iter(items)

    monkeypatch.setattr(Path, "iterdir", ordered_iterdir)

    scanner = LocalModScanner(db, manager=scan_env["manager"])
    mods = scanner.scan_local_mods(GAME)
    assert len(mods) == 1
    statuses = {f["file_name"]: f["status"] for f in mods[0]["files"]}
    assert statuses[v7] == ModStatus.ENABLED
    assert statuses[v8] == ModStatus.DOWNLOADED
    assert (dir_v7 / ".dmm_staged").read_text(encoding="utf-8").strip() == v7
    assert db.get_local_file_status(GAME, v7) == ModStatus.ENABLED
    assert db.get_local_file_status(GAME, v8) == ModStatus.DOWNLOADED


def test_unreadable_staging_marker_preserves_existing_state_and_bytes(
    scan_env, monkeypatch: pytest.MonkeyPatch
):
    db: DatabaseManager = scan_env["db"]
    uid, v7, v8 = _register_sample_versions(scan_env)
    dir_v7 = _stage_and_mark_deployed(scan_env, uid, "Sample", v7, b"v7-payload")
    marker = dir_v7 / ".dmm_staged"
    marker.write_text("other.zip", encoding="utf-8")
    db.update_local_file_status(GAME, v7, ModStatus.DISABLED)
    db.update_local_file_status(GAME, v8, ModStatus.DOWNLOADED)

    orig_read_text = Path.read_text

    def fail_marker_read(self: Path, *args, **kwargs):
        if self == marker:
            raise OSError(errno.EIO, "Input/output error")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_marker_read)

    scanner = LocalModScanner(db, manager=scan_env["manager"])
    mods = scanner.scan_local_mods(GAME)
    assert len(mods) == 1
    assert scanner.last_scan_incomplete is True
    assert any(str(marker) == issue["path"] for issue in scanner.last_scan_issues)
    assert db.get_local_file_status(GAME, v7) == ModStatus.DISABLED
    assert db.get_local_file_status(GAME, v8) == ModStatus.DOWNLOADED
    assert orig_read_text(marker, encoding="utf-8") == "other.zip"


def test_corrupt_and_foreign_manifests_surface_discrepancy_without_enabling_disabled_component(
    scan_env,
):
    db: DatabaseManager = scan_env["db"]
    uid, v7, v8 = _register_sample_versions(scan_env)
    dir_v7 = _stage_and_mark_deployed(
        scan_env, uid, "Sample", v7, b"v7-payload", write_manifest=False
    )
    (dir_v7 / ".dmm_manifest.json").write_text("bad", encoding="utf-8")
    db.update_local_file_status(GAME, v7, ModStatus.DISABLED)

    scanner = LocalModScanner(db, manager=scan_env["manager"])
    mods = scanner.scan_local_mods(GAME)
    v7_entry = next(f for f in mods[0]["files"] if f["file_name"] == v7)
    assert v7_entry["status"] == ModStatus.DISABLED
    assert v7_entry["needs_repair"] is True
    assert db.get_local_file_status(GAME, v7) == ModStatus.DISABLED

    # Foreign manifest referencing another archive must also not enable v7.
    DeploymentManifest(
        mod_uid=uid,
        file_name=v8,
        deployed_files=[DeploymentRecord("shared.bin", "copy")],
        deployment_root=str(scan_env["game_root"]),
    ).save(dir_v7 / ".dmm_manifest.json")
    mods = scanner.scan_local_mods(GAME)
    v7_entry = next(f for f in mods[0]["files"] if f["file_name"] == v7)
    assert v7_entry["status"] == ModStatus.DISABLED
    assert v7_entry["needs_repair"] is True
    assert db.get_local_file_status(GAME, v7) == ModStatus.DISABLED


def test_temporary_archive_absence_preserves_persisted_version_selection(scan_env):
    db: DatabaseManager = scan_env["db"]
    dl_dir: Path = scan_env["dl_dir"]
    uid, v7, v8 = _register_sample_versions(scan_env)
    db.set_active_file(GAME, uid, "Sample", v7)

    backup = scan_env["tmp_path"] / v7
    (dl_dir / v7).rename(backup)
    scanner = LocalModScanner(db, manager=scan_env["manager"])
    mods_missing = scanner.scan_local_mods(GAME)
    assert mods_missing[0]["active_file_name"] == v8
    assert mods_missing[0]["selected_file_missing"] is True
    assert mods_missing[0]["persisted_active_file_name"] == v7

    # Persisted choice must still point at v7.
    opts = db.get_mod_user_options(GAME, uid)
    assert opts[f"{uid}_Sample"]["active_file_name"] == v7

    backup.rename(dl_dir / v7)
    mods_restored = scanner.scan_local_mods(GAME)
    assert mods_restored[0]["active_file_name"] == v7


def test_watcher_deletion_preserves_installed_component_and_rolls_back_on_second_write_failure(
    scan_env, monkeypatch: pytest.MonkeyPatch
):
    from gi.repository import Gio

    db: DatabaseManager = scan_env["db"]
    dl_dir: Path = scan_env["dl_dir"]
    uid, v7, v8 = _register_sample_versions(scan_env)
    _stage_and_mark_deployed(scan_env, uid, "Sample", v7, b"v7-payload")
    db.update_local_file_status(GAME, v7, ModStatus.ENABLED)

    watcher = DirectoryWatcher(db, manager=scan_env["manager"])

    # Deleting an enabled component's archive keeps its live DB obligations.
    (dl_dir / v7).unlink()
    watcher._process_download_change(dl_dir / v7, Gio.FileMonitorEvent.DELETED, GAME)
    assert (uid, v7) in db.profiles.get_active_enabled_components(GAME)
    assert db.get_local_file_status(GAME, v7) == ModStatus.ENABLED
    assert db.get_downloaded_archive_filename(GAME, uid, "7001") == v7

    # Deleting a plain Downloaded archive rolls back both deletes if the second write fails.
    (dl_dir / v8).unlink()

    def fail_history_delete(*args, **kwargs):
        raise sqlite3.OperationalError("simulated I/O error")

    monkeypatch.setattr(
        db.mods.download_history, "delete_downloaded_archive_by_name", fail_history_delete
    )
    with pytest.raises(sqlite3.OperationalError, match="simulated I/O error"):
        watcher._process_download_change(dl_dir / v8, Gio.FileMonitorEvent.DELETED, GAME)

    assert v8 in db.get_existing_local_files(GAME, [v8])
    assert db.get_downloaded_archive_filename(GAME, uid, "8001") == v8


def test_watcher_rename_reconciles_identity_without_creating_duplicate_offsite_mod(scan_env):
    from gi.repository import Gio

    db: DatabaseManager = scan_env["db"]
    dl_dir: Path = scan_env["dl_dir"]
    uid, v7, v8 = _register_sample_versions(scan_env)
    _stage_and_mark_deployed(scan_env, uid, "Sample", v7, b"v7-payload")
    db.update_local_file_status(GAME, v7, ModStatus.ENABLED)

    watcher = DirectoryWatcher(db, manager=scan_env["manager"])

    # Rename enabled archive: preserves live deployment and links renamed archive to same identity.
    renamed_v7 = dl_dir / "RenamedV7.zip"
    (dl_dir / v7).rename(renamed_v7)
    watcher._process_download_change(dl_dir / v7, Gio.FileMonitorEvent.DELETED, GAME)
    watcher._process_download_change(renamed_v7, Gio.FileMonitorEvent.CREATED, GAME)

    assert (uid, v7) in db.profiles.get_active_enabled_components(GAME)
    assert db.get_downloaded_archive_filename(GAME, uid, "7001") == "RenamedV7.zip"
    assert not any(i.source == ModSourceType.OFFSITE for i in db.identities.list_for_game(GAME))

    # Rename plain Downloaded archive when the new path is observed before cleanup.
    renamed_v8 = dl_dir / "RenamedV8.zip"
    (dl_dir / v8).rename(renamed_v8)
    watcher._process_download_change(renamed_v8, Gio.FileMonitorEvent.CREATED, GAME)
    watcher._process_download_change(dl_dir / v8, Gio.FileMonitorEvent.DELETED, GAME)

    assert db.get_downloaded_archive_filename(GAME, uid, "8001") == "RenamedV8.zip"
    assert "RenamedV8.zip" in db.get_existing_local_files(GAME, ["RenamedV8.zip"])
    assert v8 not in db.get_existing_local_files(GAME, [v8])


def test_staged_only_mod_remains_visible_without_archive_in_downloads(scan_env):
    db: DatabaseManager = scan_env["db"]
    dl_dir: Path = scan_env["dl_dir"]
    uid, v7, _v8 = _register_sample_versions(scan_env)
    _stage_and_mark_deployed(scan_env, uid, "Sample", v7, b"v7-payload")
    db.update_local_file_status(GAME, v7, ModStatus.ENABLED)
    (dl_dir / v7).unlink()

    scanner = LocalModScanner(db, manager=scan_env["manager"])
    mods = scanner.get_local_mods(GAME)
    assert len(mods) == 1
    v7_entry = next(f for f in mods[0]["files"] if f["file_name"] == v7)
    assert v7_entry["status"] == ModStatus.ENABLED
    assert v7_entry["source_missing"] is True


def test_watcher_coalesces_delayed_delete_and_create_preserving_archive_history(
    scan_env, monkeypatch: pytest.MonkeyPatch
):
    from gi.repository import Gio

    db: DatabaseManager = scan_env["db"]
    dl_dir: Path = scan_env["dl_dir"]
    uid, v7, _v8 = _register_sample_versions(scan_env)
    expected_bytes = (dl_dir / v7).read_bytes()
    expected_md5 = hashlib.md5(expected_bytes).hexdigest()

    watcher = DirectoryWatcher(db, manager=scan_env["manager"])
    submitted_tasks: list = []
    monkeypatch.setattr(watcher, "_submit", submitted_tasks.append)

    class _FakeFile:
        def __init__(self, path: Path) -> None:
            self._path = path

        def get_path(self) -> str:
            return str(self._path)

    backup = scan_env["tmp_path"] / v7
    (dl_dir / v7).rename(backup)
    watcher._on_download_changed(
        MagicMock(),
        _FakeFile(dl_dir / v7),
        _FakeFile(dl_dir / v7),
        Gio.FileMonitorEvent.DELETED,
        GAME,
    )
    backup.rename(dl_dir / v7)
    watcher._on_download_changed(
        MagicMock(),
        _FakeFile(dl_dir / v7),
        _FakeFile(dl_dir / v7),
        Gio.FileMonitorEvent.CREATED,
        GAME,
    )

    assert len(submitted_tasks) == 2
    for task in submitted_tasks:
        task()

    recs = db.mods.get_archive_records_by_name(GAME, v7)
    assert len(recs) == 1
    assert recs[0]["file_id"] == "7001"
    assert recs[0]["file_size"] == len(expected_bytes)
    assert recs[0]["md5_hash"] == expected_md5
    assert recs[0]["status"] == DownloadStatus.COMPLETED


def test_shared_readiness_and_archive_validation_defer_partial_zero_and_locked_files(scan_env):
    from gi.repository import Gio

    db: DatabaseManager = scan_env["db"]
    dl_dir: Path = scan_env["dl_dir"]
    candidate = dl_dir / "Independent.zip"

    # Zero-byte file is deferred everywhere.
    candidate.write_bytes(b"")
    assert is_archive_file_ready(candidate) is False
    watcher = DirectoryWatcher(db, manager=scan_env["manager"])
    scanner = LocalModScanner(db, manager=scan_env["manager"])
    assert watcher._process_download_change(candidate, Gio.FileMonitorEvent.CREATED, GAME) is False
    scanner.scan_local_mods(GAME)
    assert db.mods.get_archive_records_by_name(GAME, candidate.name) == []

    # Partial 1-byte file is rejected across discovery and ingestion paths.
    candidate.write_bytes(b"x")
    with pytest.raises(InvalidArchiveError):
        OffsiteModService(db, manager=scan_env["manager"]).ingest_from_path(GAME, candidate)
    uid = local_mod_identity(db, GAME).mod_uid
    with pytest.raises(InvalidArchiveError):
        import_archive_to_downloads(db, candidate, dl_dir, GAME, uid)
    assert watcher._process_download_change(candidate, Gio.FileMonitorEvent.CREATED, GAME) is False
    scanner.scan_local_mods(GAME)
    assert db.mods.get_archive_records_by_name(GAME, candidate.name) == []

    # Exclusively locked file is deferred.
    valid_size, valid_md5 = _write_zip(candidate, {"mod.txt": b"complete"})
    with open(candidate, "rb") as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            assert is_archive_file_ready(candidate) is False
            assert (
                watcher._process_download_change(candidate, Gio.FileMonitorEvent.CREATED, GAME)
                is False
            )
            scanner.scan_local_mods(GAME)
            assert db.mods.get_archive_records_by_name(GAME, candidate.name) == []
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)

    # Once final and unlocked, watcher registers Completed with exact size and MD5.
    assert watcher._process_download_change(candidate, Gio.FileMonitorEvent.CHANGES_DONE_HINT, GAME)
    recs = db.mods.get_archive_records_by_name(GAME, candidate.name)
    assert len(recs) == 1
    assert recs[0]["file_size"] == valid_size
    assert recs[0]["md5_hash"] == valid_md5
    assert recs[0]["status"] == DownloadStatus.COMPLETED


def test_same_name_archive_replacement_flags_stale_record_and_preserves_deployment_identity(
    scan_env,
):
    from gi.repository import Gio

    db: DatabaseManager = scan_env["db"]
    dl_dir: Path = scan_env["dl_dir"]
    uid, v7, _v8 = _register_sample_versions(scan_env)
    _stage_and_mark_deployed(scan_env, uid, "Sample", v7, b"v7-payload")
    db.update_local_file_status(GAME, v7, ModStatus.ENABLED)

    watcher = DirectoryWatcher(db, manager=scan_env["manager"])
    scanner = LocalModScanner(db, manager=scan_env["manager"])
    target = dl_dir / v7

    # Unchanged content keeps Completed status.
    assert (
        watcher._process_download_change(target, Gio.FileMonitorEvent.CHANGES_DONE_HINT, GAME)
        is False
    )
    assert db.mods.get_archive_records_by_name(GAME, v7)[0]["status"] == DownloadStatus.COMPLETED

    # Truncation flags stale record as Error while keeping deployment Enabled.
    original_bytes = target.read_bytes()
    target.write_bytes(b"corrupt")
    assert (
        watcher._process_download_change(target, Gio.FileMonitorEvent.CHANGES_DONE_HINT, GAME)
        is True
    )
    assert db.mods.get_archive_records_by_name(GAME, v7)[0]["status"] == DownloadStatus.ERROR
    assert db.get_local_file_status(GAME, v7) == ModStatus.ENABLED

    # Restoring original bytes restores Completed.
    target.write_bytes(original_bytes)
    assert (
        watcher._process_download_change(target, Gio.FileMonitorEvent.CHANGES_DONE_HINT, GAME)
        is True
    )
    assert db.mods.get_archive_records_by_name(GAME, v7)[0]["status"] == DownloadStatus.COMPLETED

    # Same-size replacement with different bytes is detected by scanner digest check.
    same_size = bytearray(original_bytes)
    idx = same_size.find(b"v7-payload")
    assert idx != -1
    same_size[idx : idx + len(b"v7-payload")] = b"XX-payload"
    target.write_bytes(bytes(same_size))
    assert len(target.read_bytes()) == len(original_bytes)
    mods = scanner.scan_local_mods(GAME)
    assert db.mods.get_archive_records_by_name(GAME, v7)[0]["status"] == DownloadStatus.ERROR
    v7_entry = next(f for f in mods[0]["files"] if f["file_name"] == v7)
    assert v7_entry["status"] == ModStatus.ENABLED
    assert v7_entry["file_id"] == "7001"
    assert v7_entry["needs_repair"] is True


def test_non_archive_and_temp_files_with_provider_id_stay_outside_inventory(scan_env):
    db: DatabaseManager = scan_env["db"]
    dl_dir: Path = scan_env["dl_dir"]
    _register_sample_versions(scan_env)
    personal_txt = dl_dir / "Sample-27589-1-1700000000.txt"
    personal_txt.write_text("personal notes", encoding="utf-8")
    temp_part = dl_dir / "Sample-27589-1-1700000000.zip.part"
    temp_part.write_bytes(b"partial")

    assert extract_mod_info(personal_txt.name) is None
    assert extract_mod_info(temp_part.name) is None

    scanner = LocalModScanner(db, manager=scan_env["manager"])
    mods = scanner.scan_local_mods(GAME)
    all_names = {f["file_name"] for m in mods for f in m["files"]}
    assert personal_txt.name not in all_names
    assert temp_part.name not in all_names


def test_disabled_sibling_staging_status_survives_repeated_scans(scan_env):
    db: DatabaseManager = scan_env["db"]
    uid, v7, v8 = _register_sample_versions(scan_env)
    _stage_and_mark_deployed(scan_env, uid, "Sample", v7, b"v7-payload", write_manifest=False)
    _stage_and_mark_deployed(scan_env, uid, "Other", v8, b"v8-payload", write_manifest=False)
    db.update_local_file_status(GAME, v7, ModStatus.DISABLED)
    db.update_local_file_status(GAME, v8, ModStatus.DISABLED)
    db.set_active_file(GAME, uid, "Sample", v7)

    scanner = LocalModScanner(db, manager=scan_env["manager"])
    for _ in range(2):
        mods = scanner.scan_local_mods(GAME)
        statuses = {f["file_name"]: f["status"] for f in mods[0]["files"]}
        assert statuses[v7] == ModStatus.DISABLED
        assert statuses[v8] == ModStatus.DISABLED
        assert db.get_local_file_status(GAME, v7) == ModStatus.DISABLED
        assert db.get_local_file_status(GAME, v8) == ModStatus.DISABLED


def test_watcher_download_suppression_is_scoped_to_live_same_game_jobs(
    scan_env, monkeypatch: pytest.MonkeyPatch
):
    from gi.repository import Gio

    from dunamodmanager.core.downloader import downloader

    dl_dir: Path = scan_env["dl_dir"]
    candidate = dl_dir / "Independent.zip"
    _write_zip(candidate, {"asset.bin": b"ok"})

    watcher = DirectoryWatcher(scan_env["db"], manager=scan_env["manager"])
    submitted: list = []
    monkeypatch.setattr(watcher, "_submit", submitted.append)

    class _FakeFile:
        def get_path(self) -> str:
            return str(candidate)

    other_job = DownloadJob(
        game_domain=OTHER_GAME,
        mod_uid=str(uuid.uuid4()),
        file_id="1",
        url="https://example.invalid/a",
        status=DownloadStatus.DOWNLOADING,
        expected_filename=candidate.name,
    )
    completed_same_job = DownloadJob(
        game_domain=GAME,
        mod_uid=str(uuid.uuid4()),
        file_id="2",
        url="https://example.invalid/b",
        status=DownloadStatus.COMPLETED,
        expected_filename=candidate.name,
        download_dir=dl_dir,
    )
    monkeypatch.setattr(downloader, "get_jobs", lambda: [other_job, completed_same_job])
    watcher._on_download_changed(
        MagicMock(), _FakeFile(), _FakeFile(), Gio.FileMonitorEvent.CREATED, GAME
    )
    assert len(submitted) == 1

    live_same_job = DownloadJob(
        game_domain=GAME,
        mod_uid=str(uuid.uuid4()),
        file_id="3",
        url="https://example.invalid/c",
        status=DownloadStatus.DOWNLOADING,
        expected_filename=candidate.name,
        download_dir=dl_dir,
    )
    monkeypatch.setattr(downloader, "get_jobs", lambda: [live_same_job])
    submitted.clear()
    watcher._on_download_changed(
        MagicMock(), _FakeFile(), _FakeFile(), Gio.FileMonitorEvent.CREATED, GAME
    )
    assert submitted == []


def test_malformed_filename_and_invalid_utf8_marker_are_isolated_per_entry(scan_env):
    db: DatabaseManager = scan_env["db"]
    dl_dir: Path = scan_env["dl_dir"]
    uid, v7, _v8 = _register_sample_versions(scan_env)
    dir_v7 = _stage_and_mark_deployed(scan_env, uid, "Sample", v7, b"v7-payload")
    db.update_local_file_status(GAME, v7, ModStatus.ENABLED)

    bad_date = dl_dir / "Sample 49231 1 2026-13-33T10-00Z abc.zip"
    _write_zip(bad_date, {"a.bin": b"1"})
    assert extract_mod_info(bad_date.name) is None

    marker = dir_v7 / ".dmm_staged"
    marker.write_bytes(b"\xff")

    scanner = LocalModScanner(db, manager=scan_env["manager"])
    mods = scanner.scan_local_mods(GAME)
    assert scanner.last_scan_incomplete is True
    assert any(str(marker) == issue["path"] for issue in scanner.last_scan_issues)
    assert any(f["file_name"] == v7 for m in mods for f in m["files"])
    assert db.get_local_file_status(GAME, v7) == ModStatus.ENABLED

    # Fixing the marker clears the incomplete-scan flag.
    marker.write_text(v7, encoding="utf-8")
    mods_after = scanner.scan_local_mods(GAME)
    assert any(
        f["file_name"] == v7 and f["status"] == ModStatus.ENABLED
        for m in mods_after
        for f in m["files"]
    )
    assert not any(str(marker) == issue["path"] for issue in scanner.last_scan_issues)


@pytest.mark.gui
def test_global_library_root_guard_blocks_changes_with_active_deployments_and_rebinds_watcher(
    scan_env, monkeypatch: pytest.MonkeyPatch
):
    from dunamodmanager.gui.preferences.general_page import _validate_and_apply_library_root

    db: DatabaseManager = scan_env["db"]
    uid, v7, _v8 = _register_sample_versions(scan_env)
    _stage_and_mark_deployed(scan_env, uid, "Sample", v7, b"v7-payload")
    db.update_local_file_status(GAME, v7, ModStatus.ENABLED)

    toasts: list[str] = []

    class _FakeWin:
        def __init__(self) -> None:
            self.manager = scan_env["manager"]

        def add_toast(self, toast) -> None:
            toasts.append(toast.get_title())

    fake_win = _FakeWin()
    new_dl = scan_env["tmp_path"] / "new_downloads"
    new_st = scan_env["tmp_path"] / "new_staging"
    new_dl.mkdir()
    new_st.mkdir()

    assert _validate_and_apply_library_root(fake_win, staging_root=new_st) is False
    assert _validate_and_apply_library_root(fake_win, downloaded_mods_root=new_dl) is False
    assert len(toasts) == 2

    # Once disabled, changing roots is allowed.
    db.update_local_file_status(GAME, v7, ModStatus.DISABLED)
    sdir = get_mod_staging_dir(GAME, uid, "Sample", file_name=v7)
    (sdir / ".dmm_manifest.json").unlink()
    assert _validate_and_apply_library_root(fake_win, staging_root=new_st) is True

    # LibraryRootsChanged subscription restarts watcher cleanly.
    restarted = []
    unsub = event_bus.subscribe(LibraryRootsChanged, lambda _ev: restarted.append(True))
    try:
        event_bus.publish(LibraryRootsChanged())
    finally:
        unsub()
    assert restarted == [True]


@pytest.mark.gui
def test_global_library_root_guard_detects_active_db_records_without_manifests(scan_env):
    from dunamodmanager.gui.preferences.general_page import _has_active_deployments_for_global_roots

    db: DatabaseManager = scan_env["db"]
    _uid, v7, _v8 = _register_sample_versions(scan_env)

    class _FakeWin:
        def __init__(self) -> None:
            self.manager = scan_env["manager"]

    fake_win = _FakeWin()
    # Initially no active DB rows and no manifests on disk.
    assert (
        _has_active_deployments_for_global_roots(
            fake_win, checking_downloads=True, checking_staging=True
        )
        is False
    )

    for active_status in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL):
        db.update_local_file_status(GAME, v7, active_status)
        assert (
            _has_active_deployments_for_global_roots(
                fake_win, checking_downloads=False, checking_staging=True
            )
            is True
        )
        assert (
            _has_active_deployments_for_global_roots(
                fake_win, checking_downloads=True, checking_staging=False
            )
            is True
        )

    db.update_local_file_status(GAME, v7, ModStatus.DISABLED)
    assert (
        _has_active_deployments_for_global_roots(
            fake_win, checking_downloads=True, checking_staging=True
        )
        is False
    )


@pytest.mark.gui
def test_global_library_root_guard_fails_closed_on_db_and_manifest_errors(
    scan_env, monkeypatch: pytest.MonkeyPatch
):
    from dunamodmanager.core.plugins import models as plugin_models
    from dunamodmanager.gui.preferences.general_page import _has_active_deployments_for_global_roots

    db: DatabaseManager = scan_env["db"]

    class _FakeWin:
        def __init__(self) -> None:
            self.manager = scan_env["manager"]

    fake_win = _FakeWin()

    def _raise_db_error(_domain: str):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "get_local_file_candidates", _raise_db_error)
    assert (
        _has_active_deployments_for_global_roots(
            fake_win, checking_downloads=False, checking_staging=True
        )
        is True
    )

    # Restore clean DB check and force manifest inspection OSError.
    monkeypatch.setattr(db, "get_local_file_candidates", lambda _domain: [])

    def _raise_fs_error(_staging_dir: Path, _deployment_root: Path | None = None) -> bool:
        raise OSError(errno.EACCES, "permission denied")

    monkeypatch.setattr(plugin_models, "has_active_deployments", _raise_fs_error)
    assert (
        _has_active_deployments_for_global_roots(
            fake_win, checking_downloads=False, checking_staging=True
        )
        is True
    )


def test_installed_mod_summaries_and_component_candidates_include_active_tools(scan_env):
    db: DatabaseManager = scan_env["db"]
    uid, v7, v8 = _register_sample_versions(scan_env)
    db.tools.save_tool(
        Tool(
            tool_id="sample_tool",
            game_id=GAME,
            mod_uid=uid,
            name="Sample Tool",
            executable_path="tool.exe",
            runner_type=ToolRunnerType.NATIVE,
            deployment_strategy=ToolDeploymentStrategy.ISOLATED,
        )
    )
    db.update_local_file_status(GAME, v7, ModStatus.ACTIVE_TOOL)
    db.update_local_file_status(GAME, v8, ModStatus.DOWNLOADED)

    summaries = db.get_installed_mod_summaries(GAME)
    summary_by_uid = {s["mod_uid"]: s for s in summaries}
    assert summary_by_uid[uid]["status"] == ModStatus.ACTIVE_TOOL

    candidates = db.get_local_file_candidates(GAME)
    by_name = {c["file_name"]: c for c in candidates}
    assert by_name[v7]["mod_uid"] == uid
    assert by_name[v7]["status"] == ModStatus.ACTIVE_TOOL
    assert by_name[v7]["file_id"] == "7001"
    assert by_name[v7]["provider_mod_id"] == "27589"
    assert by_name[v8]["status"] == ModStatus.DOWNLOADED


def test_relink_replay_rebinds_manifest_when_backup_already_absent_and_matches_original(
    tmp_path: Path,
):
    game_root = tmp_path / "game"
    staging_root = tmp_path / "staging"
    staging_dir = staging_root / "mod_1"
    game_root.mkdir()
    staging_dir.mkdir(parents=True)

    target_file = game_root / "shared.bin"
    target_file.write_bytes(b"original-bytes")
    orig_target_ev = capture_entry_evidence(target_file)

    manifest_path = staging_dir / ".dmm_manifest.json"
    orig_st = os.lstat(target_file)
    DeploymentManifest(
        mod_uid="8d5699c8-8534-5c29-9f9f-17eb2662aae8",
        file_name="mod.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="shared.bin",
                strategy="copy",
                sha256=orig_target_ev["sha256"],
                physical_root=str(game_root),
                dest_dev=orig_st.st_dev,
                dest_ino=orig_st.st_ino,
                dest_size=orig_st.st_size,
                dest_mtime_ns=orig_st.st_mtime_ns,
            )
        ],
        deployment_root=str(game_root),
    ).save(manifest_path)

    orig_manifest_ev = capture_entry_evidence(manifest_path)

    backup_file = game_root / ".dmm_relink_bak_shared.bin"
    with independent_entry_backup_scope(True):
        create_entry_backup(target_file, backup_file)
    backup_ev = capture_entry_evidence(backup_file)
    # Simulate the copy file having been modified before replay restores the backup.
    target_file.write_bytes(b"mutated-bytes!")

    # Manifest backup is already gone, but live manifest still matches original evidence.
    missing_manifest_backup = staging_dir / ".dmm_relink_bak_manifest.json"
    txn_path = staging_dir / f"{RELINK_TXN_PREFIX}abc123.json"
    payload = build_relink_journal_payload(
        op_id="abc123",
        staging_dirs=[staging_dir],
        target_roots=[(game_root, game_root.resolve())],
        entry_backups=[
            {
                "target_path": str(target_file),
                "backup_path": str(backup_file),
                "original_evidence": orig_target_ev,
                "backup_evidence": backup_ev,
            }
        ],
        manifest_backups=[
            {
                "staging_dir": str(staging_dir),
                "staging_dir_resolved": str(staging_dir.resolve()),
                "manifest_path": str(manifest_path),
                "backup_path": str(missing_manifest_backup),
                "prior_existed": True,
                "original_evidence": orig_manifest_ev,
            }
        ],
    )
    atomic_write_json(txn_path, payload, indent=2)

    replay_interrupted_relink_journals([staging_dir], game_id=GAME)

    rebound = DeploymentManifest.load_strict(manifest_path)
    assert rebound is not None
    restored_st = os.lstat(target_file)
    assert target_file.read_bytes() == b"original-bytes"
    assert rebound.deployed_files[0].dest_ino == restored_st.st_ino


def test_bethesda_external_modification_check_propagates_read_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data_dir = tmp_path / "Data"
    data_dir.mkdir()
    plugins_txt = tmp_path / "plugins.txt"
    plugins_txt.write_text("*Sample.esp\n", encoding="utf-8")

    plugin = BaseGamePlugin(
        game_id=GAME,
        domain_name=GAME,
        display_name="Test Game",
        deployment_root=tmp_path,
    )
    plugin.deploy_order.enabled = True
    plugin.deploy_order.strategy = "plugins_txt"
    plugin.deploy_order.plugins_txt_path = str(plugins_txt)

    db = DatabaseManager(tmp_path / "bethesda.sqlite")
    try:
        svc = PluginsTxtSyncService(db)
        orig_read_bytes = Path.read_bytes

        def fail_plugins_read(self: Path):
            if self == plugins_txt:
                raise PermissionError(errno.EACCES, "Permission denied")
            return orig_read_bytes(self)

        monkeypatch.setattr(Path, "read_bytes", fail_plugins_read)
        with pytest.raises(PluginStateReadError):
            svc.check_external_modification(plugin)
    finally:
        db.close()
