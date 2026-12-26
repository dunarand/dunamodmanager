"""Unit tests for RichTextParser and RichTextView component."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from dunamodmanager.gui.components.rich_text_viewer import (
    RichTextParser,
    RichTextView,
)
from tests.async_helpers import reclaim_weakrefs


def _descendants(widget):
    child = widget.get_first_child()
    while child is not None:
        yield child
        yield from _descendants(child)
        child = child.get_next_sibling()


@pytest.mark.parametrize(
    "markup", ["[Docs]({url})", "[url={url}]Docs[/url]", '<a href="{url}">Docs</a>']
)
@pytest.mark.parametrize(
    "url", ["file:///tmp/handler.desktop", "steam://run/123", "https://example.com/docs"]
)
def test_remote_links_use_web_only_desktop_fallback(markup: str, url: str):
    spans = RichTextParser().parse_inline(markup.format(url=url))
    link = next(span for span in spans if span.url)
    view = SimpleNamespace(_get_url_at_coords=lambda _x, _y: link.url, on_link_clicked=None)
    with patch("dunamodmanager.gui.utils.desktop.subprocess.Popen") as launch:
        RichTextView._on_click_released(view, None, 1, 0, 0)
    if url.startswith("https://"):
        launch.assert_called_once_with(["xdg-open", url])
    else:
        launch.assert_not_called()


def test_custom_link_handler_consumes_in_app_action():
    url = "#section"
    handler = Mock(return_value=True)
    view = SimpleNamespace(_get_url_at_coords=lambda _x, _y: url, on_link_clicked=handler)
    with patch("dunamodmanager.gui.utils.desktop.subprocess.Popen") as launch:
        RichTextView._on_click_released(view, None, 1, 0, 0)
    handler.assert_called_once_with(url)
    launch.assert_not_called()


@pytest.mark.parametrize(
    "handler", [Mock(return_value=False), Mock(side_effect=ValueError("invalid action"))]
)
def test_unhandled_protocol_action_never_reaches_desktop(handler):
    view = SimpleNamespace(
        _get_url_at_coords=lambda _x, _y: "nxm://test_game/mods/1/files/2", on_link_clicked=handler
    )
    with patch("dunamodmanager.gui.utils.desktop.subprocess.Popen") as launch:
        RichTextView._on_click_released(view, None, 1, 0, 0)
    launch.assert_not_called()


@pytest.mark.parametrize("kind", ["table", "image"])
@pytest.mark.parametrize("url", ["file:///tmp/handler.desktop", "https://example.com/docs"])
@pytest.mark.parametrize("callback", ["absent", "unhandled", "failed", "handled"])
def test_embedded_links_use_web_only_fallback(tmp_path: Path, kind: str, url: str, callback: str):
    from gi.repository import Gtk

    from dunamodmanager.gui.components.rich_text_viewer import ImageBlockWidget, TableBlockWidget

    handler = None
    if callback != "absent":
        handler = Mock(return_value=callback == "handled")
        if callback == "failed":
            handler.side_effect = ValueError("invalid action")

    if kind == "table":
        spans = RichTextParser().parse(f"| Link |\n| --- |\n| [Docs]({url}) |\n")
        table = next(span.table_data for span in spans if span.table_data is not None)
        widget = TableBlockWidget(table, on_link_clicked=handler)

        def labels(parent):
            child = parent.get_first_child()
            while child is not None:
                if isinstance(child, Gtk.Label) and child.get_text() == "Docs":
                    yield child
                yield from labels(child)
                child = child.get_next_sibling()

        targets = list(labels(widget))
        assert len(targets) == 1

        def activate():
            assert targets[0].emit("activate-link", url)

    else:
        widget = ImageBlockWidget(tmp_path / "missing.png", url=url, on_link_clicked=handler)
        controllers = widget.observe_controllers()
        gestures = [
            controllers.get_item(i)
            for i in range(controllers.get_n_items())
            if isinstance(controllers.get_item(i), Gtk.GestureClick)
        ]
        assert len(gestures) == 1

        def activate():
            gestures[0].emit("released", 1, 0.0, 0.0)

    with patch("dunamodmanager.gui.utils.desktop.subprocess.Popen") as launch:
        activate()
    if handler is not None:
        handler.assert_called_once_with(url)
    if url.startswith("https://") and callback != "handled":
        launch.assert_called_once_with(["xdg-open", url])
    else:
        launch.assert_not_called()


def test_rich_text_parser_normalization():
    """Verify HTML br, hr, paragraph, and list tag normalization."""
    parser = RichTextParser()

    raw = (
        "Line 1<br/>Line 2<br>Line 3<hr/>"
        "Paragraph 1<p>Paragraph 2</p>[list][*]Item 1[*]Item 2[/list]"
    )
    norm = parser.normalize(raw)

    assert "Line 1\nLine 2\nLine 3" in norm
    assert "---" in norm
    assert "Paragraph 1\n\nParagraph 2" in norm
    assert "- Item 1" in norm
    assert "- Item 2" in norm


def test_rich_text_parser_inline_formatting():
    """Verify parsing of inline bold, italic, underline, strike, code, and links."""
    parser = RichTextParser()

    text = (
        "Here is **md bold**, [b]bb bold[/b], <b>html bold</b>. "
        "Also *md italic*, [i]bb italic[/i], <i>html italic</i>. "
        "And [u]underlined[/u], ~~strike~~, `inline code`. "
        "Check [Nexus Link](https://nexusmods.com) and [url=https://example.com]Example[/url]."
    )

    spans = parser.parse_inline(text)
    assert len(spans) > 0

    bold_spans = [s for s in spans if "bold" in s.tags]
    assert len(bold_spans) == 3
    assert any("md bold" in s.text for s in bold_spans)
    assert any("bb bold" in s.text for s in bold_spans)
    assert any("html bold" in s.text for s in bold_spans)

    italic_spans = [s for s in spans if "italic" in s.tags]
    assert len(italic_spans) == 3

    under_spans = [s for s in spans if "underline" in s.tags]
    assert len(under_spans) == 1
    assert "underlined" in under_spans[0].text

    strike_spans = [s for s in spans if "strike" in s.tags]
    assert len(strike_spans) == 1
    assert "strike" in strike_spans[0].text

    code_spans = [s for s in spans if "code_inline" in s.tags]
    assert len(code_spans) == 1
    assert "inline code" in code_spans[0].text

    link_spans = [s for s in spans if "link" in s.tags]
    assert len(link_spans) == 2
    assert any(s.url == "https://nexusmods.com" and "Nexus Link" in s.text for s in link_spans)
    assert any(s.url == "https://example.com" and "Example" in s.text for s in link_spans)


def test_rich_text_parser_blockquotes_and_quotes():
    """Verify BBCode [quote] with and without author, and Markdown > quote blocks."""
    parser = RichTextParser()

    raw = """
[quote=ModAuthor]
This is an author quote.
Second line of quote.
[/quote]

> Markdown quote line 1
> Markdown quote line 2
"""
    spans = parser.parse(raw)
    assert len(spans) > 0

    # Verify author header
    author_headers = [s for s in spans if "ModAuthor wrote:" in s.text]
    assert len(author_headers) == 1

    # Verify quote markers and content
    quote_spans = [s for s in spans if "quote" in s.tags]
    assert len(quote_spans) > 0
    assert any("This is an author quote." in s.text for s in quote_spans)
    assert any("Markdown quote line 1" in s.text for s in quote_spans)


def test_rich_text_parser_code_blocks():
    """Verify multi-line fenced code blocks and [code] BBCode blocks."""
    parser = RichTextParser()

    raw = """
```python
def hello():
    return "world"
```

[code]
x = 42
[/code]
"""
    spans = parser.parse(raw)
    code_blocks = [s for s in spans if "code_block" in s.tags]
    assert len(code_blocks) == 2
    assert 'return "world"' in code_blocks[0].text
    assert "x = 42" in code_blocks[1].text


def test_rich_text_parser_headings():
    """Verify Markdown headers (#) and BBCode [heading]/[h1]-[h3]."""
    parser = RichTextParser()

    raw = """
# Heading One
## Heading Two
[h1]BBCode Heading[/h1]
"""
    spans = parser.parse(raw)
    h1_spans = [s for s in spans if "h1" in s.tags]
    h2_spans = [s for s in spans if "h2" in s.tags]

    assert len(h1_spans) >= 2
    assert any("Heading One" in s.text for s in h1_spans)
    assert any("BBCode Heading" in s.text for s in h1_spans)

    assert len(h2_spans) >= 1
    assert any("Heading Two" in s.text for s in h2_spans)


def test_rich_text_view_widget_rendering():
    """Verify that RichTextView renders text, formatting, and link tags."""
    viewer = RichTextView()
    assert "rich-text-view" in viewer.get_css_classes()
    assert "view" not in viewer.get_css_classes()
    raw_doc = (
        "# Document Title\n\n"
        "Here is a paragraph with **bold** text and [a link](https://example.org).\n\n"
        "[quote=Tester]\nA notable quote.\n[/quote]\n"
    )

    viewer.set_rich_text(raw_doc)

    buf = viewer.get_buffer()
    text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
    assert "Document Title" in text
    assert "bold" in text
    assert "a link" in text
    assert "Tester wrote:" in text
    assert "A notable quote." in text

    # Verify link tag was created in tag table with _url attribute
    tag_table = buf.get_tag_table()
    found_link = False
    for i in range(1, 10):
        t = tag_table.lookup(f"_link_tag_{i}")
        if t and getattr(t, "_url", None) == "https://example.org":
            found_link = True
            break
    assert found_link is True


def test_rich_text_view_load_markdown_file_async(tmp_path: Path, monkeypatch):
    """Verify loading local markdown documentation files asynchronously."""
    from dunamodmanager.gui.components import rich_text_viewer

    def _run_sync(task, on_success=None, on_error=None):
        try:
            res = task()
        except Exception as exc:
            if on_error:
                on_error(exc)
        else:
            if on_success:
                on_success(res)

    monkeypatch.setattr(rich_text_viewer, "run_in_background", _run_sync)

    viewer = RichTextView()
    assert not hasattr(viewer, "load_markdown_file")

    # Non-existent file
    viewer.load_markdown_file_async(tmp_path / "nonexistent.md")
    buf = viewer.get_buffer()
    assert "Document not found" in buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)

    # Real markdown file
    doc_path = tmp_path / "wiki_guide.md"
    doc_path.write_text(
        "# In-App Wiki Guide\n\n"
        "Welcome to the\nguide!\n\n"
        "- **Game\n"
        "  integrity**: Unstaging restores the game folder without touching\n"
        "  original game assets.\n"
        "  - Nested item\n"
        "    continues here.",
        encoding="utf-8",
    )

    viewer.load_markdown_file_async(doc_path)
    buf = viewer.get_buffer()
    text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
    assert "In-App Wiki Guide" in text
    assert "Welcome to the guide!" in text
    assert (
        "• Game integrity: Unstaging restores the game folder without touching "
        "original game assets." in text
    )
    assert "\n• Nested item continues here." in text
    bold = buf.get_tag_table().lookup("bold")
    integrity = buf.get_iter_at_offset(text.index("integrity"))
    assert integrity.has_tag(bold)
    viewer.cleanup()


