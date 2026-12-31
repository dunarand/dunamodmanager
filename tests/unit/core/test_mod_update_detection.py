"""Unit tests for mod update detection, affinity matching, and metadata synchronization."""

from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock, patch

from dunamodmanager.core.services.local_mod_scanner import LocalModScanner
from dunamodmanager.core.services.mod_metadata_sync import (
    _filter_candidates_for_update,
)
from dunamodmanager.core.services.nxm_service import NxmService
from tests.unit.identity_support import seed_identity


def test_mod_update_detection_with_superseded_main_file_and_suffix(
    isolated_db, tmp_path: Path
) -> None:
    """Superseded file whose newer replacement in MAIN has a suffix is detected."""
    db_file = isolated_db.db_path
    db = isolated_db
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()

    game_domain = "test_game"
    mod_uid = "c6e2ba27-4b7e-5c44-880d-317c4091dd38"
    archive_name = "Notification Component-26377-2-0-1772366496.rar"
    (dl_dir / archive_name).touch()

    seed_identity(db, mod_uid, game_domain, raw="26377")
    db.save_mod_metadata(
        game_domain,
        mod_uid,
        {
            "name": "Notification Component (Extended Notification Messages)",
            "version": "3.0",
            "author": "Author",
            "updated_timestamp": 1789158801,
        },
    )

    files_data = [
        {
            "file_id": "137992",
            "name": "Notification Component",
            "version": "2.0",
            "category_name": "OLD_VERSION",
            "category_id": 4,
            "uploaded_timestamp": 1772366496,
        },
        {
            "file_id": "160341",
            "name": "Notification Component (Audio Variant)",
            "version": "3.0",
            "category_name": "MAIN",
            "category_id": 1,
            "uploaded_timestamp": 1789158801,
        },
    ]
    seed_identity(db, mod_uid, game_domain)
    db.save_mod_files(game_domain, mod_uid, files_data, [])
    seed_identity(db, mod_uid, game_domain, raw="26377")
    db.save_local_file(game_domain, mod_uid, archive_name, "Downloaded")

    mock_cfg = MagicMock()
    mock_cfg.db_path = db_file
    mock_cfg.get_game_download_dir.return_value = dl_dir

    with patch("dunamodmanager.core.services.local_mod_scanner.config", mock_cfg):
        scanner = LocalModScanner(db)
        mods = scanner.scan_local_mods(game_domain, mod_uids=[mod_uid])

    assert len(mods) == 1
    mod = mods[0]
    assert mod["is_outdated"] is True
    assert mod["local_version"] == "2.0"
    assert mod["version"] == "3.0"
    assert mod["update_file_id"] == "160341"


def test_mod_update_detection_concurrent_main_variants_no_cross_flag(
    isolated_db, tmp_path: Path
) -> None:
    """Concurrent main variants (e.g. 2K vs 4K) do not falsely cross-flag each other."""
    db_file = isolated_db.db_path
    db = isolated_db
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()

    game_domain = "test_game"
    mod_uid = "c6e2ba27-4b7e-5c44-880d-317c4091dd38"
    archive_name = "Notification Component-26377-2-0-1772366496.rar"
    (dl_dir / archive_name).touch()

    seed_identity(db, mod_uid, game_domain, raw="26377")
    db.save_mod_metadata(
        game_domain,
        mod_uid,
        {
            "name": "Notification Component",
            "version": "3.0",
            "author": "Author",
            "updated_timestamp": 1789158801,
        },
    )

    files_data = [
        {
            "file_id": "137992",
            "name": "Notification Component",
            "version": "2.0",
            "category_name": "MAIN",
            "category_id": 1,
            "uploaded_timestamp": 1772366496,
        },
        {
            "file_id": "160341",
            "name": "Notification Component (Audio Variant)",
            "version": "3.0",
            "category_name": "MAIN",
            "category_id": 1,
            "uploaded_timestamp": 1789158801,
        },
    ]
    seed_identity(db, mod_uid, game_domain)
    db.save_mod_files(game_domain, mod_uid, files_data, [])
    seed_identity(db, mod_uid, game_domain, raw="26377")
    db.save_local_file(game_domain, mod_uid, archive_name, "Downloaded")

    mock_cfg = MagicMock()
    mock_cfg.db_path = db_file
    mock_cfg.get_game_download_dir.return_value = dl_dir

    with patch("dunamodmanager.core.services.local_mod_scanner.config", mock_cfg):
        scanner = LocalModScanner(db)
        mods = scanner.scan_local_mods(game_domain, mod_uids=[mod_uid])

    assert len(mods) == 1
    mod = mods[0]
    # Sibling main variant with different title must NOT falsely cross-flag
    assert mod["is_outdated"] is False
    assert mod["local_version"] == "2.0"


