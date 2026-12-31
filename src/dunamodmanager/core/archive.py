import errno
import fcntl
import io
import json
import logging
import os
import shutil
import stat
import struct
import sys
import tarfile
import tempfile
import zipfile
import zlib
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager
from itertools import chain
from pathlib import Path
from typing import BinaryIO

import py7zr
import py7zr.exceptions
import rarfile

from dunamodmanager.core.archive_metadata import open_rar, open_tar, open_zip
from dunamodmanager.core.archive_paths import (
    find_archive_member as _find_archive_member,
)
from dunamodmanager.core.archive_paths import (
    is_absolute_member_path,
    normalize_member_path,
    reject_conflicting_member_destinations,
    reject_reserved_metadata_path,
)
from dunamodmanager.core.archive_paths import (
    safe_extract_path as _safe_extract_path,
)
from dunamodmanager.core.archive_paths import (
    validate_member_name as _validate_member_name,
)
from dunamodmanager.core.archive_process import (
    ArchiveLimitError,
    ArchiveWorkerExit,
    run_archive_helper,
)
from dunamodmanager.core.constants.archive import (
    JAVA_MOD_EXTENSION,
    MAGIC_7Z,
    MAGIC_BZIP2,
    MAGIC_GZIP,
    MAGIC_RAR,
    MAGIC_TAR_USTAR,
    MAGIC_XZ,
    MAGIC_ZIP,
    MAGIC_ZIP_EOCD,
    MAX_ARCHIVE_FILES,
    MAX_UNCOMPRESSED_SIZE_BYTES,
    TAR_ARCHIVE_EXTENSIONS,
)
from dunamodmanager.core.utils.fs import reject_manager_metadata_path
from dunamodmanager.core.utils.timing import timed

logger = logging.getLogger(__name__)

MAX_UNCOMPRESSED_SIZE = MAX_UNCOMPRESSED_SIZE_BYTES
MAX_FILES = MAX_ARCHIVE_FILES
MAX_INSPECTION_MEMBER_BYTES = 8 * 1024 * 1024
MAX_ARCHIVE_METADATA_BYTES = 64 * 1024 * 1024
MAX_NATIVE_LIST_OUTPUT = 64 * 1024 * 1024
_MAX_NATIVE_LIST_LINE_BYTES = 256 * 1024
ARCHIVE_INSPECTION_TIMEOUT = 45
ARCHIVE_EXTRACTION_TIMEOUT = 600
ARCHIVE_HELPER_MEMORY = 1024 * 1024 * 1024


class InvalidArchiveError(ValueError):
    """A recognized archive could not be read by its extractor."""


class _NativeArchiveListingError(InvalidArchiveError):
    """The native extractor could not produce a verifiable archive listing."""


class RarExtractorUnavailableError(ValueError):
    """No working external decompressor was available for a RAR member."""


def _check_zip_limits(zf: zipfile.ZipFile) -> None:
    infolist = zf.infolist()
    if len(infolist) > MAX_FILES:
        raise ArchiveLimitError("Archive contains too many files.")
    total_size = sum(f.file_size for f in infolist)
    if total_size > MAX_UNCOMPRESSED_SIZE:
        raise ArchiveLimitError("Archive exceeds maximum uncompressed size.")


def _check_rar_limits(rf: rarfile.RarFile) -> None:
    infolist = rf.infolist()
    if len(infolist) > MAX_FILES:
        raise ArchiveLimitError("Archive contains too many files.")
    total_size = sum(f.file_size for f in infolist)
    if total_size > MAX_UNCOMPRESSED_SIZE:
        raise ArchiveLimitError("Archive exceeds maximum uncompressed size.")


def _validate_extracted_containment(target_dir: Path) -> bool:
    """Validate that all extracted files and symlinks are strictly contained within target_dir
    and respect file count and uncompressed size quotas.

    Returns True if any extracted file or directory name contains backslashes ('\\').
    """
    resolved_target = target_dir.resolve()
    has_backslashes = False
    total_files = 0
    total_size = 0
    for root, dirs, files in os.walk(target_dir):
        total_files += len(files)
        if total_files > MAX_FILES:
            raise ArchiveLimitError("Archive contains too many files.")
        for item_name in files + dirs:
            reject_manager_metadata_path(item_name)
            if "\\" in item_name:
                has_backslashes = True
            p = Path(root) / item_name
            if p.is_symlink():
                try:
                    target = p.resolve()
                except (OSError, RuntimeError) as e:
                    logger.debug("Unlinking unresolvable or circular symlink %s: %s", p, e)
                    p.unlink(missing_ok=True)
                    continue
                if not target.is_relative_to(resolved_target):
                    p.unlink(missing_ok=True)
                    raise ValueError(f"Path traversal detected via symlink: {item_name}")
            else:
                try:
                    p_resolved = p.resolve()
                except OSError as e:
                    logger.debug("Path resolution failed for '%s' during safety check: %s", p, e)
                    p_resolved = p
                if not p_resolved.is_relative_to(resolved_target):
                    raise ValueError(f"Path traversal detected: {item_name}")
                if p.is_file() and not p.is_symlink():
                    try:
                        total_size += p.stat().st_size
                    except OSError as e:
                        logger.debug("Failed getting file size for '%s': %s", p, e)
                    if total_size > MAX_UNCOMPRESSED_SIZE:
                        raise ArchiveLimitError("Archive exceeds maximum uncompressed size.")
    return has_backslashes


