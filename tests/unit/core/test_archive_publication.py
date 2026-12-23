"""Archive lookup, publication, packaging, and registration atomicity tests."""

import os
import sqlite3
import zipfile
from pathlib import Path

import pytest

from dunamodmanager.core.archive_publication import (
    find_existing_archive,
    import_archive_to_downloads,
    publish_archive,
)
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.models.enums import ModStatus
from tests.integration.identity_helpers import local_mod_identity

GAME = "test_game"


def _write_zip(path: Path, members: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)


@pytest.fixture
def database(tmp_path):
    db = DatabaseManager(tmp_path / "library.sqlite")
    try:
        yield db
    finally:
        db.close()


def _local_file_row(database: DatabaseManager, file_name: str) -> sqlite3.Row | None:
    with database.get_connection() as conn:
        return conn.execute(
            "SELECT mod_uid, status FROM local_files WHERE game_id = ? AND file_name = ?",
            (GAME, file_name),
        ).fetchone()


def test_lookup_preserves_enabled_registration_when_directory_unavailable(database, tmp_path):
    uid = local_mod_identity(database, GAME).mod_uid
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    archive = downloads / "keep.zip"
    _write_zip(archive, {"asset.bin": b"payload"})

    publish_archive(database, GAME, uid, "100", archive, archive, local_import=True)
    database.update_local_file_status(GAME, "keep.zip", ModStatus.ENABLED)

    # Temporarily replace the download directory with an empty directory.
    backup = tmp_path / "downloads_backup"
    downloads.rename(backup)
    downloads.mkdir()

    assert find_existing_archive(database, downloads, GAME, uid, "100") is None
    assert database.get_local_file_status(GAME, "keep.zip") == ModStatus.ENABLED
    assert database.get_downloaded_archive_filename(GAME, uid, "100") == "keep.zip"

    # Restoring the original directory resolves the exact same file ID without rebuilding state.
    downloads.rmdir()
    backup.rename(downloads)

    assert find_existing_archive(database, downloads, GAME, uid, "100") == "keep.zip"
    assert database.get_local_file_status(GAME, "keep.zip") == ModStatus.ENABLED


def test_lookup_returns_none_for_zero_byte_archive_without_deleting_row(database, tmp_path):
    uid = local_mod_identity(database, GAME).mod_uid
    empty = tmp_path / "empty.zip"
    empty.write_bytes(b"")
    database.save_downloaded_archive(GAME, uid, "101", "empty.zip", 0, "")
    database.save_local_file(GAME, uid, "empty.zip", ModStatus.DOWNLOADED)

    assert find_existing_archive(database, tmp_path, GAME, uid, "101") is None
    assert database.get_local_file_status(GAME, "empty.zip") == ModStatus.DOWNLOADED
    assert database.get_downloaded_archive_filename(GAME, uid, "101") == "empty.zip"


def test_publish_archive_rejects_empty_file(database, tmp_path):
    uid = local_mod_identity(database, GAME).mod_uid
    source = tmp_path / "zero.zip.part"
    source.write_bytes(b"")
    target = tmp_path / "zero.zip"

    with pytest.raises(ValueError, match="empty"):
        publish_archive(database, GAME, uid, "102", source, target)

    assert not target.exists()
    assert database.get_downloaded_archive_filename(GAME, uid, "102") is None
    assert _local_file_row(database, "zero.zip") is None


@pytest.mark.skipif(os.geteuid() == 0, reason="Root bypasses POSIX directory permission checks")
def test_folder_import_fails_on_unreadable_nested_directory(database, tmp_path):
    uid = local_mod_identity(database, GAME).mod_uid
    source_dir = tmp_path / "source"
    nested = source_dir / "data"
    nested.mkdir(parents=True)
    (source_dir / "a.txt").write_text("alpha")
    (nested / "b.txt").write_text("beta")
    downloads = tmp_path / "downloads"

    nested.chmod(0o000)
    try:
        with pytest.raises(PermissionError):
            import_archive_to_downloads(database, source_dir, downloads, GAME, uid)
    finally:
        nested.chmod(0o700)

    assert not (downloads / "source.zip").exists()
    assert _local_file_row(database, "source.zip") is None

    # After restoring access, retry packages both members completely.
    imported = import_archive_to_downloads(database, source_dir, downloads, GAME, uid)
    assert imported == downloads / "source.zip"
    with zipfile.ZipFile(imported) as zf:
        assert sorted(zf.namelist()) == ["a.txt", "data/b.txt"]


def test_publish_archive_rolls_back_when_after_register_fails(database, tmp_path):
    uid = local_mod_identity(database, GAME).mod_uid
    source = tmp_path / "external" / "bundle.zip"
    source.parent.mkdir()
    _write_zip(source, {"file.dat": b"content"})
    original = source.read_bytes()
    downloads = tmp_path / "downloads"

    def fail_metadata(_published: Path) -> None:
        raise sqlite3.OperationalError("metadata write failed")

    with pytest.raises(sqlite3.OperationalError, match="metadata write failed"):
        import_archive_to_downloads(
            database, source, downloads, GAME, uid, after_register=fail_metadata
        )

    assert not (downloads / "bundle.zip").exists()
    assert _local_file_row(database, "bundle.zip") is None
    assert database.get_downloaded_archive_filename(GAME, uid, "bundle.zip") is None
    assert source.read_bytes() == original

    # Retry succeeds with a single complete registration.
    def save_metadata(_published: Path) -> None:
        database.save_mod_metadata(GAME, uid, {"name": "Bundle", "version": "1.0"})

    imported = import_archive_to_downloads(
        database, source, downloads, GAME, uid, after_register=save_metadata
    )
    assert imported == downloads / "bundle.zip"
    assert database.get_local_file_status(GAME, "bundle.zip") == ModStatus.DOWNLOADED
    meta = database.get_mod_metadata(GAME, uid)
    assert meta is not None and meta["name"] == "Bundle"
    assert source.read_bytes() == original
