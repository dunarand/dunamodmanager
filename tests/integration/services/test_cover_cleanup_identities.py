"""UUID cover lifecycle, deferred cleanup and isolated failure boundaries."""

import errno
import struct
import threading
import zipfile
import zlib
from pathlib import Path
from uuid import uuid4

import pytest
import requests

from dunamodmanager.core import cleanup, image_cache
from dunamodmanager.core.config import config
from dunamodmanager.core.models import ModSourceType, ModStatus, ProviderModReference
from dunamodmanager.core.services.thunderstore_service import ThunderstoreModService
from tests.integration.identity_helpers import local_mod_identity


def image(label: str) -> bytes:
    def chunk(kind, data):
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    pixel = sum(label.encode()) % 256
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes([0, pixel, 0, 0])))
        + chunk(b"IEND", b"")
    )


def jpeg_image(label: str) -> bytes:
    from gi.repository import GdkPixbuf

    pixel = sum(label.encode()) % 256
    pixbuf = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 1, 1)
    assert pixbuf is not None
    pixbuf.fill((pixel << 24) | 0xFF)
    ok, data = pixbuf.save_to_bufferv("jpeg", ["quality"], ["90"])
    assert ok
    return bytes(data)


def parent(db, game="test_game", source=ModSourceType.NEXUS, raw="100"):
    uid = db.identities.get_or_create(ProviderModReference(game, source, raw)).mod_uid
    db.save_mod_metadata(game, uid, {"name": "Test Mod"})
    return uid


def fetch(uid, url):
    delivered, queued = [], []
    worker = image_cache.fetch_cover_image_async(
        uid, url, delivered.append, lambda callback, value: queued.append((callback, value))
    )
    worker.result(timeout=5)
    assert worker.done()
    assert delivered == []
    assert len(queued) == 1
    callback, value = queued.pop()
    assert callback(value) is False
    return delivered[0]


def test_parent_cover_shares_across_files_and_components(isolated_db):
    db = isolated_db
    uid = parent(db)
    db.save_local_file("test_game", uid, "first.zip", ModStatus.ENABLED)
    db.save_local_file("test_game", uid, "second.zip", ModStatus.DISABLED)
    path = image_cache.save_cover_image_bytes(uid, image("parent"), ".png")
    assert path.name == f"{uid}.png"
    assert fetch(uid, None) == path
    db.delete_local_file("test_game", "first.zip")
    assert image_cache.get_cached_cover_path(uid).read_bytes() == image("parent")


def test_upstream_collisions_and_reassociation_keep_isolated_covers(isolated_db):
    db = isolated_db
    identities = [
        parent(db),
        parent(db, game="other_game"),
        parent(db, source=ModSourceType.GITHUB, raw="owner/package"),
        parent(db, source=ModSourceType.THUNDERSTORE, raw="owner/package"),
    ]
    for index, uid in enumerate(identities):
        image_cache.save_cover_image_bytes(uid, image(str(index)))
    for index, uid in enumerate(identities):
        assert image_cache.get_cached_cover_path(uid).read_bytes() == image(str(index))
    db.identities.set_provider(
        identities[0], ProviderModReference("test_game", ModSourceType.NEXUS, "200")
    )
    assert fetch(identities[0], None).read_bytes() == image("0")
    assert image_cache.invalidate_cover_image(identities[0]) == 1
    assert image_cache.get_cached_cover_path(identities[0]) is None
    assert all(image_cache.get_cached_cover_path(uid) for uid in identities[1:])


@pytest.mark.parametrize("uid", ["100", "gh_owner_package", "../escape", "", "a/b"])
def test_all_entry_points_reject_non_uuid(uid, tmp_path):
    source = tmp_path / "source.png"
    source.write_bytes(image("cover"))
    for action in (
        lambda: image_cache.get_cached_cover_path(uid),
        lambda: image_cache.save_local_cover_image(uid, source),
        lambda: image_cache.save_cover_image_bytes(uid, image("cover")),
        lambda: image_cache.invalidate_cover_image(uid),
        lambda: image_cache.fetch_cover_image_async(uid, None, lambda _: None),
    ):
        with pytest.raises(ValueError):
            action()
    assert not config.image_cache_dir.exists()