def test_markdown_reflow_preserves_explicit_breaks_and_blocks():
    parser = RichTextParser()
    doc = (
        "First line  \nSecond line\\\nThird line<br>\nFourth line\n"
        "\n"
        "1. Ordered item\n   continues here\n"
        "2. [x] Completed task\n   with a continuation\n"
        "   ```text\n   code line one\n   code line two\n   ```\n"
        "> Quoted prose\n> continues here.\n"
    )
    spans = parser.parse(doc, markdown=True)
    text = "".join(span.text for span in spans)
    assert text.startswith("First line\nSecond line\nThird line\nFourth line\n\n")
    assert "1. Ordered item continues here\n☑ Completed task with a continuation\n" in text
    assert [span.text for span in spans if "code_block" in span.tags] == [
        "code line one\ncode line two"
    ]
    assert "▎ Quoted prose continues here." in text
    assert "".join(span.text for span in parser.parse("First line\nSecond line")) == (
        "First line\nSecond line\n"
    )


def test_markdown_hides_comment_blocks_and_preserves_comment_examples():
    parser = RichTextParser()
    doc = (
        "Intro paragraph.\n"
        "<!-- Screenshot brief. -->\n"
        "<!--\n"
        "# Private heading\n"
        "[Private link](Private.md)\n"
        "-->\n"
        "Visible instructions.\n"
        "```html\n<!-- Literal comment example. -->\n```\n"
    )

    spans = parser.parse(doc, markdown=True)

    assert "".join(span.text for span in spans if "code_block" not in span.tags) == (
        "Intro paragraph.\nVisible instructions.\n"
    )
    assert [span.text for span in spans if "code_block" in span.tags] == [
        "<!-- Literal comment example. -->"
    ]


def test_rich_text_parser_html_entities_and_alignments():
    """Verify HTML entity unescaping, BBCode alignment, and spoilers."""
    parser = RichTextParser()

    # HTML entity unescape and non-breaking space
    raw = (
        "Performance &amp; Configuration: &quot;High&quot; "
        "&#39;Settings&#39;&nbsp;Active\n\n\n\nExtra line"
    )
    norm = parser.normalize(raw)
    assert "Performance & Configuration: \"High\" 'Settings' Active" in norm
    assert "\n\n\n" not in norm  # Consecutive newlines collapsed to \n\n

    # Alignment tags
    align_text = "[center]Centered Title[/center] and [right]Right Note[/right]"
    spans = parser.parse(align_text)
    tags_by_text = {s.text: s.tags for s in spans}
    assert "center" in tags_by_text.get("Centered Title", set())
    assert "right" in tags_by_text.get("Right Note", set())

    # Spoiler tags
    spoiler_text = "[spoiler=Secret Plot]The butler did it![/spoiler]"
    spans = parser.parse(spoiler_text)
    spoiler_spans = [s for s in spans if "spoiler_block" in s.tags]
    assert len(spoiler_spans) == 1
    assert spoiler_spans[0].title == "Secret Plot"
    assert "The butler did it!" in spoiler_spans[0].text


def test_rich_text_code_block_tag_styling():
    """Verify that code blocks are configured with wrap_mode NONE and dark background."""
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk  # type: ignore

    viewer = RichTextView()
    buf = viewer.get_buffer()
    table = buf.get_tag_table()
    code_tag = table.lookup("code_block")
    assert code_tag is not None
    assert code_tag.get_property("wrap-mode") == Gtk.WrapMode.NONE
    assert code_tag.get_property("background-set") is True


def test_extract_description_summary():
    """Verify that extract_description_summary extracts meaningful summaries."""
    from dunamodmanager.gui.components.rich_text_viewer import extract_description_summary

    # Multi-line heading followed by description
    raw = (
        "[heading]Street Location System API[/heading]\n\n"
        "This API allows mod developers to look up street names and neighborhood districts "
        "across Night City with high precision.\n\n"
        "Requires Test Script Extender and NativeDB."
    )
    # Without max_chars: full first pure paragraph (headings stripped)
    summary_full = extract_description_summary(raw)
    assert "Street Location System API" not in summary_full
    assert "This API allows mod developers" in summary_full
    assert "Requires Test Script Extender" not in summary_full

    # Long text truncation at word boundary
    long_raw = "Word " * 100
    summary_long = extract_description_summary(long_raw, max_chars=100)
    assert len(summary_long) <= 101
    assert summary_long.endswith("…")

    # Image tags and empty tags stripped
    raw_with_images = (
        "[center][img]https://example.com/banner.png[/img][/center]\n\n"
        "[center][/center]\n\n"
        "First meaningful paragraph describing the features."
    )
    summary_img = extract_description_summary(raw_with_images)
    assert summary_img == "First meaningful paragraph describing the features."

    # Skipping short heading/label like "- Introduction -"
    raw_with_intro_header = (
        "[color=#e06666][size=6][b]- Introduction -[/b][/size][/color]\n\n"
        "Night City is full of people with eyes, ears, and opinions and vanilla doesn't care.\n\n"
        "Second paragraph details."
    )
    summary_intro = extract_description_summary(raw_with_intro_header)
    assert "- Introduction -" not in summary_intro
    assert summary_intro.startswith("Night City is full of people")

    # GitHub repository "About" description (short tagline without terminal punctuation)
    github_about_raw = (
        "Unity / XNA game patcher and plugin framework\n\n"
        "[![View Image](https://example.com/img.png)](https://example.com)\n\n"
        "# Test Framework\n\n"
        "[![Github All Releases](https://img.shields.io/badge/all-releases)](https://github.com/releases)\n\n"
        "Test Framework is a plugin framework."
    )
    summary_about = extract_description_summary(github_about_raw)
    assert summary_about == "Unity / XNA game patcher and plugin framework"

    # Fallback to README text when no "About" description is present (skipping badges)
    github_no_about_raw = (
        "[![View Image](https://example.com/img.png)](https://example.com)\n\n"
        "# Test Framework\n\n"
        "[![Github All Releases](https://img.shields.io/badge/all-releases)](https://github.com/releases)\n"
        "[![GitHub release](https://img.shields.io/badge/release-v5.4)](https://github.com/releases)\n\n"
        "Bepis Injector Extensible\n\n"
        "Test Framework is a plugin / modding framework for Unity Mono, IL2CPP "
        "and .NET framework games."
    )
    summary_fallback = extract_description_summary(github_no_about_raw)
    expected_fallback = (
        "Test Framework is a plugin / modding framework for Unity Mono, IL2CPP "
        "and .NET framework games."
    )
    assert summary_fallback == expected_fallback


def test_rich_text_parser_list_and_line_tags():
    """Verify [list=1] and [line] BBCode tag parsing."""
    parser = RichTextParser()
    doc = "[list=1][*]First item[*]Second item[/list]\n[line]\nSit at toilet"
    norm = parser.normalize(doc)
    assert "- First item" in norm
    assert "- Second item" in norm
    assert "---" in norm


def test_rich_text_parser_quote_code_unwrap():
    """Verify [quote][code]...[/code][/quote] unwrap without stray quote text in code."""
    parser = RichTextParser()
    doc = '[quote][code]@if(ModuleExists("StreetSense"))\nlet p = 1;[/code][/quote]'
    norm = parser.normalize(doc)
    assert "[quote]" not in norm
    spans = parser.parse(doc)
    code_spans = [s for s in spans if "code_block" in s.tags]
    assert len(code_spans) == 1
    assert "[quote]" not in code_spans[0].text
    assert '@if(ModuleExists("StreetSense"))' in code_spans[0].text


def test_rich_text_inline_code_styling():
    """Verify inline code tag has distinctive dark background and foreground."""
    viewer = RichTextView()
    buf = viewer.get_buffer()
    tag = buf.get_tag_table().lookup("code_inline")
    assert tag is not None
    assert tag.get_property("background-set") is True


def test_code_block_and_spoiler_widgets():
    """Verify CodeBlockWidget, SpoilerBlockWidget, and rich text embedding."""
    from gi.repository import Gtk  # type: ignore

    from dunamodmanager.gui.components.rich_text_viewer import (
        CodeBlockWidget,
        SpoilerBlockWidget,
    )

    cb = CodeBlockWidget("def foo():\n    return 42\n")
    assert cb is not None
    assert cb.get_child() is not None
    # Verify code tag scale is 1.0 (1 point bigger) and buffer has no trailing newline
    scroller = cb.get_child()
    assert isinstance(scroller, Gtk.ScrolledWindow)
    tv = scroller.get_child()
    assert isinstance(tv, Gtk.TextView)
    buf = tv.get_buffer()
    tag = buf.get_tag_table().lookup("code_text")
    assert tag is not None
    assert tag.get_property("scale") == 1.0
    start, end = buf.get_bounds()
    assert buf.get_text(start, end, True) == "def foo():\n    return 42"
    assert buf.get_line_count() == 2

    sb = SpoilerBlockWidget("Secret Info", "This is hidden details.\n")
    assert sb.get_expanded() is False
    assert "Secret Info" in sb.get_label()
    # Verify spoiler buffer has no trailing newline
    s_box = sb.get_child()
    assert isinstance(s_box, Gtk.Box)
    s_tv = s_box.get_first_child()
    assert isinstance(s_tv, RichTextView)
    s_buf = s_tv.get_buffer()
    s_start, s_end = s_buf.get_bounds()
    assert s_buf.get_text(s_start, s_end, True) == "This is hidden details."
    assert s_buf.get_line_count() == 1

    viewer = RichTextView()
    doc = "Intro text\n\n[code]\nline 1\nline 2\n[/code]\n\n[spoiler=Hidden]Secret plot[/spoiler]\n"
    viewer.set_rich_text(doc)
    assert len(viewer._embedded_children) == 2


def test_rich_text_image_placeholder_link():
    """Verify that [img] and <img> tags render clickable link placeholders."""
    parser = RichTextParser()

    bb_img = "[img]https://nexusmods.com/banner.png[/img]"
    spans = parser.parse_inline(bb_img)
    img_spans = [
        s for s in spans if "link" in s.tags and s.url == "https://nexusmods.com/banner.png"
    ]
    assert len(img_spans) == 1
    assert "View Image" in img_spans[0].text

    html_img = '<img src="https://nexusmods.com/logo.png" />'
    spans2 = parser.parse_inline(html_img)
    img_spans2 = [
        s for s in spans2 if "link" in s.tags and s.url == "https://nexusmods.com/logo.png"
    ]
    assert len(img_spans2) == 1
    assert "View Image" in img_spans2[0].text


def test_rich_text_container_link_destination_preview():
    """Hover/focus previews clear on leave, document replacement, and cleanup."""
    from gi.repository import Gtk

    from dunamodmanager.gui.components.rich_text_viewer import RichTextContainer

    container = RichTextContainer()
    destination = "https://example.org/" + "long-path/" * 30 + "?first=1&second=<value>"
    try:
        container.set_rich_text(f"[url={destination}]Link[/url]")
        view = next(w for w in _descendants(container.content_box) if isinstance(w, RichTextView))
        label = container._url_label
        assert label.get_text() == ""
        assert not label.get_visible()
        with patch.object(view, "_get_url_at_coords", return_value=destination):
            view._on_motion(None, 0.0, 0.0)
        assert label.get_text() == destination
        assert label.get_visible()
        assert label.get_use_markup() is False
        view._on_leave(None)
        assert label.get_text() == ""
        assert not label.get_visible()

        # Keyboard traversal uses the same destination preview.
        view._on_focus_enter(None)
        assert label.get_text() == destination
        view._on_focus_leave(None)
        assert label.get_text() == ""
        view._on_focus_enter(None)
        container.set_rich_text("Replacement document without links")
        assert label.get_text() == ""
        assert not label.get_visible()

        assert isinstance(container.get_child(), Gtk.ScrolledWindow)
        container._handle_url_hover(destination)
        container.cleanup()
        assert label.get_text() == ""
        assert not label.get_visible()
        container._handle_url_hover(destination)
        assert label.get_text() == ""
    finally:
        container.cleanup()


