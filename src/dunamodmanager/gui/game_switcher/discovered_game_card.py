"""Shared artwork and actions for discovered games in onboarding and the library."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk

from dunamodmanager.core.i18n import translate
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.components.artwork import Artwork
from dunamodmanager.gui.components.rounded_image import RoundedAspectFrame
from dunamodmanager.gui.game_switcher.layout import CARD_WIDTHS
from dunamodmanager.gui.utils.text_overflow import configure_label_overflow


class DiscoveredGameCard(Gtk.Box):
    """Compact game artwork, preset status, and an explicit Add action."""

    def __init__(
        self,
        candidate: dict[str, Any],
        on_add: Callable[[], None],
        *,
        action_label: str | None = None,
        steam_app_label: str | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.set_hexpand(True)
        self.set_size_request(CARD_WIDTHS["small"], -1)
        self.display_name = str(candidate["name"])
        self.appid = str(candidate.get("appid") or "")
        details = [self.display_name]
        if self.appid:
            details.append(
                steam_app_label
                or translate("ui.game_switcher.add_game_dialog.steam_badge", appid=self.appid)
            )
        if candidate.get("path"):
            details.append(str(candidate["path"]))

        self.add_css_class("card")

        fallback = icons.create_symbolic_icon(icons.GAME, ["accent"])
        fallback.set_pixel_size(48)
        fallback.set_halign(Gtk.Align.CENTER)
        fallback.set_valign(Gtk.Align.CENTER)
        picture = Gtk.Picture(can_shrink=True, content_fit=Gtk.ContentFit.COVER)
        self.artwork = Artwork(picture, fallback)
        banner = RoundedAspectFrame(ratio=460 / 215, child=self.artwork.stack)
        banner.set_overflow(Gtk.Overflow.HIDDEN)
        self.append(banner)

        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, vexpand=True)
        info.set_margin_top(14)
        info.set_margin_bottom(14)
        info.set_margin_start(14)
        info.set_margin_end(14)
        self.append(info)

        title = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        if candidate.get("preset_matched"):
            preset = icons.create_symbolic_icon(icons.BADGE_CHECK, ["success"])
            preset.set_tooltip_text(translate("ui.game_switcher.add_game_dialog.preset_badge"))
            preset.set_valign(Gtk.Align.START)
            title.append(preset)
        self.title_label = Gtk.Label(xalign=0)
        configure_label_overflow(self.title_label, self.display_name, lines=2, hexpand=True)
        self.title_label.add_css_class("heading")
        title.append(self.title_label)
        info.append(title)

        source = Gtk.Label(xalign=0, halign=Gtk.Align.START)
        source.set_text(translate("ui.game_switcher.add_game_dialog.steam_source"))
        source.set_tooltip_text("\n".join(details))
        source.add_css_class("dim-label")
        info.append(source)

        self.add_button = Gtk.Button(
            label=action_label or translate("ui.game_switcher.add_game_dialog.manage_btn"),
            valign=Gtk.Align.END,
            vexpand=True,
        )
        self._add_handler = self.add_button.connect("clicked", lambda _button: on_add())
        info.append(self.add_button)

    def dispose(self) -> None:
        """Release artwork and the page callback before detaching the card."""
        self.artwork.reset()
        if self._add_handler:
            self.add_button.disconnect(self._add_handler)
            self._add_handler = 0
