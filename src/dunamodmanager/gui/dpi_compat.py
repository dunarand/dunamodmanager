"""Process-local workaround for broken default-DPI SP conversion."""

import logging

from gi.repository import Adw, Gdk, GObject, Gtk

logger = logging.getLogger(__name__)
_DEFAULT_DPI = 96 * 1024


class DpiCompatibility:
    """Keep default SP lengths usable, on the GTK main thread.

    Some Libadwaita builds convert GTK's valid -1 (default resolution)
    sentinel to zero pixels. Repair only a nonpositive DPI whose conversion
    is broken; healthy defaults and explicit accessibility DPI stay untouched.
    Gtk.Settings overrides are local to this process, never persisted.
    """

    def __init__(self, settings: Gtk.Settings) -> None:
        self._settings = settings
        self._fallback_applied = False
        self._display = Gdk.Display.get_default()
        self._display_handler = (
            self._display.connect("setting-changed", self._display_setting_changed)
            if self._display is not None
            else 0
        )
        # Desktop settings can change after startup, including back to -1.
        self._handler = settings.connect("notify::gtk-xft-dpi", self._normalize)
        self._normalize(settings)

    def _normalize(self, settings: Gtk.Settings, _pspec: GObject.ParamSpec | None = None) -> None:
        dpi = settings.get_property("gtk-xft-dpi")
        # A notification from our own write can arrive after this callback returns.
        if dpi != _DEFAULT_DPI:
            self._fallback_applied = False
        if dpi <= 0 and Adw.LengthUnit.to_px(Adw.LengthUnit.SP, 1, settings) <= 0:
            logger.debug("Repairing broken SP conversion for GTK default DPI %s", dpi)
            self._fallback_applied = True
            settings.set_property("gtk-xft-dpi", _DEFAULT_DPI)

    def _display_setting_changed(self, _display: Gdk.Display, name: str) -> None:
        if name == "gtk-xft-dpi" and self._fallback_applied:
            # An application override otherwise masks later desktop text scaling.
            # Re-read the backend value before deciding whether it needs repair.
            self._settings.reset_property(name)

    def close(self) -> None:
        """Stop watching settings; safe after partial startup or repeated teardown."""
        if self._handler:
            self._settings.disconnect(self._handler)
            self._handler = 0
        if self._display_handler and self._display is not None:
            self._display.disconnect(self._display_handler)
            self._display_handler = 0