@pytest.mark.parametrize("reader", [False, True])
def test_spoiler_links_preview_and_activate_in_container(reader):
    from dunamodmanager.gui.components.rich_text_viewer import RichTextContainer, SpoilerBlockWidget

    destination = "https://example.org/docs?first=1&second=2"
    handler = Mock(return_value=True)
    container = RichTextContainer(on_link_clicked=handler)
    try:
        container.set_rich_text(f"[spoiler=Details][url={destination}]Docs[/url][/spoiler]")
        root = container.reader_view if reader else container.content_box
        spoiler = next(w for w in _descendants(root) if isinstance(w, SpoilerBlockWidget))
        spoiler.set_expanded(True)
        view = next(w for w in _descendants(spoiler) if isinstance(w, RichTextView))
        with patch.object(view, "_get_url_at_coords", return_value=destination):
            view._on_motion(None, 0.0, 0.0)
            assert container._url_label.get_visible()
            assert container._url_label.get_text() == destination
            if reader:
                controller = Mock()
                controller.is_pointer.return_value = False
                root._on_motion(controller, 0.0, 0.0)
                assert container._url_label.get_text() == destination
            view._on_click_released(None, 1, 0.0, 0.0)
        handler.assert_called_once_with(destination)
        view._on_leave(None)
        assert not container._url_label.get_visible()
        view._on_focus_enter(None)
        assert container._url_label.get_text() == destination
        container.set_rich_text("Replacement")
        assert not container._url_label.get_visible()
    finally:
        container.cleanup()


@pytest.mark.parametrize("reader", [False, True])
def test_table_links_preview_headers_cells_and_clear_on_leave(reader):
    from gi.repository import Gtk

    from dunamodmanager.gui.components.rich_text_viewer import RichTextContainer, TableBlockWidget

    first = "https://example.org/first?x=1&y=2"
    second = "https://example.org/second"
    container = RichTextContainer()
    try:
        container.set_rich_text(
            f"| [Header]({first}) |\n| --- |\n| [First]({first}) and [Second]({second}) |"
        )
        root = container.reader_view if reader else container.content_box
        table = next(w for w in _descendants(root) if isinstance(w, TableBlockWidget))
        cells = [w for w in _descendants(table) if isinstance(w, Gtk.Label)]
        assert len(cells) == 2
        motions = []
        for cell in cells:
            controllers = cell.get_parent().observe_controllers()
            motion = next(
                controllers.get_item(i)
                for i in range(controllers.get_n_items())
                if isinstance(controllers.get_item(i), Gtk.EventControllerMotion)
            )
            motions.append(motion)
            # GTK resolves the current anchor; one cell can contain several links.
            for destination in (first, second, None):
                with patch.object(cell, "get_current_uri", return_value=destination):
                    motion.emit("motion", 0.0, 0.0)
                assert container._url_label.get_text() == (destination or "")
                assert container._url_label.get_visible() == bool(destination)
            with patch.object(cell, "get_current_uri", return_value=first):
                motion.emit("motion", 0.0, 0.0)
            motion.emit("leave")
            assert not container._url_label.get_visible()
        container.set_rich_text("Replacement")
        table.cleanup()
        for motion in motions:
            assert motion.get_widget() is None
            motion.emit("motion", 0.0, 0.0)
        assert not container._url_label.get_visible()
    finally:
        container.cleanup()


def test_link_destination_overlay_preserves_scrolling_and_pointer_access():
    """A long URL stays inside a narrow viewport without stealing pointer events."""
    from gi.repository import Gtk

    from dunamodmanager.gui.components.rich_text_viewer import RichTextContainer
    from tests.async_helpers import wait_until

    container = RichTextContainer()
    container.set_rich_text("\n\n".join(f"Paragraph {i}" for i in range(40)))
    window = Gtk.Window(default_width=360, default_height=240)
    window.set_child(container)
    try:
        Gtk.Widget.set_visible(window, True)
        scroller = container.get_child()
        wait_until(lambda: scroller.get_height() > 0)
        adjustment = scroller.get_vadjustment()
        adjustment.set_value(adjustment.get_upper() - adjustment.get_page_size())
        before = (scroller.get_width(), scroller.get_height(), adjustment.get_value())
        destination = "https://example.org/" + "long-destination/" * 40
        container._handle_url_hover(destination)
        label = container._url_label
        wait_until(lambda: label.get_width() > 0)
        label_ok, label_bounds = label.compute_bounds(container)
        assert label_ok
        assert label_bounds.get_x() >= 0
        assert label_bounds.get_y() >= 0
        assert label_bounds.get_x() + label_bounds.get_width() <= container.get_width()
        assert label_bounds.get_y() + label_bounds.get_height() <= container.get_height()
        assert (
            container.pick(
                label_bounds.get_x() + 1, label_bounds.get_y() + 1, Gtk.PickFlags.DEFAULT
            )
            is not label
        )
        assert (scroller.get_width(), scroller.get_height(), adjustment.get_value()) == before
        assert label.get_text() == destination
        assert label.get_tooltip_text() == destination
        container._handle_url_hover(None)
        assert not label.get_visible()
        assert (scroller.get_width(), scroller.get_height(), adjustment.get_value()) == before
    finally:
        container.cleanup()
        window.destroy()


def test_rich_text_container_content_box_population():
    """Verify RichTextContainer populates content_box with text, code blocks, and spoilers."""
    from gi.repository import Gtk

    from dunamodmanager.gui.components.rich_text_viewer import RichTextContainer
    from tests.async_helpers import find_widgets, wait_until

    container = RichTextContainer()
    doc = (
        "Paragraph 1 text\n\n"
        "[code]\nlet x = 10;\n[/code]\n\n"
        "[spoiler=Details]Hidden content[/spoiler]\n\n"
        "Paragraph 2 text"
    )
    container.set_rich_text(doc)

    def visible_text() -> list[str]:
        return [
            buffer.get_text(*buffer.get_bounds(), False)
            for view in find_widgets(container.content_box, Gtk.TextView)
            if view.get_mapped()
            for buffer in (view.get_buffer(),)
        ]

    [spoiler] = find_widgets(container.content_box, Gtk.Expander)
    window = Gtk.Window(child=container)
    try:
        Gtk.Widget.set_visible(window, True)
        wait_until(lambda: "Paragraph 2 text" in visible_text())
        assert visible_text() == ["Paragraph 1 text", "let x = 10;", "Paragraph 2 text"]
        spoiler.set_expanded(True)
        wait_until(lambda: "Hidden content" in visible_text())
    finally:
        window.destroy()


def test_rich_text_no_unescaped_formatting_tags():
    """Verify that multi-tag BBCode and line breaks do not leak raw tags."""
    parser = RichTextParser()
    doc = (
        "[center][size=6][b]FLUSHING ETIQUETTE[/b][/size][/center]\n"
        "<br />[center][i]Eat, Kill, Shit, Shower, Repeat.[/i][/center]\n<br />\n<br />"
        "[line]\n<br />\n<br />[u][b]OVERVIEW[/b][/u]\n<br />\n<br />"
        "Either food in Night City creates zero waste, "
        "or V is sporting some kind of chromed-up intestine.\n"
        "<br />[b]Why even this mod?[/b] [i](from the original author)[/i]\n"
        "<br />[b][u]\nSit at toilet - Extras[/u][/b]\n"
    )
    spans = parser.parse(doc)
    raw_texts = [s.text for s in spans]
    for tag in ("[b]", "[/b]", "[u]", "[/u]", "[i]", "[/i]"):
        assert not any(tag in t for t in raw_texts), (
            f"Leaked tag '{tag}' found in spans: {raw_texts}"
        )


def test_rich_text_code_block_no_extra_line_breaks():
    """Verify that HTML br tags inside code blocks do not introduce extra blank lines."""
    parser = RichTextParser()
    doc = (
        "[code]import StreetLogger.System.*\n"
        "<br />import StreetLogger.Data.*\n"
        "<br />\n<br />// Get the active instance of the system\n"
        "<br />let streetSys = StreetLocationSystem.GetInstance(GetGame());[/code]"
    )
    spans = parser.parse(doc)
    code_spans = [s for s in spans if "code_block" in s.tags]
    assert len(code_spans) == 1
    expected = (
        "import StreetLogger.System.*\n"
        "import StreetLogger.Data.*\n\n"
        "// Get the active instance of the system\n"
        "let streetSys = StreetLocationSystem.GetInstance(GetGame());"
    )
    assert code_spans[0].text.strip() == expected


def test_rich_text_horizontal_rule_rendering():
    """Verify that horizontal rules parse to horizontal_rule tags and render as Separators."""
    from gi.repository import Gtk  # type: ignore

    from dunamodmanager.gui.components.rich_text_viewer import RichTextContainer

    parser = RichTextParser()
    doc = "Paragraph 1\n\n---\n\nParagraph 2\n\n[line]\n\nParagraph 3"
    spans = parser.parse(doc)
    hr_spans = [s for s in spans if "horizontal_rule" in s.tags]
    assert len(hr_spans) == 2

    container = RichTextContainer()
    container.set_rich_text(doc)

    separators = []
    child = container.content_box.get_first_child()
    while child:
        if isinstance(child, Gtk.Separator):
            separators.append(child)
        child = child.get_next_sibling()
    assert len(separators) == 2


def test_rich_text_preserves_indentation_and_tabs():
    """Verify that leading spaces and tabs are preserved after HTML line breaks."""
    parser = RichTextParser()
    raw = '{\n<br />  "modId": "mymod",\n<br />\t"name": "General"\n}'
    norm = parser.normalize(raw)
    assert '  "modId": "mymod"' in norm
    assert '\t"name": "General"' in norm


def test_code_block_widget_scroll_policy_and_height():
    """Verify that small code blocks use PolicyType.NEVER to prevent extra blank lines."""
    from gi.repository import Gtk  # type: ignore

    from dunamodmanager.gui.components.rich_text_viewer import CodeBlockWidget

    single_line_code = "r6\\storages\\TestScriptConfigFramework\\mymod.json"
    w1 = CodeBlockWidget(single_line_code)
    scroller1 = w1.get_child()
    assert isinstance(scroller1, Gtk.ScrolledWindow)
    h_pol, v_pol = scroller1.get_policy()
    assert v_pol == Gtk.PolicyType.NEVER

    multiline_code = "\n".join(f"line_{i} = {i}" for i in range(20))
    w2 = CodeBlockWidget(multiline_code)
    scroller2 = w2.get_child()
    assert isinstance(scroller2, Gtk.ScrolledWindow)
    h_pol, v_pol = scroller2.get_policy()
    assert v_pol == Gtk.PolicyType.AUTOMATIC


def test_rich_text_multiline_inline_tags_splitting():
    """Verify that multiline [b], [i], etc. tags split cleanly without leaking literal tags."""
    parser = RichTextParser()
    raw = "[b]https://ko-fi.com/example\n\n[url=https://ko-fi.com/example]Donate[/url][/b]"
    spans = parser.parse(raw)
    assert len(spans) > 0
    for span in spans:
        assert "[b]" not in span.text
        assert "[/b]" not in span.text
    bold_spans = [s for s in spans if "bold" in s.tags]
    assert len(bold_spans) >= 2


