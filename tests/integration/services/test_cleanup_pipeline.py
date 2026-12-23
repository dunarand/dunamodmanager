"""Unit tests for deferred cleanup pipeline and background GC."""

import os
import time
from pathlib import Path

import pytest

from dunamodmanager.core.cleanup import (
    cleanup_orphaned_image_cache,
    cleanup_partial_downloads,
    is_safe_cleanup_path,
    process_cleanup_queue,
    register_post_launch_cleanup,
    run_deferred_cleanup_pipeline,
    start_deferred_cleanup_pipeline_async,
)
from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from tests.integration.identity_helpers import arrange_mod_identity as _arrange_identity


def test_cleanup_repository_basic(tmp_path: Path, request):
    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    game_id = "test_game"

    item_id = db.enqueue_cleanup(
        game_id=game_id,
        item_type="mod_deletion",
        mod_uid=parent_1,
        payload={"staging_dirs": ["/tmp/test_dir"]},
    )
    assert item_id > 0

    pending = db.get_pending_cleanups()
    assert len(pending) == 1
    assert pending[0]["id"] == item_id
    assert pending[0]["mod_uid"] == parent_1
    assert pending[0]["status"] == "pending"
    assert pending[0]["payload"] == {"staging_dirs": ["/tmp/test_dir"]}

    db.mark_cleanup_status(item_id, "processing")
    item = db.cleanup.get_cleanup_item(item_id)
    assert item is not None
    assert item["status"] == "processing"

    db.mark_cleanup_status(item_id, "failed", error_msg="Something failed")
    item = db.cleanup.get_cleanup_item(item_id)
    assert item is not None
    assert item["status"] == "failed"
    assert item["error_msg"] == "Something failed"

    db.delete_cleanup_item(item_id)
    assert db.cleanup.get_cleanup_item(item_id) is None


def test_cleanup_repository_subsidiary_purge(tmp_path: Path, request):
    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    game_id = "test_game"
    mod_uid = parent_1

    # Insert test data across child tables
    tag_id = db.tags.create_tag(game_id, "TestTag")
    db.tags.add_mod_tag(game_id, mod_uid, tag_id)
    db.requirements.save_mod_requirements(
        game_id, mod_uid, [{"req_mod_uid": parent_2, "req_mod_name": "RequiredMod"}]
    )
    db.set_active_file(game_id, mod_uid, "Default Title", "test.zip")
    db.updates.set_mod_update_ignored(game_id, mod_uid, "1.1.0", ignored=True)
    db.profiles.create_profile(game_id, "default", "Default Profile")
    db.profiles.save_profile_state(
        game_id, "default", [{"mod_uid": mod_uid, "file_name": "test.zip", "status": "Enabled"}]
    )

    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO mod_metadata (game_id, mod_uid, name, description) VALUES (?, ?, ?, ?)",
            (game_id, mod_uid, "Test Mod", "Description"),
        )

    # Purge
    purged = db.delete_all_mod_subsidiary_records(game_id, mod_uid)
    assert purged["mod_tags"] == 1
    assert purged["mod_requirements"] == 1
    assert purged["mod_user_options"] == 1
    assert purged["mod_ignored_updates"] == 1
    assert purged["mod_profile_states"] == 1
    assert purged["mod_metadata"] == 1

    # Verify tables are clean
    assert len(db.tags.get_tags_for_mod(game_id, mod_uid)) == 0
    assert len(db.requirements.get_mod_requirements(game_id, mod_uid)) == 0
    assert not db.updates.is_mod_update_ignored(game_id, mod_uid)


