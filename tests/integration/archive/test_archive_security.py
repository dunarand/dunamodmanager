import errno
import io
import tarfile
import zipfile
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import MagicMock, patch

import py7zr
import pytest

from dunamodmanager.core.archive import (
    InvalidArchiveError,
    _check_rar_limits,
    _check_zip_limits,
    _clear_target_dir_contents,
    _extract_zip,
    _normalize_extracted_tree,
    _safe_extract_path,
    detect_archive_format,
    extract_archive,
    find_zip_valid_size,
    get_archive_file_list,
    sanitize_archive,
)
from dunamodmanager.core.archive_paths import normalize_member_path as _normalize_member_path
from dunamodmanager.core.plugins.strategies import SymlinkStrategy


def test_safe_extract_path_valid(tmp_path: Path) -> None:
    dest = _safe_extract_path("valid_file.txt", tmp_path)
    assert dest == tmp_path / "valid_file.txt"


def test_safe_extract_path_traversal(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Path traversal detected"):
        _safe_extract_path("../outside.txt", tmp_path)


def test_safe_extract_path_absolute(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Path traversal detected"):
        _safe_extract_path("/etc/shadow", tmp_path)
    with pytest.raises(ValueError, match="Path traversal detected"):
        _safe_extract_path("\\etc\\shadow", tmp_path)
    with pytest.raises(ValueError, match="Path traversal detected"):
        _safe_extract_path("C:\\Windows\\System32\\calc.exe", tmp_path)


def test_symlink_strategy_valid(tmp_path: Path) -> None:
    deployment_root = tmp_path / "deploy"
    deployment_root.mkdir()
    source = tmp_path / "source.txt"
    source.write_text("test")

    dest = deployment_root / "linked.txt"
    SymlinkStrategy().deploy(source, dest, deployment_root)

    assert dest.is_symlink()
    assert dest.read_text() == "test"


def test_symlink_strategy_traversal(tmp_path: Path) -> None:
    deployment_root = tmp_path / "deploy"
    deployment_root.mkdir()
    source = tmp_path / "source.txt"
    source.write_text("test")

    dest = tmp_path / "outside.txt"  # Outside deployment_root

    with pytest.raises(ValueError, match="is outside root"):
        SymlinkStrategy().deploy(source, dest, deployment_root)


def test_extract_archive_rejects_invalid_compressed_tar(tmp_path: Path) -> None:
    fake_archive = tmp_path / "fake.tar.gz"
    fake_archive.touch()

    with pytest.raises(InvalidArchiveError):
        extract_archive(fake_archive, tmp_path / "extract")


def test_extract_archive_windows_backslashes(tmp_path: Path) -> None:
    """Test extracting archive with backslashes creates directory tree."""
    import zipfile

    archive_path = tmp_path / "mod.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr(
            "bin\\x64\\script_loader\\mods\\sample\\sample.lua",
            "return {}",
        )
        zf.writestr("r6\\scripts\\mod.reds", "// reds script")

    extract_dir = tmp_path / "extracted"
    extract_archive(archive_path, extract_dir)

    target_lua = extract_dir / "bin" / "x64" / "script_loader" / "mods" / "sample" / "sample.lua"
    target_reds = extract_dir / "r6" / "scripts" / "mod.reds"

    assert target_lua.exists()
    assert target_lua.is_file()
    assert target_lua.read_text() == "return {}"

    assert target_reds.exists()
    assert target_reds.is_file()
    assert target_reds.read_text() == "// reds script"

    # Verify no files with literal backslashes exist in top-level or anywhere
    extracted_items = list(extract_dir.rglob("*"))
    assert len(extracted_items) > 0
    for item in extracted_items:
        assert "\\" not in item.name


def test_detect_archive_format(tmp_path: Path) -> None:
    from dunamodmanager.core.archive import detect_archive_format

    zip_file = tmp_path / "test.custom_ext"
    import zipfile

    with zipfile.ZipFile(zip_file, "w") as zf:
        zf.writestr("test.txt", "hello")

    assert detect_archive_format(zip_file) == "zip"


def test_extract_zip_with_trailing_bytes_healing(tmp_path: Path) -> None:
    """Test that ZIPs corrupted with trailing duplicate chunks are healed and extracted."""
    import zipfile

    from dunamodmanager.core.archive import (
        extract_archive,
        get_archive_file_list,
    )

    archive_path = tmp_path / "corrupted_trailing.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("mod_dir/subfile.txt", "content inside zip")
        zf.writestr("root_file.yaml", "key: value")

    # Read clean archive and append duplicate trailing bytes (simulating the bug)
    clean_bytes = archive_path.read_bytes()
    # Appending 1000 bytes of duplicate / trailing junk
    corrupted_bytes = clean_bytes + clean_bytes[-500:] + b"\x00" * 500
    archive_path.write_bytes(corrupted_bytes)

    # get_archive_file_list should still see files
    files = get_archive_file_list(archive_path)
    assert "mod_dir/subfile.txt" in files
    assert "root_file.yaml" in files

    # extract_archive should heal and extract completely
    extract_dir = tmp_path / "extracted_healed"
    extract_archive(archive_path, extract_dir)

    target_file = extract_dir / "mod_dir" / "subfile.txt"
    assert target_file.exists()
    assert target_file.read_text() == "content inside zip"


def test_normalize_member_path() -> None:
    assert _normalize_member_path("folder\\subfolder\\file.txt") == "folder/subfolder/file.txt"
    assert _normalize_member_path("folder//subfolder/./file.txt") == "folder/subfolder/file.txt"
    assert _normalize_member_path("///") == ""
    assert _normalize_member_path("   ") == ""


def test_safe_extract_path_empty_name(tmp_path: Path) -> None:
    assert _safe_extract_path(".", tmp_path) == tmp_path.resolve()
    assert _safe_extract_path("", tmp_path) == tmp_path.resolve()


def test_check_zip_limits() -> None:
    mock_zf = MagicMock()
    # Test file count limit
    mock_zf.infolist.return_value = [MagicMock(file_size=10)] * 50001
    with pytest.raises(ValueError, match="too many files"):
        _check_zip_limits(mock_zf)

    # Test size limit
    mock_info = MagicMock(file_size=6 * 1024 * 1024 * 1024)
    mock_zf.infolist.return_value = [mock_info]
    with pytest.raises(ValueError, match="exceeds maximum uncompressed size"):
        _check_zip_limits(mock_zf)


@pytest.mark.parametrize(
    ("max_files", "max_payload", "error"),
    [(1, 512, "too many files"), (2, 8, "exceeds maximum uncompressed size")],
)
def test_7z_preflight_rejects_archives_over_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, max_files: int, max_payload: int, error: str
) -> None:
    from dunamodmanager.core import archive as archive_mod

    archive_path = tmp_path / "mod.7z"
    with py7zr.SevenZipFile(archive_path, "w") as archive:
        archive.writestr(b"first file", "first.txt")
        archive.writestr(b"second file", "second.txt")
    target = tmp_path / "extracted"
    monkeypatch.setattr(archive_mod, "MAX_FILES", max_files)
    monkeypatch.setattr(archive_mod, "MAX_UNCOMPRESSED_SIZE", max_payload)

    with pytest.raises(ValueError, match=error):
        extract_archive(archive_path, target)

    assert list(target.iterdir()) == []


