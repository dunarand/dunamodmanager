"""Unit tests for atomic IO utilities."""

import errno
import json
import os
import stat
from pathlib import Path
from threading import Lock

import pytest
import yaml

from dunamodmanager.core.utils import atomic_write_bytes as package_write_bytes
from dunamodmanager.core.utils.atomic_io import (
    abort_backup_rotation,
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    atomic_write_yaml,
    commit_backup_rotation,
    pending_backup_journal_path,
    prepare_backup_rotation,
    reconcile_file_backups,
    snapshot_file_backups,
)
from dunamodmanager.core.utils.fs import atomic_write_bytes as fs_write_bytes


@pytest.mark.parametrize("writer", [atomic_write_bytes, package_write_bytes, fs_write_bytes])
def test_atomic_bytes_supports_no_clobber_with_lock_and_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writer
) -> None:
    target = tmp_path / "published" / "data"
    lock = Lock()
    original_link = os.link

    def link(source, destination):
        assert lock.locked()
        assert Path(source).name.startswith(".dmm_tmp_")
        return original_link(source, destination)

    monkeypatch.setattr(os, "link", link)
    writer(str(target), b"old", overwrite=False, lock=lock, mode=0o640, fsync=False)
    with pytest.raises(FileExistsError):
        writer(target, b"new", overwrite=False, lock=lock, mode=0o600, fsync=False)

    assert target.read_bytes() == b"old"
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert list(target.parent.iterdir()) == [target]


@pytest.mark.parametrize(
    ("writer", "value"),
    [
        (atomic_write_json, {"key": "value"}),
        (atomic_write_yaml, {"key": "value"}),
        (atomic_write_text, "value"),
        (atomic_write_bytes, b"value"),
    ],
)
def test_atomic_writers_sync_parent_after_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writer, value
) -> None:
    target = tmp_path / "data"
    calls = []

    def sync(fd):
        is_directory = stat.S_ISDIR(os.fstat(fd).st_mode)
        calls.append(is_directory)
        if is_directory:
            assert os.fstat(fd).st_ino == tmp_path.stat().st_ino
            assert target.stat().st_size > 0
            raise OSError(errno.EINVAL, "directory fsync unsupported")
        assert not target.exists()

    monkeypatch.setattr(os, "fsync", sync)
    writer(target, value)
    assert target.is_file()
    assert calls == [False, True]


@pytest.mark.parametrize(("writer", "value"), [(atomic_write_json, {}), (atomic_write_bytes, b"x")])
def test_disabling_durable_write_skips_file_and_directory_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writer, value
) -> None:
    def unexpected_sync(fd):
        pytest.fail(f"Unexpected fsync of descriptor {fd}")

    monkeypatch.setattr(os, "fsync", unexpected_sync)
    target = tmp_path / "data"
    writer(target, value, fsync=False)
    assert target.stat().st_size > 0


def test_atomic_write_json(tmp_path: Path) -> None:
    target = tmp_path / "sub" / "config.json"
    data = {"key": "value", "count": 42}
    atomic_write_json(target, data)

    assert target.is_file()
    with open(target, encoding="utf-8") as f:
        loaded = json.load(f)
    assert loaded == data


def test_atomic_write_yaml(tmp_path: Path) -> None:
    target = tmp_path / "sub" / "config.yaml"
    data = {"name": "test_game", "items": ["a", "b"]}
    atomic_write_yaml(target, data)

    assert target.is_file()
    with open(target, encoding="utf-8") as f:
        loaded = yaml.safe_load(f)
    assert loaded == data


def test_atomic_write_failure_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "broken.json"

    # Make json.dump fail deliberately
    def broken_dump(*args, **kwargs):
        raise RuntimeError("Simulated write failure")

    monkeypatch.setattr(json, "dump", broken_dump)

    with pytest.raises(RuntimeError, match="Simulated write failure"):
        atomic_write_json(target, {"test": 123})

    assert not target.exists()
    # Check that no stray .tmp files remain in directory
    assert list(tmp_path.glob("*.tmp")) == []