def test_rich_text_multiline_url_and_aligned_quotes():
    """Verify multiline [url] across newlines and [quote] wrapped in [center] align tags."""
    parser = RichTextParser()
    raw = (
        "[center][b]Required components:\n"
        "<br />[url=https://example.com/mod/1]Dependency A[/url]\n"
        "<br />[/b][url=https://example.com/mod/2][b]Primary Link \n"
        "<br />\n"
        "<br />[Bracketed Sub-Item][/b]\n"
        "<br />[/url][/center]\n"
        "<br />[center][quote][b]CONFIG CODE:\n"
        '<br />[/b]Game.EnableFeature("feature_test", true)[/quote][/center]'
    )
    spans = parser.parse(raw)
    assert len(spans) > 0

    # Ensure no raw BBCode tags leaked into plain text
    raw_tags = ["[url", "[/url]", "[quote]", "[/quote]", "[center]", "[/center]"]
    for s in spans:
        for tag in raw_tags:
            assert tag not in s.text.lower(), f"Leaked tag {tag} in span: {s.text!r}"

    # Verify link parsing across multiple lines
    url2_spans = [s for s in spans if s.url == "https://example.com/mod/2"]
    assert len(url2_spans) >= 2
    assert any("Primary Link" in s.text for s in url2_spans)
    assert any("[Bracketed Sub-Item]" in s.text for s in url2_spans)

    # Verify quote block was properly detected and parsed
    quote_spans = [s for s in spans if "quote" in s.tags]
    assert len(quote_spans) > 0
    assert any("CONFIG CODE:" in s.text for s in quote_spans)
    assert any("Game.EnableFeature" in s.text for s in quote_spans)


def test_rich_text_qoute_typo_alias():
    """Verify that common [qoute] misspelling is normalized and rendered as a quote block."""
    parser = RichTextParser()
    raw = "[center][qoute]Misspelled quote content[/qoute][/center]"
    spans = parser.parse(raw)
    assert len(spans) > 0

    for s in spans:
        assert "[qoute]" not in s.text.lower()
        assert "[/qoute]" not in s.text.lower()

    quote_spans = [s for s in spans if "quote" in s.tags]
    assert len(quote_spans) > 0
    assert any("Misspelled quote content" in s.text for s in quote_spans)


def test_rich_text_browser_style_tag_stack_recovery():
    """Verify browser-style recovery for mismatched nesting, orphan tags, and discard tags."""
    parser = RichTextParser()

    # 1. Interleaved formatting and links: [b][url=...]...[/b][/url]
    raw_interleaved = "[b][url=https://example.com]Interleaved text[/b][/url]"
    spans = [s for s in parser.parse(raw_interleaved) if s.text.strip()]
    assert len(spans) == 1
    assert spans[0].text == "Interleaved text"
    assert "bold" in spans[0].tags
    assert "link" in spans[0].tags
    assert spans[0].url == "https://example.com"

    # 2. Orphan closing tags discarded cleanly without leaking into text
    raw_orphan = "Normal text[/b][/i][/url] trailing"
    spans = parser.parse(raw_orphan)
    full_text = "".join(s.text for s in spans)
    assert "[/b]" not in full_text
    assert "[/i]" not in full_text
    assert "[/url]" not in full_text
    assert "Normal text trailing" in full_text

    # 3. Discard tags ([font], [size], [color]) stripped cleanly
    raw_discard = "[font=Arial][size=12][color=#ff0000]Styled Content[/color][/size][/font]"
    spans = parser.parse(raw_discard)
    full_text = "".join(s.text for s in spans)
    assert "[font" not in full_text
    assert "[size" not in full_text
    assert "[color" not in full_text
    assert "Styled Content" in full_text

    # 4. Embedded YouTube BBCode converted to interactive link
    raw_yt = "[youtube]dQw4w9WgXcQ[/youtube]"
    spans = [s for s in parser.parse(raw_yt) if s.text.strip()]
    assert len(spans) == 1
    assert "[Watch on YouTube ↗]" in spans[0].text
    assert "link" in spans[0].tags
    assert spans[0].url == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"

    # 5. Markdown formatting wrapping BBCode
    raw_md_bb = "*[u]Underlined Italic[/u]*"
    spans = [s for s in parser.parse(raw_md_bb) if s.text.strip()]
    assert len(spans) == 1
    assert spans[0].text == "Underlined Italic"
    assert "italic" in spans[0].tags
    assert "underline" in spans[0].tags


def test_rich_text_multiple_spoilers_ordering():
    """Verify that successive or separated spoiler blocks close and render independently."""
    parser = RichTextParser()
    raw = (
        "Heading 1\n"
        "[spoiler]\n"
        "Spoiler Content 1\n"
        "[/spoiler]\n\n"
        "Heading 2\n"
        "[spoiler]\n"
        "Spoiler Content 2\n"
        "[/spoiler]\n\n"
        "Trailing text"
    )
    spans = parser.parse(raw)
    spoiler_spans = [s for s in spans if "spoiler_block" in s.tags]
    assert len(spoiler_spans) == 2
    assert "Spoiler Content 1" in spoiler_spans[0].text
    assert "Spoiler Content 2" in spoiler_spans[1].text

    non_spoilers = [s for s in spans if "spoiler_block" not in s.tags]
    all_text = "".join(s.text for s in non_spoilers)
    assert "Heading 1" in all_text
    assert "Heading 2" in all_text
    assert "Trailing text" in all_text


def test_markdown_table_parsing_and_data():
    """Verify parsing of GFM pipe tables with headers, alignments, and rows."""
    from gi.repository import Gtk

    parser = RichTextParser()

    raw_table = (
        "| Mod Name | Category | Rating |\n"
        "| :--- | :---: | ---: |\n"
        "| Script Engine | Scripting | 9.8 |\n"
        "| Framework Mod | Framework | 8.5 |\n"
    )
    spans = parser.parse(raw_table)
    table_spans = [s for s in spans if "table_block" in s.tags]
    assert len(table_spans) == 1

    t_data = table_spans[0].table_data
    assert t_data is not None
    assert t_data.headers == ["Mod Name", "Category", "Rating"]
    assert len(t_data.rows) == 2
    assert t_data.rows[0] == ["Script Engine", "Scripting", "9.8"]
    assert t_data.rows[1] == ["Framework Mod", "Framework", "8.5"]
    assert t_data.alignments == [Gtk.Align.START, Gtk.Align.CENTER, Gtk.Align.END]


def test_markdown_table_escaped_pipes_and_tags():
    """Verify table cell pipe escaping and BBCode/HTML table normalization."""
    from dunamodmanager.gui.components.rich_text_viewer import TableBlockWidget

    parser = RichTextParser()

    # Escaped pipes
    raw_escaped = "| Feature \\| Variant | Enabled |\n| --- | --- |\n| High \\| Ultra | Yes |\n"
    spans = parser.parse(raw_escaped)
    t_spans = [s for s in spans if "table_block" in s.tags]
    assert len(t_spans) == 1
    assert t_spans[0].table_data.headers == ["Feature | Variant", "Enabled"]
    assert t_spans[0].table_data.rows[0] == ["High | Ultra", "Yes"]

    # BBCode table
    bb_table = (
        "[table]\n"
        "[tr][th]Col 1[/th][th]Col 2[/th][/tr]\n"
        "[tr][td]Val 1[/td][td]Val 2[/td][/tr]\n"
        "[/table]"
    )
    spans_bb = parser.parse(bb_table)
    t_bb = [s for s in spans_bb if "table_block" in s.tags]
    assert len(t_bb) == 1
    assert t_bb[0].table_data.headers == ["Col 1", "Col 2"]
    assert t_bb[0].table_data.rows[0] == ["Val 1", "Val 2"]

    # HTML table
    html_table = (
        "<table>\n"
        "<tr><th>Option</th><th>Value</th></tr>\n"
        "<tr><td>FOV</td><td>90</td></tr>\n"
        "</table>"
    )
    spans_html = parser.parse(html_table)
    t_html = [s for s in spans_html if "table_block" in s.tags]
    assert len(t_html) == 1
    assert t_html[0].table_data.headers == ["Option", "Value"]
    assert t_html[0].table_data.rows[0] == ["FOV", "90"]

    # Widget instantiation
    widget = TableBlockWidget(t_spans[0].table_data)
    assert widget.has_css_class("markdown-table-frame")
    scroller = widget.get_child()
    assert scroller is not None
    grid = scroller.get_child()
    assert grid is not None


def test_alert_block_parsing_and_widget():
    """Verify GitHub/Obsidian alert callouts (> [!NOTE], etc.) and AlertBlockWidget."""
    from dunamodmanager.gui.components.rich_text_viewer import AlertBlockWidget

    parser = RichTextParser()

    doc = (
        "> [!NOTE]\n"
        "> This is a note with important information.\n"
        "> Second note line.\n\n"
        "> [!WARNING] Dangerous Setting\n"
        "> Changing this may break saved games.\n\n"
        "> [!TIP]\n"
        "> Performance optimization tip.\n\n"
        "> [!IMPORTANT]\n"
        "> Critical requirement.\n\n"
        "> [!CAUTION]\n"
        "> Potential data loss.\n"
    )
    spans = parser.parse(doc)
    alerts = [s for s in spans if "alert_block" in s.tags]
    assert len(alerts) == 5

    # Note
    assert alerts[0].alert_data.alert_type == "NOTE"
    assert alerts[0].alert_data.title == "Note"
    assert "This is a note" in alerts[0].alert_data.content

    # Warning with custom title
    assert alerts[1].alert_data.alert_type == "WARNING"
    assert alerts[1].alert_data.title == "Dangerous Setting"
    assert "Changing this" in alerts[1].alert_data.content

    # Tip
    assert alerts[2].alert_data.alert_type == "TIP"
    assert alerts[2].alert_data.title == "Tip"

    # Important
    assert alerts[3].alert_data.alert_type == "IMPORTANT"
    assert alerts[3].alert_data.title == "Important"

    # Caution
    assert alerts[4].alert_data.alert_type == "CAUTION"
    assert alerts[4].alert_data.title == "Caution"

    # Standalone alert without >
    standalone_doc = "[!NOTE] Standalone notice without leading quote."
    spans_sa = parser.parse(standalone_doc)
    sa_alerts = [s for s in spans_sa if "alert_block" in s.tags]
    assert len(sa_alerts) == 1
    assert sa_alerts[0].alert_data.alert_type == "NOTE"
    assert "Standalone notice" in sa_alerts[0].alert_data.content

    # Widget instantiation
    widget = AlertBlockWidget(alerts[1].alert_data)
    assert widget.has_css_class("alert-block-frame")
    assert widget.has_css_class("alert-block-warning")