def test_format_replacement_removes_stale_cover_and_reads_canonical_uuid(tmp_path):
    uid = str(uuid4())
    old_bytes = jpeg_image("old")
    old = image_cache.save_cover_image_bytes(uid, old_bytes, ".jpg")
    assert old.suffix == ".jpg"
    source = tmp_path / "chosen.png"
    source.write_bytes(image("new"))
    path = image_cache.save_local_cover_image(uid.upper(), source)
    assert not old.exists()
    assert path == image_cache.get_cached_cover_path(uid)
    assert path.read_bytes() == image("new")
    assert image_cache.invalidate_cover_image(uid) == 1
    assert image_cache.invalidate_cover_image(uid) == 0


@pytest.mark.parametrize("failure", [errno.ENOSPC, errno.EACCES])
def test_atomic_replace_failure_preserves_prior_cover(tmp_path, monkeypatch, failure):
    from dunamodmanager.core.utils import fs

    uid = str(uuid4())
    path = image_cache.save_cover_image_bytes(uid, image("old"))

    def fail(*args):
        raise OSError(failure, "injected replace failure")

    monkeypatch.setattr(fs.os, "replace", fail)
    with pytest.raises(OSError) as error:
        image_cache.save_cover_image_bytes(uid, image("new"))
    assert error.value.errno == failure
    assert path.read_bytes() == image("old")
    assert list(config.image_cache_dir.iterdir()) == [path]


def test_failed_metadata_update_restores_previous_formats(tmp_path):
    uid = str(uuid4())
    old = image_cache.save_cover_image_bytes(uid, image("old"), ".jpg")
    source = tmp_path / "selected.png"
    source.write_bytes(image("new"))
    with pytest.raises(PermissionError):
        with image_cache.local_cover_update(uid, source) as path:
            assert path.read_bytes() == image("new")
            raise PermissionError("metadata write denied")
    assert image_cache.get_cached_cover_path(uid) == old
    assert old.read_bytes() == image("old")
    assert list(config.image_cache_dir.iterdir()) == [old]


@pytest.mark.parametrize("url_kind", ["uri", "path"])
def test_explicit_local_references_copy_to_uuid_storage(tmp_path, url_kind):
    source = config.image_cache_dir / "local cover.png"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(image("local"))
    uid = str(uuid4())
    path = fetch(uid, source.as_uri() if url_kind == "uri" else str(source))
    assert path == config.image_cache_dir / f"{uid}.png"
    assert path.read_bytes() == source.read_bytes()


def test_cache_symlink_cannot_escape_for_read_write_delete(tmp_path):
    uid = str(uuid4())
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"untouched")
    config.image_cache_dir.mkdir(parents=True)
    (config.image_cache_dir / f"{uid}.png").symlink_to(outside)
    for action in (
        lambda: image_cache.get_cached_cover_path(uid),
        lambda: image_cache.save_cover_image_bytes(uid, image("new"), ".png"),
        lambda: image_cache.invalidate_cover_image(uid),
    ):
        with pytest.raises(ValueError):
            action()
    assert outside.read_bytes() == b"untouched"


@pytest.mark.parametrize("replacement", [False, True])
def test_invalidation_or_replacement_supersedes_inflight_fetch(monkeypatch, replacement):
    uid = str(uuid4())
    entered, release = threading.Event(), threading.Event()

    class Response:
        status_code = 200

        def iter_content(self, chunk_size):
            yield image("remote")

        def __enter__(self):
            entered.set()
            assert release.wait(timeout=5)
            return self

        def __exit__(self, *args):
            pass

        def raise_for_status(self):
            pass

    monkeypatch.setattr(requests, "get", lambda *args, **kwargs: Response())
    queued = []
    thread = image_cache.fetch_cover_image_async(
        uid,
        "https://example.invalid/cover.png",
        lambda _: None,
        lambda callback, value: queued.append(value),
    )
    assert entered.wait(timeout=5)
    try:
        image_cache.invalidate_cover_image(uid)
        if replacement:
            image_cache.save_cover_image_bytes(uid, image("local"), ".webp")
    finally:
        release.set()
        thread.result(timeout=5)
    assert thread.done()
    if replacement:
        assert queued[0].read_bytes() == image("local")
    else:
        assert queued == [None]
        assert image_cache.get_cached_cover_path(uid) is None


