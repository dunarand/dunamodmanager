import logging
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.gui.dependency_graph.dialogs.base import OwnedManagerDialogMixin
from dunamodmanager.gui.utils.keybindings import bind_escape_to_close
from dunamodmanager.gui.utils.markup import safe_markup_escape
from dunamodmanager.gui.utils.text_overflow import configure_action_row_overflow

logger = logging.getLogger(__name__)


class IgnoredDependencySelectorDialog(OwnedManagerDialogMixin, Adw.Window):
    """Modal dialog to select which linked mods ignore a dependency."""

    def __init__(
        self,
        parent: Gtk.Window | None = None,
        game_name: str = "",
        req_mod_uid: str = "",
        req_mod_name: str = "",
        manager: ModManager | None = None,
        on_saved: Any = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        if parent and isinstance(parent, Gtk.Window):
            self.set_transient_for(parent)
        self.set_modal(True)
        self.set_title(
            translate("ui.dependency_graph.ignored_dialog.window_title", name=req_mod_name)
        )
        self.set_default_size(520, 560)
        self.set_size_request(420, 380)
        bind_escape_to_close(self)

        self.game_name = game_name
        self.req_mod_uid = str(req_mod_uid)
        self.req_mod_name = req_mod_name
        self._init_owned_manager(
            parent,
            manager,
            connect_close_request=False,
            fallback_to_parent=False,
        )
        self.on_saved = on_saved
        self._dirty = False
        self._closing_confirmed = False

        self.connect("close-request", IgnoredDependencySelectorDialog._on_close_requested)

        main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.set_content(main_box)

        header = Adw.HeaderBar()
        header.set_show_end_title_buttons(True)
        main_box.append(header)

        page = Adw.PreferencesPage()
        page.set_vexpand(True)
        main_box.append(page)

        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        btn_box.set_valign(Gtk.Align.CENTER)

        sel_all_btn = Gtk.Button(label=translate("ui.dependency_graph.ignored_dialog.select_all"))
        sel_all_btn.connect("clicked", lambda _: self._set_all_checks(True))
        btn_box.append(sel_all_btn)

        desel_all_btn = Gtk.Button(
            label=translate("ui.dependency_graph.ignored_dialog.deselect_all")
        )
        desel_all_btn.connect("clicked", lambda _: self._set_all_checks(False))
        btn_box.append(desel_all_btn)

        rules_group = Adw.PreferencesGroup()
        page.add(rules_group)
        list_group = Adw.PreferencesGroup()
        list_group.set_header_suffix(btn_box)
        page.add(list_group)
        self.parent_check_map: dict[str, Gtk.CheckButton] = {}
        self.all_parent_ids: list[str] = []
        game_domain = get_game_domain(game_name)
        generation = self._generation

        def task() -> tuple[str, list[tuple[str, str, str, bool]]]:
            def display_id(uid: str) -> str:
                ident = self.manager.db.identities.get(uid)
                return str(ident.provider_mod_id) if ident and ident.provider_mod_id else uid

            req_display = display_id(self.req_mod_uid)
            all_reqs = self.manager.db.get_all_requirements_for_game(game_domain)
            local_mods = self.manager.db.get_installed_mod_summaries(game_domain)
            local = {str(m.get("mod_uid")): m for m in local_mods if m.get("mod_uid")}
            rows = []
            seen: set[str] = set()
            for req in all_reqs:
                if str(req.get("req_mod_uid")) != self.req_mod_uid or not req.get("mod_uid"):
                    continue
                pid = str(req["mod_uid"])
                if pid in seen:
                    continue
                seen.add(pid)
                mod = local.get(pid, {})
                disp = str(mod.get("provider_mod_id") or display_id(pid))
                rows.append(
                    (
                        pid,
                        disp,
                        str(mod.get("title") or f"Mod #{disp}"),
                        bool(req.get("is_ignored")),
                    )
                )
            return req_display, rows

        def loaded(result: tuple[str, list[tuple[str, str, str, bool]]]) -> None:
            if self._closed or generation != self._generation:
                return
            req_display, rows = result
            rules_group.set_title(
                safe_markup_escape(
                    translate(
                        "ui.dependency_graph.ignored_dialog.rules_group_title",
                        name=req_mod_name,
                        id=req_display,
                    )
                )
            )
            rules_group.set_description(
                safe_markup_escape(translate("ui.dependency_graph.ignored_dialog.rules_group_desc"))
            )
            for pid, disp, title, ignored in rows:
                self.all_parent_ids.append(pid)
                row = Adw.ActionRow()
                configure_action_row_overflow(
                    row,
                    title=f"{title} (#{disp})",
                    subtitle=translate("ui.dependency_graph.ignored_dialog.row_subtitle"),
                    title_lines=2,
                    subtitle_lines=1,
                )
                chk = Gtk.CheckButton()
                chk.set_valign(Gtk.Align.CENTER)
                chk.set_active(ignored)
                chk.connect("toggled", lambda *_args: setattr(self, "_dirty", True))
                row.add_suffix(chk)
                row.set_activatable_widget(chk)
                list_group.add(row)
                self.parent_check_map[pid] = chk
            if not rows:
                sel_all_btn.set_sensitive(False)
                desel_all_btn.set_sensitive(False)
                list_group.add(
                    Adw.ActionRow(
                        title=safe_markup_escape(
                            translate("ui.dependency_graph.ignored_dialog.empty_title")
                        ),
                        subtitle=safe_markup_escape(
                            translate("ui.dependency_graph.ignored_dialog.empty_subtitle")
                        ),
                    )
                )
            btn_save.set_sensitive(True)

        action_bar = Gtk.ActionBar()
        btn_cancel = Gtk.Button(label=translate("ui.common.cancel"))
        btn_cancel.connect("clicked", lambda _: self.close())
        btn_save = Gtk.Button(label=translate("ui.common.save"))
        btn_save.add_css_class("suggested-action")
        btn_save.set_sensitive(False)
        btn_save.connect("clicked", self._on_save_clicked)

        action_bar.pack_end(btn_save)
        action_bar.pack_end(btn_cancel)
        main_box.append(action_bar)
        self._run_task(task, loaded)

    def _set_all_checks(self, state: bool) -> None:
        if not self.parent_check_map:
            return
        self._dirty = True
        for chk in self.parent_check_map.values():
            chk.set_active(state)

    def _on_save_clicked(self, _btn: Gtk.Button) -> None:
        ignored_pids = [pid for pid, chk in self.parent_check_map.items() if chk.get_active()]
        self._generation += 1
        generation = self._generation
        _btn.set_sensitive(False)
        parent_ids = list(self.all_parent_ids)

        def done(_result: Any) -> None:
            if self._closed or generation != self._generation:
                return
            if self.on_saved:
                self.on_saved()
            self._dirty = False
            self._closing_confirmed = True
            self.close()

        def failed(_error: Exception) -> None:
            if not self._closed and generation == self._generation:
                _btn.set_sensitive(True)

        self._run_task(
            lambda: self.manager.set_ignored_dependency_selective(
                self.game_name, self.req_mod_uid, ignored_pids, parent_ids
            ),
            done,
            failed,
        )

    def _on_close_requested(self, *_args: Any) -> bool:
        """Prompt confirmation if unsaved changes exist upon closing."""
        if not self._dirty or self._closing_confirmed:
            self._cleanup()
            return False

        dialog = Adw.AlertDialog.new(
            translate("ui.dependency_graph.ignored_dialog.discard_dialog.heading"),
            translate("ui.dependency_graph.ignored_dialog.discard_dialog.body"),
        )
        dialog.add_response("cancel", translate("ui.common.cancel"))
        dialog.add_response(
            "discard",
            translate("ui.dependency_graph.ignored_dialog.discard_dialog.discard_btn"),
        )
        dialog.set_response_appearance("discard", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def _on_response(_d: Adw.AlertDialog, response: str) -> None:
            if response == "discard":
                self._closing_confirmed = True
                self.close()

        dialog.connect("response", _on_response)
        dialog.present(self)
        return True
