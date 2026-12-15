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
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    atomic_write_yaml,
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