def test_check_rar_limits() -> None:
    mock_rf = MagicMock()
    mock_rf.infolist.return_value = [MagicMock(file_size=10)] * 50001
    with pytest.raises(ValueError, match="too many files"):
        _check_rar_limits(mock_rf)

    mock_file = MagicMock(file_size=6 * 1024 * 1024 * 1024)
    mock_rf.infolist.return_value = [mock_file]
    with pytest.raises(ValueError, match="exceeds maximum uncompressed size"):
        _check_rar_limits(mock_rf)


def test_detect_archive_format_magic_bytes_and_fallbacks(tmp_path: Path) -> None:
    non_existent = tmp_path / "does_not_exist.zip"
    assert detect_archive_format(non_existent) == "unknown"

    # Test magic byte signatures
    f_7z = tmp_path / "archive.dat"
    f_7z.write_bytes(b"7z\xbc\xaf\x27\x1c" + b"\x00" * 10)
    assert detect_archive_format(f_7z) == "7z"

    f_rar = tmp_path / "rar_archive.dat"
    f_rar.write_bytes(b"Rar!\x1a\x07" + b"\x00" * 10)
    assert detect_archive_format(f_rar) == "rar"

    f_tar_gz = tmp_path / "targz.dat"
    f_tar_gz.write_bytes(b"\x1f\x8b" + b"\x00" * 10)
    assert detect_archive_format(f_tar_gz) == "tar"

    f_tar_bz2 = tmp_path / "tarbz2.dat"
    f_tar_bz2.write_bytes(b"BZh" + b"\x00" * 10)
    assert detect_archive_format(f_tar_bz2) == "tar"

    f_tar_xz = tmp_path / "tarxz.dat"
    f_tar_xz.write_bytes(b"\xfd7zXZ\x00" + b"\x00" * 10)
    assert detect_archive_format(f_tar_xz) == "tar"

    # Tar ustar header at offset 257
    f_ustar = tmp_path / "ustar.dat"
    f_ustar.write_bytes(b"\x00" * 257 + b"ustar" + b"\x00" * 10)
    assert detect_archive_format(f_ustar) == "tar"

    # Extension fallbacks when magic bytes don't match
    for ext, expected in [
        (".7z", "7z"),
        (".rar", "rar"),
        (".tar", "tar"),
        (".tgz", "tar"),
        (".txz", "tar"),
        (".tbz2", "tar"),
        (".tar.gz", "tar"),
        (".tar.bz2", "tar"),
        (".tar.xz", "tar"),
        (".unknown_ext", "unknown"),
    ]:
        p = tmp_path / f"test{ext}"
        p.write_bytes(b"some non-magic plain text bytes")
        assert detect_archive_format(p) == expected

    # Test open error handled gracefully
    with patch("builtins.open", side_effect=OSError("Read error")):
        assert detect_archive_format(f_7z) == "unknown"


