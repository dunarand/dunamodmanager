"""Core utility functions for formatting, filesystem, versioning, and strings."""

from dunamodmanager.core.utils.atomic_io import atomic_write_bytes
from dunamodmanager.core.utils.formatting import (
    format_bytes,
    format_date,
    format_duration,
    format_relative_time,
    format_size,
    format_version,
)
from dunamodmanager.core.utils.fs import (
    atomic_write_json,
    get_directory_size,
    is_safe_path,
    scan_staged_dirs,
)
from dunamodmanager.core.utils.strings import (
    calculate_name_similarity,
    canonicalize_mod_title,
    clean_title_for_grouping,
    extract_nexus_mod_id_from_url,
    generate_external_requirement_id,
    normalize_dependency_name,
)
from dunamodmanager.core.utils.version import (
    is_version_newer,
    parse_version,
)

__all__ = [
    "format_bytes",
    "format_date",
    "format_duration",
    "format_relative_time",
    "format_size",
    "format_version",
    "get_directory_size",
    "scan_staged_dirs",
    "atomic_write_bytes",
    "atomic_write_json",
    "is_safe_path",
    "parse_version",
    "is_version_newer",
    "calculate_name_similarity",
    "canonicalize_mod_title",
    "clean_title_for_grouping",
    "extract_nexus_mod_id_from_url",
    "generate_external_requirement_id",
    "normalize_dependency_name",
]
