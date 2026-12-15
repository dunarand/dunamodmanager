"""Preferences package re-exports."""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("GLib", "2.0")
gi.require_version("Gdk", "4.0")

from .dialogs.ignored_updates import IgnoredUpdatesDialog
from .window import PreferencesWindow

__all__ = ["PreferencesWindow", "IgnoredUpdatesDialog"]
