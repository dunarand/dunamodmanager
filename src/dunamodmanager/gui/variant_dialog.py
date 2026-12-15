"""Interactive Variant Selector dialog for choosing mod options and refit variants."""

import logging
from collections.abc import Callable
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

from dunamodmanager.core.i18n import translate
from dunamodmanager.gui.utils.keybindings import bind_escape_to_close
from dunamodmanager.gui.utils.markup import safe_markup_escape

logger = logging.getLogger(__name__)


class VariantSelectorDialog(Adw.Window):
    """
    Dialog presenting detected mod variants (e.g. body refits, colorways)
    with Option B profile isolation support.
    """

    def __init__(
        self,
        parent: Gtk.Window,
        mod_item: Any,
        variants: list[str],
        current_variant: str | None = None,
        on_apply_callback: Callable[[str, bool], None] | None = None,
        on_cancel_callback: Callable[[], None] | None = None,
        is_profile_specific: bool = False,
        active_profile_name: str = "",
    ) -> None:
        super().__init__(transient_for=parent, modal=True)
        self.mod_item = mod_item
        self.variants = variants
        self.current_variant = current_variant
        self.on_apply_callback = on_apply_callback
        self.on_cancel_callback = on_cancel_callback
        self.is_profile_specific = is_profile_specific
        self.active_profile_name = active_profile_name
        self._finished = False

        self.set_title(translate("ui.variant_selector.title"))
        self.set_default_size(480, 420)
        bind_escape_to_close(self, on_close=self._on_cancel)
        self.connect("close-request", self._on_close_request)

        self._selected_variant: str | None = current_variant or (variants[0] if variants else None)
        self._build_ui()

    def _build_ui(self) -> None:
        main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.set_content(main_box)

        # HeaderBar with Cancel, Apply, and Title buttons
        header_bar = Adw.HeaderBar()
        header_bar.set_show_end_title_buttons(True)
        header_bar.set_show_start_title_buttons(False)

        self._btn_cancel = Gtk.Button(label=translate("ui.variant_selector.cancel_button"))
        self._btn_cancel.connect("clicked", self._on_cancel)
        header_bar.pack_start(self._btn_cancel)

        self._btn_apply = Gtk.Button(label=translate("ui.variant_selector.apply_button"))
        self._btn_apply.add_css_class("suggested-action")
        self._btn_apply.connect("clicked", self._on_apply)
        self._btn_apply.set_sensitive(bool(self.variants))
        header_bar.pack_end(self._btn_apply)

        main_box.append(header_bar)

        # Scrollable content
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_vexpand(True)

        content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        content_box.set_margin_top(16)
        content_box.set_margin_bottom(16)
        content_box.set_margin_start(16)
        content_box.set_margin_end(16)

        # Variants group
        pref_group = Adw.PreferencesGroup()
        title_str = getattr(self.mod_item, "title", "Mod")
        pref_group.set_title(safe_markup_escape(title_str))
        pref_group.set_description(safe_markup_escape(translate("ui.variant_selector.description")))

        first_check: Gtk.CheckButton | None = None
        self._check_buttons: dict[str, Gtk.CheckButton] = {}

        for var_name in self.variants:
            row = Adw.ActionRow(title=safe_markup_escape(var_name))
            check = Gtk.CheckButton()
            if first_check is None:
                first_check = check
            else:
                check.set_group(first_check)

            if var_name == self._selected_variant or (
                self._selected_variant is None and first_check == check
            ):
                check.set_active(True)
                self._selected_variant = var_name

            check.connect("toggled", self._on_check_toggled, var_name)
            self._check_buttons[var_name] = check

            row.add_prefix(check)
            row.set_activatable_widget(check)
            pref_group.add(row)

        content_box.append(pref_group)

        # Profile-specific scope group (Option B)
        profile_group = Adw.PreferencesGroup()
        self._profile_switch = Adw.SwitchRow()
        self._profile_switch.set_title(
            safe_markup_escape(translate("ui.variant_selector.profile_only"))
        )
        prof_name = self.active_profile_name or "Default"
        self._profile_switch.set_subtitle(
            safe_markup_escape(
                translate("ui.variant_selector.profile_only_subtitle", profile=prof_name)
            )
        )
        self._profile_switch.set_active(self.is_profile_specific)
        profile_group.add(self._profile_switch)

        content_box.append(profile_group)
        scroll.set_child(content_box)
        main_box.append(scroll)

    def _on_check_toggled(self, btn: Gtk.CheckButton, var_name: str) -> None:
        if btn.get_active():
            self._selected_variant = var_name
            self._btn_apply.set_sensitive(True)

    def _on_apply(self, _btn: Gtk.Button) -> None:
        if self._finished or not self._selected_variant:
            return
        self._finished = True
        is_profile = self._profile_switch.get_active()
        self.destroy()
        if self.on_apply_callback:
            self.on_apply_callback(self._selected_variant, is_profile)

    def _on_cancel(self, _btn: Gtk.Button | None = None) -> None:
        if self._finished:
            return
        self._finished = True
        self.destroy()
        if self.on_cancel_callback:
            self.on_cancel_callback()

    def _on_close_request(self, _window: Gtk.Window) -> bool:
        self._on_cancel()
        return True
