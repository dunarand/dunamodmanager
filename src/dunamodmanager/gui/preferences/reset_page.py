"""Reset preferences page builder and event handlers."""

from collections.abc import Callable
from typing import Any

from gi.repository import Adw, Gtk

from dunamodmanager.core.events import DependenciesUpdated, event_bus
from dunamodmanager.core.i18n import translate
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.markup import make_plain_toast


def build_reset_page(win: Any) -> None:
    """Builds the Reset preferences page lazily."""
    if getattr(win, "_reset_built", False):
        return
    win._reset_built = True
    reset_page = win.reset_page

    reset_group = Adw.PreferencesGroup(
        title=translate("ui.preferences.reset.database_reset.title"),
        description=translate("ui.preferences.reset.database_reset.description"),
    )
    reset_page.add(reset_group)

    # 1. Reset Mods DB
    win.reset_mods_row = Adw.ActionRow(
        title=translate("ui.preferences.reset.database_reset.reset_mods_title"),
        subtitle=translate("ui.preferences.reset.database_reset.reset_mods_subtitle"),
    )
    win.reset_mods_btn = Gtk.Button(
        label=translate("ui.preferences.reset.database_reset.reset_mods_button")
    )
    win.reset_mods_btn.set_valign(Gtk.Align.CENTER)
    win.reset_mods_btn.add_css_class("destructive-action")
    win.reset_mods_btn.connect("clicked", win.on_reset_mods_db)
    win.reset_mods_row.add_suffix(win.reset_mods_btn)
    reset_group.add(win.reset_mods_row)

    # 2. Reset Dependency DB
    win.reset_dep_row = Adw.ActionRow(
        title=translate("ui.preferences.reset.database_reset.reset_dep_title"),
        subtitle=translate("ui.preferences.reset.database_reset.reset_dep_subtitle"),
    )
    win.reset_dep_btn = Gtk.Button(
        label=translate("ui.preferences.reset.database_reset.reset_dep_button")
    )
    win.reset_dep_btn.set_valign(Gtk.Align.CENTER)
    win.reset_dep_btn.add_css_class("destructive-action")
    win.reset_dep_btn.connect("clicked", win.on_reset_dependency_db)
    win.reset_dep_row.add_suffix(win.reset_dep_btn)
    reset_group.add(win.reset_dep_row)

    # 3. Reset Download History
    win.reset_history_row = Adw.ActionRow(
        title=translate("ui.preferences.reset.database_reset.reset_history_title"),
        subtitle=translate("ui.preferences.reset.database_reset.reset_history_subtitle"),
    )
    win.reset_history_btn = Gtk.Button(
        label=translate("ui.preferences.reset.database_reset.reset_history_button")
    )
    win.reset_history_btn.set_valign(Gtk.Align.CENTER)
    win.reset_history_btn.add_css_class("destructive-action")
    win.reset_history_btn.connect("clicked", win.on_reset_download_history)
    win.reset_history_row.add_suffix(win.reset_history_btn)
    reset_group.add(win.reset_history_row)


