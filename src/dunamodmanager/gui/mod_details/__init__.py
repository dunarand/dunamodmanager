"""Mod details package."""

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
