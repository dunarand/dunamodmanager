"""Unit tests for ModManager (core/manager.py)."""

from pathlib import Path
from unittest.mock import MagicMock, patch

from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models import ModSourceType, ProviderModReference
from tests.integration.identity_helpers import arrange_mod_identity as _arrange_identity

# ── get_known_games ──────────────────────────────────────────────────────────


def test_get_local_mods_returns_empty_when_no_dir(tmp_path: Path, request) -> None:
    """get_local_mods returns [] when the download directory doesn't exist."""
    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = tmp_path / "no_such_dir"

    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        result = manager.get_local_mods("Test Game")

    assert result == []


def test_get_local_mods_skips_files_without_metadata(
    tmp_path: Path,
    request,
) -> None:
    """
    Files that cannot be matched to any DB metadata are silently skipped.
    The result is still an empty list rather than raising.
    """
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()
    # Create a file whose name parses as a Nexus archive but has no DB entry
    (dl_dir / "some_mod-12345-1-0-0-1234567890.zip").touch()

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir

    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        result = manager.get_local_mods("Test Game")

    assert result == []


def test_get_local_mods_returns_mod_when_metadata_present(
    tmp_path: Path,
    request,
) -> None:
    """
    When a parseable archive is present AND metadata is in the DB, the mod
    appears in the returned list with the correct fields.
    """
    parent_1 = _fixture_uid("9999")
    provider_mod_id = "9999"
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()

    game_domain = "test_game"
    mod_uid = parent_1
    ts = 1700000000
    fname = f"cool_mod-{provider_mod_id}-1-0-0-{ts}.zip"
    (dl_dir / fname).touch()

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir

    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "9999")

        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {
                "name": "Cool Mod",
                "version": "1.0.0",
                "author": "SomeAuthor",
                "description": "",
                "picture_url": "",
                "category_id": None,
                "updated_timestamp": None,
            },
        )
        manager.db.save_local_file(game_domain, mod_uid, fname, "Downloaded")

        result = manager.get_local_mods("Test Game")

    assert len(result) == 1
    mod = result[0]
    assert mod["mod_uid"] == mod_uid
    assert mod["author"] == "SomeAuthor"
    assert len(mod["files"]) == 1
    assert mod["files"][0]["file_name"] == fname
    assert mod["files"][0]["status"] == "Downloaded"


def test_get_local_mods_detects_chained_update(tmp_path: Path, request) -> None:
    """Chained update (100 -> 101) with different file title is detected."""
    parent_1 = _fixture_uid("100")
    provider_mod_id = "100"
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()

    game_domain = "test_game"
    mod_uid = parent_1
    fname = f"cool_mod-{provider_mod_id}-1-0-0-1700000000.zip"
    (dl_dir / fname).touch()

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir

    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "100")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": "Cool Mod", "version": "2.0.0", "author": "Author"},
        )
        files_data = [
            {
                "file_id": "100",
                "name": "Cool Mod 1.0",
                "version": "1.0.0",
                "category_name": "OLD_VERSION",
                "uploaded_timestamp": 1700000000,
            },
            {
                "file_id": "101",
                "name": "Cool Mod 2.0",
                "version": "2.0.0",
                "category_name": "MAIN",
                "uploaded_timestamp": 1700002000,
            },
        ]
        updates_data = [
            {
                "old_file_id": "100",
                "new_file_id": "101",
                "uploaded_timestamp": 1700002000,
            }
        ]
        manager.db.save_mod_files(game_domain, mod_uid, files_data, updates_data)
        manager.db.save_local_file(game_domain, mod_uid, fname, "Downloaded")

        result = manager.get_local_mods("Test Game")

    assert len(result) == 1
    mod = result[0]
    assert mod["is_outdated"] is True
    assert mod["update_file_id"] == "101"
    assert mod["files"][0]["version"] == "2.0.0"
    assert mod["files"][0]["local_version"] == "1.0.0"
    assert mod["files"][0]["is_outdated"] is True


