"""Modal dialog to view and un-ignore mod updates."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from gi.repository import Adw, Gtk

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.keybindings import bind_escape_to_close
from dunamodmanager.gui.utils.markup import make_plain_action_row
from dunamodmanager.gui.utils.text_overflow import configure_action_row_overflow

if TYPE_CHECKING:
    from dunamodmanager.core.manager import ModManager

logger = logging.getLogger(__name__)


class IgnoredUpdatesDialog(Adw.Window):
    """Modal dialog to view and un-ignore mod updates."""

    def __init__(
        self,
        parent: Gtk.Window,
        manager: ModManager,
        game_name: str,
        on_changed: Any = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.set_transient_for(parent)
        self.set_modal(True)
        self.set_title(
            translate("ui.preferences.dialogs.ignored_updates.window_title", game_name=game_name)
        )
        self.set_default_size(520, 520)
        self.set_size_request(440, 380)
        bind_escape_to_close(self)

        self.manager = manager
        self.game_name = game_name
        self.on_changed = on_changed
        self._filter_query = ""
        self._closed = False
        self._generation = 0
        self._saving = False
        self._ignored: dict[str, Any] = {}
        self._local_mods: list[dict[str, Any]] = []
        self.connect("close-request", self._on_close)
        self.connect("destroy", self._on_close)

        main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.set_content(main_box)

        header = Adw.HeaderBar()
        header.set_show_end_title_buttons(True)
        main_box.append(header)

        page = Adw.PreferencesPage()
        main_box.append(page)

        self.group = Adw.PreferencesGroup(
            description=translate("ui.preferences.dialogs.ignored_updates.description"),
        )
        page.add(self.group)

        search_entry_row = Adw.ActionRow(title="")
        self.search_entry = Gtk.SearchEntry()
        self.search_entry.set_placeholder_text(
            translate("ui.preferences.dialogs.ignored_updates.search_placeholder")
        )
        self.search_entry.set_hexpand(True)
        self.search_entry.connect("search-changed", self._on_search_changed)
        search_entry_row.set_child(self.search_entry)
        self.group.add(search_entry_row)

        self._child_rows: list[Gtk.Widget] = []
        self._load_list()

    def destroy(self) -> None:
        self._on_close()
        super().destroy()

    def _on_close(self, *_args: Any) -> bool:
        self._closed = True
        self._generation += 1
        return False

    def _load_list(self) -> None:
        self._generation += 1
        generation = self._generation

        def task() -> tuple[Any, Any]:
            return (
                self.manager.get_all_ignored_updates(self.game_name),
                self.manager.db.get_installed_mod_summaries(get_game_domain(self.game_name)),
            )

        def done(result: tuple[Any, Any]) -> None:
            if self._closed or generation != self._generation:
                return
            self._ignored, self._local_mods = result
            self._refresh_list()

        run_in_background(task, done)

    def _on_search_changed(self, entry: Gtk.SearchEntry) -> None:
        self._filter_query = entry.get_text().strip().lower()
        self._refresh_list()

    def _refresh_list(self) -> None:
        for r in self._child_rows:
            self.group.remove(r)
        self._child_rows.clear()

        ignored_dict = self._ignored
        if not ignored_dict:
            empty_row = make_plain_action_row(
                title=translate("ui.preferences.dialogs.ignored_updates.empty_title"),
                subtitle=translate(
                    "ui.preferences.dialogs.ignored_updates.empty_subtitle",
                    game_name=self.game_name,
                ),
            )
            empty_row.add_css_class("dim-label")
            self.group.add(empty_row)
            self._child_rows.append(empty_row)
            return

        local_mods = self._local_mods
        local_map = {
            str(m.get("mod_uid")): str(m.get("title") or "") for m in local_mods if m.get("mod_uid")
        }
        local_provider_map = {
            str(m.get("mod_uid")): str(m.get("provider_mod_id") or "")
            for m in local_mods
            if m.get("mod_uid")
        }

        matched_count = 0
        for mod_uid, ignored_ver in ignored_dict.items():
            mod_uid_str = str(mod_uid)
            title = local_map.get(mod_uid_str) or f"Mod #{mod_uid_str}"
            prov_id = local_provider_map.get(mod_uid_str)
            row_title = f"{title} (#{prov_id})" if prov_id else title
            subtitle = (
                translate(
                    "ui.preferences.dialogs.ignored_updates.ignored_version",
                    version=ignored_ver,
                )
                if ignored_ver
                else translate("ui.preferences.dialogs.ignored_updates.ignored_all")
            )

            if self._filter_query:
                if (
                    self._filter_query not in title.lower()
                    and self._filter_query not in mod_uid_str.lower()
                    and (not prov_id or self._filter_query not in prov_id.lower())
                ):
                    continue

            matched_count += 1
            row = Adw.ActionRow()
            configure_action_row_overflow(
                row,
                title=row_title,
                subtitle=subtitle,
                title_lines=1,
                subtitle_lines=1,
            )

            btn_unignore = icons.create_symbolic_button(
                icons.REMOVE_IGNORED_RULE,
                css_classes=["destructive-action"],
                tooltip_text=translate("ui.preferences.dialogs.ignored_updates.unignore_tooltip"),
            )
            btn_unignore.set_valign(Gtk.Align.CENTER)
            btn_unignore.set_sensitive(not self._saving)

            def _do_unignore(_b: Gtk.Button, m_id=mod_uid_str):
                if self._saving:
                    return
                self._saving = True
                self._generation += 1
                generation = self._generation
                self._refresh_list()

                def done(_result: Any) -> None:
                    if self._closed or generation != self._generation:
                        return
                    self._saving = False
                    self._ignored.pop(m_id, None)
                    self._refresh_list()

                    # Sync in-memory models across parent windows
                    root = self.get_root()
                    parent = self.get_transient_for()
                    for win in (parent, root):
                        if win and hasattr(win, "update_mod_ignored_state"):
                            win.update_mod_ignored_state(m_id, False)
                        elif win and hasattr(win, "get_transient_for") and win.get_transient_for():
                            parent_window = win.get_transient_for()
                            if parent_window and hasattr(parent_window, "update_mod_ignored_state"):
                                parent_window.update_mod_ignored_state(m_id, False)

                    if self.on_changed:
                        try:
                            self.on_changed()
                        except Exception as e:
                            logger.debug("on_changed callback error: %s", e)

                def failed(_error: Exception) -> None:
                    if not self._closed and generation == self._generation:
                        self._saving = False
                        self._refresh_list()

                run_in_background(
                    lambda: self.manager.set_mod_update_ignored(
                        self.game_name, m_id, ignored=False
                    ),
                    done,
                    failed,
                )

            btn_unignore.connect("clicked", _do_unignore)
            row.add_suffix(btn_unignore)
            self.group.add(row)
            self._child_rows.append(row)

        if matched_count == 0 and self._filter_query:
            no_match_row = make_plain_action_row(
                title=translate("ui.preferences.dialogs.ignored_updates.no_match_title"),
                subtitle=translate(
                    "ui.preferences.dialogs.ignored_updates.no_match_subtitle",
                    query=self._filter_query,
                ),
            )
            no_match_row.add_css_class("dim-label")
            self.group.add(no_match_row)
            self._child_rows.append(no_match_row)
