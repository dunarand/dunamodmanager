"""Adversarial Pango markup injection and crash fuzzing suite.

Fuzzes safe_markup_escape, safe_markup, and GTK4/Pango rendering with hostile inputs:
- Malformed XML and unclosed tags (<b unclosed, <span invalid...)
- Mismatched tag nesting (<b><i>test</b></i>)
- Raw ampersands and malformed XML entities
- Script tags and HTML attribute injections (<script>, <img onerror...>)
- Control characters, ANSI escapes, and null bytes
- Large hostile buffers

Asserts that GMarkupError is never triggered and UI widgets render safely without crashing.
"""

from __future__ import annotations

from dunamodmanager.core.i18n.markup import sanitize_display_text
from dunamodmanager.gui.utils.markup import safe_markup, safe_markup_escape

ADVERSARIAL_MARKUP_PAYLOADS: list[str] = [
    "<script>alert('xss')</script>",
    "<img src='x' onerror='alert(1)'>",
    "<b unclosed bold tag",
    "<span foreground='red' invalid_attr='danger'>text</span>",
    "<customtag>unknown element</customtag>",
    "<b><i>mismatched hierarchy</b></i>",
    "Lone & ampersand and &invalid_entity; test",
    "<!ENTITY % xxe SYSTEM 'file:///etc/passwd'>%xxe;",
    "ANSI \x1b[31;1mEscape\x1b[0m and \x00 null byte",
    "&lt;&gt;&amp;&quot;&apos;&#999999999;",
    "<<<>>>&&&'''\"\"\"",
    "<tt>nested <tt>duplicate</tt> tags</tt>",
    "A & B < C > D ' E \" F",
    "<a href='javascript:void(0)'>link</a>",
    "<style>body { display: none; }</style>",
    "<div style='color:red;'>div content</div>",
    "<" * 50 + "broken brackets" + ">" * 50,
    "&" * 100,
]


def test_safe_markup_escape_prevents_pango_crashes() -> None:
    """Verify that safe_markup_escape renders hostile payloads immune to GMarkupError."""
    from gi.repository import Gtk, Pango

    label = Gtk.Label()

    for payload in ADVERSARIAL_MARKUP_PAYLOADS:
        escaped = safe_markup_escape(payload)

        # 1. Low-level Pango parser validation
        # Pango.parse_markup raises GLib.GError if XML is malformed
        success, attr_list, plain_text, accel_char = Pango.parse_markup(escaped, -1, "\x00")
        expected_plain = sanitize_display_text(payload)
        assert success is True
        assert plain_text == expected_plain

        # 2. GTK4 widget set_markup validation
        label.set_markup(escaped)
        rendered_text = label.get_text()
        assert rendered_text == expected_plain


def test_safe_markup_template_interpolation_fuzzing() -> None:
    """Verify safe_markup safely interpolates hostile variables into markup templates."""
    from gi.repository import Gtk, Pango

    label = Gtk.Label()

    for idx, payload in enumerate(ADVERSARIAL_MARKUP_PAYLOADS):
        # Template with bold, italic, and converted code tags
        template = "<b>Item #{id}:</b> <code>{val}</code> (<i>{extra}</i>)"
        result = safe_markup(
            template,
            id=idx,
            val=payload,
            extra=f"Extra {payload}",
        )

        # Must parse cleanly in Pango
        success, _, _, _ = Pango.parse_markup(result, -1, "\x00")
        assert success is True

        label.set_markup(result)
        assert label.get_text() != ""


def test_safe_markup_escape_edge_cases() -> None:
    """Verify safe_markup_escape handles None, numbers, booleans, and large strings."""
    from gi.repository import Pango

    assert safe_markup_escape(None) == ""
    assert safe_markup_escape(12345) == "12345"
    assert safe_markup_escape(True) == "True"

    # Large hostile buffer (50,000 characters)
    large_hostile = ("<evil>&bad;'" + '"' + ">") * 10000
    escaped_large = safe_markup_escape(large_hostile)
    assert "<" not in escaped_large
    assert ">" not in escaped_large

    success, _, _, _ = Pango.parse_markup(escaped_large, -1, "\x00")
    assert success is True


def test_safe_markup_converts_html_code_tags_safely() -> None:
    """Ensure safe_markup converts <code> to <tt> without allowing arbitrary HTML tags."""
    from gi.repository import Pango

    markup = safe_markup("<code>{code_content}</code>", code_content="const x = 1 < 2;")
    assert "<tt>" in markup
    assert "</tt>" in markup
    assert "<code>" not in markup
    assert "&lt;" in markup

    success, _, _, _ = Pango.parse_markup(markup, -1, "\x00")
    assert success is True
