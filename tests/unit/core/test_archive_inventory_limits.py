"""Exercise supported archive indexes with small, reduced-budget fixtures."""

import io
import os
import struct
import sys
import tarfile
import zipfile
from pathlib import Path
from zlib import crc32

import py7zr
import pytest

from dunamodmanager.core import archive
from dunamodmanager.core.archive_process import run_archive_helper


def _write_stored_rar(path: Path, names: tuple[str, ...]) -> None:
    def block(kind: int, flags: int, body: bytes = b"") -> bytes:
        header = struct.pack("<BHH", kind, flags, 7 + len(body)) + body
        return struct.pack("<H", crc32(header) & 0xFFFF) + header

    with path.open("wb") as package:
        package.write(b"Rar!\x1a\x07\x00" + block(0x73, 0, bytes(6)))
        for name in names:
            payload = b"fixture"
            encoded = name.encode("ascii")
            header = struct.pack(
                "<IIBIIBBHI",
                len(payload),
                len(payload),
                3,
                crc32(payload),
                0,
                20,
                0x30,
                len(encoded),
                0o100644,
            )
            package.write(block(0x74, 0x8000, header + encoded) + payload)
        package.write(block(0x7B, 0))


@pytest.mark.parametrize(
    "archive_format", ["zip", "tar", "tar.gz", "tar.bz2", "tar.xz", "rar", "7z"]
)
def test_inventory_refuses_count_before_returning_any_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, archive_format: str
) -> None:
    path = tmp_path / f"small.{archive_format}"
    names = ("first.bin", "second.bin")
    if archive_format == "zip":
        with zipfile.ZipFile(path, "w") as package:
            for name in names:
                package.writestr(name, b"fixture")
        # The ZIP reader must count actual directory records even when the
        # archive's end record understates that count.
        data = bytearray(path.read_bytes())
        struct.pack_into("<HH", data, len(data) - 14, 1, 1)
        path.write_bytes(data)
    elif archive_format.startswith("tar"):
        compression = archive_format.removeprefix("tar.")
        with tarfile.open(path, "w" if compression == "tar" else f"w:{compression}") as package:
            for name in names:
                entry = tarfile.TarInfo(name)
                entry.size = 7
                package.addfile(entry, io.BytesIO(b"fixture"))
    elif archive_format == "rar":
        _write_stored_rar(path, names)
    else:
        with py7zr.SevenZipFile(path, "w") as package:
            for name in names:
                package.writestr(b"fixture", name)

    assert archive.get_archive_file_list(path) == list(names)
    assert archive.read_archive_member(path, names[1], max_bytes=7) == b"fixture"
    monkeypatch.setattr(archive, "MAX_FILES", 1)
    with pytest.raises(archive.ArchiveLimitError, match="too many files"):
        archive.get_archive_file_list(path)
    with pytest.raises(archive.ArchiveLimitError, match="too many files"):
        archive.read_archive_member(path, names[0], max_bytes=7)


@pytest.mark.parametrize("archive_format", ["zip", "tar", "rar", "7z"])
def test_inventory_refuses_oversized_format_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, archive_format: str
) -> None:
    path = tmp_path / f"metadata.{archive_format}"
    name = "a" * 180 + ".bin"
    if archive_format == "zip":
        with zipfile.ZipFile(path, "w") as package:
            entry = zipfile.ZipInfo("short.bin")
            entry.comment = b"a" * 1024
            package.writestr(entry, b"x")
        name = entry.filename
    elif archive_format == "tar":
        with tarfile.open(path, "w", format=tarfile.PAX_FORMAT) as package:
            entry = tarfile.TarInfo(name)
            entry.pax_headers = {"comment": "a" * 1024}
            package.addfile(entry)
    elif archive_format == "rar":
        _write_stored_rar(path, (name,))
    else:
        with py7zr.SevenZipFile(path, "w") as package:
            package.set_encoded_header_mode(True)
            package.writestr(b"x", name)

    assert archive.get_archive_file_list(path) == [name]
    monkeypatch.setattr(
        archive, "MAX_ARCHIVE_METADATA_BYTES", 1024 if archive_format == "tar" else 128
    )
    with pytest.raises(archive.ArchiveLimitError, match="metadata size limit"):
        archive.get_archive_file_list(path)