def test_failed_fetch_and_empty_local_image_do_not_create_cover(tmp_path, monkeypatch):
    uid = str(uuid4())
    monkeypatch.setattr(
        requests,
        "get",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            requests.ConnectionError("dropped connection")
        ),
    )
    assert fetch(uid, "https://example.invalid/cover.png") is None
    source = tmp_path / "empty.png"
    source.touch()
    with pytest.raises(ValueError):
        image_cache.save_local_cover_image(uid, source)
    assert image_cache.get_cached_cover_path(uid) is None


def test_archive_icon_uses_same_parent_cache_and_is_sweepable(isolated_db, tmp_path):
    db = isolated_db
    uid = parent(db, source=ModSourceType.THUNDERSTORE, raw="owner/package")
    archive = tmp_path / "package.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("icon.png", image("icon"))
    path = ThunderstoreModService.extract_icon_from_archive(archive, uid)
    assert path == image_cache.get_cached_cover_path(uid)
    assert path.read_bytes() == image("icon")
    db.delete_mod("test_game", uid)
    assert cleanup.cleanup_orphaned_image_cache(db) == 1
    assert not path.exists()
    assert db.identities.get(uid) is not None


def test_orphan_sweep_uses_uuid_schema_and_preserves_local_and_archive_owners(isolated_db):
    db = isolated_db
    meta_uid = parent(db)
    local_uid = local_mod_identity(db, "test_game").mod_uid
    archive_uid = local_mod_identity(db, "other_game").mod_uid
    db.save_local_file("test_game", local_uid, "local.zip", ModStatus.ENABLED)
    db.save_downloaded_archive("other_game", archive_uid, "1", "download.zip", 1, "hash")
    orphan = local_mod_identity(db, "test_game").mod_uid
    for uid in (meta_uid, local_uid, archive_uid, orphan):
        image_cache.save_cover_image_bytes(uid, image("cover"))
    legacy = config.image_cache_dir / "100.jpg"
    legacy.write_bytes(b"legacy")
    games = config.image_cache_dir / "games"
    games.mkdir()
    (games / "test_game.png").write_bytes(b"game cover")
    assert cleanup.cleanup_orphaned_image_cache(db) == 1
    assert all(image_cache.get_cached_cover_path(uid) for uid in (meta_uid, local_uid, archive_uid))
    assert image_cache.get_cached_cover_path(orphan) is None
    assert legacy.exists() and (games / "test_game.png").exists()


def test_queue_purges_uuid_children_and_only_its_cover(isolated_db):
    db = isolated_db
    uid, other = parent(db), parent(db, game="other_game")
    target = image_cache.save_cover_image_bytes(uid, image("target"))
    sibling = image_cache.save_cover_image_bytes(other, image("sibling"))
    item = db.enqueue_cleanup("test_game", "mod_deletion", {}, mod_uid=uid)
    result = cleanup.process_cleanup_queue(db)
    assert result["processed"] == 1 and result["failed"] == 0
    assert result["db_records_purged"] > 0
    assert db.get_cleanup_item(item) is None
    assert not target.exists() and sibling.read_bytes() == image("sibling")
    assert db.identities.get(uid) is not None
    assert db.get_mod_metadata("test_game", uid) is None


def test_deferred_parent_deletion_preserves_surviving_file_and_cache(isolated_db):
    db = isolated_db
    uid = parent(db)
    db.save_local_file("test_game", uid, "survivor.zip", ModStatus.ENABLED)
    path = image_cache.save_cover_image_bytes(uid, image("shared"))
    db.enqueue_cleanup("test_game", "mod_deletion", {}, mod_uid=uid)
    assert cleanup.process_cleanup_queue(db)["processed"] == 1
    assert path.read_bytes() == image("shared")
    assert db.get_mod_metadata("test_game", uid) is not None


