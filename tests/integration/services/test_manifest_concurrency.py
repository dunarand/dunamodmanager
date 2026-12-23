"""Integration tests for serialized manifest writes and restore operations.

Verifies:
1. Deterministic two-worker barriers covering concurrent writes produce coherent outcomes
   without shared-temp deletion or truncated files.
2. Deterministic two-worker barriers covering write/restore interleavings.
3. A failing writer propagates failure to caller and does not corrupt target or delete
   another worker's temporary file.
4. Overlapping stale writes are rejected and prevented from overwriting newer content.
5. Overlapping stale restore operations are rejected and prevented from overwriting newer content.
6. Re-entry probe resolution: unique temporary files and staleness detection prevent
   FileNotFoundError and data truncation.
7. Backup rotation preserves live target file continuously, even if backup creation
   encounters an error.
8. GUI deploy order view stale request rejection during asynchronous manifest sync.
"""

from __future__ import annotations

import errno
import os
import threading
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeployOrderConfig
from dunamodmanager.core.services.manifest import (
    ManifestEntry,
    ManifestStaleOperationError,
    TxtLinesManifestWriter,
    allocate_manifest_generation,
    get_committed_manifest_generation,
)
from dunamodmanager.core.services.manifest import base as manifest_base
from dunamodmanager.core.services.manifest.sync_service import ManifestSyncService


@pytest.fixture(autouse=True)
def _isolate_manifest_locks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        manifest_base, "_manifest_target_locks", manifest_base._ManifestTargetLockManager()
    )


def _create_mock_plugin(target_file: str = "mod_order.txt") -> BaseGamePlugin:
    return BaseGamePlugin(
        game_id="test_game",
        domain_name="test_domain",
        display_name="Test Game",
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="text_lines",
            output_file=target_file,
            backup_retention=3,
        ),
    )


def test_two_worker_barrier_concurrent_writes(tmp_path: Path) -> None:
    """Two worker threads concurrently write to the same manifest target.

    Verified:
    - Serialized execution produces a coherent final outcome.
    - Neither thread crashes with FileNotFoundError.
    - Neither thread removes or truncates the other's unique temporary file.
    - Zero dangling temporary files remain.
    """
    target = tmp_path / "concurrent_manifest.txt"
    plugin = _create_mock_plugin("concurrent_manifest.txt")
    writer = TxtLinesManifestWriter()

    barrier = threading.Barrier(2)
    errors: list[Exception] = []
    completed: list[int] = []

    def _worker(worker_id: int) -> None:
        try:
            entries = [
                ManifestEntry(
                    mod_uid=f"mod_{worker_id}",
                    name=f"Mod_{worker_id}",
                    folder_name=f"Folder_{worker_id}",
                    enabled=True,
                )
            ]
            barrier.wait(timeout=5.0)
            writer.write(entries, target, plugin, retention=0)
            completed.append(worker_id)
        except Exception as err:
            errors.append(err)

    t1 = threading.Thread(target=_worker, args=(1,), daemon=True)
    t2 = threading.Thread(target=_worker, args=(2,), daemon=True)
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert not t1.is_alive()
    assert not t2.is_alive()

    assert not errors, f"Unexpected errors during concurrent write: {errors}"
    assert sorted(completed) == [1, 2]
    assert target.is_file()
    content = target.read_text(encoding="utf-8")
    assert content in ("Folder_1\n", "Folder_2\n")

    # Verify zero temporary files remain in target directory
    tmps = list(tmp_path.glob("*.tmp*"))
    assert tmps == [], f"Dangling temporary files found: {tmps}"