def test_atomic_write_mode_0600(tmp_path: Path) -> None:
    """Explicit mode=0o600 enforces private permissions across json, yaml, and text."""
    target_json = tmp_path / "private.json"
    target_yaml = tmp_path / "private.yaml"
    target_txt = tmp_path / "private.txt"

    atomic_write_json(target_json, {"secret": 1}, mode=0o600)
    atomic_write_yaml(target_yaml, {"secret": 2}, mode=0o600)
    atomic_write_text(target_txt, "secret_text", mode=0o600)

    for path in (target_json, target_yaml, target_txt):
        assert path.is_file()
        mode = stat.S_IMODE(path.stat().st_mode)
        assert mode == 0o600, f"Expected 0600 on {path}, got {oct(mode)}"


def test_atomic_write_preserves_existing_on_enospc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Injected ENOSPC failure preserves previous valid file and its restrictive permissions."""
    target = tmp_path / "credentials.json"
    initial_data = {"api_key": "valid_sentinel_key"}
    atomic_write_json(target, initial_data, mode=0o600)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600

    def enospc_dump(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(json, "dump", enospc_dump)

    with pytest.raises(OSError, match="No space left on device"):
        atomic_write_json(target, {"api_key": "corrupted"}, mode=0o600)

    # Prior valid file must remain completely uncorrupted
    assert target.is_file()
    assert json.loads(target.read_text(encoding="utf-8")) == initial_data
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert list(tmp_path.glob("*.tmp")) == []


def test_atomic_write_chmod_failure_propagates_and_preserves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Permission failures during fchmod propagate and leave target untouched."""
    target = tmp_path / "data.json"
    initial_data = {"key": "original"}
    atomic_write_json(target, initial_data, mode=0o600)

    def failing_fchmod(*args, **kwargs):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "fchmod", failing_fchmod)

    with pytest.raises(PermissionError):
        atomic_write_json(target, {"key": "new"}, mode=0o600)

    # Destination unchanged
    assert json.loads(target.read_text(encoding="utf-8")) == initial_data
    assert list(tmp_path.glob("*.tmp")) == []


@pytest.mark.parametrize(
    ("retention", "existing_backups", "expected_backups"),
    [
        (1, {"": b"older\n"}, {"": b"current\n"}),
        (1, {"": b"older\n", ".1": b"oldest\n"}, {"": b"current\n"}),
        (
            2,
            {"": b"prev\n", ".1": b"older\n", ".2": b"oldest\n"},
            {"": b"current\n", ".1": b"prev\n"},
        ),
    ],
)
def test_backup_rotation_prepare_commit_preserves_requested_history(
    tmp_path: Path,
    retention: int,
    existing_backups: dict[str, bytes],
    expected_backups: dict[str, bytes],
) -> None:
    target = tmp_path / "order.txt"
    target.write_bytes(b"current\n")
    for suffix, content in existing_backups.items():
        target.with_name(f"{target.name}.dmm.bak{suffix}").write_bytes(content)

    staged = tmp_path / ".order.txt.tmp.new"
    staged.write_bytes(b"updated\n")

    plan = prepare_backup_rotation(target, staged, retention)
    assert plan is not None
    # Nothing live or backed up has been modified prior to target replacement.
    assert target.read_bytes() == b"current\n"
    for suffix, content in existing_backups.items():
        assert target.with_name(f"{target.name}.dmm.bak{suffix}").read_bytes() == content
    assert pending_backup_journal_path(target).is_file()

    os.replace(staged, target)
    commit_backup_rotation(plan)

    actual_backups = {
        path.name.removeprefix(f"{target.name}.dmm.bak"): path.read_bytes()
        for path in tmp_path.glob(f"{target.name}.dmm.bak*")
    }
    assert target.read_bytes() == b"updated\n"
    assert actual_backups == expected_backups
    assert not pending_backup_journal_path(target).exists()
    assert list(tmp_path.glob("*.tmp*")) == []