def _normalize_extracted_tree(target_dir: Path) -> None:
    """
    Post-extraction pass to ensure any files or folders with backslashes
    are converted to nested directory paths in a single bottom-up traversal.
    """
    _validate_extracted_containment(target_dir)
    resolved_target = target_dir.resolve()
    for root, dirs, files in os.walk(target_dir, topdown=False):
        for name in files:
            if "\\" in name:
                old_path = Path(root) / name
                rel = old_path.relative_to(target_dir)
                clean_rel_str = str(rel).replace("\\", "/")
                new_dest = (target_dir / clean_rel_str).resolve()
                if not new_dest.is_relative_to(resolved_target):
                    raise ValueError(f"Path traversal detected in backslash normalization: {name}")
                new_dest.parent.mkdir(parents=True, exist_ok=True)
                if os.path.lexists(new_dest):
                    raise ValueError(
                        f"Archive contains conflicting entries mapping to '{clean_rel_str}': "
                        f"'{name}'"
                    )
                shutil.move(str(old_path), str(new_dest))

        for name in dirs:
            if "\\" in name:
                old_dir = Path(root) / name
                rel = old_dir.relative_to(target_dir)
                clean_rel_str = str(rel).replace("\\", "/")
                new_dest = (target_dir / clean_rel_str).resolve()
                if not new_dest.is_relative_to(resolved_target):
                    raise ValueError(f"Path traversal detected in backslash normalization: {name}")
                if not new_dest.exists():
                    new_dest.mkdir(parents=True, exist_ok=True)
                if old_dir.exists():
                    for item in list(old_dir.iterdir()):
                        dest_item = new_dest / item.name
                        if not dest_item.exists():
                            shutil.move(str(item), str(dest_item))
                    try:
                        old_dir.rmdir()
                    except OSError as e:
                        logger.debug(
                            "Failed to rmdir '%s' during backslash normalization: %s", old_dir, e
                        )


def detect_archive_format(archive_path: Path) -> str:
    """
    Detect archive format using magic bytes first, falling back to file extension.
    Returns one of: 'zip', '7z', 'rar', 'tar', or 'unknown'.
    """
    if not archive_path.exists() or not archive_path.is_file():
        return "unknown"

    try:
        with open(archive_path, "rb") as f:
            header = f.read(512)
    except OSError as e:
        logger.debug("Failed to read header from '%s': %s", archive_path, e)
        header = b""

    # Magic byte inspection
    if any(header.startswith(sig) for sig in MAGIC_ZIP):
        return "zip"
    if header.startswith(MAGIC_7Z):
        return "7z"
    if header.startswith(MAGIC_RAR):
        return "rar"
    if (
        header.startswith(MAGIC_GZIP)
        or header.startswith(MAGIC_BZIP2)
        or header.startswith(MAGIC_XZ)
        or (len(header) >= 262 and header[257:262] == MAGIC_TAR_USTAR)
    ):
        return "tar"

    # Fallback to extension
    suffix = archive_path.suffix.lower()
    name = archive_path.name.lower()
    if suffix == ".zip":
        return "zip"
    if suffix == ".7z":
        return "7z"
    if suffix == ".rar":
        return "rar"
    if name.endswith(TAR_ARCHIVE_EXTENSIONS):
        return "tar"

    return "unknown"


def _archive_format_for_validation(archive_path: Path, expected_filename: str | None) -> str:
    fmt = detect_archive_format(archive_path)
    if fmt != "unknown" or not expected_filename:
        return fmt
    lower_name = expected_filename.lower()
    if lower_name.endswith(".zip"):
        return "zip"
    if lower_name.endswith(".7z"):
        return "7z"
    if lower_name.endswith(".rar"):
        return "rar"
    if lower_name.endswith(TAR_ARCHIVE_EXTENSIONS):
        return "tar"
    return "unknown"


def is_archive_file_ready(path: Path, *, sample_bytes: int = 16) -> bool:
    """Return True if path is a non-empty, readable, unlocked regular file with stable size."""
    try:
        st_before = path.stat()
        if not stat.S_ISREG(st_before.st_mode) or st_before.st_size <= 0:
            return False
        with open(path, "rb") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            try:
                handle.read(sample_bytes)
                st_after = os.fstat(handle.fileno())
            finally:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError as unlock_err:
                    logger.debug("Failed releasing shared lock on %s: %s", path, unlock_err)
            return st_after.st_size > 0 and st_after.st_size == st_before.st_size
    except (BlockingIOError, OSError) as err:
        logger.debug("Archive readiness check failed for %s: %s", path, err)
        return False


