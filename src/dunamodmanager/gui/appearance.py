"""Apply the selected application palette and follow managed-game artwork."""

import logging
import threading
from collections.abc import Callable
from dataclasses import replace

from gi.repository import Adw, Gdk, GLib, GObject, Gtk

from dunamodmanager.core.analytics.models import RGBA
from dunamodmanager.core.appearance import (
    ARTWORK_THEME,
    BUILTIN_THEMES,
    SYSTEM_THEME,
    InterfacePalette,
    artwork_palette,
    builtin_palette,
)
from dunamodmanager.core.config import AppConfig
from dunamodmanager.core.events import GameCoverArtUpdated, GameSelected, event_bus
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.gui.styles import add_palette_provider
from dunamodmanager.gui.utils.async_helpers import run_in_background

logger = logging.getLogger(__name__)


def _load_artwork_accent(game_id: str) -> str | None:
    from dunamodmanager.core.analytics.color_extractor import PaletteExtractor
    from dunamodmanager.core.image_normalizer import load_gdk_pixbuf
    from dunamodmanager.core.plugins.assets import get_game_cover_bytes
    from dunamodmanager.core.plugins.registry import plugin_registry

    plugin = plugin_registry.find_plugin(game_id)
    if plugin is None:
        return None
    data = get_game_cover_bytes(plugin)
    if not data:
        return None
    loader = load_gdk_pixbuf().PixbufLoader()
    loader.write(data)
    loader.close()
    pixbuf = loader.get_pixbuf()
    colors = PaletteExtractor.extract_from_pixbuf(pixbuf) if pixbuf is not None else []
    accent = PaletteExtractor.generate_theme_from_palette(colors).primary_accent if colors else None
    return accent.to_hex() if accent else None


