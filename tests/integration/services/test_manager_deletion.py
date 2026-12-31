"""Unit tests for ModManager (core/manager.py)."""

from pathlib import Path
from unittest.mock import MagicMock, patch

from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.plugins.registry import plugin_registry
from tests.integration.identity_helpers import arrange_mod_identity as _arrange_identity

# ── get_known_games ──────────────────────────────────────────────────────────


def test_delete_local_file_removes_archive_and_db_record(tmp_path: Path, request) -> None:
    """delete_local_file unlinks the archive from disk and removes the local_files DB row."""
    parent_1 = _fixture_uid("1")
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()
    archive = dl_dir / "db_file.zip"
    archive.write_bytes(b"dummy")

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir

    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, "other_game", "1")
        manager.db.save_local_file("other_game", parent_1, "db_file.zip", "Enabled")
        # Confirm the record has the non-default status before deletion
        assert manager.db.get_local_file_status("other_game", "db_file.zip") == "Enabled"
        manager.delete_local_file("other_game", "db_file.zip")
        # Raw query confirms the row is gone
        with manager.db.get_connection() as conn:
            cur = conn.execute(
                "SELECT 1 FROM local_files WHERE game_id=? AND file_name=?",
                ("other_game", "db_file.zip"),
            )
            assert cur.fetchone() is None

    assert not archive.exists()


def test_delete_local_file_is_safe_when_archive_missing(
    tmp_path: Path,
    request,
) -> None:
    """delete_local_file does not raise if the archive is already gone."""
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir

    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        # No file on disk and no DB record — must not raise
        manager.delete_local_file("other_game", "ghost.zip")
        assert not (dl_dir / "ghost.zip").exists()
        assert manager.db.get_mod_files_all("other_game", _fixture_uid("missing")) == []


def test_delete_local_file_multiversion_updates_active(
    tmp_path: Path,
    request,
) -> None:
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()

    game_domain = "test_game"
    mod_uid = _fixture_uid("deletion_parent")
    provider_mod_id = "5555"
    ts = 1700000000
    f1 = f"cool_mod-{provider_mod_id}-1-0-0-{ts}.zip"
    f2 = f"cool_mod-{provider_mod_id}-2-0-0-{ts + 100}.zip"
    (dl_dir / f1).touch()
    (dl_dir / f2).touch()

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
        {"name": "Cool Mod", "version": "2.0.0", "category_id": 1},
    )
    db.save_local_file(game_domain, mod_uid, f1)
    db.save_local_file(game_domain, mod_uid, f2)
    db.set_active_file(game_domain, mod_uid, "Cool Mod", f1)

    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        # Delete active file f1
        manager.delete_local_file("Test Game", f1, mod_uid, "Cool Mod")

    # f1 is unlinked, f2 still exists
    assert not (dl_dir / f1).exists()
    assert (dl_dir / f2).exists()

    # Active file updated to f2 in DB
    opts = db.get_mod_user_options(game_domain)
    assert opts.get(f"{mod_uid}_Cool Mod", {}).get("active_file_name") == f2