def test_mod_update_detection_distinct_main_files_no_cross_flag(
    isolated_db, tmp_path: Path
) -> None:
    """Distinct main components (e.g. base car vs spoiler pack) do not cross-flag each other."""
    db_file = isolated_db.db_path
    db = isolated_db
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()

    game_domain = "test_game"
    mod_uid = "fb3c777f-8d42-584a-b1fc-84ce6e22a031"
    archive_name = "component_pack-8827-1-0-1700000000.zip"
    (dl_dir / archive_name).touch()

    seed_identity(db, mod_uid, game_domain, raw="8827")
    db.save_mod_metadata(
        game_domain,
        mod_uid,
        {"name": "Test Vehicle Bodykit", "version": "1.4", "author": "TestAuthor"},
    )
    files_data = [
        {
            "file_id": "46990",
            "name": "Test Vehicle Main Bodykit",
            "version": "1.3.0",
            "category_name": "OLD_VERSION",
            "category_id": 4,
            "uploaded_timestamp": 1700000000,
        },
        {
            "file_id": "46991",
            "name": "Test Vehicle Optional Bodykit",
            "version": "1.0",
            "category_name": "MAIN",
            "category_id": 1,
            "uploaded_timestamp": 1700000000,
        },
        {
            "file_id": "141542",
            "name": "Test Vehicle Main Bodykit",
            "version": "1.4",
            "category_name": "MAIN",
            "category_id": 1,
            "uploaded_timestamp": 1700005000,
        },
    ]
    seed_identity(db, mod_uid, game_domain)
    db.save_mod_files(game_domain, mod_uid, files_data, [])
    seed_identity(db, mod_uid, game_domain, raw="8827")
    db.save_local_file(game_domain, mod_uid, archive_name, "Downloaded")

    mock_cfg = MagicMock()
    mock_cfg.db_path = db_file
    mock_cfg.get_game_download_dir.return_value = dl_dir

    with patch("dunamodmanager.core.services.local_mod_scanner.config", mock_cfg):
        scanner = LocalModScanner(db)
        mods = scanner.scan_local_mods(game_domain, mod_uids=[mod_uid])

    assert len(mods) == 1
    assert mods[0]["is_outdated"] is False
    assert mods[0]["local_version"] == "1.0"


def test_mod_scan_update_date_uses_latest_file_timestamp(isolated_db, tmp_path: Path) -> None:
    """When mod files have a newer timestamp than metadata, update_date uses the latest."""
    db_file = isolated_db.db_path
    db = isolated_db
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()

    game_domain = "test_game"
    mod_uid = "7f79b52b-b669-576e-aef0-f1ff06d26779"
    archive_name = "test_component-10325-1-1-1710981667.zip"
    (dl_dir / archive_name).touch()

    # Metadata has older timestamp (2024-03-21)
    seed_identity(db, mod_uid, game_domain, raw="10325")
    db.save_mod_metadata(
        game_domain,
        mod_uid,
        {
            "name": "Apartment Cats - Dogtown",
            "version": "1.1.0",
            "author": "Deceptious",
            "category_id": 7,
            "updated_timestamp": 1710981667,
        },
    )

    # A newer file is uploaded (2026-09-10)
    files_data = [
        {
            "file_id": "72409",
            "name": "Apartment Cats - Dogtown",
            "version": "1.1.0",
            "category_name": "OLD_VERSION",
            "category_id": 4,
            "uploaded_timestamp": 1710981667,
        },
        {
            "file_id": "160201",
            "name": "Apartment Cats - Dogtown",
            "version": "2.0.0",
            "category_name": "MAIN",
            "category_id": 1,
            "uploaded_timestamp": 1789067849,
        },
    ]
    seed_identity(db, mod_uid, game_domain)
    db.save_mod_files(game_domain, mod_uid, files_data, [])
    seed_identity(db, mod_uid, game_domain, raw="10325")
    db.save_local_file(game_domain, mod_uid, archive_name, "Downloaded")

    mock_cfg = MagicMock()
    mock_cfg.db_path = db_file
    mock_cfg.get_game_download_dir.return_value = dl_dir

    with patch("dunamodmanager.core.services.local_mod_scanner.config", mock_cfg):
        scanner = LocalModScanner(db)
        mods = scanner.scan_local_mods(game_domain, mod_uids=[mod_uid])

    assert len(mods) == 1
    assert "2026-09-10" in mods[0]["update_date"]


def test_filter_candidates_for_update_flags_incomplete_stubs(isolated_db) -> None:
    """Filter candidates flags stub metadata (missing category/version) for update."""
    db = isolated_db
    game_domain = "test_game"
    mod_uid = "d2582386-b4ba-5420-bbb8-3a9af0a7046a"

    seed_identity(db, mod_uid, game_domain, raw="28589")
    with db.conn_mgr.get_connection() as conn:
        conn.execute(
            "INSERT INTO mod_metadata (game_id, mod_uid, name) VALUES (?, ?, ?)",
            (game_domain, mod_uid, f"Mod {mod_uid}"),
        )

    to_fetch = _filter_candidates_for_update(
        game_domain=game_domain,
        target_mod_uids={mod_uid},
        mod_uids=None,
        force_fetch=False,
        db=db,
        files_by_mod_uid={},
    )

    assert len(to_fetch) == 1
    assert to_fetch[0][0] == mod_uid
    assert to_fetch[0][1] is True