def test_find_zip_valid_size_edge_cases(tmp_path: Path) -> None:
    # Non existent
    assert find_zip_valid_size(tmp_path / "none.zip") is None

    # Smaller than 22 bytes
    small = tmp_path / "small.zip"
    small.write_bytes(b"12345")
    assert find_zip_valid_size(small) is None

    # Clean valid zip has no duplicate trailing bytes -> returns None
    clean = tmp_path / "clean.zip"
    with zipfile.ZipFile(clean, "w") as zf:
        zf.writestr("a.txt", "content")
    assert find_zip_valid_size(clean) is None

    # Test OSError handling
    with patch("builtins.open", side_effect=OSError("Disk failure")):
        assert find_zip_valid_size(clean) is None


def test_sanitize_archive_preserves_clean_and_concatenated_zips(tmp_path: Path) -> None:
    clean = tmp_path / "clean_sanitize.zip"
    with zipfile.ZipFile(clean, "w") as zf:
        zf.writestr("test.txt", "abc")

    # Clean zip sanitize returns False (no change needed)
    assert sanitize_archive(clean) is False

    # A complete appended ZIP is valid, even when identical to its prefix.
    concatenated = tmp_path / "concatenated.zip"
    with zipfile.ZipFile(concatenated, "w") as zf:
        zf.writestr("test.txt", "abc")
    data = concatenated.read_bytes()
    concatenated.write_bytes(data + data)

    assert sanitize_archive(concatenated) is False
    assert concatenated.read_bytes() == data + data
    with zipfile.ZipFile(concatenated) as zf:
        assert zf.read("test.txt") == b"abc"


def test_sanitize_archive_oserror(tmp_path: Path) -> None:
    fake = tmp_path / "error.zip"
    fake.touch()
    with patch("dunamodmanager.core.archive.find_zip_valid_size", return_value=100):
        with patch("builtins.open", side_effect=OSError("Permission denied")):
            assert sanitize_archive(fake) is False


def test_normalize_extracted_tree_dirs_and_traversal(tmp_path: Path) -> None:
    extract_dir = tmp_path / "tree_test"
    extract_dir.mkdir()

    # Normal backslash in folder name
    nested_dir = extract_dir / "folder\\subfolder"
    nested_dir.mkdir()
    (nested_dir / "file.txt").write_text("hello")

    _normalize_extracted_tree(extract_dir)
    assert (extract_dir / "folder" / "subfolder" / "file.txt").is_file()
    assert (extract_dir / "folder" / "subfolder" / "file.txt").read_text() == "hello"

    # Directory with traversal attempt in name
    with patch("os.walk", return_value=[(str(extract_dir), ["..\\outside"], [])]):
        with pytest.raises(ValueError, match="Path traversal detected in backslash normalization"):
            _normalize_extracted_tree(extract_dir)


