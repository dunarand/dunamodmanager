import logging
import re
import threading
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Pango", "1.0")


from gi.repository import (
    Adw,
    Gdk,
    Gio,
    GLib,
    GObject,
    Gtk,
    Pango,
)

logger = logging.getLogger(__name__)


from dunamodmanager.gui.window import (
    MainWindowActionsMixin,
    MainWindowLayoutMixin,
    MainWindowViewsMixin,
    PaneLifecycleManager,
    create_scaled_cover_texture,
    register_window_actions,
)

_create_scaled_cover_texture = create_scaled_cover_texture


from dunamodmanager.core.config import config
from dunamodmanager.core.events import (
    DependenciesUpdated,
    DownloadCompleted,
    GamePluginsChanged,
    GameSelected,
    ModVersionSwitched,
    NexusDownloadInfoUpdated,
    ProfileActivated,
    event_bus,
)
from dunamodmanager.core.exceptions import GameDownloadInProgressError
from dunamodmanager.core.game_domain import get_game_domain
from dunamodmanager.core.i18n import (
    get_available_locales,
    get_locale_display_name,
    translate,
    translate_markup,
    translate_plural,
)
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.models.profile_draft import ProfileDraftSession
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.troubleshooting.constants import (
    TAG_ALWAYS_INCLUDE,
    TAG_NEVER_INCLUDE,
    TAG_SAVE_PREREQ,
)
from dunamodmanager.core.utils.strings import parse_thunderstore_package_url
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.appearance import AppearanceController
from dunamodmanager.gui.components.framework_onboarding_card import (
    FrameworkOnboardingCard,
)
from dunamodmanager.gui.components.profile_banner import ProfileViewingBanner
from dunamodmanager.gui.components.troubleshooting import (
    BisectionScopingBanner,
    TroubleshootingStickyBanner,
)
from dunamodmanager.gui.constants import (
    MAIN_WINDOW_DEFAULT_HEIGHT,
    MAIN_WINDOW_DEFAULT_WIDTH,
    MAIN_WINDOW_MIN_HEIGHT,
    MAIN_WINDOW_MIN_WIDTH,
    MOD_DETAILS_MIN_WIDTH,
    SELECTION_BURST_STREAK_LIMIT,
    SELECTION_BURST_THRESHOLD_MS,
    SELECTION_DEBOUNCE_MS,
    SIDEBAR_DEFAULT_WIDTH,
)
from dunamodmanager.gui.controllers import (
    GameLauncher,
    KeybindsController,
    ModSyncController,
    NavigationController,
)
from dunamodmanager.gui.library_pane import FilterPanel, LibraryPane
from dunamodmanager.gui.menus.wrapping import (
    COMPACT_MENU_CLASS,
    append_wrapping_menu_item,
    set_wrapping_menu_model,
)
from dunamodmanager.gui.mod_details import ModDetailsPane
from dunamodmanager.gui.models import ModItem
from dunamodmanager.gui.utils.async_helpers import (
    AdaptiveDebounceTimer,
    is_window_game_current,
    run_in_background,
)
from dunamodmanager.gui.utils.desktop import open_url
from dunamodmanager.gui.utils.markup import make_plain_toast
from dunamodmanager.gui.utils.paned_touch import configure_touch_safe_paned
from dunamodmanager.gui.utils.scroll_touch import configure_touch_friendly_nested_scroller
from dunamodmanager.gui.utils.secondary_staging import (
    SecondaryStagingSuggestion,
    prepare_secondary_staging,
    present_secondary_staging,
)
from dunamodmanager.gui.utils.text_overflow import create_wrapping_menu_label
from dunamodmanager.gui.views.mod_column_view import (
    COLUMN_CONFIG,
    MOD_ROW_HEIGHT,
    ModColumnView,
)

if TYPE_CHECKING:
    from dunamodmanager.core.db import DatabaseManager
    from dunamodmanager.gui.activity_feed import ActivityFeedPane
    from dunamodmanager.gui.controllers.mod_actions import ModActionsController
    from dunamodmanager.gui.controllers.update_checker import UpdateCheckController
    from dunamodmanager.gui.downloads import DownloadsPane
    from dunamodmanager.gui.game_switcher import GameSwitcherPane
    from dunamodmanager.gui.logs_pane import LogsPane
    from dunamodmanager.gui.preferences import PreferencesWindow
    from dunamodmanager.gui.views.analytics.analytics_view import ModAnalyticsPane
    from dunamodmanager.gui.views.dependency_analyzer_pane import DependencyAnalyzerPane
    from dunamodmanager.gui.views.deploy_order_view import DeployOrderPane
    from dunamodmanager.gui.views.deployment_health_view import DeploymentHealthPane
    from dunamodmanager.gui.views.game_log_parser_pane import GameLogParserPane
    from dunamodmanager.gui.views.modding_tools_pane import ModdingToolsPane
    from dunamodmanager.gui.views.onboarding_view import FirstRunOnboardingView
    from dunamodmanager.gui.views.troubleshooting_pane import TroubleshootingPane

__all__ = ["MainWindow", "COLUMN_CONFIG", "MOD_ROW_HEIGHT"]


def _set_accessible_label(widget: Gtk.Widget, label: str) -> None:
    """Set the accessible name of an interactive control."""
    widget.update_property([Gtk.AccessibleProperty.LABEL], [label])


