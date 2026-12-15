"""Binary format inspector for detecting ELF, Managed .NET (CIL), and native PE binaries."""

import logging
import struct
from enum import StrEnum
from pathlib import Path

logger = logging.getLogger(__name__)


class BinaryFormat(StrEnum):
    """Identified binary executable format."""

    ELF = "elf"
    PE_MANAGED_CIL = "pe_managed_cil"
    PE_NATIVE_WINDOWS = "pe_native_windows"
    UNKNOWN = "unknown"


def inspect_binary_format(file_path: Path | str) -> BinaryFormat:
    """
    Inspects a binary file's header (reading at most the first 4096 bytes)
    to classify it as:
    - ELF: Linux native executable or shared library (.so / ELF).
    - PE_MANAGED_CIL: Managed .NET/Mono assembly (C# CIL bytecode) with a CLR descriptor.
      Compatible natively on Linux with Mono/CoreCLR as well as under Proton.
    - PE_NATIVE_WINDOWS: Unmanaged native Win32/Win64 PE binary without CLR metadata.
      Incompatible with native Linux ELF processes; requires Proton/Wine.
    - UNKNOWN: File missing, empty, or unparseable.
    """
    path = Path(file_path)
    if not path.is_file():
        return BinaryFormat.UNKNOWN

    try:
        with open(path, "rb") as f:
            header = f.read(4096)
    except OSError as e:
        logger.debug("Failed reading binary header for %s: %s", path, e)
        return BinaryFormat.UNKNOWN

    if len(header) < 4:
        return BinaryFormat.UNKNOWN

    # 1. ELF Detection: Starts with 0x7F 'E' 'L' 'F'
    if header.startswith(b"\x7fELF"):
        return BinaryFormat.ELF

    # 2. PE Detection: Starts with DOS 'MZ'
    if not header.startswith(b"MZ") or len(header) < 64:
        return BinaryFormat.UNKNOWN

    # e_lfanew at offset 0x3C (4 bytes uint32 little-endian)
    e_lfanew = struct.unpack_from("<I", header, 0x3C)[0]
    if e_lfanew + 24 > len(header):
        try:
            with open(path, "rb") as f:
                f.seek(e_lfanew)
                pe_slice = f.read(512)
        except OSError as e:
            logger.debug("Failed reading PE extended slice from %s: %s", path, e)
            return BinaryFormat.UNKNOWN
    else:
        pe_slice = header[e_lfanew:]

    if not pe_slice.startswith(b"PE\x00\x00") or len(pe_slice) < 24:
        return BinaryFormat.UNKNOWN

    # COFF File Header is 20 bytes after 'PE\0\0' (offset 4..24 in pe_slice)
    # SizeOfOptionalHeader at offset 20 (uint16)
    size_of_opt = struct.unpack_from("<H", pe_slice, 20)[0]
    if size_of_opt < 2:
        return BinaryFormat.PE_NATIVE_WINDOWS

    opt_header = pe_slice[24:]
    if len(opt_header) < 2:
        return BinaryFormat.PE_NATIVE_WINDOWS

    magic = struct.unpack_from("<H", opt_header, 0)[0]
    if magic == 0x10B:  # PE32 (32-bit)
        # NumberOfRvaAndSizes at offset 92 in Optional Header
        # Data directory entry 14 (COM_DESCRIPTOR) at offset 208 (96 + 14 * 8)
        if len(opt_header) < 96:
            return BinaryFormat.PE_NATIVE_WINDOWS
        num_rva = struct.unpack_from("<I", opt_header, 92)[0]
        if num_rva > 14 and len(opt_header) >= 216:
            com_rva, com_size = struct.unpack_from("<II", opt_header, 208)
            if com_rva != 0 and com_size != 0:
                return BinaryFormat.PE_MANAGED_CIL
        return BinaryFormat.PE_NATIVE_WINDOWS

    if magic == 0x20B:  # PE32+ (64-bit)
        # NumberOfRvaAndSizes at offset 108 in Optional Header
        # Data directory entry 14 (COM_DESCRIPTOR) at offset 224 (112 + 14 * 8)
        if len(opt_header) < 112:
            return BinaryFormat.PE_NATIVE_WINDOWS
        num_rva = struct.unpack_from("<I", opt_header, 108)[0]
        if num_rva > 14 and len(opt_header) >= 232:
            com_rva, com_size = struct.unpack_from("<II", opt_header, 224)
            if com_rva != 0 and com_size != 0:
                return BinaryFormat.PE_MANAGED_CIL
        return BinaryFormat.PE_NATIVE_WINDOWS

    return BinaryFormat.PE_NATIVE_WINDOWS
