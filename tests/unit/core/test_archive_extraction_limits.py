import io
import subprocess
import tarfile
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest
import rarfile

from dunamodmanager.core import archive


@pytest.fixture
def native_7z(monkeypatch: pytest.MonkeyPatch) -> Mock:
    # Force the native preflight path independently of installed binaries.
    monkeypatch.setattr(archive.shutil, "which", lambda _name: "/usr/bin/7z")
    monkeypatch.setattr(archive, "_run_py7zr", Mock(side_effect=archive.py7zr.exceptions.Bad7zFile))
    run = Mock()
    monkeypatch.setattr(archive, "run_archive_helper", run)
    return run


@pytest.mark.parametrize("listing_error", [OSError("listing unavailable"), None])
def test_native_7z_stops_before_extraction_on_listing_failure(
    tmp_path: Path, native_7z: Mock, listing_error: OSError | None
) -> None:
    native_7z.side_effect = listing_error
    native_7z.return_value = subprocess.CompletedProcess(
        [], 2, stdout=b"", stderr=b"listing failed"
    )
    with pytest.raises(ValueError, match="preflight"):
        archive._extract_7z(tmp_path / "mod.7z", tmp_path)

    assert [call.args[0][1] for call in native_7z.call_args_list] == ["l"]


@pytest.mark.parametrize(
    ("entries", "error"),
    [
        ("Path = linked-dir\nSize = 0\nAttributes = D lrwxrwxrwx\n", "link entry"),
        (
            "Path = mod.7z\nSize = 0\nAttributes = D drwxr-xr-x\n\n"
            "Path = mod.7z/payload\nSize = 1\nAttributes = A -rw-r--r--\n",
            "too many",
        ),
    ],
)
def test_native_7z_preflight_rejects_links_and_counts_directories(
    tmp_path: Path, native_7z: Mock, monkeypatch: pytest.MonkeyPatch, entries: str, error: str
) -> None:
    monkeypatch.setattr(archive, "MAX_FILES", 1)
    listing = "Path = mod.7z\nType = 7z\n\n----------\n" + entries
    native_7z.return_value = subprocess.CompletedProcess([], 0, stdout=listing.encode(), stderr=b"")
    with pytest.raises(ValueError, match=error):
        archive._extract_7z(tmp_path / "mod.7z", tmp_path)

    assert [call.args[0][1] for call in native_7z.call_args_list] == ["l"]


def test_zip_fallback_validates_the_extracted_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "mod.zip"
    path.write_bytes(b"invalid ZIP")
    target = tmp_path / "extracted"
    target.mkdir()
    outside = tmp_path / "outside"
    outside.write_bytes(b"original")

    def extract_in_worker(_operation: str, _archive: Path, destination: str) -> bytes:
        (Path(destination) / "link").symlink_to(outside)
        return b""

    monkeypatch.setattr(archive, "_run_py7zr", extract_in_worker)

    with pytest.raises(ValueError, match="Path traversal detected via symlink"):
        archive._extract_zip(path, target)

    assert list(target.iterdir()) == []
    assert outside.read_bytes() == b"original"


@pytest.mark.parametrize("archive_format", ["zip", "tar", "rar"])
def test_streaming_extract_stops_before_writing_bytes_beyond_total_quota(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, archive_format: str
) -> None:
    entries = ("first.bin", "second.bin")
    path = tmp_path / f"mod.{archive_format}"
    target = tmp_path / "extracted"
    target.mkdir()
    monkeypatch.setattr(archive, "MAX_UNCOMPRESSED_SIZE", 5)

    def stream(*_args, **_kwargs):
        return io.BytesIO(b"abc")

    if archive_format == "zip":
        with zipfile.ZipFile(path, "w") as zip_archive:
            for name in entries:
                zip_archive.writestr(name, b"x")
        monkeypatch.setattr(zipfile.ZipFile, "open", stream)
        extract = archive._extract_zip
    elif archive_format == "tar":
        with tarfile.open(path, "w") as tar_archive:
            for name in entries:
                entry = tarfile.TarInfo(name)
                entry.size = 1
                tar_archive.addfile(entry, io.BytesIO(b"x"))
        monkeypatch.setattr(tarfile.TarFile, "extractfile", stream)
        extract = archive._extract_tar
    else:
        rar_archive = MagicMock()
        rar_archive.__enter__.return_value = rar_archive
        rar_entries = []
        for name in entries:
            entry = rarfile.RarInfo()
            entry.filename = name
            entry.file_size = 1
            rar_entries.append(entry)
        rar_archive.infolist.return_value = rar_entries
        rar_archive.open.side_effect = stream
        monkeypatch.setattr(archive, "open_rar", Mock(return_value=rar_archive))
        extract = archive._extract_rar

    with pytest.raises(ValueError, match="maximum uncompressed size"):
        extract(path, target)

    assert (target / entries[0]).read_bytes() == b"abc"
    assert (target / entries[1]).read_bytes() == b""