def test_get_local_mods_detects_exact_name_update(tmp_path: Path, request) -> None:
    """Update with identical file name and newer timestamp is detected."""
    parent_1 = _fixture_uid("200")
    provider_mod_id = "200"
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()

    game_domain = "test_game"
    mod_uid = parent_1
    fname = f"main_mod-{provider_mod_id}-1-0-1700000000.zip"
    (dl_dir / fname).touch()

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir

    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "200")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": "Main Mod", "version": "1.1", "author": "Author"},
        )
        files_data = [
            {
                "file_id": "201",
                "name": "Main Mod",
                "version": "1.0",
                "category_name": "MAIN",
                "uploaded_timestamp": 1700000000,
            },
            {
                "file_id": "202",
                "name": "Main Mod",
                "version": "1.1",
                "category_name": "MAIN",
                "uploaded_timestamp": 1700002000,
            },
        ]
        manager.db.save_mod_files(game_domain, mod_uid, files_data, [])
        manager.db.save_local_file(game_domain, mod_uid, fname, "Downloaded")

        result = manager.get_local_mods("Test Game")

    assert len(result) == 1
    mod = result[0]
    assert mod["is_outdated"] is True
    assert mod["update_file_id"] == "202"
    assert mod["files"][0]["version"] == "1.1"


def test_get_local_mods_no_false_positive_for_sibling_files(
    tmp_path: Path,
    request,
) -> None:
    """Updating file A in a mod does not flag sibling file B as outdated."""
    parent_1 = _fixture_uid("300")
    provider_mod_id = "300"
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()

    game_domain = "test_game"
    mod_uid = parent_1
    # User has downloaded 2K textures (file 302)
    fname = f"textures_2k-{provider_mod_id}-1-0-1700000000.zip"
    (dl_dir / fname).touch()

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir

    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "300")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": "Texture Pack", "version": "2.0", "author": "Author"},
        )
        files_data = [
            {
                "file_id": "301",
                "name": "4K Textures",
                "version": "1.0",
                "category_name": "OLD_VERSION",
                "uploaded_timestamp": 1700000000,
            },
            {
                "file_id": "302",
                "name": "2K Textures",
                "version": "1.0",
                "category_name": "OPTIONAL",
                "uploaded_timestamp": 1700000000,
            },
            {
                "file_id": "303",
                "name": "4K Textures v2",
                "version": "2.0",
                "category_name": "MAIN",
                "uploaded_timestamp": 1700002000,
            },
        ]
        # Only 4K Textures was updated
        updates_data = [
            {
                "old_file_id": "301",
                "new_file_id": "303",
                "uploaded_timestamp": 1700002000,
            }
        ]
        manager.db.save_mod_files(game_domain, mod_uid, files_data, updates_data)
        manager.db.save_local_file(game_domain, mod_uid, fname, "Downloaded")

        result = manager.get_local_mods("Test Game")

    assert len(result) == 1
    mod = result[0]
    # 2K textures should NOT be outdated
    assert mod["is_outdated"] is False
    assert mod["files"][0]["is_outdated"] is False


def test_manager_scan_game(tmp_path: Path, request) -> None:
    """ModManager.scan_game indexes directories and populates cache."""
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    (game_dir / "bin").mkdir()
    (game_dir / "r6").mkdir()
    (game_dir / "archive").mkdir()
    (game_dir / "somefile.txt").touch()

    manager = ModManager()
    request.addfinalizer(manager.close)
    count = manager.scan_game("test_game", game_dir)
    assert count == 3
    assert "test_game" in manager._vanilla_dirs_cache
    assert manager._vanilla_dirs_cache["test_game"] == {"bin", "r6", "archive"}


