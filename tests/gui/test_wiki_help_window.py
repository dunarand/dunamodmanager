"""Unit tests for WikiHelpWindow."""

from pathlib import Path

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk  # noqa: E402

from dunamodmanager.core.services.wiki_docs_service import WikiDocsService  # noqa: E402
from dunamodmanager.gui import symbolic_icons as icons  # noqa: E402
from dunamodmanager.gui.wiki_help_window import WikiHelpWindow, WikiTopicRow  # noqa: E402
from dunamodmanager.gui.wiki_icons import (  # noqa: E402
    DEFAULT_WIKI_TOPIC_ICON,
    WIKI_TOPIC_ICONS,
    get_wiki_topic_icon_name,
)


@pytest.fixture(autouse=True)
def immediate_wiki_dispatch(monkeypatch):
    def dispatch(task, on_success, on_error=None):
        try:
            result = task()
        except Exception as exc:
            if on_error:
                on_error(exc)
        else:
            on_success(result)

    monkeypatch.setattr("dunamodmanager.gui.wiki_help_window.run_in_background", dispatch)


def test_wiki_help_window_initialization(tmp_path: Path):
    """Verify WikiHelpWindow creates toolbar, sidebar, and loads initial doc."""
    wiki_dir = tmp_path / "wiki"
    wiki_dir.mkdir()
    (wiki_dir / "Home.md").write_text(
        "# Home Page\n\n- Welcome to\n  the help guide.", encoding="utf-8"
    )
    (wiki_dir / "_Sidebar.md").write_text("### 🚀 Start\n* [Home](Home.md)\n", encoding="utf-8")

    win = WikiHelpWindow(wiki_dir=wiki_dir, initial_file="Home.md")
    try:
        assert win.wiki_dir == wiki_dir
        assert win.current_doc_path == (wiki_dir / "Home.md").resolve()
        assert win.title_widget.get_title() == "Home"
        assert not win.btn_back.get_sensitive()
        assert not win.btn_forward.get_sensitive()

        document = win.rich_container.content_box.get_first_child()
        assert isinstance(document, Gtk.TextView)
        buffer = document.get_buffer()
        assert "• Welcome to the help guide." in buffer.get_text(*buffer.get_bounds(), False)

        # Check topic row created in sidebar
        child = win.topic_list.get_first_child()
        rows = []
        while child:
            rows.append(child)
            child = child.get_next_sibling()

        topic_rows = [r for r in rows if isinstance(r, WikiTopicRow)]
        assert len(topic_rows) == 1
        assert topic_rows[0].topic.title == "Home"
    finally:
        win.destroy()
        WikiHelpWindow._instance = None


def test_wiki_help_window_navigation_history(tmp_path: Path):
    """Verify back and forward history tracking when navigating between docs."""
    wiki_dir = tmp_path / "wiki"
    wiki_dir.mkdir()
    doc_a = wiki_dir / "PageA.md"
    doc_a.write_text("# Page A", encoding="utf-8")
    doc_b = wiki_dir / "PageB.md"
    doc_b.write_text("# Page B", encoding="utf-8")
    doc_c = wiki_dir / "PageC.md"
    doc_c.write_text("# Page C", encoding="utf-8")

    win = WikiHelpWindow(wiki_dir=wiki_dir, initial_file="PageA.md")
    try:
        assert win.current_doc_path == doc_a.resolve()
        assert not win.btn_back.get_sensitive()

        # Navigate to B
        win.load_document(doc_b, push_history=True)
        assert win.current_doc_path == doc_b.resolve()
        assert win.btn_back.get_sensitive()
        assert not win.btn_forward.get_sensitive()

        # Navigate to C
        win.load_document(doc_c, push_history=True)
        assert win.current_doc_path == doc_c.resolve()
        assert win.btn_back.get_sensitive()

        # Go back to B
        win._on_back_clicked(win.btn_back)
        assert win.current_doc_path == doc_b.resolve()
        assert win.btn_back.get_sensitive()
        assert win.btn_forward.get_sensitive()

        win.refresh_language()
        assert win.current_doc_path == doc_b.resolve()
        assert win.btn_forward.get_sensitive()

        # Go back to A
        win._on_back_clicked(win.btn_back)
        assert win.current_doc_path == doc_a.resolve()
        assert not win.btn_back.get_sensitive()
        assert win.btn_forward.get_sensitive()

        # Go forward to B
        win._on_forward_clicked(win.btn_forward)
        assert win.current_doc_path == doc_b.resolve()
        assert win.btn_back.get_sensitive()
    finally:
        win.destroy()
        WikiHelpWindow._instance = None