def validate_archive_integrity(
    archive_path: Path,
    *,
    expected_filename: str | None = None,
    verify_checksums: bool = True,
    require_payload: bool = False,
) -> None:
    """Validate that a downloaded archive is non-empty and readable in its format."""
    if not archive_path.is_file():
        raise InvalidArchiveError(f"Archive file does not exist: {archive_path.name}")
    if archive_path.stat().st_size <= 0:
        raise InvalidArchiveError("Downloaded archive is empty")

    fmt = _archive_format_for_validation(archive_path, expected_filename)
    if fmt == "zip":
        try:
            with open_zip(archive_path, MAX_FILES, MAX_ARCHIVE_METADATA_BYTES) as zf:
                _check_zip_limits(zf)
                if require_payload and not any(not info.is_dir() for info in zf.infolist()):
                    raise InvalidArchiveError("Archive contains no files")
                if verify_checksums:
                    total_read = 0
                    for info in zf.infolist():
                        if info.is_dir() or (info.flag_bits & 0x1):
                            continue
                        with zf.open(info, "r") as member:
                            while chunk := member.read(
                                min(1024 * 1024, MAX_UNCOMPRESSED_SIZE - total_read + 1)
                            ):
                                total_read += len(chunk)
                                if total_read > MAX_UNCOMPRESSED_SIZE:
                                    raise ArchiveLimitError(
                                        "Archive exceeds maximum uncompressed size."
                                    )
        except (
            zipfile.BadZipFile,
            ArchiveLimitError,
            EOFError,
            zlib.error,
            OSError,
            NotImplementedError,
        ) as exc:
            raise InvalidArchiveError(f"Invalid ZIP archive: {exc}") from exc
    elif fmt == "7z":
        try:
            with py7zr.SevenZipFile(archive_path, mode="r") as szf:
                if require_payload:
                    if not any(not info.is_directory for info in szf.list()):
                        raise InvalidArchiveError("Archive contains no files")
                else:
                    szf.getnames()
                if verify_checksums:
                    bad = szf.testzip()
                    if bad is not None:
                        raise InvalidArchiveError(f"Corrupt 7z archive member: {bad}")
        except py7zr.exceptions.PasswordRequired:
            return
        except InvalidArchiveError:
            raise
        except (
            py7zr.exceptions.Bad7zFile,
            py7zr.exceptions.CrcError,
            EOFError,
            OSError,
            ValueError,
            zlib.error,
        ) as exc:
            raise InvalidArchiveError(f"Invalid 7z archive: {exc}") from exc
    elif fmt == "rar":
        try:
            with open_rar(
                archive_path, MAX_FILES, MAX_ARCHIVE_METADATA_BYTES, errors="strict"
            ) as rf:
                _check_rar_limits(rf)
                if require_payload and not any(info.is_file() for info in rf.infolist()):
                    raise InvalidArchiveError("Archive contains no files")
                if verify_checksums:
                    bad = rf.testrar()
                    if bad is not None:
                        raise InvalidArchiveError(f"Corrupt RAR archive member: {bad}")
        except RarExtractorUnavailableError, rarfile.RarCannotExec:
            return
        except InvalidArchiveError:
            raise
        except (rarfile.Error, ArchiveLimitError, EOFError, OSError, ValueError) as exc:
            raise InvalidArchiveError(f"Invalid RAR archive: {exc}") from exc
    elif fmt == "tar":
        try:
            with open_tar(
                archive_path, MAX_FILES, MAX_ARCHIVE_METADATA_BYTES, MAX_UNCOMPRESSED_SIZE
            ) as tf:
                total_read = 0
                has_payload = False
                for member in tf:
                    if not member.isfile():
                        continue
                    has_payload = True
                    if not verify_checksums:
                        continue
                    extracted = tf.extractfile(member)
                    if extracted is None:
                        continue
                    with extracted:
                        while chunk := extracted.read(
                            min(1024 * 1024, MAX_UNCOMPRESSED_SIZE - total_read + 1)
                        ):
                            total_read += len(chunk)
                            if total_read > MAX_UNCOMPRESSED_SIZE:
                                raise ArchiveLimitError(
                                    "Archive exceeds maximum uncompressed size."
                                )
                if require_payload and not has_payload:
                    raise InvalidArchiveError("Archive contains no files")
        except (tarfile.TarError, ArchiveLimitError, EOFError, zlib.error, OSError) as exc:
            raise InvalidArchiveError(f"Invalid TAR archive: {exc}") from exc
    elif require_payload:
        raise InvalidArchiveError("Unsupported archive format")


def _zip_directory_prefix(source: BinaryIO, eocd_offset: int, record: bytes) -> int | None:
    """Validate a single-disk directory and return its absolute ZIP payload start.

    Unsupported ZIP64 and multi-disk records are left untouched by sanitation.
    """
    disk, cd_disk, disk_entries, entries, cd_size, cd_offset = struct.unpack_from(
        "<4H2L", record, 4
    )
    if (
        disk != 0
        or cd_disk != 0
        or disk_entries != entries
        or entries == 0xFFFF
        or cd_size == 0xFFFFFFFF
        or cd_offset == 0xFFFFFFFF
    ):
        return None
    if entries > MAX_FILES or cd_size > MAX_ARCHIVE_METADATA_BYTES:
        raise ArchiveLimitError("Archive ZIP directory exceeds inspection limits")
    cd_start = eocd_offset - cd_size
    prefix = cd_start - cd_offset
    if prefix < 0 or (entries == 0 and (cd_size != 0 or cd_offset != 0)):
        return None
    cursor = cd_start
    for _ in range(entries):
        if cursor + 46 > eocd_offset:
            return None
        source.seek(cursor)
        header = source.read(46)
        if len(header) != 46 or header[:4] != b"PK\x01\x02":
            return None
        name_len, extra_len, comment_len, start_disk = struct.unpack_from("<4H", header, 28)
        local_offset = int.from_bytes(header[42:46], "little")
        if start_disk != 0 or local_offset + prefix >= cd_start:
            return None
        cursor += 46 + name_len + extra_len + comment_len
    return prefix if cursor == eocd_offset else None