def test_manager_download_mod(request) -> None:
    """ModManager.download_mod queues download with URL or resolves via API."""
    import inspect

    from dunamodmanager.core.downloader import DownloadManager

    manager = ModManager()
    request.addfinalizer(manager.close)
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    with patch("dunamodmanager.core.downloader.downloader.queue_download") as mock_queue:
        manager.download_mod("test_game", parent_1, "456", url="https://example.com/mod.zip")
        mock_queue.assert_called_once()
        bound = inspect.signature(DownloadManager.queue_download).bind(
            None, *mock_queue.call_args.args, **mock_queue.call_args.kwargs
        )
        bound.apply_defaults()
        assert bound.arguments["game_domain"] == "test_game"
        assert bound.arguments["mod_uid"] == parent_1
        assert bound.arguments["file_id"] == "456"
        assert bound.arguments["url"] == "https://example.com/mod.zip"
        assert bound.arguments["expected_filename"] is None
        assert bound.arguments["reference"] == ProviderModReference(
            "test_game", ModSourceType.NEXUS, "100"
        )
        assert bound.arguments["database"] is manager.db
        assert bound.arguments["download_dir"] == manager.config.get_game_download_dir("test_game")
        assert callable(bound.arguments["on_complete"])
        assert callable(bound.arguments["on_progress"])
        assert callable(bound.arguments["on_error"])


def test_get_local_mods_no_false_positive_for_multiple_main_files(
    tmp_path: Path,
    request,
) -> None:
    """Mods with multiple MAIN files at different versions (e.g. Audi R8)
    do not cross-flag updates.
    """
    parent_1 = _fixture_uid("8827")
    provider_mod_id = "8827"
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()

    game_domain = "test_game"
    mod_uid = parent_1
    # User has downloaded the body kit (file 46991, v1.0)
    bodykit_fname = f"audi_r8_bodykit-{provider_mod_id}-1-0-1700000000.zip"
    (dl_dir / bodykit_fname).touch()

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir

    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "8827")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": "Audi R8 Liberty Walk", "version": "1.0", "author": "KRNLNIK"},
        )
        files_data = [
            {
                "file_id": "46990",
                "name": "KRNLNIK Audi R8 LBW",
                "version": "1.3.0",
                "category_name": "OLD_VERSION",
                "category_id": 4,
                "uploaded_timestamp": 1700000000,
            },
            {
                "file_id": "46991",
                "name": "KRNLNIK Audi R8 LBW SPOILERS STICKERS AND AERODISC",
                "version": "1.0",
                "category_name": "MAIN",
                "category_id": 1,
                "uploaded_timestamp": 1700000000,
            },
            {
                "file_id": "141542",
                "name": "KRNLNIK Audi R8 LBW",
                "version": "1.4",
                "category_name": "MAIN",
                "category_id": 1,
                "uploaded_timestamp": 1700005000,
            },
        ]
        manager.db.save_mod_files(game_domain, mod_uid, files_data, [])
        manager.db.save_local_file(game_domain, mod_uid, bodykit_fname, "Downloaded")

        result = manager.get_local_mods("Test Game")

    assert len(result) == 1
    mod = result[0]
    # Body kit (v1.0) should NOT be flagged as outdated by the car (v1.4)
    assert mod["is_outdated"] is False
    assert mod["version"] == "1.0"
    assert mod["local_version"] == "1.0"


def test_get_local_mods_modern_manual_download_update(tmp_path: Path, request) -> None:
    """Modern format manual download with 45s diff matches and updates."""
    parent_1 = _fixture_uid("400")
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()

    game_domain = "test_game"
    mod_uid = parent_1
    # Modern filename: timestamp 2024-03-15T12-30Z -> 1710505800
    fname = "Core Framework 400 1.32.0 2024-03-15T12-30Z a1b2c3d4.zip"
    (dl_dir / fname).touch()

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir

    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "400")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": "CET", "version": "1.33.0", "author": "Author"},
        )
        # Uploaded timestamp is 1710505845 (+45 seconds after :00)
        files_data = [
            {
                "file_id": "401",
                "name": "Core Framework",
                "version": "1.32.0",
                "category_name": "OLD_VERSION",
                "uploaded_timestamp": 1710505845,
            },
            {
                "file_id": "402",
                "name": "Core Framework",
                "version": "1.33.0",
                "category_name": "MAIN",
                "uploaded_timestamp": 1710600000,
            },
        ]
        updates_data = [
            {
                "old_file_id": "401",
                "new_file_id": "402",
                "uploaded_timestamp": 1710600000,
            }
        ]
        manager.db.save_mod_files(game_domain, mod_uid, files_data, updates_data)
        manager.db.save_local_file(game_domain, mod_uid, fname, "Downloaded")

        result = manager.get_local_mods("Test Game")

    assert len(result) == 1
    mod = result[0]
    assert mod["is_outdated"] is True
    assert mod["update_file_id"] == "402"
    assert mod["files"][0]["version"] == "1.33.0"


