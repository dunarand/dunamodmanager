"""Read module metadata from single-part, non-solid Larian PAKs."""

from __future__ import annotations

import os
import stat
import zlib
from collections.abc import Callable, Iterator
from compression import zstd
from pathlib import Path
from struct import Struct
from typing import BinaryIO

from lz4 import block

# Layouts documented by LSLib and the Nexus Mods BG3 package format notes.
_SIGNATURE = Struct("<4sI")
_HEADER = Struct("<QIB17x")
_PART_COUNT = Struct("<H")
_FILE_LIST = Struct("<II")
_ENTRY_15 = Struct("<256sQQQII8x")
_ENTRY_18 = Struct("<256sIHBBII")
_SOLID_FLAG = 0x04
_MAX_FILE_LIST_BYTES = 32 * 1024 * 1024


def _read_exact(source: BinaryIO, size: int, description: str) -> bytes:
    data = source.read(size)
    if len(data) != size:
        raise ValueError(f"Truncated LSPK {description}")
    return data


def _decompress(data: bytes, method: int, size: int, description: str) -> bytes:
    try:
        if method == 0:
            return data
        if method == 1:
            decompressor = zlib.decompressobj()
            decoded = decompressor.decompress(data, size + 1)
            if not decompressor.eof or decompressor.unused_data:
                raise ValueError(f"Invalid zlib stream in LSPK {description}")
        elif method == 2:
            decoded = block.decompress(data, uncompressed_size=size)
        elif method == 3:
            # Keep the Zstandard window bounded independently of the frame header.
            decompressor = zstd.ZstdDecompressor(
                options={zstd.DecompressionParameter.window_log_max: 23}
            )
            decoded = decompressor.decompress(data, max_length=size + 1)
            if not decompressor.eof or decompressor.unused_data:
                raise ValueError(f"Invalid Zstandard stream in LSPK {description}")
        else:
            raise ValueError(f"Unsupported compression method {method} in LSPK {description}")
    except (zlib.error, block.LZ4BlockError, zstd.ZstdError) as exc:
        raise ValueError(f"Invalid compressed data in LSPK {description}") from exc
    if len(decoded) != size:
        raise ValueError(f"Incorrect uncompressed size for LSPK {description}")
    return decoded


def iter_pak_metadata(
    path: Path, max_document_bytes: int, charge_bytes: Callable[[int], None]
) -> Iterator[tuple[str, bytes]]:
    """Yield internal metadata paths and XML without extracting the archive."""
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as source:
        status = os.fstat(source.fileno())
        if not stat.S_ISREG(status.st_mode):
            raise ValueError("LSPK package must be a regular file")

        magic, version = _SIGNATURE.unpack(_read_exact(source, _SIGNATURE.size, "signature"))
        if magic != b"LSPK":
            raise ValueError("Invalid LSPK signature")
        if version not in (15, 16, 18):
            raise ValueError(f"Unsupported LSPK version {version}")
        toc_offset, toc_size, flags = _HEADER.unpack(_read_exact(source, _HEADER.size, "header"))
        if flags & _SOLID_FLAG:
            raise ValueError("Solid LSPK packages are unsupported")
        if version >= 16:
            (parts,) = _PART_COUNT.unpack(_read_exact(source, _PART_COUNT.size, "part count"))
            if parts != 1:
                raise ValueError(f"Expected one LSPK package part, found {parts}")

        data_start = source.tell()
        if toc_offset < data_start or toc_size < _FILE_LIST.size:
            raise ValueError("Invalid LSPK file list location or size")
        if toc_offset + toc_size > status.st_size:
            raise ValueError("Truncated LSPK file list")
        source.seek(toc_offset)
        count, compressed_size = _FILE_LIST.unpack(
            _read_exact(source, _FILE_LIST.size, "file list header")
        )
        if compressed_size != toc_size - _FILE_LIST.size:
            raise ValueError("Incorrect compressed size for LSPK file list")
        entry_struct = _ENTRY_18 if version == 18 else _ENTRY_15
        decoded_size = count * entry_struct.size
        if max(compressed_size, decoded_size) > _MAX_FILE_LIST_BYTES:
            raise ValueError("LSPK file list exceeds size limit")
        if not count:
            raise ValueError("LSPK file list is empty")
        charge_bytes(compressed_size + decoded_size)
        toc = _decompress(
            _read_exact(source, compressed_size, "file list"), 2, decoded_size, "file list"
        )

        found_metadata = False
        for entry in entry_struct.iter_unpack(toc):
            parts_path = entry[0].split(b"\0", 1)[0].replace(b"\\", b"/").split(b"/")
            if len(parts_path) != 3 or (
                parts_path[0].lower() != b"mods" or parts_path[2].lower() != b"meta.lsx"
            ):
                continue
            if parts_path[1] in (b"", b".", b".."):
                raise ValueError("Invalid LSPK module metadata path")
            member = b"/".join(parts_path).decode("utf-8", errors="replace")
            if version == 18:
                _, offset_low, offset_high, part, flags, packed_size, decoded_size = entry
                offset = offset_low | (offset_high << 32)
            else:
                _, offset, packed_size, decoded_size, part, flags = entry

            if part or not packed_size or not data_start <= offset <= toc_offset - packed_size:
                raise ValueError(f"Invalid LSPK metadata entry location or size for {member}")
            method = flags & 0x0F
            if method == 0:
                decoded_size = packed_size
            if max(packed_size, decoded_size) > max_document_bytes:
                raise ValueError(f"LSPK metadata exceeds size limit for {member}")
            if not decoded_size:
                raise ValueError(f"Invalid uncompressed size for LSPK {member}")
            charge_bytes(packed_size + decoded_size if method else packed_size)
            source.seek(offset)
            data = _read_exact(source, packed_size, member)
            found_metadata = True
            yield member, _decompress(data, method, decoded_size, member)

        if not found_metadata:
            raise ValueError("LSPK package has no Mods/<module>/meta.lsx")
