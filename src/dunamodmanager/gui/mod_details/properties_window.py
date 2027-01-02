import logging
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gio, Gtk, Pango

from dunamodmanager.core.config import config
from dunamodmanager.core.events import DependenciesUpdated, event_bus
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.image_cache import get_cover_revision, local_cover_update
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models import ModIdentity, ModSourceType, ModStatus, ModTier
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.cache.texture_cache import texture_cache
from dunamodmanager.gui.components.artwork import Artwork
from dunamodmanager.gui.components.resizable_box import ResizableBox
from dunamodmanager.gui.components.rich_text_viewer import RichTextContainer
from dunamodmanager.gui.components.search_picker import SearchPickerRow
from dunamodmanager.gui.constants import LOADING_INDICATOR_DELAY_MS
from dunamodmanager.gui.models import ModItem
from dunamodmanager.gui.utils.async_helpers import DebounceTimer, run_in_background
from dunamodmanager.gui.utils.desktop import open_url
from dunamodmanager.gui.utils.gtk_types import OrientationValue
from dunamodmanager.gui.utils.keybindings import bind_escape_to_close
from dunamodmanager.gui.utils.markup import (
    make_plain_toast,
    sanitize_display_text,
)
from dunamodmanager.gui.utils.mod_display import EXTERNAL_OR_MISSING_STATUS
from dunamodmanager.gui.utils.scroll_restore import ScrollRestorer
from dunamodmanager.gui.utils.scroll_touch import configure_touch_friendly_nested_scroller
from dunamodmanager.gui.utils.text_overflow import (
    TextKind,
    configure_action_row_overflow,
    configure_combo_row_overflow,
)
from dunamodmanager.gui.utils.window_sizing import set_clamped_default_size

logger = logging.getLogger(__name__)


def _close_owned_manager(manager: Any) -> None:
    """Close non-blocking services owned by a standalone window's ModManager."""
    if manager is None:
        return
    close_fn = getattr(manager, "close", None)
    if callable(close_fn):
        try:
            close_fn()
            return
        except Exception as e:
            logger.debug("Failed closing owned ModManager: %s", e)
    for attr in (
        "conflict_service",
        "launcher_service",
        "tool_runner_service",
        "thunderstore_service",
    ):
        service = getattr(manager, attr, None)
        svc_close = getattr(service, "close", None)
        if callable(svc_close):
            try:
                svc_close()
            except Exception as e:
                logger.debug("Failed closing owned manager.%s: %s", attr, e)


class AspectBannerFrame(Gtk.AspectFrame):
    """AspectFrame that enforces height-for-width 16:9 aspect ratio without collapsing."""

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("ratio", 16.0 / 9.0)
        kwargs.setdefault("obey_child", False)
        kwargs.setdefault("xalign", 0.5)
        kwargs.setdefault("yalign", 0.5)
        super().__init__(**kwargs)

    def do_measure(
        self, orientation: OrientationValue, for_size: int = -1
    ) -> tuple[int, int, int, int]:
        min_s, nat_s, _, _ = Gtk.AspectFrame.do_measure(self, orientation, for_size)
        if orientation == Gtk.Orientation.VERTICAL and for_size > 0:
            target_h = int(round(for_size * 9.0 / 16.0))
            return (target_h, target_h, -1, -1)
        return (min_s, nat_s, -1, -1)


