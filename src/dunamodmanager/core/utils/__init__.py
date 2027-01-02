"""Core utility functions for formatting, filesystem, versioning, and strings (lazy exports)."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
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

_EXPORTS: dict[str, tuple[str, str]] = {
    "atomic_write_bytes": ("dunamodmanager.core.utils.atomic_io", "atomic_write_bytes"),
    "format_bytes": ("dunamodmanager.core.utils.formatting", "format_bytes"),
    "format_date": ("dunamodmanager.core.utils.formatting", "format_date"),
    "format_duration": ("dunamodmanager.core.utils.formatting", "format_duration"),
    "format_relative_time": ("dunamodmanager.core.utils.formatting", "format_relative_time"),
    "format_size": ("dunamodmanager.core.utils.formatting", "format_size"),
    "format_version": ("dunamodmanager.core.utils.formatting", "format_version"),
    "atomic_write_json": ("dunamodmanager.core.utils.fs", "atomic_write_json"),
    "get_directory_size": ("dunamodmanager.core.utils.fs", "get_directory_size"),
    "is_safe_path": ("dunamodmanager.core.utils.fs", "is_safe_path"),
    "scan_staged_dirs": ("dunamodmanager.core.utils.fs", "scan_staged_dirs"),
    "calculate_name_similarity": (
        "dunamodmanager.core.utils.strings",
        "calculate_name_similarity",
    ),
    "canonicalize_mod_title": ("dunamodmanager.core.utils.strings", "canonicalize_mod_title"),
    "clean_title_for_grouping": (
        "dunamodmanager.core.utils.strings",
        "clean_title_for_grouping",
    ),
    "extract_nexus_mod_id_from_url": (
        "dunamodmanager.core.utils.strings",
        "extract_nexus_mod_id_from_url",
    ),
    "generate_external_requirement_id": (
        "dunamodmanager.core.utils.strings",
        "generate_external_requirement_id",
    ),
    "normalize_dependency_name": (
        "dunamodmanager.core.utils.strings",
        "normalize_dependency_name",
    ),
    "is_version_newer": ("dunamodmanager.core.utils.version", "is_version_newer"),
    "parse_version": ("dunamodmanager.core.utils.version", "parse_version"),
}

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


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(import_module(module_name), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})
