"""Mod details package with lazy submodule exports."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from dunamodmanager.gui.mod_details.file_structure import FileStructureWidget
    from dunamodmanager.gui.mod_details.pane import ModDetailsPane
    from dunamodmanager.gui.mod_details.properties_window import ModPropertiesWindow
    from dunamodmanager.gui.mod_details.requirements_section import ModRequirementsSection
    from dunamodmanager.gui.mod_details.staging_watcher import StagingWatcher
    from dunamodmanager.gui.mod_details.utils import (
        _get_cached_archive_contents,
        build_nested_file_tree,
        format_archive_tree,
        format_iso_time,
        get_archive_contents,
        get_file_icon_name,
        get_staged_entries,
        get_staged_entries_and_size,
        show_in_file_manager,
    )

_EXPORTS: dict[str, tuple[str, str]] = {
    "FileStructureWidget": ("dunamodmanager.gui.mod_details.file_structure", "FileStructureWidget"),
    "ModDetailsPane": ("dunamodmanager.gui.mod_details.pane", "ModDetailsPane"),
    "ModPropertiesWindow": (
        "dunamodmanager.gui.mod_details.properties_window",
        "ModPropertiesWindow",
    ),
    "ModRequirementsSection": (
        "dunamodmanager.gui.mod_details.requirements_section",
        "ModRequirementsSection",
    ),
    "StagingWatcher": ("dunamodmanager.gui.mod_details.staging_watcher", "StagingWatcher"),
    "_get_cached_archive_contents": (
        "dunamodmanager.gui.mod_details.utils",
        "_get_cached_archive_contents",
    ),
    "build_nested_file_tree": ("dunamodmanager.gui.mod_details.utils", "build_nested_file_tree"),
    "format_archive_tree": ("dunamodmanager.gui.mod_details.utils", "format_archive_tree"),
    "format_iso_time": ("dunamodmanager.gui.mod_details.utils", "format_iso_time"),
    "get_archive_contents": ("dunamodmanager.gui.mod_details.utils", "get_archive_contents"),
    "get_file_icon_name": ("dunamodmanager.gui.mod_details.utils", "get_file_icon_name"),
    "get_staged_entries": ("dunamodmanager.gui.mod_details.utils", "get_staged_entries"),
    "get_staged_entries_and_size": (
        "dunamodmanager.gui.mod_details.utils",
        "get_staged_entries_and_size",
    ),
    "show_in_file_manager": ("dunamodmanager.gui.mod_details.utils", "show_in_file_manager"),
}

__all__ = [
    "FileStructureWidget",
    "ModDetailsPane",
    "ModPropertiesWindow",
    "ModRequirementsSection",
    "StagingWatcher",
    "_get_cached_archive_contents",
    "build_nested_file_tree",
    "format_archive_tree",
    "format_iso_time",
    "get_archive_contents",
    "get_file_icon_name",
    "get_staged_entries",
    "get_staged_entries_and_size",
    "show_in_file_manager",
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