def test_file_cleanup_does_not_purge_parent_or_another_parents_row(isolated_db):
    db = isolated_db
    uid, other = parent(db), parent(db, raw="200")
    db.save_local_file("test_game", uid, "first.zip", ModStatus.DISABLED)
    db.save_local_file("test_game", other, "other.zip", ModStatus.ENABLED)
    path = image_cache.save_cover_image_bytes(uid, image("cover"))
    for name in ("first.zip", "other.zip"):
        db.enqueue_cleanup("test_game", "file_deletion", {"file_name": name}, mod_uid=uid)
    result = cleanup.process_cleanup_queue(db)
    assert result["processed"] == 2 and result["failed"] == 0
    assert path.read_bytes() == image("cover")
    with db.get_connection() as conn:
        rows = conn.execute(
            "SELECT mod_uid, file_name FROM local_files ORDER BY file_name"
        ).fetchall()
    # Legacy file_deletion without paths_removed or generation proof preserves live rows.
    assert [(row["mod_uid"], row["file_name"]) for row in rows] == [
        (uid, "first.zip"),
        (other, "other.zip"),
    ]


def test_cover_delete_failure_keeps_queue_failed_and_records(isolated_db, monkeypatch):
    db = isolated_db
    uid = parent(db)
    path = image_cache.save_cover_image_bytes(uid, image("cover"))
    item = db.enqueue_cleanup("test_game", "mod_deletion", {}, mod_uid=uid)
    original = Path.unlink

    def fail(target, *args, **kwargs):
        if target == path:
            raise PermissionError(errno.EACCES, "cover deletion denied")
        return original(target, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail)
    result = cleanup.process_cleanup_queue(db)
    assert result["failed"] == 1 and result["processed"] == 0
    assert db.get_cleanup_item(item)["status"] == "failed"
    assert path.exists() and db.get_mod_metadata("test_game", uid) is not None


def test_wrong_game_dynamic_queue_record_cannot_delete_cover(isolated_db):
    db = isolated_db
    uid = parent(db)
    path = image_cache.save_cover_image_bytes(uid, image("cover"))
    item_id = db.enqueue_cleanup("test_game", "mod_deletion", {}, mod_uid=uid)
    with db.get_connection() as conn:
        conn.execute("UPDATE cleanup_queue SET game_id = ? WHERE id = ?", ("other_game", item_id))
    result = cleanup.process_cleanup_queue(db)
    assert result["failed"] == 1
    assert db.get_cleanup_item(item_id)["status"] == "failed"
    assert path.read_bytes() == image("cover")


def test_failed_format_cleanup_rolls_back_new_cover(monkeypatch):
    uid = str(uuid4())
    old_bytes = jpeg_image("old")
    previous = image_cache.save_cover_image_bytes(uid, old_bytes, ".jpg")
    assert previous.suffix == ".jpg"
    unlink = Path.unlink

    def fail(path, *args, **kwargs):
        if path == previous:
            raise PermissionError("old format deletion denied")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail)
    with pytest.raises(PermissionError):
        image_cache.save_cover_image_bytes(uid, image("new"), ".png")
    assert image_cache.get_cached_cover_path(uid) == previous
    assert previous.read_bytes() == old_bytes
    assert list(config.image_cache_dir.iterdir()) == [previous]


def test_file_cleanup_preserves_archive_reassigned_to_another_parent(isolated_db):
    db = isolated_db
    uid, other = parent(db), parent(db, raw="200")
    db.save_local_file("test_game", other, "reused.zip", ModStatus.ENABLED)
    path = config.downloads_dir / "reused.zip"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"new parent archive")
    db.enqueue_cleanup(
        "test_game",
        "file_deletion",
        {"file_name": path.name, "archive_paths": [str(path)]},
        mod_uid=uid,
    )
    assert cleanup.process_cleanup_queue(db)["processed"] == 1
    assert path.read_bytes() == b"new parent archive"