def test_delete_local_mod_with_title_preserves_other_variants(
    tmp_path: Path,
    request,
) -> None:
    """
    Deleting one variant of a mod preserves other variants sharing the mod_uid.
    """
    parent_1 = _fixture_uid("5592")
    provider_mod_id = "5592"
    import zipfile

    game_domain = "test_game"
    mod_uid = parent_1
    mod_name = "Kerry Neck Cyberware - Fem V"
    v1_name = "For Sandra Cyberware - Slot 01-02"
    v2_name = "Kerry Neck Cyberware - Slot 09-10"

    fname_v1 = f"{mod_name}-{provider_mod_id}-1-0-1700000000.zip"
    fname_v2 = f"{mod_name}-{provider_mod_id}-1-0-1700000060.zip"

    dl_dir = tmp_path / "downloads" / game_domain
    dl_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging" / game_domain
    staging_dir.mkdir(parents=True)
    deploy_dir = tmp_path / "deploy" / game_domain
    deploy_dir.mkdir(parents=True)

    plugin = plugin_registry.get_plugin("Test Game")
    plugin.deployment_root = deploy_dir

    # Create zip archives
    with zipfile.ZipFile(dl_dir / fname_v1, "w") as zf:
        zf.writestr("archive/pc/mod/slot_01_02.archive", "content 01-02")
    with zipfile.ZipFile(dl_dir / fname_v2, "w") as zf:
        zf.writestr("archive/pc/mod/slot_09_10.archive", "content 09-10")

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.data_dir = tmp_path / "data"
    mock_config.get_game_download_dir.return_value = dl_dir
    mock_config.get_game_staging_dir.return_value = staging_dir

    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        patch("dunamodmanager.core.staging.config", mock_config),
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "5592")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": mod_name, "version": "1.0", "author": "Author"},
        )
        files_data = [
            {
                "file_id": "1001",
                "name": v1_name,
                "version": "1.0",
                "category_name": "MAIN",
                "uploaded_timestamp": 1700000000,
            },
            {
                "file_id": "1002",
                "name": v2_name,
                "version": "1.0",
                "category_name": "MAIN",
                "uploaded_timestamp": 1700000060,
            },
        ]
        manager.db.save_mod_files(game_domain, mod_uid, files_data, [])
        manager.db.save_downloaded_archive(game_domain, mod_uid, "1001", fname_v1, 100, "hash1")
        manager.db.save_downloaded_archive(game_domain, mod_uid, "1002", fname_v2, 100, "hash2")
        manager.db.save_local_file(game_domain, mod_uid, fname_v1, "Downloaded")
        manager.db.save_local_file(game_domain, mod_uid, fname_v2, "Downloaded")

        mods = manager.get_local_mods("Test Game")
        assert len(mods) == 2
        mod_v1 = next(m for m in mods if v1_name in m["title"])
        mod_v2 = next(m for m in mods if v2_name in m["title"])

        title_v1 = mod_v1["title"]
        title_v2 = mod_v2["title"]

        # Enable both variants
        manager.enable_mod("Test Game", mod_uid, title_v1, fname_v1)
        manager.enable_mod("Test Game", mod_uid, title_v2, fname_v2)

        mod_archive_dir = deploy_dir / "archive" / "pc" / "mod"
        assert any(p.name.endswith("slot_01_02.archive") for p in mod_archive_dir.iterdir())
        assert any(p.name.endswith("slot_09_10.archive") for p in mod_archive_dir.iterdir())

        # Delete ONLY variant 2 (Slot 09-10)
        manager.delete_local_mod("Test Game", mod_uid, title_v2)

        # Variant 2 is deleted
        assert not (dl_dir / fname_v2).exists()
        assert not any(p.name.endswith("slot_09_10.archive") for p in mod_archive_dir.iterdir())

        # Variant 1 is PRESERVED
        assert (dl_dir / fname_v1).exists()
        assert any(p.name.endswith("slot_01_02.archive") for p in mod_archive_dir.iterdir())
        assert manager.db.get_mod_metadata(game_domain, mod_uid) is not None

        # Remaining local mods has 1 item
        mods_after = manager.get_local_mods("Test Game")
        assert len(mods_after) == 1
        assert mods_after[0]["title"] == title_v1

        # Delete variant 1 (Slot 01-02)
        manager.delete_local_mod("Test Game", mod_uid, title_v1)

        # Variant 1 is deleted and metadata is now removed
        assert not (dl_dir / fname_v1).exists()
        assert not mod_archive_dir.exists() or not any(
            p.name.endswith("slot_01_02.archive") for p in mod_archive_dir.iterdir()
        )
        assert manager.db.get_mod_metadata(game_domain, mod_uid) is None


