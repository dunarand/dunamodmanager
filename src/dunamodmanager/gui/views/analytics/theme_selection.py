"""Shared palette selection for the Mod Analytics views."""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any

import gi

gi.require_version("Adw", "1")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, GdkPixbuf, GObject, Gtk  # type: ignore

from dunamodmanager.core.analytics.color_extractor import THEME_PRESETS, PaletteExtractor
from dunamodmanager.core.analytics.models import RGBA, CardTheme
from dunamodmanager.core.i18n import translate
from dunamodmanager.gui.utils.async_helpers import run_in_background

logger = logging.getLogger(__name__)

_SYSTEM = "system"
_ARTWORK = "artwork"
_OPTIONS = (_SYSTEM, _ARTWORK, *THEME_PRESETS)


class AnalyticsThemeSelection(GObject.Object):
    """Resolve the selected palette once and notify both views on the main loop."""

    __gsignals__ = {
        "changed": (GObject.SignalFlags.RUN_FIRST, None, (bool,)),
    }

    def __init__(self) -> None:
        super().__init__()
        self.options = Gtk.StringList.new(
            [
                translate("ui.analytics.theme.system"),
                translate("ui.analytics.theme.artwork"),
                *THEME_PRESETS,
            ]
        )
        self.selected = 0
        self._artwork: GdkPixbuf.Pixbuf | None = None
        self._artwork_palette: CardTheme | None = None
        self._extraction_generation = 0
        self._closed = False

        self._style_manager = Adw.StyleManager.get_default()
        self.palette = self._system_palette()
        signals = ["notify::dark", "notify::high-contrast"]
        if hasattr(self._style_manager.props, "accent_color"):
            signals.append("notify::accent-color")
        self._style_handlers = [
            self._style_manager.connect(signal, self._on_system_style_changed) for signal in signals
        ]

    @property
    def uses_system_palette(self) -> bool:
        option = _OPTIONS[self.selected]
        return option == _SYSTEM or (option == _ARTWORK and self._artwork_palette is None)

    def select(self, index: int) -> None:
        if self._closed or index == self.selected or not 0 <= index < len(_OPTIONS):
            return
        self.selected = index
        self._refresh_artwork_palette(selection_changed=True)

    def set_artwork(self, pixbuf: GdkPixbuf.Pixbuf | None) -> None:
        if self._closed or pixbuf is self._artwork:
            return
        self._artwork = pixbuf
        if _OPTIONS[self.selected] == _ARTWORK:
            self._refresh_artwork_palette()

    def _refresh_artwork_palette(self, *, selection_changed: bool = False) -> None:
        self._extraction_generation += 1
        generation = self._extraction_generation
        pixbuf = self._artwork
        if _OPTIONS[self.selected] != _ARTWORK or pixbuf is None:
            self._artwork_palette = None
            self._update_palette(selection_changed=selection_changed)
            return
        if selection_changed:
            self._update_palette(selection_changed=True)

        def extract() -> CardTheme | None:
            colors = PaletteExtractor.extract_from_pixbuf(pixbuf)
            return PaletteExtractor.generate_theme_from_palette(colors) if colors else None

        def extracted(palette: CardTheme | None) -> None:
            if generation == self._extraction_generation:
                self._artwork_palette = palette
                self._update_palette()

        def failed(error: Exception) -> None:
            if generation == self._extraction_generation:
                logger.debug("Failed deriving analytics palette from artwork: %s", error)
                if self._artwork_palette is not None:
                    self._artwork_palette = None
                    self._update_palette()

        run_in_background(extract, extracted, failed)

    def _update_palette(self, *, selection_changed: bool = False) -> None:
        option = _OPTIONS[self.selected]
        if self.uses_system_palette:
            self.palette = self._system_palette()
        elif self._artwork_palette is not None:
            self.palette = self._artwork_palette
        else:
            self.palette = THEME_PRESETS[option]
        self.emit("changed", selection_changed)

    def _system_palette(self) -> CardTheme:
        base = THEME_PRESETS["Adwaita Dark" if self._style_manager.get_dark() else "Adwaita Light"]
        get_accent_color = getattr(self._style_manager, "get_accent_color_rgba", None)
        accent = get_accent_color() if get_accent_color is not None else None
        return replace(
            base,
            name="System",
            primary_accent=RGBA(accent.red, accent.green, accent.blue, accent.alpha)
            if accent is not None
            else base.primary_accent,
            text_muted=base.text_primary
            if self._style_manager.get_high_contrast()
            else base.text_muted,
        )

    def _on_system_style_changed(self, *_args: Any) -> None:
        if self.uses_system_palette:
            self._update_palette()

    def close(self) -> None:
        self._closed = True
        self._extraction_generation += 1
        self._artwork = None
        for handler in self._style_handlers:
            self._style_manager.disconnect(handler)
        self._style_handlers.clear()