@pytest.mark.parametrize(("width", "needs_horizontal_scroll"), [(600, False), (240, True)])
def test_alert_code_block_preserves_code_and_scrolls_only_when_needed(
    width, needs_horizontal_scroll
):
    from gi.repository import Gtk

    from dunamodmanager.gui.components.rich_text_viewer import (
        AlertBlockWidget,
        CodeBlockWidget,
        RichTextContainer,
    )

    code = 'if ready:\n    process_result("keep this code visible")'
    quoted_code = "\n".join(f"> {line}" for line in code.splitlines())
    doc = f"> [!IMPORTANT]\n> Follow these steps.\n> ```python\n{quoted_code}\n> ```"
    container = RichTextContainer()
    try:
        container.set_rich_text(doc)
        alert = next(
            widget
            for widget in _descendants(container.content_box)
            if isinstance(widget, AlertBlockWidget)
        )
        block = next(
            widget for widget in _descendants(alert) if isinstance(widget, CodeBlockWidget)
        )
        scroller = block.get_child()
        assert isinstance(scroller, Gtk.ScrolledWindow)
        text_view = scroller.get_child()
        assert isinstance(text_view, Gtk.TextView)
        buf = text_view.get_buffer()
        assert buf.get_text(*buf.get_bounds(), False) == code

        _, height, _, _ = alert.measure(Gtk.Orientation.VERTICAL, width)
        alert.allocate(width, height, -1, None)
        adjustment = scroller.get_hadjustment()
        from tests.async_helpers import wait_until

        wait_until(
            lambda: (
                adjustment.get_page_size() > 0
                and (
                    adjustment.get_upper() > adjustment.get_page_size()
                    if needs_horizontal_scroll
                    else True
                )
            )
        )
        assert adjustment.get_page_size() > 0
        adjustment.set_value(adjustment.get_upper())
        assert (adjustment.get_value() > 0) == needs_horizontal_scroll
    finally:
        container.cleanup()


@pytest.mark.parametrize("in_alert", [False, True])
def test_rich_text_document_keeps_links_active(in_alert):
    from gi.repository import Gdk, Gtk

    from dunamodmanager.gui.components.rich_text_viewer import RichTextContainer

    link = "#continued-reading"
    on_link_clicked = Mock(return_value=True)
    container = RichTextContainer(on_link_clicked=on_link_clicked)
    doc = f"[Continue reading]({link})"
    if in_alert:
        doc = f"> [!NOTE]\n> {doc}"
    try:
        container.set_rich_text(doc)
        view = next(
            widget
            for widget in _descendants(container.content_box)
            if isinstance(widget, RichTextView)
        )
        buf = view.get_buffer()
        buf.place_cursor(buf.get_start_iter())
        controllers = view.observe_controllers()
        key_controller = next(
            controller
            for index in range(controllers.get_n_items())
            if isinstance(controller := controllers.get_item(index), Gtk.EventControllerKey)
        )
        assert key_controller.emit("key-pressed", Gdk.KEY_Return, 0, Gdk.ModifierType(0))
        on_link_clicked.assert_called_once_with(link)
    finally:
        container.cleanup()


def test_extended_headings_and_setext():
    """Verify h1-h6, unspaced headings (##Heading), setext, and closing hashes."""
    parser = RichTextParser()

    doc = (
        "##NoSpaceHeading\n"
        "### Atx Heading With Closing Hashes ###\n"
        "##### Level 5 Heading\n"
        "###### Level 6 Heading\n"
        "[h4]BBCode H4[/h4]\n"
        "<h5>HTML H5</h5>\n"
        "Setext Main Title\n"
        "=================\n"
        "Setext Subtitle\n"
        "---------------\n"
    )
    spans = parser.parse(doc)

    h2_spans = [s for s in spans if "h2" in s.tags]
    assert any("NoSpaceHeading" in s.text for s in h2_spans)
    assert any("Setext Subtitle" in s.text for s in h2_spans)

    h3_spans = [s for s in spans if "h3" in s.tags]
    assert any("Atx Heading With Closing Hashes" in s.text for s in h3_spans)
    assert not any("###" in s.text for s in h3_spans)

    h5_spans = [s for s in spans if "h5" in s.tags]
    assert any("Level 5 Heading" in s.text for s in h5_spans)
    assert any("HTML H5" in s.text for s in h5_spans)

    h6_spans = [s for s in spans if "h6" in s.tags]
    assert any("Level 6 Heading" in s.text for s in h6_spans)

    h4_spans = [s for s in spans if "h4" in s.tags]
    assert any("BBCode H4" in s.text for s in h4_spans)

    h1_spans = [s for s in spans if "h1" in s.tags]
    assert any("Setext Main Title" in s.text for s in h1_spans)


def test_task_checklists_and_formatting():
    """Verify task checkboxes (- [ ], - [x]), highlights, and sub/sup tags."""
    parser = RichTextParser()

    doc = (
        "- [ ] Unfinished task item\n"
        "- [x] Completed task item\n"
        "Text with ==highlighted section==, H~2~O, and x^2^.\n\n"
        "-------------------\n"
    )
    spans = parser.parse(doc)

    unchecked = [s for s in spans if "task_unchecked" in s.tags]
    assert len(unchecked) == 1
    assert "☐" in unchecked[0].text

    checked = [s for s in spans if "task_checked" in s.tags]
    assert len(checked) == 1
    assert "☑" in checked[0].text

    strike_spans = [s for s in spans if "strike" in s.tags]
    assert any("Completed task item" in s.text for s in strike_spans)

    highlight_spans = [s for s in spans if "highlight" in s.tags]
    assert len(highlight_spans) == 1
    assert "highlighted section" in highlight_spans[0].text

    sub_spans = [s for s in spans if "sub" in s.tags]
    assert len(sub_spans) == 1
    assert "2" in sub_spans[0].text

    sup_spans = [s for s in spans if "sup" in s.tags]
    assert len(sup_spans) == 1
    assert "2" in sup_spans[0].text

    hr_spans = [s for s in spans if "horizontal_rule" in s.tags]
    assert len(hr_spans) >= 1


def test_markdown_image_link_parsing():
    """Verify markdown ![alt](url) syntax produces interactive image links."""
    parser = RichTextParser()
    doc = "Check this preview: ![Hero Banner](https://nexusmods.com/images/hero.webp)"
    spans = parser.parse_inline(doc)
    img_spans = [
        s for s in spans if "link" in s.tags and s.url == "https://nexusmods.com/images/hero.webp"
    ]
    assert len(img_spans) == 1
    assert "[Hero Banner ↗]" in img_spans[0].text


def test_rich_text_viewer_and_container_integration():
    """Verify TableBlockWidget and AlertBlockWidget embed in RichTextView and RichTextContainer."""
    from dunamodmanager.gui.components.rich_text_viewer import (
        AlertBlockWidget,
        RichTextContainer,
        TableBlockWidget,
    )

    doc = (
        "Intro text\n\n"
        "> [!NOTE]\n"
        "> Note message\n\n"
        "| Header 1 | Header 2 |\n"
        "| --- | --- |\n"
        "| Val 1 | Val 2 |\n\n"
        "Outro text"
    )

    # 1. RichTextView
    viewer = RichTextView()
    viewer.set_rich_text(doc)
    assert len(viewer._embedded_children) == 2
    assert any(isinstance(c, AlertBlockWidget) for c in viewer._embedded_children)
    assert any(isinstance(c, TableBlockWidget) for c in viewer._embedded_children)

    # 2. RichTextContainer
    container = RichTextContainer()
    container.set_rich_text(doc)
    children = []
    child = container.content_box.get_first_child()
    while child:
        children.append(child)
        child = child.get_next_sibling()

    assert any(isinstance(c, AlertBlockWidget) for c in children)
    assert any(isinstance(c, TableBlockWidget) for c in children)


def test_extract_description_summary_sanitization():
    """Verify description summary extractor cleanly strips markdown tables and alert markers."""
    from dunamodmanager.gui.components.rich_text_viewer import extract_description_summary

    raw = (
        "## About The Mod\n\n"
        "> [!NOTE]\n"
        "> Early access build.\n\n"
        "| Option | Value |\n"
        "| --- | --- |\n"
        "| Quality | Ultra |\n\n"
        "- [ ] WIP feature\n\n"
        "This is the genuine description paragraph that provides an engaging overview "
        "of the modification. It explains the gameplay features and enhancements without "
        "leaking raw markup tokens or grid lines."
    )
    summary = extract_description_summary(raw)
    assert "This is the genuine description paragraph" in summary
    assert "|" not in summary
    assert "[!NOTE]" not in summary
    assert "Early access build" not in summary
    assert "WIP feature" not in summary


def test_linked_markdown_image_badge_parsing():
    """Verify [![alt](img_url)](target_url) produces clickable link to target_url."""
    parser = RichTextParser()
    doc = "[![Test Framework Discord](https://user-images.githubusercontent.com/badge.png)](https://discord.gg/MpFEDAg)"
    spans = parser.parse_inline(doc)
    assert len(spans) == 1
    assert "Test Framework Discord" in spans[0].text
    assert spans[0].url == "https://discord.gg/MpFEDAg"
    assert "link" in spans[0].tags


def test_table_block_widget_label_measure_and_links():
    """Verify TableBlockWidget measures natural cell widths and renders clickable links."""
    from gi.repository import Gtk

    from dunamodmanager.gui.components.rich_text_viewer import TableBlockWidget

    parser = RichTextParser()
    table_md = (
        "| Name | Link |\n"
        "| :--- | :--- |\n"
        "| BSIPA | [Test Framework.BSIPA.Loader](https://github.com/Test Framework/BSIPA) |\n"
    )
    spans = parser.parse(table_md)
    t_span = next(s for s in spans if "table_block" in s.tags)
    assert t_span.table_data is not None

    widget = TableBlockWidget(t_span.table_data)
    _min_w, nat_w = widget.measure(Gtk.Orientation.HORIZONTAL, -1)[:2]
    assert nat_w > 100


def test_rich_text_parser_local_image_rendering(tmp_path: Path):
    """Verify local images are rendered as image_block spans only when enabled."""
    img_file = tmp_path / "diagram.png"
    img_file.write_bytes(b"\x89PNG\r\n\x1a\n...")

    # 1. Enabled with valid local file
    parser_enabled = RichTextParser(render_local_images=True, base_dir=tmp_path)
    spans = parser_enabled.parse_inline("![Architecture Diagram](diagram.png)")
    assert len(spans) == 1
    assert "image_block" in spans[0].tags
    assert spans[0].image_path == img_file.resolve()
    assert spans[0].text == "Architecture Diagram"

    # 2. Enabled with remote image -> remains link span (no remote fetching)
    remote_spans = parser_enabled.parse_inline("![Remote Image](https://example.com/logo.png)")
    assert len(remote_spans) == 1
    assert "image_block" not in remote_spans[0].tags
    assert "link" in remote_spans[0].tags
    assert remote_spans[0].url == "https://example.com/logo.png"

    # 3. Enabled with missing local image -> shows muted placeholder
    missing_spans = parser_enabled.parse_inline("![Missing](nonexistent.png)")
    assert len(missing_spans) == 1
    assert "image_block" not in missing_spans[0].tags
    assert "muted" in missing_spans[0].tags
    assert "Missing" in missing_spans[0].text

    # 4. Disabled (default behavior) -> remains view image link
    parser_disabled = RichTextParser(render_local_images=False, base_dir=tmp_path)
    default_spans = parser_disabled.parse_inline("![Architecture Diagram](diagram.png)")
    assert len(default_spans) == 1
    assert "image_block" not in default_spans[0].tags
    assert "link" in default_spans[0].tags