def test_delete_other_versions_preserves_other_variants(
    tmp_path: Path,
    request,
) -> None:
    """
    delete_other_versions only deletes other versions of the specified variant.
    """
    parent_1 = _fixture_uid("5592")
    other_uid = _fixture_uid("6001")
    provider_mod_id = "5592"
    import zipfile

    game_domain = "test_game"
    mod_uid = parent_1
    mod_name = "Kerry Neck Cyberware - Fem V"
    v1_name = "For Sandra Cyberware - Slot 01-02"
    v2_name = "Kerry Neck Cyberware - Slot 09-10"

    fname_v1 = f"{mod_name}-{provider_mod_id}-1-0-1700000000.zip"
    fname_v2_old = f"{mod_name}-{provider_mod_id}-1-0-1700000060.zip"
    fname_v2_new = f"{mod_name}-{provider_mod_id}-2-0-1700000120.zip"
    fname_other = "OtherMod-6001-1-0-1700000180.zip"

    dl_dir = tmp_path / "downloads" / game_domain
    dl_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging" / game_domain
    staging_dir.mkdir(parents=True)
    deploy_dir = tmp_path / "deploy" / game_domain
    deploy_dir.mkdir(parents=True)

    plugin = plugin_registry.get_plugin("Test Game")
    plugin.deployment_root = deploy_dir

    for fn in (fname_v1, fname_v2_old, fname_v2_new, fname_other):
        with zipfile.ZipFile(dl_dir / fn, "w") as zf:
            zf.writestr("archive/pc/mod/test.archive", "content")

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.data_dir = tmp_path / "data"
    mock_config.get_game_download_dir.return_value = dl_dir
    mock_config.get_game_staging_dir.return_value = staging_dir

    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        patch("dunamodmanager.core.staging.config", mock_config),
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "5592")
        _arrange_identity(manager.db, other_uid, game_domain, "6001")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": mod_name, "version": "2.0", "author": "Author"},
        )
        files_data = [
            {
                "file_id": "1001",
                "name": v1_name,
                "version": "1.0",
                "category_name": "MAIN",
                "uploaded_timestamp": 1700000000,
            },
            {
                "file_id": "1002",
                "name": v2_name,
                "version": "1.0",
                "category_name": "OLD_VERSION",
                "uploaded_timestamp": 1700000060,
            },
            {
                "file_id": "1003",
                "name": v2_name,
                "version": "2.0",
                "category_name": "MAIN",
                "uploaded_timestamp": 1700000120,
            },
        ]
        manager.db.save_mod_files(game_domain, mod_uid, files_data, [])
        manager.db.save_downloaded_archive(game_domain, mod_uid, "1001", fname_v1, 100, "hash1")
        manager.db.save_downloaded_archive(game_domain, mod_uid, "1002", fname_v2_old, 100, "hash2")
        manager.db.save_downloaded_archive(game_domain, mod_uid, "1003", fname_v2_new, 100, "hash3")
        manager.db.save_local_file(game_domain, mod_uid, fname_v1, "Downloaded")
        manager.db.save_local_file(game_domain, mod_uid, fname_v2_old, "Downloaded")
        manager.db.save_local_file(game_domain, mod_uid, fname_v2_new, "Downloaded")
        manager.db.save_local_file(game_domain, other_uid, fname_other, "Downloaded")

        mods = manager.get_local_mods("Test Game")
        mod_v2 = next(m for m in mods if v2_name in m["title"])
        title_v2 = mod_v2["title"]

        deleted = manager.delete_other_versions("Test Game", mod_uid, title_v2, fname_v2_new)

        assert deleted == [fname_v2_old]
        assert not (dl_dir / fname_v2_old).exists()
        assert (dl_dir / fname_v2_new).exists()
        # Variant 1 and unrelated mod files must NOT be deleted
        assert (dl_dir / fname_v1).exists()
        assert (dl_dir / fname_other).exists()
        with manager.db.get_connection() as conn:
            rows = {
                row["file_name"]: row["status"]
                for row in conn.execute(
                    "SELECT file_name, status FROM local_files WHERE game_id = ?", (game_domain,)
                )
            }
        assert rows == {
            fname_v1: "Downloaded",
            fname_v2_new: "Downloaded",
            fname_other: "Downloaded",
        }