def find_zip_valid_size(archive_path: Path) -> int | None:
    """Return a validated absolute ZIP end before trailing junk, otherwise None.

    Search is bounded to the final 65 KiB. Prefer the outer directory over ZIPs
    embedded in members or comments by comparing their absolute payload starts.
    """
    try:
        with open(archive_path, "rb") as source:
            file_size = source.seek(0, os.SEEK_END)
            read_size = min(file_size, 65536 + 22)
            source.seek(file_size - read_size)
            data = source.read(read_size)
            best: tuple[int, int, int] | None = None
            remaining_checks = 4 * MAX_FILES
            pos = data.rfind(MAGIC_ZIP_EOCD)
            while pos != -1:
                if pos + 22 <= len(data):
                    comment_len = int.from_bytes(data[pos + 20 : pos + 22], "little")
                    eocd_offset = file_size - read_size + pos
                    end = eocd_offset + 22 + comment_len
                    if end <= file_size:
                        # Do not mistake an embedded ordinary ZIP for an outer
                        # container whose directory layout we cannot repair.
                        if eocd_offset >= 20:
                            source.seek(eocd_offset - 20)
                            if source.read(4) == b"PK\x06\x07":
                                return None
                        if data[pos + 4 : pos + 8] != bytes(4):
                            return None
                        entries = int.from_bytes(data[pos + 10 : pos + 12], "little")
                        remaining_checks -= entries
                        if remaining_checks < 0:
                            raise ArchiveLimitError(
                                "Archive ZIP directory exceeds inspection work limit"
                            )
                        prefix = _zip_directory_prefix(source, eocd_offset, data[pos : pos + 22])
                        if prefix is None:
                            cd_size = int.from_bytes(data[pos + 12 : pos + 16], "little")
                            cd_offset = int.from_bytes(data[pos + 16 : pos + 20], "little")
                            if entries and cd_offset + cd_size <= eocd_offset:
                                # A damaged outer directory must not be repaired
                                # by publishing one of its readable inner ZIPs.
                                return None
                        if prefix is not None:
                            if best is not None and end < best[1] and best[2] == 0:
                                # An empty appended ZIP and a fake empty EOCD in
                                # junk are indistinguishable. Preserve both.
                                return None
                            if best is None or (prefix < best[0] and end >= best[1]):
                                best = (prefix, end, entries)
                pos = data.rfind(MAGIC_ZIP_EOCD, 0, pos)
            if best is not None and best[1] < file_size:
                return best[1]
    except OSError as e:
        logger.debug("Failed inspecting ZIP boundaries in '%s': %s", archive_path, e)
    return None


def sanitize_archive(archive_path: Path) -> bool:
    """
    Remove trailing ZIP garbage using a validated, atomically replaced working copy.
    Return True after repair; preserve the original bytes on validation/I/O failure.
    """
    valid_size = find_zip_valid_size(archive_path)
    working_path: Path | None = None
    if valid_size is not None and valid_size > 0:
        try:
            with (
                open(archive_path, "rb") as source,
                tempfile.NamedTemporaryFile(
                    dir=archive_path.parent, prefix=f".{archive_path.name}.", delete=False
                ) as target,
            ):
                working_path = Path(target.name)
                remaining = valid_size
                while remaining:
                    chunk = source.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise OSError("Archive ended before its validated ZIP boundary")
                    target.write(chunk)
                    remaining -= len(chunk)
                target.flush()
                os.fsync(target.fileno())
            with open_zip(working_path, MAX_FILES, MAX_ARCHIVE_METADATA_BYTES) as repaired:
                _check_zip_limits(repaired)
                if repaired.testzip() is not None:
                    raise zipfile.BadZipFile("Repaired archive failed its CRC check")
            os.replace(working_path, archive_path)
            logger.info("Sanitized archive %s to %s bytes", archive_path.name, valid_size)
            return True
        except (
            OSError,
            zipfile.BadZipFile,
            RuntimeError,
            ValueError,
            NotImplementedError,
            EOFError,
            zlib.error,
        ) as e:
            logger.warning("Failed to sanitize archive %s: %s", archive_path, e)
        finally:
            if working_path is not None:
                try:
                    working_path.unlink(missing_ok=True)
                except OSError as error:
                    logger.warning(
                        "Failed removing archive repair copy %s: %s", working_path, error
                    )
    return False


def _copy_archive_stream(read: Callable[[int], bytes], target: BinaryIO, total_size: int) -> int:
    while chunk := read(min(1024 * 1024, MAX_UNCOMPRESSED_SIZE - total_size + 1)):
        total_size += len(chunk)
        if total_size > MAX_UNCOMPRESSED_SIZE:
            raise ArchiveLimitError("Archive exceeds maximum uncompressed size.")
        target.write(chunk)
    return total_size


def _extract_zip_members(zf: zipfile.ZipFile, target_dir: Path) -> bool:
    _check_zip_limits(zf)
    infolist = zf.infolist()
    reject_conflicting_member_destinations(
        (m.filename, m.is_dir() or m.filename.endswith(("/", "\\"))) for m in infolist
    )
    resolved_target = target_dir.resolve()
    verified_dirs: set[Path] = {resolved_target}
    no_follow_flag = getattr(os, "O_NOFOLLOW", 0)

    def _open_nofollow(path: str, flags: int) -> int:
        return os.open(path, flags | no_follow_flag, 0o644)

    has_backslashes = False
    total_size = 0
    for member in infolist:
        if "\\" in member.filename:
            has_backslashes = True
        clean_name = normalize_member_path(member.filename)
        if is_absolute_member_path(member.filename) or ".." in clean_name.split("/"):
            raise ValueError(f"Path traversal detected: {member.filename}")
        reject_reserved_metadata_path(clean_name)
        if not clean_name:
            continue
        dest = resolved_target / clean_name
        is_dir = member.is_dir() or member.filename.endswith(("/", "\\"))
        if is_dir:
            if dest not in verified_dirs:
                resolved_dest = dest.resolve()
                if not resolved_dest.is_relative_to(resolved_target):
                    raise ValueError(f"Path traversal detected: {member.filename}")
                resolved_dest.mkdir(parents=True, exist_ok=True)
                cur = resolved_dest
                while cur != resolved_target and cur not in verified_dirs:
                    verified_dirs.add(cur)
                    cur = cur.parent
        else:
            parent = dest.parent
            if parent not in verified_dirs:
                resolved_parent = parent.resolve()
                if not resolved_parent.is_relative_to(resolved_target):
                    raise ValueError(f"Path traversal detected: {member.filename}")
                resolved_parent.mkdir(parents=True, exist_ok=True)
                cur = resolved_parent
                while cur != resolved_target and cur not in verified_dirs:
                    verified_dirs.add(cur)
                    cur = cur.parent
                dest = resolved_parent / dest.name
            try:
                target_file = open(dest, "wb", opener=_open_nofollow)
            except OSError as err:
                if err.errno == errno.ELOOP:
                    raise ValueError(f"Path traversal detected: {member.filename}") from err
                raise
            with zf.open(member) as source, target_file as target:
                total_size = _copy_archive_stream(source.read, target, total_size)
    return has_backslashes


