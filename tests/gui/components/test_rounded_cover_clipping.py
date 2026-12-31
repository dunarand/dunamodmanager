"""Behavioral tests for rounded cover photo clipping in mod details preview pane."""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gsk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Adw, Gdk, GdkPixbuf, GLib, Gsk, Gtk  # noqa: E402

from dunamodmanager.gui.components.rounded_image import (  # noqa: E402
    RoundedAspectFrame,
    RoundedPicture,
)
from dunamodmanager.gui.mod_details import ModDetailsPane  # noqa: E402


def _create_synthetic_texture(width: int = 345, height: int = 194) -> Gdk.Texture:
    """Create a synthetic solid test texture with the given dimensions."""
    pixbuf = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, width, height)
    assert pixbuf is not None
    pixbuf.fill(0xFF0000FF)
    success, bytes_data = pixbuf.save_to_bufferv("png", [], [])
    assert success is True
    glib_bytes = GLib.Bytes.new(bytes_data)
    return Gdk.Texture.new_from_bytes(glib_bytes)


def _find_nodes_of_type(
    node: Gsk.RenderNode | None, target_type: Gsk.RenderNodeType
) -> list[Gsk.RenderNode]:
    """Recursively collect render nodes of a specific GSK node type."""
    if node is None:
        return []
    matches: list[Gsk.RenderNode] = []
    if node.get_node_type() == target_type:
        matches.append(node)
    if node.get_node_type() == Gsk.RenderNodeType.CONTAINER_NODE:
        for i in range(node.get_n_children()):
            matches.extend(_find_nodes_of_type(node.get_child(i), target_type))
    elif hasattr(node, "get_child") and node.get_child():
        matches.extend(_find_nodes_of_type(node.get_child(), target_type))
    return matches


def test_rounded_picture_snapshot_produces_rounded_clip_node():
    """Verify that RoundedPicture snapshots paintables inside a GSK_ROUNDED_CLIP_NODE."""
    Adw.init()

    tex = _create_synthetic_texture(200, 100)
    pic = RoundedPicture(paintable=tex)
    pic.allocate(200, 100, -1, None)

    snapshot = Gtk.Snapshot()
    pic.do_snapshot(snapshot)
    root_node = snapshot.to_node()
    assert root_node is not None

    rounded_clips = _find_nodes_of_type(root_node, Gsk.RenderNodeType.ROUNDED_CLIP_NODE)
    textures = _find_nodes_of_type(root_node, Gsk.RenderNodeType.TEXTURE_NODE)

    assert len(rounded_clips) >= 1, "Snapshot must contain a GSK_ROUNDED_CLIP_NODE"
    assert len(textures) >= 1, "Snapshot must contain the painted GSK_TEXTURE_NODE"

    # When radius is zero, no rounded clip node should be pushed
    pic_unclipped = RoundedPicture(radius=0.0)
    pic_unclipped.set_paintable(tex)
    pic_unclipped.allocate(200, 100, -1, None)

    snapshot_unclipped = Gtk.Snapshot()
    pic_unclipped.do_snapshot(snapshot_unclipped)
    unclipped_node = snapshot_unclipped.to_node()
    assert unclipped_node is not None
    assert len(_find_nodes_of_type(unclipped_node, Gsk.RenderNodeType.ROUNDED_CLIP_NODE)) == 0


def test_mod_details_pane_corner_clipping_consistency():
    """Verify that ModDetailsPane uses rounded clipping for full-bleed cover preview images."""
    Adw.init()
    pane = ModDetailsPane(is_popup=True)

    # Enclosing frame and picture widget types
    assert isinstance(pane.cover_frame, RoundedAspectFrame)
    assert isinstance(pane.cover_picture, RoundedPicture)

    # Placeholder state visible by default
    assert pane.cover_stack.get_visible_child_name() == "placeholder"
    assert pane.cover_frame.get_visible()


def test_mod_details_cover_keeps_banner_size_when_switching_pages():
    """A cover arriving or being cleared must not shift the content below the banner."""
    Adw.init()
    pane = ModDetailsPane(is_popup=True)
    try:
        frame = pane.cover_frame
        texture = _create_synthetic_texture(692, 388)
        for width in (346, 480):
            cover_sizes = []
            for page, paintable in (
                ("placeholder", None),
                ("picture", texture),
                ("placeholder", None),
            ):
                pane.cover_picture.set_paintable(paintable)
                pane.cover_stack.set_visible_child_name(page)
                pane.allocate(width, 900, -1, None)
                cover_sizes.append((frame.get_width(), frame.get_height()))

            assert cover_sizes[0] == cover_sizes[1] == cover_sizes[2]
            cover_width, cover_height = cover_sizes[0]
            assert cover_height > 0
            assert abs(cover_height - cover_width * 9 / 16) <= 1
    finally:
        pane.cleanup()