def test_delete_other_versions_aborts_when_selected_archive_missing_or_symlinked(
    tmp_path: Path, request
) -> None:
    import zipfile

    import pytest

    game_domain = "test_game"
    mod_uid = _fixture_uid("missing_selected_version")
    provider_mod_id = "7001"
    title = "Sample Package"
    names = [
        f"sample-{provider_mod_id}-1-0-1700000001.zip",
        f"sample-{provider_mod_id}-2-0-1700000002.zip",
        f"sample-{provider_mod_id}-3-0-1700000003.zip",
    ]
    dl_dir = tmp_path / "downloads" / game_domain
    dl_dir.mkdir(parents=True)
    for fn in names:
        with zipfile.ZipFile(dl_dir / fn, "w") as zf:
            zf.writestr("asset.bin", fn)

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir
    mock_config.get_game_staging_dir.return_value = tmp_path / "staging" / game_domain

    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        patch("dunamodmanager.core.staging.config", mock_config),
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, mod_uid, game_domain, provider_mod_id)
        manager.db.save_mod_metadata(game_domain, mod_uid, {"name": title, "version": "3.0"})
        manager.db.save_mod_files(
            game_domain,
            mod_uid,
            [
                {
                    "file_id": str(idx),
                    "name": title,
                    "version": f"{idx}.0",
                    "category_name": "MAIN" if idx == 3 else "OLD_VERSION",
                    "uploaded_timestamp": 1700000000 + idx,
                }
                for idx in (1, 2, 3)
            ],
            [],
        )
        for idx, fn in enumerate(names, start=1):
            from dunamodmanager.core.utils.fs import compute_file_md5

            path = dl_dir / fn
            manager.db.save_downloaded_archive(
                game_domain, mod_uid, str(idx), fn, path.stat().st_size, compute_file_md5(path)
            )
            manager.db.save_local_file(game_domain, mod_uid, fn, "Downloaded")
        manager.db.set_active_file(game_domain, mod_uid, title, names[2])
        actual_title = manager.get_local_mods("Test Game")[0]["title"]
        if actual_title != title:
            title = actual_title
            manager.db.set_active_file(game_domain, mod_uid, title, names[2])

        # Remove the selected copy before deletion proceeds.
        (dl_dir / names[2]).unlink()
        with pytest.raises(FileNotFoundError):
            manager.delete_other_versions("Test Game", mod_uid, title, names[2])

        for fn in names[:2]:
            assert (dl_dir / fn).exists()
            assert manager.db.get_local_file_status(game_domain, fn) == "Downloaded"

        # Replace the selected name with a symlink to an outside file.
        outside = tmp_path / "outside.zip"
        outside.write_bytes(b"external")
        (dl_dir / names[2]).symlink_to(outside)
        with pytest.raises((OSError, ValueError)):
            manager.delete_other_versions("Test Game", mod_uid, title, names[2])

        for fn in names[:2]:
            assert (dl_dir / fn).exists()
            assert manager.db.get_local_file_status(game_domain, fn) == "Downloaded"
        assert outside.read_bytes() == b"external"


def test_delete_other_versions_stale_title_preserves_all_variants(tmp_path: Path, request) -> None:
    import zipfile

    import pytest

    game_domain = "test_game"
    mod_uid = _fixture_uid("stale_title_variants")
    provider_mod_id = "7002"
    mod_name = "Parent Bundle"
    v1_name = "Variant Alpha"
    v2_name = "Variant Beta"
    fname_v1 = f"{mod_name}-{provider_mod_id}-1-0-1700000000.zip"
    fname_v2_old = f"{mod_name}-{provider_mod_id}-1-0-1700000060.zip"
    fname_v2_keep = f"{mod_name}-{provider_mod_id}-2-0-1700000120.zip"

    dl_dir = tmp_path / "downloads" / game_domain
    dl_dir.mkdir(parents=True)
    for fn in (fname_v1, fname_v2_old, fname_v2_keep):
        with zipfile.ZipFile(dl_dir / fn, "w") as zf:
            zf.writestr("asset.bin", fn)

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir
    mock_config.get_game_staging_dir.return_value = tmp_path / "staging" / game_domain

    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        patch("dunamodmanager.core.staging.config", mock_config),
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, mod_uid, game_domain, provider_mod_id)
        manager.db.save_mod_metadata(game_domain, mod_uid, {"name": mod_name, "version": "2.0"})
        manager.db.save_mod_files(
            game_domain,
            mod_uid,
            [
                {
                    "file_id": "2001",
                    "name": v1_name,
                    "version": "1.0",
                    "category_name": "MAIN",
                    "uploaded_timestamp": 1700000000,
                },
                {
                    "file_id": "2002",
                    "name": v2_name,
                    "version": "1.0",
                    "category_name": "OLD_VERSION",
                    "uploaded_timestamp": 1700000060,
                },
                {
                    "file_id": "2003",
                    "name": v2_name,
                    "version": "2.0",
                    "category_name": "MAIN",
                    "uploaded_timestamp": 1700000120,
                },
            ],
            [],
        )
        for fid, fn in (("2001", fname_v1), ("2002", fname_v2_old), ("2003", fname_v2_keep)):
            manager.db.save_downloaded_archive(game_domain, mod_uid, fid, fn, 64, f"h-{fid}")
            manager.db.save_local_file(game_domain, mod_uid, fn, "Downloaded")

        # Calling with an outdated or renamed title must abort rather than scan sibling variants.
        with pytest.raises(ValueError, match="could not be confirmed"):
            manager.delete_other_versions(
                "Test Game", mod_uid, "Outdated Variant Title", fname_v2_keep
            )

        for fn in (fname_v1, fname_v2_old, fname_v2_keep):
            assert (dl_dir / fn).exists()
            assert manager.db.get_local_file_status(game_domain, fn) == "Downloaded"
        assert manager.db.get_downloaded_archive_filename(game_domain, mod_uid, "2001") == fname_v1


