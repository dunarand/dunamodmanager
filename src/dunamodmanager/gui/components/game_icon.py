"""Small game icon with a built-in fallback."""

from __future__ import annotations

from gi.repository import GdkPixbuf, Gtk

from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.icons import GAME_ICON_SIZE, load_game_icon
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.image_helpers import pixbuf_to_texture


class GameIcon(Gtk.Image):
    """Display the resolved game icon once it is ready."""

    def __init__(self) -> None:
        super().__init__(icon_name=icons.GAME, pixel_size=GAME_ICON_SIZE, valign=Gtk.Align.CENTER)
        self._generation = 0

    def reset(self) -> None:
        self._generation += 1
        self.set_from_icon_name(icons.GAME)

    def load(self, plugin: BaseGamePlugin | None) -> None:
        self._generation += 1
        generation = self._generation
        if plugin is None:
            self.set_from_icon_name(icons.GAME)
            return

        def loaded(image: GdkPixbuf.Pixbuf | None) -> None:
            if generation != self._generation:
                return
            texture = pixbuf_to_texture(image) if image is not None else None
            if texture is None:
                self.set_from_icon_name(icons.GAME)
            else:
                self.set_from_paintable(texture)

        run_in_background(lambda: load_game_icon(plugin), loaded, lambda _error: loaded(None))