def test_is_safe_cleanup_path(tmp_path: Path):
    safe_root = tmp_path / "allowed_root"
    safe_root.mkdir()
    safe_file = safe_root / "subdir" / "file.txt"
    safe_file.parent.mkdir()
    safe_file.write_text("hello")

    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("forbidden")

    allowed_roots = [safe_root.resolve()]

    # Sub-file inside allowed root is safe
    assert is_safe_cleanup_path(safe_file, allowed_roots=allowed_roots) is True
    assert is_safe_cleanup_path(safe_file.parent, allowed_roots=allowed_roots) is True

    # The allowed root container itself is NOT allowed to be deleted
    assert is_safe_cleanup_path(safe_root, allowed_roots=allowed_roots) is False

    # Outside paths are not safe
    assert is_safe_cleanup_path(outside_file, allowed_roots=allowed_roots) is False
    assert is_safe_cleanup_path(Path("/etc/passwd"), allowed_roots=allowed_roots) is False

    # Traversal attempt is not safe
    traversal = safe_root / ".." / "outside.txt"
    assert is_safe_cleanup_path(traversal, allowed_roots=allowed_roots) is False


def test_process_cleanup_queue_mod_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request
):
    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    game_id = "test_game"
    mod_uid = parent_1

    downloads = tmp_path / "downloads"
    staging = tmp_path / "staging"
    img_cache = tmp_path / "images"
    downloads.mkdir()
    staging.mkdir()
    img_cache.mkdir()

    monkeypatch.setattr(config, "downloads_dir", downloads)
    monkeypatch.setattr(config, "staging_root", staging)
    monkeypatch.setattr(config, "image_cache_dir", img_cache)
    monkeypatch.setattr(config, "cache_dir", tmp_path / "cache")

    # Create dummy files
    archive = downloads / "mod555.zip"
    archive.write_text("archive content")
    mod_staging = staging / "test_game" / parent_1
    mod_staging.mkdir(parents=True)
    (mod_staging / "mod.bin").write_text("bin")
    cover_art = img_cache / f"{mod_uid}.jpg"
    cover_art.write_text("jpeg data")

    # Enqueue mod deletion
    item_id = db.enqueue_cleanup(
        game_id=game_id,
        item_type="mod_deletion",
        mod_uid=mod_uid,
        payload={
            "archive_paths": [str(archive)],
            "staging_dirs": [str(mod_staging)],
            "image_cache": True,
        },
    )

    stats = process_cleanup_queue(db)
    assert stats["processed"] == 1
    assert stats["failed"] == 0
    assert not archive.exists()
    assert not mod_staging.exists()
    assert not cover_art.exists()
    assert db.cleanup.get_cleanup_item(item_id) is None


def test_process_cleanup_queue_file_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request
):
    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    game_id = "test_game"

    downloads = tmp_path / "downloads"
    downloads.mkdir()
    monkeypatch.setattr(config, "downloads_dir", downloads)
    monkeypatch.setattr(config, "cache_dir", tmp_path / "cache")
    monkeypatch.setattr(config, "staging_root", tmp_path / "staging")
    monkeypatch.setattr(config, "image_cache_dir", tmp_path / "images")

    archive = downloads / "extra_file.zip"
    archive.write_text("dummy")

    db.enqueue_cleanup(
        game_id=game_id,
        item_type="file_deletion",
        mod_uid=parent_1,
        payload={
            "archive_paths": [str(archive)],
            "file_name": "extra_file.zip",
        },
    )

    stats = process_cleanup_queue(db)
    assert stats["processed"] == 1
    assert not archive.exists()


def test_cleanup_orphaned_image_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request):
    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    game_id = "test_game"
    kept_uid = _mod_identity(db, game_id, "100")
    orphan_uid = _fixture_uid("orphan_cover")

    img_cache = tmp_path / "images"
    img_cache.mkdir()
    monkeypatch.setattr(config, "image_cache_dir", img_cache)
    monkeypatch.setattr(config, "cache_dir", tmp_path / "cache")
    monkeypatch.setattr(config, "downloads_dir", tmp_path / "downloads")
    monkeypatch.setattr(config, "staging_root", tmp_path / "staging")

    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO mod_metadata (game_id, mod_uid, name, description) VALUES (?, ?, ?, ?)",
            (game_id, kept_uid, "Kept Mod", "Summary"),
        )

    kept_img = img_cache / f"{kept_uid}.jpg"
    kept_img.write_text("kept")

    orphan_img = img_cache / f"{orphan_uid}.png"
    orphan_img.write_text("orphan")

    banner_img = img_cache / "test_game_banner.webp"
    banner_img.write_text("banner")

    removed = cleanup_orphaned_image_cache(db)
    assert removed == 1
    assert kept_img.exists()
    assert banner_img.exists()
    assert not orphan_img.exists()


