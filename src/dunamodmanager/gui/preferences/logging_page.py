"""Logging preferences page builder and event handlers."""

from typing import Any

from gi.repository import Adw, Gtk

from dunamodmanager.core import logger
from dunamodmanager.core.config import config
from dunamodmanager.core.i18n import translate, translate_plural

from .persistence_feedback import save_settings_with_feedback


def build_logging_page(win: Any) -> None:
    """Builds the Logging preferences page lazily."""
    if getattr(win, "_logging_built", False):
        return
    win._logging_built = True
    logging_page = win.logging_page

    log_group = Adw.PreferencesGroup(
        title=translate("ui.preferences.logging.log_retention.title"),
        description=translate("ui.preferences.logging.log_retention.description"),
    )
    logging_page.add(log_group)

    win.log_retention_row = Adw.ComboRow(
        title=translate("ui.preferences.logging.log_retention.limit_title"),
        subtitle=translate("ui.preferences.logging.log_retention.limit_subtitle"),
    )
    retention_model = Gtk.StringList.new(
        [
            translate("ui.preferences.logging.log_retention.keep_1"),
            translate("ui.preferences.logging.log_retention.keep_5"),
            translate("ui.preferences.logging.log_retention.keep_10"),
            translate("ui.preferences.logging.log_retention.keep_all"),
        ]
    )
    win.log_retention_row.set_model(retention_model)
    current_ret = config.log_retention
    if current_ret == 1:
        win.log_retention_row.set_selected(0)
    elif current_ret == 10:
        win.log_retention_row.set_selected(2)
    elif str(current_ret).lower() == "all":
        win.log_retention_row.set_selected(3)
    else:
        win.log_retention_row.set_selected(1)
    win.log_retention_row.connect("notify::selected", win.on_log_retention_changed)
    log_group.add(win.log_retention_row)

    clear_log_row = Adw.ActionRow(
        title=translate("ui.preferences.logging.log_retention.clear_all_logs_title")
    )
    clear_btn = Gtk.Button(label=translate("ui.preferences.logging.log_retention.clear_button"))
    clear_btn.set_valign(Gtk.Align.CENTER)
    clear_btn.connect("clicked", win.on_clear_logs)
    clear_btn.add_css_class("destructive-action")
    clear_log_row.add_suffix(clear_btn)
    log_group.add(clear_log_row)


def on_clear_logs(win: Any, btn: Gtk.Button) -> None:
    deleted_count = logger.clear_all_logs()
    toast = Adw.Toast.new(
        translate_plural(
            "ui.preferences.logging.log_retention.cleared_logs",
            count=deleted_count,
        )
    )
    win.add_toast(toast)


def on_log_retention_changed(win: Any, combo: Adw.ComboRow, param: object) -> None:
    idx = combo.get_selected()
    mapping: dict[int, int | str] = {0: 1, 1: 5, 2: 10, 3: "all"}
    val = mapping.get(idx, 5)
    config.log_retention = val
    save_settings_with_feedback(win)
    logger.prune_old_logs(val)
