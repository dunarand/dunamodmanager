"""Behavior of artwork during fast, slow, and superseded requests."""

from dunamodmanager.gui.components.artwork import Artwork
from tests.async_helpers import wait_until


def test_artwork_shows_feedback_only_for_pending_loads_and_preserves_refreshes():
    from gi.repository import Gdk, GLib, Gtk

    texture = Gdk.MemoryTexture.new(
        1, 1, Gdk.MemoryFormat.R8G8B8A8, GLib.Bytes.new(bytes([10, 20, 30, 255])), 4
    )
    fallback = Gtk.Image()
    artwork = Artwork(Gtk.Picture(), fallback)
    window = Gtk.Window(child=artwork.stack)
    try:
        Gtk.Widget.set_visible(window, True)
        wait_until(artwork.stack.get_mapped)
        shown = []
        artwork.stack.connect(
            "notify::visible-child", lambda stack, _prop: shown.append(stack.get_visible_child())
        )

        fast = artwork.begin("first")
        assert artwork.stack.get_visible_child() is artwork.picture
        assert artwork.picture.get_paintable() is None
        assert artwork.complete(fast, texture)
        assert artwork.picture.get_paintable() is texture

        refresh = artwork.begin("first")
        assert artwork.picture.get_paintable() is texture
        assert shown == [artwork.picture]

        slow = artwork.begin("second")
        assert artwork.stack.get_visible_child() is artwork.picture
        assert artwork.picture.get_paintable() is None
        assert not artwork.complete(refresh, texture)
        wait_until(lambda: artwork.stack.get_visible_child() is artwork.spinner)
        assert artwork.spinner.get_spinning()
        assert artwork.complete(slow, None)
        assert artwork.stack.get_visible_child() is fallback
        assert not artwork.spinner.get_spinning()

        canceled = artwork.begin("third")
        artwork.reset()
        assert not artwork.complete(canceled, texture)
        assert artwork.stack.get_visible_child() is fallback
        assert artwork.picture.get_paintable() is None
    finally:
        artwork.reset()
        window.destroy()
