"""Modal dialog to edit an auto-optional keyword rule pattern."""

import logging
from typing import Any

from gi.repository import Adw, Gtk

from dunamodmanager.core.config import config
from dunamodmanager.core.i18n import translate
from dunamodmanager.gui.preferences.persistence_feedback import save_settings_with_feedback
from dunamodmanager.gui.utils.keybindings import bind_escape_to_close

logger = logging.getLogger(__name__)


class KeywordRuleDialog(Adw.Window):
    """Dialog to edit an existing keyword rule."""

    def __init__(
        self,
        parent: Gtk.Window | None = None,
        old_pat: str = "",
        on_saved: Any = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        if parent:
            self.set_transient_for(parent)
        self.set_modal(True)
        self.set_title(translate("ui.preferences.dialogs.keyword_rule.window_title"))
        self.set_default_size(440, 200)
        self.set_size_request(380, 180)
        bind_escape_to_close(self)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.set_content(box)

        header = Adw.HeaderBar()
        header.set_show_end_title_buttons(True)
        box.append(header)

        page = Adw.PreferencesPage()
        box.append(page)

        grp = Adw.PreferencesGroup(
            title=translate("ui.preferences.dialogs.keyword_rule.group_title"),
            description=translate("ui.preferences.dialogs.keyword_rule.group_desc"),
        )
        page.add(grp)

        entry_row = Adw.EntryRow(title=translate("ui.preferences.dialogs.keyword_rule.rule_title"))
        entry_row.set_text(old_pat)
        grp.add(entry_row)

        action_bar = Gtk.ActionBar()
        btn_cancel = Gtk.Button(label=translate("ui.common.cancel"))
        btn_cancel.connect("clicked", lambda _: self.close())

        btn_save = Gtk.Button(label=translate("ui.common.save"))
        btn_save.add_css_class("suggested-action")

        action_bar.pack_end(btn_save)
        action_bar.pack_end(btn_cancel)
        box.append(action_bar)

        def _do_save(_btn: Gtk.Button) -> None:
            new_text = entry_row.get_text().strip().lower()
            if not new_text:
                return
            if old_pat in config.optional_dependency_keywords:
                idx = config.optional_dependency_keywords.index(old_pat)
                config.optional_dependency_keywords[idx] = new_text
            elif new_text not in config.optional_dependency_keywords:
                config.optional_dependency_keywords.append(new_text)
            save_settings_with_feedback(parent)
            logger.info(
                "Updated auto-optional keyword rule '%s' -> '%s'",
                old_pat,
                new_text,
            )
            if on_saved:
                on_saved()
            self.close()

        btn_save.connect("clicked", _do_save)
        entry_row.connect("apply", lambda _: _do_save(btn_save))