def test_backup_rotation_abort_reverses_partial_moves_and_restores_target(
    tmp_path: Path,
) -> None:
    target = tmp_path / "order.txt"
    target.write_bytes(b"current\n")
    bak0 = tmp_path / "order.txt.dmm.bak"
    bak1 = tmp_path / "order.txt.dmm.bak.1"
    bak2 = tmp_path / "order.txt.dmm.bak.2"
    bak0.write_bytes(b"prev\n")
    bak1.write_bytes(b"older\n")
    bak2.write_bytes(b"oldest\n")

    snapshot = snapshot_file_backups(target)
    staged = tmp_path / ".order.txt.tmp.new"
    staged.write_bytes(b"updated\n")

    plan = prepare_backup_rotation(target, staged, retention=3)
    assert plan is not None
    os.replace(staged, target)
    # Simulate partial forward shift (bak1 -> bak2, overwriting oldest).
    os.replace(bak1, bak2)

    abort_backup_rotation(plan, restore_target=True, backup_snapshot=snapshot)

    assert target.read_bytes() == b"current\n"
    assert bak0.read_bytes() == b"prev\n"
    assert bak1.read_bytes() == b"older\n"
    assert bak2.read_bytes() == b"oldest\n"
    assert not pending_backup_journal_path(target).exists()
    assert list(tmp_path.glob("*.tmp*")) == []


@pytest.mark.parametrize(
    "payload",
    [
        "{corrupt-json",
        json.dumps({"version": 99, "target_name": "order.txt"}),
        json.dumps({"version": 1, "target_name": "other.txt"}),
        json.dumps(
            {
                "version": 1,
                "target_name": "order.txt",
                "retention": 1,
                "staged_target": "../escape.tmp",
                "staged_backup": ".order.txt.dmm.bak.tmp.1",
                "prior_target_id": [1, 1],
                "new_target_id": [1, 2],
                "staged_backup_id": [1, 3],
                "moves": [],
                "prune": [],
            }
        ),
        json.dumps(
            {
                "version": 1,
                "target_name": "order.txt",
                "retention": 2,
                "staged_target": ".order.txt.tmp.1",
                "staged_backup": ".order.txt.dmm.bak.tmp.1",
                "prior_target_id": [1, 1],
                "new_target_id": [1, 2],
                "staged_backup_id": [1, 3],
                "moves": [
                    {
                        "src": "order.txt",
                        "dst": "order.txt.dmm.bak.1",
                        "src_dev": 1,
                        "src_ino": 4,
                    }
                ],
                "prune": [],
            }
        ),
    ],
)
def test_reconcile_file_backups_refuses_corrupt_or_invalid_journal(
    tmp_path: Path, payload: str
) -> None:
    target = tmp_path / "order.txt"
    target.write_bytes(b"current\n")
    bak0 = tmp_path / "order.txt.dmm.bak"
    bak0.write_bytes(b"older\n")
    journal = pending_backup_journal_path(target)
    journal.write_text(payload, encoding="utf-8")

    assert reconcile_file_backups(target) is False
    assert target.read_bytes() == b"current\n"
    assert bak0.read_bytes() == b"older\n"
    assert journal.is_file()


def test_reconcile_file_backups_preserves_externally_replaced_target(tmp_path: Path) -> None:
    target = tmp_path / "order.txt"
    target.write_bytes(b"current\n")
    bak0 = tmp_path / "order.txt.dmm.bak"
    bak0.write_bytes(b"older\n")
    staged = tmp_path / ".order.txt.tmp.new"
    staged.write_bytes(b"updated\n")

    plan = prepare_backup_rotation(target, staged, retention=1)
    assert plan is not None
    os.replace(staged, target)

    external = tmp_path / ".external.tmp"
    external.write_bytes(b"external\n")
    os.replace(external, target)

    assert reconcile_file_backups(target) is False
    assert target.read_bytes() == b"external\n"
    assert bak0.read_bytes() == b"older\n"
    assert plan.journal_path.is_file()
    assert plan.staged_backup.is_file()