def test_get_local_mods_exact_match_via_downloaded_archives(
    tmp_path: Path,
    request,
) -> None:
    """NXM download tracked in downloaded_archives matches and checks update."""
    parent_1 = _fixture_uid("500")
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()

    game_domain = "test_game"
    mod_uid = parent_1
    fname = "CustomFilenameWithoutTimestamps.zip"
    (dl_dir / fname).touch()

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir

    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "500")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": "Custom Mod", "version": "2.0", "author": "Author"},
        )
        files_data = [
            {
                "file_id": "501",
                "name": "Custom Mod File",
                "version": "1.0",
                "category_name": "OLD_VERSION",
                "uploaded_timestamp": 1700000000,
            },
            {
                "file_id": "502",
                "name": "Custom Mod File",
                "version": "2.0",
                "category_name": "MAIN",
                "uploaded_timestamp": 1700005000,
            },
        ]
        updates_data = [
            {
                "old_file_id": "501",
                "new_file_id": "502",
                "uploaded_timestamp": 1700005000,
            }
        ]
        manager.db.save_mod_files(game_domain, mod_uid, files_data, updates_data)
        manager.db.save_downloaded_archive(game_domain, mod_uid, "501", fname, 1024, "")
        manager.db.save_local_file(game_domain, mod_uid, fname, "Downloaded")

        # Mock extract_mod_info returning basic info without timestamp
        with patch(
            "dunamodmanager.core.manager.extract_mod_info",
            return_value={
                "mod_uid": mod_uid,
                "name": "Custom Mod File",
                "raw_version": "1.0",
                "timestamp": 0,
            },
        ):
            result = manager.get_local_mods("Test Game")

    assert len(result) == 1
    mod = result[0]
    assert mod["is_outdated"] is True
    assert mod["update_file_id"] == "502"
    assert mod["files"][0]["version"] == "2.0"
    assert mod["files"][0]["local_version"] == "1.0"


def test_get_local_mods_multi_branch_update_chain(tmp_path: Path, request) -> None:
    """Branching update chains pick the branch with the newest timestamp."""
    parent_1 = _fixture_uid("600")
    provider_mod_id = "600"
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()

    game_domain = "test_game"
    mod_uid = parent_1
    fname = f"branch_mod-{provider_mod_id}-1-0-1700000000.zip"
    (dl_dir / fname).touch()

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir

    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "600")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": "Branch Mod", "version": "2.1", "author": "Author"},
        )
        files_data = [
            {
                "file_id": "601",
                "name": "Branch Mod V1",
                "version": "1.0",
                "uploaded_timestamp": 1700000000,
            },
            {
                "file_id": "602",
                "name": "Branch Mod V2.0",
                "version": "2.0",
                "uploaded_timestamp": 1700002000,
            },
            {
                "file_id": "603",
                "name": "Branch Mod V2.1",
                "version": "2.1",
                "uploaded_timestamp": 1700004000,
            },
        ]
        updates_data = [
            {
                "old_file_id": "601",
                "new_file_id": "602",
                "uploaded_timestamp": 1700002000,
            },
            {
                "old_file_id": "601",
                "new_file_id": "603",
                "uploaded_timestamp": 1700004000,
            },
        ]
        manager.db.save_mod_files(game_domain, mod_uid, files_data, updates_data)
        manager.db.save_local_file(game_domain, mod_uid, fname, "Downloaded")

        result = manager.get_local_mods("Test Game")

    assert len(result) == 1
    mod = result[0]
    assert mod["is_outdated"] is True
    # Should pick 603 because its update timestamp is 1700004000 > 1700002000
    assert mod["update_file_id"] == "603"
    assert mod["files"][0]["version"] == "2.1"