def _write_owned_part(
    directory: Path, name: str, *, content: bytes = b"partial", partial_id: str = "pid-1"
) -> tuple[Path, Path]:
    import json

    part = directory / name
    part.write_bytes(content)
    meta = directory / f"{name}.json"
    meta.write_text(json.dumps({"partial_id": partial_id, "url_sha256": "abc"}), encoding="utf-8")
    return part, meta


def test_cleanup_partial_downloads_preserves_fresh_files_and_archives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    monkeypatch.setattr(config, "downloads_dir", downloads)
    monkeypatch.setattr(config, "cache_dir", tmp_path / "cache")
    monkeypatch.setattr(config, "staging_root", tmp_path / "staging")
    monkeypatch.setattr(config, "image_cache_dir", tmp_path / "images")

    old_tmp, old_meta = _write_owned_part(downloads, "stale.part")
    # Simulate mtime 2 days ago
    two_days_ago = time.time() - (86400 * 2)
    os.utime(old_tmp, (two_days_ago, two_days_ago))

    fresh_tmp, fresh_meta = _write_owned_part(downloads, "active.part", partial_id="pid-2")

    valid_archive = downloads / "mod.zip"
    valid_archive.write_text("valid archive")

    removed = cleanup_partial_downloads(max_age_seconds=86400)
    assert removed == 1
    assert not old_tmp.exists()
    assert not old_meta.exists()
    assert fresh_tmp.exists()
    assert fresh_meta.exists()
    assert valid_archive.exists()


def test_run_deferred_cleanup_pipeline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request):
    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    monkeypatch.setattr(config, "downloads_dir", tmp_path / "downloads")
    monkeypatch.setattr(config, "cache_dir", tmp_path / "cache")
    monkeypatch.setattr(config, "staging_root", tmp_path / "staging")
    monkeypatch.setattr(config, "image_cache_dir", tmp_path / "images")
    (tmp_path / "downloads").mkdir()
    (tmp_path / "images").mkdir()

    summary = run_deferred_cleanup_pipeline(db)
    assert "elapsed_seconds" in summary
    assert "queue_stats" in summary
    assert "orphaned_images_removed" in summary
    assert "temp_files_removed" in summary
    assert "db_orphaned_records" in summary


def test_start_deferred_cleanup_pipeline_async(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request
):
    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    monkeypatch.setattr(config, "downloads_dir", tmp_path / "downloads")
    monkeypatch.setattr(config, "cache_dir", tmp_path / "cache")
    monkeypatch.setattr(config, "staging_root", tmp_path / "staging")
    monkeypatch.setattr(config, "image_cache_dir", tmp_path / "images")
    (tmp_path / "downloads").mkdir()
    (tmp_path / "images").mkdir()

    thread = start_deferred_cleanup_pipeline_async(db, delay_seconds=0.01)
    thread.join(timeout=10.0)
    assert not thread.is_alive()


