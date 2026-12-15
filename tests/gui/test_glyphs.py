"""Tests for application icon rendering and button builders."""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gtk  # noqa: E402

from dunamodmanager.gui import symbolic_icons as icons  # noqa: E402


def test_jump_button_resolves_bundled_icon_and_dispatches_click() -> None:
    display = Gdk.Display.get_default()
    assert display is not None
    theme = Gtk.IconTheme.get_for_display(display)
    search_path = theme.get_search_path()
    try:
        icons.register_symbolic_icons()
        button = icons.create_symbolic_button(icons.JUMP_TO_MOD, tooltip_text="Jump to mod")
        child = button.get_child()
        assert isinstance(child, Gtk.Image)
        icon_name = child.get_icon_name()
        assert icon_name is not None
        paintable = theme.lookup_icon(
            icon_name, None, 16, 1, Gtk.TextDirection.LTR, Gtk.IconLookupFlags.FORCE_SYMBOLIC
        )
        source = paintable.get_file()
        assert source is not None
        assert source.get_basename() == f"{icons.JUMP_TO_MOD}.svg"

        activations = []
        button.connect("clicked", activations.append)
        button.emit("clicked")
        assert activations == [button]
    finally:
        theme.set_search_path(search_path)


def test_registered_icons_resolve_the_bundled_svgs() -> None:
    display = Gdk.Display.get_default()
    assert display is not None
    theme = Gtk.IconTheme.get_for_display(display)
    search_path = theme.get_search_path()
    try:
        icons.register_symbolic_icons()
        roles = {
            name
            for role, name in vars(icons).items()
            if role.isupper() and isinstance(name, str) and name.endswith("-symbolic")
        }
        assert icons.JUMP_TO_MOD in roles
        for name in sorted(roles):
            paintable = theme.lookup_icon(
                name, None, 16, 1, Gtk.TextDirection.LTR, Gtk.IconLookupFlags.FORCE_SYMBOLIC
            )
            source = paintable.get_file()
            assert source is not None, name
            assert source.get_basename() == f"{name}.svg"
    finally:
        theme.set_search_path(search_path)


def test_icon_accessibility_labels_under_gtk_a11y_test() -> None:
    """Verify decorative icon role and accessible button labels under GTK_A11Y=test."""
    import os
    import subprocess
    import sys

    if os.environ.get("GTK_A11Y") == "test":
        gi.require_version("Adw", "1")
        from gi.repository import Adw

        Adw.init()
        icon = icons.create_symbolic_icon(icons.JUMP_TO_MOD)
        assert Gtk.test_accessible_has_role(icon, Gtk.AccessibleRole.PRESENTATION)

        btn_from_tip = icons.create_symbolic_button(icons.JUMP_TO_MOD, tooltip_text="Jump to mod")
        assert Gtk.test_accessible_has_role(
            btn_from_tip.get_child(), Gtk.AccessibleRole.PRESENTATION
        )
        assert Gtk.test_accessible_has_property(btn_from_tip, Gtk.AccessibleProperty.LABEL)

        btn_explicit = icons.create_symbolic_button(icons.JUMP_TO_MOD, accessible_label="Next step")
        assert Gtk.test_accessible_has_property(btn_explicit, Gtk.AccessibleProperty.LABEL)
        assert btn_explicit.get_tooltip_text() is None

        btn_unlabeled = icons.create_symbolic_button(icons.JUMP_TO_MOD)
        assert not Gtk.test_accessible_has_property(btn_unlabeled, Gtk.AccessibleProperty.LABEL)
        return

    script = """
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk
from dunamodmanager.gui import symbolic_icons as icons

Adw.init()
icon = icons.create_symbolic_icon(icons.JUMP_TO_MOD)
assert Gtk.test_accessible_has_role(icon, Gtk.AccessibleRole.PRESENTATION)

btn_from_tip = icons.create_symbolic_button(icons.JUMP_TO_MOD, tooltip_text="Jump to mod")
assert Gtk.test_accessible_has_role(btn_from_tip.get_child(), Gtk.AccessibleRole.PRESENTATION)
assert Gtk.test_accessible_has_property(btn_from_tip, Gtk.AccessibleProperty.LABEL)

btn_explicit = icons.create_symbolic_button(icons.JUMP_TO_MOD, accessible_label="Next step")
assert Gtk.test_accessible_has_property(btn_explicit, Gtk.AccessibleProperty.LABEL)
assert btn_explicit.get_tooltip_text() is None

btn_unlabeled = icons.create_symbolic_button(icons.JUMP_TO_MOD)
assert not Gtk.test_accessible_has_property(btn_unlabeled, Gtk.AccessibleProperty.LABEL)
"""
    env = os.environ.copy()
    env["GTK_A11Y"] = "test"
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
