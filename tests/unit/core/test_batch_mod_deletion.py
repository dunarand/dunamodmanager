"""Unit tests for batch mod deletion and scanner safety optimizations."""

import threading
from pathlib import Path
from unittest.mock import ANY, MagicMock, patch

from dunamodmanager.core.events import DependenciesUpdated, ModStatusChanged
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.services.batch_mod_service import BatchModService
from dunamodmanager.core.services.local_mod_scanner import LocalModScanner
from dunamodmanager.core.services.mod_service import ModService
from tests.unit.identity_support import seed_identity


def test_batch_delete_mods_empty() -> None:
    """Empty items list returns empty BatchResult immediately."""
    mod_svc = MagicMock()
    batch_svc = BatchModService(mod_svc)
    res = batch_svc.delete_mods_batch("test_game", [])
    assert res.successful == []
    assert res.failed == []


def test_batch_delete_mods_success_and_coalescing() -> None:
    """Batch deletion suppresses events/cleanup per item, then fires coalesced events."""
    mod_svc = MagicMock()
    mod_svc._db = MagicMock()
    batch_svc = BatchModService(mod_svc)

    items = [
        {"mod_uid": "8d5699c8-8534-5c29-9f9f-17eb2662aae8", "title": "Alpha Mod"},
        ("9843189b-edb8-51dc-be40-602089fb1754", "Beta Mod"),
        MagicMock(mod_uid="71a5c5c7-bd45-5775-ad0c-3240ab3a5204", title="Gamma Mod"),
    ]

    events_published = []

    def mock_publish(evt):
        events_published.append(evt)

    with (
        patch(
            "dunamodmanager.core.services.batch_mod_service.get_game_domain",
            return_value="test_domain",
        ),
        patch(
            "dunamodmanager.core.services.batch_mod_service.event_bus.publish",
            side_effect=mock_publish,
        ),
        patch(
            "dunamodmanager.core.services.batch_mod_service.start_deferred_cleanup_pipeline_async"
        ) as mock_cleanup,
    ):
        res = batch_svc.delete_mods_batch("test_game", items)

        assert len(res.successful) == 3
        assert len(res.failed) == 0

        # Each mod was deleted with emit_events=False and trigger_cleanup=False
        assert mod_svc.delete_local_mod.call_count == 3
        mod_svc.delete_local_mod.assert_any_call(
            "test_game",
            "8d5699c8-8534-5c29-9f9f-17eb2662aae8",
            title="Alpha Mod",
            emit_events=False,
            trigger_cleanup=False,
            conflict_service=ANY,
            staging_index=ANY,
        )
        mod_svc.delete_local_mod.assert_any_call(
            "test_game",
            "9843189b-edb8-51dc-be40-602089fb1754",
            title="Beta Mod",
            emit_events=False,
            trigger_cleanup=False,
            conflict_service=ANY,
            staging_index=ANY,
        )
        mod_svc.delete_local_mod.assert_any_call(
            "test_game",
            "71a5c5c7-bd45-5775-ad0c-3240ab3a5204",
            title="Gamma Mod",
            emit_events=False,
            trigger_cleanup=False,
            conflict_service=ANY,
            staging_index=ANY,
        )

        # Deferred cleanup triggered exactly once with 2.0s delay
        mock_cleanup.assert_called_once_with(mod_svc._db, delay_seconds=2.0, full_sweep=False)

        # Coalesced event publishing: exactly one DependenciesUpdated event,
        # plus ModStatusChanged per item
        dep_events = [e for e in events_published if isinstance(e, DependenciesUpdated)]
        assert len(dep_events) == 1
        assert dep_events[0].game_id == "test_domain"

        status_events = [e for e in events_published if isinstance(e, ModStatusChanged)]
        assert len(status_events) == 3
        assert {e.mod_uid for e in status_events} == {
            "8d5699c8-8534-5c29-9f9f-17eb2662aae8",
            "9843189b-edb8-51dc-be40-602089fb1754",
            "71a5c5c7-bd45-5775-ad0c-3240ab3a5204",
        }
        for se in status_events:
            assert se.new_status == ModStatus.DELETED