def test_cleanup_partial_downloads_unlinks_only_owned_temp_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import json

    downloads = tmp_path / "downloads"
    downloads.mkdir()
    monkeypatch.setattr(config, "downloads_dir", downloads)
    monkeypatch.setattr(config, "cache_dir", tmp_path / "cache")
    monkeypatch.setattr(config, "staging_root", tmp_path / "staging")
    monkeypatch.setattr(config, "image_cache_dir", tmp_path / "images")

    # DMM-owned partial and temporary import files
    part_file, part_meta = _write_owned_part(downloads, "archive.zip.part")
    private_part = downloads / ".dmm-download-0123456789abcdef01234567.part"
    private_part.write_bytes(b"private partial")
    import_temp = downloads / ".import_temp123"
    import_temp.write_bytes(b"temp import")
    orphan_meta = downloads / "gone.zip.part.json"
    orphan_meta.write_text(json.dumps({"url_sha256": "deadbeef"}), encoding="utf-8")

    # Unrecognized files and legitimate archives must NOT be removed
    personal_dir = downloads / "personal"
    personal_dir.mkdir()
    personal_tmp = personal_dir / "work.tmp"
    personal_tmp.write_text("personal work")
    unknown_part = downloads / "manual.part"
    unknown_part.write_text("unrecognized partial")
    unknown_tmp = downloads / "mod.7z.tmp"
    unknown_tmp.write_text("tmp data")
    cr_file = downloads / "file.crdownload"
    cr_file.write_text("chrome download")
    dl_file = downloads / "package.download"
    dl_file.write_text("browser file")
    legit_archive = downloads / "mod.zip"
    legit_archive.write_text("valid zip")
    part_in_title = downloads / "vehicle_parts_pack.zip"
    part_in_title.write_text("valid zip with part in name")

    removed = cleanup_partial_downloads(downloads)
    assert removed == 4
    assert not part_file.exists()
    assert not part_meta.exists()
    assert not private_part.exists()
    assert not import_temp.exists()
    assert not orphan_meta.exists()
    assert personal_tmp.exists()
    assert unknown_part.exists()
    assert unknown_tmp.exists()
    assert cr_file.exists()
    assert dl_file.exists()
    assert legit_archive.exists()
    assert part_in_title.exists()


def test_cleanup_partial_downloads_skips_registered_archive_and_locked_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request
):
    from dunamodmanager.core.download_resume import lock_partial

    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    monkeypatch.setattr(config, "downloads_dir", downloads)
    monkeypatch.setattr(config, "downloaded_mods_root", downloads)
    monkeypatch.setattr(config, "cache_dir", tmp_path / "cache")
    monkeypatch.setattr(config, "staging_root", tmp_path / "staging")
    monkeypatch.setattr(config, "image_cache_dir", tmp_path / "images")

    game_dl = downloads / "test_game"
    game_dl.mkdir()
    uid = _mod_identity(db, "test_game", "501")
    registered_dl = game_dl / "valid.download"
    registered_dl.write_bytes(b"real archive")
    db.save_local_file("test_game", uid, "valid.download", "Downloaded")
    db.save_downloaded_archive("test_game", uid, "501", "valid.download", 12, "")

    shared_personal = downloads / "personal"
    shared_personal.mkdir()
    personal_file = shared_personal / "work.tmp"
    personal_file.write_bytes(b"user file")

    expired_part, expired_meta = _write_owned_part(game_dl, "expired.zip.part", partial_id="exp")
    locked_part, locked_meta = _write_owned_part(game_dl, "locked.zip.part", partial_id="lck")

    old_mtime = time.time() - (2 * 86400)
    for item in (registered_dl, personal_file, expired_part, locked_part):
        os.utime(item, (old_mtime, old_mtime))

    with lock_partial(locked_part) as acquired:
        assert acquired is True
        summary = run_deferred_cleanup_pipeline(db, full_sweep=True)

    assert summary["partial_downloads_removed"] == 1
    assert not expired_part.exists()
    assert not expired_meta.exists()
    assert locked_part.exists()
    assert locked_meta.exists()
    assert registered_dl.read_bytes() == b"real archive"
    assert personal_file.read_bytes() == b"user file"


def test_cleanup_partial_downloads_skips_active_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from unittest.mock import MagicMock

    from dunamodmanager.core.downloader import DownloadJob, downloader

    downloads = tmp_path / "downloads"
    downloads.mkdir()
    monkeypatch.setattr(config, "downloads_dir", downloads)
    monkeypatch.setattr(config, "cache_dir", tmp_path / "cache")
    monkeypatch.setattr(config, "staging_root", tmp_path / "staging")
    monkeypatch.setattr(config, "image_cache_dir", tmp_path / "images")

    active_part, active_meta = _write_owned_part(downloads, "in_flight.zip.part", partial_id="act")
    orphaned_part, orphaned_meta = _write_owned_part(
        downloads, "abandoned.zip.part", partial_id="abn"
    )

    active_job = MagicMock(spec=DownloadJob)
    active_job.part_file_path = active_part

    monkeypatch.setattr(downloader, "get_jobs", lambda: [active_job])

    removed = cleanup_partial_downloads(downloads)
    assert removed == 1
    assert not orphaned_part.exists()
    assert not orphaned_meta.exists()
    assert active_part.exists()
    assert active_meta.exists()