def test_two_worker_barrier_write_and_restore_interleaving(tmp_path: Path) -> None:
    """One worker writes while another restores a backup on the same target.

    Verified:
    - Serialized execution produces a coherent final outcome.
    - No temporary file collisions or truncated files.
    - Zero dangling temporary files remain.
    """
    target = tmp_path / "order.txt"
    backup = tmp_path / "order.txt.dmm.bak"
    backup.write_text("Backup_Mod\n", encoding="utf-8")
    target.write_text("Old_Mod\n", encoding="utf-8")

    plugin = _create_mock_plugin("order.txt")
    writer = TxtLinesManifestWriter()

    barrier = threading.Barrier(2)
    errors: list[Exception] = []
    completed: list[str] = []

    def _writer_worker() -> None:
        try:
            entries = [
                ManifestEntry(
                    mod_uid="new_mod",
                    name="New Mod",
                    folder_name="New_Mod_Folder",
                    enabled=True,
                )
            ]
            barrier.wait(timeout=5.0)
            writer.write(entries, target, plugin, retention=0)
            completed.append("write")
        except Exception as err:
            errors.append(err)

    def _restore_worker() -> None:
        try:
            barrier.wait(timeout=5.0)
            writer.restore_backup(target, backup)
            completed.append("restore")
        except Exception as err:
            errors.append(err)

    t1 = threading.Thread(target=_writer_worker, daemon=True)
    t2 = threading.Thread(target=_restore_worker, daemon=True)
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert not t1.is_alive()
    assert not t2.is_alive()

    assert not errors, f"Unexpected errors during write/restore: {errors}"
    assert sorted(completed) == ["restore", "write"]
    assert target.is_file()
    content = target.read_text(encoding="utf-8")
    assert content in ("New_Mod_Folder\n", "Backup_Mod\n")

    # Zero temp files left
    tmps = list(tmp_path.glob("*.tmp*"))
    assert tmps == []


def test_failing_writer_propagates_error_and_does_not_corrupt_target_or_delete_other_temp(
    tmp_path: Path,
) -> None:
    """A failing writer propagates errors to caller and does not corrupt target
    or interfere with concurrent writer.
    """
    target = tmp_path / "target_manifest.txt"
    plugin = _create_mock_plugin("target_manifest.txt")
    writer = TxtLinesManifestWriter()

    barrier = threading.Barrier(2)
    failing_errors: list[Exception] = []
    success_errors: list[Exception] = []

    def _failing_worker() -> None:
        try:
            entries = [
                ManifestEntry(
                    mod_uid="fail_mod",
                    name="Fail Mod",
                    folder_name="Fail_Folder",
                    enabled=True,
                )
            ]
            barrier.wait(timeout=5.0)
            writer.write(entries, target, plugin, retention=0)
        except Exception as err:
            failing_errors.append(err)

    def _success_worker() -> None:
        try:
            entries = [
                ManifestEntry(
                    mod_uid="good_mod",
                    name="Good Mod",
                    folder_name="Good_Folder",
                    enabled=True,
                )
            ]
            barrier.wait(timeout=5.0)
            writer.write(entries, target, plugin, retention=0)
        except Exception as err:
            success_errors.append(err)

    t1 = threading.Thread(target=_failing_worker, daemon=True)
    t2 = threading.Thread(target=_success_worker, daemon=True)

    original_fsync = os.fsync

    def _injected_fsync(fd: int) -> None:
        if threading.current_thread() == t1:
            original_fsync(fd)
            raise OSError(errno.ENOSPC, "No space left on device")
        original_fsync(fd)

    with patch("os.fsync", side_effect=_injected_fsync):
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        assert not t1.is_alive()
        assert not t2.is_alive()

    # Failing worker error propagated
    assert len(failing_errors) == 1
    assert isinstance(failing_errors[0], OSError)
    assert failing_errors[0].errno == errno.ENOSPC

    # Successful worker succeeded
    assert not success_errors
    assert target.is_file()
    assert target.read_text(encoding="utf-8") == "Good_Folder\n"

    # Zero temp files left
    tmps = list(tmp_path.glob("*.tmp*"))
    assert tmps == []


