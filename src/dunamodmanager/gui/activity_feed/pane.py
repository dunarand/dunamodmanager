"""Activity Feed pane displaying recent upstream mod file additions and updates."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk

from dunamodmanager.core.config import config
from dunamodmanager.core.events import ActivityFeedUpdated, GameSelected, event_bus
from dunamodmanager.core.i18n import translate, translate_markup
from dunamodmanager.core.models import ModSourceType
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.core.utils.formatting import (
    format_date,
    format_relative_time,
    format_size,
    format_version,
)
from dunamodmanager.gui.cache.texture_cache import texture_cache
from dunamodmanager.gui.components.artwork import Artwork
from dunamodmanager.gui.components.logging.pagination import LogPaginationBar
from dunamodmanager.gui.components.rich_text_viewer import RichTextContainer, RichTextView
from dunamodmanager.gui.controllers.base import run_in_background
from dunamodmanager.gui.symbolic_icons import (
    ACTIVITY_MISCELLANEOUS,
    ACTIVITY_NEW_BRANCH,
    ACTIVITY_UPDATE_AVAILABLE,
    ARCHIVE,
    CLEAR_LIST,
    DELETE,
    DLC,
    DOWNLOAD,
    EMPTY_ACTIVITY,
    ERROR,
    FILE,
    JUMP_TO_MOD,
    MOD_PLACEHOLDER,
    MOVE_ROW_DOWN,
    OPEN_IN_BROWSER,
    create_symbolic_button,
    create_symbolic_icon,
)
from dunamodmanager.gui.utils.async_helpers import DebounceTimer
from dunamodmanager.gui.utils.desktop import open_url
from dunamodmanager.gui.utils.markup import make_plain_toast, safe_markup_escape
from dunamodmanager.gui.utils.scroll_restore import ScrollRestorer
from dunamodmanager.gui.utils.text_overflow import configure_label_overflow
from dunamodmanager.gui.window.pane_lifecycle import dispose_detached_subtree

if TYPE_CHECKING:
    from dunamodmanager.core.manager import ModManager
    from dunamodmanager.gui.main_window import MainWindow


logger = logging.getLogger(__name__)


def _show_window_toast(window: Any, message: str) -> None:
    """Display a plain-text toast via window.show_toast or toast_overlay when alive."""
    if window is None or getattr(window, "_subscriptions_cleaned", False) is True:
        return
    if hasattr(window, "show_toast"):
        window.show_toast(message)
    elif hasattr(window, "toast_overlay") and window.toast_overlay is not None:
        window.toast_overlay.add_toast(make_plain_toast(message))


@dataclass(frozen=True)
class _ActivityCategory:
    filter_label: str
    event_label: str = ""
    icon: str = ""
    icon_color: str = ""

    def create_icon(self) -> Gtk.Image:
        classes = (
            ("activity-category-icon", self.icon_color)
            if self.icon_color
            else ("activity-category-icon",)
        )
        return create_symbolic_icon(self.icon, classes)


_CATEGORIES = {
    "ALL": _ActivityCategory("all"),
    "UPDATE": _ActivityCategory(
        "updates",
        "update",
        ACTIVITY_UPDATE_AVAILABLE,
        "activity-category-update",
    ),
    "NEW_MAIN_BRANCH": _ActivityCategory(
        "branches",
        "branch",
        ACTIVITY_NEW_BRANCH,
        "activity-category-branch",
    ),
    "MAIN": _ActivityCategory("main", "main", FILE),
    "OPTIONAL": _ActivityCategory(
        "optional",
        "optional",
        DLC,
        "activity-category-optional",
    ),
    "MISCELLANEOUS": _ActivityCategory("misc", "misc", ACTIVITY_MISCELLANEOUS),
    "FILE_DEMOTED": _ActivityCategory(
        "demoted",
        "demoted",
        MOVE_ROW_DOWN,
        "activity-category-demoted",
    ),
    "FILE_ARCHIVED": _ActivityCategory(
        "archived",
        "archived",
        ARCHIVE,
        "activity-category-archived",
    ),
    "MOD_DELETED": _ActivityCategory(
        "deleted",
        "deleted",
        ERROR,
        "activity-category-unavailable",
    ),
    "OTHER": _ActivityCategory("uncategorized", "default"),
}

_COVER_SIZE = (128, 72)


def get_activity_category_key(activity: dict[str, Any]) -> str:
    """Return the normalized category filter key for an activity item."""
    cat_name = (activity.get("category_name") or "MAIN").upper()
    if "UPDATE" in cat_name:
        return "UPDATE"
    if "NEW_MAIN_BRANCH" in cat_name:
        return "NEW_MAIN_BRANCH"
    if "FILE_DEMOTED" in cat_name:
        return "FILE_DEMOTED"
    if "FILE_ARCHIVED" in cat_name or "ARCHIVED" in cat_name:
        return "FILE_ARCHIVED"
    if "MOD_DELETED" in cat_name:
        return "MOD_DELETED"
    if "OPTIONAL" in cat_name:
        return "OPTIONAL"
    if "MISCELLANEOUS" in cat_name:
        return "MISCELLANEOUS"
    if "MAIN" in cat_name:
        return "MAIN"
    return "OTHER"


def get_category_label(cat_key: str) -> str:
    """Return the localized label for a category filter key."""
    category = _CATEGORIES.get(cat_key, _CATEGORIES["OTHER"])
    return translate(f"ui.activity_feed.categories.{category.filter_label}")


class _ActivityFilterButton(Gtk.ToggleButton):
    def __init__(self, category_key: str, count: int) -> None:
        super().__init__()
        self.add_css_class("activity-filter")
        self._category_label = get_category_label(category_key)

        content = Gtk.Box(spacing=6, halign=Gtk.Align.CENTER)
        category = _CATEGORIES[category_key]
        if category.icon:
            content.append(category.create_icon())
        content.append(Gtk.Label(label=self._category_label))
        self._count_label = Gtk.Label()
        self._count_label.add_css_class("activity-filter-count")
        content.append(self._count_label)
        self.set_child(content)
        self.set_count(count)

    def set_count(self, count: int) -> None:
        self._count_label.set_text(str(count))
        label = translate(
            "ui.activity_feed.filter_count", category=self._category_label, count=count
        )
        self.set_tooltip_text(label)
        self.update_property([Gtk.AccessibleProperty.LABEL], [label])


def _activity_card_signature(activity: dict[str, Any]) -> tuple[Any, ...]:
    """Return a comparable signature of fields rendered by ActivityFeedCard."""
    return (
        str(activity.get("activity_uid", "")),
        str(activity.get("mod_uid", "")).strip(),
        str(activity.get("file_id") or ""),
        str(activity.get("game_id") or ""),
        activity.get("mod_title"),
        activity.get("file_name"),
        activity.get("version"),
        activity.get("category_name"),
        activity.get("description"),
        activity.get("file_size") or 0,
        activity.get("uploaded_timestamp") or 0,
        activity.get("source"),
    )


class ActivityFeedCard(Gtk.Box):
    """Visual card displaying a single upstream file addition."""

    def __init__(
        self,
        activity: dict[str, Any],
        window: MainWindow,
        on_dismiss_cb: Any,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL)
        self.activity = activity
        self._cover_generation = 0
        self._cleaned_up = False
        self._signal_connections: list[tuple[Any, int]] = []
        self._connect_signal(self, "unrealize", self._invalidate_cover_request)
        self.window: MainWindow | None = window
        self.on_dismiss_cb = on_dismiss_cb

        self.add_css_class("card")
        self.add_css_class("activity-card")
        self.set_hexpand(True)

        mod_uid = str(activity.get("mod_uid", "")).strip()
        self.mod_uid = mod_uid
        cover_box = Gtk.Overlay()
        cover_box.set_size_request(*_COVER_SIZE)
        cover_box.set_valign(Gtk.Align.START)
        cover_box.set_halign(Gtk.Align.START)
        cover_box.set_overflow(Gtk.Overflow.HIDDEN)
        cover_box.add_css_class("activity-cover-box")

        placeholder = create_symbolic_icon(MOD_PLACEHOLDER, ("dim-label",))
        placeholder.set_halign(Gtk.Align.CENTER)
        placeholder.set_valign(Gtk.Align.CENTER)

        cover_picture = Gtk.Picture()
        cover_picture.set_can_shrink(True)
        cover_picture.set_content_fit(Gtk.ContentFit.CONTAIN)
        self._cover = Artwork(cover_picture, placeholder)
        cover_stack = self._cover.stack
        # Cover intrinsic dimensions must not enlarge the thumbnail viewport.
        cover_box.add_overlay(cover_stack)
        cover_box.set_clip_overlay(cover_stack, True)
        self.cover_picture = cover_picture
        self.cover_stack = cover_stack
        self._connect_signal(self, "map", self._on_card_map)

        details = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        details.set_hexpand(True)
        details.set_valign(Gtk.Align.START)
        title = activity.get("mod_title") or translate(
            "ui.activity_feed.card.mod_fallback_title", uid=mod_uid
        )
        title_label = Gtk.Label(xalign=0)
        title_label.add_css_class("heading")
        configure_label_overflow(title_label, title)
        details.append(title_label)

        category_key = get_activity_category_key(activity)
        category = _CATEGORIES[category_key]
        event_row = Gtk.Box(spacing=6)
        details.append(event_row)
        if category.icon:
            event_icon = category.create_icon()
            event_icon.set_valign(Gtk.Align.START)
            event_row.append(event_icon)

        event = translate(f"ui.activity_feed.card.headline_{category.event_label}")
        filename = activity.get("file_name") or translate("ui.activity_feed.card.unnamed_file")
        summary = (
            safe_markup_escape(event)
            if title == filename
            else translate_markup("ui.activity_feed.card.summary", event=event, file=filename)
        )
        metadata = []
        version = activity.get("version")
        if version:
            metadata.append(f"v{format_version(str(version)) or version}")
        size_bytes = activity.get("file_size") or 0
        if size_bytes > 0:
            metadata.append(format_size(size_bytes))
        if metadata:
            metadata_text = safe_markup_escape(" · ".join(metadata))
            summary += f" <span alpha='85%' size='smaller'>· {metadata_text}</span>"

        summary_label = Gtk.Label(xalign=0)
        summary_label.set_markup(summary)
        configure_label_overflow(summary_label, lines=2, hexpand=True)
        event_row.append(summary_label)

        desc = (activity.get("description") or "").strip()
        self.desc_view: RichTextView | None = None
        self.desc_scroller: Gtk.ScrolledWindow | None = None
        self._description_update: DebounceTimer | None = None
        if desc:
            self._append_description(details, title_label.get_text(), desc)

        # Keep the cover beside the details even when the controls wrap below them.
        item_content = Gtk.Box(spacing=10, hexpand=True)
        item_content.append(cover_box)
        item_content.append(details)

        controls = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=3,
            halign=Gtk.Align.END,
            valign=Gtk.Align.CENTER,
        )
        uploaded_ts = activity.get("uploaded_timestamp") or 0
        if uploaded_ts:
            date_label = Gtk.Label(label=format_relative_time(uploaded_ts), xalign=1)
            date_label.add_css_class("dim-label")
            date_label.add_css_class("caption")
            date_label.set_tooltip_text(format_date(uploaded_ts))
            controls.append(date_label)

        action_row = Gtk.Box(spacing=2, halign=Gtk.Align.END)
        controls.append(action_row)

        jump_btn = create_symbolic_button(
            JUMP_TO_MOD,
            css_classes=("header-icon-btn",),
            tooltip_text=translate("ui.activity_feed.card.jump_tooltip"),
        )
        self._connect_signal(jump_btn, "clicked", self._on_jump_clicked)
        action_row.append(jump_btn)

        ext_tooltip = (
            translate("ui.activity_feed.open_on_github_tooltip")
            if self.activity.get("source") == ModSourceType.GITHUB
            else translate("ui.activity_feed.card.nexus_tooltip")
        )
        nexus_btn = create_symbolic_button(
            OPEN_IN_BROWSER,
            css_classes=("header-icon-btn",),
            tooltip_text=ext_tooltip,
        )
        self._connect_signal(nexus_btn, "clicked", self._on_nexus_clicked)
        action_row.append(nexus_btn)

        if category_key in {"UPDATE", "NEW_MAIN_BRANCH"}:
            download_btn = create_symbolic_button(
                DOWNLOAD,
                css_classes=("header-icon-btn", "activity-download"),
                tooltip_text=translate("ui.activity_feed.card.download_tooltip"),
            )
            self._connect_signal(download_btn, "clicked", self._on_download_clicked)
            action_row.append(download_btn)

        self.dismiss_btn = create_symbolic_button(
            DELETE,
            css_classes=("header-icon-btn",),
            tooltip_text=translate("ui.activity_feed.card.dismiss_tooltip"),
        )
        self.dismiss_btn.set_margin_start(6)
        self._connect_signal(self.dismiss_btn, "clicked", self._on_dismiss_clicked)
        action_row.append(self.dismiss_btn)

        if hasattr(Adw, "WrapBox"):
            content_row = Adw.WrapBox(child_spacing=10, line_spacing=4)
            content_row.set_wrap_policy(Adw.WrapPolicy.MINIMUM)
            content_row.set_justify(Adw.JustifyMode.FILL)
            content_row.set_justify_last_line(True)
            title_label.set_width_chars(18)
        else:
            content_row = Gtk.Box(spacing=10)
        content_row.set_hexpand(True)
        content_row.append(item_content)
        content_row.append(controls)
        self.append(content_row)

    def _append_description(self, details: Gtk.Box, title: str, description: str) -> None:
        preview = RichTextView(hexpand=True)
        preview.add_css_class("activity-card-desc")
        preview.set_rich_text(description)

        scroller = Gtk.ScrolledWindow(hexpand=True)
        scroller.add_css_class("activity-desc-preview")
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.EXTERNAL)
        scroller.set_propagate_natural_height(True)
        scroller.set_max_content_height(58)
        scroller.set_child(preview)
        self.desc_view = preview
        self.desc_scroller = scroller

        read_more = Gtk.Button(
            label=translate("ui.activity_feed.card.read_more"),
            css_classes=["flat", "activity-read-more"],
        )
        read_more.update_property(
            [Gtk.AccessibleProperty.LABEL],
            [translate("ui.activity_feed.card.read_more_accessible", title=title)],
        )
        self._connect_signal(
            read_more, "clicked", lambda _button: self._show_description(title, description)
        )

        read_more_slot = Gtk.Revealer(
            child=read_more,
            transition_type=Gtk.RevealerTransitionType.SLIDE_UP,
            transition_duration=0,
            halign=Gtk.Align.END,
            valign=Gtk.Align.END,
        )
        # Give the preview the full row width. Reserving width beside it for a
        # hidden button can wrap otherwise fitting text and falsely report overflow.
        description_row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        description_row.append(scroller)
        description_row.append(read_more_slot)
        details.append(description_row)

        def update_preview(adjustment: Gtk.Adjustment) -> None:
            page = adjustment.get_page_size()
            clipped = page > 0 and adjustment.get_upper() - adjustment.get_lower() > page
            read_more_slot.set_reveal_child(clipped)
            # A clipped preview passes wheel and touch scrolling to the feed.
            scroller.set_can_target(not clipped)
            scroller.set_can_focus(not clipped)
            if clipped:
                adjustment.set_value(adjustment.get_lower())

        adjustment = scroller.get_vadjustment()
        # Adjustments change during size allocation. Resize the button afterward.
        update_timer = DebounceTimer(0)
        self._description_update = update_timer
        self._connect_signal(
            adjustment, "changed", lambda adj: update_timer.debounce(update_preview, adj)
        )

    def _show_description(self, title: str, description: str) -> None:
        if self._cleaned_up or self.get_root() is None:
            return

        reader = RichTextContainer()
        reader.content_box.set_margin_top(16)
        reader.content_box.set_margin_bottom(16)
        reader.content_box.set_margin_start(20)
        reader.content_box.set_margin_end(20)

        toolbar = Adw.ToolbarView(content=reader)
        toolbar.add_top_bar(Adw.HeaderBar())
        dialog = Adw.Dialog(title=title, content_width=620, content_height=480, child=toolbar)
        dialog.connect("closed", lambda _dialog: reader.cleanup())
        dialog.connect("unrealize", lambda _dialog: reader.cleanup())
        dialog.present(self)

        def show_scrollbar() -> None:
            scroller = reader.get_child()
            if isinstance(scroller, Gtk.ScrolledWindow):
                scroller.set_overlay_scrolling(False)

        reader.set_rich_text_async(description, show_scrollbar)

    def _connect_signal(self, owner: Any, signal_name: str, callback: Any) -> int:
        handler_id = owner.connect(signal_name, callback)
        self._signal_connections.append((owner, handler_id))
        return handler_id

    def cleanup(self) -> None:
        """Break signal cycles and release textures, child views, and parent references."""
        if self._cleaned_up:
            return
        self._cleaned_up = True
        self._invalidate_cover_request()
        for owner, handler_id in self._signal_connections:
            if handler_id and owner.handler_is_connected(handler_id):
                owner.disconnect(handler_id)
        self._signal_connections.clear()
        self._cover.reset()
        if self._description_update is not None:
            self._description_update.cancel()
            self._description_update = None
        if self.desc_view is not None:
            self.desc_view.cleanup()
            self.desc_view = None
        if self.desc_scroller is not None:
            self.desc_scroller.set_child(None)
            self.desc_scroller = None
        self.on_dismiss_cb = None
        self.window = None
        self.activity = {}

    def _invalidate_cover_request(self, *_args: Any) -> None:
        self._cover_generation += 1
        self._cover.cancel()

    def _on_card_map(self, _widget: Gtk.Widget) -> None:
        """When card becomes visible, load cached cover if previously missing."""
        if getattr(self, "_cleaned_up", False):
            return
        if self.cover_picture.get_paintable() is None:
            self._load_cover(self.mod_uid)

    def _load_cover(self, mod_uid: str) -> None:
        """Resolve UUID metadata and cover files in workers."""
        if getattr(self, "_cleaned_up", False) or not mod_uid:
            return
        self._cover_generation += 1
        generation = self._cover_generation
        manager = getattr(self.window, "manager", None)
        if manager is None:
            return
        game_id = str(self.activity.get("game_id") or config.get_active_game_id())
        request = self._cover.begin((game_id, mod_uid))

        def lookup() -> str | None:
            domain = get_game_domain(game_id)
            identity = manager.get_mod_identity(game_id, mod_uid)
            if identity is None or identity.game_domain != domain:
                return None
            meta = manager.db.mods.get_mod_metadata(domain, mod_uid)
            return dict(meta).get("picture_url") if meta else None

        def loaded(_path: Path | None, texture: Gdk.Texture | None) -> None:
            if (
                not getattr(self, "_cleaned_up", False)
                and self._cover_generation == generation
                and self.mod_uid == mod_uid
            ):
                self._cover.complete(request, texture)

        def resolved(picture_url: str | None) -> None:
            if (
                not getattr(self, "_cleaned_up", False)
                and self._cover_generation == generation
                and self.mod_uid == mod_uid
            ):
                texture_cache.load_cover_async(mod_uid, picture_url, loaded, *_COVER_SIZE)

        def failed(error: Exception) -> None:
            logger.debug("Could not resolve cover for %s: %s", mod_uid, error)
            loaded(None, None)

        run_in_background(lookup, resolved, failed)

    def _on_dismiss_clicked(self, _btn: Gtk.Button) -> None:
        if getattr(self, "_cleaned_up", False):
            return
        if callable(self.on_dismiss_cb):
            self.on_dismiss_cb(self.activity["activity_uid"], self)

    def _on_jump_clicked(self, _btn: Gtk.Button) -> None:
        if getattr(self, "_cleaned_up", False):
            return
        window = self.window
        mod_uid = str(self.activity.get("mod_uid", ""))
        game_id = self.activity.get("game_id", "") or config.get_active_game_id()
        if mod_uid and window is not None and hasattr(window, "navigation"):
            window.navigation.switch_to_mods_list(game_id, mod_uid)

    def _on_nexus_clicked(self, _btn: Gtk.Button) -> None:
        if getattr(self, "_cleaned_up", False):
            return
        window = self.window
        if window is None:
            return
        manager = window.manager
        game_id = str(self.activity.get("game_id") or config.get_active_game_id())
        mod_uid = str(self.activity.get("mod_uid") or "")
        run_in_background(
            lambda: manager.get_mod_browser_url(game_id, mod_uid),
            lambda url: open_url(url) if url else None,
            lambda err: logger.warning("Could not resolve activity page: %s", err),
        )

    def _on_download_clicked(self, _btn: Gtk.Button) -> None:
        if getattr(self, "_cleaned_up", False):
            return
        window = self.window
        if window is None:
            return
        manager = window.manager
        game_id = str(self.activity.get("game_id") or config.get_active_game_id())
        mod_uid = str(self.activity.get("mod_uid") or "")
        file_id = str(self.activity.get("file_id") or "")
        version_arg = str(self.activity.get("version") or "") or None
        mod_title = str(self.activity.get("mod_title") or mod_uid)
        window_ref = window

        def _task() -> tuple[str, str | None]:
            identity = manager.get_mod_identity(game_id, mod_uid)
            url = manager.get_mod_browser_url(game_id, mod_uid)
            if identity is None or not url:
                return ("unavailable", None)
            if identity.source == ModSourceType.GITHUB:
                if getattr(config, "open_github_updates_in_browser", True):
                    return ("browser", f"{url.rstrip('/')}/releases")
                manager.download_github_release_asset(game_id, url, asset_id=file_id or None)
                return ("queued", mod_title)
            if identity.source == ModSourceType.THUNDERSTORE:
                if getattr(config, "open_thunderstore_updates_in_browser", False):
                    return ("browser", url)
                manager.download_thunderstore_package(game_id, url, version=version_arg)
                return ("queued", mod_title)
            if identity.source == ModSourceType.NEXUS:
                suffix = (
                    f"&file_id={file_id}"
                    if file_id and not file_id.startswith(("archived_", "deleted_"))
                    else ""
                )
                return ("browser", f"{url}?tab=files{suffix}")
            return ("unavailable", None)

        def _on_success(result: tuple[str, str | None]) -> None:
            if getattr(self, "_cleaned_up", False):
                return
            kind, payload = result
            if kind == "browser" and payload:
                open_url(payload)
            elif kind == "queued":
                _show_window_toast(
                    window_ref,
                    translate(
                        "ui.activity_feed.toasts.download_started", title=payload or mod_title
                    ),
                )
            elif kind == "unavailable":
                _show_window_toast(
                    window_ref,
                    translate("ui.activity_feed.toasts.download_unavailable", title=mod_title),
                )

        def _on_error(err: Exception) -> None:
            logger.warning("Activity download failed: %s", err)
            if getattr(self, "_cleaned_up", False):
                return
            _show_window_toast(
                window_ref,
                translate(
                    "ui.activity_feed.toasts.download_failed",
                    title=mod_title,
                    error=str(err),
                ),
            )

        run_in_background(_task, _on_success, _on_error)


class ActivityFeedPane(Gtk.Box):
    """Container displaying the list of active upstream file activities."""

    RENDER_CHUNK_CARD_LIMIT: int = 4
    RENDER_CHUNK_TIME_BUDGET_S: float = 0.005

    def __init__(self, window: MainWindow) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.set_vexpand(True)
        self.set_hexpand(True)
        self.window: MainWindow = window
        self.manager: ModManager = window.manager
        self._unsubscribers: list[Any] = []
        self._destroyed: bool = False
        self._dismissing_in_place: bool = False
        self._dismiss_all_in_flight: bool = False
        self._updating_filter_pills: bool = False
        self._current_filter: str = "ALL"
        self._filter_buttons: dict[str, _ActivityFilterButton] = {}
        self._filter_btn_handlers: dict[Gtk.ToggleButton, int] = {}
        self.PAGE_SIZE: int = 25
        self._current_page: int = 1
        self._raw_items: list[dict[str, Any]] = []
        self._filtered_items: list[dict[str, Any]] = []
        self._feed_generation: int = 0
        self._feed_loading: bool = False
        self._render_generation: int = 0
        self._render_idle_id: int = 0
        self._pending_render_state: dict[str, Any] | None = None
        self._scroll_restorer = ScrollRestorer()
        self._event_sources_lock = threading.RLock()
        self._event_idle_sources: set[int] = set()
        self._next_dismiss_token: int = 0
        self._pending_dismiss_suppressions: dict[int, str] = {}
        self._refresh_after_dismiss = False
        self._dismiss_cleanup_idle_ids: dict[int, int] = {}
        self._active_game_id: str = config.get_active_game_id()

        # ── Headerbar ────────────────────────────────────────────────────────
        self.header = Adw.HeaderBar()
        self.header.set_show_start_title_buttons(False)
        self.header.set_show_end_title_buttons(True)

        title_widget = Adw.WindowTitle(
            title=translate("ui.activity_feed.title"),
            subtitle="",
        )
        self.header.set_title_widget(title_widget)

        self.dismiss_all_btn = create_symbolic_button(
            CLEAR_LIST,
            css_classes=("header-icon-btn",),
            tooltip_text=translate("ui.activity_feed.dismiss_all_tooltip"),
        )
        self.dismiss_all_btn.connect("clicked", self._on_dismiss_all_clicked)
        self.header.pack_end(self.dismiss_all_btn)

        self.append(self.header)

        # ── Toprow Filtering Header ──────────────────────────────────────────
        self.filter_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.filter_container.set_margin_top(8)
        self.filter_container.set_margin_bottom(4)

        if hasattr(Adw, "WrapBox"):
            self.filter_wrap_box = Adw.WrapBox()
            self.filter_wrap_box.set_child_spacing(6)
            self.filter_wrap_box.set_line_spacing(6)
            self.filter_wrap_box.set_hexpand(True)
        else:
            self.filter_wrap_box = Gtk.FlowBox()
            self.filter_wrap_box.set_selection_mode(Gtk.SelectionMode.NONE)
            self.filter_wrap_box.set_column_spacing(6)
            self.filter_wrap_box.set_row_spacing(6)
            self.filter_wrap_box.set_hexpand(True)
        self.filter_wrap_box.set_margin_start(12)
        self.filter_wrap_box.set_margin_end(12)

        filter_clamp = Adw.Clamp()
        filter_clamp.set_maximum_size(900)
        filter_clamp.set_tightening_threshold(800)
        filter_clamp.set_hexpand(True)
        filter_clamp.set_child(self.filter_wrap_box)
        self.filter_container.append(filter_clamp)

        self.append(self.filter_container)

        # ── Stack: Empty State vs Feed List ──────────────────────────────────
        self.stack = Gtk.Stack()
        self.stack.set_vexpand(True)
        self.stack.set_hexpand(True)
        self.stack.set_hhomogeneous(False)
        self.stack.set_vhomogeneous(False)
        self.append(self.stack)

        # Empty Page
        self.status_page = Adw.StatusPage()
        self.status_page.set_icon_name(EMPTY_ACTIVITY)
        self.status_page.set_title(translate("ui.activity_feed.empty_title"))
        self.status_page.set_description(translate("ui.activity_feed.empty_desc"))
        self.stack.add_named(self.status_page, "empty")

        # Feed Page
        self.cards_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        self.cards_box.set_hexpand(True)
        self.cards_box.set_margin_start(12)
        self.cards_box.set_margin_end(12)
        self.cards_box.set_margin_top(6)
        self.cards_box.set_margin_bottom(12)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(900)
        clamp.set_tightening_threshold(800)
        clamp.set_hexpand(True)
        clamp.set_child(self.cards_box)

        self.scrolled = Gtk.ScrolledWindow()
        self.scrolled.set_child(clamp)
        self.scrolled.set_vexpand(True)
        self.scrolled.set_hexpand(True)
        self.scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.scrolled.set_propagate_natural_width(False)
        self.stack.add_named(self.scrolled, "feed")

        # ── Pagination Bar ───────────────────────────────────────────────────
        self.pager = LogPaginationBar(on_page_changed=self._on_page_changed)
        self.pager.set_margin_top(4)
        self.pager.set_margin_bottom(6)
        self.pager.set_visible(False)
        self.append(self.pager)

        # Subscribe to domain events
        def _schedule_ui_event(callback: Any) -> None:
            completed = [False]
            with self._event_sources_lock:
                if self._destroyed:
                    return
                holder: list[int] = [0]

                def _dispatch() -> bool:
                    with self._event_sources_lock:
                        completed[0] = True
                        sid = holder[0]
                        if sid:
                            self._event_idle_sources.discard(sid)
                        if self._destroyed:
                            return False
                    callback()
                    return False

                sid = GLib.idle_add(_dispatch)
                if isinstance(sid, int) and sid > 0 and not completed[0]:
                    holder[0] = sid
                    self._event_idle_sources.add(sid)

        def _on_activity_event(_e: Any) -> None:
            _schedule_ui_event(lambda: self._on_feed_updated(_e))

        def _on_game_event(event: GameSelected) -> None:
            _schedule_ui_event(lambda gid=event.game_id: self._on_game_selected(gid))

        unsub_act = event_bus.subscribe(
            ActivityFeedUpdated,
            _on_activity_event,
        )
        unsub_game = event_bus.subscribe(
            GameSelected,
            _on_game_event,
        )
        self._unsubscribers.extend([unsub_act, unsub_game])

        # Connect cleanup on destroy
        self.connect("destroy", self._on_destroy)

        # Defer initial load until mapped
        self._dirty = True
        self.connect("map", self._on_map)

    def _on_map(self, _widget: Gtk.Widget) -> None:
        if self._destroyed:
            return
        if self._dirty:
            self._dirty = False
            self.reload_feed()

    def _on_feed_updated(self, event: ActivityFeedUpdated | None = None) -> None:
        if self._destroyed:
            return
        if event is not None and event.game_id != get_game_domain(config.get_active_game_id()):
            return
        if self._pending_dismiss_suppressions:
            if (
                event is None
                or event.dismissed_activity_uid not in self._pending_dismiss_suppressions.values()
            ):
                self._refresh_after_dismiss = True
            return
        if self._dismissing_in_place:
            return
        if self.get_mapped():
            self.reload_feed()
        else:
            self._dirty = True

    def _flush_pending_feed_update(self) -> None:
        if (
            not self._destroyed
            and not self._pending_dismiss_suppressions
            and self._refresh_after_dismiss
        ):
            self._refresh_after_dismiss = False
            if self.get_mapped():
                self.reload_feed(preserve_position=True)
            else:
                self._dirty = True

    def _on_game_selected(self, game_id: str | None = None) -> None:
        """Cancel stale work and mark or reload feed for the newly selected game."""
        if self._destroyed:
            return
        target_game = game_id if game_id is not None else config.get_active_game_id()
        self._cancel_pending_render()
        self._cancel_pending_scroll_restore()
        self._cancel_dismiss_cleanup_sources()
        self._pending_dismiss_suppressions.clear()
        self._refresh_after_dismiss = False
        self._feed_generation += 1
        if target_game != self._active_game_id:
            self._active_game_id = target_game
            self._clear_cards()
            self._clear_filter_pills()
            self._raw_items = []
            self._filtered_items.clear()
            self._current_filter = "ALL"
            self._current_page = 1
            self.pager.set_visible(False)
        if self.get_mapped():
            self.reload_feed()
        else:
            self._dirty = True

    def _cancel_pending_render(self) -> None:
        """Invalidate and cancel any queued page-card materialization slice."""
        self._render_generation += 1
        self._pending_render_state = None
        if self._render_idle_id:
            sid = self._render_idle_id
            self._render_idle_id = 0
            GLib.source_remove(sid)

    def _cancel_pending_scroll_restore(self) -> None:
        """Cancel any queued scroll restoration callback."""
        self._scroll_restorer.cancel()

    def _cancel_dismiss_cleanup_sources(self) -> None:
        """Cancel any deferred dismissal suppression token cleanup sources."""
        if not self._dismiss_cleanup_idle_ids:
            return
        sids = list(self._dismiss_cleanup_idle_ids.values())
        self._dismiss_cleanup_idle_ids.clear()
        for sid in sids:
            GLib.source_remove(sid)

    def _clear_cards(self) -> None:
        """Remove all mounted cards and release their signal, texture, and child references."""
        while child := self.cards_box.get_first_child():
            if isinstance(child, ActivityFeedCard):
                child.cleanup()
            self.cards_box.remove(child)
            if child.get_parent() is None:
                dispose_detached_subtree(child)

    def _remove_filter_pill(self, btn: Gtk.ToggleButton) -> None:
        """Disconnect signal handler, unlink toggle group, and remove filter pill."""
        handler_id = self._filter_btn_handlers.pop(btn, 0)
        if handler_id and btn.handler_is_connected(handler_id):
            btn.disconnect(handler_id)
        btn.set_group(None)
        parent = btn.get_parent()
        if isinstance(parent, Gtk.FlowBoxChild):
            parent = parent.get_parent()
        if parent is self.filter_wrap_box:
            self.filter_wrap_box.remove(btn)
        if btn.get_parent() is None:
            dispose_detached_subtree(btn)

    def _clear_filter_pills(self) -> None:
        """Remove all mounted category filter pills cleanly."""
        buttons = tuple(self._filter_buttons.values())
        self._filter_buttons.clear()
        for btn in buttons:
            self._remove_filter_pill(btn)

    def _find_mounted_card(self, activity_uid: str) -> ActivityFeedCard | None:
        """Return the currently mounted card for activity_uid, if visible."""
        child = self.cards_box.get_first_child()
        while child is not None:
            if (
                isinstance(child, ActivityFeedCard)
                and str(child.activity.get("activity_uid")) == activity_uid
            ):
                return child
            child = child.get_next_sibling()
        return None

    def _reset_scroll_to_top(self) -> None:
        if vadj := self.scrolled.get_vadjustment():
            vadj.set_value(0.0)

    def _schedule_scroll_restore(self, pos: float, render_generation: int) -> None:
        self._cancel_pending_scroll_restore()
        if self._destroyed:
            return
        self._scroll_restorer.restore(
            self.scrolled,
            pos,
            mapped=self.get_mapped(),
            guard=lambda: not self._destroyed and render_generation == self._render_generation,
        )

    def _on_destroy(self, *_args: Any) -> None:
        """Disconnect event bus subscriptions and cancel queued UI work on destroy."""
        with self._event_sources_lock:
            self._destroyed = True
            pending_event_ids = list(self._event_idle_sources)
            self._event_idle_sources.clear()
        self._feed_generation += 1
        self._feed_loading = False
        self._cancel_pending_render()
        self._cancel_pending_scroll_restore()
        self._cancel_dismiss_cleanup_sources()
        self._pending_dismiss_suppressions.clear()
        self._refresh_after_dismiss = False
        for sid in pending_event_ids:
            GLib.source_remove(sid)
        self._clear_cards()
        self._clear_filter_pills()
        self._raw_items = []
        self._filtered_items.clear()
        self.pager.on_page_changed = None  # type: ignore[assignment]
        for unsub in self._unsubscribers:
            try:
                unsub()
            except Exception as e:
                logger.debug("Failed to unsubscribe activity event: %s", e)
        self._unsubscribers.clear()
        self.window = None  # type: ignore[assignment]
        self.manager = None  # type: ignore[assignment]

    def _on_page_changed(self, page: int) -> None:
        if self._destroyed:
            return
        self._current_page = page
        self._render_current_page_cards()

    def _show_empty_feed_state(self) -> None:
        """Clear mounted cards, filter controls, and pagination when no feed events exist."""
        self._cancel_pending_render()
        self._cancel_pending_scroll_restore()
        self._clear_cards()
        self._filtered_items.clear()
        self._clear_filter_pills()
        self.dismiss_all_btn.set_sensitive(False)
        self.filter_container.set_visible(False)
        self.pager.set_visible(False)
        self.stack.set_visible_child_name("empty")
        self._reset_scroll_to_top()

    def _recompute_filtered_items(self) -> None:
        """Populate _filtered_items according to _current_filter."""
        if self._current_filter == "ALL":
            self._filtered_items = list(self._raw_items)
        else:
            self._filtered_items = [
                act
                for act in self._raw_items
                if get_activity_category_key(act) == self._current_filter
            ]

    def _render_current_page_cards(self, preserve_scroll: float | None = None) -> None:
        """Reconcile visible cards for the current page in bounded main-loop slices."""
        if self._destroyed:
            return
        self._cancel_pending_render()
        self._cancel_pending_scroll_restore()
        render_generation = self._render_generation

        total = len(self._filtered_items)
        total_pages = max(1, (total + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        self._current_page = max(1, min(self._current_page, total_pages))

        self.pager.update_pagination(self._current_page, total_pages, total, self.PAGE_SIZE)
        self.pager.set_visible(total > 0)

        if total == 0:
            self._clear_cards()
            self.stack.set_visible_child_name("empty")
            self._reset_scroll_to_top()
            return

        start_idx = (self._current_page - 1) * self.PAGE_SIZE
        end_idx = min(start_idx + self.PAGE_SIZE, total)
        page_items = self._filtered_items[start_idx:end_idx]

        # Key targets by (activity_uid, occurrence) so even duplicate UIDs behave deterministically.
        page_keys: list[tuple[str, int]] = []
        target_sigs: dict[tuple[str, int], tuple[Any, ...]] = {}
        seen_target_uid: dict[str, int] = {}
        for act in page_items:
            uid = str(act.get("activity_uid", ""))
            occ = seen_target_uid.get(uid, 0)
            seen_target_uid[uid] = occ + 1
            key = (uid, occ)
            page_keys.append(key)
            target_sigs[key] = _activity_card_signature(act)

        # Retain surviving mounted cards with unchanged content; drop and invalidate all others.
        cards_by_key: dict[tuple[str, int], ActivityFeedCard] = {}
        seen_existing_uid: dict[str, int] = {}
        child = self.cards_box.get_first_child()
        while child is not None:
            next_child = child.get_next_sibling()
            if isinstance(child, ActivityFeedCard):
                uid = str(child.activity.get("activity_uid", ""))
                occ = seen_existing_uid.get(uid, 0)
                seen_existing_uid[uid] = occ + 1
                key = (uid, occ)
                expected_sig = target_sigs.get(key)
                if (
                    expected_sig is not None
                    and _activity_card_signature(child.activity) == expected_sig
                ):
                    cards_by_key[key] = child
                else:
                    child.cleanup()
                    self.cards_box.remove(child)
                    if child.get_parent() is None:
                        dispose_detached_subtree(child)
            else:
                self.cards_box.remove(child)
                if child.get_parent() is None:
                    dispose_detached_subtree(child)
            child = next_child

        # Keep surviving cards in their target relative order before inserting new cards.
        prev_survivor: Gtk.Widget | None = None
        for key in page_keys:
            survivor = cards_by_key.get(key)
            if survivor is not None:
                if survivor.get_prev_sibling() is not prev_survivor:
                    self.cards_box.reorder_child_after(survivor, prev_survivor)
                prev_survivor = survivor

        self.stack.set_visible_child_name("feed")
        if preserve_scroll is None or preserve_scroll <= 0.0:
            self._reset_scroll_to_top()

        state: dict[str, Any] = {
            "generation": render_generation,
            "items": page_items,
            "keys": page_keys,
            "cards_by_key": cards_by_key,
            "cursor": 0,
            "preserve_scroll": preserve_scroll,
        }
        has_more = self._step_render_chunk(state)
        if has_more and not self._destroyed and render_generation == self._render_generation:
            self._pending_render_state = state
            completed = [False]

            def _idle_continue() -> bool:
                completed[0] = True
                return self._on_render_chunk_idle(render_generation)

            sid = GLib.idle_add(_idle_continue)
            if isinstance(sid, int) and sid > 0 and not completed[0]:
                self._render_idle_id = sid

    def _step_render_chunk(self, state: dict[str, Any]) -> bool:
        """Materialize one bounded chunk of missing cards; return True if more remain."""
        items: list[dict[str, Any]] = state["items"]
        keys: list[tuple[str, int]] = state["keys"]
        cards_by_key: dict[tuple[str, int], ActivityFeedCard] = state["cards_by_key"]
        cursor: int = state["cursor"]
        prev_widget: Gtk.Widget | None = cards_by_key.get(keys[cursor - 1]) if cursor > 0 else None

        chunk_start = time.perf_counter()
        built = 0
        total = len(items)
        while cursor < total:
            key = keys[cursor]
            existing = cards_by_key.get(key)
            if existing is not None:
                if existing.get_prev_sibling() is not prev_widget:
                    self.cards_box.reorder_child_after(existing, prev_widget)
                prev_widget = existing
                cursor += 1
                continue

            if built > 0 and (
                built >= self.RENDER_CHUNK_CARD_LIMIT
                or (time.perf_counter() - chunk_start) >= self.RENDER_CHUNK_TIME_BUDGET_S
            ):
                state["cursor"] = cursor
                return True

            card = ActivityFeedCard(items[cursor], self.window, self._on_dismiss_single)
            self.cards_box.insert_child_after(card, prev_widget)
            # Include native text/layout work in the slice budget, using the
            # allocated page width rather than accumulating it at the next paint.
            width = self.cards_box.get_width()
            if width > 1:
                card.measure(Gtk.Orientation.HORIZONTAL, -1)
                card.measure(Gtk.Orientation.VERTICAL, width)
            cards_by_key[key] = card
            prev_widget = card
            built += 1
            cursor += 1

        state["cursor"] = cursor
        preserve_scroll: float | None = state.get("preserve_scroll")
        if preserve_scroll is not None and preserve_scroll > 0.0:
            self._schedule_scroll_restore(preserve_scroll, state["generation"])
        return False

    def _on_render_chunk_idle(self, generation: int) -> bool:
        """Continue chunked visible-card materialization on the main loop."""
        if (
            self._destroyed
            or generation != self._render_generation
            or self._pending_render_state is None
        ):
            return False
        if self._active_game_id != config.get_active_game_id():
            self._render_idle_id = 0
            self._pending_render_state = None
            return False

        has_more = self._step_render_chunk(self._pending_render_state)
        if not has_more:
            if generation == self._render_generation:
                self._render_idle_id = 0
                self._pending_render_state = None
            return False
        return True

    def reload_feed(self, *, preserve_position: bool = False) -> None:
        """Fetch active feed items from database and render cards."""
        if self._destroyed:
            return
        self._dirty = False
        game_id = config.get_active_game_id()
        self._cancel_pending_render()
        self._cancel_pending_scroll_restore()
        if game_id != self._active_game_id:
            self._active_game_id = game_id
            self._pending_dismiss_suppressions.clear()
            self._refresh_after_dismiss = False
            self._clear_cards()
        generation = self._feed_generation + 1
        self._feed_generation = generation
        if not game_id:
            self._feed_loading = False
            self._apply_feed_items([])
            return
        manager = self.manager
        if manager is None:
            return
        self._feed_loading = True

        def loaded(items: list[dict[str, Any]]) -> None:
            if generation == self._feed_generation:
                self._feed_loading = False
            if (
                not self._destroyed
                and generation == self._feed_generation
                and game_id == config.get_active_game_id()
            ):
                self._apply_feed_items(items, preserve_position=preserve_position)

        def failed(err: Exception) -> None:
            if generation == self._feed_generation:
                self._feed_loading = False
            logger.warning("Failed loading activity feed: %s", err)

        run_in_background(
            lambda: manager.get_activity_feed(game_id),
            loaded,
            failed,
        )

    def _apply_feed_items(
        self, items: list[dict[str, Any]], *, preserve_position: bool = False
    ) -> None:
        if self._destroyed:
            return
        self._raw_items = items

        if not self._raw_items:
            self._show_empty_feed_state()
            return

        self.dismiss_all_btn.set_sensitive(not self._dismiss_all_in_flight)
        self.filter_container.set_visible(True)

        # Compute category counts
        counts: dict[str, int] = {"ALL": len(self._raw_items)}
        for act in self._raw_items:
            k = get_activity_category_key(act)
            counts[k] = counts.get(k, 0) + 1

        self._build_filter_pills(counts)
        self._recompute_filtered_items()
        saved_scroll = self.scrolled.get_vadjustment().get_value() if preserve_position else None
        if not preserve_position:
            self._current_page = 1
        self._render_current_page_cards(preserve_scroll=saved_scroll)

    def _build_filter_pills(self, counts: dict[str, int]) -> None:
        """Construct or update category filter toggle buttons in wrap box."""
        self._clear_filter_pills()

        if self._current_filter not in counts or counts.get(self._current_filter, 0) == 0:
            self._current_filter = "ALL"

        group_btn: Gtk.ToggleButton | None = None
        for cat_key in _CATEGORIES:
            cnt = counts.get(cat_key, 0)
            if cnt == 0:
                continue
            btn = _ActivityFilterButton(cat_key, cnt)

            if group_btn is None:
                group_btn = btn
            else:
                btn.set_group(group_btn)

            if cat_key == self._current_filter:
                btn.set_active(True)

            handler_id = btn.connect("toggled", self._on_filter_btn_toggled, cat_key)
            self._filter_btn_handlers[btn] = handler_id
            self.filter_wrap_box.append(btn)
            self._filter_buttons[cat_key] = btn

    def set_filter_category(self, cat_key: str) -> None:
        """Programmatically select and apply a category filter."""
        if self._destroyed:
            return
        requested_key = cat_key or "ALL"
        self._current_filter = requested_key
        if self._dirty or (not self._raw_items and not self._feed_loading):
            self.reload_feed()
        if self._feed_loading or not self._filter_buttons:
            return
        target_key = requested_key if requested_key in self._filter_buttons else "ALL"
        btn = self._filter_buttons[target_key]
        if not btn.get_active():
            btn.set_active(True)
        else:
            self._current_filter = target_key
            self._apply_current_filter()

    def _on_filter_btn_toggled(self, btn: Gtk.ToggleButton, category_key: str) -> None:
        """Handle category filter switch."""
        if self._destroyed or self._updating_filter_pills or not btn.get_active():
            return
        self._current_filter = category_key
        self._apply_current_filter()

    def _apply_current_filter(self) -> None:
        """Update card list based on active filter."""
        self._recompute_filtered_items()
        self._current_page = 1
        self._render_current_page_cards()

    def _recount_and_update_filters(self) -> None:
        """Recalculate remaining card counts and refresh filter buttons."""
        counts: dict[str, int] = {"ALL": len(self._raw_items)}
        for act in self._raw_items:
            k = get_activity_category_key(act)
            counts[k] = counts.get(k, 0) + 1

        if counts.get(self._current_filter, 0) == 0:
            self._current_filter = "ALL"
            if "ALL" in self._filter_buttons:
                self._updating_filter_pills = True
                try:
                    self._filter_buttons["ALL"].set_active(True)
                finally:
                    self._updating_filter_pills = False

        to_remove: list[str] = []
        for cat_key, btn in list(self._filter_buttons.items()):
            cnt = counts.get(cat_key, 0)
            if cnt == 0:
                to_remove.append(cat_key)
            else:
                btn.set_count(cnt)

        for rk in to_remove:
            btn = self._filter_buttons.pop(rk)
            self._remove_filter_pill(btn)

    def _on_dismiss_single(self, activity_uid: str, card: ActivityFeedCard | None = None) -> None:
        """Dismiss an individual activity card in-place without resetting scroll."""
        manager = self.manager
        if self._destroyed or manager is None:
            return
        game_id = config.get_active_game_id()
        target_card = card if card is not None else self._find_mounted_card(activity_uid)
        if target_card is not None:
            target_card.dismiss_btn.set_sensitive(False)

        self._next_dismiss_token += 1
        token = self._next_dismiss_token
        self._pending_dismiss_suppressions[token] = activity_uid

        def _restore_card_dismiss_button() -> None:
            if (
                not self._destroyed
                and target_card is not None
                and target_card.get_parent() is self.cards_box
            ):
                target_card.dismiss_btn.set_sensitive(True)

        def _schedule_token_release() -> None:
            if self._destroyed or token not in self._pending_dismiss_suppressions:
                return
            completed = [False]
            sid_holder = [0]

            def _release() -> bool:
                completed[0] = True
                if sid_holder[0]:
                    self._dismiss_cleanup_idle_ids.pop(token, None)
                self._pending_dismiss_suppressions.pop(token, None)
                self._flush_pending_feed_update()
                return False

            sid = GLib.idle_add(_release)
            if isinstance(sid, int) and sid > 0 and not completed[0]:
                sid_holder[0] = sid
                self._dismiss_cleanup_idle_ids[token] = sid

        def _success(result: bool) -> None:
            if self._destroyed or game_id != config.get_active_game_id():
                self._pending_dismiss_suppressions.pop(token, None)
                _restore_card_dismiss_button()
                return
            if not result:
                logger.warning("Failed dismissing activity %s: persistence rejected", activity_uid)
                self._pending_dismiss_suppressions.pop(token, None)
                _restore_card_dismiss_button()
                self._flush_pending_feed_update()
                _show_window_toast(
                    self.window,
                    translate(
                        "ui.activity_feed.toasts.dismiss_failed", error="persistence rejected"
                    ),
                )
                return

            # An older reload may have captured this activity before persistence.
            self._feed_generation += 1
            self._dismissing_in_place = True
            try:
                vadjust = self.scrolled.get_vadjustment()
                saved_scroll = vadjust.get_value() if vadjust is not None else 0.0

                self._raw_items = [
                    a for a in self._raw_items if str(a.get("activity_uid")) != activity_uid
                ]

                if not self._raw_items:
                    self._show_empty_feed_state()
                    return

                self._recount_and_update_filters()
                self._recompute_filtered_items()

                total_pages = max(
                    1, (len(self._filtered_items) + self.PAGE_SIZE - 1) // self.PAGE_SIZE
                )
                self._current_page = max(1, min(self._current_page, total_pages))
                self._render_current_page_cards(preserve_scroll=saved_scroll)
            finally:
                self._dismissing_in_place = False
                _schedule_token_release()

        def _task() -> bool:
            if not manager.dismiss_activity(game_id, activity_uid):
                raise ValueError(f"Failed dismissing activity {activity_uid}: persistence rejected")
            return True

        def _failed(err: Exception) -> None:
            self._pending_dismiss_suppressions.pop(token, None)
            _restore_card_dismiss_button()
            self._flush_pending_feed_update()
            logger.warning("Failed dismissing activity: %s", err)
            if not self._destroyed:
                _show_window_toast(
                    self.window,
                    translate("ui.activity_feed.toasts.dismiss_failed", error=str(err)),
                )

        run_in_background(_task, _success, _failed)

    def _on_dismiss_all_clicked(self, _btn: Gtk.Button) -> None:
        """Dismiss all visible activity cards."""
        manager = self.manager
        if self._destroyed or self._dismiss_all_in_flight or manager is None:
            return
        game_id = config.get_active_game_id()
        dismiss_all = self._current_filter == "ALL"
        activity_uids = [str(act["activity_uid"]) for act in self._filtered_items]
        self._dismiss_all_in_flight = True
        self.dismiss_all_btn.set_sensitive(False)

        def _task() -> None:
            if dismiss_all:
                manager.dismiss_all_activities(game_id)
            else:
                for activity_uid in activity_uids:
                    manager.dismiss_activity(game_id, activity_uid)

        def _success(_result: None) -> None:
            self._dismiss_all_in_flight = False
            if self._destroyed:
                return
            if game_id != config.get_active_game_id():
                self.dismiss_all_btn.set_sensitive(bool(self._raw_items))
                return
            self._current_page = 1
            self.reload_feed()

        def _failed(err: Exception) -> None:
            self._dismiss_all_in_flight = False
            if not self._destroyed:
                self.dismiss_all_btn.set_sensitive(bool(self._raw_items))
            logger.warning("Failed dismissing activities: %s", err)
            if not self._destroyed:
                _show_window_toast(
                    self.window,
                    translate("ui.activity_feed.toasts.dismiss_all_failed", error=str(err)),
                )

        run_in_background(_task, _success, _failed)