def test_register_post_launch_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request):
    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    monkeypatch.setattr(config, "downloads_dir", tmp_path / "downloads")
    monkeypatch.setattr(config, "cache_dir", tmp_path / "cache")
    monkeypatch.setattr(config, "staging_root", tmp_path / "staging")
    monkeypatch.setattr(config, "image_cache_dir", tmp_path / "images")
    (tmp_path / "downloads").mkdir()
    (tmp_path / "images").mkdir()

    stale, stale_meta = _write_owned_part(config.downloads_dir, "old.zip.part")
    expired = time.time() - 2 * 86400
    os.utime(stale, (expired, expired))

    thread = register_post_launch_cleanup(db, delay_seconds=0)
    thread.join(timeout=5.0)
    assert not thread.is_alive()
    assert not stale.exists()
    assert not stale_meta.exists()


def test_manager_delete_local_mod_enqueues_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request
):
    parent_1 = _fixture_uid("777")
    from unittest.mock import MagicMock, patch

    from dunamodmanager.core.manager import ModManager

    game_domain = "test_game"
    mod_uid = parent_1
    title = "Test Mod"
    fname = f"{title}-777-1-0-1700000000.zip"

    dl_dir = tmp_path / "downloads" / game_domain
    dl_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging" / game_domain
    staging_dir.mkdir(parents=True)
    deploy_dir = tmp_path / "deploy" / game_domain
    deploy_dir.mkdir(parents=True)
    img_cache = tmp_path / "images"
    img_cache.mkdir(parents=True)

    archive = dl_dir / fname
    archive.write_text("dummy archive")
    cover = img_cache / f"{mod_uid}.png"
    cover.write_text("cover data")

    from dunamodmanager.core.plugins.registry import plugin_registry

    plugin = plugin_registry.get_plugin("Test Game")
    plugin.deployment_root = deploy_dir

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir
    mock_config.get_game_staging_dir.return_value = staging_dir
    mock_config.staging_root = staging_dir
    mock_config.downloads_dir = dl_dir
    mock_config.image_cache_dir = img_cache
    mock_config.cache_dir = tmp_path / "cache"

    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        patch("dunamodmanager.core.staging.config", mock_config),
        patch("dunamodmanager.core.cleanup.config", mock_config),
        patch("dunamodmanager.core.image_cache.config", mock_config),
        patch("dunamodmanager.core.services.mod_service.start_deferred_cleanup_pipeline_async"),
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "777")
        manager.db.save_mod_metadata(game_domain, mod_uid, {"name": title, "version": "1.0"})
        manager.db.save_local_file(game_domain, mod_uid, fname, "Enabled")
        manager.db.save_downloaded_archive(game_domain, mod_uid, "7001", fname, 100, "hash7")
        manager.db.set_active_file(game_domain, mod_uid, title, fname)

        # Call delete_local_mod
        manager.delete_local_mod("Test Game", mod_uid, title)

        # Primary DB records removed immediately
        assert manager.db.get_mod_metadata(game_domain, mod_uid) is None
        with manager.db.get_connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM local_files WHERE game_id = ? AND file_name = ?",
                (game_domain, fname),
            ).fetchone()
        assert row is None
        assert not archive.exists()

        # Subsidiary records and cover art cleaned up by the queue
        from dunamodmanager.core.cleanup import process_cleanup_queue

        process_cleanup_queue(manager.db)
        assert not cover.exists()
        opts = manager.db.get_mod_user_options(game_domain)
        assert f"{mod_uid}_{title}" not in opts