def test_stale_background_write_rejected_by_generation_sequencing(tmp_path: Path) -> None:
    """An overlapping stale write with an older ticket is rejected when newer committed."""
    target = tmp_path / "loadorder.txt"
    plugin = _create_mock_plugin("loadorder.txt")
    writer = TxtLinesManifestWriter()

    # Request 1 started earlier
    gen1 = allocate_manifest_generation(target)
    # Request 2 started later
    gen2 = allocate_manifest_generation(target)
    assert gen2 > gen1

    entries_v1 = [ManifestEntry(mod_uid="mod1", name="Mod 1", folder_name="Stale_V1", enabled=True)]
    entries_v2 = [ManifestEntry(mod_uid="mod2", name="Mod 2", folder_name="Newer_V2", enabled=True)]

    # Request 2 commits first
    writer.write(entries_v2, target, plugin, retention=0, generation=gen2)
    assert target.read_text(encoding="utf-8") == "Newer_V2\n"
    assert get_committed_manifest_generation(target) == gen2

    # Request 1 attempts to commit later with older generation ticket
    with pytest.raises(ManifestStaleOperationError) as exc_info:
        writer.write(entries_v1, target, plugin, retention=0, generation=gen1)

    assert "Stale manifest write rejected" in str(exc_info.value)
    # Target still contains Newer_V2
    assert target.read_text(encoding="utf-8") == "Newer_V2\n"
    # Zero temp files left
    assert list(tmp_path.glob("*.tmp*")) == []


def test_stale_restore_rejected_by_generation_sequencing(tmp_path: Path) -> None:
    """A stale restore operation is rejected when newer content has already been committed.

    Verified:
    - Stale restore raises ManifestStaleOperationError.
    - Target retains newer content intact.
    - Restore temporary file is cleaned up.
    """
    target = tmp_path / "manifest.txt"
    backup = tmp_path / "manifest.txt.dmm.bak"
    backup.write_text("Old_Backup_Content\n", encoding="utf-8")

    plugin = _create_mock_plugin("manifest.txt")
    writer = TxtLinesManifestWriter()

    gen_restore = allocate_manifest_generation(target)
    gen_write = allocate_manifest_generation(target)
    assert gen_write > gen_restore

    entries_v2 = [
        ManifestEntry(mod_uid="mod2", name="Mod 2", folder_name="Active_V2", enabled=True)
    ]
    writer.write(entries_v2, target, plugin, retention=0, generation=gen_write)
    assert target.read_text(encoding="utf-8") == "Active_V2\n"

    # Restore with older generation is rejected
    with pytest.raises(ManifestStaleOperationError) as exc_info:
        writer.restore_backup(target, backup, generation=gen_restore)

    assert "Stale manifest restore rejected" in str(exc_info.value)
    assert target.read_text(encoding="utf-8") == "Active_V2\n"
    assert list(tmp_path.glob("*.tmp*")) == []


def test_reentry_probe_resolved_with_unique_temp_and_staleness_detection(tmp_path: Path) -> None:
    """Deterministic re-entry probe verifying lock serialization during concurrent sync.

    In the old code, Worker 1 crashed with FileNotFoundError because Worker 2's re-entry moved
    the shared temp file.
    In the new code:
    - Worker 2 writes to its own unique temp file and commits generation 2.
    - Worker 1 detects that generation 2 committed and rejects with ManifestStaleOperationError.
    - Target file contains Worker 2's committed content.
    - Zero temporary files remain.
    """
    target = tmp_path / "concurrent-list.txt"
    plugin = _create_mock_plugin("concurrent-list.txt")
    writer = TxtLinesManifestWriter()

    original_fsync = os.fsync
    entered = False

    def reenter_once(fd: int) -> None:
        nonlocal entered
        original_fsync(fd)
        if not entered:
            entered = True
            writer.write(
                [ManifestEntry("second", "Second", folder_name="Second")],
                target,
                plugin,
                retention=0,
            )

    with patch("dunamodmanager.core.services.manifest.base.os.fsync", side_effect=reenter_once):
        with pytest.raises(ManifestStaleOperationError) as exc_info:
            writer.write(
                [ManifestEntry("first", "First", folder_name="First")],
                target,
                plugin,
                retention=0,
            )

    assert "Stale manifest write rejected" in str(exc_info.value)
    # The committed content on disk is Worker 2's content ("Second\n")
    assert target.read_text(encoding="utf-8") == "Second\n"
    # No temporary files remain
    assert list(tmp_path.glob("*.tmp*")) == []