def test_batch_delete_mods_cancellation() -> None:
    """Batch deletion respects cancel_token."""
    mod_svc = MagicMock()
    mod_svc._db = MagicMock()
    batch_svc = BatchModService(mod_svc)

    items = [
        {"mod_uid": "8445745e-c524-5369-82cf-45014f45c4f3", "title": "Mod 1"},
        {"mod_uid": "a8b1c891-2159-55c2-919c-25228e41aa91", "title": "Mod 2"},
    ]

    cancel_token = threading.Event()
    cancel_token.set()  # Cancelled before start

    res = batch_svc.delete_mods_batch("test_game", items, cancel_token=cancel_token)
    assert len(res.successful) == 0
    assert mod_svc.delete_local_mod.call_count == 0


def test_batch_delete_mods_partial_failure() -> None:
    """Batch deletion records failures without halting other items."""
    mod_svc = MagicMock()
    mod_svc._db = MagicMock()

    def mock_delete(
        game,
        mod_uid,
        title=None,
        emit_events=True,
        trigger_cleanup=True,
        *,
        conflict_service=None,
        staging_index=None,
    ):
        if mod_uid == "d34a0d78-3761-59d0-9973-9bfe5f7ed631":
            raise OSError("Permission denied")

    mod_svc.delete_local_mod.side_effect = mock_delete
    batch_svc = BatchModService(mod_svc)

    items = [
        {"mod_uid": "19db6812-f651-51c9-9804-f3d64b520c2b", "title": "OK Mod"},
        {"mod_uid": "d34a0d78-3761-59d0-9973-9bfe5f7ed631", "title": "Fail Mod"},
    ]

    with (
        patch(
            "dunamodmanager.core.services.batch_mod_service.get_game_domain",
            return_value="test_domain",
        ),
        patch("dunamodmanager.core.services.batch_mod_service.event_bus.publish"),
        patch(
            "dunamodmanager.core.services.batch_mod_service.start_deferred_cleanup_pipeline_async"
        ),
    ):
        res = batch_svc.delete_mods_batch("test_game", items)
        assert len(res.successful) == 1
        assert len(res.failed) == 1
        assert res.failed[0][0] == items[1]
        assert isinstance(res.failed[0][1], OSError)


def test_local_mod_scanner_scoped_target_ids_avoids_download_dir_scan(tmp_path: Path) -> None:
    """Scoped target_ids must NOT iterate all files in download_dir when mod has no files."""
    db = MagicMock()
    conn_mock = MagicMock()
    conn_mock.execute.return_value.fetchall.return_value = []
    db.get_connection.return_value.__enter__.return_value = conn_mock
    scanner = LocalModScanner(db=db)

    download_dir = tmp_path / "downloads"
    download_dir.mkdir()

    # Create several unrelated files in downloads
    (download_dir / "unrelated_1.zip").write_text("dummy")
    (download_dir / "unrelated_2.zip").write_text("dummy")

    mock_config = MagicMock()
    mock_config.get_game_download_dir.return_value = download_dir
    mock_config.get_game_staging_dir.return_value = tmp_path / "staging"

    real_iterdir = Path.iterdir
    download_dir_iterated = False

    def monitored_iterdir(self):
        nonlocal download_dir_iterated
        if str(self) == str(download_dir):
            download_dir_iterated = True
        return real_iterdir(self)

    with (
        patch("dunamodmanager.core.services.local_mod_scanner.config", mock_config),
        patch(
            "dunamodmanager.core.services.local_mod_scanner.get_game_domain",
            return_value="test_domain",
        ),
        patch("pathlib.Path.iterdir", new=monitored_iterdir),
    ):
        result = scanner.scan_local_mods("test_game", target_ids={"mod_to_check"})
        # target_ids was provided with empty local_status_map and archive_mod_id_map
        # It must NOT call iterdir() on download_dir
        assert not download_dir_iterated
        assert result == []


def test_mod_service_delete_local_mod_suppress_flags() -> None:
    """ModService.delete_local_mod obeys emit_events=False and trigger_cleanup=False."""
    db = MagicMock()
    mod_svc = ModService(db=db)
    mod_svc.set_local_mods_provider(lambda game, **kw: [])

    mod_svc.db.identities.get.return_value.game_domain = "test_domain"
    plugin_mock = MagicMock()
    plugin_mock.deployment_root = None

    with (
        patch(
            "dunamodmanager.core.services.mod_service.get_game_domain", return_value="test_domain"
        ),
        patch(
            "dunamodmanager.core.services.mod_service.plugin_registry.get_plugin",
            return_value=plugin_mock,
        ),
        patch("dunamodmanager.core.services.mod_service.event_bus.publish") as mock_publish,
        patch(
            "dunamodmanager.core.services.mod_service.start_deferred_cleanup_pipeline_async"
        ) as mock_cleanup,
    ):
        mod_svc.delete_local_mod(
            "test_game",
            "6dcf3a00-ca67-5330-b45d-a0288305979e",
            title=None,
            emit_events=False,
            trigger_cleanup=False,
        )

        mock_cleanup.assert_not_called()
        mock_publish.assert_not_called()
        db.delete_mod.assert_called_once_with("test_domain", "6dcf3a00-ca67-5330-b45d-a0288305979e")
        db.enqueue_cleanup.assert_called_once()


