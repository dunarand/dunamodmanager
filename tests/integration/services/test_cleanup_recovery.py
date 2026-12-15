"""Persistent cleanup recovery and worker ownership boundaries."""

import errno
import selectors
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from dunamodmanager.core import cleanup
from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager

_WORKER = """
import os
import sys
from pathlib import Path
from dunamodmanager.core import cleanup
from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager

db = DatabaseManager(Path(sys.argv[1]))
config.staging_root = Path(sys.argv[2])
boundary = sys.argv[3]
original_safe = cleanup.is_safe_cleanup_path
checks = 0

def check(path, allowed_roots=None):
    global checks
    checks += 1
    if boundary == 'claimed' or (boundary == 'partial' and checks == 2):
        os._exit(73)
    if boundary == 'live':
        print('claimed', flush=True)
        sys.stdin.readline()
    return original_safe(path, allowed_roots)

cleanup.is_safe_cleanup_path = check
if boundary == 'deleted':
    db.delete_cleanup_item = lambda item_id: os._exit(73)
cleanup.process_cleanup_queue(db)
"""


@pytest.fixture
def queued_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request):
    db = DatabaseManager(tmp_path / "cleanup.sqlite")
    request.addfinalizer(db.close)
    root = tmp_path / "staging"
    root.mkdir()
    monkeypatch.setattr(config, "staging_root", root)
    paths = [root / "obsolete-a", root / "obsolete-b"]
    for path in paths:
        path.mkdir()
        (path / "payload.bin").write_bytes(b"obsolete")
    item_id = db.enqueue_cleanup("test_game", "path_deletion", {"paths": list(map(str, paths))})
    return db, root, paths, item_id