def test_rich_text_container_with_local_images_and_links(tmp_path: Path, monkeypatch):
    """Verify RichTextContainer constructs image widgets and dispatches custom link clicks."""
    from dunamodmanager.gui.components import rich_text_viewer
    from dunamodmanager.gui.components.rich_text_viewer import ImageBlockWidget, RichTextContainer

    def _run_sync(task, on_success=None, on_error=None):
        try:
            res = task()
        except Exception as exc:
            if on_error:
                on_error(exc)
        else:
            if on_success:
                on_success(res)

    monkeypatch.setattr(rich_text_viewer, "run_in_background", _run_sync)

    img_file = tmp_path / "screenshot.png"
    img_file.write_bytes(b"\x89PNG\r\n\x1a\n...")

    doc_file = tmp_path / "guide.md"
    doc_file.write_text(
        "# Guide\n\n![Screenshot](screenshot.png)\n\nSee [Other](other.md) for details.",
        encoding="utf-8",
    )

    clicked_urls: list[str] = []

    def _on_link(url: str) -> bool:
        clicked_urls.append(url)
        return True

    container = RichTextContainer(
        render_local_images=True,
        base_dir=tmp_path,
        on_link_clicked=_on_link,
    )
    assert not hasattr(container, "load_markdown_file")
    container.load_markdown_file_async(doc_file)

    # Check child widgets in content_box
    children = []
    child = container.content_box.get_first_child()
    while child:
        children.append(child)
        child = child.get_next_sibling()

    assert any(isinstance(c, ImageBlockWidget) for c in children)
    container.cleanup()


def test_rich_text_nested_code_block_in_list():
    """Verify indented code blocks in list items do not leak fence markers into content."""
    from dunamodmanager.gui.components.rich_text_viewer import RichTextParser

    doc = "- DMM CLI is available via `dmm`:\n  ```bash\n  dmm --help\n  dmm list\n  ```\n"
    parser = RichTextParser()
    spans = parser.parse(doc)
    code_spans = [s for s in spans if "code_block" in s.tags]
    assert len(code_spans) == 1
    assert "```bash" not in code_spans[0].text
    assert code_spans[0].text.strip() == "dmm --help\ndmm list"


def test_rich_text_table_with_angle_bracket_tokens():
    """Verify tables containing <prefix> and <user> tokens render without breaking."""
    from dunamodmanager.gui.components.rich_text_viewer import RichTextParser

    doc = (
        "| Token | Windows Environment Target | Proton / Linux Target |\n"
        "| :--- | :--- | :--- |\n"
        "| `%LOCALAPPDATA%` | `C:\\Users\\<user>\\AppData\\Local` | "
        "`<prefix>/drive_c/users/steamuser/AppData/Local` |\n"
        "| `%APPDATA%` | `C:\\Users\\<user>\\AppData\\Roaming` | "
        "`<prefix>/drive_c/users/steamuser/AppData/Roaming` |\n"
    )
    parser = RichTextParser()
    spans = parser.parse(doc)
    table_spans = [s for s in spans if "table_block" in s.tags]
    assert len(table_spans) == 1
    t_data = table_spans[0].table_data
    assert t_data is not None
    assert len(t_data.rows) == 2
    assert "<prefix>" in t_data.rows[0][2]
    assert "<user>" in t_data.rows[0][1]


def test_rich_text_latex_macro_normalization():
    """Verify inline LaTeX macros convert to clean Unicode without touching shell variables."""
    from dunamodmanager.gui.components.rich_text_viewer import RichTextParser

    parser = RichTextParser()
    norm = parser.normalize(
        "Select **Tools $\\rightarrow$ Run** or ($\\text{Ctrl}+\\text{P}$) or $A \\cup B$"
    )
    assert "Tools → Run" in norm
    assert "Ctrl+P" in norm
    assert "A ∪ B" in norm

    # Verify shell variables with $ are not corrupted
    shell_doc = "Run `sudo chown -R $USER:$USER /path/to/game`"
    norm_shell = parser.normalize(shell_doc)
    assert "$USER:$USER" in norm_shell


def test_rich_text_list_hanging_indents_and_levels():
    """Verify list parsing uses hanging indent tags and level distinctions."""
    from dunamodmanager.gui.components.rich_text_viewer import RichTextParser

    doc = "1. Top-level item\n  * Nested item\n    - Deeply nested item\n"
    parser = RichTextParser()
    spans = parser.parse(doc)

    bullet_spans = [s for s in spans if "bullet" in s.tags]
    assert len(bullet_spans) >= 3

    # Check level tags and ordered tag
    assert any("bullet_num" in s.tags for s in spans)
    assert any("bullet_1" in s.tags for s in spans)
    assert any("bullet_2" in s.tags for s in spans)


def test_rich_text_container_scroll_to_top():
    """Verify RichTextContainer.scroll_to_top executes cleanly without errors."""
    from gi.repository import Gtk

    from dunamodmanager.gui.components.rich_text_viewer import RichTextContainer

    container = RichTextContainer()
    container.set_rich_text("# Header\n\nSome paragraph content\n\n- Item 1\n- Item 2")
    child = container.get_child()
    assert isinstance(child, Gtk.ScrolledWindow)
    adj = child.get_vadjustment()
    assert adj is not None
    adj.set_value(50.0)
    container.scroll_to_top()
    assert adj.get_value() == adj.get_lower()
    container.cleanup()


def test_rich_text_view_and_container_reclaimed_after_cleanup():
    """Verify RichTextView, nested rich blocks, and RichTextContainer are GC-reclaimed."""
    import weakref

    from gi.repository import Gtk

    from dunamodmanager.gui.components.rich_text_viewer import RichTextContainer

    host = Gtk.Box()
    rich_doc = (
        "# Heading\n\n"
        "Paragraph with [url=https://example.invalid/doc]a link[/url].\n\n"
        "[spoiler=Details]\nHidden **nested** content.\n[/spoiler]\n\n"
        "> [!NOTE]\n"
        "> Alert body with [link](https://example.invalid/alert).\n\n"
        "| Column |\n"
        "| --- |\n"
        "| [Cell](https://example.invalid/cell) |\n"
    )

    viewer = RichTextView()
    viewer.set_rich_text(rich_doc)
    host.append(viewer)
    spoiler = next(widget for widget in _descendants(viewer) if isinstance(widget, Gtk.Expander))
    spoiler.set_expanded(True)
    nested_refs = [
        weakref.ref(child) for child in _descendants(viewer) if isinstance(child, RichTextView)
    ]
    assert len(nested_refs) == 2
    viewer_ref = weakref.ref(viewer)

    # Cleanup is idempotent and releases controller/embedded references.
    viewer.cleanup()
    viewer.cleanup()
    host.remove(viewer)
    del viewer
    reclaim_weakrefs(viewer_ref, *nested_refs)

    assert viewer_ref() is None
    assert all(ref() is None for ref in nested_refs)

    container = RichTextContainer()
    container.set_rich_text(rich_doc)
    reader_ref = weakref.ref(container.reader_view)
    container_ref = weakref.ref(container)
    host.append(container)

    container.cleanup()
    container.cleanup()
    host.remove(container)
    del container
    reclaim_weakrefs(reader_ref, container_ref)

    assert reader_ref() is None
    assert container_ref() is None


def test_rich_text_widgets_are_collected_after_window_destruction():
    import weakref

    from gi.repository import Gtk

    from dunamodmanager.gui.components.rich_text_viewer import CodeBlockWidget, RichTextContainer

    def destroy_document_window():
        # The test fixture retains windows made through Gtk.Window() until teardown.
        window = Gtk.Window.new()
        try:
            container = RichTextContainer()
            window.set_child(container)
            container.set_rich_text("A paragraph.\n\n```python\nvalue = 1\n```")
            code_block = container.content_box.get_last_child()
            assert isinstance(code_block, CodeBlockWidget)
            return (
                weakref.ref(container.reader_view),
                weakref.ref(code_block),
                weakref.ref(container),
            )
        finally:
            window.destroy()

    viewer_ref, code_ref, container_ref = destroy_document_window()
    reclaim_weakrefs(viewer_ref, code_ref, container_ref)

    assert viewer_ref() is None
    assert code_ref() is None
    assert container_ref() is None


def _hex_contrast_ratio(fg_hex: str, bg_hex: str) -> float:
    def _channel(c: str) -> float:
        v = int(c, 16) / 255.0
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

    def _lum(h: str) -> float:
        h = h.lstrip("#")
        return 0.2126 * _channel(h[0:2]) + 0.7152 * _channel(h[2:4]) + 0.0722 * _channel(h[4:6])

    l1, l2 = _lum(fg_hex), _lum(bg_hex)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def test_rich_text_viewer_adapts_colors_to_style_manager():
    """Verify RichTextView and CodeBlockWidget adapt tag colors between light and dark schemes."""
    import gi

    gi.require_version("Adw", "1")
    from gi.repository import Adw

    from dunamodmanager.gui.components.rich_text_viewer import (
        CodeBlockWidget,
        SpoilerBlockWidget,
        _get_rich_text_palette,
    )

    sm = Adw.StyleManager.get_default()
    prev_scheme = sm.get_color_scheme()
    try:
        sm.set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
        light_pal = _get_rich_text_palette(sm)
        assert _hex_contrast_ratio(light_pal["code_block_fg"], light_pal["code_block_bg"]) >= 4.5
        assert _hex_contrast_ratio(light_pal["code_inline_fg"], light_pal["code_inline_bg"]) >= 4.5
        assert _hex_contrast_ratio(light_pal["highlight_fg"], light_pal["highlight_bg"]) >= 4.5
        assert _hex_contrast_ratio(light_pal["link_fg"], "#ffffff") >= 4.5
        assert _hex_contrast_ratio(light_pal["muted_fg"], "#fafafa") >= 4.5

        viewer = RichTextView()
        viewer.set_rich_text("[Link](https://example.org)\n\n`inline`")
        code_widget = CodeBlockWidget("print('hi')")
        spoiler_widget = SpoilerBlockWidget("Hidden", "Body")

        table = viewer.get_buffer().get_tag_table()
        code_tag = table.lookup("code_block")
        link_tag = table.lookup("_link_tag_1")
        assert code_tag is not None and link_tag is not None
        light_code_bg = code_tag.get_property("background-rgba").to_string()
        light_link_fg = link_tag.get_property("foreground-rgba").to_string()
        light_widget_bg = code_widget._code_tag.get_property("background-rgba").to_string()
        assert spoiler_widget.get_label_widget().has_css_class("dim-label")

        # Switch to Dark mode and verify live updates
        sm.set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        dark_pal = _get_rich_text_palette(sm)
        assert _hex_contrast_ratio(dark_pal["code_block_fg"], dark_pal["code_block_bg"]) >= 4.5
        assert _hex_contrast_ratio(dark_pal["link_fg"], "#242424") >= 4.5
        assert _hex_contrast_ratio(dark_pal["muted_fg"], "#242424") >= 4.5

        assert code_tag.get_property("background-rgba").to_string() != light_code_bg
        assert link_tag.get_property("foreground-rgba").to_string() != light_link_fg
        assert code_widget._code_tag.get_property("background-rgba").to_string() != light_widget_bg

        code_widget.cleanup()
        spoiler_widget.cleanup()
        viewer.cleanup()
    finally:
        sm.set_color_scheme(prev_scheme)