def test_wiki_help_window_link_click_handling(tmp_path: Path):
    """Verify internal doc links are intercepted while external links delegate to browser."""
    wiki_dir = tmp_path / "wiki"
    wiki_dir.mkdir()
    doc_1 = wiki_dir / "Doc1.md"
    doc_1.write_text("# Doc 1", encoding="utf-8")
    doc_2 = wiki_dir / "Doc2.md"
    doc_2.write_text("# Doc 2", encoding="utf-8")

    win = WikiHelpWindow(wiki_dir=wiki_dir, initial_file="Doc1.md")
    try:
        # 1. Internal link to Doc2.md -> handled internally
        handled = win._on_doc_link_clicked("Doc2.md")
        assert handled is True
        assert win.current_doc_path == doc_2.resolve()

        # 2. In-document anchor -> handled internally
        anchor_handled = win._on_doc_link_clicked("#prerequisites")
        assert anchor_handled is True

        # 3. External HTTP URL -> returns False so open_url is invoked
        ext_handled = win._on_doc_link_clicked("https://nexusmods.com")
        assert ext_handled is False
    finally:
        win.destroy()
        WikiHelpWindow._instance = None


def test_wiki_help_window_search_filtering(tmp_path: Path):
    """Verify search filter hides non-matching topic rows."""
    wiki_dir = tmp_path / "wiki"
    wiki_dir.mkdir()
    (wiki_dir / "Home.md").write_text("# Home", encoding="utf-8")
    (wiki_dir / "CLI-Reference.md").write_text("# CLI", encoding="utf-8")
    (wiki_dir / "_Sidebar.md").write_text(
        "### Section\n* [Home](Home.md)\n* [CLI Reference](CLI-Reference.md)\n",
        encoding="utf-8",
    )

    win = WikiHelpWindow(wiki_dir=wiki_dir, initial_file="Home.md")
    try:
        entry = Gtk.SearchEntry()
        entry.set_text("CLI")
        win._on_search_changed(entry)
        assert win._search_filter_text == "cli"
    finally:
        win.destroy()
        WikiHelpWindow._instance = None


def test_wiki_help_window_singleton_open(tmp_path: Path):
    """Verify WikiHelpWindow.open maintains a singleton instance."""
    wiki_dir = tmp_path / "wiki"
    wiki_dir.mkdir()
    (wiki_dir / "Home.md").write_text("# Home", encoding="utf-8")

    win1 = WikiHelpWindow.open(wiki_dir=wiki_dir, initial_file="Home.md")
    win2 = WikiHelpWindow.open(wiki_dir=wiki_dir)
    try:
        assert win1 is win2
    finally:
        win1.destroy()
        WikiHelpWindow._instance = None


def test_closed_window_ignores_pending_document(monkeypatch, tmp_path: Path):
    jobs = []
    monkeypatch.setattr(
        "dunamodmanager.gui.wiki_help_window.run_in_background",
        lambda task, success, error=None: jobs.append((task, success)),
    )
    (tmp_path / "Home.md").write_text("# Home", encoding="utf-8")
    win = WikiHelpWindow(wiki_dir=tmp_path)
    assert len(jobs) == 2
    task, success = jobs[-1]
    content = task()
    win._on_close_request(win)
    success(content)
    assert win.current_doc_path is None
    win.destroy()


def test_wiki_topic_icons_cover_sidebar_and_fallback(tmp_path: Path):
    """Verify per-topic icon resolution, fallback behavior, and sidebar coverage."""
    assert get_wiki_topic_icon_name("Home.md") == icons.BRAND
    assert get_wiki_topic_icon_name("home") == icons.BRAND
    assert get_wiki_topic_icon_name("docs/wiki/CLI-Reference.md") == icons.TERMINAL
    assert get_wiki_topic_icon_name("Unknown-Custom-Page.md") == DEFAULT_WIKI_TOPIC_ICON

    wiki_dir = WikiDocsService.resolve_wiki_dir()
    assert wiki_dir is not None
    categories = WikiDocsService.parse_sidebar(wiki_dir)
    sidebar_files = [topic.filename for cat in categories for topic in cat.topics]
    assert sidebar_files
    for filename in sidebar_files:
        assert filename in WIKI_TOPIC_ICONS, f"Missing wiki icon mapping for {filename}"

    custom_wiki = tmp_path / "wiki"
    custom_wiki.mkdir()
    (custom_wiki / "Home.md").write_text("# Home", encoding="utf-8")
    (custom_wiki / "Custom-Page.md").write_text("# Custom", encoding="utf-8")
    (custom_wiki / "_Sidebar.md").write_text(
        "### Guides\n* [Home](Home.md)\n* [Custom](Custom-Page.md)\n",
        encoding="utf-8",
    )

    win = WikiHelpWindow(wiki_dir=custom_wiki, initial_file="Home.md")
    try:
        topic_rows: list[WikiTopicRow] = []
        child = win.topic_list.get_first_child()
        while child:
            if isinstance(child, WikiTopicRow):
                topic_rows.append(child)
            child = child.get_next_sibling()

        row_icons = {}
        for row in topic_rows:
            box = row.get_child()
            assert isinstance(box, Gtk.Box)
            first_widget = box.get_first_child()
            assert isinstance(first_widget, Gtk.Image)
            row_icons[row.topic.filename] = first_widget.get_icon_name()

        assert row_icons == {
            "Home.md": icons.BRAND,
            "Custom-Page.md": DEFAULT_WIKI_TOPIC_ICON,
        }
    finally:
        win.destroy()
        WikiHelpWindow._instance = None


