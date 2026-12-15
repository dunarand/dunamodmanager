"""Archive limits, supported extensions, and format magic signatures."""

# Archive extraction limits
MAX_UNCOMPRESSED_SIZE_BYTES: int = 5 * 1024 * 1024 * 1024  # 5 GiB
MAX_ARCHIVE_FILES: int = 50000

# Recognized archive extensions
ARCHIVE_EXTENSIONS: tuple[str, ...] = (
    ".zip",
    ".7z",
    ".rar",
    ".tar",
    ".gz",
    ".bz2",
    ".xz",
    ".tgz",
    ".txz",
    ".tbz2",
)

# Multi-part and single-suffix archive extensions ordered longest-first for suffix stripping
TAR_ARCHIVE_EXTENSIONS: tuple[str, ...] = (
    ".tar.gz",
    ".tar.bz2",
    ".tar.xz",
    ".tar",
    ".tgz",
    ".txz",
    ".tbz2",
)
COMPOUND_ARCHIVE_EXTENSIONS: tuple[str, ...] = (
    ".tar.gz",
    ".tar.xz",
    ".tar.bz2",
    ".tar.zst",
    ".tgz",
    ".txz",
    ".tbz2",
    ".zip",
    ".7z",
    ".rar",
    ".tar",
)

# Temporary/partial download file suffixes ignored during scanning and cleaned up when orphaned
TEMP_DOWNLOAD_SUFFIXES: tuple[str, ...] = (".part", ".tmp", ".crdownload", ".download")

# Java mod packages are imported like archives but deployed as files.
JAVA_MOD_EXTENSION = ".jar"
MOD_PACKAGE_EXTENSIONS = (*ARCHIVE_EXTENSIONS, JAVA_MOD_EXTENSION)

# Archive magic byte signatures
MAGIC_ZIP: tuple[bytes, ...] = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
MAGIC_ZIP_EOCD: bytes = b"PK\x05\x06"
MAGIC_7Z: bytes = b"7z\xbc\xaf\x27\x1c"
MAGIC_RAR: bytes = b"Rar!\x1a\x07"
MAGIC_GZIP: bytes = b"\x1f\x8b"
MAGIC_BZIP2: bytes = b"BZh"
MAGIC_XZ: bytes = b"\xfd7zXZ\x00"
MAGIC_TAR_USTAR: bytes = b"ustar"

__all__ = [
    "ARCHIVE_EXTENSIONS",
    "COMPOUND_ARCHIVE_EXTENSIONS",
    "JAVA_MOD_EXTENSION",
    "MAGIC_7Z",
    "MAGIC_BZIP2",
    "MAGIC_GZIP",
    "MAGIC_RAR",
    "MAGIC_TAR_USTAR",
    "MAGIC_XZ",
    "MAGIC_ZIP",
    "MAGIC_ZIP_EOCD",
    "MAX_ARCHIVE_FILES",
    "MAX_UNCOMPRESSED_SIZE_BYTES",
    "MOD_PACKAGE_EXTENSIONS",
    "TAR_ARCHIVE_EXTENSIONS",
    "TEMP_DOWNLOAD_SUFFIXES",
]