class MainWindow(
    Adw.ApplicationWindow,
    MainWindowActionsMixin,
    MainWindowLayoutMixin,
    MainWindowViewsMixin,
):
    """Main application window for dunamodmanager."""

    mod_column_view: ModColumnView
    column_view: Gtk.ColumnView
    list_store: Gio.ListStore
    filter: Gtk.CustomFilter
    filter_model: Gtk.FilterListModel
    sort_model: Gtk.SortListModel
    selection_model: Gtk.MultiSelection
    _column_objects: dict[str, Gtk.ColumnViewColumn]
    col_scroll: Gtk.ScrolledWindow

    launch_game_btn: Adw.SplitButton
    empty_header_launch_game_btn: Adw.SplitButton | None
    add_mod_btn: Adw.SplitButton
    empty_add_mod_btn: Adw.SplitButton | None
    empty_header_add_mod_btn: Adw.SplitButton
    empty_nexus_btn: Gtk.Button | None
    empty_thunderstore_btn: Gtk.Button | None
    empty_settings_btn: Gtk.Button | None
    modlist_options_btn: Gtk.MenuButton
    profile_btn: Adw.SplitButton

    def __init__(
        self,
        *,
        appearance: AppearanceController | None = None,
        db: DatabaseManager | None = None,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        from dunamodmanager.gui.cache.texture_cache import texture_cache

        texture_cache.connect_events()
        self.appearance = appearance
        self.set_title(translate("ui.navigation.window_title"))
        self.current_game = config.get_active_game_id() or ""
        self.manager = (
            ModManager(db=db, defer_nexus_download_info=True)
            if db is not None
            else ModManager(defer_nexus_download_info=True)
        )
        self._subscriptions_cleaned = False
        self._window_idle_sources: set[int] = set()
        self._memory_reclaim_source_id: int = 0
        self._busy_count = 0
        self._launch_target_menu_sig: object = None
        self._refresh_request: object | None = None
        self._preferences_close_handler: tuple[PreferencesWindow, int] | None = None
        self._requirement_sync: threading.Event | None = None
        self._game_batch_tasks: dict[str, threading.Event] = {}
        self.game_launcher = GameLauncher(self)
        self._update_checker: UpdateCheckController | None = None
        self.mod_sync = ModSyncController(self)
        self._mod_actions: ModActionsController | None = None
        self.keybinds = KeybindsController(self)
        self.navigation = NavigationController(self)
        self.viewed_profile_id: str | None = None
        self.empty_add_mod_btn = None
        self.empty_nexus_btn = None
        self.empty_thunderstore_btn = None
        self.empty_settings_btn = None

        saved_w = config.ui_state.get("window_width", MAIN_WINDOW_DEFAULT_WIDTH)
        saved_h = config.ui_state.get("window_height", MAIN_WINDOW_DEFAULT_HEIGHT)
        # Saved desktop geometry may exceed the display used for this launch.
        display = Gdk.Display.get_default()
        monitors = display.get_monitors() if display is not None else None
        monitor = monitors.get_item(0) if monitors is not None and monitors.get_n_items() else None
        if isinstance(monitor, Gdk.Monitor):
            geometry = monitor.get_geometry()
            if geometry.width > 0 and geometry.height > 0:
                saved_w = max(MAIN_WINDOW_MIN_WIDTH, min(saved_w, geometry.width))
                saved_h = max(MAIN_WINDOW_MIN_HEIGHT, min(saved_h, geometry.height))
        self.set_default_size(saved_w, saved_h)
        self.set_size_request(MAIN_WINDOW_MIN_WIDTH, MAIN_WINDOW_MIN_HEIGHT)
        if config.ui_state.get("window_maximized", False):
            self.maximize()

        self.connect("close-request", self._on_close_request)

        self.toast_overlay = Adw.ToastOverlay()
        self.set_content(self.toast_overlay)

        self.main_paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        configure_touch_safe_paned(self.main_paned)
        self.main_paned.set_shrink_start_child(False)
        self.main_paned.set_resize_start_child(False)
        self.main_paned.set_shrink_end_child(False)
        self.main_paned.set_resize_end_child(True)

        self.root_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.troubleshoot_banner = TroubleshootingStickyBanner(
            on_return_to_wizard=self._on_return_to_troubleshooter,
        )
        self.root_box.append(self.troubleshoot_banner)
        self.root_box.append(self.main_paned)
        self.toast_overlay.set_child(self.root_box)

        # ── Left navigation sidebar ──────────────────────────────────────────
        nav_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        nav_box.set_size_request(SIDEBAR_DEFAULT_WIDTH, -1)
        nav_box.set_hexpand(False)
        nav_box.add_css_class("sidebar")
        self.main_paned.set_start_child(nav_box)

        left_header = Adw.HeaderBar()
        left_header.set_show_start_title_buttons(True)
        left_header.set_show_end_title_buttons(False)
        nav_box.append(left_header)

        # Preferences & Settings Menu Button
        pref_button = Gtk.MenuButton()
        pref_button.set_child(icons.create_symbolic_icon(icons.SETTINGS))
        pref_tooltip = translate("ui.navigation.header.settings_menu_tooltip", default="Settings")
        pref_button.set_tooltip_text(pref_tooltip)
        _set_accessible_label(pref_button, pref_tooltip)
        pref_button.add_css_class("flat")
        pref_button.add_css_class("header-icon-btn")

        pref_menu = Gio.Menu.new()
        pref_menu.append(translate("ui.navigation.header.preferences"), "win.preferences")

        lang_menu = Gio.Menu.new()

        def populate_languages(locales: list[str]) -> None:
            if getattr(self, "_subscriptions_cleaned", False):
                return
            for loc in locales:
                name = get_locale_display_name(loc)
                item = Gio.MenuItem.new(name, f"win.change_language::{loc}")
                lang_menu.append_item(item)

        run_in_background(
            get_available_locales,
            populate_languages,
            lambda exc: logger.warning("Locale discovery failed: %s", exc),
        )
        pref_menu.append_submenu(translate("ui.navigation.header.language"), lang_menu)

        pref_menu.append(
            translate("ui.navigation.header.help"),
            "win.open_wiki_docs",
        )
        pref_menu.append(
            translate("ui.navigation.header.keyboard_shortcuts"),
            "win.help_shortcuts",
        )
        pref_menu.append(
            translate("ui.dmm_update.menu_check_updates", default="Check for Updates…"),
            "win.check_dmm_updates",
        )
        pref_button.set_menu_model(pref_menu)
        left_header.pack_start(pref_button)

        title_label = Gtk.Label(label=translate("ui.navigation.window_title"))
        title_label.add_css_class("heading")
        title_label.set_ellipsize(Pango.EllipsizeMode.END)
        left_header.set_title_widget(title_label)

        self._saved_sidebar_width = max(
            SIDEBAR_DEFAULT_WIDTH, config.ui_state.get("sidebar_width", SIDEBAR_DEFAULT_WIDTH)
        )
        self.main_paned.connect("notify::position", self._on_main_paned_position_changed)

        # Launch Game SplitButton for active game card in sidebar (icon-only)
        self.launch_menu = Gio.Menu.new()
        launch_tooltip = translate("ui.navigation.header.launch_game_tooltip")
        self.launch_game_btn = Adw.SplitButton(
            child=icons.create_symbolic_icon(icons.PLAY),
            tooltip_text=launch_tooltip,
            menu_model=self.launch_menu,
        )
        _set_accessible_label(self.launch_game_btn, launch_tooltip)
        self.launch_game_btn.connect("clicked", self.on_launch_game_clicked)
        self.launch_game_btn.add_css_class("suggested-action")
        self.launch_game_btn.add_css_class("sidebar-launch-btn")
        self.launch_game_btn.set_hexpand(True)
        self.launch_game_btn.set_halign(Gtk.Align.FILL)

        # Profile SplitButton for active game card in sidebar (icon-only)
        # Primary click opens Manage Profiles; dropdown chevron quick-switches or adds profiles.
        self._profile_popover = Gtk.Popover()
        self._profile_popover.add_css_class(COMPACT_MENU_CLASS)
        profile_tooltip = translate("ui.profiles.manage_profiles")
        self.profile_icon = icons.create_symbolic_icon(icons.PROFILE_SWITCHER)
        self.profile_btn = Adw.SplitButton(
            child=self.profile_icon,
            tooltip_text=profile_tooltip,
            dropdown_tooltip=translate("ui.profiles.switch_btn"),
            popover=self._profile_popover,
        )
        _set_accessible_label(self.profile_btn, profile_tooltip)
        self.profile_btn.connect("clicked", self._on_manage_profiles_from_header)
        self.profile_btn.add_css_class("sidebar-profile-btn")
        self.profile_btn.set_hexpand(True)
        self.profile_btn.set_halign(Gtk.Align.FILL)
        _split_child = self.profile_btn.get_first_child()
        while _split_child is not None:
            if isinstance(_split_child, Gtk.MenuButton):
                _split_child.set_create_popup_func(
                    lambda mb, _d: self._populate_profile_popover(mb), None
                )
                break
            _split_child = _split_child.get_next_sibling()
        self.empty_header_launch_game_btn = None

        # Vertical Library Pane (Games, Tools, Management, Batch Progress)
        self.library_pane = LibraryPane(self)
        self.batch_progress = self.library_pane.batch_progress
        self.nav_list = self.library_pane.nav_list
        nav_box.append(self.library_pane)

        # Filters Panel (scoped to Mod List)
        self.filter_panel = FilterPanel(window=self)

        # Auto-refresh games list when plugins change on disk
        # Refresh the sidebar through this window so the first game is selected
        # before the sidebar rebuilds its navigation rows.
        sidebar_games = self.library_pane.games_section
        if sidebar_games._unsub_plugins is not None:
            sidebar_games._unsub_plugins()
            sidebar_games._unsub_plugins = None
        self._event_unsubs: list[Callable[[], None]] = [
            event_bus.subscribe(
                GamePluginsChanged,
                self._on_game_plugins_changed,
                dispatch_to_ui=True,
            ),
            # Auto-refresh unsatisfied dependency cache when dependencies change
            event_bus.subscribe(
                DependenciesUpdated,
                lambda _: self._on_dependencies_updated(),
                dispatch_to_ui=True,
            ),
            # Handle automated version switches upon update completion
            event_bus.subscribe(
                ModVersionSwitched, self._on_mod_version_switched, dispatch_to_ui=True
            ),
            # Auto-refresh mod list when downloads complete
            event_bus.subscribe(
                DownloadCompleted, self._on_download_completed, dispatch_to_ui=True
            ),
            event_bus.subscribe(
                NexusDownloadInfoUpdated,
                self._on_nexus_download_info_updated,
                dispatch_to_ui=True,
            ),
            # Update headerbar profile badge when profile is activated
            event_bus.subscribe(
                ProfileActivated, self._on_profile_activated_event, dispatch_to_ui=True
            ),
        ]

        # ── Right content area ───────────────────────────────────────────────
        right_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        right_box.set_hexpand(True)
        self.main_paned.set_end_child(right_box)

        self.list_header = Adw.HeaderBar()
        self.list_header.set_show_start_title_buttons(False)
        self.list_header.set_show_end_title_buttons(False)

        # More Mod Options Overflow MenuButton (left-most in header)
        mod_options_menu = Gio.Menu.new()
        mod_options_menu.append(
            translate("ui.navigation.header.check_updates_tooltip"),
            "win.check_updates",
        )
        mod_options_menu.append(
            translate("ui.navigation.header.refresh_tooltip"),
            "win.refresh_modlist",
        )
        mod_options_menu.append(
            translate("ui.main_window.toasts.fetching_requirements_task"),
            "win.sync_all_requirements",
        )

        self.modlist_options_btn = Gtk.MenuButton()
        self.modlist_options_btn.set_child(icons.create_symbolic_icon(icons.MORE_ACTIONS))
        mod_options_tooltip = translate("ui.navigation.header.mod_options_tooltip")
        self.modlist_options_btn.set_tooltip_text(mod_options_tooltip)
        _set_accessible_label(self.modlist_options_btn, mod_options_tooltip)
        self.modlist_options_btn.set_menu_model(mod_options_menu)
        self.modlist_options_btn.add_css_class("flat")
        self.modlist_options_btn.add_css_class("header-icon-btn")
        self.list_header.pack_start(self.modlist_options_btn)

        # Add Mod SplitButton in header (right after overflow menu)
        add_menu = Gio.Menu.new()
        add_menu.append(
            translate("ui.navigation.header.add_mod_archive"),
            "win.add_mod_archive",
        )
        add_menu.append(
            translate("ui.navigation.header.add_mod_folder"),
            "win.add_mod_folder",
        )
        add_menu.append(
            translate("ui.navigation.header.add_mod_github"),
            "win.add_mod_github",
        )
        add_menu.append(
            translate("ui.navigation.header.add_mod_thunderstore"),
            "win.add_mod_thunderstore",
        )
        add_mod_tooltip = translate("ui.navigation.header.add_mod_tooltip")
        self.add_mod_btn = Adw.SplitButton(
            child=icons.create_symbolic_icon(icons.ADD),
            tooltip_text=add_mod_tooltip,
            menu_model=add_menu,
        )
        _set_accessible_label(self.add_mod_btn, add_mod_tooltip)
        self.add_mod_btn.set_action_name("win.add_mod_archive")
        self.add_mod_btn.add_css_class("flat")
        self.add_mod_btn.add_css_class("header-icon-btn")
        self.list_header.pack_start(self.add_mod_btn)

        # Centered Clamped Search Entry
        self.search_entry = Gtk.SearchEntry()
        self.search_entry.set_placeholder_text(translate("ui.navigation.header.search_placeholder"))
        self.search_entry.set_size_request(160, -1)
        self.search_entry.set_hexpand(True)
        self.search_entry.connect("changed", self.on_search_changed)

        self.search_clamp = Adw.Clamp()
        self.search_clamp.set_maximum_size(480)
        self.search_clamp.set_tightening_threshold(360)
        self.search_clamp.set_margin_start(12)
        self.search_clamp.set_margin_end(12)
        self.search_clamp.set_child(self.search_entry)
        self.list_header.set_title_widget(self.search_clamp)

        collapse_tooltip = translate("ui.navigation.header.collapse_pane_tooltip")
        self.sidebar_toggle_icon = icons.create_symbolic_icon(icons.CLOSE_PREVIEW)
        self.sidebar_toggle_btn = Gtk.ToggleButton(
            active=True, child=self.sidebar_toggle_icon, tooltip_text=collapse_tooltip
        )
        _set_accessible_label(self.sidebar_toggle_btn, collapse_tooltip)
        self.sidebar_toggle_btn.add_css_class("flat")
        self.sidebar_toggle_btn.add_css_class("header-icon-btn")
        self.list_header.pack_end(self.sidebar_toggle_btn)

        self.preview_toggle_btn = Gtk.ToggleButton(
            active=True, child=icons.create_symbolic_icon(icons.TEXT_DOCUMENT)
        )
        self.filter_toggle_btn = Gtk.ToggleButton(
            child=icons.create_symbolic_icon(icons.SHOW_FILTERS)
        )
        self.filter_toggle_btn.set_group(self.preview_toggle_btn)
        for button, tooltip, show_view in (
            (
                self.filter_toggle_btn,
                translate("ui.navigation.header.switch_to_filters_tooltip"),
                self._show_filters_pane,
            ),
            (
                self.preview_toggle_btn,
                translate("ui.navigation.header.switch_to_details_tooltip"),
                self._show_details_pane,
            ),
        ):
            button.set_tooltip_text(tooltip)
            _set_accessible_label(button, tooltip)
            button.add_css_class("flat")
            button.add_css_class("header-icon-btn")
            button.connect("toggled", self._on_pane_view_toggled, show_view)
            self.list_header.pack_end(button)

        register_window_actions(self)

        # Keyboard shortcuts controller
        key_controller = Gtk.EventControllerKey.new()
        key_controller.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key_controller)

        # ── Stack (empty state / mod list) ───────────────────────────────────
        self.stack = Gtk.Stack()
        self.stack.set_vexpand(True)
        self.stack.set_hexpand(True)
        self.stack.set_hhomogeneous(False)
        self.stack.set_vhomogeneous(False)
        right_box.append(self.stack)

        def create_page_with_header(
            content_widget: Gtk.Widget, title: str | None = None
        ) -> Gtk.Box:
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            header = Adw.HeaderBar()
            header.set_show_start_title_buttons(False)
            header.set_show_end_title_buttons(True)
            if title:
                title_widget = Adw.WindowTitle(title=title)
                header.set_title_widget(title_widget)
            box.append(header)
            box.append(content_widget)
            return box

        empty_header = Adw.HeaderBar()
        empty_header.set_show_start_title_buttons(False)
        empty_header.set_show_end_title_buttons(True)

        empty_add_menu = Gio.Menu.new()
        empty_add_menu.append(
            translate("ui.navigation.header.add_mod_archive"),
            "win.add_mod_archive",
        )
        empty_add_menu.append(
            translate("ui.navigation.header.add_mod_folder"),
            "win.add_mod_folder",
        )
        empty_add_menu.append(
            translate("ui.navigation.header.add_mod_github"),
            "win.add_mod_github",
        )
        empty_add_menu.append(
            translate("ui.navigation.header.add_mod_thunderstore"),
            "win.add_mod_thunderstore",
        )
        empty_add_tooltip = translate("ui.navigation.header.add_mod_tooltip")
        self.empty_header_add_mod_btn = Adw.SplitButton(
            child=icons.create_symbolic_icon(icons.ADD),
            tooltip_text=empty_add_tooltip,
            menu_model=empty_add_menu,
        )
        _set_accessible_label(self.empty_header_add_mod_btn, empty_add_tooltip)
        self.empty_header_add_mod_btn.set_action_name("win.add_mod_archive")
        self.empty_header_add_mod_btn.add_css_class("flat")
        self.empty_header_add_mod_btn.add_css_class("header-icon-btn")
        empty_header.pack_start(self.empty_header_add_mod_btn)

        self.status_page = Adw.StatusPage()
        self.status_page.set_vexpand(True)
        self.empty_framework_onboarding_card = FrameworkOnboardingCard(
            parent_window=self,
            on_toast=self.show_toast,
            on_enable_mod=self._on_enable_framework_mod,
            has_disabled_framework_mod=self._has_disabled_framework_mod,
        )
        empty_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, vexpand=True)
        empty_container.append(self.empty_framework_onboarding_card)
        empty_container.append(self.status_page)
        self._update_empty_status_page(config.active_game_id)

        empty_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        empty_page.append(empty_header)
        empty_scroll = Gtk.ScrolledWindow(vexpand=True)
        empty_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        empty_scroll.set_child(empty_container)
        empty_page.append(empty_scroll)
        self.stack.add_named(empty_page, "empty")

        self._pane_lifecycle = PaneLifecycleManager(
            self,
            create_page_with_header=create_page_with_header,
            on_reclaimed=self._on_idle_panes_reclaimed,
        )
        self._pane_lifecycle.register_placeholders()
        self._last_visible_stack_name: str | None = self.stack.get_visible_child_name()
        self.stack.connect("notify::visible-child-name", self._on_stack_visible_page_changed)
        # ── List container: column_view | details_paned ───────────────────────
        self.details_paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        configure_touch_safe_paned(self.details_paned)
        self.details_paned.set_resize_start_child(True)
        self.details_paned.set_shrink_start_child(True)
        self.details_paned.set_resize_end_child(False)
        self.details_paned.set_shrink_end_child(False)
        self.stack.add_named(self.details_paned, "list")

        # ColumnView in a scrolled window
        self.setup_column_view()

        list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        list_box.set_hexpand(True)
        list_box.set_vexpand(True)
        list_box.append(self.list_header)

        self.bisection_scoping_banner = BisectionScopingBanner(
            on_pin=self._on_scoping_pin_selected,
            on_exclude=self._on_scoping_exclude_selected,
            on_clear=self._on_scoping_clear_tags,
            on_done=self._on_scoping_done,
        )
        self.bisection_scoping_banner.set_visible(False)
        self._bisection_scoping_game_id: str | None = None
        self._bisection_scoping_on_done: Any = None
        self._saved_scoping_status_filters: tuple[set[str], set[str]] | None = None
        list_box.append(self.bisection_scoping_banner)

        self.profile_draft_session: ProfileDraftSession | None = None
        self.profile_viewing_banner = ProfileViewingBanner(
            on_activate=self._on_activate_viewed_profile,
            on_return=self._on_return_to_active_profile,
            on_save=self._on_save_viewed_profile_draft,
        )
        self.profile_viewing_banner.set_visible(False)
        list_box.append(self.profile_viewing_banner)

        self.framework_onboarding_card = FrameworkOnboardingCard(
            parent_window=self,
            on_toast=self.show_toast,
            on_enable_mod=self._on_enable_framework_mod,
            has_disabled_framework_mod=self._has_disabled_framework_mod,
        )
        # Bound setup independently so the table retains its own viewport.
        setup_scroll = Gtk.ScrolledWindow()
        setup_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        setup_scroll.set_propagate_natural_height(True)
        setup_scroll.set_max_content_height(200)
        configure_touch_friendly_nested_scroller(setup_scroll)
        setup_scroll.set_child(self.framework_onboarding_card)
        self.framework_onboarding_card.bind_property(
            "visible", setup_scroll, "visible", GObject.BindingFlags.SYNC_CREATE
        )
        list_box.append(setup_scroll)

        list_box.append(self.mod_column_view)
        self.details_paned.set_start_child(list_box)

        # Right Tool Pane: Details / Filters (mutually exclusive)
        self._pane_collapsed = False
        self._syncing_buttons = False
        self._is_window_resizing = False
        self._resize_settled_timer_id = 0
        self._last_stable_paned_width: int | None = None
        self._details_open_prior_to_filters = True
        self._saved_preview_width = max(
            MOD_DETAILS_MIN_WIDTH, config.ui_state.get("details_pane_width", 350)
        )

        self.details_pane = ModDetailsPane(
            manager=self.manager,
            on_collapse=self._collapse_right_pane,
            window=self,
        )
        self.details_pane.set_size_request(MOD_DETAILS_MIN_WIDTH, -1)
        self.details_pane.set_hexpand(True)

        self.details_clamp = Adw.Clamp()
        self.details_clamp.set_maximum_size(1200)
        self.details_clamp.set_tightening_threshold(1200)
        self.details_clamp.set_child(self.details_pane)

        self.side_scroll = Gtk.ScrolledWindow()
        self.side_scroll.set_child(self.details_clamp)
        self.side_scroll.set_min_content_width(MOD_DETAILS_MIN_WIDTH)
        self.side_scroll.set_hexpand(True)
        self.side_scroll.set_policy(Gtk.PolicyType.EXTERNAL, Gtk.PolicyType.AUTOMATIC)
        self.side_scroll.set_propagate_natural_width(False)

        # Right Stack hosting Details and Filters
        self.right_stack = Gtk.Stack()
        self.right_stack.set_hhomogeneous(False)
        self.right_stack.set_vhomogeneous(False)
        self.right_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.right_stack.set_transition_duration(150)
        self.right_stack.add_named(self.side_scroll, "details")
        self.right_stack.add_named(self.filter_panel, "filters")
        self.right_stack.set_visible_child_name("details")

        self.right_header = Adw.HeaderBar()
        self.right_header.set_show_start_title_buttons(False)
        self.right_header.set_show_end_title_buttons(True)
        self.right_header.set_show_title(False)

        self.right_header_title = Gtk.Label(label=translate("ui.mod_details.tabs.info"))
        self.right_header_title.set_ellipsize(Pango.EllipsizeMode.END)
        self.right_header_title.add_css_class("heading")
        self.right_header_title.set_margin_start(4)
        self.right_header.pack_start(self.right_header_title)

        self.filter_panel.filter_actions_box.set_visible(False)
        self.right_header.pack_end(self.filter_panel.filter_actions_box)

        self.right_pane_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.right_pane_container.set_size_request(MOD_DETAILS_MIN_WIDTH, -1)
        self.right_pane_container.set_hexpand(True)
        self.right_pane_container.append(self.right_header)
        self.right_pane_container.append(self.right_stack)

        self.right_header_close_btn = icons.create_symbolic_button(icons.CLOSE_PREVIEW)
        self.right_header_close_btn.set_tooltip_text(
            translate("ui.navigation.header.collapse_pane_tooltip")
        )
        _set_accessible_label(
            self.right_header_close_btn, translate("ui.navigation.header.collapse_pane_tooltip")
        )
        self.right_header_close_btn.connect("clicked", lambda _button: self._collapse_right_pane())
        self.right_header_close_btn.set_visible(False)
        self.right_header.pack_end(self.right_header_close_btn)

        self.details_paned.set_end_child(self.right_pane_container)
        self._compact_details = False
        compact = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 1100sp"))
        compact.connect("apply", lambda _bp: self._set_compact_details(True))
        compact.connect("unapply", lambda _bp: self._set_compact_details(False))
        self.add_breakpoint(compact)
        self.details_paned.connect("notify::position", self._on_details_paned_position_changed)
        self.sidebar_toggle_btn.connect("toggled", self._on_sidebar_toggled)

        self._selection_debounce_timer = AdaptiveDebounceTimer(
            delay_ms=SELECTION_DEBOUNCE_MS,
            burst_threshold_ms=SELECTION_BURST_THRESHOLD_MS,
            burst_streak_limit=SELECTION_BURST_STREAK_LIMIT,
        )
        self._selection_idle_id = 0
        self._scroll_to_mod_source_id = 0
        self._deps_updated_timeout_id = 0
        self._is_initializing_games = True
        self._known_games_req_id: int = 0
        self._secondary_staging_seq: int = 0

        # Check initial stack page from in-memory config without synchronous SQLite
        active_game_id = config.get_active_game_id()

        if not active_game_id:
            self.stack.set_visible_child_name("onboarding")
            self.library_pane.games_section.refresh_game_list(known_games=[])
        else:
            if getattr(config, "startup_page", "last_game") == "game_switcher":
                self.stack.set_visible_child_name("game_switcher")
            else:
                self.stack.set_visible_child_name("list")
            self.library_pane.games_section.refresh_game_list(known_games=[active_game_id])

        self._refresh_game_list()
        self.load_mods_from_db(immediate=True)
        self.update_header_profile_label()
        if getattr(config, "smart_update_scheduled_enabled", False):
            self._setup_scheduled_updates()
        run_in_background(
            self.manager.configure_nexus_fetch_queue,
            lambda _result: None,
            lambda error: logger.error("Could not restore Nexus fetch queue: %s", error),
        )
        self._schedule_window_idle(
            lambda: self.update_checker.check_for_dmm_updates_async(manual=False)
        )

        # Restore Paned split positions
        def _apply_initial_paned_positions(*_args: object) -> None:
            saved_sidebar_w = config.ui_state.get("sidebar_width", SIDEBAR_DEFAULT_WIDTH)
            self._positioning_sidebar = True
            try:
                if self._compact_details:
                    self.main_paned.set_position(SIDEBAR_DEFAULT_WIDTH)
                elif saved_sidebar_w and saved_sidebar_w >= SIDEBAR_DEFAULT_WIDTH:
                    self.main_paned.set_position(
                        min(
                            int(saved_sidebar_w),
                            max(SIDEBAR_DEFAULT_WIDTH, self.get_width() - 500),
                        )
                    )
                else:
                    self.main_paned.set_position(SIDEBAR_DEFAULT_WIDTH)
            finally:
                self._positioning_sidebar = False

            # Restore right pane state
            preview_visible = config.ui_state.get("preview_pane_visible", True)
            if preview_visible:
                self._show_details_pane()
            else:
                self._collapse_right_pane()

        def _check_initial_secondary_staging() -> bool:
            active_id = config.get_active_game_id()
            if active_id:
                domain = get_game_domain(active_id)
                plug = plugin_registry.find_plugin(domain) or plugin_registry.find_plugin(active_id)
                if plug and plug.deployment_root:
                    self._schedule_secondary_staging_check(plug, active_id)
            return False

        self._schedule_window_idle(_apply_initial_paned_positions)
        self._schedule_window_idle(self._check_interrupted_troubleshooting_session)
        self._schedule_window_idle(_check_initial_secondary_staging)
        self._rebuild_launch_target_menu(self.current_game)

    @property
    def update_checker(self) -> UpdateCheckController:
        controller = self._update_checker
        if controller is None:
            from dunamodmanager.gui.controllers.update_checker import UpdateCheckController

            controller = UpdateCheckController(self)
            self._update_checker = controller
        return controller

    @update_checker.setter
    def update_checker(self, value: UpdateCheckController) -> None:
        self._update_checker = value

    @property
    def mod_actions(self) -> ModActionsController:
        controller = self._mod_actions
        if controller is None:
            from dunamodmanager.gui.controllers.mod_actions import ModActionsController

            controller = ModActionsController(self)
            self._mod_actions = controller
        return controller

    @mod_actions.setter
    def mod_actions(self, value: ModActionsController) -> None:
        self._mod_actions = value

    def get_mounted_pane(self, stack_name: str) -> Any | None:
        """Return a mounted secondary pane without triggering lazy instantiation."""
        lifecycle = getattr(self, "_pane_lifecycle", None)
        if lifecycle is None:
            return None
        return lifecycle.get_mounted(stack_name)

    def _on_stack_visible_page_changed(self, stack: Gtk.Stack, _pspec: object) -> None:
        lifecycle = getattr(self, "_pane_lifecycle", None)
        if lifecycle is not None and lifecycle.is_swapping:
            return
        name = stack.get_visible_child_name()
        previous = getattr(self, "_last_visible_stack_name", None)
        self._last_visible_stack_name = name
        if lifecycle is not None:
            lifecycle.on_visible_page_changed(previous, name)
        self.library_pane.sync_selection_to_view(stack.get_visible_child_name())

    @property
    def onboarding_view(self) -> FirstRunOnboardingView:
        return self._pane_lifecycle.ensure("onboarding")

    @property
    def downloads_pane(self) -> DownloadsPane:
        return self._pane_lifecycle.ensure("downloads")

    @property
    def logs_pane(self) -> LogsPane:
        return self._pane_lifecycle.ensure("logs")

    @property
    def activity_pane(self) -> ActivityFeedPane:
        return self._pane_lifecycle.ensure("activity")

    @property
    def game_switcher_pane(self) -> GameSwitcherPane:
        return self._pane_lifecycle.ensure("game_switcher")

    @property
    def game_log_parser_pane(self) -> GameLogParserPane:
        return self._pane_lifecycle.ensure("game_logs")

    @property
    def troubleshoot_pane(self) -> TroubleshootingPane:
        return self._pane_lifecycle.ensure("troubleshoot")

    @property
    def deploy_order_pane(self) -> DeployOrderPane:
        return self._pane_lifecycle.ensure("deploy_order")

    @property
    def deployment_health_pane(self) -> DeploymentHealthPane:
        return self._pane_lifecycle.ensure("deployment_health")

    @property
    def modding_tools_pane(self) -> ModdingToolsPane:
        return self._pane_lifecycle.ensure("modding_tools")

    @property
    def dependency_analyzer_pane(self) -> DependencyAnalyzerPane:
        return self._pane_lifecycle.ensure("dependency_analyzer")

    @property
    def analytics_pane(self) -> ModAnalyticsPane:
        return self._pane_lifecycle.ensure("analytics")

    def _on_idle_panes_reclaimed(self) -> None:
        """Close idle SQLite handles off-main-thread before trimming after idle pane eviction."""
        if getattr(self, "_subscriptions_cleaned", False):
            return
        db = getattr(getattr(self, "manager", None), "db", None)
        conn_mgr = getattr(db, "conn_mgr", None)
        from dunamodmanager.core.db.connection import ConnectionManager

        if isinstance(conn_mgr, ConnectionManager):
            run_in_background(
                lambda: conn_mgr.shrink_memory(close_idle=True),
                lambda _result: self._schedule_memory_reclaim(),
                lambda _err: self._schedule_memory_reclaim(),
            )
            return
        self._schedule_memory_reclaim()

    def _schedule_memory_reclaim(self) -> None:
        """Coalesce main-thread cyclic GC + native heap trimming after view/game eviction."""
        if getattr(self, "_subscriptions_cleaned", False) or getattr(
            self, "_memory_reclaim_source_id", 0
        ):
            return

        def _reclaim() -> bool:
            self._memory_reclaim_source_id = 0
            if not getattr(self, "_subscriptions_cleaned", False):
                from dunamodmanager.core.config import trim_memory

                trim_memory()
            return GLib.SOURCE_REMOVE

        self._memory_reclaim_source_id = GLib.idle_add(_reclaim, priority=GLib.PRIORITY_LOW)

    def _schedule_window_idle(self, callback: Callable[[], object]) -> None:
        def _run() -> bool:
            self._window_idle_sources.discard(source)
            if not self._subscriptions_cleaned:
                callback()
            return GLib.SOURCE_REMOVE

        source = GLib.idle_add(_run)
        self._window_idle_sources.add(source)

    def _rebuild_launch_target_menu(self, game_id: str | None = None) -> None:
        """Populates the header launch button menu model with effective launch targets."""
        target_game = (
            (self.current_game or config.get_active_game_id()) if game_id is None else game_id
        )
        if not target_game:
            if getattr(self, "_launch_target_menu_sig", None) == ("empty",):
                return
            self._launch_target_menu_sig = ("empty",)
            empty_menu = Gio.Menu.new()
            default_tip = translate("ui.navigation.header.launch_game_tooltip")
            if hasattr(self, "launch_game_btn") and self.launch_game_btn:
                set_wrapping_menu_model(self.launch_game_btn, empty_menu)
                self.launch_game_btn.set_tooltip_text(default_tip)
                self.launch_game_btn.set_sensitive(False)
            if hasattr(self, "empty_header_launch_game_btn") and self.empty_header_launch_game_btn:
                set_wrapping_menu_model(self.empty_header_launch_game_btn, empty_menu)
                self.empty_header_launch_game_btn.set_tooltip_text(default_tip)
                self.empty_header_launch_game_btn.set_sensitive(False)
            return

        plugin = plugin_registry.find_plugin(target_game)
        if not plugin:
            return

        targets = plugin.get_effective_launch_targets()
        active_id = plugin.active_launch_target
        domain_str = (
            plugin.domain_name
            if isinstance(getattr(plugin, "domain_name", None), str)
            else (
                plugin.game_id
                if isinstance(getattr(plugin, "game_id", None), str)
                else str(target_game)
            )
        )
        menu_sig = (
            domain_str,
            active_id,
            plugin.display_name,
            tuple(
                (getattr(t, "id", None), getattr(t, "name", None), getattr(t, "default", False))
                for t in targets
            ),
        )
        if getattr(self, "_launch_target_menu_sig", None) == menu_sig:
            return
        self._launch_target_menu_sig = menu_sig

        if active_id:
            active_target = next((t for t in targets if t.id == active_id), None)
            if not active_target:
                active_target = next(
                    (t for t in targets if t.default), targets[0] if targets else None
                )
        else:
            active_target = next((t for t in targets if t.default), targets[0] if targets else None)

        target_name = active_target.name if active_target else plugin.display_name
        tooltip = translate(
            "ui.navigation.header.launch_game_target_tooltip",
            target=target_name,
        )
        if hasattr(self, "launch_game_btn") and self.launch_game_btn:
            self.launch_game_btn.set_tooltip_text(tooltip)
        if hasattr(self, "empty_header_launch_game_btn") and self.empty_header_launch_game_btn:
            self.empty_header_launch_game_btn.set_tooltip_text(tooltip)

        menu = Gio.Menu.new()
        for t in targets:
            prefix = "● " if (active_id == t.id or (not active_id and t.default)) else "○ "
            label = f"{prefix}{t.name}"
            t_id = t.id if isinstance(getattr(t, "id", None), str) else str(t.id)
            append_wrapping_menu_item(
                menu,
                label,
                "win.select_launch_target",
                GLib.Variant("(ss)", (domain_str, t_id)),
            )

        section = Gio.Menu.new()
        pref_item = Gio.MenuItem.new(
            translate("ui.navigation.header.game_launch_preferences"),
            None,
        )
        pref_item.set_action_and_target_value(
            "win.game_preferences_target",
            GLib.Variant("s", domain_str),
        )
        section.append_item(pref_item)
        menu.append_section(None, section)

        if hasattr(self, "launch_game_btn") and self.launch_game_btn:
            set_wrapping_menu_model(self.launch_game_btn, menu)
        if hasattr(self, "empty_header_launch_game_btn") and self.empty_header_launch_game_btn:
            set_wrapping_menu_model(self.empty_header_launch_game_btn, menu)

    def _update_empty_status_page(self, game_id: str | None = None) -> None:
        """Dynamically update empty state based on game configuration and mod count."""
        from urllib.parse import quote_plus

        target_game = game_id or config.get_active_game_id()
        plugin = plugin_registry.get_plugin(target_game)
        game_domain = get_game_domain(target_game)
        display_name = plugin.display_name if plugin else target_game

        is_configured = bool(plugin and plugin.is_configured)
        if hasattr(self, "empty_header_add_mod_btn"):
            self.empty_header_add_mod_btn.set_sensitive(is_configured)
        if hasattr(self, "launch_game_btn") and self.launch_game_btn:
            self.launch_game_btn.set_sensitive(is_configured)
        if hasattr(self, "empty_header_launch_game_btn") and self.empty_header_launch_game_btn:
            self.empty_header_launch_game_btn.set_sensitive(is_configured)
        self._rebuild_launch_target_menu(target_game)

        if not is_configured:
            self.empty_add_mod_btn = None
            self.empty_nexus_btn = None
            self.empty_thunderstore_btn = None
            self.empty_settings_btn = None
            self.status_page.set_title(
                translate(
                    "ui.navigation.empty_state.not_configured_title",
                    game=display_name,
                )
            )
            self.status_page.set_description(
                translate_markup(
                    "ui.navigation.empty_state.not_configured_desc",
                    game=display_name,
                )
            )
            self.status_page.set_icon_name(icons.SETTINGS)

            btn = Gtk.Button(label=translate("ui.navigation.empty_state.configure_btn"))
            btn.add_css_class("suggested-action")
            btn.set_halign(Gtk.Align.CENTER)
            btn.connect(
                "clicked",
                lambda *args: self._open_game_config(target_game),
            )
            self.status_page.set_child(btn)
        else:
            self.status_page.set_title(translate("ui.navigation.empty_state.no_mods_title"))
            self.status_page.set_description(
                translate_markup(
                    "ui.navigation.empty_state.no_mods_desc",
                    game=display_name,
                )
            )
            self.status_page.set_icon_name(icons.BROWSE_MODS)

            btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            btn_box.set_halign(Gtk.Align.CENTER)

            nexus_url = (
                plugin.get_storefront_url("nexus")
                if plugin is not None
                else (f"https://www.nexusmods.com/{game_domain}" if game_domain else None)
            )
            ts_url = plugin.get_storefront_url("thunderstore") if plugin is not None else None
            is_lookup = not nexus_url and not ts_url
            if is_lookup:
                query = quote_plus(display_name)
                nexus_url = f"https://www.nexusmods.com/games?keyword={query}"
                ts_url = f"https://thunderstore.io/communities/?q={query}"

            primary_assigned = False
            if nexus_url:
                nexus_label = translate(
                    "ui.navigation.empty_state.lookup_nexus_btn"
                    if is_lookup
                    else "ui.navigation.empty_state.browse_nexus_btn"
                )
                nexus_btn = Gtk.Button(label=nexus_label)
                nexus_btn.add_css_class("suggested-action")
                primary_assigned = True
                nexus_btn.connect("clicked", lambda *_args, u=nexus_url: open_url(u))
                self.empty_nexus_btn = nexus_btn
                btn_box.append(nexus_btn)
            else:
                self.empty_nexus_btn = None

            if ts_url:
                ts_label = translate(
                    "ui.navigation.empty_state.lookup_thunderstore_btn"
                    if is_lookup
                    else "ui.navigation.empty_state.browse_thunderstore_btn"
                )
                ts_btn = Gtk.Button(label=ts_label)
                if not primary_assigned:
                    ts_btn.add_css_class("suggested-action")
                ts_btn.connect("clicked", lambda *_args, u=ts_url: open_url(u))
                self.empty_thunderstore_btn = ts_btn
                btn_box.append(ts_btn)
            else:
                self.empty_thunderstore_btn = None

            add_local_menu = Gio.Menu.new()
            add_local_menu.append(
                translate("ui.navigation.header.add_mod_archive"),
                "win.add_mod_archive",
            )
            add_local_menu.append(
                translate("ui.navigation.header.add_mod_folder"),
                "win.add_mod_folder",
            )
            add_local_menu.append(
                translate("ui.navigation.header.add_mod_github"),
                "win.add_mod_github",
            )
            add_local_menu.append(
                translate("ui.navigation.header.add_mod_thunderstore"),
                "win.add_mod_thunderstore",
            )
            add_local_btn = Adw.SplitButton(
                label=translate("ui.navigation.empty_state.add_local_mod_btn"),
                menu_model=add_local_menu,
            )
            add_local_btn.set_action_name("win.add_mod_archive")
            add_local_btn.set_tooltip_text(translate("ui.navigation.header.add_mod_tooltip"))
            self.empty_add_mod_btn = add_local_btn
            btn_box.append(add_local_btn)

            settings_btn = Gtk.Button(
                label=translate("ui.navigation.empty_state.game_settings_btn")
            )
            settings_btn.connect(
                "clicked",
                lambda *args: self._open_game_config(target_game),
            )
            self.empty_settings_btn = settings_btn
            btn_box.append(settings_btn)

            self.status_page.set_child(btn_box)

        self._refresh_framework_onboarding(target_game)

    def _refresh_framework_onboarding(self, game_id: str | None = None) -> None:
        """Refresh the framework onboarding card state for the active game."""
        target_game = game_id or config.get_active_game_id()
        if hasattr(self, "framework_onboarding_card"):
            self.framework_onboarding_card.refresh_for_game(target_game)
        if hasattr(self, "empty_framework_onboarding_card"):
            self.empty_framework_onboarding_card.refresh_for_game(target_game)

    def _find_matching_framework_mod_item(self, ev: Any) -> Any:
        """Locate a disabled mod item in list_store matching a proxy override rule."""
        if not hasattr(self, "list_store"):
            return None
        rule_mod_uids = {str(m) for m in ev.rule.nexus_mod_ids}
        rule_name_lower = ev.rule.name.lower()
        for i in range(self.list_store.get_n_items()):
            item = self.list_store.get_item(i)
            if item is None or getattr(item, "status", None) == ModStatus.ENABLED:
                continue
            item_name = str(getattr(item, "title", "") or getattr(item, "name", "")).lower()
            if (
                rule_mod_uids
                and getattr(item, "is_nexus", False)
                and str(getattr(item, "provider_mod_id", "")) in rule_mod_uids
            ) or (rule_name_lower and rule_name_lower in item_name):
                return item
        return None

    def _has_disabled_framework_mod(self, _game_id: str, ev: Any) -> bool:
        """Return True if a disabled mod matching the onboarding check is in the mod list."""
        return self._find_matching_framework_mod_item(ev) is not None

    def _on_enable_framework_mod(self, game_id: str, ev: Any) -> bool:
        """Send the framework through the library's staging and enable checks."""
        if not is_window_game_current(self, game_id, config.get_active_game_id()):
            return False
        item = self._find_matching_framework_mod_item(ev)
        action = self.lookup_action("enable_mod")
        if item is None or action is None or not action.get_enabled():
            return False
        action.activate(GLib.Variant.new_string(item.group_id))
        return True

    # ── Games & Navigation Delegation Methods ────────────────────────────────
    def _on_game_plugins_changed(self, event: GamePluginsChanged) -> None:
        if self._subscriptions_cleaned:
            return
        if event.removed:
            active_game = config.get_active_game_id()
            if active_game and active_game != self.current_game:
                self.on_game_selected(active_game, force_reload=True)
            elif not active_game:
                self._clear_active_game()
        elif self.current_game and (
            event.domain_name is None
            or event.domain_name.casefold() == get_game_domain(self.current_game).casefold()
        ):
            self._update_empty_status_page(self.current_game)
        self._refresh_game_list()

    def _refresh_game_list(self) -> None:
        """Fetch known games off-main and update the nav sidebar and onboarding state."""
        if self._subscriptions_cleaned:
            return
        req_id = getattr(self, "_known_games_req_id", 0) + 1
        self._known_games_req_id = req_id

        def _task() -> list[str]:
            return self.manager.get_known_games()

        def _on_success(known_games: list[str]) -> None:
            if getattr(self, "_subscriptions_cleaned", False) is True or req_id != getattr(
                self, "_known_games_req_id", 0
            ):
                return
            if not isinstance(known_games, list):
                return
            active_game_id = config.get_active_game_id()
            if known_games and not active_game_id:
                active_game_id = known_games[0]
                self.on_game_selected(active_game_id)

            if not known_games and self.current_game:
                self._clear_active_game()

            if not known_games or not active_game_id:
                current_page = (
                    self.stack.get_visible_child_name() if hasattr(self, "stack") else None
                )
                if current_page not in ("downloads", "logs", "activity"):
                    if hasattr(self, "stack") and self.stack:
                        self.stack.set_visible_child_name("onboarding")
            if hasattr(self, "library_pane") and self.library_pane:
                self.library_pane.games_section.refresh_game_list(known_games=known_games)

        run_in_background(
            _task,
            _on_success,
            lambda err: logger.debug("Failed refreshing known games off main thread: %s", err),
        )

    def _schedule_secondary_staging_check(
        self, plugin: BaseGamePlugin | None, game_id: str
    ) -> None:
        """Prepare secondary staging off-main and ignore superseded results."""
        seq = getattr(self, "_secondary_staging_seq", 0) + 1
        self._secondary_staging_seq = seq
        if (
            plugin is None
            or plugin.deployment_root is None
            or plugin.dismissed_secondary_staging
            or not any(rule.strategy == "hardlink" for rule in plugin.deployment_rules)
        ):
            return

        game_path, plugin_id = plugin.deployment_root, plugin.game_id
        game_domain = get_game_domain(game_id)
        main_staging_root = config.staging_root
        plugin_staging_root = plugin.staging_root

        def _prepare() -> SecondaryStagingSuggestion | None:
            return prepare_secondary_staging(
                game_path, plugin_id, main_staging_root, plugin_staging_root
            )

        def _on_checked(suggestion: SecondaryStagingSuggestion | None) -> None:
            if (
                suggestion is None
                or getattr(self, "_subscriptions_cleaned", False) is True
                or seq != self._secondary_staging_seq
            ):
                return
            active_id = self.current_game or config.get_active_game_id()
            if get_game_domain(active_id) != game_domain:
                return
            present_secondary_staging(self, plugin, suggestion)

        run_in_background(
            _prepare,
            _on_checked,
            lambda err: logger.debug("Failed preparing secondary staging for %s: %s", game_id, err),
        )

    def _refresh_game_banner(self, game_id: str) -> None:
        """Refresh the cover banner image for a specific game row in the sidebar."""
        self.library_pane.games_section.refresh_game_banner(game_id)

    def _on_nav_row_activated(self, list_box: Gtk.ListBox, row: Gtk.ListBoxRow | None) -> None:
        """Handle activation of action items in sidebar."""
        self.library_pane._on_nav_row_activated(list_box, row)

    def _on_nav_row_selected(self, list_box: Gtk.ListBox, row: Gtk.ListBoxRow | None) -> None:
        """Switch active game when a game row is selected."""
        self.library_pane._on_nav_row_selected(list_box, row)

    def _schedule_settings_save_off_main(self) -> None:
        """Persist settings off the GTK main loop while serializing disk writes."""
        lock = getattr(self, "_settings_save_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._settings_save_lock = lock

        def _save_task() -> None:
            with lock:
                config.save_settings()

        run_in_background(
            _save_task,
            None,
            lambda err: logger.debug("Failed saving settings off main thread: %s", err),
        )

    def _schedule_summary_check_off_main(self, game_id: str, seq: int) -> None:
        """Fetch installed mod summaries off-main and apply empty/list state on-main."""
        self._pending_summary_game = game_id
        game_domain = get_game_domain(game_id)
        load_id_at_schedule = self.mod_sync._load_request_id

        manager = self.manager

        def _fetch_summaries() -> list[Any]:
            return manager.db.get_installed_mod_summaries(game_domain)

        def _on_summaries_loaded(summaries: list[Any]) -> None:
            if getattr(self, "_pending_summary_game", None) == game_id:
                self._pending_summary_game = None
            if (
                getattr(self, "_subscriptions_cleaned", False) is True
                or seq != getattr(self, "_game_selection_seq", 0)
                or self.current_game != game_id
                or config.active_game_id != game_id
            ):
                return
            if self.mod_sync._load_request_id != load_id_at_schedule:
                return
            current_page = self.stack.get_visible_child_name()
            if not summaries:
                if hasattr(self, "mod_column_view") and hasattr(
                    self.mod_column_view, "clear_items"
                ):
                    self.mod_column_view.clear_items()
                else:
                    self.list_store.splice(0, self.list_store.get_n_items(), [])
                self._update_empty_status_page(game_id)
                if current_page in ("empty", "list", "onboarding"):
                    self.stack.set_visible_child_name("empty")
                self.selection_model.unselect_all()
                if self.details_pane.current_item is not None:
                    self.details_pane.bind_item(None)
                self._build_filter_panel_content()
            elif current_page in ("empty", "list", "onboarding"):
                self.stack.set_visible_child_name("list")

        def _on_summaries_error(err: Exception) -> None:
            if getattr(self, "_pending_summary_game", None) == game_id:
                self._pending_summary_game = None
            logger.debug("Failed loading mod summaries for %s: %s", game_id, err)

        run_in_background(
            _fetch_summaries,
            _on_summaries_loaded,
            _on_summaries_error,
        )

    def _cancel_active_game_work(self) -> None:
        """Cancel per-game async checks, timers, and draft/bisection state."""
        if self._requirement_sync is not None:
            self._requirement_sync.set()
            self._requirement_sync = None
            self.remove_batch_task("requirements")
        self.game_launcher.cancel_game_checks()
        for task_id, token in tuple(self._game_batch_tasks.items()):
            token.set()
            self.remove_batch_task(task_id)
        self._finish_refresh()
        self.viewed_profile_id = None
        self.profile_draft_session = None
        if self._bisection_scoping_game_id is not None:
            self.exit_bisection_scoping_mode()
        if hasattr(self, "profile_viewing_banner"):
            self.profile_viewing_banner.hide_banner()

    def _invalidate_mod_loads(self) -> None:
        """Invalidate in-flight DB workers and cancel pending load debounces."""
        self.mod_sync.invalidate_pending_loads()

    def _clear_active_game(self) -> None:
        """Reset all per-game window and pane state when no configured game remains."""
        self._cancel_active_game_work()
        self._game_selection_seq = getattr(self, "_game_selection_seq", 0) + 1
        self._pending_summary_game = None
        self.current_game = ""
        if self.appearance is not None:
            self.appearance.set_game("")
        self._invalidate_mod_loads()

        if hasattr(self, "mod_column_view") and hasattr(self.mod_column_view, "clear_items"):
            self.mod_column_view.clear_items()
        else:
            if hasattr(self, "selection_model") and self.selection_model is not None:
                self.selection_model.unselect_all()
            if hasattr(self, "list_store") and self.list_store is not None:
                n_items = self.list_store.get_n_items()
                if n_items > 0:
                    self.list_store.splice(0, n_items, [])
        if hasattr(self, "details_pane") and self.details_pane is not None:
            if getattr(self.details_pane, "current_item", None) is not None:
                self.details_pane.bind_item(None)

        self._rebuild_launch_target_menu("")

        lifecycle = getattr(self, "_pane_lifecycle", None)
        if lifecycle is not None:
            lifecycle.teardown_inactive_game_panes()

        deploy_order = self.get_mounted_pane("deploy_order")
        if deploy_order is not None:
            deploy_order.on_game_changed("")
        modding_tools = self.get_mounted_pane("modding_tools")
        if modding_tools is not None:
            modding_tools.on_game_changed("", reload=False)
        deployment_health = self.get_mounted_pane("deployment_health")
        if deployment_health is not None:
            deployment_health.on_game_changed("")
            deployment_health._needs_game_refresh = False
        dependency_analyzer = self.get_mounted_pane("dependency_analyzer")
        if dependency_analyzer is not None:
            dependency_analyzer._clear_stale_data()
            dependency_analyzer.current_game = ""
            dependency_analyzer.game_domain = ""
            dependency_analyzer._needs_game_refresh = False
        analytics = self.get_mounted_pane("analytics")
        if analytics is not None:
            analytics.on_game_changed("")

        manager = getattr(self, "manager", None)
        if manager is not None and hasattr(manager, "evict_game_memory"):
            run_in_background(
                lambda: manager.evict_game_memory(None),
                lambda _result: self._schedule_memory_reclaim(),
                lambda exc: logger.debug("Failed evicting game caches: %s", exc),
            )
        else:
            self._schedule_memory_reclaim()

        self.update_header_profile_label()

    def on_game_selected(self, game_id: str, *, force_reload: bool = False) -> None:
        """Switch active game and load mods when a game row is selected."""
        previous_game = getattr(self, "current_game", "")
        if game_id != previous_game:
            self._cancel_active_game_work()
        self.current_game = game_id
        if self.appearance is not None:
            self.appearance.set_game(game_id)
        self._rebuild_launch_target_menu(game_id)
        config_changed = game_id != config.active_game_id
        if config_changed:
            config.active_game_id = game_id
            self._schedule_settings_save_off_main()
        game_changed = config_changed or force_reload
        if game_changed:
            lifecycle = getattr(self, "_pane_lifecycle", None)
            if lifecycle is not None:
                lifecycle.teardown_inactive_game_panes()
            event_bus.publish(GameSelected(game_id=game_id))
            self._invalidate_mod_loads()
            if previous_game and previous_game != game_id:
                from dunamodmanager.gui.cache.texture_cache import texture_cache

                texture_cache.evict_aggressive(trim=False)
                details_pane = getattr(self, "details_pane", None)
                if details_pane is not None and hasattr(details_pane, "_tier_cache"):
                    details_pane._tier_cache.clear()
                manager = getattr(self, "manager", None)
                if manager is not None and hasattr(manager, "evict_game_memory"):
                    run_in_background(
                        lambda prev=previous_game: manager.evict_game_memory(prev),
                        lambda _result: self._schedule_memory_reclaim(),
                        lambda exc: logger.debug(
                            "Failed evicting previous game caches for %s: %s", previous_game, exc
                        ),
                    )
                self._schedule_memory_reclaim()

        is_initializing = getattr(self, "_is_initializing_games", False)
        if not is_initializing and game_changed:
            self._game_selection_seq = getattr(self, "_game_selection_seq", 0) + 1
            self._refresh_framework_onboarding(game_id)
            self.load_mods_from_db(immediate=True)
            self._schedule_summary_check_off_main(game_id, self._game_selection_seq)
        elif not is_initializing and getattr(self, "_pending_summary_game", None) == game_id:
            return
        else:
            self._game_selection_seq = getattr(self, "_game_selection_seq", 0) + 1
            self._refresh_framework_onboarding(game_id)
            self._schedule_summary_check_off_main(game_id, self._game_selection_seq)

        game_domain = get_game_domain(game_id)
        visible_child = (
            self.stack.get_visible_child_name() if hasattr(self, "stack") and self.stack else None
        )
        deploy_order = self.get_mounted_pane("deploy_order")
        if deploy_order is not None and visible_child == "deploy_order":
            deploy_order.on_game_changed(game_id)
        modding_tools = self.get_mounted_pane("modding_tools")
        if modding_tools is not None:
            if visible_child == "modding_tools":
                modding_tools.on_game_changed(game_id)
            else:
                modding_tools.on_game_changed(game_id, reload=False)
        deployment_health = self.get_mounted_pane("deployment_health")
        if deployment_health is not None and game_changed:
            if visible_child == "deployment_health":
                deployment_health.on_game_changed(game_id)
            else:
                deployment_health._needs_game_refresh = True
        dependency_analyzer = self.get_mounted_pane("dependency_analyzer")
        if dependency_analyzer is not None and game_changed:
            if visible_child == "dependency_analyzer":
                dependency_analyzer.on_game_changed(game_id)
            else:
                dependency_analyzer._needs_game_refresh = True
        analytics = self.get_mounted_pane("analytics")
        if analytics is not None and game_changed:
            analytics.on_game_changed(game_id)

        plugin = plugin_registry.find_plugin(game_domain) or plugin_registry.find_plugin(game_id)
        self._schedule_secondary_staging_check(plugin, game_id)

        self.update_header_profile_label()

    def _on_game_row_right_clicked(
        self, gesture: Any, n_press: int, x: float, y: float, game_id: str, row: Gtk.ListBoxRow
    ) -> None:
        """Show context menu for a game item in the sidebar."""
        self.library_pane.games_section.on_game_row_right_clicked(
            gesture, n_press, x, y, game_id, row
        )

    def switch_to_mods(self) -> None:
        """Switch the main view to the active game's mod list."""
        self.navigation.switch_to_mods()

    def switch_to_downloads(self) -> None:
        """Switch the main view to the Downloads pane."""
        self.navigation.switch_to_downloads()

    def switch_to_logs(self) -> None:
        """Switch the main view to the Logs pane."""
        self.navigation.switch_to_logs()

    def _on_key_pressed(
        self,
        controller: Gtk.EventControllerKey,
        keyval: int,
        keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        """Handles top-level window keyboard shortcuts."""
        return self.keybinds.on_key_pressed(controller, keyval, keycode, state)

    def switch_to_mods_list(self, game_id: str, mod_uid: str | None = None) -> None:
        """Switch to a specific game's mod list and highlight a mod."""
        self.navigation.switch_to_mods_list(game_id, mod_uid)

    def handle_protocol_url(self, url: str) -> None:
        """Route an incoming protocol URL (nxm:// or ror2mm://)."""
        if url.startswith("ror2mm://"):
            self.handle_ror2mm_url(url)
        else:
            self.handle_nxm_url(url)

    def handle_ror2mm_url(self, ror2mm_url: str) -> None:
        """Route the link only to a game where the package is listed."""
        if not parse_thunderstore_package_url(ror2mm_url):
            self.show_toast(translate("ui.thunderstore.invalid_ror2mm_url", url=ror2mm_url))
            return

        def _resolve() -> tuple[BaseGamePlugin, bool] | None:
            summary = self.manager.fetch_thunderstore_package_summary(
                ror2mm_url, include_readme=False
            )
            communities = {name.casefold() for name in summary.listed_communities}
            candidates = [
                plugin
                for plugin in plugin_registry.get_all_plugins()
                if plugin.thunderstore_community
                and plugin.thunderstore_community.casefold() in communities
            ]
            if not candidates:
                return None

            active_domain = get_game_domain(config.get_active_game_id())
            active = next((p for p in candidates if p.domain_name == active_domain), None)
            if active:
                return active, self._is_protocol_game_managed(active)
            for plugin in candidates:
                if self._is_protocol_game_managed(plugin):
                    return plugin, True
            return candidates[0], False

        def _route(target: tuple[BaseGamePlugin, bool] | None) -> None:
            if self._subscriptions_cleaned:
                return
            if target is None:
                self.show_toast(translate("ui.thunderstore.no_supported_community"))
                return
            plugin, managed = target
            self._route_protocol_download(
                plugin.game_id,
                plugin.display_name or plugin.game_id,
                managed,
                lambda: self._start_thunderstore_download(
                    plugin.game_id, ror2mm_url, plugin.thunderstore_community
                ),
            )

        def _on_resolve_error(error: Exception) -> None:
            if not self._subscriptions_cleaned:
                self.show_toast(translate("ui.thunderstore.fetch_failed", error=str(error)))

        run_in_background(_resolve, _route, _on_resolve_error)

    def handle_nxm_url(self, nxm_url: str) -> None:
        """Route an incoming NXM link by the game domain named in the URL."""
        if nxm_url.startswith("ror2mm://"):
            self.handle_ror2mm_url(nxm_url)
            return

        match = re.match(r"nxm://([^/]+)/mods/([^/]+)/files/([^/?]+)", nxm_url)
        if not match:
            # The download service reports malformed links.
            self._start_nxm_download(nxm_url)
            return

        domain = match[1]

        def _resolve() -> tuple[str, str, bool]:
            plugin = plugin_registry.find_plugin(domain)
            if plugin is None:
                return domain, domain, False
            return (
                plugin.game_id,
                plugin.display_name or plugin.game_id,
                self._is_protocol_game_managed(plugin),
            )

        def _route(target: tuple[str, str, bool]) -> None:
            if not self._subscriptions_cleaned:
                game_id, display_name, managed = target
                self._route_protocol_download(
                    game_id, display_name, managed, lambda: self._start_nxm_download(nxm_url)
                )

        def _on_resolve_error(error: Exception) -> None:
            if not self._subscriptions_cleaned:
                self.show_toast(str(error))

        run_in_background(_resolve, _route, _on_resolve_error)

    def _is_protocol_game_managed(self, plugin: BaseGamePlugin) -> bool:
        """Check a game's persisted configuration and existing library on the worker."""
        if plugin.is_configured:
            return True
        if plugin.deployment_root is None:
            return False
        return any(
            get_game_domain(game) == plugin.domain_name
            for game in self.manager.db.get_known_games()
        )

    def _route_protocol_download(
        self,
        game_id: str,
        display_name: str,
        managed: bool,
        start_download: Callable[[], None],
    ) -> None:
        def _select_and_start() -> None:
            if self._subscriptions_cleaned:
                return
            if get_game_domain(config.get_active_game_id()) != get_game_domain(game_id):
                self.on_game_selected(game_id)
                self.show_toast(translate("ui.nxm.switched_game_context", game=display_name))
            elif not managed:
                # A newly configured active game needs the normal library refresh as well.
                self.on_game_selected(game_id)
            start_download()

        if managed:
            _select_and_start()
        else:
            self._prompt_configure_game(game_id, display_name, _select_and_start)

    def _prompt_configure_game(
        self, game_id: str, display_name: str, on_configured: Callable[[], None]
    ) -> None:
        """Offer folder setup for the game named by this download."""
        heading = translate("ui.nxm.unmanaged_dialog.heading", game=display_name)
        body = translate("ui.nxm.unmanaged_dialog.body", game=display_name)

        def _on_response(_dialog: Any, response: str) -> None:
            if response == "configure" and not self._subscriptions_cleaned:
                self._configure_protocol_game(game_id, display_name, on_configured)

        if hasattr(Adw, "AlertDialog"):
            dialog = Adw.AlertDialog.new(heading, body)
        else:
            dialog = Adw.MessageDialog(transient_for=self, heading=heading, body=body)

        dialog.add_response("cancel", translate("ui.common.cancel"))
        dialog.add_response("configure", translate("ui.nxm.unmanaged_dialog.configure_btn"))
        dialog.set_response_appearance("configure", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("configure")
        dialog.set_close_response("cancel")
        dialog.connect("response", _on_response)
        if isinstance(dialog, Adw.MessageDialog):
            dialog.present()
        else:
            dialog.present(self)

    def _configure_protocol_game(
        self, game_id: str, display_name: str, on_configured: Callable[[], None]
    ) -> None:
        picker = Gtk.FileDialog(
            title=translate("ui.game_config.general.select_deployment_dialog", game=display_name)
        )

        def _on_error(error: Exception) -> None:
            if not self._subscriptions_cleaned:
                self.show_toast(
                    translate("ui.nxm.game_setup_failed", game=display_name, error=str(error))
                )

        def _on_folder_selected(dialog: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
            if self._subscriptions_cleaned:
                return
            try:
                folder = dialog.select_folder_finish(result)
            except GLib.Error as error:
                if not error.matches(
                    Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED
                ) and not error.matches(Gtk.dialog_error_quark(), Gtk.DialogError.CANCELLED):
                    _on_error(error)
                return
            if not folder or not (folder_path := folder.get_path()):
                self.show_toast(translate("ui.nxm.game_folder_required", game=display_name))
                return

            path = Path(folder_path)

            def _save() -> None:
                if not path.is_dir():
                    raise ValueError(translate("ui.nxm.game_folder_required", game=display_name))
                plugin = replace(
                    plugin_registry.get_plugin(game_id),
                    deployment_root=path,
                    dismissed_secondary_staging=False,
                )
                plugin_registry.save_plugin(plugin)

            run_in_background(_save, lambda _result: on_configured(), _on_error)

        picker.select_folder(self, None, _on_folder_selected)

    def _on_protocol_download_queued(self) -> bool:
        downloads = self.get_mounted_pane("downloads")
        if not self._subscriptions_cleaned and downloads is not None:
            downloads.ensure_polling()
        return GLib.SOURCE_REMOVE

    def _start_nxm_download(self, nxm_url: str) -> None:
        """Start the Nexus download with its original URL and browser token."""
        if config.focus_downloads_on_start:
            self.switch_to_downloads()

        def _on_nxm_error(error: Exception | str) -> bool:
            if not self._subscriptions_cleaned:
                self.show_toast(str(error))
            return GLib.SOURCE_REMOVE

        def _on_queue_error(error: Exception) -> None:
            if not self._subscriptions_cleaned:
                self.show_toast(
                    translate("ui.game_config.delete_downloads_busy")
                    if isinstance(error, GameDownloadInProgressError)
                    else str(error)
                )

        run_in_background(
            lambda: self.manager.handle_nxm_url(
                nxm_url,
                on_error=lambda error: GLib.idle_add(_on_nxm_error, error),
                on_queued=lambda: GLib.idle_add(self._on_protocol_download_queued),
            ),
            on_error=_on_queue_error,
        )

    def _start_thunderstore_download(
        self, game_id: str, ror2mm_url: str, community: str | None
    ) -> None:
        """Start the Thunderstore download with the resolved game and listing."""
        if config.focus_downloads_on_start:
            self.switch_to_downloads()

        error_shown = False

        def _on_error(error: Exception | str) -> bool:
            nonlocal error_shown
            if not error_shown and not self._subscriptions_cleaned:
                error_shown = True
                self.show_toast(
                    translate(
                        "ui.dialogs.add_thunderstore_mod.download_failed_toast", error=str(error)
                    )
                )
            return GLib.SOURCE_REMOVE

        def _on_queue_error(error: Exception) -> None:
            _on_error(error)

        run_in_background(
            lambda: self.manager.download_thunderstore_package(
                game_id,
                ror2mm_url,
                community=community,
                on_error=lambda error: GLib.idle_add(_on_error, error),
                on_queued=lambda: GLib.idle_add(self._on_protocol_download_queued),
            ),
            on_error=_on_queue_error,
        )

    def destroy(self) -> None:
        """Clean up active timers and sources then destroy window."""
        self._cleanup_subscriptions()
        try:
            self._cleanup_sources()
        except Exception as e:
            logger.debug("Failed cleaning up sources during window destroy: %s", e)
        super().destroy()

    def _cleanup_sources(self) -> None:
        self._disconnect_preferences_close_handler()
        for source in self._window_idle_sources:
            GLib.source_remove(source)
        self._window_idle_sources.clear()
        if getattr(self, "_memory_reclaim_source_id", 0):
            GLib.source_remove(self._memory_reclaim_source_id)
            self._memory_reclaim_source_id = 0
        self._finish_refresh()
        if self._requirement_sync is not None:
            self._requirement_sync.set()
            self._requirement_sync = None
        for token in self._game_batch_tasks.values():
            token.set()
        self._game_batch_tasks.clear()
        self.mod_sync.cleanup()
        update_checker = getattr(self, "_update_checker", None)
        if update_checker is not None:
            update_checker.cleanup()
        if hasattr(self, "navigation") and self.navigation and hasattr(self.navigation, "cleanup"):
            self.navigation.cleanup()
        if hasattr(self, "mod_actions") and self.mod_actions:
            try:
                self.mod_actions.cleanup()
            except Exception as e:
                logger.debug("Failed to cleanup mod actions: %s", e)
        if hasattr(self, "profile_viewing_banner") and self.profile_viewing_banner:
            try:
                self.profile_viewing_banner.cleanup()
            except Exception as e:
                logger.debug("Failed to cleanup profile viewing banner: %s", e)
        if hasattr(self, "library_pane") and hasattr(self.library_pane, "batch_progress"):
            try:
                self.library_pane.batch_progress._on_destroy()
            except Exception as e:
                logger.debug("Failed to stop downloads monitor: %s", e)
        lifecycle = getattr(self, "_pane_lifecycle", None)
        if lifecycle is not None:
            lifecycle.cancel_idle_timer()
        downloads = self.get_mounted_pane("downloads")
        if downloads is not None:
            try:
                downloads.stop_polling()
            except Exception as e:
                logger.debug("Failed to stop downloads polling: %s", e)
        logs = self.get_mounted_pane("logs")
        if logs is not None:
            try:
                logs.cleanup()
            except Exception as e:
                logger.debug("Failed to cleanup logs pane: %s", e)
        super()._cleanup_sources()

    def _cleanup_subscriptions(self) -> None:
        """Release owned listeners even when destroy bypasses close-request.

        GTK child destroy signals can wait for finalization; EventBus callbacks
        keep these children alive, so their existing cleanup hooks run explicitly.
        """
        if getattr(self, "_subscriptions_cleaned", False):
            return
        self._language_generation += 1
        self._subscriptions_cleaned = True
        prefs_window = None
        if self._preferences_close_handler is not None:
            prefs_window = self._preferences_close_handler[0]
        else:
            prefs_cls = globals().get("PreferencesWindow")
            if prefs_cls is not None:
                prefs_window = prefs_cls._instance
        if prefs_window is not None:
            try:
                prefs_window.close()
            except Exception:
                logger.exception("Failed closing preferences window on main window close")
        self._game_selection_seq = getattr(self, "_game_selection_seq", 0) + 1
        self._pending_summary_game = None
        if hasattr(self, "mod_sync") and self.mod_sync is not None:
            self.mod_sync.invalidate_pending_loads()
        mod_col_view = getattr(self, "mod_column_view", None)
        if mod_col_view is not None and hasattr(mod_col_view, "_on_view_destroy"):
            mod_col_view._on_view_destroy()
        fallback_popover = getattr(self, "_fallback_mod_popover", None)
        if fallback_popover is not None:
            self._fallback_mod_popover = None
            try:
                fallback_popover.popdown()
                if fallback_popover.get_parent() is not None:
                    fallback_popover.unparent()
            except Exception as e:
                logger.debug("Failed releasing fallback mod popover on close: %s", e)
        self.game_launcher.close()
        manager = getattr(self, "manager", None)
        if manager is not None:
            manager.conflict_service.close()
        from dunamodmanager.gui.cache.texture_cache import texture_cache

        texture_cache.close()
        if hasattr(self, "_event_unsubs"):
            for unsub in self._event_unsubs:
                try:
                    unsub()
                except Exception as e:
                    logger.debug("Failed unregistering EventBus handler on close: %s", e)
            self._event_unsubs.clear()
        lifecycle = getattr(self, "_pane_lifecycle", None)
        if lifecycle is not None:
            lifecycle.cleanup_all()
        for name in ("filter_panel", "details_pane"):
            pane = getattr(self, name, None)
            if pane is not None:
                try:
                    pane.cleanup()
                except Exception:
                    logger.exception("Failed cleaning up %s", name)
        library = getattr(self, "library_pane", None)
        if library is not None:
            for name in ("games_section", "management_section"):
                section = getattr(library, name, None)
                if section is not None:
                    try:
                        section.cleanup()
                    except Exception:
                        logger.exception("Failed cleaning up library %s", name)

    def _on_close_request(self, window: Gtk.Window) -> bool:
        """Persist window geometry and state on close."""
        self._cleanup_subscriptions()
        self._cleanup_sources()
        self._capture_window_state()

        # Standalone windows do not have an application shutdown handler.
        from dunamodmanager.gui.app import DunaModManagerApp

        app = self.get_application()
        if isinstance(app, DunaModManagerApp):
            app.quit()
        else:
            config.save_ui_state()
            config.save_settings()
        return False

    def _flush_troubleshooting_session(self) -> None:
        from dunamodmanager.core.troubleshooting.bisector import BisectorStage
        from dunamodmanager.core.troubleshooting.persistence import save_troubleshooting_session

        pane = self.get_mounted_pane("troubleshoot")
        if pane is None:
            return
        session = pane.session_manager
        engine = pane.bisector_engine
        if session.state.get("restore_pending") or (
            engine is not None
            and engine.stage not in (BisectorStage.COMPLETE, BisectorStage.ABORTED)
            and not getattr(pane._current_step_info, "is_terminal", False)
        ):
            if not save_troubleshooting_session(
                session,
                engine,
                config_dir=config.config_dir,
                expected_revision=session.persistence_revision,
            ):
                raise RuntimeError("Troubleshooting session changed during shutdown")

    def _capture_window_state(self) -> None:
        cur_w = self.get_width()
        cur_h = self.get_height()
        if cur_w <= 0 or cur_h <= 0:
            cur_w, cur_h = self.get_default_size()
        if cur_w > 0:
            config.ui_state["window_width"] = cur_w
        if cur_h > 0:
            config.ui_state["window_height"] = cur_h
        config.ui_state["window_maximized"] = self.is_maximized()
        if hasattr(self, "main_paned"):
            main_pos = self.main_paned.get_position()
            if main_pos >= SIDEBAR_DEFAULT_WIDTH:
                config.ui_state["sidebar_width"] = self._saved_sidebar_width
        if (
            hasattr(self, "_saved_preview_width")
            and self._saved_preview_width >= MOD_DETAILS_MIN_WIDTH
        ):
            config.ui_state["details_pane_width"] = self._saved_preview_width
        if hasattr(self, "_is_right_pane_visible"):
            config.ui_state["preview_pane_visible"] = self._is_right_pane_visible()

    def select_mod_by_id(self, mod_uid: str) -> bool:
        """Find, select, and scroll to a mod in the main mod list by its mod_uid or group_id."""
        return self.navigation.select_mod_by_id(mod_uid)

    def open_deployment_health(self, mod_uid: str | None = None) -> None:
        """Switch to Deployment Health view."""
        if hasattr(self, "stack") and self.stack:
            self.stack.set_visible_child_name("deployment_health")
            pane = getattr(self, "deployment_health_pane", None)
            if pane:
                if getattr(pane, "_needs_game_refresh", False):
                    pane._needs_game_refresh = False
                    pane.on_game_changed(config.active_game_id)
                elif getattr(pane, "_needs_refresh", False):
                    pane._needs_refresh = False
                    pane.run_scan(focus_mod_uid=mod_uid)

    def update_conflict_badge(self, count: int) -> None:
        """Update conflict badge count in the sidebar tools section."""
        if hasattr(self, "library_pane") and hasattr(self.library_pane, "tools_section"):
            self.library_pane.tools_section.set_conflict_badge_count(count)

    def open_dependency_analyzer(self) -> None:
        """Switch to Dependency Analyzer view."""
        if hasattr(self, "stack") and self.stack:
            if hasattr(self, "library_pane") and hasattr(self.library_pane, "tools_section"):
                row = getattr(self.library_pane.tools_section, "missing_deps_row", None)
                if row:
                    self.library_pane.nav_list.select_row(row)
            self.stack.set_visible_child_name("dependency_analyzer")
            if hasattr(self, "dependency_analyzer_pane"):
                if getattr(self.dependency_analyzer_pane, "_needs_game_refresh", False):
                    self.dependency_analyzer_pane._needs_game_refresh = False
                    active_game = config.active_game_id
                    if active_game:
                        self.dependency_analyzer_pane.on_game_changed(active_game)
                elif not getattr(self.dependency_analyzer_pane, "_data", None):
                    self.dependency_analyzer_pane.refresh_data()

    def update_missing_deps_badge(self, count: int) -> None:
        """Update missing dependency badge count in the sidebar tools section."""
        if hasattr(self, "library_pane") and hasattr(self.library_pane, "tools_section"):
            self.library_pane.tools_section.set_missing_deps_badge_count(count)

    def update_mod_ignored_state(self, mod_uid: str, ignored: bool) -> None:
        """Update in-memory update_ignored state for a mod."""
        self.mod_actions.update_mod_ignored_state(mod_uid, ignored)

    def on_set_active_version(self, action, param) -> None:
        self.mod_actions.on_set_active_version(action, param)

    def on_version_changed(self, item, new_file_name: str) -> None:
        self.mod_actions.on_version_changed(item, new_file_name)

    def build_filter_panel_content(self) -> None:
        """Dynamically populate filter accordion groups from mod list store."""
        self.filter_panel.build_filter_panel_content()

    def _build_filter_panel_content(self) -> None:
        self.build_filter_panel_content()

    def _on_reset_filters_clicked(self, _btn: Gtk.Button | None = None) -> None:
        """Reset all active advanced filters and update list view."""
        self.filter_panel.reset_filters(_btn)

    def open_dependency_graph(self) -> None:
        """Open the interactive dependency graph window."""
        self._on_open_dependency_graph(None)

    def _on_open_dependency_graph(self, _btn: Gtk.Button | None = None) -> None:
        """Open the interactive dependency graph window."""
        game_name = config.get_active_game_id()
        if not game_name:
            return

        from dunamodmanager.gui.dependency_graph import DependencyGraphWindow

        if self.stack.get_visible_child_name() in (
            "downloads",
            "logs",
            "game_logs",
            "troubleshoot",
        ):
            self.stack.set_visible_child_name("list")
        DependencyGraphWindow.open(game_name, self.manager, parent_window=self)

    def _on_open_missing_deps_dialog(self, _action=None, _param=None) -> None:
        """Open the Dedicated Dependency Analyzer view."""
        self.open_dependency_analyzer()

    def _on_open_game_log_parser(self, _btn: Gtk.Button | None = None) -> None:
        """Open the game log parser diagnostic view."""
        if not config.get_active_game_id():
            return
        if hasattr(self, "stack") and self.stack:
            if hasattr(self, "library_pane") and hasattr(self.library_pane, "nav_list"):
                row = getattr(self.library_pane.tools_section, "log_parser_row", None)
                if row and self.library_pane.nav_list.get_selected_row() != row:
                    self.library_pane.nav_list.select_row(row)
            self.stack.set_visible_child_name("game_logs")
            if hasattr(self, "game_log_parser_pane"):
                self.game_log_parser_pane.load_logs()

    def _on_return_to_troubleshooter(self) -> None:
        """Switch navigation back to the active Troubleshooting Assistant."""
        if hasattr(self, "stack") and self.stack:
            if hasattr(self, "library_pane") and hasattr(self.library_pane, "nav_list"):
                row = getattr(self.library_pane.tools_section, "troubleshooting_row", None)
                if row:
                    self.library_pane.nav_list.select_row(row)
            self.stack.set_visible_child_name("troubleshoot")

    def _on_open_troubleshooting(self, _btn: Gtk.Button | None = None) -> None:
        """Open the troubleshooting assistant view."""
        if hasattr(self, "stack") and self.stack:
            if hasattr(self, "library_pane") and hasattr(self.library_pane, "nav_list"):
                row = getattr(self.library_pane.tools_section, "troubleshooting_row", None)
                if row and self.library_pane.nav_list.get_selected_row() != row:
                    self.library_pane.nav_list.select_row(row)
            self.stack.set_visible_child_name("troubleshoot")
            if hasattr(self, "troubleshoot_pane"):
                active_gid = getattr(config, "active_game_id", None) or config.get_active_game_id()
                self.troubleshoot_pane.load_config(active_gid)

    def _on_open_modding_tools(self, _btn: Gtk.Button | None = None) -> None:
        """Open the modding tools management and execution view."""
        active_gid = config.get_active_game_id()
        if not active_gid:
            return
        if hasattr(self, "stack") and self.stack:
            if hasattr(self, "library_pane") and hasattr(self.library_pane, "nav_list"):
                row = getattr(self.library_pane.tools_section, "modding_tools_row", None)
                if row and self.library_pane.nav_list.get_selected_row() != row:
                    self.library_pane.nav_list.select_row(row)
            self.stack.set_visible_child_name("modding_tools")
            if hasattr(self, "modding_tools_pane"):
                if getattr(self.modding_tools_pane, "current_game", None) != active_gid:
                    self.modding_tools_pane.on_game_changed(active_gid)
                else:
                    self.modding_tools_pane.load_tools()

    def _on_open_deploy_order(self, _btn: Gtk.Button | None = None) -> None:
        """Open the deploy order priority management view."""
        active_gid = config.get_active_game_id()
        if not active_gid:
            return
        if hasattr(self, "stack") and self.stack:
            if hasattr(self, "library_pane") and hasattr(self.library_pane, "nav_list"):
                row = getattr(self.library_pane.tools_section, "deploy_order_row", None)
                if row and self.library_pane.nav_list.get_selected_row() != row:
                    self.library_pane.nav_list.select_row(row)
            self.stack.set_visible_child_name("deploy_order")
            if hasattr(self, "deploy_order_pane"):
                if getattr(self.deploy_order_pane, "current_game", None) != active_gid:
                    self.deploy_order_pane.on_game_changed(active_gid)
                else:
                    self.deploy_order_pane.load_orders()

    def _check_interrupted_troubleshooting_session(self) -> bool:
        """Check if an incomplete troubleshooting bisection was interrupted by app exit/crash."""
        from dunamodmanager.core.troubleshooting.persistence import (
            list_saved_troubleshooting_sessions,
            list_unreadable_troubleshooting_sessions,
        )

        def _scan_sessions() -> tuple[list[dict[str, Any]], list[Any]]:
            sessions = list_saved_troubleshooting_sessions()
            unreadable = list_unreadable_troubleshooting_sessions()
            return sessions, unreadable

        def _loaded(payload: tuple[list[dict[str, Any]], list[Any]]) -> None:
            sessions, unreadable = payload
            items: list[tuple[str, Any]] = [("session", data) for data in sessions]
            items.extend(("unreadable", status) for status in unreadable)
            remaining = iter(items)

            def _present_next() -> None:
                if getattr(self, "_subscriptions_cleaned", False) is True:
                    return
                entry = next(remaining, None)
                if entry is None:
                    return
                kind, data = entry
                if kind == "unreadable":
                    MainWindow._present_unreadable_troubleshooting_checkpoint(
                        self, data, _present_next
                    )
                else:
                    MainWindow._present_troubleshooting_recovery(self, data, _present_next)

            _present_next()

        if not getattr(self, "_subscriptions_cleaned", False):
            run_in_background(_scan_sessions, _loaded)
        return False

    def _present_unreadable_troubleshooting_checkpoint(
        self, status: Any, present_next: Callable[[], None]
    ) -> None:
        gid = getattr(status, "game_id", "") or ""
        plugin = (
            (plugin_registry.find_plugin(gid) or plugin_registry.get_plugin(gid)) if gid else None
        )
        game_title = (
            (getattr(plugin, "display_name", "") or getattr(plugin, "game_id", "") or str(gid))
            if plugin is not None
            else (gid or translate("ui.main_window.bisection_restore.unknown_game"))
        )
        error_text = getattr(status, "error", "") or ""
        dialog = Adw.AlertDialog(
            heading=translate("ui.main_window.bisection_restore.unreadable_heading"),
            body=translate(
                "ui.main_window.bisection_restore.unreadable_body",
                title=game_title,
                error=error_text,
            ),
        )
        dialog.add_response("defer", translate("ui.main_window.bisection_restore.decide_later"))
        dialog.add_response("retry", translate("ui.main_window.bisection_restore.retry_read"))
        dialog.set_default_response("defer")
        dialog.set_close_response("defer")

        def _on_response(_dlg: Adw.AlertDialog, response: str) -> None:
            if getattr(self, "_subscriptions_cleaned", False) is True:
                return
            if response == "retry":
                if gid:
                    self.on_game_selected(gid)
                if hasattr(self, "navigation") and self.navigation:
                    self.navigation.switch_to_troubleshoot()
                if hasattr(self, "troubleshoot_pane") and self.troubleshoot_pane:
                    self.troubleshoot_pane.load_for_active_game(gid, force=True)
            present_next()

        dialog.connect("response", _on_response)
        dialog.present(self)

    def _present_troubleshooting_recovery(
        self, data: dict[str, Any], present_next: Callable[[], None]
    ) -> None:
        from dunamodmanager.core.troubleshooting.persistence import clear_troubleshooting_session

        gid = data.get("game_id", "")
        plugin = plugin_registry.find_plugin(gid) or plugin_registry.get_plugin(gid)
        game_title = (
            getattr(plugin, "display_name", "") or getattr(plugin, "game_id", "") or str(gid)
        )

        session_data = data.get("session") or {}
        session_state = session_data.get("state") or {}
        bisector_data = data.get("bisector") or {}
        cleanup_pending = session_state.get("cleanup_pending") is True
        restore_pending = session_state.get("restore_pending") is True
        reconciliation_required = session_state.get("reconciliation_required") is True
        step_num = bisector_data.get("step_number", 0)
        total_steps = bisector_data.get("total_estimated_steps", 0)
        stage_str = bisector_data.get("stage", "")

        detail = ""
        if stage_str:
            detail = translate(
                "ui.main_window.bisection_restore.stage_detail",
                stage=stage_str,
                step=step_num,
                total=total_steps,
            )

        if cleanup_pending:
            heading = translate("ui.main_window.bisection_restore.cleanup_pending_heading")
            body = translate(
                "ui.main_window.bisection_restore.cleanup_pending_body",
                title=game_title,
            )
        elif reconciliation_required:
            heading = translate("ui.main_window.bisection_restore.reconciliation_heading")
            body = translate(
                "ui.main_window.bisection_restore.reconciliation_body",
                title=game_title,
            )
        elif restore_pending:
            heading = translate("ui.main_window.bisection_restore.restore_pending_heading")
            body = translate(
                "ui.main_window.bisection_restore.restore_pending_body",
                title=game_title,
            )
        else:
            heading = translate("ui.main_window.bisection_restore.dialog_heading")
            body = translate(
                "ui.main_window.bisection_restore.dialog_body",
                title=game_title,
                detail=detail,
            )

        dialog = Adw.AlertDialog(heading=heading, body=body)
        dialog.add_response("defer", translate("ui.main_window.bisection_restore.decide_later"))
        if cleanup_pending:
            dialog.add_response(
                "restore", translate("ui.main_window.bisection_restore.finish_cleanup")
            )
            dialog.set_response_appearance("restore", Adw.ResponseAppearance.SUGGESTED)
            dialog.set_default_response("restore")
        elif reconciliation_required:
            dialog.add_response(
                "resume", translate("ui.main_window.bisection_restore.resume_bisection")
            )
            dialog.set_default_response("defer")
        elif restore_pending:
            dialog.add_response(
                "discard", translate("ui.main_window.bisection_restore.discard_session")
            )
            dialog.add_response(
                "restore", translate("ui.main_window.bisection_restore.finish_restore")
            )
            dialog.set_response_appearance("discard", Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.set_response_appearance("restore", Adw.ResponseAppearance.SUGGESTED)
            dialog.set_default_response("restore")
        else:
            dialog.add_response(
                "discard", translate("ui.main_window.bisection_restore.discard_session")
            )
            dialog.add_response(
                "restore", translate("ui.main_window.bisection_restore.restore_initial")
            )
            dialog.add_response(
                "resume", translate("ui.main_window.bisection_restore.resume_bisection")
            )
            dialog.set_response_appearance("discard", Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.set_response_appearance("restore", Adw.ResponseAppearance.SUGGESTED)
            dialog.set_response_appearance("resume", Adw.ResponseAppearance.SUGGESTED)
            dialog.set_default_response("resume")
        dialog.set_close_response("defer")

        def _on_response(_dlg: Adw.AlertDialog, response: str) -> None:
            if getattr(self, "_subscriptions_cleaned", False) is True:
                return
            if response == "defer":
                present_next()
                return
            if response == "resume":
                if gid:
                    self.on_game_selected(gid)

                if hasattr(self, "navigation") and self.navigation:
                    self.navigation.switch_to_troubleshoot()
                elif hasattr(self, "_on_open_troubleshooting"):
                    self._on_open_troubleshooting()

                if hasattr(self, "troubleshoot_pane") and self.troubleshoot_pane:
                    self.troubleshoot_pane.resume_saved_session()
                present_next()

            elif response == "restore":
                self.show_toast(translate("ui.main_window.bisection_restore.restoring_toast"))
                pane = self.get_mounted_pane("troubleshoot")
                live_session = getattr(pane, "session_manager", None)
                if live_session is not None and live_session.game_id != gid:
                    live_session = None

                def _bg_restore() -> Any:
                    from dunamodmanager.core.troubleshooting.session import (
                        restore_saved_troubleshooting_session,
                    )

                    return restore_saved_troubleshooting_session(
                        session_data,
                        bisector_data,
                        gid,
                        self.manager,
                        live_session=live_session,
                    )

                def _on_restore_success(res: Any) -> None:
                    if getattr(self, "_subscriptions_cleaned", False) is True:
                        return
                    conflict_reason = getattr(res, "conflict_reason", None)
                    if getattr(res, "cleanup_pending", False):
                        self.show_toast(
                            translate("ui.troubleshooting.toasts.restore_cleanup_pending")
                        )
                    elif conflict_reason == "profile_mismatch":
                        self.show_toast(
                            translate("ui.troubleshooting.toasts.restore_conflict_profile")
                        )
                    elif conflict_reason == "loadout_drift":
                        self.show_toast(
                            translate("ui.troubleshooting.toasts.restore_conflict_drift")
                        )
                    elif conflict_reason == "checkpoint_inconsistent":
                        self.show_toast(
                            translate("ui.troubleshooting.toasts.restore_conflict_inconsistent")
                        )
                    elif res and getattr(res, "error_count", 0) > 0:
                        self.show_toast(
                            translate(
                                "ui.troubleshooting.toasts.restored_errors", count=res.error_count
                            )
                        )
                    else:
                        self.show_toast(translate("ui.troubleshooting.toasts.restored_success"))
                        if pane and pane.session_manager is live_session:
                            pane.reset_view_state()
                    self.refresh_mods(immediate=True)
                    present_next()

                def _on_restore_error(err: Exception) -> None:
                    if getattr(self, "_subscriptions_cleaned", False) is True:
                        return
                    logger.error("Failed restoring snapshot from saved session: %s", err)
                    self.show_toast(
                        translate("ui.troubleshooting.toasts.restore_failed", error=err)
                    )
                    self.refresh_mods(immediate=True)
                    present_next()

                run_in_background(
                    _bg_restore,
                    on_success=_on_restore_success,
                    on_error=_on_restore_error,
                )

            elif response == "discard":
                pane = self.get_mounted_pane("troubleshoot")
                session = getattr(pane, "session_manager", None)
                if session is not None and session.game_id != gid:
                    session = None

                def _bg_discard() -> None:
                    clear_troubleshooting_session(gid, session=session)
                    if session is not None:
                        session.end_session(restore=False)

                def _on_discard_done(_: Any) -> None:
                    if getattr(self, "_subscriptions_cleaned", False) is True:
                        return
                    if pane and pane.session_manager is session:
                        pane.reset_view_state()
                    self.show_toast(translate("ui.main_window.bisection_restore.discarded_toast"))
                    present_next()

                def _on_discard_error(err: Exception) -> None:
                    if getattr(self, "_subscriptions_cleaned", False) is True:
                        return
                    logger.error("Failed discarding troubleshooting checkpoint: %s", err)
                    self.show_toast(
                        translate(
                            "ui.main_window.bisection_restore.discard_failed_toast",
                            error=err,
                        )
                    )
                    present_next()

                run_in_background(_bg_discard, _on_discard_done, _on_discard_error)

        dialog.connect("response", _on_response)
        dialog.present(self)

    # ── Bisection Scoping Mode ───────────────────────────────────────────────
    def enter_bisection_scoping_mode(self, game_id: str, on_done: Any = None) -> None:
        """Enter mod list bisection scoping configuration mode."""
        self._bisection_scoping_game_id = game_id
        self._bisection_scoping_on_done = on_done

        if hasattr(self, "manager") and self.manager:
            manager = self.manager

            def _sync_scoping_tags() -> dict[str, list[Any]]:
                try:
                    manager.ensure_troubleshooting_tags(game_id)
                except Exception:
                    logger.exception("Failed to ensure troubleshooting tags for %s", game_id)
                try:
                    return manager.get_all_mod_tags(game_id, include_internal=True) or {}
                except Exception:
                    logger.exception("Failed to sync tags on enter scoping mode for %s", game_id)
                    return {}

            def _on_scoping_tags_synced(all_tags_map: dict[str, list[Any]]) -> None:
                if (
                    getattr(self, "_subscriptions_cleaned", False) is True
                    or getattr(self, "_bisection_scoping_game_id", None) != game_id
                ):
                    return
                if all_tags_map:
                    self.update_multiple_mod_tags_in_place(all_tags_map)
                if hasattr(self, "details_pane") and self.details_pane:
                    self.details_pane.refresh_tags()

            run_in_background(_sync_scoping_tags, _on_scoping_tags_synced)

        # Preserve current status filters and switch to Enabled only
        filter_panel = getattr(self, "filter_panel", None)
        if filter_panel:
            self._saved_scoping_status_filters = (
                set(filter_panel.active_status_filters),
                set(filter_panel.excluded_status_filters),
            )
            filter_panel.active_status_filters = {ModStatus.ENABLED}
            filter_panel.excluded_status_filters.clear()
            filter_panel._filter_cached_sets = None
            filter_panel.build_filter_panel_content()
            self._schedule_window_idle(filter_panel._notify_filter_changed)

        self.bisection_scoping_banner.set_visible(True)
        sel_count = (
            self.selection_model.get_selection().get_size()
            if hasattr(self, "selection_model") and self.selection_model
            else 0
        )
        self.bisection_scoping_banner.update_selection_count(sel_count)
        if self.stack.get_visible_child_name() != "list":
            self.stack.set_visible_child_name("list")

        if hasattr(self, "list_store") and self.list_store:
            for i in range(self.list_store.get_n_items()):
                if it := self.list_store.get_item(i):
                    it.notify("title")

        if hasattr(self, "details_pane") and self.details_pane:
            self.details_pane.refresh_tags()

    def exit_bisection_scoping_mode(self) -> None:
        """Exit mod list bisection scoping configuration mode."""
        self.bisection_scoping_banner.set_visible(False)
        self._bisection_scoping_on_done = None
        self._bisection_scoping_game_id = None

        # Restore preserved status filters and reset troubleshooting filters
        filter_panel = getattr(self, "filter_panel", None)
        if filter_panel:
            filter_panel.active_troubleshooting_filters.clear()
            filter_panel.excluded_troubleshooting_filters.clear()
            if self._saved_scoping_status_filters is not None:
                saved_active, saved_excluded = self._saved_scoping_status_filters
                filter_panel.active_status_filters = saved_active
                filter_panel.excluded_status_filters = saved_excluded
                self._saved_scoping_status_filters = None
            filter_panel._filter_cached_sets = None
            filter_panel.build_filter_panel_content()
            self._schedule_window_idle(filter_panel._notify_filter_changed)

        if hasattr(self, "list_store") and self.list_store:
            for i in range(self.list_store.get_n_items()):
                if it := self.list_store.get_item(i):
                    it.notify("title")

        if hasattr(self, "details_pane") and self.details_pane:
            self.details_pane.refresh_tags()

    def _on_scoping_pin_selected(self) -> None:
        """Tag selected mods with TAG_ALWAYS_INCLUDE and remove exclusion."""
        selected_mods = self._get_selected_mods()
        if not selected_mods:
            return
        mod_uids = [str(m.mod_uid) for m in selected_mods if m.mod_uid]
        if not mod_uids:
            return
        game_id = getattr(self, "_bisection_scoping_game_id", None) or config.get_active_game_id()
        manager = self.manager
        seq = getattr(self, "_scoping_tag_seq", 0) + 1
        self._scoping_tag_seq = seq

        def _task() -> dict[str, list[Any]]:
            manager.add_mod_tags_batch(game_id, mod_uids, TAG_ALWAYS_INCLUDE)
            manager.remove_mod_tags_batch(game_id, mod_uids, TAG_NEVER_INCLUDE)
            all_tags_map = manager.get_all_mod_tags(game_id, include_internal=True) or {}
            return {m_id: all_tags_map.get(m_id, []) for m_id in mod_uids}

        def _on_success(target_map: dict[str, list[Any]]) -> None:
            if (
                not is_window_game_current(self, game_id, config.get_active_game_id())
                or getattr(self, "_scoping_tag_seq", 0) != seq
            ):
                return
            self.update_multiple_mod_tags_in_place(target_map)
            self.show_toast(
                translate_plural("ui.troubleshooting.scoping_pinned_count", len(mod_uids))
            )

        run_in_background(
            _task,
            _on_success,
            lambda err: logger.error("Failed pinning scoping mods for %s: %s", game_id, err),
        )

    def _on_scoping_exclude_selected(self) -> None:
        """Tag selected mods with TAG_NEVER_INCLUDE and remove always include / prereq."""
        selected_mods = self._get_selected_mods()
        if not selected_mods:
            return
        mod_uids = [str(m.mod_uid) for m in selected_mods if m.mod_uid]
        if not mod_uids:
            return
        game_id = getattr(self, "_bisection_scoping_game_id", None) or config.get_active_game_id()
        manager = self.manager
        seq = getattr(self, "_scoping_tag_seq", 0) + 1
        self._scoping_tag_seq = seq

        def _task() -> dict[str, list[Any]]:
            manager.add_mod_tags_batch(game_id, mod_uids, TAG_NEVER_INCLUDE)
            manager.remove_mod_tags_batch(game_id, mod_uids, TAG_ALWAYS_INCLUDE)
            manager.remove_mod_tags_batch(game_id, mod_uids, TAG_SAVE_PREREQ)
            all_tags_map = manager.get_all_mod_tags(game_id, include_internal=True) or {}
            return {m_id: all_tags_map.get(m_id, []) for m_id in mod_uids}

        def _on_success(target_map: dict[str, list[Any]]) -> None:
            if (
                not is_window_game_current(self, game_id, config.get_active_game_id())
                or getattr(self, "_scoping_tag_seq", 0) != seq
            ):
                return
            self.update_multiple_mod_tags_in_place(target_map)
            self.show_toast(
                translate_plural("ui.troubleshooting.scoping_excluded_count", len(mod_uids))
            )

        run_in_background(
            _task,
            _on_success,
            lambda err: logger.error("Failed excluding scoping mods for %s: %s", game_id, err),
        )

    def _on_scoping_clear_tags(self) -> None:
        """Clear all troubleshooting internal tags from selected mods."""
        selected_mods = self._get_selected_mods()
        if not selected_mods:
            return
        mod_uids = [str(m.mod_uid) for m in selected_mods if m.mod_uid]
        if not mod_uids:
            return
        game_id = getattr(self, "_bisection_scoping_game_id", None) or config.get_active_game_id()
        manager = self.manager
        seq = getattr(self, "_scoping_tag_seq", 0) + 1
        self._scoping_tag_seq = seq

        def _task() -> dict[str, list[Any]]:
            manager.remove_mod_tags_batch(game_id, mod_uids, TAG_ALWAYS_INCLUDE)
            manager.remove_mod_tags_batch(game_id, mod_uids, TAG_NEVER_INCLUDE)
            manager.remove_mod_tags_batch(game_id, mod_uids, TAG_SAVE_PREREQ)
            all_tags_map = manager.get_all_mod_tags(game_id, include_internal=True) or {}
            return {m_id: all_tags_map.get(m_id, []) for m_id in mod_uids}

        def _on_success(target_map: dict[str, list[Any]]) -> None:
            if (
                not is_window_game_current(self, game_id, config.get_active_game_id())
                or getattr(self, "_scoping_tag_seq", 0) != seq
            ):
                return
            self.update_multiple_mod_tags_in_place(target_map)
            self.show_toast(
                translate_plural("ui.troubleshooting.scoping_cleared_count", len(mod_uids))
            )

        run_in_background(
            _task,
            _on_success,
            lambda err: logger.error("Failed clearing scoping tags for %s: %s", game_id, err),
        )

    def _on_scoping_done(self) -> None:
        """Exit scoping mode and return to troubleshooting view."""
        cb = getattr(self, "_bisection_scoping_on_done", None)
        self.exit_bisection_scoping_mode()
        self.stack.set_visible_child_name("troubleshoot")
        if callable(cb):
            cb()

    def _on_open_profiles_dialog(self, _action=None, _param=None) -> None:
        """Open the Mod Profiles manager dialog."""
        from dunamodmanager.gui.profiles_dialog import ProfilesDialog

        game_name = _param.get_string() if _param is not None else config.get_active_game_id()

        def _on_switched() -> None:
            if game_name == config.get_active_game_id():
                self.update_header_profile_label()
                self.load_mods_from_db(immediate=True)

        ProfilesDialog.open(
            game_name=game_name,
            manager=self.manager,
            parent_window=self,
            on_profile_switched=_on_switched,
        )

    @property
    def is_viewing_inactive_profile(self) -> bool:
        """Return True if currently viewing an inactive profile in draft/view mode."""
        return bool(self.viewed_profile_id and self.profile_draft_session is not None)

    def toggle_draft_mod_status(self, item: Any) -> str:
        """Toggle mod status in draft session purely in-memory without disk/DB operations."""
        if not self.profile_draft_session:
            return ModStatus.DOWNLOADED

        active_file = getattr(item, "active_file_name", "") or ""
        mod_uid = str(getattr(item, "mod_uid", "") or "")
        current_status = getattr(item, "active_status", None) or getattr(item, "status", None)

        new_status = self.profile_draft_session.toggle_mod(
            active_file, mod_uid=mod_uid, current_status=current_status
        )

        item.active_status = new_status
        item.status = new_status

        files = getattr(item, "files", None) or []
        for f in files:
            if isinstance(f, dict) and f.get("file_name") == active_file:
                f["status"] = new_status

        self._refresh_item_inplace(item, new_status=new_status)
        self.update_profile_viewing_banner_dirty()
        return new_status

    def update_profile_viewing_banner_dirty(self) -> None:
        """Update uncommitted change count in the banner."""
        if hasattr(self, "profile_viewing_banner") and self.profile_draft_session:
            self.profile_viewing_banner.update_dirty_status(self.profile_draft_session.dirty_count)

    def select_viewed_profile(self, profile_id: str, profile_name: str | None = None) -> None:
        """Switch the viewed profile in the mod table without immediately deploying to disk."""
        game_name = self.current_game or config.get_active_game_id()
        if not game_name:
            return

        generation = getattr(self, "_profile_select_generation", 0) + 1
        self._profile_select_generation = generation
        manager = self.manager
        domain = get_game_domain(game_name)

        def _load_profile() -> tuple[str, str, str, dict[str, Any] | None]:
            active_prof = manager.get_active_profile(game_name)
            active_pid = str(active_prof["profile_id"]) if active_prof else "default"
            active_pname = (
                str(active_prof["name"])
                if active_prof
                else translate("ui.profiles.default_profile_name")
            )
            if profile_id == active_pid:
                return active_pid, active_pname, active_pname, None
            resolved_name = profile_name
            if not resolved_name:
                profiles = manager.get_profiles(game_name)
                match = next((p for p in profiles if str(p["profile_id"]) == profile_id), None)
                resolved_name = str(match["name"]) if match else profile_id
            raw_states = manager.profile_service.get_profile_states(domain, profile_id)
            return active_pid, active_pname, resolved_name, raw_states

        def _on_loaded(result: tuple[str, str, str, dict[str, Any] | None]) -> None:
            if (
                getattr(self, "_subscriptions_cleaned", False) is True
                or generation != getattr(self, "_profile_select_generation", 0)
                or (self.current_game or config.get_active_game_id()) != game_name
            ):
                return
            active_pid, active_pname, resolved_name, raw_states = result
            if profile_id == active_pid:
                self.viewed_profile_id = None
                self.profile_draft_session = None
                if hasattr(self, "profile_viewing_banner"):
                    self.profile_viewing_banner.hide_banner()
                self.update_header_profile_label()
                self.load_mods_from_db(immediate=True)
                deploy_order = self.get_mounted_pane("deploy_order")
                if deploy_order is not None and deploy_order.current_game == self.current_game:
                    deploy_order.load_orders()
            else:
                self.viewed_profile_id = profile_id
                self.profile_draft_session = ProfileDraftSession(
                    domain, profile_id, resolved_name, initial_states=raw_states
                )
                if hasattr(self, "profile_viewing_banner"):
                    self.profile_viewing_banner.show_banner(
                        profile_id, resolved_name, active_pname, dirty_count=0
                    )
                self.update_header_profile_label()
                self.load_mods_from_db(immediate=True)
                deploy_order = self.get_mounted_pane("deploy_order")
                if deploy_order is not None and deploy_order.current_game == self.current_game:
                    deploy_order.load_orders()

        run_in_background(
            _load_profile,
            _on_loaded,
            lambda err: logger.error("Failed loading viewed profile %s: %s", profile_id, err),
        )

    def _on_save_viewed_profile_draft(self, *, on_saved: Callable[[], None] | None = None) -> None:
        """Persist draft session states to mod_profile_states without deploying to disk."""
        session = self.profile_draft_session
        if not session or not session.is_dirty:
            if on_saved is not None:
                on_saved()
            return
        game_name = self.current_game or config.get_active_game_id()
        if not game_name:
            return
        domain = get_game_domain(game_name)
        saved_snapshot = dict(session.draft_states)
        states = session.export_states_for_db()
        manager = self.manager

        def _save_task() -> None:
            manager.db.profiles.save_profile_state(domain, session.profile_id, states)

        def _on_saved(_res: Any) -> None:
            if getattr(self, "_subscriptions_cleaned", False) is True:
                return
            session.mark_saved(saved_snapshot)
            if self.profile_draft_session is session:
                self.update_profile_viewing_banner_dirty()
            self.show_toast(translate("ui.profiles.toasts.saved", name=session.profile_name))
            if on_saved is not None:
                on_saved()

        run_in_background(
            _save_task,
            _on_saved,
            lambda err: logger.error("Failed saving profile draft %s: %s", session.profile_id, err),
        )

    def _on_activate_viewed_profile(self) -> None:
        """Deploy and activate the currently viewed profile."""
        from dunamodmanager.gui.profiles_dialog import confirm_and_switch_profile

        game_name = self.current_game or config.get_active_game_id()
        target_id = self.viewed_profile_id
        if not game_name or not target_id:
            return

        session = self.profile_draft_session
        saved_snapshot = dict(session.draft_states) if (session and session.is_dirty) else None
        dirty_states = (
            session.export_states_for_db()
            if (session is not None and saved_snapshot is not None)
            else None
        )
        domain = get_game_domain(game_name)
        manager = self.manager

        def _prepare() -> str:
            profiles = manager.get_profiles(game_name)
            match = next((p for p in profiles if str(p["profile_id"]) == target_id), None)
            target_name = str(match["name"]) if match and match.get("name") else target_id
            if dirty_states is not None:
                manager.db.profiles.save_profile_state(domain, target_id, dirty_states)
            return target_name

        def _on_prepared(target_name: str) -> None:
            if session and saved_snapshot is not None:
                session.mark_saved(saved_snapshot)
            if (
                not is_window_game_current(self, game_name, config.get_active_game_id())
                or self.viewed_profile_id != target_id
                or self.profile_draft_session is not session
            ):
                return

            def _on_switched() -> None:
                self.viewed_profile_id = None
                self.profile_draft_session = None
                if hasattr(self, "profile_viewing_banner"):
                    self.profile_viewing_banner.hide_banner()
                self.update_header_profile_label()
                self.load_mods_from_db(immediate=True)

            confirm_and_switch_profile(
                self,
                game_name,
                target_id,
                target_name,
                self.manager,
                on_switched=_on_switched,
                on_complete=self.update_header_profile_label,
            )

        run_in_background(
            _prepare,
            _on_prepared,
            lambda err: logger.error("Failed preparing viewed profile activation: %s", err),
        )

    def _on_return_to_active_profile(self) -> None:
        """Return from viewing an inactive profile back to the active deployed profile."""
        game_name = self.current_game or config.get_active_game_id()
        if not game_name:
            return
        if self.profile_draft_session:
            self.profile_draft_session.reset()
            self.profile_draft_session = None
        self.viewed_profile_id = None
        if hasattr(self, "profile_viewing_banner"):
            self.profile_viewing_banner.hide_banner()
        self.update_header_profile_label()
        self.load_mods_from_db(immediate=True)
        deploy_order = self.get_mounted_pane("deploy_order")
        if deploy_order is not None and deploy_order.current_game == self.current_game:
            deploy_order.load_orders()

    def _populate_profile_popover(
        self, menu_btn: Adw.SplitButton | Gtk.MenuButton | None = None
    ) -> None:
        """Populate profile popover asynchronously with left-aligned items."""
        game_name = self.current_game or config.get_active_game_id()
        if not game_name:
            return

        generation = getattr(self, "_profile_popover_generation", 0) + 1
        self._profile_popover_generation = generation
        manager = self.manager

        loading_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        loading_box.set_margin_top(8)
        loading_box.set_margin_bottom(8)
        loading_box.set_margin_start(12)
        loading_box.set_margin_end(12)
        loading_lbl = Gtk.Label(label=translate("ui.common.loading"))
        loading_lbl.add_css_class("dim-label")
        loading_box.append(loading_lbl)
        self._profile_popover.set_child(loading_box)
        if menu_btn is not None and menu_btn.get_popover() is not self._profile_popover:
            menu_btn.set_popover(self._profile_popover)

        def _fetch_profiles() -> tuple[list[Any], Any]:
            return manager.get_profiles(game_name), manager.get_active_profile(game_name)

        def _render_popover(result: tuple[list[Any], Any]) -> None:
            if (
                getattr(self, "_subscriptions_cleaned", False) is True
                or generation != getattr(self, "_profile_popover_generation", 0)
                or (self.current_game or config.get_active_game_id()) != game_name
            ):
                return

            profiles, active_prof = result
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            box.set_margin_top(6)
            box.set_margin_bottom(6)
            box.set_margin_start(6)
            box.set_margin_end(6)

            active_pid = str(active_prof["profile_id"]) if active_prof else "default"
            viewed_pid = getattr(self, "viewed_profile_id", None) or active_pid

            for p in profiles:
                pid = str(p["profile_id"])
                pname = str(p["name"])
                is_viewed = pid == viewed_pid
                is_active = pid == active_pid

                row_btn = Gtk.Button()
                row_btn.add_css_class("flat")
                row_btn.set_halign(Gtk.Align.FILL)

                row_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                row_box.set_halign(Gtk.Align.FILL)
                row_box.set_hexpand(True)

                if is_active:
                    status_icon = icons.create_symbolic_icon(icons.ACTIVE_PROFILE, ["success"])
                elif is_viewed:
                    status_icon = icons.create_symbolic_icon(icons.VIEW_PROFILE)
                else:
                    status_icon = icons.create_symbolic_icon(icons.ACTIVE_PROFILE)
                    status_icon.set_opacity(0.0)
                row_box.append(status_icon)

                lbl = create_wrapping_menu_label(pname)
                lbl.set_hexpand(True)
                row_box.append(lbl)

                a11y_label = (
                    f"{pname} ({translate('ui.profiles.active_pill')})" if is_active else pname
                )

                _set_accessible_label(row_btn, a11y_label)
                row_btn.set_child(row_box)

                def _on_select(_b: Any, target_id=pid, target_name=pname) -> None:
                    self._profile_popover.popdown()
                    self.select_viewed_profile(target_id, target_name)

                row_btn.connect("clicked", _on_select)
                box.append(row_btn)

            sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
            box.append(sep)

            add_btn = Gtk.Button()
            add_btn.add_css_class("flat")
            add_btn.set_halign(Gtk.Align.FILL)
            add_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            add_box.set_halign(Gtk.Align.FILL)
            add_box.set_hexpand(True)
            add_icon = icons.create_symbolic_icon(icons.ADD)
            add_box.append(add_icon)
            add_text = translate("ui.profiles.add_profile")
            add_lbl = Gtk.Label(label=add_text)
            add_lbl.set_halign(Gtk.Align.START)
            add_lbl.set_xalign(0.0)
            add_lbl.set_hexpand(True)
            add_box.append(add_lbl)
            _set_accessible_label(add_btn, add_text)
            add_btn.set_child(add_box)
            add_btn.connect("clicked", self._on_add_profile_from_header)
            box.append(add_btn)

            self._profile_popover.set_child(box)

        run_in_background(
            _fetch_profiles,
            _render_popover,
            lambda err: logger.error("Failed loading profiles for popover: %s", err),
        )

    def _on_add_profile_from_header(self, _btn: Any) -> None:
        """Create a new profile directly from the header profile menu."""
        from dunamodmanager.gui.profiles_dialog import ProfilesDialog, prompt_create_profile

        self._profile_popover.popdown()
        game_name = self.current_game or config.get_active_game_id()
        if not game_name:
            return

        def _on_created(name: str) -> None:
            self.show_toast(translate("ui.profiles.toasts.created_success", name=name))
            self.update_header_profile_label()
            if ProfilesDialog._instance:
                ProfilesDialog._instance.refresh_profiles()

        prompt_create_profile(
            self,
            game_name,
            self.manager,
            on_created=_on_created,
        )

    def _on_manage_profiles_from_header(self, _btn: Any) -> None:
        self._profile_popover.popdown()
        self._on_open_profiles_dialog(None, None)

    def _on_profile_activated_event(self, ev: ProfileActivated) -> None:
        """Handle ProfileActivated event to keep header badge in sync."""
        game_domain = get_game_domain(self.current_game or config.get_active_game_id())
        if get_game_domain(ev.game_id) == game_domain:
            self.update_header_profile_label()

    def begin_busy(self) -> None:
        """Keep sidebar progress visible for operations that share the busy state."""
        self._busy_count += 1
        if self._busy_count == 1:
            self.start_batch_task("window_busy", translate("ui.common.working"))

    def end_busy(self) -> None:
        """Release one operation's reference to the shared progress task."""
        if self._busy_count > 0:
            self._busy_count -= 1
            if self._busy_count == 0:
                self.remove_batch_task("window_busy")

    def update_header_profile_label(self) -> None:
        """Update headerbar profile button tooltip to match active/viewed profile."""
        game_name = self.current_game or config.get_active_game_id()
        if hasattr(self, "profile_btn") and not game_name:
            self._profile_label_generation = getattr(self, "_profile_label_generation", 0) + 1
            tooltip = translate("ui.profiles.manage_profiles")
            self.profile_btn.set_tooltip_text(tooltip)
            _set_accessible_label(self.profile_btn, tooltip)
            return
        if hasattr(self, "profile_btn") and game_name:
            viewed_pid = getattr(self, "viewed_profile_id", None)
            generation = getattr(self, "_profile_label_generation", 0) + 1
            self._profile_label_generation = generation

            manager = self.manager

            def task():
                active = manager.get_active_profile(game_name)
                profiles = manager.get_profiles(game_name) if viewed_pid else []
                return active, profiles

            def loaded(result):
                if getattr(self, "_subscriptions_cleaned", False):
                    return
                if generation != self._profile_label_generation or game_name != (
                    self.current_game or config.get_active_game_id()
                ):
                    return
                active_prof, profiles = result
                self._apply_header_profile_label(active_prof, profiles, viewed_pid)

            run_in_background(task, loaded)

    def _apply_header_profile_label(self, active_prof, profiles, viewed_pid) -> None:
        active_pid = str(active_prof["profile_id"]) if active_prof else "default"
        active_name = (
            str(active_prof["name"])
            if active_prof
            else translate("ui.profiles.default_profile_name")
        )
        viewed_pid = viewed_pid or active_pid
        manage_label = translate("ui.profiles.manage_profiles")
        header_label = translate("ui.profiles.header_tooltip")
        if viewed_pid != active_pid:
            v_prof = next((p for p in profiles if str(p["profile_id"]) == viewed_pid), None)
            v_name = str(v_prof["name"]) if v_prof else viewed_pid
            display_label = translate("ui.profiles.header_not_deployed", name=v_name)
            tooltip = f"{manage_label} — {header_label}: {display_label}"
        else:
            tooltip = f"{manage_label} — {header_label}: {active_name}"

        self.profile_btn.set_tooltip_text(tooltip)
        _set_accessible_label(self.profile_btn, tooltip)

    def _on_sync_all_requirements_clicked(self, _btn: Gtk.Button | None = None) -> None:
        """Fetch/Update requirements for all local mods with mod IDs."""
        self.mod_actions.on_sync_all_requirements(_btn)

    def filter_mod_func(self, list_item: Any) -> bool:
        """Filter function combining text search and advanced filters."""
        return self.filter_panel.filter_mod_func(list_item)

    @property
    def _search_query(self) -> str:
        return self.mod_sync._search_query

    @_search_query.setter
    def _search_query(self, value: str) -> None:
        self.mod_sync._search_query = value

    def on_search_changed(self, entry: Gtk.SearchEntry) -> None:
        self.mod_sync.on_search_changed(entry)

    def _rebuild_mod_indices(self) -> None:
        self.mod_sync._rebuild_mod_indices()

    def _get_mod_item_by_id(self, target_id: str) -> ModItem | None:
        return self.mod_sync._get_mod_item_by_id(target_id)

    def get_selected_mods(self) -> list:
        """Return currently selected ModItem instances from the active selection model."""
        return self._get_selected_mods()

    def _get_selected_mods(self) -> list:
        if not hasattr(self, "selection_model") or self.selection_model is None:
            return []
        mods = []
        bitset = self.selection_model.get_selection()
        if bitset.is_empty():
            return mods
        try:
            it = Gtk.BitsetIter()
            ok, it, idx = it.init_first(bitset)
            while ok:
                item = self.selection_model.get_item(idx)
                if isinstance(item, ModItem):
                    mods.append(item)
                ok, idx = it.next()
        except Exception as e:
            logger.debug("BitsetIter failed, falling back to get_nth: %s", e)
            for i in range(bitset.get_size()):
                idx = bitset.get_nth(i)
                item = self.selection_model.get_item(idx)
                if isinstance(item, ModItem):
                    mods.append(item)
        return mods

    @property
    def _selection_idle_id(self) -> int:
        return self._selection_debounce_timer.source_id

    @_selection_idle_id.setter
    def _selection_idle_id(self, value: int) -> None:
        self._selection_debounce_timer.source_id = value

    def on_selection_changed(self, model, position, n_items) -> None:
        if (
            hasattr(self, "bisection_scoping_banner")
            and self.bisection_scoping_banner.get_visible()
        ):
            self.bisection_scoping_banner.update_selection_count(model.get_selection().get_size())

        self._selection_debounce_timer.cancel()

        if self._pane_collapsed:
            # Details pane is collapsed; bypass building details
            return

        def _do_update_selection():
            bitset = model.get_selection()
            if bitset.get_size() == 1:
                idx = bitset.get_nth(0)
                item = model.get_item(idx)
                if isinstance(item, ModItem):
                    if self.details_pane.current_item is not item:
                        self.details_pane.bind_item(item)
                    return False
            elif bitset.get_size() > 1:
                selected_mods = self._get_selected_mods()
                self.details_pane.bind_item(
                    None, count=bitset.get_size(), selected_mods=selected_mods
                )
                return False
            if self.details_pane.current_item is not None:
                self.details_pane.bind_item(None)
            return False

        # Adaptive debounce: instant for isolated clicks, debounced for rapid bursts
        self._selection_debounce_timer.debounce(_do_update_selection)

    def on_row_activated(self, column_view, position) -> None:
        item = self.selection_model.get_item(position)
        if isinstance(item, ModItem):
            from dunamodmanager.gui.mod_details import ModPropertiesWindow

            ModPropertiesWindow.open(item, transient_for=self, default_tab="description")

    def reload_mod_item(self, mod_uid: str) -> None:
        self.mod_sync.reload_mod_item(mod_uid)

    @property
    def has_active_filters(self) -> bool:
        return self.filter_panel.has_active_filters

    def update_filter_button_state(self) -> None:
        """Indicate applied filters even when the sidebar is collapsed."""
        if not hasattr(self, "filter_toggle_btn"):
            return
        has_filters = self.has_active_filters
        if has_filters:
            self.filter_toggle_btn.add_css_class("accent")
        else:
            self.filter_toggle_btn.remove_css_class("accent")
        if has_filters and self._pane_collapsed:
            self.sidebar_toggle_btn.add_css_class("accent")
        else:
            self.sidebar_toggle_btn.remove_css_class("accent")
        tooltip = translate(
            "ui.navigation.header.filters_active_tooltip"
            if has_filters
            else "ui.navigation.header.switch_to_filters_tooltip"
        )
        self.filter_toggle_btn.set_tooltip_text(tooltip)
        _set_accessible_label(self.filter_toggle_btn, tooltip)

    def load_mods_from_db(
        self, immediate: bool = False, on_loaded: Callable[[], None] | None = None
    ) -> None:
        self.mod_sync.load_mods_from_db(immediate=immediate, on_loaded=on_loaded)

    def refresh_mods(
        self, immediate: bool = True, on_loaded: Callable[[], None] | None = None
    ) -> None:
        """Reload and synchronize the mod list presentation from the database."""
        self.load_mods_from_db(immediate=immediate, on_loaded=on_loaded)

    def _do_load_mods_from_db(self) -> bool:
        return self.mod_sync._do_load_mods_from_db()

    def _start_progressive_chunks(
        self,
        remaining_dicts: list[dict],
        request_id: int,
        game_name: str,
        selected_group_ids: list[str],
        saved_scroll_pos: float,
    ) -> None:
        self.mod_sync._start_progressive_chunks(
            remaining_dicts, request_id, game_name, selected_group_ids, saved_scroll_pos
        )

    def _finish_load_batch(
        self,
        request_id: int,
        game_name: str,
        selected_group_ids: list[str],
        saved_scroll_pos: float,
    ) -> None:
        self.mod_sync._finish_load_batch(
            request_id, game_name, selected_group_ids, saved_scroll_pos
        )

    def on_refresh_clicked(self, _btn: Any = None) -> None:
        """Trigger background parse and fetch."""
        if self._subscriptions_cleaned or self._refresh_request is not None:
            return
        self.begin_busy()
        game_name = config.get_active_game_id()
        request = self._refresh_request = object()

        def _on_success(result: Any) -> None:
            if self._refresh_request is request:
                self._finish_refresh()
                self.on_fetch_success(result, game_name)

        def _on_error(err: Exception) -> None:
            if self._refresh_request is request:
                self._finish_refresh()
                self.on_fetch_error(err, game_name)

        from dunamodmanager.core.api import NexusAPIClient
        from dunamodmanager.core.services.mod_metadata_sync import parse_and_fetch_mods

        manager_client = getattr(getattr(self, "manager", None), "nexus_client", None)
        shared_client = manager_client if isinstance(manager_client, NexusAPIClient) else None
        run_in_background(
            task=lambda: parse_and_fetch_mods(game_name, nexus_client=shared_client),
            on_success=_on_success,
            on_error=_on_error,
        )

    def _finish_refresh(self) -> None:
        if self._refresh_request is None:
            return
        self._refresh_request = None
        self.end_busy()

    def on_fetch_success(self, result: Any, game_name: str | None = None) -> None:
        active_game = config.get_active_game_id()
        if not is_window_game_current(
            self, active_game if game_name is None else game_name, active_game
        ):
            return
        self.show_toast(translate("ui.main_window.toasts.mod_list_updated"))
        self.load_mods_from_db()
        from dunamodmanager.core.api import NexusAPIClient, nexus_client

        manager_client = getattr(getattr(self, "manager", None), "nexus_client", None)
        limits_client = (
            manager_client if isinstance(manager_client, NexusAPIClient) else nexus_client
        )
        run_in_background(limits_client.log_api_limits)

    def on_fetch_error(self, err: Exception, game_name: str | None = None) -> None:
        active_game = config.get_active_game_id()
        if not is_window_game_current(
            self, active_game if game_name is None else game_name, active_game
        ):
            return
        self.show_toast(
            translate(
                "ui.main_window.toasts.mod_list_update_failed",
                default=f"Error updating mods: {err}",
                error=str(err),
            )
        )
        from dunamodmanager.core.api import NexusAPIClient, nexus_client

        manager_client = getattr(getattr(self, "manager", None), "nexus_client", None)
        limits_client = (
            manager_client if isinstance(manager_client, NexusAPIClient) else nexus_client
        )
        run_in_background(limits_client.log_api_limits)

    def _setup_scheduled_updates(self) -> None:
        self.update_checker._setup_scheduled_updates()

    # ── Batch Operation Progress Helpers ─────────────────────────────────────
    def start_batch_progress(
        self,
        title: str,
        total: int = 0,
        on_cancel: Callable[[], None] | None = None,
        cancel_token: threading.Event | None = None,
    ) -> None:
        """Start and reveal batch operation progress in the sidebar."""
        self.library_pane.batch_progress.start_progress(
            title, total, on_cancel=on_cancel, cancel_token=cancel_token
        )

    def update_batch_progress(self, current: int, total: int, item_name: str = "") -> None:
        """Update batch operation progress in the sidebar."""
        self.library_pane.batch_progress.update_progress(current, total, item_name)

    def finish_batch_progress(self, summary: str | None = None) -> None:
        """Complete batch operation progress and schedule auto-hide."""
        if summary is None:
            summary = translate("ui.navigation.sidebar.batch_progress.complete")
        self.library_pane.batch_progress.finish_progress(summary)

    def start_batch_task(
        self,
        task_id: str,
        title: str,
        total: int = 0,
        on_cancel: Callable[[], None] | None = None,
        cancel_token: threading.Event | None = None,
        *,
        game_scoped: bool = False,
    ) -> None:
        """Start a named concurrent batch progress task in the sidebar."""
        if game_scoped and cancel_token is not None:
            self._game_batch_tasks[task_id] = cancel_token
        self.library_pane.start_batch_task(
            task_id, title, total, on_cancel=on_cancel, cancel_token=cancel_token
        )

    def update_batch_task(
        self, task_id: str, current: int, total: int, item_name: str = ""
    ) -> None:
        """Update a named concurrent batch progress task in the sidebar."""
        self.library_pane.update_batch_task(task_id, current, total, item_name)

    def finish_batch_task(
        self, task_id: str, summary: str | None = None, success: bool = True
    ) -> None:
        """Finish a named concurrent batch progress task in the sidebar."""
        self._game_batch_tasks.pop(task_id, None)
        if summary is None:
            summary = translate("ui.navigation.sidebar.batch_progress.complete")
        self.library_pane.finish_batch_task(task_id, summary, success)

    def remove_batch_task(self, task_id: str) -> None:
        """Remove a named concurrent batch progress task from the sidebar."""
        self._game_batch_tasks.pop(task_id, None)
        self.library_pane.remove_batch_task(task_id)

    def _on_dependencies_updated(self) -> None:
        """Handle DependenciesUpdated event with debouncing to refresh cached filter IDs."""
        if self._subscriptions_cleaned:
            return
        if getattr(self, "_deps_updated_timeout_id", 0) != 0:
            try:
                GLib.source_remove(self._deps_updated_timeout_id)
            except Exception as e:
                logger.debug("Failed removing previous deps-updated source: %s", e)
            self._deps_updated_timeout_id = 0

        def _do_refresh() -> bool:
            self._deps_updated_timeout_id = 0
            if not self._subscriptions_cleaned:
                self._refresh_unsatisfied_ids()
            return GLib.SOURCE_REMOVE

        self._deps_updated_timeout_id = GLib.timeout_add(150, _do_refresh)

    def _on_nexus_download_info_updated(self, event: NexusDownloadInfoUpdated) -> None:
        """Refresh a published mod's presentation after deferred metadata arrives."""
        if self._subscriptions_cleaned or not event.metadata:
            return
        active_game = config.get_active_game_id()
        if not active_game or not self.current_game:
            return
        if event.game_id != get_game_domain(active_game) or event.game_id != get_game_domain(
            self.current_game
        ):
            return
        self.reload_mod_item(event.mod_uid)

    def _refresh_unsatisfied_ids(self) -> None:
        """Asynchronously recalculate core, utility, and unsatisfied IDs and update filter."""
        self.filter_panel.refresh_filter_ids()

    _refresh_filter_ids = _refresh_unsatisfied_ids

    def show_toast(self, message: str) -> None:
        self.toast_overlay.add_toast(make_plain_toast(message))


def __getattr__(name: str) -> Any:
    if name == "PreferencesWindow":
        from dunamodmanager.gui.preferences import PreferencesWindow

        globals()[name] = PreferencesWindow
        return PreferencesWindow
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
