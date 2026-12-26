"""Shared version choices for the library and status menus."""

from collections import Counter
from typing import Any

from gi.repository import Gio, GLib

from dunamodmanager.core.i18n import translate
from dunamodmanager.gui.menus.wrapping import append_wrapping_menu_item
from dunamodmanager.gui.utils.mod_display import mod_status_label


def version_menu(files: list[dict[str, Any]], group_id: str, active_file: str) -> Gio.Menu:
    menu = Gio.Menu.new()
    counts = Counter(entry.get("local_version") for entry in files)
    for entry in files:
        name = entry["file_name"]
        version = entry.get("local_version")
        label = version or translate("ui.common.unknown")
        if counts[version] > 1:
            label = f"{label} — {name}"
        status = mod_status_label(entry.get("status") or translate("ui.common.unknown"))
        label = f"{label} ({status})"
        if name == active_file:
            label = "✓ " + label
        target = GLib.Variant("(ss)", (group_id, name))
        append_wrapping_menu_item(menu, label, "win.set_active_version", target)
    return menu