def test_get_local_mods_graceful_missing_target_file(tmp_path: Path, request) -> None:
    """When target file is missing from mod_files, ignore gracefully."""
    parent_1 = _fixture_uid("700")
    provider_mod_id = "700"
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()

    game_domain = "test_game"
    mod_uid = parent_1
    fname = f"orphan_mod-{provider_mod_id}-1-0-1700000000.zip"
    (dl_dir / fname).touch()

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir

    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "700")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": "Orphan Mod", "version": "1.0", "author": "Author"},
        )
        files_data = [
            {
                "file_id": "701",
                "name": "Orphan Mod",
                "version": "1.0",
                "uploaded_timestamp": 1700000000,
            }
        ]
        # Target 799 does not exist in files_data
        updates_data = [
            {
                "old_file_id": "701",
                "new_file_id": "799",
                "uploaded_timestamp": 1700005000,
            }
        ]
        manager.db.save_mod_files(game_domain, mod_uid, files_data, updates_data)
        manager.db.save_local_file(game_domain, mod_uid, fname, "Downloaded")

        result = manager.get_local_mods("Test Game")

    assert len(result) == 1
    mod = result[0]
    assert mod["is_outdated"] is False


def test_get_local_mods_displays_mod_name_dot_file_name(
    tmp_path: Path,
    request,
) -> None:
    """Mod title combines Nexus Mod Name and File Name when distinct."""
    parent_1 = _fixture_uid("20479")
    provider_mod_id = "20479"
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()

    game_domain = "test_game"
    mod_uid = parent_1
    ts = 1700000000
    fname = f"zenitex_combat_pants-{provider_mod_id}-1-0-{ts}.zip"
    (dl_dir / fname).touch()

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir

    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "20479")

        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {
                "name": "Military Combat Pants - Test Archive Framework (2.0)",
                "version": "2.0",
                "author": "Zenitex",
                "description": "",
                "picture_url": "",
                "category_id": None,
                "updated_timestamp": None,
            },
        )
        manager.db.save_mod_files(
            game_domain,
            mod_uid,
            [
                {
                    "file_id": 99999,
                    "name": "zenitex combat pants",
                    "version": "1.0",
                    "category_id": 1,
                    "category_name": "MAIN",
                    "is_primary": True,
                    "size_kb": 1024,
                    "size_in_bytes": 1048576,
                    "uploaded_timestamp": ts,
                    "file_name": fname,
                }
            ],
        )
        manager.db.save_local_file(game_domain, mod_uid, fname, "Downloaded")

        result = manager.get_local_mods("Test Game")

    assert len(result) == 1
    mod = result[0]
    assert (
        mod["title"]
        == "Military Combat Pants - Test Archive Framework (2.0) · zenitex combat pants"
    )


def test_get_local_mods_ignores_archived_and_downgrades(
    tmp_path: Path,
    request,
) -> None:
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()

    game_domain = "test_game"
    mod_uid = _fixture_uid("scanner_parent")
    provider_mod_id = "15229"
    ts = 1700000000
    fname = f"Gambling-Props-{provider_mod_id}-1-0-1-{ts}.zip"
    (dl_dir / fname).touch()

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir

    from dunamodmanager.core.db import DatabaseManager

    db = DatabaseManager(mock_config.db_path)
    request.addfinalizer(db.close)
    _arrange_identity(db, mod_uid, game_domain, provider_mod_id)
    db.save_mod_metadata(
        game_domain,
        mod_uid,
        {
            "name": "Gambling Props",
            "version": "1.0.1",
            "category_id": 1,
            "updated_timestamp": ts,
        },
    )
    # Online files: 1.0.1 (MAIN), 1.0.9 (ARCHIVED, cat 4), 0.9 (MAIN, older)
    db.save_mod_files(
        game_domain,
        mod_uid,
        [
            {
                "file_id": "1001",
                "name": "Gambling Props",
                "version": "1.0.1",
                "uploaded_timestamp": ts,
                "category_id": 1,
            },
            {
                "file_id": "1002",
                "name": "Gambling Props",
                "version": "1.0.9",
                "uploaded_timestamp": ts + 1000,
                "category_id": 4,  # ARCHIVED
            },
            {
                "file_id": "1003",
                "name": "Gambling Props",
                "version": "0.9",
                "uploaded_timestamp": ts + 2000,
                "category_id": 1,  # MAIN but older version
            },
        ],
        [],
    )

    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        mods = manager.get_local_mods("Test Game")

    assert len(mods) == 1
    assert mods[0]["is_outdated"] is False
    assert mods[0]["files"][0]["version"] == "1.0.1"
    assert mods[0]["files"][0]["local_version"] == "1.0.1"


