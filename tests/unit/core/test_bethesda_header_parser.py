"""Unit tests for BethesdaHeaderParser."""

import struct
from pathlib import Path

import pytest

from dunamodmanager.core.services.bethesda.header_parser import (
    FLAG_LIGHT,
    FLAG_MASTER,
    STARFIELD_HEADER_FORMAT,
    BethesdaHeaderParser,
)


def _build_tes4_record(
    flags: int = 0,
    masters: list[str] | None = None,
    author: str = "",
    description: str = "",
    is_oblivion: bool = False,
) -> bytes:
    """Build a synthetic TES4 record header in memory."""
    subrecords = bytearray()

    # HEDR subrecord (12 bytes)
    hedr_payload = b"\x00" * 12
    subrecords.extend(b"HEDR")
    subrecords.extend(struct.pack("<H", len(hedr_payload)))
    subrecords.extend(hedr_payload)

    # CNAM author
    if author:
        cnam_payload = author.encode("utf-8") + b"\x00"
        subrecords.extend(b"CNAM")
        subrecords.extend(struct.pack("<H", len(cnam_payload)))
        subrecords.extend(cnam_payload)

    # SNAM description
    if description:
        snam_payload = description.encode("utf-8") + b"\x00"
        subrecords.extend(b"SNAM")
        subrecords.extend(struct.pack("<H", len(snam_payload)))
        subrecords.extend(snam_payload)

    # MAST subrecords
    if masters:
        for m in masters:
            m_payload = m.encode("utf-8") + b"\x00"
            subrecords.extend(b"MAST")
            subrecords.extend(struct.pack("<H", len(m_payload)))
            subrecords.extend(m_payload)
            # Typically followed by DATA subrecord (8 bytes uint64 file size)
            subrecords.extend(b"DATA")
            subrecords.extend(struct.pack("<H", 8))
            subrecords.extend(b"\x00" * 8)

    data_size = len(subrecords)

    # Main record header
    rec = bytearray()
    rec.extend(b"TES4")
    rec.extend(struct.pack("<II", data_size, flags))

    if is_oblivion:
        # Oblivion has 8 bytes after flags (FormID + Flags)
        rec.extend(b"\x00" * 8)
    else:
        # Skyrim/FO4/FNV has 12 bytes after flags
        rec.extend(b"\x00" * 12)

    rec.extend(subrecords)
    return bytes(rec)


def test_parse_standard_24byte_esp(tmp_path: Path) -> None:
    """Test parsing standard 24-byte TES4 .esp header."""
    file_path = tmp_path / "MyMod.esp"
    payload = _build_tes4_record(
        flags=0,
        masters=["CoreGame.esm", "Update.esm"],
        author="AuthorName",
        description="A great test mod",
    )
    file_path.write_bytes(payload)

    parser = BethesdaHeaderParser()
    hdr = parser.parse_header(file_path)

    assert hdr is not None
    assert hdr.filename == "MyMod.esp"
    assert hdr.is_master is False
    assert hdr.is_light is False
    assert hdr.is_medium is False
    assert hdr.masters == ("CoreGame.esm", "Update.esm")
    assert hdr.author == "AuthorName"
    assert hdr.description == "A great test mod"


def test_parse_master_and_light_flags(tmp_path: Path) -> None:
    """Test detecting the ESM and ESL flags in classic headers."""
    file_path = tmp_path / "Framework.esp"
    payload = _build_tes4_record(
        flags=FLAG_MASTER | FLAG_LIGHT,
        masters=["CoreGame.esm"],
    )
    file_path.write_bytes(payload)

    parser = BethesdaHeaderParser()
    hdr = parser.parse_header(file_path)

    assert hdr is not None
    assert hdr.is_master is True
    assert hdr.is_light is True
    assert hdr.is_medium is False
    assert hdr.header_flags == (FLAG_MASTER | FLAG_LIGHT)


@pytest.mark.parametrize(
    ("flags", "suffix", "classic_light", "small", "medium"),
    [
        (0x100, ".esm", False, True, False),
        (0x400, ".esm", False, False, True),
        (0x200, ".esm", True, False, False),
        (0x200, ".esl", True, False, False),
        (0x500, ".esm", False, True, False),
    ],
)
def test_scale_flags_use_the_selected_header_format(
    tmp_path: Path, flags: int, suffix: str, classic_light: bool, small: bool, medium: bool
) -> None:
    path = tmp_path / f"Fixture{suffix}"
    path.write_bytes(_build_tes4_record(flags=flags, masters=["CoreGame.esm"]))
    parser = BethesdaHeaderParser()

    classic = parser.parse_header(path)
    assert classic is not None
    assert (classic.is_light, classic.is_medium) == (classic_light, False)

    alternate = parser.parse_header(path, header_format=STARFIELD_HEADER_FORMAT)
    assert alternate is not None
    assert (alternate.is_light, alternate.is_medium) == (small, medium)


def test_parse_legacy_20byte_header(tmp_path: Path) -> None:
    """Test parsing legacy 20-byte TES4 header."""
    file_path = tmp_path / "LegacyMod.esp"
    payload = _build_tes4_record(
        flags=0,
        masters=["LegacyCore.esm"],
        author="LegacyAuthor",
        is_oblivion=True,
    )
    file_path.write_bytes(payload)

    parser = BethesdaHeaderParser()
    hdr = parser.parse_header(file_path)

    assert hdr is not None
    assert hdr.masters == ("LegacyCore.esm",)
    assert hdr.author == "LegacyAuthor"