@pytest.mark.parametrize("boundary,remaining", [("claimed", 2), ("partial", 1), ("deleted", 0)])
def test_cleanup_resumes_after_process_exit(boundary: str, remaining: int, request, queued_paths):
    db, root, paths, item_id = queued_paths
    result = subprocess.run(
        [sys.executable, "-c", _WORKER, str(db.db_path), str(root), boundary],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 73, result.stderr
    restarted_db = DatabaseManager(db.db_path)
    request.addfinalizer(restarted_db.close)
    item = restarted_db.get_cleanup_item(item_id)
    assert item is not None and item["status"] == "processing"
    assert sum(path.exists() for path in paths) == remaining

    stats = cleanup.process_cleanup_queue(restarted_db)

    assert stats["processed"] == 1 and stats["failed"] == 0
    assert stats["dirs_deleted"] == remaining
    assert not any(path.exists() for path in paths)
    assert restarted_db.get_cleanup_item(item_id) is None
    assert cleanup.process_cleanup_queue(restarted_db)["processed"] == 0


@pytest.mark.parametrize("use_alias", [False, True])
def test_cleanup_does_not_reclaim_live_process(tmp_path: Path, use_alias: bool, queued_paths):
    db, root, paths, item_id = queued_paths
    competing_path = db.db_path
    if use_alias:
        competing_path = tmp_path / "database-alias.db"
        competing_path.symlink_to(db.db_path)
    worker = subprocess.Popen(
        [sys.executable, "-c", _WORKER, str(db.db_path), str(root), "live"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert worker.stdout is not None
        with selectors.DefaultSelector() as selector:
            selector.register(worker.stdout, selectors.EVENT_READ)
            assert selector.select(timeout=20), "Cleanup worker did not reach its claim"
        assert worker.stdout.readline().strip() == "claimed"

        with closing(DatabaseManager(competing_path)) as reopened:
            stats = cleanup.process_cleanup_queue(reopened)

        assert stats["processed"] == 0 and stats["failed"] == 0
        assert all(path.exists() for path in paths)
        item = db.get_cleanup_item(item_id)
        assert item is not None and item["status"] == "processing"
        _, stderr = worker.communicate(input="continue\ncontinue\n", timeout=20)
        assert worker.returncode == 0, stderr
        assert not any(path.exists() for path in paths)
        assert db.get_cleanup_item(item_id) is None
    finally:
        if worker.poll() is None:
            worker.kill()
        worker.communicate(timeout=20)


def test_cleanup_does_not_reclaim_live_thread(monkeypatch: pytest.MonkeyPatch, queued_paths):
    db, _, paths, item_id = queued_paths
    claimed = threading.Event()
    release = threading.Event()
    original_safe = cleanup.is_safe_cleanup_path

    def check(path, allowed_roots=None):
        claimed.set()
        assert release.wait(timeout=20)
        return original_safe(path, allowed_roots)

    monkeypatch.setattr(cleanup, "is_safe_cleanup_path", check)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(cleanup.process_cleanup_queue, db)
        try:
            assert claimed.wait(timeout=20)
            with closing(DatabaseManager(db.db_path)) as reopened:
                second = workers.submit(cleanup.process_cleanup_queue, reopened)
                assert second.result(timeout=10)["processed"] == 0
            item = db.get_cleanup_item(item_id)
            assert item is not None and item["status"] == "processing"
            assert all(path.exists() for path in paths)
        finally:
            release.set()
        assert first.result(timeout=20)["processed"] == 1
    assert db.get_cleanup_item(item_id) is None


@pytest.mark.parametrize("error_code", [errno.EACCES, errno.ENOSPC])
def test_recovered_cleanup_retains_deletion_failure(
    monkeypatch: pytest.MonkeyPatch, error_code: int, queued_paths
):
    db, _, paths, item_id = queued_paths
    db.mark_cleanup_status(item_id, "processing")

    def denied(path):
        raise OSError(error_code, "Deletion failed", str(path))

    with monkeypatch.context() as patch:
        patch.setattr(cleanup.shutil, "rmtree", denied)
        with closing(DatabaseManager(db.db_path)) as reopened:
            stats = cleanup.process_cleanup_queue(reopened)

    assert stats["failed"] == 1 and stats["processed"] == 0
    assert all(path.exists() for path in paths)
    item = db.get_cleanup_item(item_id)
    assert item is not None and item["status"] == "failed"
    assert "Deletion failed" in item["error_message"]
    assert cleanup.process_cleanup_queue(db)["processed"] == 0
    assert all(path.exists() for path in paths)


def test_cleanup_recovery_failure_releases_worker_ownership(
    monkeypatch: pytest.MonkeyPatch, queued_paths
):
    db, _, paths, item_id = queued_paths
    db.mark_cleanup_status(item_id, "processing")

    def fail_recovery():
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(db.cleanup, "recover_interrupted_cleanups", fail_recovery)
        with pytest.raises(sqlite3.OperationalError):
            cleanup.process_cleanup_queue(db)

    assert all(path.exists() for path in paths)
    item = db.get_cleanup_item(item_id)
    assert item is not None and item["status"] == "processing"
    with closing(DatabaseManager(db.db_path)) as reopened:
        assert cleanup.process_cleanup_queue(reopened)["processed"] == 1
    assert not any(path.exists() for path in paths)


def test_cleanup_lock_failure_preserves_claim(monkeypatch: pytest.MonkeyPatch, queued_paths):
    db, _, paths, item_id = queued_paths
    db.mark_cleanup_status(item_id, "processing")

    def denied(*args):
        raise PermissionError(errno.EACCES, "Lock denied")

    with monkeypatch.context() as patch:
        patch.setattr(cleanup.fcntl, "flock", denied)
        with pytest.raises(PermissionError):
            cleanup.process_cleanup_queue(db)

    assert all(path.exists() for path in paths)
    item = db.get_cleanup_item(item_id)
    assert item is not None and item["status"] == "processing"
    assert cleanup.process_cleanup_queue(db)["processed"] == 1


def test_recovered_cleanup_validates_paths_and_payloads(tmp_path: Path, queued_paths):
    db, root, paths, item_id = queued_paths
    outside = tmp_path / "user-file.bin"
    outside.write_bytes(b"user content")
    unsafe_id = db.enqueue_cleanup(
        "test_game", "path_deletion", {"paths": [str(outside), str(root)]}
    )
    malformed_id = db.enqueue_cleanup("test_game", "path_deletion", {})
    for task_id in (item_id, unsafe_id, malformed_id):
        db.mark_cleanup_status(task_id, "processing")
    with db.get_connection() as conn:
        conn.execute("UPDATE cleanup_queue SET payload = '[' WHERE id = ?", (malformed_id,))

    with closing(DatabaseManager(db.db_path)) as reopened:
        stats = cleanup.process_cleanup_queue(reopened, limit=1)

    assert stats["processed"] == 1
    assert not any(path.exists() for path in paths)
    assert db.get_cleanup_item(item_id) is None
    pending = db.get_pending_cleanups()
    assert [item["id"] for item in pending] == [unsafe_id]
    stats = cleanup.process_cleanup_queue(db)
    assert stats["processed"] == 1
    assert root.is_dir()
    assert outside.read_bytes() == b"user content"
    malformed = db.get_cleanup_item(malformed_id)
    assert malformed is not None and malformed["status"] == "failed"
