"""Isolated py7zr operations on untrusted archive indexes."""

import json
import struct
import sys
from pathlib import Path
from typing import BinaryIO

import py7zr
from py7zr import archiveinfo, exceptions
from py7zr.io import BytesIOFactory
from py7zr.py7zr import FileInfo

from dunamodmanager.core.archive_paths import (
    MAGIC_7Z,
    find_archive_member,
    reject_conflicting_member_destinations,
    safe_extract_path,
    validate_member_name,
)
from dunamodmanager.core.archive_process import ArchiveLimitError, ArchiveWorkerExit

_MAX_SOLID_INSPECTION_BYTES = 64 * 1024 * 1024
_DECOMPRESSION_LIMIT_ERROR = getattr(exceptions, "DecompressionBombError", ArchiveLimitError)


def _check_7z_limits(
    szf: py7zr.SevenZipFile, max_files: int, max_uncompressed_size: int
) -> list[FileInfo]:
    files = szf.list()
    if len(files) > max_files:
        raise ValueError("Archive contains too many files.")
    total_size = sum(f.uncompressed for f in files)
    if total_size > max_uncompressed_size:
        raise ValueError("Archive exceeds maximum uncompressed size.")
    return files


def _validate_7z_entries(
    szf: py7zr.SevenZipFile, target_dir: Path, max_files: int, max_uncompressed_size: int
) -> None:
    resolved_target = target_dir.resolve()
    members = _check_7z_limits(szf, max_files, max_uncompressed_size)
    reject_conflicting_member_destinations((m.filename, m.is_directory) for m in members)
    for member in members:
        safe_extract_path(member.filename, target_dir, resolved_target)
        if not (member.is_file or member.is_directory):
            raise ValueError(f"Archive contains an unsupported entry type: {member.filename}")


def _limit_decoder_indexes(max_entries: int, max_metadata: int) -> None:
    # py7zr builds its index in the constructor. These hooks run before the
    # file-list allocation and encoded-header decode, in this process only.
    class BoundedFilesInfo(archiveinfo.FilesInfo):
        def _read(self, fp: BinaryIO) -> None:
            position = fp.tell()
            if archiveinfo.read_uint64(fp) > max_entries:
                raise ArchiveLimitError("Archive contains too many files.")
            fp.seek(position)
            super()._read(fp)

    class BoundedHeaderStreams(archiveinfo.HeaderStreamsInfo):
        @classmethod
        def retrieve(cls, file: BinaryIO):
            streams = super().retrieve(file)
            decoded = sum(sum(folder.unpacksizes) for folder in streams.unpackinfo.folders)
            packed = sum(streams.packinfo.packsizes)
            if max(decoded, packed) > max_metadata:
                raise ArchiveLimitError("Archive 7z header exceeds metadata size limit")
            return streams

    archiveinfo.FilesInfo = BoundedFilesInfo
    archiveinfo.HeaderStreamsInfo = BoundedHeaderStreams


def _process(
    operation: str,
    path: Path,
    argument: str,
    read_limit: int,
    max_files: int,
    max_metadata: int,
    max_payload: int,
) -> bytes:
    with path.open("rb") as source:
        start = source.read(32)
        if len(start) == 32 and start.startswith(MAGIC_7Z):
            _, header_size = struct.unpack_from("<QQ", start, 12)
            if header_size > max_metadata:
                raise ArchiveLimitError("Archive 7z header exceeds metadata size limit")
        source.seek(0)
        # A solid stream may contain other files before the requested member.
        # Bound decoding separately from the bytes captured for that member.
        opened = (
            py7zr.SevenZipFile(
                source, max_extract_size=max(_MAX_SOLID_INSPECTION_BYTES, read_limit)
            )
            if operation == "member"
            else py7zr.SevenZipFile(source)
        )
        with opened:
            if operation == "list":
                names = opened.getnames()
                if len(names) > max_files:
                    raise ArchiveLimitError("Archive contains too many files.")
                if sum(len(name.encode("utf-8")) for name in names) > max_metadata:
                    raise ArchiveLimitError("Archive inventory exceeds metadata size limit")
                return json.dumps(names).encode("utf-8")

            if operation in ("preflight", "extract"):
                if argument:
                    _validate_7z_entries(opened, Path(argument), max_files, max_payload)
                else:
                    _check_7z_limits(opened, max_files, max_payload)
                if operation == "extract":
                    opened.extractall(path=argument)
                return b""

            members = _check_7z_limits(opened, max_files, max_payload)
            info = find_archive_member(members, lambda item: item.filename, argument)
            validate_member_name(info.filename)
            if not info.is_file:
                raise ValueError("Metadata archive member must be a regular file")
            if info.uncompressed > read_limit:
                raise ArchiveLimitError("Archive metadata exceeds size limit")
            factory = BytesIOFactory(limit=read_limit + 1)
            opened.extract(targets=[info.filename], factory=factory)
            if len(factory.products) != 1:
                raise ValueError("Archive metadata member is missing or ambiguous")
            product = next(iter(factory.products.values()))
            product.seek(0)
            data = product.read(read_limit + 1)
            if len(data) > read_limit:
                raise ArchiveLimitError("Archive metadata exceeds size limit")
            return data


def main() -> int:
    operation, path, argument, read_limit, entries, metadata, payload = sys.argv[1:]
    max_files = int(entries)
    max_metadata = int(metadata)
    max_payload = int(payload)
    _limit_decoder_indexes(max_files, max_metadata)
    try:
        sys.stdout.buffer.write(
            _process(
                operation,
                Path(path),
                argument,
                int(read_limit),
                max_files,
                max_metadata,
                max_payload,
            )
        )
    except (ArchiveLimitError, _DECOMPRESSION_LIMIT_ERROR, MemoryError) as error:
        print(str(error) or "Archive helper exceeded memory limit", file=sys.stderr)
        return ArchiveWorkerExit.LIMIT
    except ValueError as error:
        print(error, file=sys.stderr)
        return ArchiveWorkerExit.VALIDATION
    except KeyError as error:
        if operation == "member":
            return ArchiveWorkerExit.MEMBER_MISSING
        print(error, file=sys.stderr)
        return ArchiveWorkerExit.FORMAT
    except OSError as error:
        if error.errno is not None:
            print(json.dumps([error.errno, str(error)]), file=sys.stderr)
            return ArchiveWorkerExit.IO_ERROR
        print(error, file=sys.stderr)
        return ArchiveWorkerExit.FORMAT
    except Exception as error:
        print(error, file=sys.stderr)
        return ArchiveWorkerExit.FORMAT
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
