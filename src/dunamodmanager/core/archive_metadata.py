"""Guard index construction in the standard ZIP, TAR and RAR readers."""

import io
import os
import struct
import tarfile
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tarfile import BLOCKSIZE
from typing import Protocol

import rarfile

from dunamodmanager.core.archive_process import ArchiveLimitError

_MAX_HEADER_BYTES = 2 * 1024 * 1024


@contextmanager
def open_zip(
    path: Path, max_entries: int, max_metadata: int, *, end: int | None = None
) -> Iterator[zipfile.ZipFile]:
    with _ZipReader(path, end) as source:
        _check_zip_directory(source, max_entries, max_metadata)
        with zipfile.ZipFile(source) as opened:
            yield opened


class _ZipReader(io.BufferedReader):
    def __init__(self, path: Path, end: int | None) -> None:
        super().__init__(io.FileIO(path, "rb"))
        self.end = end

    def seek(self, offset: int, whence: int = os.SEEK_SET, /) -> int:
        if self.end is not None and whence == os.SEEK_END:
            return super().seek(self.end + offset)
        return super().seek(offset, whence)

    def read(self, size: int | None = -1, /) -> bytes:
        if self.end is not None:
            remaining = max(0, self.end - self.tell())
            size = remaining if size is None or size < 0 else min(size, remaining)
        return super().read(size)


def _check_zip_directory(source: io.BufferedReader, max_entries: int, max_metadata: int) -> None:
    # Use the same ZIP64 and prepended-data handling as the ZIP reader.
    end = getattr(zipfile, "_EndRecData")(source)
    if not end:
        raise zipfile.BadZipFile("File is not a zip file")
    signature, _, _, _, entries, size, offset, _, comment, boundary = end
    if size + len(comment) > max_metadata:
        raise ArchiveLimitError("Archive ZIP directory exceeds metadata size limit")
    if entries > max_entries:
        raise ArchiveLimitError("Archive contains too many files.")
    if signature == b"PK\x06\x06":
        # Older supported Python versions leave LOCATION at the ordinary EOCD.
        source.seek(boundary)
        if source.read(4) == b"PK\x05\x06":
            boundary -= 56 + 20  # ZIP64 end record and locator
        if boundary - size < offset:
            raise zipfile.BadZipFile("Bad ZIP64 central directory offset")
    cursor = boundary - size
    if cursor < 0:
        raise zipfile.BadZipFile("Bad offset for central directory")
    source.seek(cursor)
    # The EOCD entry count is untrusted. Bound actual records before ZipFile
    # reads the whole directory and constructs one object per entry.
    count = 0
    while cursor < boundary:
        header = source.read(46)
        if len(header) != 46 or header[:4] != b"PK\x01\x02":
            raise zipfile.BadZipFile("Invalid ZIP central directory entry")
        count += 1
        if count > max_entries:
            raise ArchiveLimitError("Archive contains too many files.")
        cursor += 46 + sum(struct.unpack_from("<3H", header, 28))
        if cursor > boundary:
            raise zipfile.BadZipFile("Truncated ZIP central directory entry")
        source.seek(cursor)


class _MetadataBudget:
    def __init__(self, max_bytes: int) -> None:
        self.remaining = max_bytes

    def consume(self, size: int) -> None:
        if size < 0 or size > self.remaining:
            raise ArchiveLimitError("Archive exceeds metadata size limit")
        self.remaining -= size


class _HeaderSource(Protocol):
    def read(self, size: int, /) -> bytes: ...
    def tell(self) -> int: ...
    def seek(self, offset: int, /) -> object: ...


class _HeaderReader(io.RawIOBase):
    """Charge header reads before the decoder requests memory."""

    def __init__(self, source: _HeaderSource, budget: _MetadataBudget) -> None:
        super().__init__()
        self.source = source
        self.budget = budget
        self.remaining = _MAX_HEADER_BYTES
        self.single_byte_reads = 0

    def read(self, size: int | None = -1, /) -> bytes:
        if size is None or size < 0:
            raise ArchiveLimitError("Archive requested an unbounded metadata read")
        if size > self.remaining:
            raise ArchiveLimitError("Archive header exceeds metadata size limit")
        if size == 1:
            self.single_byte_reads += 1
            if self.single_byte_reads > 16:
                raise ArchiveLimitError("Archive header exceeds metadata size limit")
        self.budget.consume(size)
        self.remaining -= size
        return self.source.read(size)

    def tell(self) -> int:
        return self.source.tell()

    def seek(self, offset: int, whence: int = os.SEEK_SET, /) -> int:
        if whence != os.SEEK_SET:
            raise ValueError("Archive metadata seeks must use absolute offsets")
        self.source.seek(offset)
        return self.source.tell()