def _extract_zip(archive_path: Path, target_dir: Path) -> bool:
    """Extract a ZIP archive securely using a valid prefix when trailing junk is present."""
    try:
        with open_zip(archive_path, MAX_FILES, MAX_ARCHIVE_METADATA_BYTES) as zf:
            return _extract_zip_members(zf, target_dir)
    except zipfile.BadZipFile as e:
        zip_error = e
        logger.warning(
            "Initial ZIP extraction failed for %s (%s), checking recoverable prefix...",
            archive_path.name,
            e,
        )

    # Read a validated prefix without rewriting the source archive on disk.
    valid_size = find_zip_valid_size(archive_path)
    if valid_size is not None and valid_size > 0:
        try:
            with open_zip(
                archive_path, MAX_FILES, MAX_ARCHIVE_METADATA_BYTES, end=valid_size
            ) as zf:
                return _extract_zip_members(zf, target_dir)
        except zipfile.BadZipFile as prefix_error:
            zip_error = prefix_error
            logger.warning(
                "Recoverable ZIP prefix extraction failed for %s (%s)",
                archive_path.name,
                prefix_error,
            )

    # Fallback to py7zr which handles various zip container discrepancies
    logger.info("Falling back to py7zr for extraction of %s", archive_path.name)
    try:
        _run_py7zr("extract", archive_path, str(target_dir))
    except py7zr.exceptions.Bad7zFile as error:
        raise zip_error from error
    return _validate_extracted_containment(target_dir)


def _run_py7zr(
    operation: str, archive_path: Path, argument: str = "", *, max_bytes: int = 0
) -> bytes:
    # py7zr strictly requires the 7z signature at offset 0; fail fast before
    # spawning an isolated worker process for non-7z fallback probes.
    with archive_path.open("rb") as probe:
        if probe.read(len(MAGIC_7Z)) != MAGIC_7Z:
            raise py7zr.exceptions.Bad7zFile("not a 7z file")
    result = run_archive_helper(
        [
            sys.executable,
            "-m",
            "dunamodmanager.core.archive_7z",
            operation,
            str(archive_path),
            argument,
            str(max_bytes),
            str(MAX_FILES),
            str(MAX_ARCHIVE_METADATA_BYTES),
            str(MAX_UNCOMPRESSED_SIZE),
        ],
        max_output=MAX_NATIVE_LIST_OUTPUT if operation == "list" else max_bytes + 64 * 1024,
        timeout=ARCHIVE_EXTRACTION_TIMEOUT
        if operation == "extract"
        else ARCHIVE_INSPECTION_TIMEOUT,
        memory=ARCHIVE_HELPER_MEMORY,
    )
    if result.returncode == 0:
        return result.stdout
    error = result.stderr.decode("utf-8", errors="replace").strip()
    if result.returncode == ArchiveWorkerExit.LIMIT:
        raise ArchiveLimitError(error)
    if result.returncode == ArchiveWorkerExit.VALIDATION:
        raise ValueError(error)
    if result.returncode == ArchiveWorkerExit.MEMBER_MISSING:
        raise KeyError(argument)
    if result.returncode == ArchiveWorkerExit.IO_ERROR:
        errno, message = json.loads(error)
        raise OSError(errno, message)
    if result.returncode == ArchiveWorkerExit.FORMAT:
        raise py7zr.exceptions.Bad7zFile(error)
    raise InvalidArchiveError(
        f"Archive 7z helper failed with exit code {result.returncode}: {error}"
    )


def _extract_7z_native(archive_path: Path, target_dir: Path) -> bool:
    """
    Attempt to extract a 7z archive using system '7z' or '7za' binary.
    Returns True if native extraction succeeded, False if unavailable or failed.
    """
    binary = shutil.which("7z") or shutil.which("7za") or shutil.which("7zr")
    if not binary:
        return False

    try:
        cmd = [binary, "x", "-y", f"-o{target_dir}", "--", str(archive_path)]
        res = run_archive_helper(
            cmd,
            max_output=1024 * 1024,
            timeout=ARCHIVE_EXTRACTION_TIMEOUT,
            memory=ARCHIVE_HELPER_MEMORY,
        )
        if res.returncode != 0:
            logger.debug("Native 7z extraction returned code %d: %s", res.returncode, res.stderr)
            return False
        return True
    except ArchiveLimitError:
        raise
    except OSError as e:
        logger.debug("Native 7z extraction process failed: %s", e)
        return False


class _NativeListingBudget:
    """Stop the helper as soon as listing lines exceed the inspection budget."""

    def __init__(self, *, entries_only: bool) -> None:
        self.in_entries = entries_only
        self.line = bytearray()
        self.entries = 0
        self.name_bytes = 0

    def feed(self, chunk: bytes) -> None:
        start = 0
        while start < len(chunk):
            end = chunk.find(b"\n", start)
            self.line.extend(chunk[start:] if end < 0 else chunk[start:end])
            if len(self.line) > _MAX_NATIVE_LIST_LINE_BYTES:
                raise ArchiveLimitError("Archive native listing exceeds line size limit")
            if end < 0:
                return
            if not self.in_entries:
                self.in_entries = self.line in (b"----------", b"----------\r")
            elif self.line.startswith(b"Path = "):
                self.entries += 1
                self.name_bytes += len(self.line.rstrip(b"\r")) - len(b"Path = ")
                if self.entries > MAX_FILES:
                    raise ArchiveLimitError("Archive contains too many files.")
                if self.name_bytes > MAX_ARCHIVE_METADATA_BYTES:
                    raise ArchiveLimitError("Archive inventory exceeds metadata size limit")
            self.line.clear()
            start = end + 1