def test_metadata_failure_removes_new_cover_when_none_existed(tmp_path):
    uid = str(uuid4())
    source = tmp_path / "chosen.png"
    source.write_bytes(image("new"))
    with pytest.raises(PermissionError):
        with image_cache.local_cover_update(uid, source):
            raise PermissionError("metadata save denied")
    assert image_cache.get_cached_cover_path(uid) is None


@pytest.mark.parametrize("payload", ["{broken", "[]", "null"])
def test_corrupt_queue_payload_cannot_default_into_parent_purge(isolated_db, payload):
    db = isolated_db
    uid = parent(db)
    cover = image_cache.save_cover_image_bytes(uid, image("keep"))
    item = db.enqueue_cleanup("test_game", "mod_deletion", {}, mod_uid=uid)
    with db.get_connection() as conn:
        conn.execute("UPDATE cleanup_queue SET payload = ? WHERE id = ?", (payload, item))
    result = cleanup.process_cleanup_queue(db)
    assert result["processed"] == 0
    assert db.get_cleanup_item(item)["status"] == "failed"
    assert cover.read_bytes() == image("keep")
    assert db.get_mod_metadata("test_game", uid) is not None


def test_full_pipeline_uses_current_schema_without_deleting_permanent_identities(isolated_db):
    db = isolated_db
    live, orphan = parent(db), local_mod_identity(db, "test_game").mod_uid
    image_cache.save_cover_image_bytes(live, image("live"))
    image_cache.save_cover_image_bytes(orphan, image("orphan"))
    result = cleanup.run_deferred_cleanup_pipeline(db)
    assert result["orphaned_images_removed"] == 1
    assert image_cache.get_cached_cover_path(live).read_bytes() == image("live")
    assert image_cache.get_cached_cover_path(orphan) is None
    assert db.identities.get(live) is not None and db.identities.get(orphan) is not None


def test_cache_hit_filesystem_work_runs_off_calling_thread(monkeypatch):
    uid = str(uuid4())
    cover = image_cache.save_cover_image_bytes(uid, image("cached"))
    lookup = image_cache.get_cached_cover_path
    calling_thread = threading.get_ident()
    lookups = []

    def checked(mod_uid):
        assert threading.get_ident() != calling_thread
        lookups.append(mod_uid)
        return lookup(mod_uid)

    monkeypatch.setattr(image_cache, "get_cached_cover_path", checked)
    assert fetch(uid, None) == cover
    assert lookups == [uid]


@pytest.mark.parametrize("kind", ["path", "uri"])
def test_provider_local_path_cannot_read_outside_cache(tmp_path, kind):
    source = tmp_path / "private.png"
    source.write_bytes(image("private"))
    uid = str(uuid4())
    assert fetch(uid, str(source) if kind == "path" else source.as_uri()) is None
    assert image_cache.get_cached_cover_path(uid) is None
    assert source.read_bytes() == image("private")


def test_rejected_replacements_preserve_previous_cover(tmp_path, monkeypatch):
    uid = str(uuid4())
    old = image_cache.save_cover_image_bytes(uid, image("old"))
    source = tmp_path / "invalid.png"
    source.write_bytes(b"not an image")
    with pytest.raises(ValueError):
        image_cache.save_local_cover_image(uid, source)
    monkeypatch.setattr(image_cache, "MAX_COVER_BYTES", len(image("old")) - 1)
    with pytest.raises(ValueError):
        image_cache.save_cover_image_bytes(uid, image("new"))
    assert old.read_bytes() == image("old")


def test_image_dimensions_checked_before_decoding(monkeypatch):
    from gi.repository import GdkPixbuf

    monkeypatch.setattr(image_cache, "MAX_COVER_PIXELS", 0)
    monkeypatch.setattr(GdkPixbuf.Pixbuf, "new_from_file", lambda *_: pytest.fail("decoded"))
    assert not image_cache.is_valid_image(image("large"))