def test_rich_text_viewer_keyboard_focus_and_link_activation(tmp_path: Path):
    """Verify code blocks, links, and linked images are keyboard-focusable and activatable."""
    from gi.repository import Gdk

    from dunamodmanager.gui.components.rich_text_viewer import (
        CodeBlockWidget,
        ImageBlockWidget,
    )

    code_widget = CodeBlockWidget("x = 1")
    assert code_widget._text_view.get_focusable() is True
    code_widget.cleanup()

    clicked: list[str] = []
    hovered: list[str | None] = []
    viewer = RichTextView(on_link_clicked=lambda u: clicked.append(u) or True)
    viewer.on_url_hover = hovered.append
    viewer.set_rich_text("Visit [First](https://example.org/1) or [Second](https://example.org/2).")
    assert viewer.get_focusable() is True
    assert len(viewer._link_ranges) == 2

    # Entering focus highlights first link
    viewer._on_focus_enter(viewer._focus_controller)
    assert viewer._focused_link_index == 0
    assert hovered[-1] == "https://example.org/1"

    # Tab advances to second link, then yields focus after last link
    assert (
        viewer._on_key_pressed(viewer._key_controller, Gdk.KEY_Tab, 0, Gdk.ModifierType(0)) is True
    )
    assert viewer._focused_link_index == 1
    assert hovered[-1] == "https://example.org/2"
    assert (
        viewer._on_key_pressed(viewer._key_controller, Gdk.KEY_Tab, 0, Gdk.ModifierType(0)) is False
    )

    # Shift+Tab moves back to first link; Return activates it
    assert (
        viewer._on_key_pressed(
            viewer._key_controller, Gdk.KEY_ISO_Left_Tab, 0, Gdk.ModifierType.SHIFT_MASK
        )
        is True
    )
    assert viewer._focused_link_index == 0
    assert (
        viewer._on_key_pressed(viewer._key_controller, Gdk.KEY_Return, 0, Gdk.ModifierType(0))
        is True
    )
    assert clicked == ["https://example.org/1"]
    viewer.cleanup()

    # Linked ImageBlockWidget is focusable and activates via keyboard
    img_path = tmp_path / "img.png"
    img_path.write_bytes(b"\x89PNG\r\n\x1a\n")
    img_clicked: list[str] = []
    img_widget = ImageBlockWidget(
        image_path=img_path,
        alt_text="Diagram",
        url="https://example.org/img",
        on_link_clicked=lambda u: img_clicked.append(u) or True,
    )
    assert img_widget.get_focusable() is True
    assert (
        img_widget._on_key_pressed(
            img_widget._key_controller, Gdk.KEY_Return, 0, Gdk.ModifierType(0)
        )
        is True
    )
    assert img_clicked == ["https://example.org/img"]
    img_widget.cleanup()


def test_rich_text_async_file_load_and_stale_generation_guard(tmp_path: Path, monkeypatch):
    """Verify load_markdown_file_async reads off the main thread and drops stale results."""
    from dunamodmanager.gui.components import rich_text_viewer
    from dunamodmanager.gui.components.rich_text_viewer import RichTextContainer

    doc_path = tmp_path / "doc.md"
    doc_path.write_text("# Async Heading\n\nLoaded off main thread.", encoding="utf-8")

    pending = []
    monkeypatch.setattr(
        rich_text_viewer,
        "run_in_background",
        lambda task, succ=None, err=None: pending.append((task, succ, err)),
    )

    loaded_callbacks = []
    viewer = RichTextView()
    viewer.load_markdown_file_async(doc_path, on_loaded=lambda: loaded_callbacks.append(True))
    assert len(pending) == 1
    task, succ, _err = pending.pop()
    res = task()
    succ(res)
    buf = viewer.get_buffer()
    assert "Async Heading" in buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
    assert loaded_callbacks == [True]

    # Stale async load after set_rich_text is ignored
    viewer.load_markdown_file_async(doc_path)
    task, succ, _err = pending.pop()
    stale_res = task()
    viewer.set_rich_text("Newer Content")
    succ(stale_res)
    assert "Newer Content" in buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
    assert "Async Heading" not in buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
    viewer.cleanup()

    # Container async load
    container = RichTextContainer()
    container.load_markdown_file_async(doc_path)
    task, succ, _err = pending.pop()
    c_res = task()
    succ(c_res)
    assert "Async Heading" in container._raw_text
    container.cleanup()


def test_rich_text_viewer_link_focus_bounds_and_pointer_click():
    """Link focus highlight stays strictly within each link span and clears on pointer clicks."""
    from gi.repository import Gdk

    doc = (
        "Getting Started\n"
        "- [First Guide](https://example.org/first): Intro summary.\n"
        "- [Second Guide](https://example.org/second): Next summary.\n"
        "Trailing paragraph text."
    )

    def _focused_text(view: RichTextView) -> str:
        buf = view.get_buffer()
        tag = buf.get_tag_table().lookup("_link_focus")
        assert tag is not None
        out: list[str] = []
        it = buf.get_start_iter()
        while not it.is_end():
            if it.has_tag(tag):
                out.append(it.get_char())
            it.forward_char()
        return "".join(out)

    for use_render_spans in (False, True):
        hovered: list[str | None] = []
        viewer = RichTextView()
        viewer.on_url_hover = hovered.append
        try:
            if use_render_spans:
                viewer.render_spans(viewer.parser.parse(doc))
            else:
                viewer.set_rich_text(doc)

            # Pointer-initiated focus must not auto-highlight any link chunk
            viewer._on_pointer_pressed(viewer._pointer_gesture, 1, 10.0, 10.0)
            viewer._on_focus_enter(viewer._focus_controller)
            viewer._on_pointer_stopped(viewer._pointer_gesture)
            assert viewer._focused_link_index == -1
            assert _focused_text(viewer) == ""

            # Keyboard Tab advances to the first link and highlights ONLY that link
            assert (
                viewer._on_key_pressed(viewer._key_controller, Gdk.KEY_Tab, 0, Gdk.ModifierType(0))
                is True
            )
            assert viewer._focused_link_index == 0
            assert _focused_text(viewer) == "First Guide"

            # Tab advances to the second link and highlights ONLY that link
            assert (
                viewer._on_key_pressed(viewer._key_controller, Gdk.KEY_Tab, 0, Gdk.ModifierType(0))
                is True
            )
            assert viewer._focused_link_index == 1
            assert _focused_text(viewer) == "Second Guide"

            # Clicking anywhere clears the active link focus highlight and hover URL
            viewer._on_pointer_pressed(viewer._pointer_gesture, 1, 10.0, 10.0)
            viewer._on_pointer_stopped(viewer._pointer_gesture)
            assert viewer._focused_link_index == -1
            assert _focused_text(viewer) == ""
            assert hovered[-1] is None
        finally:
            viewer.cleanup()


def test_rich_text_badge_links_avoid_underlined_whitespace():
    """Standalone and adjacent image/video links never include leading or trailing spaces."""
    parser = RichTextParser()

    standalone = "[![Release Version](https://example.org/badge.svg)](https://example.org/rel)"
    spans = parser.parse_inline(standalone)
    assert len(spans) == 1
    assert spans[0].text == "[Release Version ↗]"
    assert spans[0].url == "https://example.org/rel"
    assert "link" in spans[0].tags

    adjacent = (
        "[![First](https://example.org/a.svg)](https://example.org/a)"
        "[![Second](https://example.org/b.svg)](https://example.org/b)"
    )
    adj_spans = parser.parse_inline(adjacent)
    assert [(s.text, s.url) for s in adj_spans] == [
        ("[First ↗]", "https://example.org/a"),
        (" ", None),
        ("[Second ↗]", "https://example.org/b"),
    ]

    inline = "See ![Preview](https://example.org/img.png) for details."
    inline_spans = parser.parse_inline(inline)
    assert [(s.text, s.url) for s in inline_spans] == [
        ("See ", None),
        ("[Preview ↗]", "https://example.org/img.png"),
        (" for details.", None),
    ]


def test_spoiler_and_table_markup_sanitizes_nul_characters():
    """Embedded NUL bytes in spoiler titles and table markup are sanitized, not truncated."""
    from gi.repository import Gtk

    from dunamodmanager.gui.components.rich_text_viewer import (
        FormattedSpan,
        SpoilerBlockWidget,
        TableBlockWidget,
        TableData,
    )

    spoiler = SpoilerBlockWidget(title="Alpha\x00Beta & <Gamma>", content="Hidden details")
    try:
        header_lbl = spoiler.get_label_widget()
        assert isinstance(header_lbl, Gtk.Label)
        rendered_title = header_lbl.get_text()
        assert "\x00" not in rendered_title
        assert rendered_title == "Alpha\ufffdBeta & <Gamma>"
    finally:
        spoiler.cleanup()

    span_markup = TableBlockWidget._spans_to_markup(
        [
            FormattedSpan(text="Cell\x00Text & <tag>", tags=set()),
            FormattedSpan(
                text="Link\x00Label",
                tags={"link"},
                url="https://example.org/path\x00tail?a=1&b=2",
            ),
        ]
    )
    assert "\x00" not in span_markup
    assert "Cell\ufffdText &amp; &lt;tag&gt;" in span_markup
    assert 'href="https://example.org/path\ufffdtail?a=1&amp;b=2"' in span_markup
    assert ">Link\ufffdLabel</a>" in span_markup

    table = TableBlockWidget(
        TableData(
            headers=["Header\x00One"],
            rows=[["Body\x00Cell [Ref\x00Link](https://example.org/doc\x00part)"]],
        )
    )
    try:
        scroller = table.get_child()
        viewport = scroller.get_child()
        grid = viewport.get_child() if isinstance(viewport, Gtk.Viewport) else viewport
        header_cell = grid.get_child_at(0, 0)
        body_cell = grid.get_child_at(0, 1)
        header_lbl = header_cell.get_first_child()
        body_lbl = body_cell.get_first_child()
        assert isinstance(header_lbl, Gtk.Label)
        assert isinstance(body_lbl, Gtk.Label)
        assert header_lbl.get_text() == "Header\ufffdOne"
        assert "Body\ufffdCell" in body_lbl.get_text()
        assert "Ref\ufffdLink" in body_lbl.get_text()
        assert "https://example.org/doc\ufffdpart" in body_lbl.get_label()
    finally:
        table.cleanup()


def _write_test_png(path: Path, width: int, height: int) -> Path:
    """Write a minimal valid RGB PNG file of the requested dimensions."""
    import struct
    import zlib

    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_row = b"\x00" + (b"\x40\x80\xc0" * width)
    idat = zlib.compress(raw_row * height, level=1)
    png_bytes = (
        b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")
    )
    path.write_bytes(png_bytes)
    return path