class _BoundedTarInfo(tarfile.TarInfo):
    metadata_budget: _MetadataBudget

    def _apply_pax_info(self, pax_headers, encoding, errors) -> None:
        # TarInfo retains a copy of the PAX dictionary for every member.
        self.metadata_budget.consume(64 * len(pax_headers))
        getattr(super(), "_apply_pax_info")(pax_headers, encoding, errors)

    def _proc_member(self, tarfile: "tarfile.TarFile") -> "tarfile.TarInfo":
        # Nested PAX/GNU headers use TarInfo._fromtarfile on Python 3.14.
        # Guard processing itself so every header receives the shared budget.
        assert isinstance(tarfile, _BoundedTarFile)
        tarfile.header_depth += 1
        try:
            if tarfile.header_depth > 64:
                raise ArchiveLimitError("Archive TAR headers exceed nesting limit")
            self.metadata_budget = tarfile.metadata_budget
            member = getattr(super(), "_proc_member")(tarfile)
            if tarfile.header_depth == 1:
                tarfile.record_member(member)
            return member
        finally:
            tarfile.header_depth -= 1


class _BoundedTarFile(tarfile.TarFile):
    def __init__(
        self, *args, max_entries: int, max_metadata: int, max_payload: int, **kwargs
    ) -> None:
        self.max_entries = max_entries
        self.max_payload = max_payload
        self.entry_count = 0
        self.payload_size = 0
        self.metadata_budget = _MetadataBudget(max_metadata)
        self.max_extent = max_metadata + max_payload + max_entries * BLOCKSIZE
        self.header_depth = 0
        super().__init__(*args, tarinfo=_BoundedTarInfo, **kwargs)

    def next(self) -> tarfile.TarInfo | None:
        if self.offset < 0 or self.offset > self.max_extent:
            raise ArchiveLimitError("Archive TAR offset exceeds size limit")
        source = self.fileobj
        self.fileobj = _HeaderReader(source, self.metadata_budget)
        try:
            return super().next()
        finally:
            self.fileobj = source

    def record_member(self, member: tarfile.TarInfo) -> None:
        self.entry_count += 1
        if self.entry_count > self.max_entries:
            raise ArchiveLimitError("Archive contains too many files.")
        self.metadata_budget.consume(len(os.fsencode(member.name)))
        self.payload_size += max(0, member.size)
        if self.payload_size > self.max_payload:
            raise ArchiveLimitError("Archive exceeds maximum uncompressed size.")


def open_tar(path: Path, max_entries: int, max_metadata: int, max_payload: int) -> tarfile.TarFile:
    return getattr(_BoundedTarFile, "open")(
        str(path),
        "r:*",
        max_entries=max_entries,
        max_metadata=max_metadata,
        max_payload=max_payload,
    )


class _RarHeaderLimits(rarfile.CommonParser):
    def __init__(self, *args, max_entries: int, max_metadata: int) -> None:
        self._max_entries = max_entries
        self._remaining_blocks = 4 * max_entries + 16
        self._entries = 0
        self._metadata_budget = _MetadataBudget(max_metadata)
        super().__init__(*args)

    def _parse_block_header(self, fd):
        if self._remaining_blocks == 0:
            raise ArchiveLimitError("Archive RAR header count exceeds limit")
        self._remaining_blocks -= 1
        return super()._parse_block_header(_HeaderReader(fd, self._metadata_budget))

    def process_entry(self, fd, item) -> None:
        if item.type == rarfile.RAR_BLOCK_FILE:
            self._entries += 1
            if self._entries > self._max_entries:
                raise ArchiveLimitError("Archive contains too many files.")
        super().process_entry(fd, item)


class _BoundedRar3(_RarHeaderLimits, rarfile.RAR3Parser):
    def _parse_subblocks(self, h, hdata, pos):
        # Comment contents are unnecessary for staging and can require a helper.
        return len(hdata)

    def _read_comment_v3(self, inf, pwd=None):
        return None


class _BoundedRar5(_RarHeaderLimits, rarfile.RAR5Parser):
    def _load_comment(self, fd, item):
        return None


class _BoundedRarFile(rarfile.RarFile):
    def __init__(self, path: Path, max_entries: int, max_metadata: int, *, errors: str) -> None:
        self._max_entries = max_entries
        self._max_metadata = max_metadata
        super().__init__(path, errors=errors)

    def _parse(self) -> None:
        # rarfile selects its parser inside the constructor. Select the guarded
        # versions here and keep its native multi-volume handling.
        version, offset = rarfile._find_sfx_header(self._rarfile)
        if version == rarfile.RAR_V3:
            parser_type = _BoundedRar3
        elif version == rarfile.RAR_V5:
            parser_type = _BoundedRar5
        else:
            raise rarfile.NotRarFile("Not a RAR file")
        parser = parser_type(
            self._rarfile,
            self._password,
            self._crc_check,
            self._charset,
            self._strict,
            self._info_callback,
            offset,
            self._part_only,
            max_entries=self._max_entries,
            max_metadata=self._max_metadata,
        )
        self._file_parser = parser
        parser.parse()
        self.comment = parser.comment


def open_rar(
    path: Path, max_entries: int, max_metadata: int, *, errors: str = "stop"
) -> rarfile.RarFile:
    return _BoundedRarFile(path, max_entries, max_metadata, errors=errors)