def test_delete_other_versions_rolls_back_on_partial_unlink_or_db_failure(
    tmp_path: Path, request
) -> None:
    import sqlite3
    import zipfile

    import pytest

    game_domain = "test_game"
    mod_uid = _fixture_uid("atomic_multiversion_delete")
    provider_mod_id = "7003"
    title = "Atomic Bundle"
    names = [
        f"bundle-{provider_mod_id}-1-0-1700000001.zip",
        f"bundle-{provider_mod_id}-2-0-1700000002.zip",
        f"bundle-{provider_mod_id}-3-0-1700000003.zip",
    ]
    dl_dir = tmp_path / "downloads" / game_domain
    dl_dir.mkdir(parents=True)
    for fn in names:
        with zipfile.ZipFile(dl_dir / fn, "w") as zf:
            zf.writestr("asset.bin", fn)

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir
    mock_config.get_game_staging_dir.return_value = tmp_path / "staging" / game_domain

    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        patch("dunamodmanager.core.staging.config", mock_config),
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, mod_uid, game_domain, provider_mod_id)
        manager.db.save_mod_metadata(game_domain, mod_uid, {"name": title, "version": "3.0"})
        manager.db.save_mod_files(
            game_domain,
            mod_uid,
            [
                {
                    "file_id": str(idx),
                    "name": title,
                    "version": f"{idx}.0",
                    "category_name": "MAIN" if idx == 3 else "OLD_VERSION",
                    "uploaded_timestamp": 1700000000 + idx,
                }
                for idx in (1, 2, 3)
            ],
            [],
        )
        for idx, fn in enumerate(names, start=1):
            from dunamodmanager.core.utils.fs import compute_file_md5

            path = dl_dir / fn
            manager.db.save_downloaded_archive(
                game_domain, mod_uid, str(idx), fn, path.stat().st_size, compute_file_md5(path)
            )
            manager.db.save_local_file(game_domain, mod_uid, fn, "Downloaded")
        manager.db.set_active_file(game_domain, mod_uid, title, names[2])
        actual_title = manager.get_local_mods("Test Game")[0]["title"]
        if actual_title != title:
            title = actual_title
            manager.db.set_active_file(game_domain, mod_uid, title, names[2])

        # Failure 1: second unlink raises PermissionError.
        real_unlink = manager.mod_service._unlink_archive
        calls = 0

        def fail_second_unlink(path: Path, root: Path) -> None:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise PermissionError("denied")
            real_unlink(path, root)

        with patch.object(manager.mod_service, "_unlink_archive", side_effect=fail_second_unlink):
            with pytest.raises(PermissionError, match="denied"):
                manager.delete_other_versions("Test Game", mod_uid, title, names[2])

        for idx, fn in enumerate(names, start=1):
            assert (dl_dir / fn).exists()
            assert manager.db.get_local_file_status(game_domain, fn) == "Downloaded"
            assert manager.db.get_downloaded_archive_filename(game_domain, mod_uid, str(idx)) == fn
        opts = manager.db.get_mod_user_options(game_domain, mod_uid=mod_uid)
        assert opts[f"{mod_uid}_{title}"]["active_file_name"] == names[2]
        assert manager.db.get_pending_cleanups() == []

        # Failure 2: database failure after unlinks rolls back both files and rows.
        enqueue_calls = 0
        real_enqueue = manager.db.enqueue_cleanup

        def fail_second_enqueue(**kwargs):
            nonlocal enqueue_calls
            enqueue_calls += 1
            if enqueue_calls == 2:
                raise sqlite3.OperationalError("database locked")
            return real_enqueue(**kwargs)

        with patch.object(manager.db, "enqueue_cleanup", side_effect=fail_second_enqueue):
            with pytest.raises(sqlite3.OperationalError, match="database locked"):
                manager.delete_other_versions("Test Game", mod_uid, title, names[2])

        for idx, fn in enumerate(names, start=1):
            assert (dl_dir / fn).exists()
            assert manager.db.get_local_file_status(game_domain, fn) == "Downloaded"
            assert manager.db.get_downloaded_archive_filename(game_domain, mod_uid, str(idx)) == fn
        assert manager.db.get_pending_cleanups() == []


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