def test_tar_checks_payload_budget_before_writing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "package.tar"
    with tarfile.open(path, "w") as package:
        for name in ("first.bin", "second.bin"):
            entry = tarfile.TarInfo(name)
            entry.size = 3
            package.addfile(entry, io.BytesIO(b"123"))
    target = tmp_path / "target"
    target.mkdir()
    monkeypatch.setattr(archive, "MAX_UNCOMPRESSED_SIZE", 5)
    with pytest.raises(archive.ArchiveLimitError, match="maximum uncompressed size"):
        archive.extract_archive(path, target)
    assert list(target.iterdir()) == []


def test_zip64_keeps_the_same_inventory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "zip64.zip"
    monkeypatch.setattr(zipfile, "ZIP64_LIMIT", 1)
    with zipfile.ZipFile(path, "w") as package:
        package.writestr("payload.bin", b"fixture")
    assert archive.get_archive_file_list(path) == ["payload.bin"]
    assert archive.read_archive_member(path, "payload.bin", max_bytes=7) == b"fixture"


def test_zip_inspection_reads_a_recoverable_prefix_without_rewriting_it(tmp_path: Path):
    path = tmp_path / "package.zip"
    name = "fomod/ModuleConfig.xml"
    with zipfile.ZipFile(path, "w") as package:
        package.writestr(name, b"<config/>")
    original = path.read_bytes()
    # The extra end record points beyond EOF. The original members are still
    # readable within the earlier, validated archive prefix.
    tail = bytearray(original[-22:])
    struct.pack_into("<I", tail, 16, len(original) * 10)
    contents = original + b"trailing bytes" + tail
    path.write_bytes(contents)
    with pytest.raises(zipfile.BadZipFile):
        zipfile.ZipFile(path)
    assert archive.get_archive_file_list(path) == [name]
    assert archive.read_archive_member(path, name, max_bytes=32) == b"<config/>"
    assert path.read_bytes() == contents


def test_helper_combines_stdout_and_stderr_limits_and_reaps_process(tmp_path: Path):
    pid_file = tmp_path / "pid"
    script = (
        "import os, signal, sys; from pathlib import Path; "
        "Path(sys.argv[1]).write_text(str(os.getpid())); "
        "os.write(1, b'a' * 12); os.write(2, b'b' * 12); signal.pause()"
    )
    with pytest.raises(archive.ArchiveLimitError, match="output limit"):
        run_archive_helper(
            [sys.executable, "-c", script, str(pid_file)],
            max_output=16,
            timeout=5,
            memory=128 * 1024 * 1024,
        )
    with pytest.raises(ChildProcessError):
        os.waitpid(int(pid_file.read_text()), os.WNOHANG)


def test_native_inventory_stops_helper_when_entry_limit_is_crossed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "package.7z"
    path.touch()
    pid_file = tmp_path / "pid"
    helper = tmp_path / "7z-fixture"
    helper.write_text(
        f"#!{sys.executable}\n"
        "import os, signal\n"
        "from pathlib import Path\n"
        f"Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
        "os.write(1, b'Path = first.bin\\n\\nPath = second.bin\\n')\n"
        "signal.pause()\n"
    )
    helper.chmod(0o700)

    def unsupported(*args, **kwargs):
        raise py7zr.exceptions.Bad7zFile("Fixture uses the native listing path")

    monkeypatch.setattr(archive, "_run_py7zr", unsupported)
    monkeypatch.setattr(archive.shutil, "which", lambda name: str(helper))
    monkeypatch.setattr(archive, "MAX_FILES", 1)
    monkeypatch.setattr(archive, "ARCHIVE_INSPECTION_TIMEOUT", 5)
    with pytest.raises(archive.ArchiveLimitError, match="too many files"):
        archive.get_archive_file_list(path)
    with pytest.raises(ChildProcessError):
        os.waitpid(int(pid_file.read_text()), os.WNOHANG)


def test_native_inventory_rejects_oom_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "package.7z"
    path.touch()
    helper = tmp_path / "7z-oom"
    helper.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(8)\n")
    helper.chmod(0o700)

    def unsupported(*args, **kwargs):
        raise py7zr.exceptions.Bad7zFile("Fixture uses the native listing path")

    monkeypatch.setattr(archive, "_run_py7zr", unsupported)
    monkeypatch.setattr(archive.shutil, "which", lambda name: str(helper))
    with pytest.raises(archive.ArchiveLimitError, match="memory limit"):
        archive.get_archive_file_list(path)