class ModPropertiesWindow(Adw.Window):
    """A window showing detailed mod properties and dependency controls."""

    _instance: Any = None

    @classmethod
    def open(
        cls,
        item: ModItem,
        transient_for: Gtk.Window | None = None,
        default_tab: str | None = None,
        on_item_updated: Callable[[ModItem], None] | None = None,
        **kwargs: Any,
    ) -> Any:
        """Open or focus the singleton ModPropertiesWindow instance."""
        if cls._instance is not None:
            inst = cls._instance
            if transient_for:
                inst.set_transient_for(transient_for)
            if on_item_updated is not None:
                inst.on_item_updated = on_item_updated
            inst.set_item(item, default_tab=default_tab)
            inst.present()
            return inst

        win = cls(
            item=item,
            transient_for=transient_for,
            default_tab=default_tab,
            on_item_updated=on_item_updated,
            **kwargs,
        )
        win.present()
        return win

    def __init__(
        self,
        item: ModItem,
        default_tab: str | None = None,
        on_item_updated: Callable[[ModItem], None] | None = None,
        manager: ModManager | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        ModPropertiesWindow._instance = self
        self._closed = False
        self._discard_confirmed = False
        self._unsaved_prompt_open = False
        self._meta_initial_snapshot: dict[str, Any] | None = None
        self._desc_box_height: int = ResizableBox.DEFAULT_INITIAL_HEIGHT
        self.meta_desc_resizable_box: ResizableBox | None = None
        self.connect("close-request", self._on_properties_close)
        self.item = item
        self.on_item_updated = on_item_updated
        self._upstream_rows: dict[str, Adw.ActionRow] = {}
        parent = self.get_transient_for()
        parent_manager = getattr(parent, "manager", None) if parent is not None else None
        if manager is not None:
            self.manager = manager
            self._owns_manager = False
        elif parent_manager is not None:
            self.manager = parent_manager
            self._owns_manager = False
        else:
            self.manager = ModManager()
            self._owns_manager = True
        self.game_name = config.get_active_game_id()
        self._load_generation = 0
        self._banner_task: Any = None
        self._thumb_task: Any = None
        self._pending_cover_image: Path | None = None
        self._suppress_deps_event_count: int = 0
        self._deps_scroll_restorer = ScrollRestorer()
        self._req_override_seq: dict[str, int] = {}
        display_title = sanitize_display_text(item.title)
        window_title_str = translate(
            "ui.mod_details.properties_window.title",
            title=display_title,
        )
        self.set_title(window_title_str)
        set_clamped_default_size(
            self,
            700,
            680,
            parent=parent if isinstance(parent, Gtk.Window) else None,
        )
        bind_escape_to_close(self)

        self.toast_overlay = Adw.ToastOverlay()
        toolbar_view = Adw.ToolbarView()
        self.toast_overlay.set_child(toolbar_view)
        self.set_content(self.toast_overlay)

        # Header Bar with Window Title
        header = Adw.HeaderBar()
        header.set_show_end_title_buttons(True)
        view_stack = Adw.ViewStack()

        version_str = sanitize_display_text(
            item.active_version or getattr(item, "version", "") or "v1.0"
        )
        if not version_str.startswith("v") and not version_str.startswith("V"):
            version_str = f"v{version_str}"
        author_str = sanitize_display_text(item.author) or translate("ui.common.unknown")
        self.window_title = Adw.WindowTitle(
            title=window_title_str,
            subtitle=translate(
                "ui.mod_details.version_by_author", version=version_str, author=author_str
            ),
        )
        header.set_title_widget(self.window_title)

        # External origin link button on header bar
        self.btn_origin = icons.create_symbolic_button(
            icons.OPEN_IN_BROWSER,
            tooltip_text=translate("ui.mod_details.description_window.visit_origin_tooltip"),
        )
        self.btn_origin.set_valign(Gtk.Align.CENTER)
        self.btn_origin.connect("clicked", self._on_origin_clicked)
        header.pack_end(self.btn_origin)

        # Refresh GitHub Metadata button on header bar
        self.btn_refresh_meta = icons.create_symbolic_button(
            icons.REFRESH,
            tooltip_text=translate("ui.mod_details.description_window.refresh_github_metadata"),
        )
        self.btn_refresh_meta.set_valign(Gtk.Align.CENTER)
        self.btn_refresh_meta.connect("clicked", self._on_refresh_github_metadata_clicked)
        header.pack_end(self.btn_refresh_meta)

        toolbar_view.add_top_bar(header)

        # Page 1: Description (Primary reader page)
        self.desc_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        self.desc_container.set_margin_start(12)
        self.desc_container.set_margin_end(12)
        self.desc_container.set_margin_top(12)
        self.desc_container.set_margin_bottom(16)

        self.banner_frame = AspectBannerFrame()
        self.banner_frame.set_hexpand(True)
        self.banner_frame.set_halign(Gtk.Align.FILL)
        self.banner_frame.add_css_class("banner-frame")

        self.banner_placeholder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.banner_placeholder.set_valign(Gtk.Align.CENTER)
        self.banner_placeholder.set_halign(Gtk.Align.CENTER)
        ph_icon = icons.create_symbolic_icon(icons.IMAGE)
        ph_icon.set_valign(Gtk.Align.CENTER)
        ph_icon.set_halign(Gtk.Align.CENTER)
        ph_icon.add_css_class("dim-label")
        ph_icon.add_css_class("title-1")
        self.banner_placeholder.append(ph_icon)

        self.banner_picture = Gtk.Picture()
        self.banner_picture.set_content_fit(Gtk.ContentFit.CONTAIN)
        self.banner_picture.set_can_shrink(True)
        self._banner = Artwork(self.banner_picture, self.banner_placeholder)
        self.banner_stack = self._banner.stack

        self.banner_frame.set_child(self.banner_stack)
        self.desc_container.append(self.banner_frame)

        # Mod Title & Attribution Info Row (matching Details Pane)
        self.desc_title_label = Gtk.Label()
        self.desc_title_label.add_css_class("title-1")
        self.desc_title_label.set_wrap(True)
        self.desc_title_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.desc_title_label.set_halign(Gtk.Align.START)
        self.desc_title_label.set_selectable(True)
        if hasattr(self.desc_title_label, "set_natural_wrap_mode"):
            self.desc_title_label.set_natural_wrap_mode(Gtk.NaturalWrapMode.NONE)
        self.desc_container.append(self.desc_title_label)

        self.desc_subtitle_label = Gtk.Label()
        self.desc_subtitle_label.add_css_class("dim-label")
        self.desc_subtitle_label.set_wrap(True)
        self.desc_subtitle_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.desc_subtitle_label.set_halign(Gtk.Align.START)
        self.desc_subtitle_label.set_selectable(True)
        if hasattr(self.desc_subtitle_label, "set_natural_wrap_mode"):
            self.desc_subtitle_label.set_natural_wrap_mode(Gtk.NaturalWrapMode.NONE)
        self.desc_container.append(self.desc_subtitle_label)

        desc_sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        self.desc_container.append(desc_sep)

        self.reader_container = RichTextContainer()
        self.desc_container.append(self.reader_container.content_box)

        clamp_desc = Adw.Clamp(maximum_size=640)
        clamp_desc.set_child(self.desc_container)

        self.desc_scroll = Gtk.ScrolledWindow()
        self.desc_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.desc_scroll.set_vexpand(True)
        self.desc_scroll.set_hexpand(True)
        self.desc_scroll.set_child(clamp_desc)
        desc_child = self.desc_scroll.get_child()
        if isinstance(desc_child, Gtk.Viewport):
            desc_child.set_scroll_to_focus(False)

        self.reader_container.set_child(self.desc_scroll)

        view_stack.add_titled_with_icon(
            self.reader_container,
            "description",
            translate("ui.mod_details.description"),
            icons.TEXT_DOCUMENT,
        )

        # Page 2: Metadata (Only visible for offsite mods)
        scroll_metadata = Gtk.ScrolledWindow()
        scroll_metadata.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll_metadata.set_vexpand(True)

        self.metadata_content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        self.metadata_content.set_margin_start(16)
        self.metadata_content.set_margin_end(16)
        self.metadata_content.set_margin_top(16)
        self.metadata_content.set_margin_bottom(16)

        scroll_metadata.set_child(self.metadata_content)
        self.metadata_page = view_stack.add_titled_with_icon(
            scroll_metadata,
            "metadata",
            translate("ui.mod_details.properties_window.tab_metadata"),
            icons.EDIT_METADATA,
        )
        is_editable_meta = bool(
            item.is_offsite or getattr(item, "is_github", False) or item.is_github
        )
        self.metadata_page.set_visible(is_editable_meta)

        # Page 3: Dependencies & Overrides (Lazy Loaded)
        scroll_deps = Gtk.ScrolledWindow()
        scroll_deps.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll_deps.set_vexpand(True)
        self.deps_scrolled = scroll_deps

        self.deps_content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        self.deps_content.set_margin_start(16)
        self.deps_content.set_margin_end(16)
        self.deps_content.set_margin_top(16)
        self.deps_content.set_margin_bottom(16)

        scroll_deps.set_child(self.deps_content)
        view_stack.add_titled_with_icon(
            scroll_deps,
            "dependencies",
            translate("ui.mod_details.properties_window.tab_dependencies"),
            icons.MANAGE_DEPENDENCIES,
        )

        self.view_stack = view_stack
        self._deps_page_loaded = False
        self._current_load_task_id = 0
        self._deps_loading_delay = DebounceTimer(LOADING_INDICATOR_DELAY_MS)
        self._unsub_deps: Callable[[], None] | None = event_bus.subscribe(
            DependenciesUpdated, self._on_dependencies_updated_event, dispatch_to_ui=True
        )
        self._bind_metadata_page(item)
        view_stack.connect("notify::visible-child-name", self._on_tab_switched)

        target_tab = default_tab or "description"
        if target_tab == "metadata" and not is_editable_meta:
            target_tab = "description"

        self.set_item(item, default_tab=target_tab)

        toolbar_view.set_content(view_stack)
        self.view_switcher_bar = Adw.ViewSwitcherBar(stack=view_stack, reveal=True)
        toolbar_view.add_bottom_bar(self.view_switcher_bar)

    def _on_dependencies_updated_event(self, event: DependenciesUpdated) -> None:
        if self._suppress_deps_event or not self.item:
            return
        if (
            event.game_id
            and self.game_name
            and event.game_id != self.game_name
            and event.game_id != get_game_domain(self.game_name)
        ):
            return
        self.item.invalidate_requirements_cache()
        if self.view_stack.get_visible_child_name() == "dependencies":
            self._load_dependencies_page_async()
        else:
            self._deps_page_loaded = False

    def _on_tab_switched(self, stack: Adw.ViewStack, _pspec: Any) -> None:
        if stack.get_visible_child_name() == "dependencies" and not self._deps_page_loaded:
            self._load_dependencies_page_async()

    def _on_origin_clicked(self, _btn: Gtk.Button) -> None:
        item = self.item
        if item is None:
            return
        generation, game_name, mod_uid = self._load_generation, self.game_name, item.mod_uid

        def resolved(url: str | None) -> None:
            if self.item is item and self._load_generation == generation and url:
                open_url(url)

        run_in_background(
            lambda: self.manager.get_mod_browser_url(game_name, mod_uid),
            resolved,
            lambda error: logger.debug("Failed resolving mod origin: %s", error),
        )

    def _on_refresh_github_metadata_clicked(self, _btn: Gtk.Button | None = None) -> None:
        item = self.item
        if not item:
            return
        generation = self._load_generation
        mod_uid, title, game_name = item.mod_uid, item.title, self.game_name
        is_ts = bool(getattr(item, "is_thunderstore", False) or item.is_thunderstore)
        self.btn_refresh_meta.set_sensitive(False)
        game_domain = get_game_domain(game_name) or game_name

        if is_ts:
            self._show_toast(
                translate("ui.mod_details.description_window.refreshing_thunderstore_metadata")
            )

            def _ts_task() -> Any:
                identity = self.manager.get_mod_identity(game_name, mod_uid)
                if identity.source != ModSourceType.THUNDERSTORE:
                    raise ValueError("Mod provider changed before metadata refresh")
                url = self.manager.get_mod_browser_url(game_name, mod_uid)
                if not url:
                    raise ValueError("Mod has no provider URL")
                summary = self.manager.fetch_thunderstore_package_summary(url, include_readme=True)
                self.manager.thunderstore_service.save_summary_to_db(
                    game_domain=game_domain,
                    summary=summary,
                    custom_name=title,
                    mod_uid=mod_uid,
                )
                return summary

            def _on_ts_success(summary: Any) -> None:
                if self.item is not item or self._load_generation != generation:
                    return
                self.btn_refresh_meta.set_sensitive(True)
                new_desc = getattr(summary, "description", "") or ""
                item.description = new_desc
                if getattr(summary, "picture_url", None):
                    item.picture_url = summary.picture_url
                self.reader_container.set_rich_text(
                    new_desc.strip() or translate("ui.mod_details.no_description")
                )
                if self.meta_desc_view is not None:
                    self.meta_desc_view.get_buffer().set_text(new_desc)
                    if self._meta_initial_snapshot is not None:
                        self._meta_initial_snapshot["description"] = new_desc.strip()
                if self.meta_preview_view is not None:
                    self.meta_preview_view.set_rich_text(new_desc)
                self._show_toast(
                    translate("ui.mod_details.description_window.refreshed_thunderstore_metadata")
                )

            def _on_ts_error(err: Exception) -> None:
                if self.item is not item or self._load_generation != generation:
                    return
                self.btn_refresh_meta.set_sensitive(True)
                self._show_toast(
                    translate(
                        "ui.mod_details.description_window.refresh_thunderstore_failed",
                        error=str(err),
                    )
                )

            run_in_background(_ts_task, _on_ts_success, _on_ts_error)
            return

        self._show_toast(translate("ui.mod_details.description_window.refreshing_github_metadata"))

        def _task() -> Any:
            identity = self.manager.get_mod_identity(game_name, mod_uid)
            if identity.source != ModSourceType.GITHUB:
                raise ValueError("Mod provider changed before metadata refresh")
            url = self.manager.get_mod_browser_url(game_name, mod_uid)
            if not url:
                raise ValueError("Mod has no provider URL")
            summary = self.manager.fetch_github_repo_summary(url, include_readme=True)
            self.manager.github_service.save_summary_to_db(
                game_domain=game_domain,
                summary=summary,
                custom_name=title,
                mod_uid=mod_uid,
                preserve_existing=True,
            )
            saved_meta = self.manager.db.get_mod_metadata(game_domain, mod_uid)
            return summary, (dict(saved_meta) if saved_meta else None)

        def _on_success(result: Any) -> None:
            if self.item is not item or self._load_generation != generation:
                return
            self.btn_refresh_meta.set_sensitive(True)
            if isinstance(result, tuple) and len(result) == 2:
                summary, saved_meta = result
            else:
                summary, saved_meta = result, None
            new_desc = (
                str(saved_meta.get("description") or "")
                if saved_meta is not None
                else (getattr(summary, "description", "") or "")
            )
            item.description = new_desc
            new_pic = (
                saved_meta.get("picture_url")
                if saved_meta is not None
                else getattr(summary, "picture_url", None)
            )
            if new_pic:
                item.picture_url = str(new_pic)
            self.reader_container.set_rich_text(
                new_desc.strip() or translate("ui.mod_details.no_description")
            )
            if self.meta_desc_view is not None:
                self.meta_desc_view.get_buffer().set_text(new_desc)
                if self._meta_initial_snapshot is not None:
                    self._meta_initial_snapshot["description"] = new_desc.strip()
            if self.meta_preview_view is not None:
                self.meta_preview_view.set_rich_text(new_desc)
            self._show_toast(
                translate("ui.mod_details.description_window.refreshed_github_metadata")
            )

        def _on_error(err: Exception) -> None:
            if self.item is not item or self._load_generation != generation:
                return
            self.btn_refresh_meta.set_sensitive(True)
            self._show_toast(
                translate("ui.mod_details.description_window.refresh_github_failed", error=str(err))
            )

        run_in_background(_task, _on_success, _on_error)

    def _cancel_cover_tasks(self) -> None:
        for attr in ("_banner_task", "_thumb_task"):
            task = getattr(self, attr, None)
            if task is not None:
                setattr(self, attr, None)
                cancel = getattr(task, "cancel", None)
                if callable(cancel):
                    cancel()

    def _load_banner_image(self, item: ModItem, gen: int) -> None:
        """Load cover banner asynchronously using texture cache with 16:9 ratio."""
        prev = getattr(self, "_banner_task", None)
        if prev is not None:
            self._banner_task = None
            cancel = getattr(prev, "cancel", None)
            if callable(cancel):
                cancel()
        mod_uid = str(item.mod_uid)
        pic_url = getattr(item, "picture_url", None)

        request = self._banner.begin(mod_uid)

        from dunamodmanager.gui.mod_details.utils import get_effective_scale_factor

        scale = get_effective_scale_factor(self)
        req_w, req_h = (240, 135) if scale <= 1 else (480, 270)

        try:
            preview_revision: int | None = get_cover_revision(mod_uid)
        except TypeError, ValueError:
            preview_revision = None
        cached = texture_cache.get_cached_cover(mod_uid)
        preview_tex: Any = None
        if isinstance(cached, tuple) and len(cached) == 4:
            _cached_path, cached_tex, cached_w, cached_h = cached
            if cached_w >= req_w and cached_h >= req_h:
                self._banner.complete(request, cached_tex)
                return
            if self._banner.set_preview(request, cached_tex):
                preview_tex = cached_tex

        def loaded(_path: Path | None, texture: Any) -> None:
            if self._load_generation == gen and self.item is item:
                if (
                    texture is None
                    and preview_tex is not None
                    and preview_revision is not None
                    and get_cover_revision(mod_uid) == preview_revision
                ):
                    self._banner.complete(request, preview_tex)
                    return
                self._banner.complete(request, texture)

        self._banner_task = texture_cache.load_cover_async(mod_uid, pic_url, loaded, req_w, req_h)

    @property
    def _suppress_deps_event(self) -> bool:
        return self._suppress_deps_event_count > 0

    @_suppress_deps_event.setter
    def _suppress_deps_event(self, value: bool) -> None:
        if value:
            self._suppress_deps_event_count += 1
        else:
            self._suppress_deps_event_count = max(0, self._suppress_deps_event_count - 1)

    def set_item(self, item: ModItem, default_tab: str | None = None) -> None:
        """Update window contents to display another mod."""
        self._cancel_cover_tasks()
        self._load_generation += 1
        gen = self._load_generation
        self._discard_confirmed = False
        self._unsaved_prompt_open = False
        self.item = item
        self.game_name = config.get_active_game_id()
        self._deps_page_loaded = False
        self._current_load_task_id += 1
        self._deps_loading_delay.cancel()
        self._deps_scroll_restorer.cancel()
        self._req_override_seq.clear()

        display_title = sanitize_display_text(item.title)
        window_title_str = translate(
            "ui.mod_details.properties_window.title",
            title=display_title,
        )
        self.set_title(window_title_str)
        self.window_title.set_title(window_title_str)
        version_str = sanitize_display_text(
            item.active_version or getattr(item, "version", "") or "v1.0"
        )
        if not version_str.startswith("v") and not version_str.startswith("V"):
            version_str = f"v{version_str}"
        author_str = sanitize_display_text(item.author) or translate("ui.common.unknown")
        self.window_title.set_subtitle(
            translate(
                "ui.mod_details.version_by_author",
                default=f"{version_str} by {author_str}",
                version=version_str,
                author=author_str,
            )
        )

        # Update Origin and Refresh buttons
        is_gh = bool(getattr(item, "is_github", False) or item.is_github)
        is_ts = bool(getattr(item, "is_thunderstore", False) or item.is_thunderstore)
        self.btn_origin.set_sensitive(bool(item.mod_uid))
        if is_gh:
            self.btn_origin.set_tooltip_text(
                translate("ui.mod_details.description_window.open_on_github")
            )
        elif is_ts:
            self.btn_origin.set_tooltip_text(
                translate("ui.mod_details.description_window.open_on_thunderstore")
            )
        else:
            self.btn_origin.set_tooltip_text(
                translate("ui.mod_details.description_window.visit_origin_tooltip")
            )

        self.btn_refresh_meta.set_visible(is_gh or is_ts)
        if is_ts:
            self.btn_refresh_meta.set_tooltip_text(
                translate("ui.mod_details.description_window.refresh_thunderstore_metadata")
            )
        else:
            self.btn_refresh_meta.set_tooltip_text(
                translate("ui.mod_details.description_window.refresh_github_metadata")
            )

        # Update Description tab content
        self.desc_title_label.set_text(display_title)
        if item.is_unavailable:
            unavail = translate("ui.mod_details.unavailable_upstream_tooltip")
            if item.provider_mod_id:
                self.desc_subtitle_label.set_text(
                    translate(
                        "ui.mod_details.properties_window.subtitle_unavailable",
                        default=(
                            f"{version_str} by {author_str} • {item.provider_mod_id} • {unavail}"
                        ),
                        version=version_str,
                        author=author_str,
                        mod_id=item.provider_mod_id,
                        unavailable=unavail,
                    )
                )
            else:
                self.desc_subtitle_label.set_text(
                    translate(
                        "ui.mod_details.version_by_author",
                        version=version_str,
                        author=author_str,
                    )
                    + " • "
                    + unavail
                )
        else:
            if item.provider_mod_id:
                self.desc_subtitle_label.set_text(
                    translate(
                        "ui.mod_details.properties_window.subtitle_available",
                        default=f"{version_str} by {author_str} • {item.provider_mod_id}",
                        version=version_str,
                        author=author_str,
                        mod_id=item.provider_mod_id,
                    )
                )
            else:
                self.desc_subtitle_label.set_text(
                    translate(
                        "ui.mod_details.version_by_author",
                        version=version_str,
                        author=author_str,
                    )
                )

        self._load_banner_image(item, gen)
        desc_text = (item.description or "").strip()
        if not desc_text:
            desc_text = translate("ui.mod_details.no_description")
        self.reader_container.set_rich_text(desc_text)

        self._deps_page_loaded = False
        self._upstream_rows.clear()
        while child := self.deps_content.get_first_child():
            self.deps_content.remove(child)

        is_offsite = bool(item.is_offsite or getattr(item, "is_github", False) or item.is_github)
        if hasattr(self, "metadata_page") and self.metadata_page:
            self.metadata_page.set_visible(is_offsite)

        self._bind_metadata_page(item)

        target_tab = default_tab or "description"
        if target_tab == "metadata" and not is_offsite:
            target_tab = "description"

        self.view_stack.set_visible_child_name(target_tab)
        if target_tab == "description":
            # GTK otherwise focuses the first selectable label and selects its title.
            self.set_focus(self.btn_origin)
            self.desc_title_label.select_region(0, 0)
            self.desc_subtitle_label.select_region(0, 0)

        if self.view_stack.get_visible_child_name() == "dependencies":
            self._load_dependencies_page_async()

    def _show_toast(self, message: str) -> None:
        self.toast_overlay.add_toast(make_plain_toast(message))

    def _on_desc_box_height_changed(self, height: int) -> None:
        self._desc_box_height = height

    def _bind_metadata_page(self, item: ModItem) -> None:
        prev_resizable = getattr(self, "meta_desc_resizable_box", None)
        if prev_resizable is not None:
            prev_resizable.cleanup()
            self.meta_desc_resizable_box = None
        prev_preview = getattr(self, "meta_preview_view", None)
        if prev_preview is not None:
            prev_preview.cleanup()
            self.meta_preview_view = None
        while child := self.metadata_content.get_first_child():
            self.metadata_content.remove(child)
        self._pending_cover_image = None

        is_offsite = bool(item.is_offsite or getattr(item, "is_github", False) or item.is_github)
        if not is_offsite:
            self._meta_initial_snapshot = None
            self.meta_banner = None
            self.meta_title_row = None
            self.meta_author_row = None
            self.meta_version_row = None
            self.meta_cat_row = None
            self.meta_url_row = None
            self.meta_desc_view = None
            self.meta_preview_view = None
            self.meta_desc_resizable_box = None
            self.meta_choose_img_btn = None
            self.meta_save_btn = None
            return

        self.meta_banner = None

        # Mod Information Group
        info_group = Adw.PreferencesGroup(
            title=translate("ui.mod_details.properties_window.group_info")
        )
        self.metadata_content.append(info_group)

        title_row = Adw.EntryRow(title=translate("ui.mod_details.properties_window.field_title"))
        title_row.set_text(sanitize_display_text(item.title or ""))
        title_row.set_editable(is_offsite)
        info_group.add(title_row)

        author_row = Adw.EntryRow(title=translate("ui.mod_details.properties_window.field_author"))
        author_row.set_text(sanitize_display_text(item.author or ""))
        author_row.set_editable(is_offsite)
        info_group.add(author_row)

        edited_file = item.active_file_name if item.is_offsite else None
        version_row = Adw.EntryRow(
            title=translate("ui.mod_details.properties_window.field_version")
        )
        version_row.set_text(sanitize_display_text(item.active_version or ""))
        version_row.set_editable(is_offsite)
        info_group.add(version_row)

        cat_row = Adw.ComboRow(title=translate("ui.mod_details.properties_window.field_category"))
        cat_model = Gtk.StringList()
        cat_mapping: dict[int, tuple[int, str]] = {}

        cat_model.append(translate("ui.common.none"))
        cat_mapping[0] = (0, "")

        cat_row.set_model(cat_model)
        configure_combo_row_overflow(cat_row, kind=TextKind.TITLE)
        cat_row.set_selected(0)
        cat_row.set_sensitive(is_offsite)
        info_group.add(cat_row)

        game_domain = get_game_domain(self.game_name) or self.game_name
        current_cat_id = item.category_id
        current_cats_str = item.categories
        cat_generation = self._load_generation

        def _load_cats_task() -> list[tuple[int, str]]:
            return list(self.manager.db.get_game_categories(game_domain) or [])

        def _on_cats_loaded(game_cats: list[tuple[int, str]]) -> None:
            if self._closed or self.item is not item or self._load_generation != cat_generation:
                return
            user_changed = cat_row.get_selected() != 0
            selected_idx = 0
            for idx, (cid, cname) in enumerate(game_cats, start=1):
                cat_model.append(cname)
                cat_mapping[idx] = (cid, cname)
                if (current_cat_id and cid == current_cat_id) or (
                    not current_cat_id
                    and current_cats_str
                    and cname.strip().lower() == current_cats_str.strip().lower()
                ):
                    selected_idx = idx
            if not user_changed:
                cat_row.set_selected(selected_idx)
                if self._meta_initial_snapshot is not None:
                    self._meta_initial_snapshot["category_idx"] = int(selected_idx)

        def _on_cats_error(err: Exception) -> None:
            logger.debug("Failed loading game categories: %s", err)

        run_in_background(_load_cats_task, _on_cats_loaded, _on_cats_error)

        url_val = sanitize_display_text(
            getattr(item, "url", None) or getattr(item, "custom_url", None) or ""
        ).strip()
        url_row = Adw.EntryRow(title=translate("ui.mod_details.properties_window.field_source_url"))
        url_row.set_text(url_val)
        url_row.set_editable(is_offsite)

        btn_open_url = icons.create_symbolic_button(
            icons.GENERIC_LINK,
            tooltip_text=translate("ui.mod_details.properties_window.open_source_url_tooltip"),
        )
        btn_open_url.set_valign(Gtk.Align.CENTER)
        btn_open_url.set_sensitive(bool(url_val))

        def _on_open_url_clicked(_btn: Gtk.Button) -> None:
            raw_url = url_row.get_text().strip()
            if raw_url:
                open_url(raw_url)

        btn_open_url.connect("clicked", _on_open_url_clicked)
        url_row.connect(
            "notify::text",
            lambda *_: btn_open_url.set_sensitive(bool(url_row.get_text().strip())),
        )
        url_row.add_suffix(btn_open_url)
        info_group.add(url_row)

        # Media & Description Group
        media_group = Adw.PreferencesGroup(
            title=translate("ui.mod_details.properties_window.group_media")
        )
        self.metadata_content.append(media_group)

        cover_row = Adw.ActionRow(
            title=translate("ui.mod_details.properties_window.field_cover_image"),
            subtitle=translate("ui.mod_details.properties_window.field_cover_subtitle"),
        )
        thumb_frame = Gtk.AspectFrame.new(0.5, 0.5, 16.0 / 9.0, False)
        thumb_frame.set_size_request(80, 45)
        thumb_frame.add_css_class("card")

        thumb_pic = Gtk.Picture()
        thumb_pic.set_size_request(80, 45)
        thumb_pic.set_content_fit(Gtk.ContentFit.CONTAIN)
        thumb_pic.set_can_shrink(True)
        thumb_frame.set_child(thumb_pic)

        thumb_frame.set_visible(False)
        generation = self._load_generation

        def loaded_thumb(_path: Path | None, texture: Any) -> None:
            if self.item is item and self._load_generation == generation and texture:
                thumb_pic.set_paintable(texture)
                thumb_frame.set_visible(True)

        prev_thumb = getattr(self, "_thumb_task", None)
        if prev_thumb is not None:
            self._thumb_task = None
            cancel = getattr(prev_thumb, "cancel", None)
            if callable(cancel):
                cancel()
        self._thumb_task = texture_cache.load_cover_async(
            item.mod_uid, item.picture_url, loaded_thumb, 80, 45
        )

        cover_row.add_prefix(thumb_frame)

        btn_choose_img = Gtk.Button(
            label=translate("ui.mod_details.properties_window.choose_image")
        )
        btn_choose_img.set_valign(Gtk.Align.CENTER)
        btn_choose_img.set_sensitive(is_offsite)

        def _on_choose_image_clicked(_btn: Gtk.Button) -> None:
            file_dialog = getattr(Gtk, "FileDialog", None)
            if not file_dialog:
                return

            fd = Gtk.FileDialog.new()
            fd.set_title(translate("ui.mod_details.properties_window.choose_image"))

            try:
                filters = Gio.ListStore.new(Gtk.FileFilter)
                f_img = Gtk.FileFilter()
                f_img.set_name(translate("ui.mod_details.properties_window.image_filter_name"))
                for pat in (
                    "*.png",
                    "*.jpg",
                    "*.jpeg",
                    "*.webp",
                    "*.bmp",
                    "*.PNG",
                    "*.JPG",
                    "*.JPEG",
                    "*.WEBP",
                ):
                    f_img.add_pattern(pat)
                filters.append(f_img)

                f_all = Gtk.FileFilter()
                f_all.set_name(translate("ui.controllers.mod_actions.ingestion.file_filter_all"))
                f_all.add_pattern("*")
                filters.append(f_all)

                fd.set_filters(filters)
                fd.set_default_filter(f_img)
            except Exception as e:
                logger.debug("Could not configure image FileDialog filters: %s", e)

            def _on_img_finish(_fd: Any, task_res: Any) -> None:
                if self.item is not item or self._load_generation != generation:
                    return
                try:
                    gfile = fd.open_finish(task_res)
                    if not gfile:
                        return
                    p = gfile.get_path()
                    if p:
                        self._pending_cover_image = Path(p)

                        def preview(texture: Any) -> None:
                            if (
                                self.item is item
                                and self._load_generation == generation
                                and texture
                            ):
                                thumb_pic.set_paintable(texture)
                                thumb_frame.set_visible(True)

                        prev_thumb = getattr(self, "_thumb_task", None)
                        if prev_thumb is not None:
                            self._thumb_task = None
                            cancel = getattr(prev_thumb, "cancel", None)
                            if callable(cancel):
                                cancel()
                        self._thumb_task = texture_cache.load_scaled_async(p, preview, 80, 45)
                except Exception as e:
                    logger.debug("Image selection cancelled or failed: %s", e)

            fd.open(self, None, _on_img_finish)

        btn_choose_img.connect("clicked", _on_choose_image_clicked)
        cover_row.add_suffix(btn_choose_img)
        media_group.add(cover_row)

        # Description with Edit / Preview Switcher
        desc_group = Adw.PreferencesGroup(
            title=translate("ui.mod_details.properties_window.field_description")
        )
        self.metadata_content.append(desc_group)

        desc_stack = Gtk.Stack()
        desc_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        desc_stack.set_vhomogeneous(True)
        desc_stack.set_hhomogeneous(True)
        desc_stack.set_hexpand(True)
        desc_stack.set_vexpand(True)

        desc_scroller = Gtk.ScrolledWindow()
        desc_scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        desc_scroller.set_propagate_natural_height(False)
        desc_scroller.set_hexpand(True)
        desc_scroller.set_vexpand(True)
        configure_touch_friendly_nested_scroller(desc_scroller)

        desc_view = Gtk.TextView()
        desc_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        desc_view.set_left_margin(8)
        desc_view.set_right_margin(8)
        desc_view.set_top_margin(8)
        desc_view.set_bottom_margin(8)
        display_description = sanitize_display_text(item.description)
        desc_view.get_buffer().set_text(display_description)
        desc_view.set_editable(is_offsite)
        desc_view.set_cursor_visible(is_offsite)

        desc_scroller.set_child(desc_view)
        desc_stack.add_named(desc_scroller, "edit")

        preview_container = RichTextContainer()
        preview_container.content_box.set_margin_start(10)
        preview_container.content_box.set_margin_end(10)
        preview_container.content_box.set_margin_top(8)
        preview_container.content_box.set_margin_bottom(8)

        preview_scroller = Gtk.ScrolledWindow()
        preview_scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        preview_scroller.set_propagate_natural_height(False)
        preview_scroller.set_hexpand(True)
        preview_scroller.set_vexpand(True)
        configure_touch_friendly_nested_scroller(preview_scroller)
        preview_scroller.set_child(preview_container.content_box)
        preview_vp = preview_scroller.get_child()
        if isinstance(preview_vp, Gtk.Viewport):
            preview_vp.set_scroll_to_focus(False)

        preview_container.set_child(preview_scroller)
        preview_container.set_rich_text(item.description or "")
        desc_stack.add_named(preview_container, "preview")

        desc_resizable_box = ResizableBox(
            desc_stack,
            initial_height=self._desc_box_height,
            on_height_changed=self._on_desc_box_height_changed,
        )

        mode_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        mode_box.add_css_class("linked")

        btn_edit = Gtk.ToggleButton(label=translate("ui.mod_details.properties_window.edit_mode"))
        btn_preview = Gtk.ToggleButton(
            label=translate("ui.mod_details.properties_window.preview_mode"),
            group=btn_edit,
        )
        btn_preview.set_tooltip_text(translate("ui.mod_details.properties_window.preview_tooltip"))

        def _on_mode_toggled(_btn: Gtk.ToggleButton) -> None:
            if btn_preview.get_active():
                buf = desc_view.get_buffer()
                text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
                preview_container.set_rich_text(text)
                desc_stack.set_visible_child_name("preview")
            else:
                desc_stack.set_visible_child_name("edit")

        btn_edit.connect("toggled", _on_mode_toggled)
        btn_preview.connect("toggled", _on_mode_toggled)

        mode_box.append(btn_edit)
        mode_box.append(btn_preview)
        btn_edit.set_active(True)

        desc_group.set_header_suffix(mode_box)
        desc_group.add(desc_resizable_box)

        save_row = Adw.ActionRow(title="")
        btn_save = Gtk.Button(label=translate("ui.mod_details.properties_window.save_changes"))
        btn_save.set_valign(Gtk.Align.CENTER)
        btn_save.add_css_class("suggested-action")

        def _on_save_clicked(_btn: Gtk.Button) -> None:
            new_title = title_row.get_text().strip()
            if not new_title:
                self._show_toast(translate("ui.mod_details.properties_window.title_required"))
                return

            new_author = author_row.get_text().strip()
            new_version = version_row.get_text().strip()
            new_url = url_row.get_text().strip()

            selected_idx = cat_row.get_selected()
            cat_id, cat_name = cat_mapping.get(selected_idx, (0, ""))

            desc_buf = desc_view.get_buffer()
            start_iter = desc_buf.get_start_iter()
            end_iter = desc_buf.get_end_iter()
            edited_desc = desc_buf.get_text(start_iter, end_iter, False).strip()
            raw_desc = item.description or ""
            displayed_desc = sanitize_display_text(raw_desc)
            # Preserve the stored value when the editor only changed its display representation.
            new_desc = (
                raw_desc
                if displayed_desc != raw_desc and edited_desc == displayed_desc.strip()
                else edited_desc
            )

            pending_cover = self._pending_cover_image
            current_picture_url = item.picture_url
            game_name = self.game_name
            btn_save.set_sensitive(False)
            btn_save.set_label(translate("ui.mod_details.properties_window.saving_changes"))

            mod_uid = item.mod_uid
            manager = self.manager

            def save() -> tuple[str | None, tuple[ModIdentity, dict[str, Any]] | None]:
                cover_update = (
                    local_cover_update(mod_uid, pending_cover)
                    if pending_cover
                    else nullcontext(None)
                )
                with cover_update as saved_path:
                    new_picture_url = saved_path.as_uri() if saved_path else current_picture_url
                    linked = manager.update_offsite_metadata(
                        game_name=game_name,
                        mod_uid=mod_uid,
                        name=new_title,
                        version=new_version,
                        author=new_author,
                        category_id=cat_id,
                        description=new_desc,
                        custom_url=new_url or None,
                        picture_url=new_picture_url or None,
                        file_name=edited_file,
                    )
                    return new_picture_url, linked

            def saved(
                result: tuple[str | None, tuple[ModIdentity, dict[str, Any]] | None],
            ) -> None:
                if (
                    self.item is not item
                    or self._load_generation != generation
                    or self.game_name != game_name
                    or config.get_active_game_id() != game_name
                ):
                    return
                new_picture_url, linked = result
                btn_save.set_sensitive(True)
                btn_save.set_label(translate("ui.mod_details.properties_window.save_changes"))
                self._pending_cover_image = None
                if linked is not None:
                    identity, metadata = linked
                    item.update_from_dict(
                        {
                            "source": identity.source,
                            "provider_mod_id": identity.provider_mod_id,
                            "title": metadata["name"],
                            "author": metadata["author"],
                            "category_id": metadata["category_id"],
                            "categories": metadata["category_name"] or "",
                            "url": metadata["custom_url"],
                            "description": metadata["description"],
                            "picture_url": metadata["picture_url"] or "",
                            "files": [{**f, "version": metadata["version"]} for f in item.files],
                        }
                    )
                    self.set_item(item, default_tab="metadata")
                else:
                    update_editable_item(new_picture_url)

                if self.on_item_updated is not None:
                    self.on_item_updated(item)
                parent = self.get_transient_for()
                if parent and hasattr(parent, "reload_mod_item"):
                    parent.reload_mod_item(str(item.mod_uid))
                if parent and hasattr(parent, "details_pane") and parent.details_pane:
                    cur = getattr(parent.details_pane, "current_item", None)
                    if cur and str(getattr(cur, "mod_uid", "")) == str(item.mod_uid):
                        parent.details_pane.bind_item(cur)
                self._show_toast(translate("ui.mod_details.properties_window.save_success"))

            def update_editable_item(new_picture_url: str | None) -> None:
                item.update_from_dict(
                    {
                        "title": new_title,
                        "author": new_author,
                        "category_id": cat_id,
                        "categories": cat_name,
                        "url": new_url,
                        "description": new_desc,
                        "picture_url": new_picture_url,
                    }
                )
                if new_version:
                    for f in item.files:
                        if edited_file and f.get("file_name") != edited_file:
                            continue
                        f["local_version"] = new_version
                        f["version"] = new_version
                    item.invalidate_staging_cache()
                    item.invalidate_file_tree_cache()
                    item.refresh_derived_fields()
                self._meta_initial_snapshot = {
                    "title": new_title,
                    "author": new_author,
                    "version": new_version,
                    "category_idx": int(selected_idx),
                    "url": new_url,
                    "description": edited_desc,
                }

                window_title_str = translate(
                    "ui.mod_details.properties_window.title",
                    title=sanitize_display_text(new_title),
                )
                self.set_title(window_title_str)
                self.window_title.set_title(window_title_str)
                self.reader_container.set_rich_text(
                    new_desc or translate("ui.mod_details.no_description")
                )

            def failed(error: Exception) -> None:
                if self.item is item and self._load_generation == generation:
                    btn_save.set_sensitive(True)
                    btn_save.set_label(translate("ui.mod_details.properties_window.save_changes"))
                    self._show_toast(
                        translate("ui.mod_details.properties_window.save_failed", error=str(error))
                    )

            run_in_background(save, saved, failed)

        btn_save.connect("clicked", _on_save_clicked)
        save_row.add_suffix(btn_save)
        self.metadata_content.append(save_row)

        self.meta_title_row = title_row
        self.meta_author_row = author_row
        self.meta_version_row = version_row
        self.meta_cat_row = cat_row
        self.meta_url_row = url_row
        self.meta_desc_view = desc_view
        self.meta_preview_view = preview_container
        self.meta_desc_resizable_box = desc_resizable_box
        self.meta_choose_img_btn = btn_choose_img
        self.meta_save_btn = btn_save
        self._meta_initial_snapshot = {
            "title": title_row.get_text().strip(),
            "author": author_row.get_text().strip(),
            "version": version_row.get_text().strip(),
            "category_idx": int(cat_row.get_selected()),
            "url": url_row.get_text().strip(),
            "description": display_description.strip(),
        }

    def _has_unsaved_metadata(self) -> bool:
        """Return True if the Metadata tab has uncommitted user edits."""
        snap = self._meta_initial_snapshot
        if self._closed or snap is None or self.meta_title_row is None:
            return False
        if self._pending_cover_image is not None:
            return True
        if self.meta_title_row.get_text().strip() != snap["title"]:
            return True
        if (
            self.meta_author_row is not None
            and self.meta_author_row.get_text().strip() != snap["author"]
        ):
            return True
        if (
            self.meta_version_row is not None
            and self.meta_version_row.get_text().strip() != snap["version"]
        ):
            return True
        if (
            self.meta_cat_row is not None
            and int(self.meta_cat_row.get_selected()) != snap["category_idx"]
        ):
            return True
        if self.meta_url_row is not None and self.meta_url_row.get_text().strip() != snap["url"]:
            return True
        if self.meta_desc_view is not None:
            buf = self.meta_desc_view.get_buffer()
            cur_desc = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False).strip()
            if cur_desc != snap["description"]:
                return True
        return False

    def _prompt_unsaved_metadata(self) -> None:
        """Ask the user before discarding unsaved Metadata tab changes."""
        if self._unsaved_prompt_open:
            return
        self._unsaved_prompt_open = True
        heading = translate("ui.dependency_graph.ignored_dialog.discard_dialog.heading")
        body = ""
        is_alert_dialog = hasattr(Adw, "AlertDialog")
        if is_alert_dialog:
            dialog: Any = Adw.AlertDialog.new(heading, body)
        else:
            dialog = Adw.MessageDialog(transient_for=self, heading=heading, body=body)
        dialog.add_response("cancel", translate("ui.common.cancel"))
        dialog.add_response(
            "discard", translate("ui.dependency_graph.ignored_dialog.discard_dialog.discard_btn")
        )
        dialog.set_response_appearance("discard", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def _on_response(_dlg: Any, response: str) -> None:
            self._unsaved_prompt_open = False
            if response == "discard":
                self._discard_confirmed = True
                self.close()

        dialog.connect("response", _on_response)
        if is_alert_dialog:
            dialog.present(self)
        else:
            dialog.present()

    def _on_properties_close(self, _win: Any) -> bool:
        if self._closed:
            return False
        if not self._discard_confirmed and self._has_unsaved_metadata():
            self._prompt_unsaved_metadata()
            return True
        self._closed = True
        self._load_generation += 1
        self._deps_loading_delay.cancel()
        self._deps_scroll_restorer.cancel()
        if ModPropertiesWindow._instance is self:
            ModPropertiesWindow._instance = None
        if self._unsub_deps is not None:
            try:
                self._unsub_deps()
            except Exception as e:
                logger.debug("Failed to unsubscribe DependenciesUpdated: %s", e)
            self._unsub_deps = None
        if getattr(self, "pane", None):
            self.pane.bind_item(None)
        if getattr(self, "reader_container", None) is not None:
            self.reader_container.cleanup()
        resizable_box = getattr(self, "meta_desc_resizable_box", None)
        if resizable_box is not None:
            resizable_box.cleanup()
            self.meta_desc_resizable_box = None
        preview_view = getattr(self, "meta_preview_view", None)
        if preview_view is not None:
            preview_view.cleanup()
            self.meta_preview_view = None
        self._cancel_cover_tasks()
        self._banner.reset()
        if self._owns_manager:
            self._owns_manager = False
            _close_owned_manager(self.manager)
        return False

    def close(self) -> None:
        """Override close to ensure cleanup executes even in unmapped headless environments."""
        if self._on_properties_close(self):
            return
        super().close()

    def select_mod_by_id(self, mod_uid: str) -> bool:
        """Forward mod selection to the main application window."""
        parent = self.get_transient_for()
        if parent and hasattr(parent, "select_mod_by_id"):
            res = parent.select_mod_by_id(mod_uid)
            parent.present()
            return res
        return False

    def _load_dependencies_page_async(self) -> None:
        """Fetch dependency details in the background and render the UI smoothly."""
        self._current_load_task_id += 1
        task_id = self._current_load_task_id

        def _show_loading() -> None:
            spinner_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
            spinner_box.set_halign(Gtk.Align.CENTER)
            spinner_box.set_valign(Gtk.Align.CENTER)
            spinner_box.set_margin_top(48)
            spinner_box.set_margin_bottom(48)

            spinner = Gtk.Spinner(spinning=True)
            spinner.set_size_request(32, 32)
            spinner_box.append(spinner)

            lbl = Gtk.Label(
                label=translate(
                    "ui.mod_details.properties_window.loading_dependencies",
                    default="Loading dependency details…",
                )
            )
            lbl.add_css_class("dim-label")
            spinner_box.append(lbl)
            self.deps_content.append(spinner_box)

        if not self._deps_page_loaded:
            while child := self.deps_content.get_first_child():
                self.deps_content.remove(child)
            self._deps_loading_delay.start(_show_loading)

        target_mod_uid = str(self.item.mod_uid)
        target_game = self.game_name

        def _bg_fetch():
            fw_overrides = self.manager.get_framework_overrides(target_game)
            mod_override = fw_overrides.get(target_mod_uid)
            core_ids = self.manager.get_core_mod_uids(target_game)
            util_ids = self.manager.get_utility_mod_uids(target_game)
            is_detected_core = target_mod_uid in core_ids
            is_detected_utility = target_mod_uid in util_ids

            reqs = self.manager.get_dependency_status(target_game, target_mod_uid)
            dlcs = self.manager.get_mod_dlc_requirements(target_game, target_mod_uid)
            dependents = self.manager.get_dependents_for_mod(target_game, target_mod_uid)
            target_aliases = self.manager.get_aliases_for_target(target_game, target_mod_uid)

            game_dom = get_game_domain(target_game)
            installed_summaries = self.manager.db.get_installed_mod_summaries(game_dom)
            unresolved = self.manager.get_unresolved_external_requirements(target_game)

            installed_map = {
                str(m.get("mod_uid")): str(m.get("title") or "")
                for m in installed_summaries
                if m.get("mod_uid")
            }
            for u in unresolved:
                u_id = str(u.get("mod_uid"))
                u_title = str(u.get("title") or u.get("name") or f"Mod #{u_id}")
                if u_id not in installed_map:
                    installed_map[u_id] = u_title

            seen_ids = set()
            search_candidates = []
            for m in installed_summaries:
                m_id = str(m.get("mod_uid"))
                if m_id and m_id != target_mod_uid and m_id not in seen_ids:
                    seen_ids.add(m_id)
                    search_candidates.append(
                        {
                            "mod_uid": m_id,
                            "provider_mod_id": m.get("provider_mod_id"),
                            "source": m.get("source"),
                            "title": str(m.get("title") or f"Mod #{m_id}"),
                            "name": str(m.get("title") or f"Mod #{m_id}"),
                            "status": str(m.get("status") or ModStatus.INSTALLED),
                        }
                    )
            for u in unresolved:
                u_id = str(u.get("mod_uid"))
                u_title = str(u.get("title") or u.get("name") or f"Mod #{u_id}")
                if u_id and u_id != target_mod_uid and u_id not in seen_ids:
                    seen_ids.add(u_id)
                    search_candidates.append(
                        {
                            "mod_uid": u_id,
                            "provider_mod_id": u.get("provider_mod_id"),
                            "source": u.get("source"),
                            "title": u_title,
                            "name": u_title,
                            "status": EXTERNAL_OR_MISSING_STATUS,
                        }
                    )

            return {
                "fw_overrides": fw_overrides,
                "mod_override": mod_override,
                "is_detected_core": is_detected_core,
                "is_detected_utility": is_detected_utility,
                "is_fw_override": mod_override,
                "is_detected_fw": is_detected_core or is_detected_utility,
                "reqs": reqs,
                "dlcs": dlcs,
                "dependents": dependents,
                "installed_map": installed_map,
                "target_aliases": target_aliases,
                "search_candidates": search_candidates,
            }

        def _on_fetched(data: dict[str, Any]):
            if self._closed or task_id != self._current_load_task_id:
                return
            self._deps_loading_delay.cancel()
            saved_vpos = None
            if hasattr(self, "deps_scrolled") and self.deps_scrolled:
                v_adj = self.deps_scrolled.get_vadjustment()
                if v_adj:
                    saved_vpos = v_adj.get_value()

            self._deps_page_loaded = True
            while child := self.deps_content.get_first_child():
                self.deps_content.remove(child)
            self._render_dependencies_page(self.deps_content, data)

            if saved_vpos is not None and hasattr(self, "deps_scrolled") and self.deps_scrolled:
                self._deps_scroll_restorer.restore(
                    self.deps_scrolled,
                    saved_vpos,
                    mapped=bool(getattr(self.deps_scrolled, "get_mapped", lambda: True)()),
                    guard=lambda: not self._closed and task_id == self._current_load_task_id,
                )

        def _on_fetch_error(err: Exception) -> None:
            logger.error("Failed loading dependencies page: %s", err, exc_info=True)
            if self._closed or task_id != self._current_load_task_id:
                return
            self._deps_loading_delay.cancel()
            if not self._deps_page_loaded:
                while child := self.deps_content.get_first_child():
                    self.deps_content.remove(child)
            self._show_toast(str(err))

        run_in_background(_bg_fetch, _on_fetched, _on_fetch_error)

    def _build_classification_section(self, data: dict[str, Any]) -> Adw.PreferencesGroup:
        """Build the mod classification (Core / Utility tier) preferences group."""
        fw_group = Adw.PreferencesGroup(
            title=translate("ui.mod_details.properties_window.classification_group"),
            description=translate("ui.mod_details.properties_window.classification_desc"),
        )

        mod_override = data.get("mod_override")
        is_detected_core = bool(data.get("is_detected_core"))
        is_detected_utility = bool(data.get("is_detected_utility"))

        core_subtitle = (
            "Forces this mod to be categorized as a foundational engine extender / core mod"
        )
        if mod_override in (2, "2", ModTier.ENGINE, "core"):
            core_subtitle += " (Manual Override)"
        elif mod_override is None and is_detected_core:
            core_subtitle += " (Auto-detected)"

        utility_subtitle = "Forces this mod to be categorized as a shared utility / helper library"
        if mod_override in (1, "1", ModTier.UTILITY):
            utility_subtitle += " (Manual Override)"
        elif mod_override is None and is_detected_utility:
            utility_subtitle += " (Auto-detected)"

        sw_core = Adw.SwitchRow(
            title=translate("ui.mod_details.properties_window.core_tier_title"),
            subtitle=core_subtitle,
        )
        sw_utility = Adw.SwitchRow(
            title=translate("ui.mod_details.properties_window.utility_tier_title"),
            subtitle=utility_subtitle,
        )

        if mod_override is not None:
            sw_core.set_active(mod_override in (2, "2", ModTier.ENGINE, "core"))
            sw_utility.set_active(mod_override in (1, "1", ModTier.UTILITY))
        else:
            sw_core.set_active(is_detected_core)
            sw_utility.set_active(is_detected_utility)

        _updating_switches = False

        def _apply_tier(val: int | None) -> None:
            m_id = str(self.item.mod_uid)
            g_name = self.game_name
            gen = self._load_generation
            self._suppress_deps_event = True

            def _worker() -> None:
                if val is not None:
                    self.manager.set_framework_override(g_name, m_id, val)
                else:
                    self.manager.remove_framework_override(g_name, m_id)

            def _done(_res: Any) -> None:
                self._suppress_deps_event = False
                if self._closed or self._load_generation != gen:
                    return
                self.item.invalidate_requirements_cache()
                self._load_dependencies_page_async()

            def _err(err: Exception) -> None:
                self._suppress_deps_event = False
                logger.error("Failed updating classification override: %s", err, exc_info=True)
                if not self._closed:
                    self._show_toast(str(err))

            run_in_background(_worker, _done, _err)

        def _on_core_toggled(switch: Adw.SwitchRow, _pspec: Any) -> None:
            nonlocal _updating_switches
            if _updating_switches:
                return
            active = switch.get_active()
            _updating_switches = True
            try:
                if active:
                    sw_utility.set_active(False)
                    _apply_tier(2)
                else:
                    _apply_tier(0)
            finally:
                _updating_switches = False

        def _on_utility_toggled(switch: Adw.SwitchRow, _pspec: Any) -> None:
            nonlocal _updating_switches
            if _updating_switches:
                return
            active = switch.get_active()
            _updating_switches = True
            try:
                if active:
                    sw_core.set_active(False)
                    _apply_tier(1)
                else:
                    _apply_tier(0)
            finally:
                _updating_switches = False

        sw_core.connect("notify::active", _on_core_toggled)
        sw_utility.connect("notify::active", _on_utility_toggled)
        fw_group.add(sw_core)
        fw_group.add(sw_utility)

        if mod_override is not None:
            btn_reset_tier = Gtk.Button(
                label=translate("ui.mod_details.properties_window.reset_tier_button")
            )
            btn_reset_tier.set_valign(Gtk.Align.CENTER)
            btn_reset_tier.add_css_class("flat")
            btn_reset_tier.set_tooltip_text(
                translate("ui.mod_details.properties_window.reset_tier_tooltip")
            )

            def _on_reset_clicked(_btn: Gtk.Button) -> None:
                _apply_tier(None)

            btn_reset_tier.connect("clicked", _on_reset_clicked)
            reset_row = Adw.ActionRow(
                title=translate("ui.mod_details.properties_window.manual_override_title"),
                subtitle=translate("ui.mod_details.properties_window.manual_override_sub"),
            )
            reset_row.add_suffix(btn_reset_tier)
            fw_group.add(reset_row)

        return fw_group

    def _open_fulfill_requirement_dialog(
        self,
        req_id: str,
        req_name: str,
        search_candidates: list[dict[str, Any]],
    ) -> None:
        """Open a requirement-centric dialog to fulfill requirement X with installed mod Y."""
        dlg = Adw.Dialog()
        dlg.set_title(
            translate("ui.mod_details.properties_window.fulfill_dialog_title", name=req_name)
        )
        dlg.set_content_width(460)
        dlg.set_content_height(340)

        toolbar_view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        toolbar_view.add_top_bar(header)

        content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        content_box.set_margin_top(12)
        content_box.set_margin_bottom(12)
        content_box.set_margin_start(16)
        content_box.set_margin_end(16)

        form_group = Adw.PreferencesGroup()
        selected_mod: dict[str, str] = {"id": "", "name": ""}

        def _on_mod_chosen(chosen: dict[str, Any]) -> None:
            selected_mod["id"] = str(chosen.get("mod_uid") or "")
            selected_mod["name"] = str(chosen.get("name") or chosen.get("title") or "")
            btn_apply.set_sensitive(bool(selected_mod["id"]))

        picker = SearchPickerRow(
            placeholder_text=translate("ui.mod_details.properties_window.search_mods_placeholder"),
            items=[c for c in search_candidates if str(c.get("mod_uid")) != req_id],
            on_item_selected=_on_mod_chosen,
        )
        form_group.add(picker)

        sw_global = Adw.SwitchRow()
        sw_global.set_use_markup(False)
        sw_global.set_title_lines(2)
        sw_global.set_subtitle_lines(2)
        sw_global.set_title(
            translate("ui.mod_details.properties_window.fulfill_scope_all", name=req_name)
        )
        sw_global.set_subtitle(
            translate(
                "ui.mod_details.properties_window.fulfill_scope_this",
                mod_title=self.item.title,
            )
        )
        sw_global.set_active(True)
        form_group.add(sw_global)
        content_box.append(form_group)

        btn_apply = Gtk.Button(
            child=icons.create_symbolic_button_content(
                icons.DEPENDENCY_ALIAS,
                translate("ui.mod_details.properties_window.add_alias_button"),
            )
        )
        btn_apply.add_css_class("suggested-action")
        btn_apply.set_halign(Gtk.Align.END)
        btn_apply.set_sensitive(False)

        def _on_apply(_btn: Gtk.Button) -> None:
            target_id = selected_mod["id"]
            if not target_id:
                return
            target_name = selected_mod["name"] or f"Mod #{target_id}"
            is_glob = sw_global.get_active()
            btn_apply.set_sensitive(False)
            game_name = self.game_name
            mod_uid = str(self.item.mod_uid)
            gen = self._load_generation
            self._suppress_deps_event = True

            def _task() -> None:
                self.manager.set_dependency_alias(
                    game_name=game_name,
                    source_mod_uid=req_id,
                    target_mod_uid=target_id,
                    target_mod_name=target_name,
                    is_global=is_glob,
                    scoped_mod_uid="" if is_glob else mod_uid,
                    notes=req_name,
                )

            def _done(_res: Any) -> None:
                self._suppress_deps_event = False
                dlg.close()
                if self._closed or self._load_generation != gen:
                    return
                self.item.invalidate_requirements_cache()
                self._load_dependencies_page_async()

            def _err(err: Exception) -> None:
                self._suppress_deps_event = False
                logger.error("Failed setting dependency alias: %s", err, exc_info=True)
                if not self._closed:
                    btn_apply.set_sensitive(True)
                    self._show_toast(str(err))

            run_in_background(_task, _done, _err)

        btn_apply.connect("clicked", _on_apply)
        content_box.append(btn_apply)

        toolbar_view.set_content(content_box)
        dlg.set_child(toolbar_view)
        dlg.present(self)

    def _build_upstream_requirements_section(self, data: dict[str, Any]) -> Adw.PreferencesGroup:
        """Build the flattened upstream requirements and inline overrides preferences group."""
        reqs = data.get("reqs") or []
        search_candidates = data.get("search_candidates") or []

        up_group = Adw.PreferencesGroup()
        up_group.set_title(translate("ui.mod_details.properties_window.upstream_group"))
        up_group.set_description(translate("ui.mod_details.properties_window.upstream_desc"))

        header_row = Adw.ActionRow(
            title=translate("ui.mod_details.properties_window.requirements_overrides_title"),
            subtitle=translate("ui.mod_details.properties_window.requirements_overrides_sub"),
        )
        btn_revert_defaults = Gtk.Button()
        btn_revert_defaults.set_child(icons.create_symbolic_icon(icons.RESTORE_DEFAULTS))
        btn_revert_defaults.set_valign(Gtk.Align.CENTER)
        btn_revert_defaults.add_css_class("flat")
        btn_revert_defaults.add_css_class("header-icon-btn")
        btn_revert_defaults.set_tooltip_text(
            translate("ui.mod_details.properties_window.revert_tooltip")
        )

        def _on_revert_clicked(_btn: Gtk.Button) -> None:
            btn_revert_defaults.set_sensitive(False)
            game_name = self.game_name
            mod_uid = str(self.item.mod_uid)
            gen = self._load_generation
            self._suppress_deps_event = True

            def _revert_bg():
                self.manager.revert_to_default_requirements(game_name, mod_uid)

            def _on_revert_done(_res):
                self._suppress_deps_event = False
                if self._closed or self._load_generation != gen:
                    return
                btn_revert_defaults.set_sensitive(True)
                self.item.invalidate_requirements_cache()
                self._load_dependencies_page_async()

            def _on_revert_err(err: Exception) -> None:
                self._suppress_deps_event = False
                logger.error("Failed reverting requirements: %s", err, exc_info=True)
                if not self._closed:
                    btn_revert_defaults.set_sensitive(True)
                    self._show_toast(str(err))

            run_in_background(_revert_bg, _on_revert_done, _on_revert_err)

        btn_revert_defaults.connect("clicked", _on_revert_clicked)
        header_row.add_suffix(btn_revert_defaults)
        up_group.add(header_row)

        if not reqs:
            empty_row = Adw.ActionRow(
                title=translate("ui.mod_details.properties_window.no_requirements")
            )
            empty_row.add_css_class("dim-label")
            up_group.add(empty_row)
        else:
            self._upstream_rows.clear()
            for r in reqs:
                req_id = str(r.get("req_mod_uid") or "")
                disp_id = str(r.get("provider_mod_id") or req_id)
                is_aliased = bool(r.get("is_aliased"))
                orig_name = str(r.get("req_mod_name") or f"Mod {disp_id}")
                effective_id = str(
                    r.get("effective_req_uid") or r.get("replacement_mod_uid") or req_id
                )
                if is_aliased:
                    disp_title = (
                        r.get("local_mod_title") or r.get("replacement_mod_name") or orig_name
                    )
                    base_sub = r.get("notes") or f"ID: {disp_id}"
                    disp_subtitle = translate(
                        "ui.mod_details.properties_window.satisfied_by_alias_sub",
                        orig_name=orig_name,
                        base_sub=base_sub,
                    )
                else:
                    disp_title = orig_name
                    disp_subtitle = r.get("notes") or f"ID: {disp_id}"

                is_ign = bool(r.get("is_ignored"))
                is_opt = bool(r.get("is_optional_override") or r.get("is_optional"))
                ign_tag = translate("ui.dependency_graph.status_ignored", default="Ignored")
                opt_tag = translate("ui.batch_requirements.optional_label", default="Optional")
                effective_sub = disp_subtitle
                if is_ign:
                    effective_sub = f"{disp_subtitle} • {ign_tag}"
                elif is_opt:
                    effective_sub = f"{disp_subtitle} • {opt_tag}"

                row_title = str(disp_title)
                row = Adw.ActionRow()
                if is_aliased:
                    row.add_prefix(icons.create_symbolic_icon(icons.DEPENDENCY_ALIAS))
                configure_action_row_overflow(
                    row,
                    title=row_title,
                    subtitle=str(effective_sub),
                    title_lines=1,
                    subtitle_lines=1,
                )
                self._upstream_rows[req_id] = row

                # Inline segmented toggle: Required | Optional | Ignored
                seg_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
                seg_box.add_css_class("linked")
                seg_box.set_valign(Gtk.Align.CENTER)

                req_label = translate("ui.mod_details.properties_window.rule_required")
                btn_req = Gtk.ToggleButton(
                    child=icons.create_symbolic_icon(icons.REQUIRED_DEPENDENCY),
                    tooltip_text=req_label,
                )
                btn_req.update_property([Gtk.AccessibleProperty.LABEL], [req_label])

                opt_label = translate("ui.mod_details.properties_window.rule_optional")
                btn_opt = Gtk.ToggleButton(
                    child=icons.create_symbolic_icon(icons.OPTIONAL_DEPENDENCY),
                    tooltip_text=opt_label,
                    group=btn_req,
                )
                btn_opt.update_property([Gtk.AccessibleProperty.LABEL], [opt_label])

                ign_label = translate("ui.mod_details.properties_window.rule_ignored")
                btn_ign = Gtk.ToggleButton(
                    child=icons.create_symbolic_icon(icons.IGNORED_DEPENDENCY),
                    tooltip_text=ign_label,
                    group=btn_req,
                )
                btn_ign.update_property([Gtk.AccessibleProperty.LABEL], [ign_label])

                if is_ign:
                    btn_ign.set_active(True)
                elif is_opt:
                    btn_opt.set_active(True)
                else:
                    btn_req.set_active(True)

                def _make_seg_callback(
                    r_id: str,
                    b_opt: Gtk.ToggleButton,
                    b_ign: Gtk.ToggleButton,
                    act_row: Adw.ActionRow,
                    orig_sub: str,
                    raw_title: str,
                ):
                    def _on_toggled(btn: Gtk.ToggleButton) -> None:
                        if not btn.get_active():
                            return
                        ign_active = b_ign.get_active()
                        opt_active = b_opt.get_active()
                        game_name = self.game_name
                        mod_uid = self.item.mod_uid
                        gen = self._load_generation
                        seq = self._req_override_seq.get(r_id, 0) + 1
                        self._req_override_seq[r_id] = seq
                        self._suppress_deps_event = True

                        def _task() -> None:
                            self.manager.set_requirement_override(
                                game_name,
                                mod_uid,
                                r_id,
                                ign_active,
                                opt_active,
                            )

                        def _done(_res: Any) -> None:
                            self._suppress_deps_event = False
                            if (
                                self._closed
                                or self._load_generation != gen
                                or self._req_override_seq.get(r_id) != seq
                            ):
                                return
                            self.item.invalidate_requirements_cache()
                            sub = orig_sub
                            if ign_active:
                                sub = f"{orig_sub} • {ign_tag}"
                            elif opt_active:
                                sub = f"{orig_sub} • {opt_tag}"
                            configure_action_row_overflow(
                                act_row,
                                subtitle=sub,
                                title_lines=1,
                                subtitle_lines=1,
                                tooltip=f"{sanitize_display_text(raw_title)}\n{sanitize_display_text(sub)}",
                            )

                        def _err(err: Exception) -> None:
                            self._suppress_deps_event = False
                            logger.error(
                                "Failed updating requirement override: %s", err, exc_info=True
                            )
                            if not self._closed:
                                self._show_toast(str(err))

                        run_in_background(_task, _done, _err)

                    return _on_toggled

                seg_cb = _make_seg_callback(
                    req_id, btn_opt, btn_ign, row, str(disp_subtitle), row_title
                )
                btn_req.connect("toggled", seg_cb)
                btn_opt.connect("toggled", seg_cb)
                btn_ign.connect("toggled", seg_cb)

                seg_box.append(btn_req)
                seg_box.append(btn_opt)
                seg_box.append(btn_ign)
                row.add_suffix(seg_box)

                # Inline [⇄ Fulfill with...] button
                btn_fulfill = icons.create_symbolic_button(
                    icons.DEPENDENCY_ALIAS,
                    tooltip_text=translate("ui.mod_details.properties_window.fulfill_with_tooltip"),
                )
                btn_fulfill.set_valign(Gtk.Align.CENTER)
                btn_fulfill.connect(
                    "clicked",
                    lambda _b, rid=req_id, rname=orig_name: self._open_fulfill_requirement_dialog(
                        rid, rname, search_candidates
                    ),
                )
                row.add_suffix(btn_fulfill)

                if is_aliased:
                    btn_clear_alias = icons.create_symbolic_button(
                        icons.REMOVE_ALIAS,
                        tooltip_text=translate(
                            "ui.mod_details.properties_window.clear_alias_tooltip"
                        ),
                    )
                    btn_clear_alias.set_valign(Gtk.Align.CENTER)

                    def _on_clear_alias(
                        _b: Gtk.Button,
                        rid: str = req_id,
                        tid: str = effective_id,
                        btn_ref: Gtk.Button = btn_clear_alias,
                    ) -> None:
                        btn_ref.set_sensitive(False)
                        game_name = self.game_name
                        mod_uid = str(self.item.mod_uid)
                        gen = self._load_generation
                        self._suppress_deps_event = True

                        def _task() -> None:
                            self.manager.remove_dependency_alias(
                                game_name,
                                rid,
                                is_global=True,
                                target_mod_uid=tid or None,
                            )
                            self.manager.remove_dependency_alias(
                                game_name,
                                rid,
                                is_global=False,
                                scoped_mod_uid=mod_uid,
                                target_mod_uid=tid or None,
                            )

                        def _done(_res: Any) -> None:
                            self._suppress_deps_event = False
                            if self._closed or self._load_generation != gen:
                                return
                            btn_ref.set_sensitive(True)
                            self.item.invalidate_requirements_cache()
                            self._load_dependencies_page_async()

                        def _err(err: Exception) -> None:
                            self._suppress_deps_event = False
                            logger.error("Failed clearing dependency alias: %s", err, exc_info=True)
                            if not self._closed:
                                btn_ref.set_sensitive(True)
                                self._show_toast(str(err))

                        run_in_background(_task, _done, _err)

                    btn_clear_alias.connect("clicked", _on_clear_alias)
                    row.add_suffix(btn_clear_alias)

                # Inline Delete / Reset requirement button
                is_custom = bool(r.get("is_custom"))
                del_btn = icons.create_symbolic_button(
                    icons.DELETE,
                    css_classes=["destructive-action"],
                    tooltip_text=translate("ui.mod_details.properties_window.delete_req_tooltip"),
                )
                del_btn.set_valign(Gtk.Align.CENTER)

                def _on_delete_req(
                    _btn: Gtk.Button,
                    r_id: str = req_id,
                    custom: bool = is_custom,
                    btn_ref: Gtk.Button = del_btn,
                ) -> None:
                    btn_ref.set_sensitive(False)
                    game_name = self.game_name
                    mod_uid = str(self.item.mod_uid)
                    gen = self._load_generation
                    self._suppress_deps_event = True

                    def _task() -> None:
                        if custom:
                            self.manager.remove_custom_mod_requirement(game_name, mod_uid, r_id)
                        else:
                            self.manager.delete_mod_requirement(game_name, mod_uid, r_id)

                    def _done(_res: Any) -> None:
                        self._suppress_deps_event = False
                        if self._closed or self._load_generation != gen:
                            return
                        btn_ref.set_sensitive(True)
                        self.item.invalidate_requirements_cache()
                        self._load_dependencies_page_async()

                    def _err(err: Exception) -> None:
                        self._suppress_deps_event = False
                        logger.error("Failed removing mod requirement: %s", err, exc_info=True)
                        if not self._closed:
                            btn_ref.set_sensitive(True)
                            self._show_toast(str(err))

                    run_in_background(_task, _done, _err)

                del_btn.connect("clicked", _on_delete_req)
                row.add_suffix(del_btn)

                up_group.add(row)

        return up_group

    def _build_add_requirement_section(self, data: dict[str, Any]) -> Adw.PreferencesGroup:
        """Build the unified section for adding a custom prerequisite (Library vs External)."""
        search_candidates = data.get("search_candidates") or []

        add_group = Adw.PreferencesGroup(
            title=translate("ui.mod_details.properties_window.add_prerequisite_group"),
            description=translate("ui.mod_details.properties_window.add_prerequisite_desc"),
        )

        mode_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        mode_box.add_css_class("linked")
        mode_box.set_valign(Gtk.Align.CENTER)

        btn_mode_lib = Gtk.ToggleButton(
            label=translate("ui.mod_details.properties_window.prereq_mode_library")
        )
        btn_mode_ext = Gtk.ToggleButton(
            label=translate("ui.mod_details.properties_window.prereq_mode_external"),
            group=btn_mode_lib,
        )
        btn_mode_lib.set_active(True)
        mode_box.append(btn_mode_lib)
        mode_box.append(btn_mode_ext)
        add_group.set_header_suffix(mode_box)

        def _on_custom_picked(chosen: dict[str, Any]) -> None:
            req_id_row.set_text(str(chosen.get("mod_uid") or ""))
            req_name_row.set_text(str(chosen.get("name") or chosen.get("title") or ""))

        add_picker = SearchPickerRow(
            placeholder_text=translate("ui.mod_details.properties_window.search_mods_placeholder"),
            items=search_candidates,
            on_item_selected=_on_custom_picked,
        )
        add_group.add(add_picker)

        req_id_row = Adw.EntryRow(title=translate("ui.mod_details.properties_window.req_id_label"))
        req_id_row.set_visible(False)
        add_group.add(req_id_row)

        req_name_row = Adw.EntryRow(
            title=translate("ui.mod_details.properties_window.req_name_label")
        )
        req_name_row.set_visible(False)
        add_group.add(req_name_row)

        def _on_prereq_mode_toggled(_btn: Gtk.ToggleButton) -> None:
            is_ext = btn_mode_ext.get_active()
            add_picker.set_visible(not is_ext)
            req_id_row.set_visible(is_ext)
            req_name_row.set_visible(is_ext)

        btn_mode_lib.connect("toggled", _on_prereq_mode_toggled)
        btn_mode_ext.connect("toggled", _on_prereq_mode_toggled)

        sw_req_opt = Adw.SwitchRow(
            title=translate("ui.mod_details.properties_window.treat_optional_title"),
            subtitle=translate("ui.mod_details.properties_window.treat_optional_sub"),
        )
        add_group.add(sw_req_opt)

        req_notes_row = Adw.EntryRow(
            title=translate("ui.mod_details.properties_window.notes_label")
        )
        add_group.add(req_notes_row)

        add_btn_row = Adw.ActionRow(title="")
        btn_add_req = Gtk.Button(
            child=icons.create_symbolic_button_content(
                icons.ADD_DEPENDENCY, translate("ui.mod_details.properties_window.add_req_btn")
            )
        )
        btn_add_req.set_valign(Gtk.Align.CENTER)
        btn_add_req.add_css_class("suggested-action")

        def _on_add_req_clicked(_btn: Gtk.Button) -> None:
            r_id = req_id_row.get_text().strip()
            if not r_id:
                return
            r_name = req_name_row.get_text().strip()
            r_notes = req_notes_row.get_text().strip()
            r_opt = sw_req_opt.get_active()
            game_name = self.game_name
            mod_uid = str(self.item.mod_uid)
            gen = self._load_generation
            btn_add_req.set_sensitive(False)
            self._suppress_deps_event = True

            def _task() -> None:
                self.manager.add_custom_mod_requirement(
                    game_name,
                    mod_uid,
                    r_id,
                    req_mod_name=r_name,
                    notes=r_notes,
                    is_optional=r_opt,
                )

            def _done(_res: Any) -> None:
                self._suppress_deps_event = False
                if self._closed or self._load_generation != gen:
                    return
                btn_add_req.set_sensitive(True)
                req_id_row.set_text("")
                req_name_row.set_text("")
                req_notes_row.set_text("")
                sw_req_opt.set_active(False)
                add_picker.clear()
                self.item.invalidate_requirements_cache()
                self._load_dependencies_page_async()

            def _err(err: Exception) -> None:
                self._suppress_deps_event = False
                logger.error("Failed adding custom requirement: %s", err, exc_info=True)
                if not self._closed:
                    btn_add_req.set_sensitive(True)
                    self._show_toast(str(err))

            run_in_background(_task, _done, _err)

        btn_add_req.connect("clicked", _on_add_req_clicked)
        add_btn_row.add_suffix(btn_add_req)
        add_group.add(add_btn_row)
        return add_group

    def _build_aliases_section(
        self, data: dict[str, Any], target_mod_uid: str
    ) -> Adw.PreferencesGroup:
        """Build the section for configuring replacement aliases satisfied by this mod."""
        target_aliases = data.get("target_aliases") or []
        search_candidates = data.get("search_candidates") or []
        installed_map = data.get("installed_map") or {}

        alias_group = Adw.PreferencesGroup(
            title=translate("ui.mod_details.properties_window.aliases_group"),
            description=translate("ui.mod_details.properties_window.aliases_desc"),
        )

        if target_aliases:
            for alias in target_aliases:
                src_id = str(alias.get("source_mod_uid"))
                src_disp = str(alias.get("source_provider_mod_id") or src_id)
                is_glob = bool(alias.get("is_global"))
                scope = str(alias.get("scoped_mod_uid") or "")
                scope_disp = str(alias.get("scoped_provider_mod_id") or scope)
                src_title = installed_map.get(src_id) or alias.get("notes") or f"Mod #{src_disp}"

                scope_label = (
                    translate("ui.mod_details.properties_window.scope_global")
                    if is_glob
                    else translate(
                        "ui.mod_details.properties_window.scope_scoped", mod_id=scope_disp
                    )
                )
                alias_row = Adw.ActionRow()
                configure_action_row_overflow(
                    alias_row,
                    title=translate(
                        "ui.mod_details.properties_window.replaces_title",
                        title=src_title,
                    ),
                    subtitle=translate(
                        "ui.mod_details.properties_window.replaces_subtitle",
                        id=src_disp,
                        scope=scope_label,
                    ),
                    title_lines=1,
                    subtitle_lines=1,
                )
                del_alias_btn = icons.create_symbolic_button(
                    icons.REMOVE_ALIAS,
                    css_classes=["destructive-action"],
                    tooltip_text=translate("ui.mod_details.properties_window.remove_alias_tooltip"),
                )
                del_alias_btn.set_valign(Gtk.Align.CENTER)

                def _on_del_alias(
                    _btn: Gtk.Button,
                    s_id=src_id,
                    is_g=is_glob,
                    sc=scope,
                    btn_ref: Gtk.Button = del_alias_btn,
                ) -> None:
                    btn_ref.set_sensitive(False)
                    game_name = self.game_name
                    gen = self._load_generation
                    self._suppress_deps_event = True

                    def _task() -> None:
                        self.manager.remove_dependency_alias(
                            game_name,
                            s_id,
                            is_global=is_g,
                            scoped_mod_uid=sc,
                            target_mod_uid=target_mod_uid,
                        )

                    def _done(_res: Any) -> None:
                        self._suppress_deps_event = False
                        if self._closed or self._load_generation != gen:
                            return
                        btn_ref.set_sensitive(True)
                        self.item.invalidate_requirements_cache()
                        self._load_dependencies_page_async()

                    def _err(err: Exception) -> None:
                        self._suppress_deps_event = False
                        logger.error("Failed removing dependency alias: %s", err, exc_info=True)
                        if not self._closed:
                            btn_ref.set_sensitive(True)
                            self._show_toast(str(err))

                    run_in_background(_task, _done, _err)

                del_alias_btn.connect("clicked", _on_del_alias)
                alias_row.add_suffix(del_alias_btn)
                alias_group.add(alias_row)
        else:
            empty_alias_row = Adw.ActionRow(
                title=translate("ui.mod_details.properties_window.no_aliases")
            )
            empty_alias_row.add_css_class("dim-label")
            alias_group.add(empty_alias_row)

        add_alias_expander = Adw.ExpanderRow(
            title=translate("ui.mod_details.properties_window.add_alias_title"),
            subtitle=translate("ui.mod_details.properties_window.add_alias_subtitle"),
        )

        def _on_alias_source_picked(chosen: dict[str, Any]) -> None:
            source_id_row.set_text(str(chosen.get("mod_uid") or ""))
            source_name_row.set_text(str(chosen.get("name") or chosen.get("title") or ""))

        alias_picker = SearchPickerRow(
            placeholder_text=translate(
                "ui.mod_details.properties_window.search_replaces_placeholder"
            ),
            items=search_candidates,
            on_item_selected=_on_alias_source_picked,
        )
        add_alias_expander.add_row(alias_picker)

        source_id_row = Adw.EntryRow(
            title=translate("ui.mod_details.properties_window.source_mod_id_title")
        )
        add_alias_expander.add_row(source_id_row)

        source_name_row = Adw.EntryRow(
            title=translate("ui.mod_details.properties_window.source_mod_name_title")
        )
        add_alias_expander.add_row(source_name_row)

        sw_alias_global = Adw.SwitchRow(
            title=translate("ui.mod_details.properties_window.apply_global_title"),
            subtitle=translate("ui.mod_details.properties_window.apply_global_subtitle"),
        )
        sw_alias_global.set_active(True)
        add_alias_expander.add_row(sw_alias_global)

        alias_btn_row = Adw.ActionRow(title="")
        btn_add_alias = Gtk.Button(
            child=icons.create_symbolic_button_content(
                icons.DEPENDENCY_ALIAS,
                translate("ui.mod_details.properties_window.add_alias_button"),
            )
        )
        btn_add_alias.set_valign(Gtk.Align.CENTER)
        btn_add_alias.add_css_class("suggested-action")

        def _on_add_alias_clicked(_btn: Gtk.Button) -> None:
            s_id = source_id_row.get_text().strip()
            if not s_id:
                return
            s_name = source_name_row.get_text().strip()
            is_glob = sw_alias_global.get_active()
            game_name = self.game_name
            target_name = self.item.title
            gen = self._load_generation
            btn_add_alias.set_sensitive(False)
            self._suppress_deps_event = True

            def _task() -> None:
                self.manager.set_dependency_alias(
                    game_name=game_name,
                    source_mod_uid=s_id,
                    target_mod_uid=target_mod_uid,
                    target_mod_name=target_name,
                    is_global=is_glob,
                    notes=s_name,
                )

            def _done(_res: Any) -> None:
                self._suppress_deps_event = False
                if self._closed or self._load_generation != gen:
                    return
                btn_add_alias.set_sensitive(True)
                source_id_row.set_text("")
                source_name_row.set_text("")
                alias_picker.clear()
                self.item.invalidate_requirements_cache()
                self._load_dependencies_page_async()

            def _err(err: Exception) -> None:
                self._suppress_deps_event = False
                logger.error("Failed adding dependency alias: %s", err, exc_info=True)
                if not self._closed:
                    btn_add_alias.set_sensitive(True)
                    self._show_toast(str(err))

            run_in_background(_task, _done, _err)

        btn_add_alias.connect("clicked", _on_add_alias_clicked)
        source_id_row.connect("entry-activated", lambda _: _on_add_alias_clicked(btn_add_alias))
        source_name_row.connect("entry-activated", lambda _: _on_add_alias_clicked(btn_add_alias))

        alias_btn_row.add_suffix(btn_add_alias)
        add_alias_expander.add_row(alias_btn_row)
        alias_group.add(add_alias_expander)
        return alias_group

    def _build_dlc_requirements_section(self, data: dict[str, Any]) -> Adw.PreferencesGroup | None:
        """Build the DLC requirements section if any DLCs are required."""
        dlcs = data.get("dlcs") or []
        if not dlcs:
            return None

        dlc_group = Adw.PreferencesGroup()
        dlc_group.set_title(translate("ui.mod_details.properties_window.dlc_group"))
        for d in dlcs:
            row = Adw.ActionRow()
            configure_action_row_overflow(
                row,
                title=translate(
                    "ui.mod_details.properties_window.dlc_item_title",
                    name=d.get("dlc_name"),
                ),
                subtitle=d.get("notes") or "",
                title_lines=1,
                subtitle_lines=1,
            )
            dlc_group.add(row)
        return dlc_group

    def _build_dependents_section(self, data: dict[str, Any]) -> Adw.PreferencesGroup:
        """Build the downstream dependents preferences group."""
        dependents = data.get("dependents") or []
        installed_map = data.get("installed_map") or {}

        down_group = Adw.PreferencesGroup()
        down_group.set_title(translate("ui.mod_details.properties_window.dependents_group"))
        down_group.set_description(translate("ui.mod_details.properties_window.dependents_desc"))

        if not dependents:
            empty_down = Adw.ActionRow(
                title=translate("ui.mod_details.properties_window.no_dependents")
            )
            empty_down.add_css_class("dim-label")
            down_group.add(empty_down)
        else:
            exp_dependents = Adw.ExpanderRow()
            exp_dependents.set_use_markup(False)
            exp_dependents.set_title(
                translate(
                    "ui.mod_details.properties_window.dependents_count",
                    count=len(dependents),
                )
            )
            exp_dependents.set_subtitle(
                translate("ui.mod_details.properties_window.expand_dependents_sub")
            )
            exp_dependents.set_expanded(False)

            for dep in dependents:
                parent_mod_uid = str(dep.get("mod_uid") or "")
                dep_title = installed_map.get(parent_mod_uid) or dep.get("title") or "Mod"
                if dep.get("notes"):
                    dep_sub = str(dep["notes"])
                elif dep.get("provider_mod_id"):
                    dep_sub = f"Mod ID: #{dep['provider_mod_id']}"
                else:
                    dep_sub = ""
                row = Adw.ActionRow()
                configure_action_row_overflow(
                    row,
                    title=dep_title,
                    subtitle=dep_sub if dep_sub else "",
                    title_lines=1,
                    subtitle_lines=1,
                )

                btn_jump = icons.create_symbolic_button(
                    icons.JUMP_TO_MOD,
                    css_classes=("header-icon-btn",),
                    tooltip_text=translate("ui.mod_details.properties_window.jump_to_mod_tooltip"),
                )
                btn_jump.set_valign(Gtk.Align.CENTER)

                def _jump_to_dep(_btn: Gtk.Button, m_id=parent_mod_uid):
                    root_win = self.get_root()
                    if root_win and hasattr(root_win, "select_mod_by_id"):
                        root_win.select_mod_by_id(m_id)

                btn_jump.connect("clicked", _jump_to_dep)
                row.add_suffix(btn_jump)
                exp_dependents.add_row(row)

            down_group.add(exp_dependents)

        return down_group

    def _render_dependencies_page(self, container: Gtk.Box, data: dict[str, Any]) -> None:
        """Populate the dependencies & overrides management page from pre-fetched data."""
        target_mod_uid = str(self.item.mod_uid)

        self.upstream_group = self._build_upstream_requirements_section(data)
        self.add_req_group = self._build_add_requirement_section(data)
        self.aliases_group = self._build_aliases_section(data, target_mod_uid)
        self.dlc_group = self._build_dlc_requirements_section(data)
        self.dependents_group = self._build_dependents_section(data)
        self.classification_group = self._build_classification_section(data)

        while child := container.get_first_child():
            container.remove(child)

        container.append(self.upstream_group)
        container.append(self.add_req_group)
        container.append(self.aliases_group)
        if self.dlc_group is not None:
            container.append(self.dlc_group)
        container.append(self.dependents_group)
        container.append(self.classification_group)


__all__ = ["ModPropertiesWindow"]