class AppearanceController(GObject.Object):
    """Own the single display palette, editor preview, and artwork task."""

    changed = GObject.Signal()

    def __init__(self, config: AppConfig) -> None:
        super().__init__()
        self.config = config
        self.saving = False
        self.artwork_loading = False
        self._game_id = config.get_active_game_id()
        self._artwork_accent: str | None = None
        self._artwork_cache: dict[str, str] = {}
        self._generation = 0
        self._closed = False
        self._preview: InterfacePalette | None = None
        self._applied: InterfacePalette | None = None
        self._provider: Gtk.CssProvider | None = None
        display = Gdk.Display.get_default()
        if display is None:
            raise RuntimeError("appearance requires a GTK display")
        self._display = display
        self._style = Adw.StyleManager.get_default()
        self._original_scheme = self._style.get_color_scheme()
        self._active_id = self._resolve_selected_id()
        self._changing_scheme = False
        signals = ["notify::dark", "notify::high-contrast"]
        if hasattr(self._style.props, "accent_color"):
            signals.append("notify::accent-color")
        self._style_handlers = [
            self._style.connect(signal, self._on_style_changed) for signal in signals
        ]
        self._unsubscribers = [
            event_bus.subscribe(GameCoverArtUpdated, self._on_cover_updated, dispatch_to_ui=True),
            event_bus.subscribe(GameSelected, self._on_game_selected),
        ]
        self._refresh_artwork()

    @property
    def custom_themes(self) -> dict[str, tuple[str, InterfacePalette]]:
        themes = {}
        for theme_id, data in self.config.custom_themes.items():
            if theme_id not in (SYSTEM_THEME, ARTWORK_THEME) and theme_id not in BUILTIN_THEMES:
                entry = InterfacePalette.from_config(data)
                if entry is not None:
                    themes[theme_id] = entry
        return themes

    @property
    def selected_id(self) -> str:
        return self._active_id

    def _resolve_selected_id(self) -> str:
        theme_id = self.config.appearance_theme
        if (
            theme_id in (SYSTEM_THEME, ARTWORK_THEME)
            or theme_id in BUILTIN_THEMES
            or theme_id in self.custom_themes
        ):
            return theme_id
        return SYSTEM_THEME

    @property
    def artwork_available(self) -> bool:
        return self._artwork_accent is not None

    @property
    def high_contrast(self) -> bool:
        return self._style.get_high_contrast()

    def _selected_palette(self) -> InterfacePalette | None:
        name = BUILTIN_THEMES.get(self._active_id)
        if name is not None:
            return builtin_palette(name)
        if self._active_id == ARTWORK_THEME and self._artwork_accent is not None:
            return artwork_palette(self._artwork_accent, dark=self._style.get_dark())
        custom = self.custom_themes.get(self._active_id)
        return custom[1] if custom else None

    def editor_base(self) -> InterfacePalette:
        palette = self._selected_palette()
        if palette is not None:
            return palette
        base = builtin_palette("Adwaita Dark" if self._style.get_dark() else "Adwaita Light")
        get_accent = getattr(self._style, "get_accent_color_rgba", None)
        accent = get_accent() if get_accent is not None else None
        return (
            replace(base, accent=RGBA(accent.red, accent.green, accent.blue).to_hex())
            if accent
            else base
        )

    def set_preview(self, palette: InterfacePalette | None) -> None:
        self._preview = palette
        self._apply()

    def _apply(self) -> None:
        if self._closed:
            return
        palette = self._preview or self._selected_palette()
        high_contrast = self.high_contrast
        scheme = Adw.ColorScheme.DEFAULT
        if not high_contrast and (self._preview is not None or self._active_id != ARTWORK_THEME):
            if palette is not None:
                scheme = Adw.ColorScheme.FORCE_DARK if palette.dark else Adw.ColorScheme.FORCE_LIGHT
        self._changing_scheme = True
        try:
            self._style.set_color_scheme(scheme)
        finally:
            self._changing_scheme = False
        if self._preview is None and self._active_id == ARTWORK_THEME:
            palette = self._selected_palette()
        if high_contrast:
            palette = None
        if palette == self._applied:
            return
        self._remove_provider()
        if palette is not None:
            self._provider = add_palette_provider(self._display, palette)
        self._applied = palette

    def _on_style_changed(self, *_args: object) -> None:
        if not self._changing_scheme:
            self._apply()
            self.emit("changed")

    def set_game(self, game_id: str) -> None:
        if self._closed or self._game_id == game_id:
            return
        self._game_id = game_id
        self._refresh_artwork(keep_current=bool(game_id))

    def _on_game_selected(self, event: GameSelected) -> None:
        if self._closed:
            return
        if threading.current_thread() is threading.main_thread():
            self.set_game(event.game_id)
            return
        GLib.idle_add(self._apply_game_selected, event.game_id)

    def _apply_game_selected(self, game_id: str) -> bool:
        if not self._closed:
            self.set_game(game_id)
        return False

    def _on_cover_updated(self, event: GameCoverArtUpdated) -> None:
        if self._closed:
            return
        target_domain = event.domain_name.casefold()
        for cached_game in [
            gid for gid in self._artwork_cache if get_game_domain(gid).casefold() == target_domain
        ]:
            self._artwork_cache.pop(cached_game, None)
        if (
            self._active_id == ARTWORK_THEME
            and self._game_id
            and target_domain == get_game_domain(self._game_id).casefold()
        ):
            self._refresh_artwork(keep_current=True, bypass_cache=True)

    def _refresh_artwork(self, *, keep_current: bool = False, bypass_cache: bool = False) -> None:
        self._generation += 1
        generation = self._generation
        game_id = self._game_id
        if self._active_id == ARTWORK_THEME and game_id and not bypass_cache:
            cached = self._artwork_cache.get(game_id)
            if cached is not None:
                self._artwork_accent = cached
                self.artwork_loading = False
                self._apply()
                self.emit("changed")
                return
        if not keep_current:
            self._artwork_accent = None
        self.artwork_loading = self._active_id == ARTWORK_THEME and bool(game_id)
        self._apply()
        self.emit("changed")
        if not self.artwork_loading:
            return

        def loaded(result: str | None) -> None:
            if generation == self._generation:
                if result is not None:
                    self._artwork_cache[game_id] = result
                self._artwork_accent = result
                self.artwork_loading = False
                self._apply()
                self.emit("changed")

        def failed(error: Exception) -> None:
            logger.debug("Could not derive app colors for %s: %s", game_id, error)
            loaded(None)

        run_in_background(lambda: _load_artwork_accent(game_id), loaded, failed)

    def save(
        self,
        theme_id: str,
        on_done: Callable[[Exception | None], None],
        *,
        edit_id: str | None = None,
        entry: tuple[str, InterfacePalette] | None = None,
    ) -> None:
        """Save a selection, palette edit, or removal on the persistence worker."""
        if self._closed or self.saving:
            return
        original_id = self._active_id
        custom = dict(self.config.custom_themes)
        if edit_id is not None:
            if entry is None:
                custom.pop(edit_id, None)
            else:
                name, palette = entry
                previous = custom.get(edit_id)
                custom[edit_id] = {
                    **(previous if isinstance(previous, dict) else {}),
                    **palette.to_config(name),
                }
        self.saving = True

        def finished(error: Exception | None) -> None:
            if self._closed:
                return
            self.saving = False
            if error is None:
                self._preview = None
                self._active_id = self._resolve_selected_id()
                if self._active_id != original_id:
                    self._refresh_artwork()
                else:
                    self._apply()
                    self.emit("changed")
            else:
                self.emit("changed")
            on_done(error)

        self.emit("changed")
        run_in_background(
            lambda: self.config.save_appearance(theme_id, custom),
            lambda _result: finished(None),
            finished,
        )

    def _remove_provider(self) -> None:
        if self._provider is not None and not self._display.is_closed():
            Gtk.StyleContext.remove_provider_for_display(self._display, self._provider)
        self._provider = None

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._generation += 1
        self._artwork_cache.clear()
        for unsubscribe in self._unsubscribers:
            unsubscribe()
        self._unsubscribers.clear()
        for handler in self._style_handlers:
            self._style.disconnect(handler)
        self._remove_provider()
        self._style.set_color_scheme(self._original_scheme)