def test_rich_text_images_scale_with_available_width_and_respect_max_bounds(tmp_path: Path):
    """Verify images span narrow scrolled viewports, scale on resize, and cap at max size."""
    from gi.repository import Gtk

    from dunamodmanager.gui.components.rich_text_viewer import (
        DEFAULT_IMAGE_MAX_HEIGHT,
        DEFAULT_IMAGE_MAX_WIDTH,
        ImageBlockWidget,
        RichTextContainer,
    )
    from tests.async_helpers import find_widgets, wait_until

    _write_test_png(tmp_path / "wide.png", 1920, 1080)
    _write_test_png(tmp_path / "tall.png", 300, 1200)
    _write_test_png(tmp_path / "small.png", 200, 120)

    filler = "\n\n".join(
        f"Paragraph {i} with enough text to require vertical scrolling." for i in range(18)
    )
    doc = (
        f"# Visual Guide\n\n{filler}\n\n"
        "![Wide screenshot](wide.png)\n\n"
        "![Tall sidebar](tall.png)\n\n"
        "![Small icon](small.png)\n\n"
        f"{filler}\n"
    )

    def _measure_rendered_sizes(
        viewport_width: int, viewport_height: int
    ) -> dict[str, tuple[int, int]]:
        container = RichTextContainer(render_local_images=True, base_dir=tmp_path)
        container.set_rich_text(doc, markdown=True)
        container.set_size_request(viewport_width, viewport_height)
        window = Gtk.Window.new()
        window.set_resizable(False)
        window.set_default_size(viewport_width, viewport_height)
        window.set_child(container)
        try:
            Gtk.Widget.set_visible(window, True)
            blocks = find_widgets(container.content_box, ImageBlockWidget)
            assert len(blocks) == 3
            wait_until(
                lambda: all(b._picture is not None and b._picture.get_width() > 0 for b in blocks)
            )
            return {
                b._image_path.name: (b._picture.get_width(), b._picture.get_height())
                for b in blocks
                if b._picture is not None
            }
        finally:
            container.cleanup()
            window.destroy()

    # Small scrolling window: large image spans available width instead of collapsing to 0
    narrow = _measure_rendered_sizes(400, 320)
    assert narrow["wide.png"][0] == 400
    assert narrow["wide.png"][1] == 225
    assert narrow["small.png"] == (200, 120)
    assert narrow["tall.png"][1] == DEFAULT_IMAGE_MAX_HEIGHT
    assert narrow["tall.png"][0] == round(300 * DEFAULT_IMAGE_MAX_HEIGHT / 1200)

    # Wide window: large image caps at max bounds instead of stretching across full width,
    # and small image is never upscaled beyond its native resolution
    wide = _measure_rendered_sizes(1500, 800)
    assert wide["wide.png"][0] == DEFAULT_IMAGE_MAX_WIDTH
    assert wide["wide.png"][1] == round(DEFAULT_IMAGE_MAX_WIDTH * 1080 / 1920)
    assert wide["small.png"] == (200, 120)
    assert wide["tall.png"][1] == DEFAULT_IMAGE_MAX_HEIGHT

    # Dynamic resize via Gtk.Paned rescales the rendered image live
    container = RichTextContainer(render_local_images=True, base_dir=tmp_path)
    container.set_rich_text(f"{filler}\n\n![Wide screenshot](wide.png)\n\n{filler}", markdown=True)
    sidebar = Gtk.Box()
    paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
    paned.set_start_child(sidebar)
    paned.set_end_child(container)
    paned.set_size_request(1200, 500)
    paned.set_position(200)
    window = Gtk.Window.new()
    window.set_resizable(False)
    window.set_default_size(1200, 500)
    window.set_child(paned)
    try:
        Gtk.Widget.set_visible(window, True)
        [block] = find_widgets(container.content_box, ImageBlockWidget)
        assert block._picture is not None
        wait_until(lambda: block._picture.get_width() == DEFAULT_IMAGE_MAX_WIDTH)
        wide_w, wide_h = block._picture.get_width(), block._picture.get_height()

        paned.set_position(750)
        wait_until(lambda: block._picture.get_width() < wide_w)
        shrunk_w, shrunk_h = block._picture.get_width(), block._picture.get_height()
        assert 400 <= shrunk_w <= 460
        assert shrunk_h == round(shrunk_w * 1080 / 1920)
        assert shrunk_h < wide_h
    finally:
        container.cleanup()
        window.destroy()


def test_image_block_double_click_and_keyboard_open_full_image(tmp_path: Path):
    """Verify unlinked images open via desktop viewer on double-click and keyboard activation."""
    from gi.repository import Gdk, Gtk

    from dunamodmanager.core.i18n import translate
    from dunamodmanager.gui.components.rich_text_viewer import ImageBlockWidget

    valid_img = _write_test_png(tmp_path / "preview.png", 640, 360)
    widget = ImageBlockWidget(valid_img, alt_text="Preview diagram")
    try:
        picture = widget._picture
        assert picture is not None
        from tests.async_helpers import wait_until

        wait_until(lambda: picture.get_paintable() is not None)
        assert picture.get_tooltip_text() == translate(
            "ui.common.rich_text.double_click_image_tooltip"
        )
        assert picture.get_focusable() is True

        controllers = picture.observe_controllers()
        gestures = [
            controllers.get_item(i)
            for i in range(controllers.get_n_items())
            if isinstance(controllers.get_item(i), Gtk.GestureClick)
        ]
        assert len(gestures) == 1

        with patch("dunamodmanager.gui.utils.desktop.subprocess.Popen") as launch:
            # Single click does not open the image
            gestures[0].emit("pressed", 1, 10.0, 10.0)
            launch.assert_not_called()

            # Double click opens the image file via desktop launcher
            gestures[0].emit("pressed", 2, 10.0, 10.0)
            launch.assert_called_once_with(["xdg-open", str(valid_img)])

        with patch("dunamodmanager.gui.utils.desktop.subprocess.Popen") as launch:
            # Modified Enter is ignored; plain Return activates image open
            assert (
                widget._on_key_pressed(
                    widget._key_controller,
                    Gdk.KEY_Return,
                    0,
                    Gdk.ModifierType.CONTROL_MASK,
                )
                is False
            )
            launch.assert_not_called()

            assert (
                widget._on_key_pressed(
                    widget._key_controller, Gdk.KEY_Return, 0, Gdk.ModifierType(0)
                )
                is True
            )
            launch.assert_called_once_with(["xdg-open", str(valid_img)])
    finally:
        widget.cleanup()

    # Post-cleanup activation is a safe no-op
    with patch("dunamodmanager.gui.utils.desktop.subprocess.Popen") as launch:
        widget._open_image()
        launch.assert_not_called()

    # Missing or corrupt images measure as 0x0 and never launch xdg-open
    corrupt_img = tmp_path / "corrupt.png"
    corrupt_img.write_bytes(b"\x89PNG\r\n\x1a\n")
    for broken_path in (tmp_path / "missing.png", corrupt_img):
        broken_widget = ImageBlockWidget(broken_path, alt_text="Broken")
        try:
            assert broken_widget._picture is not None
            assert broken_widget._picture.get_paintable() is None
            assert broken_widget._picture.measure(Gtk.Orientation.HORIZONTAL, -1)[:2] == (0, 0)
            assert broken_widget._picture.measure(Gtk.Orientation.VERTICAL, 500)[:2] == (0, 0)
            with patch("dunamodmanager.gui.utils.desktop.subprocess.Popen") as launch:
                broken_widget._open_image()
                launch.assert_not_called()
        finally:
            broken_widget.cleanup()


def test_image_block_widgets_reclaimed_after_cleanup_and_window_destroy(tmp_path: Path):
    """Verify both unlinked and linked ImageBlockWidget instances are GC-reclaimed."""
    import weakref

    from gi.repository import Gtk

    from dunamodmanager.gui.components.rich_text_viewer import ImageBlockWidget, RichTextContainer

    _write_test_png(tmp_path / "gc_test.png", 320, 180)

    def _build_and_destroy_without_explicit_cleanup():
        window = Gtk.Window.new()
        try:
            container = RichTextContainer(render_local_images=True, base_dir=tmp_path)
            window.set_child(container)
            container.set_rich_text(
                "![Unlinked](gc_test.png)\n\n[![Linked](gc_test.png)](https://example.org/doc)",
                markdown=True,
            )
            blocks = [
                w for w in _descendants(container.content_box) if isinstance(w, ImageBlockWidget)
            ]
            assert len(blocks) == 2
            return tuple(weakref.ref(b) for b in blocks) + (weakref.ref(container),)
        finally:
            window.destroy()

    refs = _build_and_destroy_without_explicit_cleanup()
    reclaim_weakrefs(*refs)
    assert all(ref() is None for ref in refs)


def test_single_line_overflowing_code_block_reserves_hscrollbar_space() -> None:
    """A non-overlay horizontal scrollbar adds height above itself instead of hiding text."""
    from gi.repository import Adw, Gtk

    from dunamodmanager.gui.components.rich_text_viewer import CodeBlockWidget
    from tests.async_helpers import wait_until

    win = Adw.ApplicationWindow(default_width=320, default_height=300)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    long_cb = CodeBlockWidget("long_command_token " * 12)
    short_cb = CodeBlockWidget("ok")
    box.append(long_cb)
    box.append(short_cb)
    win.set_content(box)
    try:
        Gtk.Widget.set_visible(win, True)
        long_scroll = long_cb.get_child()
        short_scroll = short_cb.get_child()
        assert isinstance(long_scroll, Gtk.ScrolledWindow)
        assert isinstance(short_scroll, Gtk.ScrolledWindow)
        assert long_scroll.get_overlay_scrolling() is False

        hbar = long_scroll.get_hscrollbar()
        wait_until(
            lambda: (
                win.get_mapped()
                and hbar.get_mapped()
                and long_scroll.get_hadjustment().get_page_size() > 0
                and long_scroll.get_hadjustment().get_upper()
                > long_scroll.get_hadjustment().get_page_size()
            )
        )

        width = long_scroll.get_width() or 320
        h_min, h_nat, _, _ = hbar.measure(Gtk.Orientation.VERTICAL, -1)
        l_min, l_nat, _, _ = long_scroll.measure(Gtk.Orientation.VERTICAL, width)
        s_min, s_nat, _, _ = short_scroll.measure(Gtk.Orientation.VERTICAL, width)
        assert h_nat > 0
        assert l_min >= s_min + h_min
        assert l_nat >= s_nat + h_nat
    finally:
        win.destroy()


def test_rich_text_parser_stacked_inline_tags_avoid_backtracking_and_preserve_non_inline_tags() -> (
    None
):
    """Stacked inline tag normalization stays linear on repeated tags without over-matching."""
    parser = RichTextParser()

    # Valid stacked opening and closing inline tags hoist newlines outside the tag run.
    assert parser.normalize("Title[b][sub]\n\nBody\n  [/sub][/b]End") == (
        "Title\n[b][sub]Body[/sub][/b]\nEnd"
    )
    assert parser.normalize("Intro[strike=1]  \nLine[/strike]") == (
        "Intro\n[strike=1]Line[/strike]"
    )

    # Non-inline tags sharing prefixes ([img], [style=...]) and multiline attrs are not hoisted.
    assert parser.normalize("See [img]\nhttps://example.com/a.png[/img]") == (
        "See [img]\nhttps://example.com/a.png[/img]"
    )
    assert parser.normalize("See [style=1]\nText") == "See [style=1]\nText"
    assert parser.normalize("Intro[b\nfoo]\nbar") == "Intro[b\nfoo]\nbar"

    # Adversarial repeated [sub], unclosed [b=/[b , and newline runs avoid backtracking stalls.
    repeated_sub = "[sub]" * 500 + "tail"
    assert parser.normalize(repeated_sub) == repeated_sub

    repeated_unclosed_eq = "[b=" * 5000 + "tail"
    assert parser.normalize(repeated_unclosed_eq) == repeated_unclosed_eq

    repeated_unclosed_space = "[b " * 5000 + "tail"
    assert parser.normalize(repeated_unclosed_space) == repeated_unclosed_space

    repeated_newlines = "head" + ("\n " * 500) + "tail"
    assert parser.normalize(repeated_newlines) == "head\n\n tail"