def _check_7z_native_limits(archive_path: Path, target_dir: Path | None = None) -> None:
    """Preflight check archive limits using native 7z list command."""
    binary = shutil.which("7z") or shutil.which("7za") or shutil.which("7zr")
    if not binary:
        raise _NativeArchiveListingError("Archive preflight requires a working 7z executable.")
    try:
        cmd = [binary, "l", "-slt", "--", str(archive_path)]
        res = run_archive_helper(
            cmd,
            max_output=MAX_NATIVE_LIST_OUTPUT,
            timeout=ARCHIVE_INSPECTION_TIMEOUT,
            memory=ARCHIVE_HELPER_MEMORY,
            check_stdout=_NativeListingBudget(entries_only=False).feed,
        )
    except OSError as e:
        raise _NativeArchiveListingError(
            "Archive preflight could not list entries using 7z."
        ) from e
    if res.returncode != 0:
        raise _NativeArchiveListingError(
            f"Archive preflight failed with 7z exit code {res.returncode}."
        )

    # The first Path field describes the container. The entry section describes its members.
    total_size = 0
    file_count = 0
    entry: dict[str, str] = {}
    member_entries: list[tuple[str, bool]] = []
    resolved_target = target_dir.resolve() if target_dir is not None else None
    lines = _native_listing_lines(res.stdout)
    if not any(line == "----------" for line in lines):
        raise _NativeArchiveListingError("Archive preflight received an invalid 7z listing.")
    for line in chain(lines, ("",)):
        if line:
            key, separator, value = line.partition(" = ")
            if not separator or key in entry:
                raise _NativeArchiveListingError("Archive preflight received an invalid 7z entry.")
            if len(entry) == 64:
                raise ArchiveLimitError("Archive native listing exceeds entry metadata limit")
            entry[key] = value
            continue
        if not entry:
            continue
        path = entry.get("Path")
        size = entry.get("Size", "")
        if not path or not size.isascii() or not size.isdecimal():
            raise _NativeArchiveListingError("Archive preflight received an invalid 7z entry.")
        file_count += 1
        if file_count > MAX_FILES:
            raise ArchiveLimitError("Archive contains too many files.")
        if len(size) > 20:
            raise ArchiveLimitError("Archive exceeds maximum uncompressed size.")
        total_size += int(size)
        if total_size > MAX_UNCOMPRESSED_SIZE:
            raise ArchiveLimitError("Archive exceeds maximum uncompressed size.")
        attributes = entry.get("Attributes", "").split()
        if any(token.startswith("l") or "L" in token for token in attributes) or any(
            key in entry for key in ("Symbolic Link", "Hard Link", "Reparse Point")
        ):
            raise ValueError(f"Archive contains an unsupported link entry: {path}")
        is_dir = entry.get("Folder") == "+" or any(token.startswith("D") for token in attributes)
        member_entries.append((path, is_dir))
        if target_dir is not None:
            _safe_extract_path(path, target_dir, resolved_target)
        entry.clear()
    reject_conflicting_member_destinations(member_entries)


def _preflight_7z_limits(archive_path: Path, target_dir: Path | None = None) -> None:
    """Check limits and paths for 7z archive via py7zr, falling back to native 7z."""
    try:
        _run_py7zr("preflight", archive_path, str(target_dir) if target_dir is not None else "")
        return
    except ArchiveLimitError:
        raise
    except (py7zr.exceptions.Bad7zFile, OSError, InvalidArchiveError) as e:
        logger.debug("py7zr limits preflight failed for %s: %s", archive_path.name, e)

    _check_7z_native_limits(archive_path, target_dir=target_dir)


def _extract_7z(archive_path: Path, target_dir: Path) -> bool:
    """Extract a 7z archive securely with native 7z tool fallback."""
    _preflight_7z_limits(archive_path, target_dir=target_dir)
    extracted_native = _extract_7z_native(archive_path, target_dir)

    if not extracted_native:
        _run_py7zr("extract", archive_path, str(target_dir))

    # Single-pass symlink/containment validation and backslash check
    return _validate_extracted_containment(target_dir)


def _extract_rar(archive_path: Path, target_dir: Path) -> bool:
    """Extract a RAR archive securely."""
    resolved_target = target_dir.resolve()
    has_backslashes = False
    total_size = 0
    with open_rar(archive_path, MAX_FILES, MAX_ARCHIVE_METADATA_BYTES, errors="strict") as rf:
        _check_rar_limits(rf)
        infolist = rf.infolist()
        reject_conflicting_member_destinations(
            (m.filename, m.isdir() or m.filename.endswith(("/", "\\"))) for m in infolist
        )
        for member in infolist:
            if member.is_symlink() is True or isinstance(
                getattr(member, "file_redir", None), tuple
            ):
                raise ValueError(f"Archive contains unsupported link member: {member.filename}")
            if "\\" in member.filename:
                has_backslashes = True
            dest = _safe_extract_path(member.filename, target_dir, resolved_target=resolved_target)
            if dest == resolved_target:
                continue
            is_dir = member.isdir() or member.filename.endswith(("/", "\\"))
            if is_dir:
                dest.mkdir(parents=True, exist_ok=True)
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                with rf.open(member) as source, open(dest, "wb") as target:
                    total_size = _copy_archive_stream(source.read, target, total_size)
    return has_backslashes