def test_extract_tar_archive(tmp_path: Path) -> None:
    tar_path = tmp_path / "archive.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        info = tarfile.TarInfo(name="sub/test.txt")
        content = b"tar content"
        info.size = len(content)
        tf.addfile(info, io.BytesIO(content))

        # Add a directory member
        dir_info = tarfile.TarInfo(name="empty_dir")
        dir_info.type = tarfile.DIRTYPE
        tf.addfile(dir_info)

    out_dir = tmp_path / "tar_out"
    extract_archive(tar_path, out_dir)
    assert (out_dir / "sub" / "test.txt").read_text() == "tar content"
    assert (out_dir / "empty_dir").is_dir()

    # get_archive_file_list for tar
    flist = get_archive_file_list(tar_path)
    assert "sub/test.txt" in flist
    assert "empty_dir" in flist


def test_extract_7z_archive(tmp_path: Path) -> None:
    sz_path = tmp_path / "archive.7z"
    src_file = tmp_path / "seven_test.txt"
    src_file.write_text("seven zip content")

    with py7zr.SevenZipFile(sz_path, "w") as szf:
        szf.write(src_file, "seven_test.txt")

    out_dir = tmp_path / "7z_out"
    extract_archive(sz_path, out_dir)
    assert (out_dir / "seven_test.txt").read_text() == "seven zip content"

    flist = get_archive_file_list(sz_path)
    assert "seven_test.txt" in flist


def test_extract_rar_archive_mocked(tmp_path: Path) -> None:
    rar_path = tmp_path / "archive.rar"
    rar_path.write_bytes(b"Rar!\x1a\x07\x00\x00")

    mock_member_file = MagicMock()
    mock_member_file.filename = "rar_folder\\file.txt"
    mock_member_file.isdir.return_value = False
    mock_member_file.is_symlink.return_value = False
    mock_member_file.file_redir = None
    mock_member_file.file_size = 10

    mock_member_dir = MagicMock()
    mock_member_dir.filename = "rar_folder\\"
    mock_member_dir.isdir.return_value = True
    mock_member_dir.is_symlink.return_value = False
    mock_member_dir.file_redir = None
    mock_member_dir.file_size = 0

    mock_rf = MagicMock()
    mock_rf.__enter__.return_value = mock_rf
    mock_rf.infolist.return_value = [mock_member_dir, mock_member_file]
    mock_rf.open.return_value.__enter__.return_value = io.BytesIO(b"rar data")

    with patch("dunamodmanager.core.archive.open_rar", return_value=mock_rf):
        out_dir = tmp_path / "rar_out"
        extract_archive(rar_path, out_dir)
        extracted = out_dir / "rar_folder" / "file.txt"
        assert extracted.exists()
        assert extracted.read_text() == "rar data"

        # get_archive_file_list for rar
        flist = get_archive_file_list(rar_path)
        assert len(flist) == 2


def test_extract_zip_py7zr_fallback(tmp_path: Path) -> None:
    """The fallback handles a supported container even when ZIP parsing fails."""
    path = tmp_path / "odd_container.zip"
    with py7zr.SevenZipFile(path, "w") as package:
        package.writestr(b"recovered", "recovered.txt")

    out_dir = tmp_path / "fallback_out"
    _extract_zip(path, out_dir)
    assert (out_dir / "recovered.txt").read_bytes() == b"recovered"


def test_get_archive_file_list_edge_cases(tmp_path: Path) -> None:
    assert get_archive_file_list(tmp_path / "non_existent.zip") == []

    # Corrupted / unknown archive returns empty list
    bad = tmp_path / "corrupt.dat"
    bad.write_bytes(b"garbage data")
    assert get_archive_file_list(bad) == []


