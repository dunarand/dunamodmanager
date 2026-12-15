"""Unit tests for ModManager (core/manager.py)."""

from pathlib import Path
from unittest.mock import MagicMock, patch

from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.plugins.registry import plugin_registry
from tests.integration.identity_helpers import arrange_mod_identity as _arrange_identity

# ── get_known_games ──────────────────────────────────────────────────────────


def test_delete_local_file_removes_archive(tmp_path: Path, request) -> None:
    """delete_local_file unlinks the archive from disk."""
    parent_1 = _fixture_uid("1")
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()
    archive = dl_dir / "mod_file.zip"
    archive.write_bytes(b"dummy")

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir

    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, "other_game", "1")
        manager.db.save_local_file("other_game", parent_1, "mod_file.zip", "Downloaded")
        manager.delete_local_file("other_game", "mod_file.zip")

    assert not archive.exists()


def test_delete_local_file_removes_db_record(tmp_path: Path, request) -> None:
    """delete_local_file removes the local_files DB row."""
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

    dl_dir = tmp_path / "downloads" / game_domain
    dl_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging" / game_domain
    staging_dir.mkdir(parents=True)
    deploy_dir = tmp_path / "deploy" / game_domain
    deploy_dir.mkdir(parents=True)

    plugin = plugin_registry.get_plugin("Test Game")
    plugin.deployment_root = deploy_dir

    for fn in (fname_v1, fname_v2_old, fname_v2_new):
        with zipfile.ZipFile(dl_dir / fn, "w") as zf:
            zf.writestr("archive/pc/mod/test.archive", "content")

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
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

        mods = manager.get_local_mods("Test Game")
        mod_v2 = next(m for m in mods if v2_name in m["title"])
        title_v2 = mod_v2["title"]

        deleted = manager.delete_other_versions("Test Game", mod_uid, title_v2, fname_v2_new)

        assert deleted == [fname_v2_old]
        assert not (dl_dir / fname_v2_old).exists()
        assert (dl_dir / fname_v2_new).exists()
        # Variant 1 file must NOT be deleted
        assert (dl_dir / fname_v1).exists()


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