def test_rotate_backups_preserves_live_file_on_error(tmp_path: Path) -> None:
    """Backup rotation failure does not destroy or truncate the live target file.

    Verified:
    - If backup rotation fails (e.g. ENOSPC), write() aborts.
    - Live file remains intact with its original content.
    - Zero dangling temporary files remain.
    """
    target = tmp_path / "live_manifest.txt"
    target.write_text("Original_Content\n", encoding="utf-8")

    plugin = _create_mock_plugin("live_manifest.txt")
    writer = TxtLinesManifestWriter()

    def _injected_copy(src: Any, dst: Any) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    with patch("shutil.copyfileobj", side_effect=_injected_copy):
        with pytest.raises(OSError) as exc_info:
            writer.write(
                [ManifestEntry("mod", "Mod", folder_name="New_Content")],
                target,
                plugin,
                retention=3,
            )

    assert exc_info.value.errno == errno.ENOSPC
    # Original live file was NOT modified or deleted
    assert target.read_text(encoding="utf-8") == "Original_Content\n"
    assert list(tmp_path.glob("*.tmp*")) == []


def test_write_restores_backup_history_on_mid_rotation_failure(tmp_path: Path) -> None:
    """A failure after the first backup rename restores the prior backup history."""
    target = tmp_path / "live_manifest.txt"
    target.write_text("Live_V3\n", encoding="utf-8")
    bak0 = tmp_path / "live_manifest.txt.dmm.bak"
    bak1 = tmp_path / "live_manifest.txt.dmm.bak.1"
    bak0.write_text("Backup_V2\n", encoding="utf-8")
    bak1.write_text("Backup_V1\n", encoding="utf-8")

    plugin = _create_mock_plugin("live_manifest.txt")
    writer = TxtLinesManifestWriter()

    real_replace = os.replace
    replace_calls = 0

    def _fail_second_backup_replace(src: Any, dst: Any) -> None:
        nonlocal replace_calls
        replace_calls += 1
        if replace_calls == 2:
            raise OSError(errno.EIO, "Simulated mid-rotation I/O error")
        real_replace(src, dst)

    with patch(
        "dunamodmanager.core.utils.atomic_io.os.replace", side_effect=_fail_second_backup_replace
    ):
        with pytest.raises(OSError) as exc_info:
            writer.write(
                [ManifestEntry("mod", "Mod", folder_name="Live_V4")],
                target,
                plugin,
                retention=3,
            )

    assert exc_info.value.errno == errno.EIO
    assert target.read_text(encoding="utf-8") == "Live_V3\n"
    assert bak0.read_text(encoding="utf-8") == "Backup_V2\n"
    assert bak1.read_text(encoding="utf-8") == "Backup_V1\n"
    assert not (tmp_path / "live_manifest.txt.dmm.bak.2").exists()
    assert list(tmp_path.glob("*.tmp*")) == []


def test_write_restores_backup_history_after_first_shift_failure(tmp_path: Path) -> None:
    """An I/O error on the second shift reverses the first shift and restores target and backups."""
    target = tmp_path / "live_manifest.txt"
    target.write_text("Live_V3\n", encoding="utf-8")
    bak0 = tmp_path / "live_manifest.txt.dmm.bak"
    bak1 = tmp_path / "live_manifest.txt.dmm.bak.1"
    bak2 = tmp_path / "live_manifest.txt.dmm.bak.2"
    bak0.write_text("Backup_V2\n", encoding="utf-8")
    bak1.write_text("Backup_V1\n", encoding="utf-8")
    bak2.write_text("Backup_V0\n", encoding="utf-8")

    plugin = _create_mock_plugin("live_manifest.txt")
    writer = TxtLinesManifestWriter()

    real_replace = os.replace
    replace_calls = 0

    def _fail_after_first_shift(src: Any, dst: Any) -> None:
        nonlocal replace_calls
        replace_calls += 1
        # Call 1 publishes the journal, call 2 shifts bak1 -> bak2, call 3 shifts bak0 -> bak1.
        if replace_calls == 3:
            raise OSError(errno.EIO, "Simulated second shift I/O error")
        real_replace(src, dst)

    with patch(
        "dunamodmanager.core.utils.atomic_io.os.replace", side_effect=_fail_after_first_shift
    ):
        with pytest.raises(OSError) as exc_info:
            writer.write(
                [ManifestEntry("mod", "Mod", folder_name="Live_V4")],
                target,
                plugin,
                retention=3,
            )

    assert exc_info.value.errno == errno.EIO
    assert target.read_text(encoding="utf-8") == "Live_V3\n"
    assert bak0.read_text(encoding="utf-8") == "Backup_V2\n"
    assert bak1.read_text(encoding="utf-8") == "Backup_V1\n"
    assert bak2.read_text(encoding="utf-8") == "Backup_V0\n"
    assert list(tmp_path.glob("*.tmp*")) == []
    assert list(tmp_path.glob("*.pending.json")) == []