@pytest.mark.parametrize(
    ("filename", "is_symlink", "file_redir", "match"),
    [
        ("../escaped.txt", False, None, "Path traversal"),
        ("/etc/passwd", False, None, "Path traversal"),
        ("..\\escaped.txt", False, None, "Path traversal"),
        ("mods/link.txt", True, None, "unsupported link member"),
        ("mods/redir.txt", False, (1, 0, "../secret"), "unsupported link member"),
    ],
)
def test_extract_rar_rejects_traversal_and_symlink_members(
    tmp_path: Path,
    filename: str,
    is_symlink: bool,
    file_redir: tuple[int, int, str] | None,
    match: str,
) -> None:
    """RAR extraction rejects traversal and link members without retrying fallback extractors."""
    rar_path = tmp_path / "hostile.rar"
    rar_path.write_bytes(b"Rar!\x1a\x07\x00\x00")

    member = MagicMock()
    member.filename = filename
    member.isdir.return_value = False
    member.is_symlink.return_value = is_symlink
    member.file_redir = file_redir
    member.file_size = 4

    mock_rf = MagicMock()
    mock_rf.__enter__.return_value = mock_rf
    mock_rf.infolist.return_value = [member]
    mock_rf.open.return_value.__enter__.return_value = io.BytesIO(b"data")

    out_dir = tmp_path / "rar_out"
    with (
        patch("dunamodmanager.core.archive.open_rar", return_value=mock_rf),
        patch("dunamodmanager.core.archive._extract_zip") as fallback_zip,
        pytest.raises(ValueError, match=match),
    ):
        extract_archive(rar_path, out_dir)

    fallback_zip.assert_not_called()
    assert not any(out_dir.iterdir())
    assert not (tmp_path / "escaped.txt").exists()


@pytest.mark.parametrize(
    ("fault", "exc_type"),
    [
        (OSError(errno.ENOSPC, "No space left on device"), OSError),
        (PermissionError(errno.EACCES, "Permission denied"), PermissionError),
        (KeyboardInterrupt(), KeyboardInterrupt),
    ],
)
def test_extract_archive_io_errors_and_interrupt_clean_target_without_fallback(
    tmp_path: Path, fault: BaseException, exc_type: type[BaseException]
) -> None:
    """ENOSPC/EACCES and KeyboardInterrupt clean partial output without retrying fallbacks."""
    archive_path = tmp_path / "sample.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("a_first.txt", "first")
        zf.writestr("b_second.txt", "second")

    out_dir = tmp_path / "out"
    from dunamodmanager.core import archive as archive_mod

    orig_copy = archive_mod._copy_archive_stream
    calls = 0

    def fail_on_second(read_fn, target, total_size):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise fault
        return orig_copy(read_fn, target, total_size)

    with (
        patch("dunamodmanager.core.archive._copy_archive_stream", side_effect=fail_on_second),
        patch("dunamodmanager.core.archive._extract_7z") as fallback_7z,
        pytest.raises(exc_type),
    ):
        extract_archive(archive_path, out_dir)

    fallback_7z.assert_not_called()
    assert not any(out_dir.iterdir())


@pytest.mark.parametrize(
    ("fault", "exc_type"),
    [
        (OSError(errno.ENOSPC, "No space left on device"), OSError),
        (KeyboardInterrupt(), KeyboardInterrupt),
    ],
)
def test_extract_mod_to_staging_preserves_prior_tree_on_enospc_and_interrupt(
    tmp_path: Path, test_plugin, fault: BaseException, exc_type: type[BaseException]
) -> None:
    """extract_mod_to_staging preserves existing staged files and cleans temps on fault."""
    from dunamodmanager.core.config import config
    from dunamodmanager.core.staging import extract_mod_to_staging, get_mod_staging_dir

    game_id = test_plugin.domain_name
    staging_root = config.get_game_staging_dir(game_id)
    mod_uid = "00000000-0000-4000-8000-000000000099"
    mod_name = "Sample Mod"
    existing_dir = get_mod_staging_dir(game_id, mod_uid, mod_name)
    existing_dir.mkdir(parents=True, exist_ok=True)
    existing_file = existing_dir / "keep.txt"
    existing_file.write_text("prior staged payload", encoding="utf-8")

    archive_path = tmp_path / "mod.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("new.txt", "new payload")

    with (
        patch("dunamodmanager.core.staging.extract_archive", side_effect=fault),
        pytest.raises(exc_type),
    ):
        extract_mod_to_staging(archive_path, game_id, mod_uid, mod_name)

    assert existing_file.read_text(encoding="utf-8") == "prior staged payload"
    assert not list(staging_root.glob(".extract.*"))
    assert not list(staging_root.glob(".trash.*"))