def test_reconcile_file_backups_cleans_uncommitted_stage_after_external_target_write(
    tmp_path: Path,
) -> None:
    target = tmp_path / "order.txt"
    target.write_bytes(b"current\n")
    bak0 = tmp_path / "order.txt.dmm.bak"
    bak0.write_bytes(b"older\n")
    staged = tmp_path / ".order.txt.tmp.new"
    staged.write_bytes(b"updated\n")

    plan = prepare_backup_rotation(target, staged, retention=1)
    assert plan is not None

    external = tmp_path / ".external.tmp"
    external.write_bytes(b"external\n")
    os.replace(external, target)

    assert reconcile_file_backups(target) is True
    assert target.read_bytes() == b"external\n"
    assert bak0.read_bytes() == b"older\n"
    assert not plan.journal_path.exists()
    assert not plan.staged_target.exists()
    assert not plan.staged_backup.exists()


def test_reconcile_file_backups_commits_identical_content_replacement(tmp_path: Path) -> None:
    target = tmp_path / "order.txt"
    target.write_bytes(b"same\n")
    bak0 = tmp_path / "order.txt.dmm.bak"
    bak0.write_bytes(b"older\n")
    staged = tmp_path / ".order.txt.tmp.new"
    staged.write_bytes(b"same\n")

    plan = prepare_backup_rotation(target, staged, retention=1)
    assert plan is not None
    os.replace(staged, target)

    assert reconcile_file_backups(target) is True
    assert target.read_bytes() == b"same\n"
    assert bak0.read_bytes() == b"same\n"
    assert not plan.journal_path.exists()


def test_abort_backup_rotation_restores_target_and_backups_after_base_backup_publish(
    tmp_path: Path,
) -> None:
    target = tmp_path / "order.txt"
    target.write_bytes(b"current\n")
    bak0 = tmp_path / "order.txt.dmm.bak"
    bak0.write_bytes(b"prev\n")
    bak1 = tmp_path / "order.txt.dmm.bak.1"
    bak1.write_bytes(b"oldest\n")
    bak2 = tmp_path / "order.txt.dmm.bak.2"
    bak2.write_bytes(b"expired\n")
    staged = tmp_path / ".order.txt.tmp.new"
    staged.write_bytes(b"updated\n")

    snapshot = snapshot_file_backups(target)
    plan = prepare_backup_rotation(target, staged, retention=2)
    assert plan is not None
    os.replace(staged, target)

    # Simulate commit_backup_rotation moving forward shifts and base_backup into place
    # before a late prune or journal-unlink failure triggers abort_backup_rotation.
    for move in plan.moves:
        os.replace(tmp_path / move["src"], tmp_path / move["dst"])
    os.replace(plan.staged_backup, bak0)

    abort_backup_rotation(plan, restore_target=True, backup_snapshot=snapshot)

    assert target.read_bytes() == b"current\n"
    assert bak0.read_bytes() == b"prev\n"
    assert bak1.read_bytes() == b"oldest\n"
    assert bak2.read_bytes() == b"expired\n"
    assert not plan.journal_path.exists()
    assert not plan.staged_backup.exists()


def test_abort_backup_rotation_after_base_backup_publish_retention_one(tmp_path: Path) -> None:
    target = tmp_path / "order.txt"
    target.write_bytes(b"current\n")
    bak0 = tmp_path / "order.txt.dmm.bak"
    bak0.write_bytes(b"prev\n")
    staged = tmp_path / ".order.txt.tmp.new"
    staged.write_bytes(b"updated\n")

    snapshot = snapshot_file_backups(target)
    plan = prepare_backup_rotation(target, staged, retention=1)
    assert plan is not None
    os.replace(staged, target)
    os.replace(plan.staged_backup, bak0)

    abort_backup_rotation(plan, restore_target=True, backup_snapshot=snapshot)

    assert target.read_bytes() == b"current\n"
    assert bak0.read_bytes() == b"prev\n"
    assert not plan.journal_path.exists()