def test_get_local_mods_stacks_versions_with_versioned_filenames(
    tmp_path: Path,
    request,
) -> None:
    """Mod files with versions in their titles stack into a single ModItem."""
    parent_1 = _fixture_uid("27589")
    provider_mod_id = "27589"
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()

    game_domain = "test_game"
    mod_uid = parent_1
    fname_v7 = f"DEADLINK_ATELIER STORE V07-{provider_mod_id}-7-1700000000.zip"
    fname_v8 = f"DEADLINK_ATELIER STORE V08-{provider_mod_id}-8-1700002000.zip"
    (dl_dir / fname_v7).touch()
    (dl_dir / fname_v8).touch()

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir

    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "27589")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {
                "name": "DEADLINK_Atelier Store",
                "version": "8",
                "author": "Author",
            },
        )
        files_data = [
            {
                "file_id": "701",
                "name": "DEADLINK_ATELIER STORE V07",
                "version": "7",
                "category_name": "MAIN",
                "uploaded_timestamp": 1700000000,
            },
            {
                "file_id": "801",
                "name": "DEADLINK_ATELIER STORE V08",
                "version": "8",
                "category_name": "MAIN",
                "uploaded_timestamp": 1700002000,
            },
        ]
        manager.db.save_mod_files(game_domain, mod_uid, files_data, [])
        manager.db.save_local_file(game_domain, mod_uid, fname_v7, "Downloaded")
        manager.db.save_local_file(game_domain, mod_uid, fname_v8, "Downloaded")

        mods = manager.get_local_mods("Test Game")

    assert len(mods) == 1
    assert mods[0]["title"] == "DEADLINK_Atelier Store"
    assert len(mods[0]["files"]) == 2


def test_get_local_mods_does_not_stack_pack_numbers(tmp_path: Path, request) -> None:
    """Distinct pack files (e.g. Car Pack vs Car Pack 2) stay separate."""
    parent_1 = _fixture_uid("4625")
    provider_mod_id = "4625"
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()

    game_domain = "test_game"
    mod_uid = parent_1
    fname_pack1 = f"Virtual Car Dealer - Car Pack-{provider_mod_id}-1-8-2-1674936277.zip"
    fname_pack2 = f"Virtual Car Dealer - Car Pack 2-{provider_mod_id}-1-9-0-1675361670.zip"
    (dl_dir / fname_pack1).touch()
    (dl_dir / fname_pack2).touch()

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir

    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "4625")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": "Vehicle Pack", "version": "1.9.0", "author": "Author"},
        )
        files_data = [
            {
                "file_id": "46251",
                "name": "Virtual Car Dealer - Car Pack",
                "version": "1.8.2",
                "category_name": "OPTIONAL",
                "uploaded_timestamp": 1674936277,
            },
            {
                "file_id": "46252",
                "name": "Virtual Car Dealer - Car Pack 2",
                "version": "1.9.0",
                "category_name": "OPTIONAL",
                "uploaded_timestamp": 1675361670,
            },
        ]
        manager.db.save_mod_files(game_domain, mod_uid, files_data, [])
        manager.db.save_local_file(game_domain, mod_uid, fname_pack1, "Downloaded")
        manager.db.save_local_file(game_domain, mod_uid, fname_pack2, "Downloaded")

        mods = manager.get_local_mods("Test Game")

    assert len(mods) == 2
    titles = {m["title"] for m in mods}
    assert any("Car Pack 2" in t for t in titles)
    assert any("Car Pack" in t and "Car Pack 2" not in t for t in titles)