def test_clear_target_dir_contents(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / "file1.txt").write_text("hello")
    sub = target / "subdir"
    sub.mkdir()
    (sub / "file2.txt").write_text("world")

    _clear_target_dir_contents(target)
    assert target.exists()
    assert list(target.iterdir()) == []

    # Non-existent target does not raise
    _clear_target_dir_contents(tmp_path / "does_not_exist")


def test_extract_7z_symlink_traversal_post_validation(tmp_path: Path) -> None:
    from dunamodmanager.core.archive import _extract_7z

    archive_path = tmp_path / "symlink_test.7z"
    target_dir = tmp_path / "extracted"
    target_dir.mkdir()

    with py7zr.SevenZipFile(archive_path, "w") as szf:
        dummy = tmp_path / "dummy.txt"
        dummy.write_text("dummy")
        szf.write(dummy, "dummy.txt")

    outside = tmp_path / "outside.txt"
    outside.write_text("secret")

    def inject_symlink(operation: str, _archive: Path, destination: str) -> bytes:
        if operation == "extract":
            (Path(destination) / "rogue_link").symlink_to(outside)
        return b""

    with (
        patch("dunamodmanager.core.archive._extract_7z_native", return_value=False),
        patch("dunamodmanager.core.archive._run_py7zr", side_effect=inject_symlink),
        pytest.raises(ValueError, match="Path traversal detected via symlink"),
    ):
        _extract_7z(archive_path, target_dir)

    assert not (target_dir / "rogue_link").exists()
    assert outside.read_text() == "secret"


def test_extract_archive_rejects_nonempty_target_and_preserves_contents(tmp_path: Path) -> None:
    target = tmp_path / "nonempty_target"
    target.mkdir()
    nested = target / "existing_dir"
    nested.mkdir()
    sentinel = nested / "keep.txt"
    sentinel.write_text("keep")

    bad_archive = tmp_path / "corrupted.zip"
    bad_archive.write_bytes(b"PK\x03\x04garbage_archive_bytes")

    with pytest.raises(ValueError, match="must be empty"):
        extract_archive(bad_archive, target)

    assert sentinel.read_text() == "keep"


def test_extract_archive_recovers_zip_after_misleading_rar_extension(tmp_path: Path) -> None:
    archive_path = tmp_path / "archive.rar"
    archive_path.write_bytes(b"ZIP with a preamble")
    with zipfile.ZipFile(archive_path, "a") as handle:
        handle.writestr("payload.txt", "recovered")

    assert detect_archive_format(archive_path) == "rar"
    target = tmp_path / "extracted"
    extract_archive(archive_path, target)
    assert (target / "payload.txt").read_text() == "recovered"


def test_extract_7z_native_binary_missing_falls_back_to_py7zr(tmp_path: Path) -> None:
    """When native 7z/7za/7zr CLI is not installed, fallback to py7zr extracts properly."""
    sz_path = tmp_path / "test_fallback.7z"
    src_file = tmp_path / "content.txt"
    src_file.write_text("py7zr content")

    with py7zr.SevenZipFile(sz_path, "w") as szf:
        szf.write(src_file, "content.txt")

    out_dir = tmp_path / "out_py7zr"
    with patch("shutil.which", return_value=None):
        extract_archive(sz_path, out_dir)

    assert (out_dir / "content.txt").is_file()
    assert (out_dir / "content.txt").read_text() == "py7zr content"


def test_extract_7z_native_failure_falls_back_to_py7zr(tmp_path: Path) -> None:
    """When native 7z CLI returns non-zero code, fallback to py7zr recovers extraction."""
    sz_path = tmp_path / "test_error_fallback.7z"
    src_file = tmp_path / "error_recovered.txt"
    src_file.write_text("recovered content")

    with py7zr.SevenZipFile(sz_path, "w") as szf:
        szf.write(src_file, "error_recovered.txt")

    out_dir = tmp_path / "out_recovered"
    with patch("dunamodmanager.core.archive._extract_7z_native", return_value=False):
        extract_archive(sz_path, out_dir)

    assert (out_dir / "error_recovered.txt").is_file()
    assert (out_dir / "error_recovered.txt").read_text() == "recovered content"


