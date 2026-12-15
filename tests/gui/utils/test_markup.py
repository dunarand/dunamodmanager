"""Unit tests for Pango markup safety utilities and plain Libadwaita row helpers."""

from dunamodmanager.gui.utils.markup import (
    make_plain_action_row,
    make_plain_preferences_group,
    make_plain_toast,
    safe_markup,
    safe_markup_escape,
    sanitize_display_text,
)
from dunamodmanager.gui.utils.text_overflow import configure_action_row_overflow  # noqa: E402


def test_safe_markup_code_tag_conversion() -> None:
    """Verify safe_markup converts <code> and </code> to <tt> and </tt> safely."""
    from gi.repository import Gtk

    markup_str = safe_markup("<code>{val}</code>", val="foo")
    assert markup_str == "<tt>foo</tt>"

    label = Gtk.Label()
    label.set_markup(markup_str)

    # In GTK4 / Pango, valid markup renders the inner text without clearing/blanking.
    rendered_text = label.get_text()
    assert len(rendered_text) > 0
    assert rendered_text == "foo"


def test_safe_markup_multiple_tags_and_escaping() -> None:
    """Verify safe_markup handles multiple code tags and escapes dynamic values."""
    from gi.repository import Gtk

    markup_str = safe_markup(
        "Source: <code>{src}</code> -> Dest: <code>{dest}</code>",
        src="/path/to/A & B",
        dest="/path/to/<C>",
    )
    assert markup_str == "Source: <tt>/path/to/A &amp; B</tt> -> Dest: <tt>/path/to/&lt;C&gt;</tt>"

    label = Gtk.Label()
    label.set_markup(markup_str)

    rendered_text = label.get_text()
    assert len(rendered_text) > 0
    assert rendered_text == "Source: /path/to/A & B -> Dest: /path/to/<C>"


def test_safe_markup_escape_entities() -> None:
    """Verify safe_markup_escape handles None and Pango XML special characters."""
    assert safe_markup_escape(None) == ""
    assert safe_markup_escape("normal") == "normal"
    assert safe_markup_escape("a & b < c > d ' e \" f") == (
        "a &amp; b &lt; c &gt; d &apos; e &quot; f"
    )


def test_make_plain_action_row() -> None:
    """Verify make_plain_action_row disables markup without GMarkupError."""
    from gi.repository import Gtk

    row = make_plain_action_row(
        title="Mod: Dungeons & Dragons <v2.0>",
        subtitle="/home/user/Games & Mods/<weird>/dir",
        icon_name="folder-symbolic",
    )
    assert row.get_use_markup() is False
    assert row.get_title() == "Mod: Dungeons & Dragons <v2.0>"
    assert row.get_subtitle() == "/home/user/Games & Mods/<weird>/dir"

    def _find_images(widget: Gtk.Widget) -> list[Gtk.Image]:
        found: list[Gtk.Image] = []
        child = widget.get_first_child()
        while child is not None:
            if isinstance(child, Gtk.Image):
                found.append(child)
            found.extend(_find_images(child))
            child = child.get_next_sibling()
        return found

    assert any(img.get_icon_name() == "folder-symbolic" for img in _find_images(row))


def test_configure_action_row_overflow_with_plain_markup() -> None:
    """Verify configure_action_row_overflow respects use_markup=False."""
    from gi.repository import Adw

    row = Adw.ActionRow()
    configure_action_row_overflow(
        row,
        title="Hostile & Title <X>",
        subtitle="Hostile & Subtitle <Y>",
        use_markup=False,
    )
    assert row.get_use_markup() is False
    assert row.get_title() == "Hostile & Title <X>"
    assert row.get_subtitle() == "Hostile & Subtitle <Y>"


def test_sanitize_display_text() -> None:
    """Verify sanitize_display_text sanitizes None, null bytes, and non-string types."""
    assert sanitize_display_text(None) == ""
    assert sanitize_display_text("Clean String") == "Clean String"
    assert sanitize_display_text("Prefix\x00Suffix") == "Prefix\ufffdSuffix"
    assert sanitize_display_text("Multi\x00Nul\x00Bytes\x00") == "Multi\ufffdNul\ufffdBytes\ufffd"
    assert sanitize_display_text(12345) == "12345"


def test_safe_markup_escape_null_bytes() -> None:
    """Verify safe_markup_escape sanitizes null bytes preventing C-string truncation."""
    escaped = safe_markup_escape("Title\x00With<Script>Alert</Script>")
    assert "\x00" not in escaped
    assert "\ufffd" in escaped
    assert "&lt;Script&gt;" in escaped
    assert "Title\ufffdWith&lt;Script&gt;Alert&lt;/Script&gt;" == escaped


def test_make_plain_preferences_group() -> None:
    """Verify make_plain_preferences_group escapes markup-unsafe characters cleanly."""
    from gi.repository import Pango

    from tests.async_helpers import widget_markup_label

    group = make_plain_preferences_group(
        title="Source & Executable <v1>",
        description="Configure A & B <paths> safely",
    )
    ok_title, _, parsed_title, _ = Pango.parse_markup(widget_markup_label(group, "title"), -1, "\0")
    ok_desc, _, parsed_desc, _ = Pango.parse_markup(
        widget_markup_label(group, "description"), -1, "\0"
    )
    assert ok_title is True
    assert parsed_title == "Source & Executable <v1>"
    assert ok_desc is True
    assert parsed_desc == "Configure A & B <paths> safely"


def test_make_plain_toast() -> None:
    """Verify make_plain_toast creates Adw.Toast with markup parsing disabled."""
    toast = make_plain_toast("Hostile & Toast <b unclosed\x00>", timeout=5)
    assert toast.get_use_markup() is False
    assert toast.get_timeout() == 5
    title = toast.get_title()
    assert "\x00" not in title
    assert "\ufffd" in title
    assert "Hostile & Toast <b unclosed\ufffd>" == title
