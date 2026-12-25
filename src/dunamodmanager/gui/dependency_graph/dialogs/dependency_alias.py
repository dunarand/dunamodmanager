"""Modal dialog to add or edit a global dependency replacement."""

import logging
from typing import Any

from gi.repository import Adw, Gtk

from dunamodmanager.core.config import config
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.gui.components.search_picker import SearchPicker
from dunamodmanager.gui.dependency_graph.dialogs.base import OwnedManagerDialogMixin
from dunamodmanager.gui.utils.keybindings import bind_escape_to_close

logger = logging.getLogger(__name__)


class DependencyAliasDialog(OwnedManagerDialogMixin, Adw.Window):
    """Dialog to add or edit a global dependency replacement."""

    def __init__(
        self,
        parent: Gtk.Window | None = None,
        existing_alias: dict[str, Any] | None = None,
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
        self.set_title(
            translate("ui.dependency_analyzer.dependency_alias.edit_title")
            if existing_alias
            else translate("ui.dependency_analyzer.dependency_alias.add_title")
        )
        self.set_default_size(520, 548)
        self.set_size_request(440, 380)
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
            title=translate("ui.dependency_analyzer.dependency_alias.details_group_title"),
            description=translate("ui.dependency_analyzer.dependency_alias.details_group_desc"),
        )
        page.add(grp)

        src_row = Adw.EntryRow(
            title=translate("ui.dependency_analyzer.dependency_alias.source_id_title")
        )
        if existing_alias:
            src_row.set_text(
                str(
                    existing_alias.get("source_provider_mod_id")
                    or existing_alias.get("source_mod_uid", "")
                )
            )
        grp.add(src_row)

        game_domain = get_game_domain(game_name)

        tgt_row = Adw.EntryRow(
            title=translate("ui.dependency_analyzer.dependency_alias.replacement_id_title")
        )
        if existing_alias:
            tgt_row.set_text(
                str(
                    existing_alias.get("target_provider_mod_id")
                    or existing_alias.get("target_mod_uid", "")
                )
            )
        name_row = Adw.EntryRow(
            title=translate("ui.dependency_analyzer.dependency_alias.replacement_name_title")
        )
        if existing_alias:
            name_row.set_text(str(existing_alias.get("target_mod_name", "") or ""))
        notes_row = Adw.EntryRow(
            title=translate("ui.dependency_analyzer.dependency_alias.notes_title")
        )
        if existing_alias:
            notes_row.set_text(str(existing_alias.get("notes", "") or ""))

        self._selected_target_uid = ""
        self._selected_target_display = ""

        def _on_mod_picked(chosen: dict[str, Any]) -> None:
            uid = str(chosen.get("mod_uid") or "")
            disp = str(chosen.get("provider_mod_id") or uid)
            self._selected_target_uid = uid
            self._selected_target_display = disp
            tgt_row.set_text(disp)
            name_row.set_text(str(chosen.get("title") or ""))

        mod_picker = SearchPicker(
            placeholder_text=translate("ui.tool_config.search_mod_placeholder"),
            title=translate("ui.dependency_analyzer.dependency_alias.picker_title"),
            description=translate("ui.dependency_analyzer.dependency_alias.picker_desc"),
            items=[],
            on_item_selected=_on_mod_picked,
        )

        load_generation = self._generation

        def loaded(local_mods: Any) -> None:
            if not self._closed and load_generation == self._generation:
                mod_picker.set_items([m for m in local_mods if m.get("mod_uid")])

        _run_task(lambda: manager.db.get_installed_mod_summaries(game_domain), loaded)
        grp.add(tgt_row)
        grp.add(name_row)
        grp.add(notes_row)
        page.add(mod_picker)

        action_bar = Gtk.ActionBar()
        btn_cancel = Gtk.Button(label=translate("ui.common.cancel"))
        btn_cancel.connect("clicked", lambda _: self.close())

        btn_save = Gtk.Button(
            label=translate("ui.common.save") if existing_alias else translate("ui.common.add")
        )
        btn_save.add_css_class("suggested-action")

        action_bar.pack_end(btn_save)
        action_bar.pack_end(btn_cancel)
        box.append(action_bar)

        def _on_save(_: Gtk.Button) -> None:
            s = src_row.get_text().strip()
            t = tgt_row.get_text().strip()
            if not s or not t:
                return

            n = name_row.get_text().strip() or translate("ui.common.mod_id", id=t)
            notes = notes_row.get_text().strip()
            selected_uid = self._selected_target_uid
            selected_display = self._selected_target_display
            self._generation += 1
            generation = self._generation
            btn_save.set_sensitive(False)

            def _resolve_uid(raw_id: str, existing_key: str) -> str:
                if existing_alias and (
                    raw_id == str(existing_alias.get(f"{existing_key}_provider_mod_id"))
                    or raw_id == str(existing_alias.get(f"{existing_key}_mod_uid"))
                ):
                    return str(existing_alias.get(f"{existing_key}_mod_uid"))
                if manager and hasattr(manager, "db") and hasattr(manager.db, "identities"):
                    ident_repo = manager.db.identities
                    ident = None
                    if hasattr(ident_repo, "get"):
                        from uuid import UUID

                        is_uuid = False
                        try:
                            UUID(raw_id)
                            is_uuid = True
                        except ValueError:
                            logger.debug(
                                "Alias target %r is not a UUID; trying provider ID", raw_id
                            )
                        if is_uuid:
                            ident = ident_repo.get(raw_id)
                            if ident is not None:
                                return ident.mod_uid
                    if not ident and hasattr(ident_repo, "get_by_provider_id"):
                        ident_by_prov = ident_repo.get_by_provider_id(game_domain, raw_id)
                        if ident_by_prov:
                            return ident_by_prov.mod_uid
                return raw_id

            def task() -> None:
                s_uid = _resolve_uid(s, "source")
                t_uid = (
                    selected_uid
                    if (selected_uid and t == selected_display)
                    else _resolve_uid(t, "target")
                )

                orig_src = str(existing_alias.get("source_mod_uid", "")) if existing_alias else ""
                if existing_alias and orig_src and orig_src != s_uid:
                    manager.remove_dependency_alias(
                        game_name,
                        orig_src,
                        is_global=True,
                    )
                manager.set_dependency_alias(
                    game_name,
                    source_mod_uid=s_uid,
                    target_mod_uid=t_uid,
                    target_mod_name=n,
                    is_global=True,
                    notes=notes,
                )

            def done(_result: Any) -> None:
                if self._closed or generation != self._generation:
                    return
                if on_saved:
                    on_saved()
                self.close()

            def failed(_error: Exception) -> None:
                if not self._closed and generation == self._generation:
                    btn_save.set_sensitive(True)

            _run_task(task, done, failed)

        btn_save.connect("clicked", _on_save)