def test_extract_archive_conditional_tree_normalization(tmp_path: Path) -> None:
    """Verify _normalize_extracted_tree is skipped when archive has no backslashes."""
    import zipfile

    clean_zip = tmp_path / "clean.zip"
    with zipfile.ZipFile(clean_zip, "w") as zf:
        zf.writestr("folder/subfolder/file.txt", "clean content")

    clean_out = tmp_path / "clean_out"
    with patch("dunamodmanager.core.archive._normalize_extracted_tree") as mock_norm:
        extract_archive(clean_zip, clean_out)
        assert mock_norm.call_count == 0

    backslash_zip = tmp_path / "backslash.zip"
    with zipfile.ZipFile(backslash_zip, "w") as zf:
        zf.writestr("folder\\subfolder\\file.txt", "backslash content")

    backslash_out = tmp_path / "backslash_out"
    with patch("dunamodmanager.core.archive._normalize_extracted_tree") as mock_norm:
        extract_archive(backslash_zip, backslash_out)
        assert mock_norm.call_count == 1


def test_get_archive_file_list_7z_and_native_fallback(tmp_path: Path) -> None:
    """Verify the bounded Python inventory and native fallback produce the same paths."""
    sz_path = tmp_path / "test_list.7z"
    src_file = tmp_path / "list_item.txt"
    src_file.write_text("item")

    with py7zr.SevenZipFile(sz_path, "w") as szf:
        szf.write(src_file, "nested/list_item.txt")

    flist = get_archive_file_list(sz_path)
    assert flist == ["nested/list_item.txt"]

    mock_res = MagicMock()
    mock_res.returncode = 0
    mock_res.stdout = b"Path = nested/list_item.txt\nSize = 4\n"
    with (
        patch("shutil.which", return_value="/usr/bin/7z"),
        patch("dunamodmanager.core.archive._run_py7zr", side_effect=py7zr.exceptions.Bad7zFile),
        patch("dunamodmanager.core.archive.run_archive_helper", return_value=mock_res),
    ):
        flist_fallback = get_archive_file_list(sz_path)
        assert flist_fallback == flist


@pytest.mark.parametrize(
    ("entries", "error"),
    [
        (
            "Path = first.txt\nSize = 1\n\nPath = second.txt\nSize = 1\n",
            "too many files",
        ),
        ("Path = large.bin\nSize = 513\n", "exceeds maximum uncompressed size"),
        ("Path = ../outside.txt\nSize = 1\n", "Path traversal detected"),
        (
            "Path = linked.txt\nSize = 1\nAttributes = A_ lrwxrwxrwx\n",
            "unsupported link entry",
        ),
    ],
    ids=["file-count", "uncompressed-size", "relative-path", "symlink-entry"],
)
def test_native_7z_preflight_rejects_invalid_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entries: str, error: str
) -> None:
    import dunamodmanager.core.archive as archive_mod

    archive_path = tmp_path / "mod.7z"
    with py7zr.SevenZipFile(archive_path, "w") as archive:
        archive.writestr(b"payload", "file.txt")
    out_dir = tmp_path / "extracted"
    monkeypatch.setattr(archive_mod, "MAX_FILES", 1)
    monkeypatch.setattr(archive_mod, "MAX_UNCOMPRESSED_SIZE", 512)

    listing = f"Path = {archive_path}\nType = 7z\n\n----------\n{entries}"

    def list_archive(command, **_kwargs):
        assert command == ["/usr/bin/7z", "l", "-slt", "--", str(archive_path)]
        return CompletedProcess(command, 0, stdout=listing.encode())

    with (
        patch.object(archive_mod.shutil, "which", return_value="/usr/bin/7z"),
        patch.object(archive_mod, "_run_py7zr", side_effect=py7zr.exceptions.Bad7zFile) as python,
        patch.object(archive_mod, "run_archive_helper", side_effect=list_archive) as native,
        pytest.raises(ValueError, match=error),
    ):
        extract_archive(archive_path, out_dir)

    python.assert_called_once_with("preflight", archive_path, str(out_dir))
    native.assert_called_once()
    assert list(out_dir.iterdir()) == []
    assert not (tmp_path / "outside.txt").exists()