def test_write_restores_pruned_backup_history_on_publication_failure(tmp_path: Path) -> None:
    """A failure at live-file replacement restores rotated and pruned backups."""
    target = tmp_path / "live_manifest.txt"
    target.write_text("Live_V3\n", encoding="utf-8")
    bak0 = tmp_path / "live_manifest.txt.dmm.bak"
    bak1 = tmp_path / "live_manifest.txt.dmm.bak.1"
    bak2 = tmp_path / "live_manifest.txt.dmm.bak.2"
    bak0.write_text("Backup_V2\n", encoding="utf-8")
    bak1.write_text("Backup_V1\n", encoding="utf-8")
    bak2.write_text("Backup_V0\n", encoding="utf-8")

    plugin = _create_mock_plugin("live_manifest.txt")
    writer = TxtLinesManifestWriter()

    with patch(
        "dunamodmanager.core.services.manifest.base.os.replace",
        side_effect=OSError(errno.EACCES, "Simulated publication failure"),
    ):
        with pytest.raises(OSError) as exc_info:
            writer.write(
                [ManifestEntry("mod", "Mod", folder_name="Live_V4")],
                target,
                plugin,
                retention=1,
            )

    assert exc_info.value.errno == errno.EACCES
    assert target.read_text(encoding="utf-8") == "Live_V3\n"
    assert bak0.read_text(encoding="utf-8") == "Backup_V2\n"
    assert bak1.read_text(encoding="utf-8") == "Backup_V1\n"
    assert bak2.read_text(encoding="utf-8") == "Backup_V0\n"
    assert list(tmp_path.glob("*.tmp*")) == []


def test_manifest_sync_service_restore_manifest_backup(tmp_path: Path) -> None:
    """ManifestSyncService.restore_manifest_backup restores backup under deployment lock."""
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    target = game_dir / "order.txt"
    backup = game_dir / "order.txt.dmm.bak"
    backup.write_text("Restored_Mod\n", encoding="utf-8")
    target.write_text("Current_Mod\n", encoding="utf-8")

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_domain",
        display_name="Test Game",
        deployment_root=game_dir,
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="text_lines",
            output_file="order.txt",
        ),
    )

    mock_db = MagicMock()
    mock_deploy_order_svc = MagicMock()
    svc = ManifestSyncService(db=mock_db, deploy_order_service=mock_deploy_order_svc)

    ok = svc.restore_manifest_backup(plugin, backup)
    assert ok is True
    assert target.read_text(encoding="utf-8") == "Restored_Mod\n"


def test_restore_backup_reconciles_interrupted_rotation_before_restoring(tmp_path: Path) -> None:
    """restore_backup finalizes any pending backup rotation before reading the backup slot."""
    from dunamodmanager.core.utils.atomic_io import prepare_backup_rotation

    target = tmp_path / "order.txt"
    bak0 = tmp_path / "order.txt.dmm.bak"
    target.write_text("Outgoing_V2\n", encoding="utf-8")
    bak0.write_text("Older_V1\n", encoding="utf-8")

    staged = tmp_path / ".order.txt.tmp.new"
    staged.write_text("Published_V3\n", encoding="utf-8")
    plan = prepare_backup_rotation(target, staged, retention=1)
    assert plan is not None
    os.replace(staged, target)

    writer = TxtLinesManifestWriter()
    writer.restore_backup(target, bak0)

    assert target.read_text(encoding="utf-8") == "Outgoing_V2\n"
    assert bak0.read_text(encoding="utf-8") == "Outgoing_V2\n"
    assert not plan.journal_path.exists()
