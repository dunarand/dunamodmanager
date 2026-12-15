"""Conversions from decoded images to GTK textures."""

import logging

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf

logger = logging.getLogger(__name__)


def pixbuf_to_texture(pixbuf: GdkPixbuf.Pixbuf) -> Gdk.Texture | None:
    """Convert a GdkPixbuf to a Gdk.MemoryTexture preserving alpha transparency."""
    try:
        gbytes = pixbuf.read_pixel_bytes()
        fmt = Gdk.MemoryFormat.R8G8B8A8 if pixbuf.get_has_alpha() else Gdk.MemoryFormat.R8G8B8
        return Gdk.MemoryTexture.new(
            pixbuf.get_width(),
            pixbuf.get_height(),
            fmt,
            gbytes,
            pixbuf.get_rowstride(),
        )
    except Exception as e:
        logger.debug("Failed converting Pixbuf to Gdk.Texture: %s", e)
        return None