def test_get_local_mods_does_not_stack_variant_names(tmp_path: Path, request) -> None:
    """Variant files with V1, V2 in their names stay distinct."""
    parent_1 = _fixture_uid("25068")
    provider_mod_id = "25068"
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()

    game_domain = "test_game"
    mod_uid = parent_1
    fname_v1 = f"Sedth_CCXL_eyelashes_FEM_V1-{provider_mod_id}-2-1760658021.zip"
    fname_v2 = f"Sedth_CCXL_eyelashes_FEM_V2-{provider_mod_id}-2-1760658036.zip"
    (dl_dir / fname_v1).touch()
    (dl_dir / fname_v2).touch()

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir

    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "25068")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": "Eyelashes CCXL", "version": "2", "author": "Author"},
        )
        files_data = [
            {
                "file_id": "124892",
                "name": "Sedth_CCXL_eyelashes_FEM_V1",
                "version": "2",
                "category_name": "MAIN",
                "uploaded_timestamp": 1760658021,
            },
            {
                "file_id": "124893",
                "name": "Sedth_CCXL_eyelashes_FEM_V2",
                "version": "2",
                "category_name": "MAIN",
                "uploaded_timestamp": 1760658036,
            },
        ]
        manager.db.save_mod_files(game_domain, mod_uid, files_data, [])
        manager.db.save_local_file(game_domain, mod_uid, fname_v1, "Downloaded")
        manager.db.save_local_file(game_domain, mod_uid, fname_v2, "Downloaded")

        mods = manager.get_local_mods("Test Game")

    assert len(mods) == 2
    titles = {m["title"] for m in mods}
    assert any("FEM_V1" in t for t in titles)
    assert any("FEM_V2" in t for t in titles)


def test_scanner_reconciles_small_mod_id_with_db_mapping(tmp_path: Path, request) -> None:
    """Verifies that archives with small Mod IDs (<100) are correctly scanned and reconciled."""
    parent_1 = _fixture_uid("26")
    parent_2 = _fixture_uid("999")
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir(parents=True, exist_ok=True)
    game_domain = "testgame"
    mod_uid = parent_1
    fname = "BepInEx-5.4.23.2_with_ConfigurationManager.zip-26-5-4-23-2-1757114398.zip"
    (dl_dir / fname).write_bytes(b"PK\x05\x06" + b"\x00" * 18)

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir

    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        patch("dunamodmanager.core.services.local_mod_scanner.config", mock_config),
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "26")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": "BepInEx 5 Framework", "version": "5.4.23.2", "author": "Author"},
        )
        files_data = [
            {
                "file_id": "40",
                "name": "BepInEx-5.4.23.2_with_ConfigurationManager.zip",
                "version": "5.4.23.2",
                "category_name": "MAIN",
                "uploaded_timestamp": 1757114398,
            }
        ]
        manager.db.save_mod_files(game_domain, mod_uid, files_data, [])
        manager.db.save_downloaded_archive(game_domain, mod_uid, "40", fname, 1024, "")
        manager.db.save_local_file(game_domain, mod_uid, fname, "Downloaded")

        # 1. Natural scan with parser fix
        mods = manager.get_local_mods(game_domain)
        assert len(mods) == 1
        assert mods[0]["mod_uid"] == parent_1
        assert "BepInEx" in mods[0]["title"]

        # 2. Scanner reconciles even if parser returns mismatched mod_uid
        with patch.object(
            manager.local_mod_scanner,
            "_resolve_extract_mod_info",
            return_value=lambda _fn: {
                "name": "Mismatched",
                "mod_uid": parent_2,
                "raw_version": "1.0",
                "timestamp": 0,
            },
        ):
            reconciled = manager.get_local_mods(game_domain)
            assert len(reconciled) == 1
            assert reconciled[0]["mod_uid"] == parent_1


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
