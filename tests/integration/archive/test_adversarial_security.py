"""Adversarial and malicious archive security testing suite.

Tests security boundaries against hostile archive payloads:
- Relative, absolute, and Windows-style path traversal (Zip Slip)
- Symlink containment and circular symlink loop traps
- Zip bomb resource exhaustion (file count & uncompressed size limits)
- Atomic staging rollback guarantees upon extraction errors
"""

from __future__ import annotations

import io
import tarfile
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.archive import (
    _check_rar_limits,
    _check_zip_limits,
    _normalize_extracted_tree,
    _safe_extract_path,
    extract_archive,
)
from dunamodmanager.core.constants.archive import (
    MAX_ARCHIVE_FILES,
    MAX_UNCOMPRESSED_SIZE_BYTES,
)
from dunamodmanager.core.staging import extract_mod_to_staging


def test_zip_slip_relative_traversal_rejection(tmp_path: Path) -> None:
    """Ensure relative path traversal attempting to escape target dir is rejected."""
    target_dir = tmp_path / "staged"
    target_dir.mkdir()

    zip_file = tmp_path / "evil_relative.zip"
    with zipfile.ZipFile(zip_file, "w") as zf:
        zf.writestr("../../evil_escape.sh", "echo 'pwned'")

    with pytest.raises(ValueError, match="Path traversal detected"):
        extract_archive(zip_file, target_dir)

    assert list(target_dir.iterdir()) == []
    assert not (tmp_path / "evil_escape.sh").exists()


def test_zip_slip_absolute_traversal_rejection(tmp_path: Path) -> None:
    """Ensure absolute member paths attempting root escape are rejected before normalization."""
    target_dir = tmp_path / "staged"
    target_dir.mkdir()

    # Rejection before normalization for POSIX and Windows absolute/drive-anchored paths
    for hostile in [
        "/etc/shadow",
        "/../../etc/shadow",
        "\\etc\\shadow",
        "\\Windows\\System32\\calc.exe",
        "\\\\server\\share\\calc.exe",
        "C:\\Windows\\System32\\calc.exe",
        "C:/Windows/System32/calc.exe",
        "c:evil.txt",
    ]:
        with pytest.raises(ValueError, match="Path traversal detected"):
            _safe_extract_path(hostile, target_dir)

    # Full extraction rejection and cleanup verification for ZIP archive with absolute member
    zip_file = tmp_path / "evil_absolute.zip"
    with zipfile.ZipFile(zip_file, "w") as zf:
        zf.writestr("/etc/shadow", b"root:evil:0:0:root:/root:/bin/bash")
        zf.writestr("safe/readme.txt", b"safe readme")

    with pytest.raises(ValueError, match="Path traversal detected"):
        extract_archive(zip_file, target_dir)

    # Verify rollback: no partial extraction files remain in target directory
    assert list(target_dir.iterdir()) == []
    assert not (tmp_path / "shadow").exists()


def test_tar_slip_absolute_traversal_rejection(tmp_path: Path) -> None:
    """Ensure TAR archives with absolute member paths are rejected before normalization."""
    target_dir = tmp_path / "staged_tar"
    target_dir.mkdir()

    tar_path = tmp_path / "evil_absolute.tar"
    with tarfile.open(tar_path, "w") as tf:
        data = b"root:evil:0:0:root:/root:/bin/bash"
        ti = tarfile.TarInfo(name="/etc/shadow")
        ti.size = len(data)
        tf.addfile(ti, io.BytesIO(data))

    with pytest.raises(ValueError, match="Path traversal detected"):
        extract_archive(tar_path, target_dir)

    assert list(target_dir.iterdir()) == []


def test_zip_slip_windows_backslash_traversal_rejection(tmp_path: Path) -> None:
    """Ensure Windows backslash path traversal attempting escape is rejected."""
    target_dir = tmp_path / "staged"
    target_dir.mkdir()

    with pytest.raises(ValueError, match="Path traversal detected"):
        _safe_extract_path("..\\..\\Windows\\System32\\calc.exe", target_dir)


def test_tar_slip_traversal_rejection(tmp_path: Path) -> None:
    """Ensure TAR archives attempting directory traversal are safely rejected."""
    target_dir = tmp_path / "staged"
    target_dir.mkdir()

    tar_path = tmp_path / "evil.tar"
    with tarfile.open(tar_path, "w") as tf:
        data = b"malicious script"
        ti = tarfile.TarInfo(name="../../etc/passwd")
        ti.size = len(data)
        tf.addfile(ti, io.BytesIO(data))

    with pytest.raises(ValueError, match="Path traversal detected"):
        extract_archive(tar_path, target_dir)

    assert list(target_dir.iterdir()) == []
    assert not (tmp_path / "passwd").exists()


