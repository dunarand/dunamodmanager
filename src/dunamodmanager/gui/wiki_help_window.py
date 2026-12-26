"""In-app documentation and wiki viewer for GTK 4 / Libadwaita.

Provides an interactive reader for local wiki documentation (`docs/wiki/`),
featuring a categorized sidebar parsed from `_Sidebar.md`, real-time search filtering,
local image rendering, internal documentation navigation with history, and external link handling.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Pango", "1.0")
from gi.repository import Adw, Gtk, Pango

from dunamodmanager.core.i18n import get_locale, translate
from dunamodmanager.core.i18n.manager import DEFAULT_LOCALE
from dunamodmanager.core.services.wiki_docs_service import (
    ResolvedWikiPage,
    WikiCategory,
    WikiDocsService,
    WikiTopic,
)
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.components.rich_text_parser import FormattedSpan, RichTextParser
from dunamodmanager.gui.components.rich_text_viewer import RichTextContainer
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.desktop import open_url
from dunamodmanager.gui.utils.keybindings import bind_escape_to_close
from dunamodmanager.gui.utils.markup import safe_markup_escape
from dunamodmanager.gui.utils.paned_touch import configure_touch_safe_paned
from dunamodmanager.gui.utils.window_sizing import set_clamped_default_size
from dunamodmanager.gui.wiki_icons import get_wiki_topic_icon_name

logger = logging.getLogger(__name__)


class WikiTopicRow(Gtk.ListBoxRow):
    """List box row representing a documentation topic."""

    def __init__(self, topic: WikiTopic, category_title: str) -> None:
        super().__init__()
        self.topic = topic
        self.category_title = category_title
        self.add_css_class("wiki-topic-row")

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        box.set_margin_start(10)
        box.set_margin_end(10)
        box.set_margin_top(6)
        box.set_margin_bottom(6)

        icon = icons.create_symbolic_icon(get_wiki_topic_icon_name(topic.filename))
        icon.add_css_class("dim-label")
        box.append(icon)

        lbl = Gtk.Label(label=topic.title)
        lbl.set_xalign(0.0)
        lbl.set_hexpand(True)
        lbl.set_ellipsize(Pango.EllipsizeMode.END)
        box.append(lbl)

        self.set_child(box)


class WikiCategoryHeaderRow(Gtk.ListBoxRow):
    """Non-selectable header row for a wiki category."""

    def __init__(self, category: WikiCategory) -> None:
        super().__init__()
        self.category = category
        self.set_selectable(False)
        self.set_activatable(False)
        self.add_css_class("wiki-category-header-row")

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        box.set_margin_start(8)
        box.set_margin_end(8)
        box.set_margin_top(12)
        box.set_margin_bottom(4)

        lbl = Gtk.Label()
        esc_title = safe_markup_escape(category.title.upper())
        lbl.set_markup(f"<b><span size='smaller' foreground='#888888'>{esc_title}</span></b>")
        lbl.set_xalign(0.0)
        lbl.set_hexpand(True)
        box.append(lbl)

        self.set_child(box)


class WikiHelpWindow(Adw.Window):
    """In-app documentation window displaying categorized docs from docs/wiki/."""

    _instance: WikiHelpWindow | None = None

    @classmethod
    def open(
        cls,
        transient_for: Gtk.Window | None = None,
        initial_file: str | None = None,
        wiki_dir: Path | None = None,
        **kwargs: Any,
    ) -> WikiHelpWindow:
        """Open or focus the singleton WikiHelpWindow instance."""
        if cls._instance is not None:
            inst = cls._instance
            if transient_for:
                inst.set_transient_for(transient_for)
            if initial_file:
                inst.load_topic_by_filename(initial_file)
            inst.present()
            return inst

        win = cls(
            transient_for=transient_for,
            initial_file=initial_file,
            wiki_dir=wiki_dir,
            **kwargs,
        )
        win.present()
        return win

    def __init__(
        self,
        transient_for: Gtk.Window | None = None,
        initial_file: str | None = None,
        wiki_dir: Path | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(transient_for=transient_for, **kwargs)
        WikiHelpWindow._instance = self

        self.wiki_dir = wiki_dir
        self.current_doc_path: Path | None = None
        self.current_page_id: str | None = None
        self.current_resolved_page: ResolvedWikiPage | None = None
        self._force_english: bool = False
        self._history: list[Path] = []
        self._history_index: int = -1
        self._is_navigating_history: bool = False
        self._search_filter_text: str = ""
        self._categories: list[WikiCategory] = []
        self._closed = False
        self._document_generation = 0
        self._sidebar_generation = 0
        self._pending_page: tuple[Path | str, bool, bool] | None = None

        self.set_title(translate("ui.wiki.window_title"))
        set_clamped_default_size(
            self,
            960,
            680,
            parent=transient_for if isinstance(transient_for, Gtk.Window) else None,
            min_width=680,
            min_height=480,
        )
        self.set_size_request(680, 480)
        bind_escape_to_close(self)
        self.connect("close-request", self._on_close_request)
        self.connect("destroy", self._on_destroy)

        self._build_ui()
        self._load_wiki_sidebar()

        target_file = initial_file or "Home.md"
        self.load_topic_by_filename(target_file)

    def _on_close_request(self, _win: Any) -> bool:
        self._cleanup()
        return False

    def destroy(self) -> None:
        self._cleanup()
        super().destroy()

    def _on_destroy(self, *_args: Any) -> None:
        self._cleanup()

    def _cleanup(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.topic_list.disconnect(self._selection_handler)
        self._document_generation += 1
        self._pending_page = None
        self.rich_container.cleanup()
        if WikiHelpWindow._instance is self:
            WikiHelpWindow._instance = None

    def _build_ui(self) -> None:
        """Constructs toolbar, headerbar, sidebar and viewer pane."""
        toolbar_view = Adw.ToolbarView()
        self.set_content(toolbar_view)

        # ── HeaderBar ────────────────────────────────────────────────────────
        header = Adw.HeaderBar()
        header.set_show_end_title_buttons(True)
        toolbar_view.add_top_bar(header)

        # Back & Forward navigation buttons
        nav_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        nav_box.add_css_class("linked")

        self.btn_back = Gtk.Button(icon_name=icons.BACK)
        back_label = translate("ui.wiki.back_tooltip")
        self.btn_back.set_tooltip_text(back_label)
        self.btn_back.update_property([Gtk.AccessibleProperty.LABEL], [back_label])
        self.btn_back.set_sensitive(False)
        self.btn_back.connect("clicked", self._on_back_clicked)
        nav_box.append(self.btn_back)

        self.btn_forward = Gtk.Button(icon_name=icons.CONTINUE)
        forward_label = translate("ui.wiki.forward_tooltip")
        self.btn_forward.set_tooltip_text(forward_label)
        self.btn_forward.update_property([Gtk.AccessibleProperty.LABEL], [forward_label])
        self.btn_forward.set_sensitive(False)
        self.btn_forward.connect("clicked", self._on_forward_clicked)
        nav_box.append(self.btn_forward)

        header.pack_start(nav_box)

        self.title_widget = Adw.WindowTitle(
            title=translate("ui.wiki.window_title"),
            subtitle=translate("ui.navigation.window_title"),
        )
        header.set_title_widget(self.title_widget)

        # Open in external browser action button
        self.btn_browser = icons.create_symbolic_button(
            icons.OPEN_IN_BROWSER,
            tooltip_text=translate("ui.wiki.open_in_browser_tooltip"),
        )
        self.btn_browser.connect("clicked", self._on_open_in_browser_clicked)
        header.pack_end(self.btn_browser)

        # ── Main Two-Pane Paned Layout ───────────────────────────────────────
        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        configure_touch_safe_paned(paned)
        paned.set_shrink_start_child(False)
        paned.set_resize_start_child(False)
        paned.set_shrink_end_child(True)
        paned.set_resize_end_child(True)
        paned.set_position(280)
        toolbar_view.set_content(paned)

        # ── Left Navigation Sidebar ──────────────────────────────────────────
        sidebar_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        sidebar_box.set_size_request(240, -1)
        sidebar_box.add_css_class("sidebar")
        paned.set_start_child(sidebar_box)

        # Quick Search
        self.search_entry = Gtk.SearchEntry()
        self.search_entry.set_placeholder_text(translate("ui.wiki.search_placeholder"))
        self.search_entry.set_margin_start(8)
        self.search_entry.set_margin_end(8)
        self.search_entry.set_margin_top(8)
        self.search_entry.set_margin_bottom(4)
        self.search_entry.connect("search-changed", self._on_search_changed)
        sidebar_box.append(self.search_entry)

        # Topics List
        sidebar_scroller = Gtk.ScrolledWindow()
        sidebar_scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        sidebar_scroller.set_vexpand(True)
        sidebar_scroller.set_hexpand(True)

        self.topic_list = Gtk.ListBox()
        self.topic_list.add_css_class("navigation-sidebar")
        self.topic_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.topic_list.set_filter_func(self._filter_topic_row)
        self._selection_handler = self.topic_list.connect("row-selected", self._on_topic_selected)
        sidebar_scroller.set_child(self.topic_list)
        sidebar_box.append(sidebar_scroller)

        # ── Right Content Area ───────────────────────────────────────────────
        content_column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        content_column.set_hexpand(True)
        content_column.set_vexpand(True)

        self.status_banner = Adw.Banner()
        self.status_banner.set_revealed(False)
        self.status_banner.connect("button-clicked", self._on_status_banner_action)
        content_column.append(self.status_banner)

        self.rich_container = RichTextContainer(
            render_local_images=True,
            base_dir=self.wiki_dir,
            on_link_clicked=self._on_doc_link_clicked,
        )
        # Keep padding inside the scrollable content so the window scrollbar sits at the outer edge.
        self.rich_container.content_box.set_margin_start(24)
        self.rich_container.content_box.set_margin_end(24)
        self.rich_container.content_box.set_margin_top(16)
        self.rich_container.content_box.set_margin_bottom(24)
        self.rich_container.set_hexpand(True)
        self.rich_container.set_vexpand(True)
        content_column.append(self.rich_container)

        paned.set_end_child(content_column)

    def refresh_language(self) -> None:
        if self._closed:
            return
        self._force_english = False
        self.set_title(translate("ui.wiki.window_title"))
        self.title_widget.set_subtitle(translate("ui.navigation.window_title"))
        self.search_entry.set_placeholder_text(translate("ui.wiki.search_placeholder"))
        for button, label in (
            (self.btn_back, translate("ui.wiki.back_tooltip")),
            (self.btn_forward, translate("ui.wiki.forward_tooltip")),
            (self.btn_browser, translate("ui.wiki.open_in_browser_tooltip")),
        ):
            button.set_tooltip_text(label)
            button.update_property([Gtk.AccessibleProperty.LABEL], [label])
        self._load_wiki_sidebar()
        if self._pending_page:
            doc_path, push_history, _ = self._pending_page
            self.load_document(doc_path, push_history=push_history, force_english=False)
        elif self.current_doc_path:
            self.load_document(self.current_doc_path, push_history=False, force_english=False)

    def _on_status_banner_action(self, _banner: Adw.Banner) -> None:
        if not self.current_doc_path:
            return
        self.load_document(
            self.current_doc_path,
            push_history=False,
            force_english=not self._force_english,
        )

    def _update_status_banner(self, resolved: ResolvedWikiPage | None) -> None:
        if resolved is None:
            self.status_banner.set_revealed(False)
            self.status_banner.set_button_label("")
            return
        if self._force_english and resolved.requested_locale != DEFAULT_LOCALE:
            self.status_banner.set_title(translate("ui.wiki.viewing_english_banner"))
            self.status_banner.set_button_label(translate("ui.wiki.open_translated"))
            self.status_banner.set_revealed(True)
        elif resolved.status == "outdated":
            self.status_banner.set_title(translate("ui.wiki.outdated_banner"))
            self.status_banner.set_button_label(translate("ui.wiki.open_english"))
            self.status_banner.set_revealed(True)
        elif resolved.status == "fallback":
            self.status_banner.set_title(
                translate("ui.wiki.withdrawn_banner")
                if resolved.fallback_reason == "withdrawn"
                else translate("ui.wiki.fallback_banner")
            )
            self.status_banner.set_button_label("")
            self.status_banner.set_revealed(True)
        else:
            self.status_banner.set_revealed(False)
            self.status_banner.set_button_label("")

    def _load_wiki_sidebar(self) -> None:
        """Parses the sidebar and populates the topic list box."""

        self._sidebar_generation += 1
        generation = self._sidebar_generation
        locale = get_locale()

        root = self.wiki_dir

        def _task() -> tuple[Path | None, list[WikiCategory]]:
            directory = root or WikiDocsService.resolve_wiki_dir()
            if not directory or not directory.is_dir():
                return None, []
            return directory, WikiDocsService.parse_sidebar(directory, locale=locale)

        def _success(result: tuple[Path | None, list[WikiCategory]]) -> None:
            if self._closed or generation != self._sidebar_generation:
                return
            directory, categories = result
            if directory:
                self.wiki_dir = directory
            self._categories = categories
            with self.topic_list.handler_block(self._selection_handler):
                while child := self.topic_list.get_first_child():
                    self.topic_list.remove(child)
                if not categories:
                    lbl = Gtk.Label(label=translate("ui.wiki.no_docs_found"))
                    lbl.add_css_class("dim-label")
                    lbl.set_margin_top(20)
                    self.topic_list.append(lbl)
                for cat in categories:
                    if not cat.topics:
                        continue
                    self.topic_list.append(WikiCategoryHeaderRow(cat))
                    for topic in cat.topics:
                        self.topic_list.append(WikiTopicRow(topic, cat.title))
            if self.current_doc_path:
                self._sync_topic(self.current_doc_path)

        def _error(err: Exception) -> None:
            logger.warning("Failed loading wiki sidebar: %s", err)
            _success((None, []))

        run_in_background(_task, _success, _error)

    def _filter_topic_row(self, row: Gtk.ListBoxRow) -> bool:
        """Filters topics based on the search query."""
        if not self._search_filter_text:
            return True

        if isinstance(row, WikiTopicRow):
            return (
                self._search_filter_text in row.topic.title.lower()
                or self._search_filter_text in row.topic.english_title.lower()
            )

        # Category header row: keep visible only if any child matches
        if isinstance(row, WikiCategoryHeaderRow):
            return any(
                self._search_filter_text in topic.title.lower()
                or self._search_filter_text in topic.english_title.lower()
                for topic in row.category.topics
            )

        return True

    def _on_search_changed(self, entry: Gtk.SearchEntry) -> None:
        self._search_filter_text = entry.get_text().strip().lower()
        self.topic_list.invalidate_filter()

    def _on_topic_selected(self, _box: Gtk.ListBox, row: Gtk.ListBoxRow | None) -> None:
        if self._is_navigating_history:
            return
        if isinstance(row, WikiTopicRow):
            self.load_document(row.topic.path, push_history=True)

    def load_document(
        self,
        doc_path: Path | str,
        push_history: bool = True,
        *,
        force_english: bool = False,
    ) -> None:
        """Loads and displays the target markdown document for the active locale."""
        self._pending_page = (doc_path, push_history, force_english)
        self._document_generation += 1
        generation = self._document_generation
        locale = get_locale()
        wiki_dir = self.wiki_dir

        current_file = self.current_doc_path

        def _task() -> tuple[Path, ResolvedWikiPage, list[FormattedSpan]] | None:
            directory = wiki_dir or WikiDocsService.resolve_wiki_dir()
            if directory is None:
                return None
            page = WikiDocsService.resolve_page(
                directory,
                doc_path,
                locale=locale,
                current_file=current_file,
                force_english=force_english,
            )
            if page is None:
                return None
            parser = RichTextParser(render_local_images=True, base_dir=directory)
            return directory, page, parser.parse(page.content, markdown=True)

        def _success(result: tuple[Path, ResolvedWikiPage, list[FormattedSpan]] | None) -> None:
            if self._closed or generation != self._document_generation:
                return
            self._pending_page = None
            if result is None:
                logger.warning("Wiki document does not exist: %s", doc_path)
                self.current_resolved_page = None
                self._update_status_banner(None)
                self.rich_container.set_rich_text(
                    translate("ui.wiki.doc_not_found", filename=Path(doc_path).name)
                )
                return
            self.wiki_dir, resolved, spans = result
            self._force_english = force_english
            self.current_doc_path = resolved.canonical_path
            self.current_page_id = resolved.page_id
            self.current_resolved_page = resolved
            self._update_status_banner(resolved)
            self.rich_container.set_markdown_spans(resolved.content, spans)
            self._finish_document_load(resolved.canonical_path, push_history)

            if resolved.anchor:
                self.rich_container.scroll_to_anchor(resolved.anchor)

        def _error(err: Exception) -> None:
            logger.warning("Failed loading wiki document: %s", err)
            _success(None)

        run_in_background(_task, _success, _error)

    def _sync_topic(self, doc_path: Path) -> None:
        # Update header title
        topic_title = doc_path.stem.replace("-", " ").replace("_", " ").title()
        # Find exact title from categories if known
        for cat in self._categories:
            for t in cat.topics:
                if t.path == doc_path:
                    topic_title = t.title
                    break

        self.title_widget.set_title(topic_title)

        # Synchronize sidebar selection
        self._sync_sidebar_selection(doc_path)

    def _finish_document_load(self, doc_path: Path, push_history: bool) -> None:
        self._sync_topic(doc_path)
        # History tracking
        if push_history:
            if self._history_index < 0 or self._history[self._history_index] != doc_path:
                self._history = self._history[: self._history_index + 1]
                self._history.append(doc_path)
                self._history_index = len(self._history) - 1

        self._update_nav_buttons()

        # Scroll to top of content
        self.rich_container.scroll_to_top()

    def _sync_sidebar_selection(self, doc_path: Path) -> None:
        """Selects the corresponding row in the topic list without firing events."""
        self._is_navigating_history = True
        try:
            child = self.topic_list.get_first_child()
            while child:
                if isinstance(child, WikiTopicRow):
                    if child.topic.path == doc_path:
                        self.topic_list.select_row(child)
                        break
                child = child.get_next_sibling()
        finally:
            self._is_navigating_history = False

    def load_topic_by_filename(self, filename: str) -> None:
        """Locates and loads a document by relative filename."""
        self.load_document(filename)

    def _on_doc_link_clicked(self, url: str) -> bool:
        """Handle relative targets locally and leave web links to the browser."""
        if url.lower().startswith(("http://", "https://", "mailto:", "ftp://")):
            return False
        if url.startswith("#"):
            self.rich_container.scroll_to_anchor(url[1:])
        else:
            self.load_document(url)
        return True

    def _on_back_clicked(self, _btn: Gtk.Button) -> None:
        if self._history_index > 0:
            self._history_index -= 1
            doc_path = self._history[self._history_index]
            self.load_document(doc_path, push_history=False)

    def _on_forward_clicked(self, _btn: Gtk.Button) -> None:
        if self._history_index < len(self._history) - 1:
            self._history_index += 1
            doc_path = self._history[self._history_index]
            self.load_document(doc_path, push_history=False)

    def _update_nav_buttons(self) -> None:
        self.btn_back.set_sensitive(self._history_index > 0)
        self.btn_forward.set_sensitive(self._history_index < len(self._history) - 1)

    def _on_open_in_browser_clicked(self, _btn: Gtk.Button) -> None:
        """Opens online GitHub Wiki."""
        url = translate("ui.wiki.external_wiki_url")
        if self.current_doc_path:
            # Map filename to GitHub wiki slug (e.g. Installation-Guide.md -> Installation-Guide)
            slug = self.current_doc_path.stem
            url = f"{url.rstrip('/')}/{slug}"
        open_url(url)