def test_remote_stream_budget_and_redirects(monkeypatch):
    uid = str(uuid4())
    calls = []

    class Response:
        status_code = 302
        headers = {"Location": "/next"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def raise_for_status(self):
            pass

        def iter_content(self, chunk_size):
            yield b"a" * 9
            pytest.fail("read past the byte budget")

    def request(url, **kwargs):
        calls.append(url)
        return Response()

    monkeypatch.setattr(requests, "get", request)
    monkeypatch.setattr(image_cache, "MAX_COVER_REDIRECTS", 1)
    assert fetch(uid, "https://example.invalid/start") is None
    assert len(calls) == 2
    Response.status_code = 200
    monkeypatch.setattr(image_cache, "MAX_COVER_BYTES", 8)
    assert fetch(uid, "https://example.invalid/start") is None
    assert image_cache.get_cached_cover_path(uid) is None


def test_unreadable_legacy_cover_is_preserved_when_replacement_fails(monkeypatch):
    uid = str(uuid4())
    config.image_cache_dir.mkdir(parents=True, exist_ok=True)
    legacy = config.image_cache_dir / f"{uid}.png"
    legacy.write_bytes(image("old"))
    monkeypatch.setattr(image_cache, "is_valid_image", lambda _: False)
    assert fetch(uid, "https://example.invalid/cover.png") is None
    assert legacy.read_bytes() == image("old")


def test_oversized_legacy_cover_can_be_replaced_and_restored_on_rollback(tmp_path, monkeypatch):
    uid = str(uuid4())
    replacement = image("small")
    oversized_legacy = replacement + b"\x00" * 64
    config.image_cache_dir.mkdir(parents=True, exist_ok=True)
    legacy = config.image_cache_dir / f"{uid}.png"
    legacy.write_bytes(oversized_legacy)

    monkeypatch.setattr(image_cache, "MAX_COVER_BYTES", len(replacement) + 8)
    source = tmp_path / "chosen.png"
    source.write_bytes(replacement)

    with pytest.raises(RuntimeError):
        with image_cache.local_cover_update(uid, source) as updated:
            assert updated.read_bytes() == replacement
            raise RuntimeError("metadata write failed")
    assert legacy.read_bytes() == oversized_legacy

    replaced = image_cache.save_cover_image_bytes(uid, replacement, ".png")
    assert replaced == legacy
    assert replaced.read_bytes() == replacement


def test_unsupported_signature_rejected_before_native_header_probe(monkeypatch):
    from gi.repository import GdkPixbuf

    monkeypatch.setattr(
        GdkPixbuf.Pixbuf, "get_file_info", lambda *_: pytest.fail("probed unsupported header")
    )
    assert not image_cache.is_valid_image(b'<svg xmlns="http://www.w3.org/2000/svg"></svg>')


def test_remote_cover_url_sanitization_drops_local_references(isolated_db, tmp_path):
    db = isolated_db
    assert (
        image_cache.sanitize_remote_cover_url("https://cdn.example.invalid/cover.png")
        == "https://cdn.example.invalid/cover.png"
    )
    for bad in ("file:///etc/passwd", str(tmp_path / "local.png"), "ftp://example.invalid/a.png"):
        assert image_cache.sanitize_remote_cover_url(bad) is None

    service = ThunderstoreModService(db)
    summary = service.summary_from_package_listing(
        {
            "owner": "Author",
            "name": "Pkg",
            "full_name": "Author-Pkg",
            "is_deprecated": False,
            "has_nsfw_content": False,
            "categories": [],
            "versions": [
                {
                    "name": "Pkg",
                    "full_name": "Author-Pkg-1.0.0",
                    "version_number": "1.0.0",
                    "download_url": "https://gcdn.thunderstore.io/live/repository/packages/Author-Pkg-1.0.0.zip",
                    "icon": f"file://{tmp_path / 'sibling.png'}",
                    "description": "Package summary",
                    "dependencies": [],
                    "date_created": "2026-12-01T00:00:00Z",
                }
            ],
        },
        community="test_game",
    )
    assert summary.picture_url is None
