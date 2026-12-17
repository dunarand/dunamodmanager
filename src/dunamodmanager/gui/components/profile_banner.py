"""Action banner displayed above mod table when viewing an inactive profile."""

import logging
from collections.abc import Callable
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk, Pango

from dunamodmanager.core.i18n import translate, translate_markup
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.symbolic_icons import ACTIVATE_PROFILE, create_symbolic_button_content

logger = logging.getLogger(__name__)


class ProfileViewingBanner(Gtk.Box):
    """
    Action banner attached above mod list when inspecting a profile that is not deployed.
    Describes that displayed mod statuses reflect the selected profile and provides
    options to Activate & Deploy the profile, Save the draft, or return to the active profile.
    """

    def __init__(
        self,
        on_activate: Callable[[], None] | None = None,
        on_return: Callable[[], None] | None = None,
        on_save: Callable[[], None] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, **kwargs)
        self.on_activate = on_activate
        self.on_return = on_return
        self.on_save = on_save

        self.revealer = Gtk.Revealer()
        self.revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)
        self.revealer.set_transition_duration(200)
        self.revealer.set_reveal_child(False)
        self.append(self.revealer)

        self._current_profile_id: str | None = None
        self._current_profile_name: str = ""
        self._active_profile_name: str = ""
        self._dirty_count: int = 0
        self._hide_timeout_id: int = 0
        self._child_revealed_handler_id: int = self.revealer.connect(
            "notify::child-revealed", self._on_child_revealed_changed
        )

        self._build_content()
        self.connect("destroy", self._on_destroy)

    def cleanup(self) -> None:
        """Cancel any pending hide timeout source."""
        if self._hide_timeout_id != 0:
            try:
                GLib.source_remove(self._hide_timeout_id)
            except Exception as e:
                logger.debug("Failed removing profile banner hide timeout: %s", e)
            self._hide_timeout_id = 0

    def _on_destroy(self, *_args: Any) -> None:
        self.cleanup()
        if self._child_revealed_handler_id and self.revealer.handler_is_connected(
            self._child_revealed_handler_id
        ):
            self.revealer.disconnect(self._child_revealed_handler_id)
            self._child_revealed_handler_id = 0

    def _build_content(self) -> None:
        """Construct banner layout and action buttons."""
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        bar.add_css_class("scoping-banner")
        bar.set_hexpand(True)
        bar.set_margin_top(4)
        bar.set_margin_bottom(4)
        bar.set_margin_start(6)
        bar.set_margin_end(6)

        # Left Info Group
        info_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        info_box.set_valign(Gtk.Align.CENTER)
        info_box.set_hexpand(True)
        info_box.set_halign(Gtk.Align.START)

        icon = icons.create_symbolic_icon(icons.MANAGE_PROFILES, css_classes=["accent"])
        icon.set_property("accessible-role", Gtk.AccessibleRole.PRESENTATION)
        info_box.append(icon)

        self.lbl_info = Gtk.Label()
        self.lbl_info.set_use_markup(True)
        self.lbl_info.set_halign(Gtk.Align.START)
        self.lbl_info.set_ellipsize(Pango.EllipsizeMode.END)
        self.lbl_info.set_tooltip_text(translate("ui.profiles.viewing_banner_tooltip"))
        info_box.append(self.lbl_info)
        bar.append(info_box)

        # Right Action Buttons
        actions_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        actions_box.set_valign(Gtk.Align.CENTER)
        actions_box.set_halign(Gtk.Align.END)

        self.btn_activate = Gtk.Button(
            child=create_symbolic_button_content(
                ACTIVATE_PROFILE, translate("ui.profiles.viewing_banner_activate")
            )
        )
        self.btn_activate.add_css_class("suggested-action")
        self.btn_activate.connect("clicked", self._on_activate_clicked)
        actions_box.append(self.btn_activate)

        self.btn_save = Gtk.Button(label=translate("ui.profiles.viewing_banner_save"))
        self.btn_save.add_css_class("flat")
        self.btn_save.set_sensitive(False)
        self.btn_save.connect("clicked", self._on_save_clicked)
        actions_box.append(self.btn_save)

        self.btn_return = Gtk.Button(label=translate("ui.common.cancel"))
        self.btn_return.add_css_class("flat")
        self.btn_return.connect("clicked", self._on_return_clicked)
        actions_box.append(self.btn_return)

        bar.append(actions_box)
        self.revealer.set_child(bar)

    def show_banner(
        self, profile_id: str, profile_name: str, active_profile_name: str, dirty_count: int = 0
    ) -> None:
        """Reveal the banner describing that the displayed loadout is not deployed."""
        self._current_profile_id = profile_id
        self._current_profile_name = profile_name
        self._active_profile_name = active_profile_name
        self._dirty_count = dirty_count

        self._update_text()
        self.btn_return.set_label(
            translate("ui.profiles.viewing_banner_return", active=active_profile_name)
        )
        self.btn_save.set_sensitive(dirty_count > 0)

        self.set_visible(True)
        self.cleanup()
        self.revealer.set_reveal_child(True)

    def update_dirty_status(self, dirty_count: int) -> None:
        """Update uncommitted change indicator in the banner text and button state."""
        self._dirty_count = dirty_count
        self._update_text()
        self.btn_save.set_sensitive(dirty_count > 0)

    def _update_text(self) -> None:
        if self._dirty_count > 0:
            text = translate_markup(
                "ui.profiles.viewing_banner_text_dirty",
                name=self._current_profile_name,
                active=self._active_profile_name,
                count=self._dirty_count,
            )
        else:
            text = translate_markup(
                "ui.profiles.viewing_banner_text",
                name=self._current_profile_name,
                active=self._active_profile_name,
            )
        self.lbl_info.set_markup(text)

    def hide_banner(self) -> None:
        """Hide and collapse the viewing banner once the revealer finishes closing."""
        self.cleanup()
        self.revealer.set_reveal_child(False)
        if not self.revealer.get_child_revealed():
            self.set_visible(False)

    def _on_child_revealed_changed(self, revealer: Gtk.Revealer, _pspec: Any) -> None:
        if not revealer.get_reveal_child() and not revealer.get_child_revealed():
            self.set_visible(False)

    def _finalize_hide(self) -> bool:
        self._hide_timeout_id = 0
        if not self.revealer.get_reveal_child():
            self.set_visible(False)
        return False

    def _on_activate_clicked(self, _btn: Gtk.Button) -> None:
        if self.on_activate:
            self.on_activate()

    def _on_save_clicked(self, _btn: Gtk.Button) -> None:
        if self.on_save:
            self.on_save()

    def _on_return_clicked(self, _btn: Gtk.Button) -> None:
        if self.on_return:
            self.on_return()