def test_wiki_help_window_places_scrollbar_flush_with_content_edge(tmp_path: Path) -> None:
    """The document scroller spans the full content pane while text stays inset inside it."""
    from tests.async_helpers import wait_until

    custom_wiki = tmp_path / "wiki"
    custom_wiki.mkdir()
    (custom_wiki / "Home.md").write_text("# Home\n\nBody text.", encoding="utf-8")
    (custom_wiki / "_Sidebar.md").write_text("### Guides\n* [Home](Home.md)\n", encoding="utf-8")

    win = WikiHelpWindow(wiki_dir=custom_wiki, initial_file="Home.md")
    try:
        win.rich_container.set_rich_text("# Home\n\nBody text.", markdown=True)
        win.set_default_size(900, 600)
        Gtk.Widget.set_visible(win, True)
        scroller = win.rich_container.get_child()
        assert isinstance(scroller, Gtk.ScrolledWindow)
        wait_until(
            lambda: (
                win.get_mapped() and win.rich_container.get_width() > 0 and scroller.get_width() > 0
            )
        )

        ok_s, s_bounds = scroller.compute_bounds(win.rich_container)
        ok_c, c_bounds = win.rich_container.content_box.compute_bounds(win.rich_container)
        assert ok_s and ok_c
        assert s_bounds.origin.x == 0
        assert s_bounds.origin.y == 0
        assert s_bounds.size.width == win.rich_container.get_width()
        assert c_bounds.origin.x > s_bounds.origin.x
        assert (c_bounds.origin.x + c_bounds.size.width) < (s_bounds.origin.x + s_bounds.size.width)
    finally:
        win.destroy()
        WikiHelpWindow._instance = None