def test_database_delete_mods_batch(isolated_db) -> None:
    """delete_mods_batch atomically purges all records for multiple mods."""
    db_mgr = isolated_db

    game_id = "test_game"
    mod_uids = [
        "f2502541-398b-5845-a12e-388ea32f65d4",
        "98ee9b6c-26bb-5771-95d8-1f9b6df9feef",
        "ed0c326a-f449-5ef0-a087-b0b32e4d58ec",
    ]

    for mid in mod_uids:
        seed_identity(db_mgr, mid, game_id)
        db_mgr.save_mod_metadata(game_id, mid, {"name": f"Mod {mid}", "version": "1.0"})
        seed_identity(db_mgr, mid, game_id)
        db_mgr.save_local_file(game_id, mid, f"mod_{mid}.zip", status=ModStatus.STAGED)

    # Verify metadata exists before batch deletion
    assert db_mgr.get_mod_metadata(game_id, "f2502541-398b-5845-a12e-388ea32f65d4") is not None
    assert db_mgr.get_mod_metadata(game_id, "98ee9b6c-26bb-5771-95d8-1f9b6df9feef") is not None
    assert db_mgr.get_mod_metadata(game_id, "ed0c326a-f449-5ef0-a087-b0b32e4d58ec") is not None

    # Delete mods in batch
    db_mgr.delete_mods_batch(
        game_id, ["f2502541-398b-5845-a12e-388ea32f65d4", "98ee9b6c-26bb-5771-95d8-1f9b6df9feef"]
    )

    assert db_mgr.get_mod_metadata(game_id, "f2502541-398b-5845-a12e-388ea32f65d4") is None
    assert db_mgr.get_mod_metadata(game_id, "98ee9b6c-26bb-5771-95d8-1f9b6df9feef") is None
    assert db_mgr.get_mod_metadata(game_id, "ed0c326a-f449-5ef0-a087-b0b32e4d58ec") is not None

    # Deleting empty list is safe no-op
    db_mgr.delete_mods_batch(game_id, [])
    assert db_mgr.get_mod_metadata(game_id, "ed0c326a-f449-5ef0-a087-b0b32e4d58ec") is not None


def test_database_delete_local_files_batch(isolated_db) -> None:
    """delete_local_files_batch atomically purges records for multiple filenames."""
    db_mgr = isolated_db

    game_id = "test_game"
    files = ["file_a.zip", "file_b.zip", "file_c.zip"]

    for f in files:
        seed_identity(db_mgr, "7611bb1f-8a6a-56b7-aea3-9195dcd2ba40", game_id)
        db_mgr.save_local_file(
            game_id, "7611bb1f-8a6a-56b7-aea3-9195dcd2ba40", f, status=ModStatus.DOWNLOADED
        )

    for f in files:
        assert db_mgr.get_local_file_status(game_id, f) == ModStatus.DOWNLOADED

    # Batch delete a subset
    db_mgr.delete_local_files_batch(game_id, ["file_a.zip", "file_b.zip"])

    # Default fallback when absent is DOWNLOADED
    assert db_mgr.get_local_file_status(game_id, "file_a.zip") == ModStatus.DOWNLOADED
    # Check directly via installed summaries to ensure rows are truly deleted
    summaries = db_mgr.get_installed_mod_summaries(game_id)
    assert len(summaries) == 1
    assert summaries[0]["mod_uid"] == "7611bb1f-8a6a-56b7-aea3-9195dcd2ba40"

    with db_mgr.get_connection() as conn:
        cur = conn.execute("SELECT file_name FROM local_files WHERE game_id = ?", (game_id,))
        remaining = [row["file_name"] for row in cur.fetchall()]
        assert remaining == ["file_c.zip"]

    # Deleting empty list is safe no-op
    db_mgr.delete_local_files_batch(game_id, [])