def _extract_tar(archive_path: Path, target_dir: Path) -> bool:
    """Extract a TAR/GZ/XZ/BZ2 archive securely."""
    resolved_target = target_dir.resolve()
    has_backslashes = False
    total_size = 0
    with open_tar(archive_path, MAX_FILES, MAX_ARCHIVE_METADATA_BYTES, MAX_UNCOMPRESSED_SIZE) as tf:
        # Check the whole bounded index before writing payloads.
        member_entries = [(member.name, member.isdir()) for member in tf]
        reject_conflicting_member_destinations(member_entries)
        for member in tf:
            if "\\" in member.name:
                has_backslashes = True
            dest = _safe_extract_path(member.name, target_dir, resolved_target=resolved_target)
            if dest == resolved_target:
                continue
            if member.isdir():
                dest.mkdir(parents=True, exist_ok=True)
            elif member.isreg():
                dest.parent.mkdir(parents=True, exist_ok=True)
                extracted_f = tf.extractfile(member)
                if extracted_f:
                    with extracted_f as source, open(dest, "wb") as target:
                        total_size = _copy_archive_stream(source.read, target, total_size)
    return has_backslashes


def _clear_target_dir_contents(target_dir: Path) -> None:
    """Clean up partial extraction artifacts on failure."""
    if not target_dir.exists():
        return
    for entry in list(target_dir.iterdir()):
        try:
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
        except OSError as e:
            logger.debug("Failed to clean up %s during extraction rollback: %s", entry, e)


@timed("fs")
def extract_archive(archive_path: Path, target_dir: Path) -> None:
    """
    Prepare a mod package securely in an empty target_dir.
    Copies Java archives intact and detects other formats by their magic bytes.
    """
    if target_dir.exists() or target_dir.is_symlink():
        if target_dir.is_symlink() or not target_dir.is_dir():
            raise ValueError(f"Extraction target must be a regular directory: {target_dir}")
        if any(target_dir.iterdir()):
            raise ValueError(f"Extraction target directory must be empty: {target_dir}")
    target_dir.mkdir(parents=True, exist_ok=True)
    if archive_path.suffix.lower() == JAVA_MOD_EXTENSION:
        destination = _safe_extract_path(archive_path.name, target_dir)
        with archive_path.open("rb") as source:
            if not zipfile.is_zipfile(source):
                raise InvalidArchiveError(f"Invalid Java archive: {archive_path.name}")
            source.seek(0)
            with destination.open("xb") as target:
                try:
                    shutil.copyfileobj(source, target)
                    target.flush()
                except Exception, KeyboardInterrupt, SystemExit:
                    destination.unlink(missing_ok=True)
                    raise
        return

    fmt = detect_archive_format(archive_path)

    extractors = {
        "zip": _extract_zip,
        "7z": _extract_7z,
        "rar": _extract_rar,
        "tar": _extract_tar,
    }

    formats = [fmt] if fmt in extractors else []
    formats.extend(candidate for candidate in extractors if candidate != fmt)
    primary_error: Exception | None = None
    rar_tool_error: rarfile.RarCannotExec | None = None
    for candidate in formats:
        try:
            has_backslashes = extractors[candidate](archive_path, target_dir)
            if has_backslashes:
                _normalize_extracted_tree(target_dir)
            if candidate != fmt:
                logger.info(
                    "Successfully extracted %s using fallback '%s'", archive_path.name, candidate
                )
            return
        except KeyboardInterrupt, SystemExit:
            _clear_target_dir_contents(target_dir)
            raise
        except Exception as error:
            _clear_target_dir_contents(target_dir)
            if isinstance(error, OSError) and error.errno is not None:
                raise
            if isinstance(error, ArchiveLimitError):
                raise
            if isinstance(error, _NativeArchiveListingError):
                if candidate == fmt:
                    raise
            elif isinstance(error, ValueError):
                message = str(error)
                if "Path traversal detected" in message or "Archive" in message:
                    raise
            if candidate == fmt:
                primary_error = error
            if isinstance(error, rarfile.RarCannotExec):
                rar_tool_error = error
            logger.debug(
                "Extraction as '%s' failed for %s: %s", candidate, archive_path.name, error
            )

    if rar_tool_error is not None:
        raise RarExtractorUnavailableError(str(rar_tool_error)) from rar_tool_error
    if isinstance(
        primary_error,
        (
            zipfile.BadZipFile,
            py7zr.exceptions.Bad7zFile,
            py7zr.exceptions.CrcError,
            py7zr.exceptions.DecompressionError,
            rarfile.NotRarFile,
            rarfile.BadRarFile,
            rarfile.RarCRCError,
            tarfile.ReadError,
            EOFError,
            zlib.error,
        ),
    ):
        raise InvalidArchiveError(f"Invalid or damaged archive: {archive_path}") from primary_error
    if primary_error is not None:
        raise primary_error
    raise ValueError(f"Unsupported archive format: {archive_path}")


@contextmanager
def _open_zip_for_inspection(archive_path: Path) -> Iterator[zipfile.ZipFile]:
    """Read a recoverable ZIP prefix without rewriting or CRC-testing the payload."""
    with ExitStack() as stack:
        try:
            opened = stack.enter_context(
                open_zip(archive_path, MAX_FILES, MAX_ARCHIVE_METADATA_BYTES)
            )
        except zipfile.BadZipFile:
            end = find_zip_valid_size(archive_path)
            if end is None:
                raise
            opened = stack.enter_context(
                open_zip(archive_path, MAX_FILES, MAX_ARCHIVE_METADATA_BYTES, end=end)
            )
        yield opened