def test_deferred_cleanup_preserves_absent_plugin_dirs_and_closes_internal_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from dunamodmanager.core.plugins.registry import plugin_registry

    downloads = tmp_path / "downloads"
    staging = tmp_path / "staging"
    images = tmp_path / "images"
    cache = tmp_path / "cache"
    db_path = tmp_path / "cleanup_internal.sqlite"
    downloads.mkdir()
    staging.mkdir()
    images.mkdir()

    monkeypatch.setattr(config, "downloads_dir", downloads)
    monkeypatch.setattr(config, "downloaded_mods_root", downloads)
    monkeypatch.setattr(config, "staging_root", staging)
    monkeypatch.setattr(config, "image_cache_dir", images)
    monkeypatch.setattr(config, "cache_dir", cache)
    monkeypatch.setattr(config, "db_path", db_path)

    assert len(plugin_registry.get_all_plugins()) > 0

    closed_paths: list[Path] = []
    orig_close = DatabaseManager.close

    def tracked_close(self: DatabaseManager) -> None:
        closed_paths.append(self.db_path)
        orig_close(self)

    monkeypatch.setattr(DatabaseManager, "close", tracked_close)

    summary = run_deferred_cleanup_pipeline(db=None, full_sweep=True)
    assert "elapsed_seconds" in summary
    assert is_safe_cleanup_path(downloads / "stale.part") is True

    # Neither startup cleanup nor safety checks may create empty game folders for plugins.
    assert list(downloads.iterdir()) == []
    assert list(staging.iterdir()) == []
    assert closed_paths == [db_path]


def test_deferred_cleanup_refreshes_peer_cached_loadouts_for_file_and_mod_deletions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request
):
    from contextlib import closing

    from dunamodmanager.core.models.enums import ModStatus

    db_path = tmp_path / "cleanup_cache.sqlite"
    primary = DatabaseManager(db_path)
    request.addfinalizer(primary.close)

    downloads = tmp_path / "downloads"
    staging = tmp_path / "staging"
    img_cache = tmp_path / "images"
    downloads.mkdir()
    staging.mkdir()
    img_cache.mkdir()
    monkeypatch.setattr(config, "downloads_dir", downloads)
    monkeypatch.setattr(config, "staging_root", staging)
    monkeypatch.setattr(config, "image_cache_dir", img_cache)
    monkeypatch.setattr(config, "cache_dir", tmp_path / "cache")

    game_id = "test_game"
    mod_file_del = _mod_identity(primary, game_id, "301")
    mod_full_del = _mod_identity(primary, game_id, "302")
    primary.save_local_file(game_id, mod_file_del, "partial.zip", ModStatus.ENABLED)
    primary.set_active_file(game_id, mod_file_del, "Partial Mod", "partial.zip")
    primary.save_local_file(game_id, mod_full_del, "full.zip", ModStatus.ENABLED)
    primary.set_active_file(game_id, mod_full_del, "Full Mod", "full.zip")

    # Warm primary's caches before a separate worker DatabaseManager processes the queue.
    assert primary.get_game_loadout_metrics(game_id)["total_files"] == 2
    assert len(primary.get_installed_mod_summaries(game_id)) == 2

    # 1. Deferred file_deletion with paths_removed=True processed after row removal
    #    refreshes primary's warmed caches on a peer DatabaseManager.
    with closing(DatabaseManager(db_path)) as worker_db:
        with worker_db.get_connection() as conn:
            conn.execute(
                "DELETE FROM local_files WHERE game_id = ? AND mod_uid = ?",
                (game_id, mod_file_del),
            )
    primary.enqueue_cleanup(
        game_id=game_id,
        item_type="file_deletion",
        mod_uid=mod_file_del,
        payload={"file_name": "partial.zip", "archive_paths": [], "paths_removed": True},
    )
    with closing(DatabaseManager(db_path)) as worker_db:
        stats = process_cleanup_queue(worker_db)
    assert stats["processed"] == 1
    assert primary.get_game_loadout_metrics(game_id)["total_files"] == 1
    assert [row["mod_uid"] for row in primary.get_installed_mod_summaries(game_id)] == [
        mod_full_del
    ]

    # 2. Deferred mod_deletion (after local_files row is removed or subsidiary purge runs)
    #    refreshes primary's warmed caches even when subsidiary rows existed.
    primary.enqueue_cleanup(
        game_id=game_id,
        item_type="mod_deletion",
        mod_uid=mod_full_del,
        payload={"archive_paths": [], "staging_dirs": [], "image_cache": False},
    )
    # Remove local_files row directly without going through primary's facade, leaving primary's
    # cache warm while cleanup queue runs subsidiary purge.
    with closing(DatabaseManager(db_path)) as worker_db:
        with worker_db.get_connection() as conn:
            conn.execute(
                "DELETE FROM local_files WHERE game_id = ? AND mod_uid = ?",
                (game_id, mod_full_del),
            )
        assert len(primary.get_installed_mod_summaries(game_id)) == 1
        stats = process_cleanup_queue(worker_db)
    assert stats["processed"] == 1
    assert primary.get_installed_mod_summaries(game_id) == []
    assert primary.get_game_loadout_metrics(game_id)["total_files"] == 0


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