def confirm_two_step_action(
    win: Any,
    first_heading: str,
    first_body: str,
    first_action_label: str,
    second_heading: str,
    second_body: str,
    second_action_label: str,
    on_confirmed: Callable[[], None],
) -> None:
    """Presents two consecutive confirmation dialogs before executing a destructive action."""

    def present_confirmation(
        heading: str, body: str, response_id: str, label: str, on_accept: Callable[[], None]
    ) -> None:
        if hasattr(Adw, "AlertDialog"):
            dialog = Adw.AlertDialog.new(heading, body)
        else:
            dialog = Adw.MessageDialog(transient_for=win, heading=heading, body=body)

        dialog.add_response("cancel", translate("ui.common.cancel"))
        dialog.add_response(response_id, label)
        dialog.set_response_appearance(response_id, Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def on_response(_dialog: Any, response: str) -> None:
            if response == response_id:
                on_accept()

        dialog.connect("response", on_response)
        if isinstance(dialog, Adw.MessageDialog):
            dialog.present()
        else:
            dialog.present(win)

    def show_second_dialog() -> None:
        present_confirmation(
            second_heading, second_body, "confirmed", second_action_label, on_confirmed
        )

    present_confirmation(
        first_heading, first_body, "proceed", first_action_label, show_second_dialog
    )


def on_reset_mods_db(win: Any, _btn: Gtk.Button) -> None:
    """Handle Reset Mods DB with a 2-step confirmation dialog."""

    def _do_reset() -> None:
        win.reset_mods_btn.set_sensitive(False)
        win.add_toast(Adw.Toast.new(translate("ui.preferences.reset.toasts.resetting_mods")))

        def _task() -> None:
            manager = win.manager
            manager.reset_mods_db()

        def _success(_: Any) -> None:
            if win._closed:
                return
            win.reset_mods_btn.set_sensitive(True)
            win.add_toast(
                Adw.Toast.new(translate("ui.preferences.reset.toasts.reset_mods_success"))
            )
            parent = win.get_transient_for()
            if parent and hasattr(parent, "load_mods_from_db"):
                parent.load_mods_from_db(immediate=True)

        def _error(err: Exception) -> None:
            if win._closed:
                return
            win.reset_mods_btn.set_sensitive(True)
            win.add_toast(
                make_plain_toast(
                    translate(
                        "ui.preferences.reset.toasts.reset_mods_error",
                        error=str(err),
                    )
                )
            )

        run_in_background(_task, _success, _error)

    win._confirm_two_step_action(
        first_heading=translate("ui.preferences.reset.confirm.mods_first_heading"),
        first_body=translate("ui.preferences.reset.confirm.mods_first_body"),
        first_action_label=translate("ui.preferences.reset.confirm.mods_first_action"),
        second_heading=translate("ui.preferences.reset.confirm.mods_second_heading"),
        second_body=translate("ui.preferences.reset.confirm.mods_second_body"),
        second_action_label=translate("ui.preferences.reset.confirm.mods_second_action"),
        on_confirmed=_do_reset,
    )


def on_reset_dependency_db(win: Any, _btn: Gtk.Button) -> None:
    """Handle Reset Dependency DB with a 2-step confirmation dialog."""

    def _do_reset() -> None:
        win.reset_dep_btn.set_sensitive(False)
        win.add_toast(Adw.Toast.new(translate("ui.preferences.reset.toasts.resetting_dep")))

        def _task() -> None:
            manager = win.manager
            manager.reset_dependency_db()
            event_bus.publish(DependenciesUpdated(game_id=""))

        def _success(_: Any) -> None:
            if win._closed:
                return
            win.reset_dep_btn.set_sensitive(True)
            win.add_toast(Adw.Toast.new(translate("ui.preferences.reset.toasts.reset_dep_success")))
            win._notify_graph_and_main_windows()

        def _error(err: Exception) -> None:
            if win._closed:
                return
            win.reset_dep_btn.set_sensitive(True)
            win.add_toast(
                make_plain_toast(
                    translate(
                        "ui.preferences.reset.toasts.reset_dep_error",
                        default=f"Failed to reset dependency DB: {err}",
                        error=str(err),
                    )
                )
            )

        run_in_background(_task, _success, _error)

    win._confirm_two_step_action(
        first_heading=translate("ui.preferences.reset.confirm.dep_first_heading"),
        first_body=translate("ui.preferences.reset.confirm.dep_first_body"),
        first_action_label=translate("ui.preferences.reset.confirm.dep_first_action"),
        second_heading=translate("ui.preferences.reset.confirm.dep_second_heading"),
        second_body=translate("ui.preferences.reset.confirm.dep_second_body"),
        second_action_label=translate("ui.preferences.reset.confirm.dep_second_action"),
        on_confirmed=_do_reset,
    )


def on_reset_download_history(win: Any, _btn: Gtk.Button) -> None:
    """Handle Reset Download History with a 2-step confirmation dialog."""

    def _do_reset() -> None:
        win.reset_history_btn.set_sensitive(False)
        win.add_toast(Adw.Toast.new(translate("ui.preferences.reset.toasts.resetting_history")))

        def _task() -> None:
            manager = win.manager
            manager.reset_download_history()

        def _success(_: Any) -> None:
            if win._closed:
                return
            win.reset_history_btn.set_sensitive(True)
            win.add_toast(
                Adw.Toast.new(translate("ui.preferences.reset.toasts.reset_history_success"))
            )
            from dunamodmanager.gui.window.pane_lifecycle import get_mounted_pane

            parent = win.get_transient_for()
            downloads = get_mounted_pane(parent, "downloads", "downloads_pane")
            if downloads is not None:
                downloads.reload_history()

        def _error(err: Exception) -> None:
            if win._closed:
                return
            win.reset_history_btn.set_sensitive(True)
            win.add_toast(
                make_plain_toast(
                    translate(
                        "ui.preferences.reset.toasts.reset_history_error",
                        default=f"Failed to reset download history: {err}",
                        error=str(err),
                    )
                )
            )

        run_in_background(_task, _success, _error)

    win._confirm_two_step_action(
        first_heading=translate("ui.preferences.reset.confirm.history_first_heading"),
        first_body=translate("ui.preferences.reset.confirm.history_first_body"),
        first_action_label=translate("ui.preferences.reset.confirm.history_first_action"),
        second_heading=translate("ui.preferences.reset.confirm.history_second_heading"),
        second_body=translate("ui.preferences.reset.confirm.history_second_body"),
        second_action_label=translate("ui.preferences.reset.confirm.history_second_action"),
        on_confirmed=_do_reset,
    )