@timed("fs")
def read_archive_member(archive_path: Path, member_name: str, *, max_bytes: int) -> bytes:
    """Read bounded metadata without extracting payloads or materializing archive links."""
    _validate_member_name(member_name)
    if max_bytes < 0:
        raise ValueError("Archive metadata size limit must be nonnegative")
    fmt = detect_archive_format(archive_path)
    if fmt == "zip":
        with _open_zip_for_inspection(archive_path) as archive:
            _check_zip_limits(archive)
            info = _find_archive_member(archive.infolist(), lambda item: item.filename, member_name)
            _validate_member_name(info.filename)
            mode_type = stat.S_IFMT(info.external_attr >> 16)
            if info.is_dir() or mode_type not in (0, stat.S_IFREG):
                raise ValueError("Metadata archive member must be a regular file")
            if info.file_size > max_bytes:
                raise ArchiveLimitError("Archive metadata exceeds size limit")
            with archive.open(info) as stream:
                data = stream.read(max_bytes + 1)
    elif fmt == "rar":
        with open_rar(archive_path, MAX_FILES, MAX_ARCHIVE_METADATA_BYTES) as archive:
            _check_rar_limits(archive)
            info = _find_archive_member(archive.infolist(), lambda item: item.filename, member_name)
            _validate_member_name(info.filename)
            if not info.is_file() or info.file_redir:
                raise ValueError("Metadata archive member must be a regular file")
            if info.file_size > max_bytes:
                raise ArchiveLimitError("Archive metadata exceeds size limit")
            with archive.open(info) as stream:
                data = stream.read(max_bytes + 1)
    elif fmt == "tar":
        with open_tar(
            archive_path, MAX_FILES, MAX_ARCHIVE_METADATA_BYTES, MAX_UNCOMPRESSED_SIZE
        ) as archive:
            info = _find_archive_member(archive, lambda item: item.name, member_name)
            _validate_member_name(info.name)
            if not info.isfile():
                raise ValueError("Metadata archive member must be a regular file")
            if info.size > max_bytes:
                raise ArchiveLimitError("Archive metadata exceeds size limit")
            stream = archive.extractfile(info)
            if stream is None:
                raise ValueError("Archive metadata member is unreadable")
            with stream:
                data = stream.read(max_bytes + 1)
    elif fmt == "7z":
        data = _run_py7zr("member", archive_path, member_name, max_bytes=max_bytes)
    else:
        raise ValueError(f"Unsupported archive format: {fmt}")
    if len(data) > max_bytes:
        raise ArchiveLimitError("Archive metadata exceeds size limit")
    return data


def _native_listing_lines(output: bytes) -> Iterator[str]:
    with io.BytesIO(output) as lines:
        while line := lines.readline(_MAX_NATIVE_LIST_LINE_BYTES + 1):
            if len(line) > _MAX_NATIVE_LIST_LINE_BYTES:
                raise ArchiveLimitError("Archive native listing exceeds line size limit")
            yield line.decode("utf-8", errors="replace").rstrip("\r\n")


def _bounded_inventory(names: Iterable[str]) -> list[str]:
    inventory = []
    metadata_bytes = 0
    for name in names:
        if len(inventory) == MAX_FILES:
            raise ArchiveLimitError("Archive contains too many files.")
        metadata_bytes += len(os.fsencode(name))
        if metadata_bytes > MAX_ARCHIVE_METADATA_BYTES:
            raise ArchiveLimitError("Archive inventory exceeds metadata size limit")
        inventory.append(name)
    return inventory


@timed("fs")
def get_archive_file_list(archive_path: Path) -> list[str]:
    """List the paths that preparing this mod package will produce."""
    if not archive_path.exists() or not archive_path.is_file():
        return []
    if archive_path.suffix.lower() == JAVA_MOD_EXTENSION:
        return (
            [normalize_member_path(archive_path.name)] if zipfile.is_zipfile(archive_path) else []
        )

    fmt = detect_archive_format(archive_path)

    if fmt == "zip":
        try:
            with _open_zip_for_inspection(archive_path) as zf:
                return _bounded_inventory(info.filename for info in zf.infolist())
        except ArchiveLimitError:
            raise
        except Exception as e:
            logger.debug("ZIP inspection failed for '%s': %s", archive_path, e)

    if fmt == "7z" or fmt == "zip":
        try:
            return _bounded_inventory(json.loads(_run_py7zr("list", archive_path)))
        except ArchiveLimitError:
            raise
        except Exception as e:
            logger.debug("py7zr inspection failed for '%s': %s", archive_path, e)

        binary = shutil.which("7z") or shutil.which("7za") or shutil.which("7zr")
        if binary:
            try:
                cmd = [binary, "l", "-ba", "-slt", "--", str(archive_path)]
                res = run_archive_helper(
                    cmd,
                    max_output=MAX_NATIVE_LIST_OUTPUT,
                    timeout=ARCHIVE_INSPECTION_TIMEOUT,
                    memory=ARCHIVE_HELPER_MEMORY,
                    check_stdout=_NativeListingBudget(entries_only=True).feed,
                )
                if res.returncode == 8:
                    raise ArchiveLimitError("Archive helper exceeded memory limit")
                if res.returncode == 0:
                    names = _bounded_inventory(
                        line[7:]
                        for line in _native_listing_lines(res.stdout)
                        if line.startswith("Path = ") and line[7:].strip()
                    )
                    if names:
                        return names
            except ArchiveLimitError:
                raise
            except Exception as e:
                logger.debug("Native 7z listing failed for '%s': %s", archive_path, e)

    if fmt == "rar":
        try:
            with open_rar(archive_path, MAX_FILES, MAX_ARCHIVE_METADATA_BYTES) as rf:
                return _bounded_inventory(info.filename for info in rf.infolist())
        except ArchiveLimitError:
            raise
        except Exception as e:
            logger.debug("rarfile inspection failed for '%s': %s", archive_path, e)

    if fmt == "tar":
        try:
            with open_tar(
                archive_path, MAX_FILES, MAX_ARCHIVE_METADATA_BYTES, MAX_UNCOMPRESSED_SIZE
            ) as tf:
                return _bounded_inventory(member.name for member in tf)
        except ArchiveLimitError:
            raise
        except Exception as e:
            logger.debug("tarfile inspection failed for '%s': %s", archive_path, e)

    return []