def test_extracted_symlink_escape_detection(tmp_path: Path) -> None:
    """Verify extracted tree normalizer rejects symlinks escaping target directory."""
    target_dir = tmp_path / "staged"
    target_dir.mkdir()

    outside_target = tmp_path / "sensitive.txt"
    outside_target.write_text("secret_data")

    # Create a malicious symlink pointing outside the extracted target
    evil_link = target_dir / "evil_link"
    try:
        evil_link.symlink_to(outside_target)
    except OSError:
        pytest.skip("Symlink creation not supported in this environment")

    with pytest.raises(ValueError, match="Path traversal detected"):
        _normalize_extracted_tree(target_dir)


def test_extracted_symlink_infinite_loop_handling(tmp_path: Path) -> None:
    """Verify circular symlinks do not trigger infinite recursion in tree normalizer."""
    target_dir = tmp_path / "staged"
    target_dir.mkdir()

    link_a = target_dir / "link_a"
    link_b = target_dir / "link_b"

    try:
        link_a.symlink_to(link_b)
        link_b.symlink_to(link_a)
    except OSError:
        pytest.skip("Symlink creation not supported in this environment")

    # Tree normalizer handles circular symlinks without recursion crash or hanging
    _normalize_extracted_tree(target_dir)

    # Circular unresolvable symlinks must be safely unlinked
    assert not link_a.exists()
    assert not link_b.exists()


def test_zip_bomb_file_count_limit_rejection() -> None:
    """Verify archives exceeding MAX_ARCHIVE_FILES limit are aborted before extraction."""
    mock_zf = MagicMock()
    dummy = MagicMock(file_size=10)
    mock_zf.infolist.return_value = [dummy] * (MAX_ARCHIVE_FILES + 1)

    with pytest.raises(ValueError, match="Archive contains too many files"):
        _check_zip_limits(mock_zf)


def test_zip_bomb_uncompressed_size_limit_rejection() -> None:
    """Verify archives exceeding MAX_UNCOMPRESSED_SIZE are aborted before extraction."""
    mock_zf = MagicMock()
    # Exceed limit by 1 MB
    oversized = MAX_UNCOMPRESSED_SIZE_BYTES + (1024 * 1024)
    mock_zf.infolist.return_value = [MagicMock(file_size=oversized)]

    with pytest.raises(ValueError, match="Archive exceeds maximum uncompressed size"):
        _check_zip_limits(mock_zf)


def test_rar_bomb_limits_rejection() -> None:
    """Verify RAR limits reject archives exceeding file counts or sizes."""
    mock_rf = MagicMock()
    dummy = MagicMock(file_size=10)
    mock_rf.infolist.return_value = [dummy] * (MAX_ARCHIVE_FILES + 1)

    with pytest.raises(ValueError, match="Archive contains too many files"):
        _check_rar_limits(mock_rf)


def test_extract_mod_to_staging_atomic_rollback(tmp_path: Path, monkeypatch) -> None:
    """Verify that extraction failure atomically rolls back and leaves no partial state."""
    staging_root = tmp_path / "staging"
    staging_root.mkdir()

    # Point staging directory resolution to test path
    monkeypatch.setattr(
        "dunamodmanager.core.staging.get_mod_staging_dir",
        lambda game_id, mod_uid, mod_name, file_name=None: staging_root / f"{mod_uid}_{mod_name}",
    )

    # Create archive with a valid file followed by an evil zip-slip traversal member
    evil_zip = tmp_path / "partially_evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("safe_dir/valid_file.txt", "valid content")
        zf.writestr("../../escape.txt", "evil content")

    target_staging = staging_root / "999_evil_mod"

    with pytest.raises(ValueError, match="Path traversal detected"):
        extract_mod_to_staging(
            archive_path=evil_zip,
            game_id="testgame",
            mod_uid="999",
            mod_name="evil_mod",
        )

    # Final staging directory must NOT exist after rollback
    assert not target_staging.exists()

    # No leftover temporary extract directories
    leftover_extracts = list(staging_root.glob("*.extract.*"))
    assert len(leftover_extracts) == 0