def test_save_mod_files_updates_metadata_timestamp(isolated_db) -> None:
    """save_mod_files updates updated_timestamp in mod_metadata to the latest file timestamp."""
    db = isolated_db
    game_domain = "test_game"
    mod_uid = "7f79b52b-b669-576e-aef0-f1ff06d26779"

    seed_identity(db, mod_uid, game_domain, raw="10325")
    db.save_mod_metadata(
        game_domain,
        mod_uid,
        {
            "name": "Apartment Cats - Dogtown",
            "version": "1.0.0",
            "author": "Deceptious",
            "category_id": 7,
            "updated_timestamp": 1700000000,
        },
    )

    files_data = [
        {
            "file_id": "1",
            "name": "Cat Mod",
            "version": "2.0.0",
            "category_name": "MAIN",
            "category_id": 1,
            "uploaded_timestamp": 1789067849,
        }
    ]
    seed_identity(db, mod_uid, game_domain)
    db.save_mod_files(game_domain, mod_uid, files_data, [])

    meta = db.get_mod_metadata(game_domain, mod_uid)
    assert meta is not None
    assert meta["updated_timestamp"] == 1789067849


def test_nxm_service_refetches_when_metadata_is_stub(isolated_db, tmp_path: Path) -> None:
    """NxmService handles existing stub metadata rows and fetches upstream details."""
    db = isolated_db
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()

    game_domain = "test_game"
    mod_uid = "d2582386-b4ba-5420-bbb8-3a9af0a7046a"
    file_id = "160193"
    seed_identity(db, mod_uid, game_domain, raw="28589")
    db.save_mod_metadata(game_domain, mod_uid, {"name": "Stub"})

    mock_client = MagicMock()
    mock_client.get_mod_files.return_value = {
        "files": [
            {
                "file_id": 160193,
                "name": "Vehicle Framework",
                "file_name": "vehicle_framework.zip",
                "version": "2.9",
                "category_id": 1,
                "category_name": "MAIN",
                "uploaded_timestamp": 1789063594,
                "size_kb": 1,
            }
        ],
        "file_updates": [],
    }
    mock_client.get_mod.return_value = {
        "name": "Vehicle Simulation Framework",
        "version": "2.9",
        "author": "Author",
        "category_id": 7,
        "updated_timestamp": 1789063594,
        "description": "Description",
        "picture_url": None,
        "contains_adult_content": False,
    }
    mock_client.get_download_link.return_value = [{"URI": "https://example.com/download.zip"}]

    mock_cfg = MagicMock()
    mock_cfg.get_game_download_dir.return_value = dl_dir

    downloader = MagicMock()

    with patch("dunamodmanager.core.services.nxm_service.config", mock_cfg):
        with closing(NxmService(db, api=mock_client, downloader=downloader)) as service:
            service.handle_nxm_url(
                f"nxm://{game_domain}/mods/28589/files/{file_id}?key=abc&expires=123&user_id=1"
            )

    mock_client.get_mod.assert_called_once_with(game_domain, "28589")
    meta = db.get_mod_metadata(game_domain, mod_uid)
    assert meta is not None
    assert meta["name"] == "Vehicle Simulation Framework"
    assert meta["version"] == "2.9"


def test_update_chain_accepts_game_display_name(
    isolated_db, test_plugin, register_test_mod, tmp_path, monkeypatch
):
    """Display-name requests retain the same game-scoped UUID file chain."""
    from dunamodmanager.core.config import config
    from dunamodmanager.core.services.update_service import UpdateService

    domain = test_plugin.domain_name
    uid = register_test_mod(isolated_db, "101", game=domain)
    archive = tmp_path / "component-101-1-0-1700000000.zip"
    archive.touch()
    monkeypatch.setattr(config, "get_game_download_dir", lambda *_args, **_kwargs: tmp_path)
    isolated_db.save_mod_metadata(domain, uid, {"name": "Test component", "version": "2.0"})
    isolated_db.save_mod_files(
        domain,
        uid,
        [
            {
                "file_id": "1",
                "name": "Test component",
                "version": "1.0",
                "category_id": 4,
                "category_name": "OLD_VERSION",
                "uploaded_timestamp": 1700000000,
            },
            {
                "file_id": "2",
                "name": "Test component",
                "version": "2.0",
                "category_id": 1,
                "category_name": "MAIN",
                "uploaded_timestamp": 1700001000,
            },
        ],
        [{"old_file_id": "1", "new_file_id": "2"}],
    )
    isolated_db.save_local_file(domain, uid, archive.name, "Downloaded")
    isolated_db.save_downloaded_archive(domain, uid, "1", archive.name, 0, "")

    scanner = LocalModScanner(isolated_db)
    [mod] = scanner.scan_local_mods(test_plugin.display_name, mod_uids=[uid])
    assert mod["mod_uid"] == uid
    assert mod["is_outdated"] is True
    assert mod["update_file_id"] == "2"

    UpdateService(isolated_db, MagicMock()).set_update_ignored(test_plugin.display_name, uid, "2.0")
    [mod] = scanner.scan_local_mods(test_plugin.display_name, mod_uids=[uid])
    assert mod["is_outdated"] is False
    assert mod["update_file_id"] == ""
