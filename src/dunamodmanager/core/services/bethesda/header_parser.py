"""Pure-Python binary TES4 record header parser for Bethesda plugins."""

from __future__ import annotations

import logging
import struct
import threading
from pathlib import Path
from typing import BinaryIO

from dunamodmanager.core.services.bethesda.models import BethesdaPluginHeader

logger = logging.getLogger(__name__)

FLAG_MASTER = 0x00000001
FLAG_MEDIUM = 0x00000400
FLAG_LIGHT = 0x00000200
STARFIELD_HEADER_FORMAT = "starfield"

# Cache capacity and read size limits
INITIAL_READ_SIZE = 4096
MAX_HEADER_READ_SIZE = 65536


class BethesdaHeaderParser:
    """Parses binary TES4 record headers from .esm, .esp, and .esl files."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._cache: dict[
            tuple[str, int, int, int, int, int, str], tuple[BethesdaPluginHeader | None, str | None]
        ] = {}

    def parse_header_with_error(
        self, file_path: Path | str, *, header_format: str = "classic"
    ) -> tuple[BethesdaPluginHeader | None, str | None]:
        """Parse the TES4 header of a Bethesda plugin file, returning (header, error_message).

        Cached by path, file identity, nanosecond timestamps, size, and header format.
        """
        path = Path(file_path).resolve()
        if not path.is_file():
            return None, f"Plugin file does not exist: {path}"

        try:
            stat = path.stat()
            cache_key = (
                str(path),
                stat.st_dev,
                stat.st_ino,
                stat.st_size,
                stat.st_mtime_ns,
                stat.st_ctime_ns,
                header_format,
            )
        except OSError as e:
            logger.debug("Failed to stat file %s: %s", path, e)
            return None, f"Failed to stat file {path}: {e}"

        with self._lock:
            if cache_key in self._cache:
                return self._cache[cache_key]

        header, err = self._read_and_parse(path, stat.st_size, header_format)
        with self._lock:
            # Simple bounded cache size protection
            if len(self._cache) > 2000:
                self._cache.clear()
            self._cache[cache_key] = (header, err)
        return header, err

    def parse_header(
        self, file_path: Path | str, *, header_format: str = "classic"
    ) -> BethesdaPluginHeader | None:
        """Parse the TES4 header of a Bethesda plugin file."""
        header, _ = self.parse_header_with_error(file_path, header_format=header_format)
        return header

    def _read_and_parse(
        self, path: Path, file_size: int, header_format: str
    ) -> tuple[BethesdaPluginHeader | None, str | None]:
        """Read header bytes and extract metadata from TES4 record."""
        if file_size < 20:
            return None, f"File size too small for TES4 header ({file_size} < 20 bytes)"

        try:
            with open(path, "rb") as f:
                buf = f.read(INITIAL_READ_SIZE)
                if len(buf) < 20:
                    return None, f"Truncated file: read {len(buf)} bytes, expected at least 20"

                rec_type, data_size, flags = struct.unpack_from("<4sII", buf, 0)
                if rec_type != b"TES4":
                    return None, f"Invalid record magic {rec_type!r}, expected b'TES4'"

                # Determine if 20-byte (Oblivion) or 24-byte (Skyrim/FO3/FNV/FO4/Starfield) header
                if len(buf) >= 24 and buf[20:24] == b"HEDR":
                    header_len = 20
                elif len(buf) >= 28 and buf[24:28] == b"HEDR":
                    header_len = 24
                else:
                    # Default heuristic: check 20 vs 24 for 4-byte uppercase ascii tag
                    if len(buf) >= 24 and buf[20:24].isupper() and buf[20:24].isalpha():
                        header_len = 20
                    else:
                        header_len = 24

                record_end = header_len + data_size
                if record_end > file_size:
                    return None, "Truncated TES4 record payload"
                f.seek(header_len)
                masters, author, description = self._read_subrecords(f, record_end)

        except (OSError, struct.error, ValueError) as err:
            logger.debug("Failed reading TES4 header from %s: %s", path.name, err)
            return None, f"Failed reading TES4 header: {err}"

        suffix = path.suffix.lower()
        is_master = suffix in (".esm", ".esl") or bool(flags & FLAG_MASTER)
        if header_format == STARFIELD_HEADER_FORMAT:
            is_light = bool(flags & 0x100) or (suffix == ".esl" and not flags & 0x200)
            is_medium = bool(flags & FLAG_MEDIUM) and not is_light
        else:
            is_light = suffix == ".esl" or bool(flags & FLAG_LIGHT)
            is_medium = False

        hdr = BethesdaPluginHeader(
            filename=path.name,
            is_master=is_master,
            is_light=is_light,
            is_medium=is_medium,
            header_flags=flags,
            masters=tuple(masters),
            author=author,
            description=description,
        )
        return hdr, None

    @staticmethod
    def _read_subrecords(stream: BinaryIO, record_end: int) -> tuple[list[str], str, str]:
        """Read bounded metadata, seeking over unrelated and extended-size payloads."""
        masters: list[str] = []
        author = description = ""
        extended_size: int | None = None
        read_budget = MAX_HEADER_READ_SIZE

        def read_exact(size: int) -> bytes:
            nonlocal read_budget
            if size > read_budget:
                raise ValueError("TES4 metadata exceeds read limit")
            if stream.tell() + size > record_end:
                raise ValueError("Truncated TES4 subrecord payload")
            data = stream.read(size)
            read_budget -= size
            if len(data) != size:
                raise ValueError("Truncated TES4 subrecord payload")
            return data

        while stream.tell() < record_end:
            sub_type, short_size = struct.unpack("<4sH", read_exact(6))
            if sub_type == b"XXXX":
                if extended_size is not None or short_size != 4:
                    raise ValueError("Invalid XXXX extended-size subrecord")
                extended_size = struct.unpack("<I", read_exact(4))[0]
                continue

            size = extended_size if extended_size is not None else short_size
            extended_size = None
            if stream.tell() + size > record_end:
                raise ValueError(f"Truncated subrecord payload for {sub_type!r}")
            if sub_type in (b"MAST", b"CNAM", b"SNAM"):
                value = (
                    read_exact(size).split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
                )
                if sub_type == b"MAST" and value:
                    masters.append(value)
                elif sub_type == b"CNAM":
                    author = value
                elif sub_type == b"SNAM":
                    description = value
            else:
                stream.seek(size, 1)

        if extended_size is not None:
            raise ValueError("XXXX subrecord has no following payload")
        return masters, author, description

    def clear_cache(self) -> None:
        """Clear cached plugin headers."""
        with self._lock:
            self._cache.clear()


__all__ = [
    "FLAG_LIGHT",
    "FLAG_MASTER",
    "FLAG_MEDIUM",
    "BethesdaHeaderParser",
]