@pytest.mark.parametrize("initial_status", ["pending", "processing"])
def test_legacy_cleanup_entries_preserve_reimported_archives_and_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request, initial_status: str
):
    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    game_id = "test_game"
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    monkeypatch.setattr(config, "downloads_dir", downloads)
    monkeypatch.setattr(config, "staging_root", tmp_path / "staging")
    monkeypatch.setattr(config, "image_cache_dir", tmp_path / "images")
    monkeypatch.setattr(config, "cache_dir", tmp_path / "cache")

    old_uid = _mod_identity(db, game_id, "801")
    new_uid = _mod_identity(db, game_id, "802")

    # 1. Legacy mod_deletion with old UUID and no paths_removed marker must preserve
    #    a reimported archive registered under a different UUID.
    reimported_other = downloads / "reimported_other.zip"
    reimported_other.write_bytes(b"new owner zip")
    db.save_local_file(game_id, new_uid, reimported_other.name, "Downloaded")
    db.save_downloaded_archive(game_id, new_uid, "9001", reimported_other.name, 13, "")
    mod_item = db.enqueue_cleanup(
        game_id=game_id,
        item_type="mod_deletion",
        mod_uid=old_uid,
        payload={"archive_paths": [str(reimported_other)], "staging_dirs": []},
    )
    if initial_status == "processing":
        db.mark_cleanup_status(mod_item, "processing")

    # 2. Legacy file_deletion without paths_removed must preserve a same-UUID reimport
    #    and its database rows.
    reimported_same = downloads / "reimported_same.zip"
    reimported_same.write_bytes(b"same owner reimport")
    db.save_local_file(game_id, old_uid, reimported_same.name, "Downloaded")
    db.save_downloaded_archive(game_id, old_uid, "9002", reimported_same.name, 19, "")
    file_item = db.enqueue_cleanup(
        game_id=game_id,
        item_type="file_deletion",
        mod_uid=old_uid,
        payload={"archive_paths": [str(reimported_same)], "file_name": reimported_same.name},
    )
    if initial_status == "processing":
        db.mark_cleanup_status(file_item, "processing")

    # 3. Current-format entries with paths_removed=True also preserve reimports.
    current_item = db.enqueue_cleanup(
        game_id=game_id,
        item_type="file_deletion",
        mod_uid=old_uid,
        payload={
            "archive_paths": [str(reimported_same)],
            "file_name": reimported_same.name,
            "paths_removed": True,
        },
    )
    if initial_status == "processing":
        db.mark_cleanup_status(current_item, "processing")

    stats = process_cleanup_queue(db)
    assert stats["processed"] == 3 and stats["failed"] == 0
    assert reimported_other.read_bytes() == b"new owner zip"
    assert reimported_same.read_bytes() == b"same owner reimport"
    assert db.get_local_file_status(game_id, reimported_other.name) == "Downloaded"
    assert db.get_local_file_status(game_id, reimported_same.name) == "Downloaded"
    assert db.is_archive_downloaded(game_id, new_uid, "9001")
    assert db.is_archive_downloaded(game_id, old_uid, "9002")
