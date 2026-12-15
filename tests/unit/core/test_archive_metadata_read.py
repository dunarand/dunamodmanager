"""Metadata inspection reads bounded bytes without extracting archive payloads."""

import io
import tarfile
import zipfile
import zlib
from pathlib import Path

import py7zr
import pytest
import rarfile

from dunamodmanager.core.archive import read_archive_member
from dunamodmanager.core.archive_metadata import (
    _HeaderReader,
    _MetadataBudget,
    open_rar,
    open_tar,
)
from dunamodmanager.core.archive_process import ArchiveLimitError
from dunamodmanager.core.services.staging_recipe_service import StagingRecipeService


@pytest.mark.parametrize("archive_format", ["zip", "tar", "7z"])
def test_metadata_member_read_does_not_materialize_payloads(
    tmp_path: Path, archive_format: str
) -> None:
    xml = b"<config><moduleName>Test</moduleName></config>"
    name = "fomod/ModuleConfig.xml"
    directory = tmp_path / "inspection"
    directory.mkdir()
    path = directory / f"mod.{archive_format}"
    if archive_format == "zip":
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(name, xml)
            archive.writestr("payload.bin", b"payload")
    elif archive_format == "tar":
        with tarfile.open(path, "w") as archive:
            info = tarfile.TarInfo(name)
            info.size = len(xml)
            archive.addfile(info, io.BytesIO(xml))
    else:
        with py7zr.SevenZipFile(path, "w") as archive:
            archive.writestr(xml, name)
    assert read_archive_member(path, name, max_bytes=1024) == xml
    assert list(directory.iterdir()) == [path]
    with pytest.raises((ValueError, py7zr.exceptions.DecompressionBombError)):
        read_archive_member(path, name, max_bytes=5)
    assert list(directory.iterdir()) == [path]


def test_metadata_rejects_traversal_and_archive_links(tmp_path: Path) -> None:
    path = tmp_path / "mod.tar"
    with tarfile.open(path, "w") as archive:
        info = tarfile.TarInfo("fomod/ModuleConfig.xml")
        info.type = tarfile.SYMTYPE
        info.linkname = "../../outside.xml"
        archive.addfile(info)
    with pytest.raises(ValueError, match="regular file"):
        read_archive_member(path, info.name, max_bytes=1024)
    with pytest.raises(ValueError, match="Unsafe"):
        read_archive_member(path, "../outside.xml", max_bytes=1024)


def test_recipe_member_read_rejects_7z_traversal(tmp_path: Path) -> None:
    path = tmp_path / "mod.7z"
    with py7zr.SevenZipFile(path, "w") as archive:
        archive.writestr(b"metadata", "fomod/ModuleConfig.xml")

    with pytest.raises(ValueError, match="Unsafe archive member"):
        StagingRecipeService._read_member_from_archive(path, r"fomod\..\..\outside.xml")


def test_metadata_rejects_7z_symlink(tmp_path: Path) -> None:
    source = tmp_path / "config.xml"
    source.write_bytes(b"outside")
    link = tmp_path / "link.xml"
    link.symlink_to(source)
    path = tmp_path / "mod.7z"
    with py7zr.SevenZipFile(path, "w", dereference=False) as archive:
        archive.write(link, "fomod/ModuleConfig.xml")

    with pytest.raises(ValueError, match="regular file"):
        read_archive_member(path, "fomod/ModuleConfig.xml", max_bytes=1024)


def test_rar5_metadata_budget_is_enforced_before_reading_a_header(tmp_path):
    path = tmp_path / "empty.rar"
    # Each block consists of a CRC32 followed by size, type, and two flag fields.
    main = bytes([3, rarfile.RAR5_BLOCK_MAIN, 0, 0])
    end = bytes([3, rarfile.RAR5_BLOCK_ENDARC, 0, 0])
    path.write_bytes(
        rarfile.RAR5_ID
        + b"".join(zlib.crc32(block).to_bytes(4, "little") + block for block in (main, end))
    )

    with open_rar(path, max_entries=1, max_metadata=16, errors="strict") as archive:
        assert archive.infolist() == []
    with pytest.raises(ArchiveLimitError, match="metadata size limit"):
        open_rar(path, max_entries=1, max_metadata=15, errors="strict")


@pytest.mark.parametrize("header_type", [tarfile.XHDTYPE, tarfile.GNUTYPE_LONGNAME])
def test_tar_rejects_more_than_64_nested_headers(tmp_path, header_type):
    path = tmp_path / "nested.tar"
    # Extended headers consume another header before returning the regular member.
    extension = tarfile.TarInfo("extended")
    extension.type = header_type
    record = b"14 comment=ok\n" if header_type == tarfile.XHDTYPE else b"payload\0"
    extension.size = len(record)
    pax = extension.tobuf() + record.ljust(tarfile.BLOCKSIZE, b"\0")
    member = tarfile.TarInfo("payload").tobuf()
    trailer = b"\0" * (2 * tarfile.BLOCKSIZE)
    path.write_bytes(pax * 63 + member + trailer)
    with open_tar(path, max_entries=1, max_metadata=128_000, max_payload=1) as archive:
        assert archive.getnames() == ["payload"]

    path.write_bytes(pax * 64 + member + trailer)
    with pytest.raises(ArchiveLimitError, match="nesting limit"):
        open_tar(path, max_entries=1, max_metadata=128_000, max_payload=1)


def test_header_reader_stops_after_sixteen_single_byte_reads():
    source = io.BytesIO(bytes(range(32)))
    budget = _MetadataBudget(32)
    with _HeaderReader(source, budget) as reader:
        assert b"".join(reader.read(1) for _ in range(16)) == bytes(range(16))
        with pytest.raises(ArchiveLimitError, match="header exceeds metadata size limit"):
            reader.read(1)
        assert source.tell() == 16
        assert budget.remaining == 16