def test_parse_extension_inferences(tmp_path: Path) -> None:
    """Test .esm and .esl file extensions infer master/light even with 0 flags."""
    esm_path = tmp_path / "Core.esm"
    esm_path.write_bytes(_build_tes4_record(flags=0))

    esl_path = tmp_path / "Patch.esl"
    esl_path.write_bytes(_build_tes4_record(flags=0))

    parser = BethesdaHeaderParser()
    esm_hdr = parser.parse_header(esm_path)
    esl_hdr = parser.parse_header(esl_path)

    assert esm_hdr is not None
    assert esm_hdr.is_master is True

    assert esl_hdr is not None
    assert esl_hdr.is_master is True
    assert esl_hdr.is_light is True


def test_parse_invalid_or_missing_files(tmp_path: Path) -> None:
    """Test parser behavior on missing, empty, or non-TES4 files."""
    parser = BethesdaHeaderParser()

    assert parser.parse_header(tmp_path / "non_existent.esp") is None

    empty = tmp_path / "empty.esp"
    empty.write_bytes(b"")
    assert parser.parse_header(empty) is None

    bad_magic = tmp_path / "invalid.esp"
    bad_magic.write_bytes(b"PACK\x00\x00\x00\x00" + b"\x00" * 30)
    assert parser.parse_header(bad_magic) is None


def test_parser_cache(tmp_path: Path) -> None:
    """Test header cache returns cached object unless file changes."""
    file_path = tmp_path / "Cached.esp"
    file_path.write_bytes(_build_tes4_record(masters=["A.esm"]))

    parser = BethesdaHeaderParser()
    hdr1 = parser.parse_header(file_path)
    hdr2 = parser.parse_header(file_path)
    assert hdr1 is hdr2

    parser.clear_cache()
    hdr3 = parser.parse_header(file_path)
    assert hdr3 == hdr1


def test_extended_subrecord_is_skipped_without_losing_following_masters(tmp_path: Path):
    record = bytearray(_build_tes4_record(masters=["Base.esm"]))
    extended = b"XXXX\x04\x00" + struct.pack("<I", 180_000) + b"ONAM\x00\x00" + b"\x00" * 180_000
    record[42:42] = extended
    struct.pack_into("<I", record, 4, len(record) - 24)
    path = tmp_path / "large.esp"
    path.write_bytes(record)
    header, error = BethesdaHeaderParser().parse_header_with_error(path)
    assert error is None
    assert header is not None and header.masters == ("Base.esm",)


@pytest.mark.parametrize(
    "payload",
    [
        b"XXXX\x03\x00abc",
        b"XXXX\x04\x00\x10\x00\x00\x00",
        b"XXXX\x04\x00\xff\xff\xff\xffONAM\x00\x00",
        b"XXXX\x04\x00\x01\x00\x00\x00XXXX\x04\x00\x01\x00\x00\x00",
        b"MAST\x10\x00short",
    ],
)
def test_invalid_extended_or_truncated_subrecords_are_rejected(tmp_path: Path, payload: bytes):
    record = bytearray(_build_tes4_record())
    record.extend(payload)
    struct.pack_into("<I", record, 4, len(record) - 24)
    path = tmp_path / "broken.esp"
    path.write_bytes(record)
    header, error = BethesdaHeaderParser().parse_header_with_error(path)
    assert header is None and error


def test_truncated_record_and_oversized_metadata_are_rejected(tmp_path: Path):
    record = bytearray(_build_tes4_record())
    record.extend(b"XXXX\x04\x00" + struct.pack("<I", 100_000) + b"CNAM\x00\x00" + b"a" * 100_000)
    struct.pack_into("<I", record, 4, len(record) - 24)
    path = tmp_path / "oversized.esp"
    path.write_bytes(record)
    parser = BethesdaHeaderParser()
    header, error = parser.parse_header_with_error(path)
    assert header is None and error and "read limit" in error
    path.write_bytes(record[:-1])
    header, error = parser.parse_header_with_error(path)
    assert header is None and error and "Truncated" in error


@pytest.mark.parametrize("replace_file", [True, False])
def test_header_cache_detects_changed_content_with_same_size_and_mtime(tmp_path, replace_file):
    import os

    path = tmp_path / "Plugin.esp"
    path.write_bytes(_build_tes4_record(masters=["Old.esm"]))
    parser = BethesdaHeaderParser()
    first = parser.parse_header(path)
    assert first and first.masters == ("Old.esm",)
    before = path.stat()
    destination = tmp_path / "replacement.esp" if replace_file else path
    destination.write_bytes(_build_tes4_record(masters=["New.esm"]))
    os.utime(destination, ns=(before.st_atime_ns, before.st_mtime_ns))
    if replace_file:
        os.replace(destination, path)
    assert path.stat().st_size == before.st_size
    assert path.stat().st_mtime_ns == before.st_mtime_ns
    second = parser.parse_header(path)
    assert second and second.masters == ("New.esm",)
