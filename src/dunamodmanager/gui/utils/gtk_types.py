"""Shared GTK argument types for custom widget overrides."""

from typing import Literal

from gi.repository import Gtk

# GTK accepts enum members and their full or abbreviated string names.
type OrientationValue = (
    Gtk.Orientation
    | Literal["GTK_ORIENTATION_HORIZONTAL", "GTK_ORIENTATION_VERTICAL", "horizontal", "vertical"]
)