def test_wiki_help_window_localized_navigation_banners_and_language_switch(
    tmp_path: Path, monkeypatch
) -> None:
    """Verify mixed-language navigation, bilingual search, banners, and locale switching."""
    import json

    from dunamodmanager.core import i18n

    wiki_dir = tmp_path / "wiki"
    wiki_dir.mkdir()
    home = wiki_dir / "Home.md"
    home.write_text("# Home\n\nEnglish home.", encoding="utf-8")
    guide = wiki_dir / "Guide.md"
    guide.write_text("# Guide\n\nEnglish guide.", encoding="utf-8")
    outdated = wiki_dir / "Outdated.md"
    outdated.write_text("# Outdated\n\nNew English text.", encoding="utf-8")
    (wiki_dir / "_Sidebar.md").write_text(
        "### Start Here\n- [Home](Home.md)\n- [Guide](Guide.md)\n- [Outdated](Outdated.md)\n",
        encoding="utf-8",
    )

    de_dir = wiki_dir / "locales" / "de-DE"
    de_dir.mkdir(parents=True)
    (de_dir / "navigation.json").write_text(
        json.dumps(
            {
                "categories": {"start_here": "Hier starten"},
                "pages": {"Home": "Startseite", "Outdated": "Veraltete Seite"},
            }
        ),
        encoding="utf-8",
    )
    (de_dir / "Home.md").write_text(
        "# Startseite\n\nDeutsche Startseite. [Guide](Guide.md)", encoding="utf-8"
    )
    (de_dir / "Outdated.md").write_text("# Veraltet\n\nAlter deutscher Text.", encoding="utf-8")
    (de_dir / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "locale": "de-DE",
                "pages": {
                    "Home": {"english_sha256": WikiDocsService.english_digest(home)},
                    "Outdated": {"english_sha256": "0" * 64},
                },
            }
        ),
        encoding="utf-8",
    )

    active_locale = {"value": "de-DE"}
    monkeypatch.setattr(
        "dunamodmanager.gui.wiki_help_window.get_locale", lambda: active_locale["value"]
    )
    monkeypatch.setattr(i18n, "get_locale", lambda: active_locale["value"])

    win = WikiHelpWindow(wiki_dir=wiki_dir, initial_file="Home.md")
    try:
        # 1. Current translated page: no banner, canonical page ID preserved
        assert win.current_page_id == "Home"
        assert win.current_resolved_page is not None
        assert win.current_resolved_page.status == "current"
        assert not win.status_banner.get_revealed()

        # 2. Bilingual search matches both German and English titles
        topic_rows: list[WikiTopicRow] = []
        child = win.topic_list.get_first_child()
        while child:
            if isinstance(child, WikiTopicRow):
                topic_rows.append(child)
            child = child.get_next_sibling()
        home_row = next(r for r in topic_rows if r.topic.page_id == "Home")
        win._search_filter_text = "startseite"
        assert win._filter_topic_row(home_row) is True
        win._search_filter_text = "home"
        assert win._filter_topic_row(home_row) is True
        win._search_filter_text = ""

        # 3. Navigate via internal link to untranslated Guide.md -> fallback banner
        assert win._on_doc_link_clicked("Guide.md") is True
        assert win.current_page_id == "Guide"
        assert win.current_resolved_page is not None
        assert win.current_resolved_page.status == "fallback"
        assert win.status_banner.get_revealed()

        # 4. Navigate to Outdated.md -> outdated banner with "Open English" action
        win.load_topic_by_filename("Outdated.md")
        assert win.current_page_id == "Outdated"
        assert win.current_resolved_page is not None
        assert win.current_resolved_page.status == "outdated"
        assert win.status_banner.get_revealed()
        assert win.status_banner.get_button_label()

        # Click "Open English" -> switches to English content while keeping canonical page ID
        win._on_status_banner_action(win.status_banner)
        assert win.current_page_id == "Outdated"
        assert win.current_resolved_page is not None
        assert win.current_resolved_page.resolved_locale == "en-US"
        assert "New English text." in win.current_resolved_page.content

        # 5. Switch language back to en-US -> preserves page position, hides banner
        active_locale["value"] = "en-US"
        win.refresh_language()
        assert win.current_page_id == "Outdated"
        assert win.current_doc_path == outdated.resolve()
        assert win.current_resolved_page is not None
        assert win.current_resolved_page.status == "english"
        assert not win.status_banner.get_revealed()
    finally:
        win.destroy()
        WikiHelpWindow._instance = None


def test_wiki_fragment_links_move_viewport_and_hide_identifiers(tmp_path: Path):
    from tests.async_helpers import wait_until

    (tmp_path / "Home.md").write_text("# Home")
    (tmp_path / "Page.md").write_text(
        "# Start\n\n" + "Long paragraph.\n\n" * 90 + "## Section {#stable}\n\nBody."
    )
    win = WikiHelpWindow(wiki_dir=tmp_path)
    try:
        Gtk.Widget.set_visible(win, True)
        assert win._on_doc_link_clicked("Page.md#stable")
        assert win.current_resolved_page.anchor == "stable"
        adjustment = win.rich_container.get_child().get_vadjustment()
        wait_until(lambda: adjustment.get_value() > 0)
        section = win.rich_container.content_box.get_last_child().get_buffer()
        content = section.get_text(*section.get_bounds(), False)
        assert "Section" in content and "{#stable}" not in content
        assert win._on_doc_link_clicked("#start")
        wait_until(lambda: adjustment.get_value() == 0)
        assert not win.rich_container.scroll_to_anchor("missing")
    finally:
        win.destroy()


def test_document_before_sidebar_and_failed_navigation(tmp_path, monkeypatch):
    jobs = []
    monkeypatch.setattr(
        "dunamodmanager.gui.wiki_help_window.run_in_background",
        lambda task, success, error: jobs.append((task, success, error)),
    )
    (tmp_path / "Home.md").write_text("# Home")
    (tmp_path / "_Sidebar.md").write_text("### Guides\n* [Start here](Home.md)\n")
    roots = []
    monkeypatch.setattr(WikiDocsService, "resolve_wiki_dir", lambda: roots.append(True) or tmp_path)
    win = WikiHelpWindow()
    try:
        assert not roots
        for index in (1, 0):
            task, success, _ = jobs.pop(index)
            success(task())
        assert win.title_widget.get_title() == "Start here"
        assert win.topic_list.get_selected_row().topic.page_id == "Home"
        assert not jobs
        win.load_topic_by_filename("Other.md")
        _, _, error = jobs.pop()
        error(PermissionError("denied"))
        win.refresh_language()
        task, success, _ = jobs.pop()
        success(task())
        assert win.current_resolved_page.page_id == "Home"
    finally:
        win.destroy()
