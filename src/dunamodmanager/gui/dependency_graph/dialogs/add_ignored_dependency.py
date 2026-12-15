"""Modal dialog to choose a mod and configure dependency ignore settings."""

from typing import Any

from gi.repository import Adw, Gtk

from dunamodmanager.core.config import config
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.gui.components.search_picker import SearchPicker
from dunamodmanager.gui.dependency_graph.dialogs.base import OwnedManagerDialogMixin
from dunamodmanager.gui.utils.keybindings import bind_escape_to_close


class AddIgnoredDependencyDialog(OwnedManagerDialogMixin, Adw.Window):
    """Dialog to choose a mod and configure ignore settings."""

    def __init__(
        self,
        parent: Gtk.Window | None = None,
        manager: Any = None,
        on_saved: Any = None,
        *,
        game_name: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        if parent:
            self.set_transient_for(parent)
        self.set_modal(True)
        self.set_title(translate("ui.dependency_analyzer.add_ignored_dependency.window_title"))
        self.set_default_size(480, 620)
        self.set_size_request(400, 220)
        bind_escape_to_close(self)

        if game_name is None:
            game_name = config.get_active_game_id()
        manager = self._init_owned_manager(parent, manager)
        _run_task = self._run_task

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.set_content(box)

        header = Adw.HeaderBar()
        header.set_show_end_title_buttons(True)
        box.append(header)

        page = Adw.PreferencesPage()
        page.set_vexpand(True)
        box.append(page)

        grp = Adw.PreferencesGroup(
            title=translate("ui.dependency_analyzer.add_ignored_dependency.target_group_title"),
            description=translate(
                "ui.dependency_analyzer.add_ignored_dependency.target_group_desc"
            ),
        )
        page.add(grp)

        game_domain = get_game_domain(game_name)

        req_row = Adw.EntryRow(
            title=translate("ui.dependency_analyzer.add_ignored_dependency.mod_id_title")
        )
        req_name_row = Adw.EntryRow(
            title=translate("ui.dependency_analyzer.add_ignored_dependency.mod_name_title")
        )
        grp.add(req_row)
        grp.add(req_name_row)

        def _on_picked(chosen: dict[str, Any]) -> None:
            req_row.set_text(str(chosen.get("mod_uid") or ""))
            req_name_row.set_text(str(chosen.get("title") or ""))

        mod_picker = SearchPicker(
            placeholder_text=translate("ui.tool_config.search_mod_placeholder"),
            title=translate("ui.dependency_analyzer.add_ignored_dependency.picker_title"),
            description=translate("ui.dependency_analyzer.add_ignored_dependency.picker_desc"),
            items=[],
            on_item_selected=_on_picked,
        )

        load_generation = self._generation

        def loaded(local_mods: Any) -> None:
            if not self._closed and load_generation == self._generation:
                mod_picker.set_items([m for m in local_mods if m.get("mod_uid")])

        _run_task(lambda: manager.db.get_installed_mod_summaries(game_domain), loaded)
        page.add(mod_picker)

        action_bar = Gtk.ActionBar()
        btn_cancel = Gtk.Button(label=translate("ui.common.cancel"))
        btn_cancel.connect("clicked", lambda _: self.close())

        btn_next = Gtk.Button(label=translate("ui.common.next"))
        btn_next.add_css_class("suggested-action")

        action_bar.pack_end(btn_next)
        action_bar.pack_end(btn_cancel)
        box.append(action_bar)

        def _on_next(_: Gtk.Button) -> None:
            r = req_row.get_text().strip()
            if not r:
                return
            r_name = req_name_row.get_text().strip() or translate("ui.common.mod_id", id=r)
            self.close()

            from dunamodmanager.gui.dependency_graph import (
                IgnoredDependencySelectorDialog,
            )

            sel_dlg = IgnoredDependencySelectorDialog(
                parent=parent,
                game_name=game_name,
                req_mod_uid=r,
                req_mod_name=r_name,
                manager=None if self._owns_manager else manager,
                on_saved=on_saved,
            )
            sel_dlg.present()

        btn_next.connect("clicked", _on_next)
