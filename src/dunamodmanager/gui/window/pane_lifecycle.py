"""Lazy construction and lifecycle teardown coordinator for MainWindow secondary stack panes."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from dunamodmanager.gui.components.adaptive_actions import AdaptiveActions
from dunamodmanager.gui.components.adaptive_row import AdaptiveActionRow
from dunamodmanager.gui.components.compact_wrap_box import CompactWrapBox
from dunamodmanager.gui.components.search_picker import SearchPickerRow

if TYPE_CHECKING:
    from dunamodmanager.gui.main_window import MainWindow

logger = logging.getLogger(__name__)

DEFAULT_PANE_IDLE_TIMEOUT_SECONDS = 60.0

_REMOVE_CONTAINERS: tuple[type[Gtk.Widget], ...] = (
    Gtk.Box,
    Gtk.Stack,
    Gtk.ListBox,
    Gtk.FlowBox,
    Adw.ViewStack,
    Gtk.Grid,
    *((Adw.WrapBox,) if hasattr(Adw, "WrapBox") else ()),
)


def _remove_direct_children_safely(
    owner: Any, container: Gtk.Widget, children: list[Gtk.Widget]
) -> None:
    """Detach direct children of ``container`` via ``owner.remove`` without infinite-loop risk."""
    cur = container.get_first_child()
    while cur is not None:
        nxt = cur.get_next_sibling()
        owner.remove(cur)
        if cur.get_parent() is not container:
            children.append(cur)
        cur = nxt


def _detach_public_children(widget: Gtk.Widget) -> list[Gtk.Widget]:
    """Detach direct user children via public GTK4/Libadwaita container APIs."""
    children: list[Gtk.Widget] = []
    if isinstance(widget, _REMOVE_CONTAINERS):
        while (child := widget.get_first_child()) is not None:
            widget.remove(child)
            children.append(child)
    elif isinstance(widget, (CompactWrapBox, AdaptiveActions)):
        while (child := widget.get_first_child()) is not None:
            child.unparent()
            children.append(child)
    elif isinstance(widget, Gtk.CenterBox):
        for getter, setter in (
            (widget.get_start_widget, widget.set_start_widget),
            (widget.get_center_widget, widget.set_center_widget),
            (widget.get_end_widget, widget.set_end_widget),
        ):
            child = getter()
            if child is not None:
                setter(None)
                children.append(child)
    elif isinstance(widget, Gtk.Paned):
        for getter, setter in (
            (widget.get_start_child, widget.set_start_child),
            (widget.get_end_child, widget.set_end_child),
        ):
            child = getter()
            if child is not None:
                setter(None)
                children.append(child)
    elif isinstance(widget, Gtk.Overlay):
        child = widget.get_child()
        if child is not None:
            widget.set_child(None)
            children.append(child)
        cur = widget.get_first_child()
        while cur is not None:
            nxt = cur.get_next_sibling()
            widget.remove_overlay(cur)
            children.append(cur)
            cur = nxt
    elif isinstance(widget, Gtk.ScrolledWindow):
        child = widget.get_child()
        inner = child.get_child() if isinstance(child, Gtk.Viewport) else None
        if child is not None:
            widget.set_child(None)
            children.append(child)
        if inner is not None and inner is not child:
            children.append(inner)
    elif type(widget) is Adw.ActionRow:
        header = widget.get_first_child()
        if isinstance(header, Gtk.Box):
            cur = header.get_first_child()
            while cur is not None:
                nxt = cur.get_next_sibling()
                if isinstance(cur, Gtk.Box) and (
                    cur.has_css_class("suffixes") or cur.has_css_class("prefixes")
                ):
                    _remove_direct_children_safely(widget, cur, children)
                cur = nxt
    elif isinstance(widget, Adw.ComboRow):
        # Detach only user-added prefix widgets; suffixes hold internal dropdown chrome.
        header = widget.get_first_child()
        if isinstance(header, Gtk.Box):
            cur = header.get_first_child()
            while cur is not None:
                nxt = cur.get_next_sibling()
                if isinstance(cur, Gtk.Box) and cur.has_css_class("prefixes"):
                    _remove_direct_children_safely(widget, cur, children)
                cur = nxt
    elif isinstance(widget, Adw.ExpanderRow):
        pending_exp: list[Gtk.Widget | None] = [widget.get_first_child()]
        while pending_exp:
            cur = pending_exp.pop()
            while cur is not None:
                if isinstance(cur, Gtk.ListBox) and cur.has_css_class("nested"):
                    _remove_direct_children_safely(widget, cur, children)
                elif isinstance(cur, Adw.ActionRow) and cur.has_css_class("header"):
                    header_box = cur.get_first_child()
                    if isinstance(header_box, Gtk.Box):
                        h_cur = header_box.get_first_child()
                        while h_cur is not None:
                            h_nxt = h_cur.get_next_sibling()
                            if isinstance(h_cur, Gtk.Box) and h_cur.has_css_class("prefixes"):
                                inner = h_cur.get_first_child()
                                if isinstance(inner, Gtk.Box):
                                    _remove_direct_children_safely(widget, inner, children)
                            elif isinstance(h_cur, Gtk.Box) and h_cur.has_css_class("suffixes"):
                                s_cur = h_cur.get_first_child()
                                while s_cur is not None:
                                    s_nxt = s_cur.get_next_sibling()
                                    if isinstance(s_cur, Gtk.Box) and s_cur.has_css_class(
                                        "suffixes"
                                    ):
                                        _remove_direct_children_safely(widget, s_cur, children)
                                    s_cur = s_nxt
                            h_cur = h_nxt
                elif isinstance(cur, (Gtk.Box, Gtk.ListBox, Gtk.Revealer)):
                    pending_exp.append(cur.get_first_child())
                cur = cur.get_next_sibling()
    elif isinstance(widget, Adw.PreferencesPage):
        pending_page: list[Gtk.Widget | None] = [widget.get_first_child()]
        while pending_page:
            cur = pending_page.pop()
            while cur is not None:
                nxt = cur.get_next_sibling()
                if isinstance(cur, Adw.PreferencesGroup):
                    widget.remove(cur)
                    if cur.get_parent() is None:
                        children.append(cur)
                elif isinstance(cur, (Gtk.ScrolledWindow, Gtk.Viewport, Adw.Clamp, Gtk.Box)):
                    pending_page.append(cur.get_first_child())
                cur = nxt
    elif isinstance(widget, Adw.PreferencesGroup):
        suffix = widget.get_header_suffix()
        if suffix is not None:
            widget.set_header_suffix(None)
            children.append(suffix)
        # Inspect only Libadwaita's internal outer box -> content box so nested
        # user-owned Gtk.ListBox instances inside non-row children are never passed
        # to Adw.PreferencesGroup.remove().
        outer = widget.get_first_child()
        if isinstance(outer, Gtk.Box):
            section = outer.get_first_child()
            while section is not None:
                next_section = section.get_next_sibling()
                if isinstance(section, Gtk.Box) and not section.has_css_class("header"):
                    item = section.get_first_child()
                    while item is not None:
                        next_item = item.get_next_sibling()
                        if isinstance(item, Gtk.ListBox) and item.has_css_class("boxed-list"):
                            _remove_direct_children_safely(widget, item, children)
                        else:
                            widget.remove(item)
                            if item.get_parent() is not section:
                                children.append(item)
                        item = next_item
                section = next_section
    elif isinstance(
        widget,
        (
            Gtk.Viewport,
            Gtk.Frame,
            Gtk.AspectFrame,
            Gtk.Expander,
            Gtk.Revealer,
            Gtk.FlowBoxChild,
            Gtk.Button,
            AdaptiveActionRow,
            SearchPickerRow,
            Adw.Bin,
            Adw.Clamp,
            Adw.BreakpointBin,
            Adw.NavigationPage,
            Adw.ToastOverlay,
            Adw.StatusPage,
        ),
    ) or (isinstance(widget, Gtk.ListBoxRow) and not isinstance(widget, Adw.PreferencesRow)):
        child = widget.get_child()
        if child is not None:
            widget.set_child(None)
            children.append(child)
    elif isinstance(widget, Adw.ToolbarView):
        content = widget.get_content()
        if content is not None:
            widget.set_content(None)
            children.append(content)
        cur = widget.get_first_child()
        while cur is not None:
            nxt = cur.get_next_sibling()
            if isinstance(cur, Gtk.Revealer) and (
                cur.has_css_class("top-bar") or cur.has_css_class("bottom-bar")
            ):
                handle = cur.get_child()
                bar_box = handle.get_child() if isinstance(handle, Gtk.WindowHandle) else handle
                if isinstance(bar_box, Gtk.Box):
                    _remove_direct_children_safely(widget, bar_box, children)
            cur = nxt
    elif isinstance(widget, Gtk.ListView):
        factory = widget.get_factory()
        widget.set_factory(None)
        if factory is not None:
            factory.run_dispose()
        model = widget.get_model()
        widget.set_model(None)
        if model is not None:
            get_inner_model = getattr(model, "get_model", None)
            inner_model = get_inner_model() if callable(get_inner_model) else model
            if isinstance(inner_model, Gtk.FilterListModel):
                flt = inner_model.get_filter()
                inner_model.set_filter(None)
                if flt is not None:
                    flt.run_dispose()
                inner_model.set_model(None)
    elif isinstance(widget, Gtk.MenuButton):
        popover = widget.get_popover()
        widget.set_popover(None)
        if popover is not None and popover.get_parent() is None:
            children.append(popover)
    elif isinstance(widget, Adw.HeaderBar):
        title = widget.get_title_widget()
        if title is not None:
            widget.set_title_widget(None)
            children.append(title)
        handle = widget.get_first_child()
        center = handle.get_first_child() if isinstance(handle, Gtk.WindowHandle) else None
        if isinstance(center, Gtk.CenterBox):
            for gizmo in (center.get_start_widget(), center.get_end_widget()):
                if gizmo is None:
                    continue
                box = gizmo if isinstance(gizmo, Gtk.Box) else gizmo.get_first_child()
                if not isinstance(box, Gtk.Box):
                    continue
                cur = box.get_first_child()
                while cur is not None:
                    nxt = cur.get_next_sibling()
                    if not isinstance(cur, Gtk.WindowControls):
                        widget.remove(cur)
                        children.append(cur)
                    cur = nxt
    return children


def dispose_detached_subtree(root: Gtk.Widget) -> None:
    """Break GTK4 C-to-Python GClosure cycles on an already-unparented widget subtree."""
    seen: set[int] = set()
    queue: list[Gtk.Widget] = [root]
    detached: list[Gtk.Widget] = []
    while queue:
        widget = queue.pop(0)
        wid = id(widget)
        if wid in seen:
            continue
        seen.add(wid)
        if isinstance(widget, SearchPickerRow):
            widget.cleanup()
        queue.extend(_detach_public_children(widget))
        detached.append(widget)
    for widget in detached:
        # Libadwaita's AdwComboRow dispose() is not idempotent (a second dispose
        # during final g_object_unref calls gtk_list_view_set_model on an already
        # disposed internal list); detaching it from its parent suffices for GC.
        if isinstance(widget, Adw.ComboRow):
            continue
        if widget.get_parent() is None:
            widget.run_dispose()


def get_mounted_pane(window: Any, stack_name: str) -> Any | None:
    """Return a mounted secondary pane without triggering lazy instantiation."""
    if window is None:
        return None
    if hasattr(type(window), "get_mounted_pane"):
        return window.get_mounted_pane(stack_name)
    return None


@dataclass(frozen=True)
class PaneSpec:
    """Lifecycle descriptor for a lazily instantiated secondary stack pane."""

    stack_name: str
    attr_name: str
    factory: Callable[[MainWindow], Any]
    cleanup: Callable[[Any], None]
    can_teardown: Callable[[MainWindow, Any], bool]
    game_scoped: bool = True
    wrap_page: Callable[[Gtk.Widget], Gtk.Widget] | None = None


def _can_teardown_always(_window: MainWindow, _pane: Any) -> bool:
    return True


def _can_teardown_onboarding(window: MainWindow, pane: Any) -> bool:
    stack = getattr(pane, "stack", None)
    if stack is not None and stack.get_visible_child_name() == "scanning":
        return False
    switcher = get_mounted_pane(window, "game_switcher")
    if switcher is not None and getattr(switcher, "_config_return_view", None) == "onboarding":
        return False
    return True


def _can_teardown_activity(_window: MainWindow, pane: Any) -> bool:
    return not bool(getattr(pane, "_dismiss_all_in_flight", False)) and not bool(
        getattr(pane, "_pending_dismiss_suppressions", None)
    )


def _can_teardown_game_switcher(_window: MainWindow, pane: Any) -> bool:
    config_view = getattr(pane, "_game_config_view", None)
    if config_view is not None:
        if (
            getattr(config_view, "removing_profile", False)
            or getattr(config_view, "_delete_dialog_open", False)
            or getattr(config_view, "_saving", False)
            or getattr(config_view, "_reevaluating", False)
            or getattr(config_view, "has_active_operations", False)
        ):
            return False
        is_dirty = getattr(config_view, "is_dirty", None)
        if callable(is_dirty) and is_dirty():
            return False
    return getattr(pane, "_add_game_view", None) is None


def _can_teardown_troubleshoot(window: MainWindow, pane: Any) -> bool:
    if getattr(window, "_bisection_scoping_game_id", None):
        return False
    if (
        getattr(pane, "_is_busy", False)
        or getattr(pane, "_is_initializing", False)
        or bool(getattr(pane, "_running_checks", None))
    ):
        return False
    session = getattr(pane, "session_manager", None)
    if session is not None:
        state = getattr(session, "state", None)
        if isinstance(state, dict) and state.get("restore_pending"):
            return False
        is_active = getattr(session, "is_active", False)
        if is_active:
            return False
    engine = getattr(pane, "bisector_engine", None)
    if engine is not None:
        from dunamodmanager.core.troubleshooting.bisector import BisectorStage

        stage = getattr(engine, "stage", None)
        current_step = getattr(pane, "_current_step_info", None)
        if stage not in (BisectorStage.COMPLETE, BisectorStage.ABORTED) and not getattr(
            current_step, "is_terminal", False
        ):
            return False
    return True


def _can_teardown_deploy_order(_window: MainWindow, pane: Any) -> bool:
    return (
        not bool(getattr(pane, "_is_dirty", False))
        and not bool(getattr(pane, "_entry_drafts", None))
        and not bool(getattr(pane, "_applying_in_progress", False))
    )


def _can_teardown_deployment_health(_window: MainWindow, pane: Any) -> bool:
    return not bool(getattr(pane, "_is_scanning", False)) and not bool(
        getattr(pane, "_active_mutations", 0)
    )


def _can_teardown_dependency_analyzer(_window: MainWindow, pane: Any) -> bool:
    return not bool(getattr(pane, "_active_mutations", 0))


def _can_teardown_modding_tools(_window: MainWindow, pane: Any) -> bool:
    if (
        bool(getattr(pane, "_launches", None))
        or bool(getattr(pane, "_launch_busy", None))
        or bool(getattr(pane, "_pending_saves", None))
        or bool(getattr(pane, "_pending_mutations", None))
    ):
        return False
    main_stack = getattr(pane, "main_stack", None)
    if main_stack is not None and main_stack.get_visible_child_name() == "form":
        return False
    return True


def _cleanup_via_cleanup(pane: Any) -> None:
    if hasattr(pane, "cleanup"):
        pane.cleanup()


def _cleanup_via_on_destroy(pane: Any) -> None:
    if hasattr(pane, "_on_destroy"):
        pane._on_destroy(pane)


def _cleanup_onboarding(pane: Any) -> None:
    if hasattr(pane, "_on_destroy"):
        pane._on_destroy()


def _cleanup_downloads(pane: Any) -> None:
    if hasattr(pane, "stop_polling"):
        pane.stop_polling()
    if hasattr(pane, "_on_destroy"):
        pane._on_destroy()


def _cleanup_game_logs(pane: Any) -> None:
    popover = getattr(pane, "_folder_popover", None)
    if popover is not None:
        try:
            popover.popdown()
        except Exception as exc:
            logger.debug("Error popping down game log folder popover: %s", exc)
    if hasattr(pane, "cleanup"):
        pane.cleanup()


def _cleanup_troubleshoot(pane: Any) -> None:
    if hasattr(pane, "cleanup"):
        pane.cleanup()
    elif getattr(pane, "_unsub_game_selected", None) is not None:
        pane._unsub_game_selected()
        pane._unsub_game_selected = None


def _build_onboarding(window: MainWindow) -> Any:
    from dunamodmanager.gui.views.onboarding_view import FirstRunOnboardingView

    return FirstRunOnboardingView(window)


def _build_downloads(window: MainWindow) -> Any:
    from dunamodmanager.gui.downloads import DownloadsPane

    pane = DownloadsPane(manager=window.manager)
    pane.window = window
    return pane


def _build_logs(_window: MainWindow) -> Any:
    from dunamodmanager.gui.logs_pane import LogsPane

    return LogsPane()


def _build_activity(window: MainWindow) -> Any:
    from dunamodmanager.gui.activity_feed import ActivityFeedPane

    return ActivityFeedPane(window)


def _build_game_switcher(window: MainWindow) -> Any:
    from dunamodmanager.gui.game_switcher import GameSwitcherPane

    return GameSwitcherPane(window)


def _build_game_logs(window: MainWindow) -> Any:
    from dunamodmanager.gui.views.game_log_parser_pane import GameLogParserPane

    return GameLogParserPane(window, window.manager)


def _build_troubleshoot(window: MainWindow) -> Any:
    from dunamodmanager.gui.views.troubleshooting_pane import TroubleshootingPane

    return TroubleshootingPane(window, window.manager)


def _build_deploy_order(window: MainWindow) -> Any:
    from dunamodmanager.gui.views.deploy_order_view import DeployOrderPane

    return DeployOrderPane(window, window.manager)


def _build_deployment_health(window: MainWindow) -> Any:
    from dunamodmanager.gui.views.deployment_health_view import DeploymentHealthPane

    return DeploymentHealthPane(window, window.manager)


def _build_modding_tools(window: MainWindow) -> Any:
    from dunamodmanager.gui.views.modding_tools_pane import ModdingToolsPane

    return ModdingToolsPane(window, window.manager)


def _build_dependency_analyzer(window: MainWindow) -> Any:
    from dunamodmanager.gui.views.dependency_analyzer_pane import DependencyAnalyzerPane

    return DependencyAnalyzerPane(window, window.manager)


def _build_analytics(window: MainWindow) -> Any:
    from dunamodmanager.gui.views.analytics.analytics_view import ModAnalyticsPane

    return ModAnalyticsPane(window, window.manager)


class PaneLifecycleManager:
    """Owns lazy construction, safe teardown, and idle eviction of secondary stack panes."""

    def __init__(
        self,
        window: MainWindow,
        *,
        create_page_with_header: Callable[[Gtk.Widget], Gtk.Widget],
        idle_timeout_seconds: float = DEFAULT_PANE_IDLE_TIMEOUT_SECONDS,
        on_reclaimed: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._window = window
        self._idle_timeout_seconds = idle_timeout_seconds
        self._on_reclaimed = on_reclaimed
        self._clock = clock
        self._swapping_stack_page = False
        self._idle_since: dict[str, float] = {}
        self._idle_timer_id: int = 0
        self._specs: dict[str, PaneSpec] = {
            spec.stack_name: spec
            for spec in (
                PaneSpec(
                    stack_name="onboarding",
                    attr_name="_onboarding_view",
                    factory=_build_onboarding,
                    cleanup=_cleanup_onboarding,
                    can_teardown=_can_teardown_onboarding,
                    game_scoped=True,
                    wrap_page=create_page_with_header,
                ),
                PaneSpec(
                    stack_name="downloads",
                    attr_name="_downloads_pane",
                    factory=_build_downloads,
                    cleanup=_cleanup_downloads,
                    can_teardown=_can_teardown_always,
                    game_scoped=False,
                ),
                PaneSpec(
                    stack_name="logs",
                    attr_name="_logs_pane",
                    factory=_build_logs,
                    cleanup=_cleanup_via_cleanup,
                    can_teardown=_can_teardown_always,
                    game_scoped=False,
                ),
                PaneSpec(
                    stack_name="activity",
                    attr_name="_activity_pane",
                    factory=_build_activity,
                    cleanup=_cleanup_via_on_destroy,
                    can_teardown=_can_teardown_activity,
                    game_scoped=True,
                ),
                PaneSpec(
                    stack_name="game_switcher",
                    attr_name="_game_switcher_pane",
                    factory=_build_game_switcher,
                    cleanup=_cleanup_via_on_destroy,
                    can_teardown=_can_teardown_game_switcher,
                    game_scoped=False,
                ),
                PaneSpec(
                    stack_name="game_logs",
                    attr_name="_game_log_parser_pane",
                    factory=_build_game_logs,
                    cleanup=_cleanup_game_logs,
                    can_teardown=_can_teardown_always,
                    game_scoped=True,
                ),
                PaneSpec(
                    stack_name="troubleshoot",
                    attr_name="_troubleshoot_pane",
                    factory=_build_troubleshoot,
                    cleanup=_cleanup_troubleshoot,
                    can_teardown=_can_teardown_troubleshoot,
                    game_scoped=True,
                ),
                PaneSpec(
                    stack_name="deploy_order",
                    attr_name="_deploy_order_pane",
                    factory=_build_deploy_order,
                    cleanup=_cleanup_via_on_destroy,
                    can_teardown=_can_teardown_deploy_order,
                    game_scoped=True,
                ),
                PaneSpec(
                    stack_name="deployment_health",
                    attr_name="_deployment_health_pane",
                    factory=_build_deployment_health,
                    cleanup=_cleanup_via_on_destroy,
                    can_teardown=_can_teardown_deployment_health,
                    game_scoped=True,
                ),
                PaneSpec(
                    stack_name="modding_tools",
                    attr_name="_modding_tools_pane",
                    factory=_build_modding_tools,
                    cleanup=_cleanup_via_on_destroy,
                    can_teardown=_can_teardown_modding_tools,
                    game_scoped=True,
                ),
                PaneSpec(
                    stack_name="dependency_analyzer",
                    attr_name="_dependency_analyzer_pane",
                    factory=_build_dependency_analyzer,
                    cleanup=_cleanup_via_on_destroy,
                    can_teardown=_can_teardown_dependency_analyzer,
                    game_scoped=True,
                ),
                PaneSpec(
                    stack_name="analytics",
                    attr_name="_analytics_pane",
                    factory=_build_analytics,
                    cleanup=_cleanup_via_on_destroy,
                    can_teardown=_can_teardown_always,
                    game_scoped=True,
                ),
            )
        }

    @property
    def is_swapping(self) -> bool:
        """Whether a stack placeholder/pane swap is currently in progress."""
        return self._swapping_stack_page

    @property
    def managed_names(self) -> tuple[str, ...]:
        """Tuple of all stack page names managed by this lifecycle coordinator."""
        return tuple(self._specs.keys())

    def register_placeholders(self) -> None:
        """Attach lightweight placeholders for all managed panes without instantiating them."""
        stack = self._window.stack
        for spec in self._specs.values():
            setattr(self._window, spec.attr_name, None)
            if stack.get_child_by_name(spec.stack_name) is None:
                stack.add_named(Gtk.Box(), spec.stack_name)

    def get_mounted(self, stack_name: str) -> Any | None:
        """Return the currently mounted pane for ``stack_name``, or None if unmounted."""
        spec = self._specs.get(stack_name)
        if spec is None:
            return None
        return getattr(self._window, spec.attr_name, None)

    def ensure(self, stack_name: str) -> Any:
        """Return the pane for ``stack_name``, lazily instantiating and mounting it if needed."""
        spec = self._specs[stack_name]
        stack = getattr(self._window, "stack", None)
        existing = getattr(self._window, spec.attr_name, None)
        if existing is not None:
            if stack is not None and stack.get_visible_child_name() != stack_name:
                self._idle_since.setdefault(stack_name, self._clock())
                self._ensure_idle_timer()
            else:
                self._idle_since.pop(stack_name, None)
            return existing

        pane = spec.factory(self._window)
        setattr(self._window, spec.attr_name, pane)
        self._idle_since.pop(stack_name, None)

        if stack is not None and isinstance(pane, Gtk.Widget):
            page = spec.wrap_page(pane) if spec.wrap_page is not None else pane
            self._swapping_stack_page = True
            try:
                placeholder = stack.get_child_by_name(stack_name)
                was_visible = stack.get_visible_child_name() == stack_name
                if placeholder is not None and placeholder is not page:
                    stack.remove(placeholder)
                if page.get_parent() is None:
                    stack.add_named(page, stack_name)
                if was_visible:
                    stack.set_visible_child(page)
            finally:
                self._swapping_stack_page = False
            if stack.get_visible_child_name() != stack_name:
                self._idle_since[stack_name] = self._clock()
                self._ensure_idle_timer()
        return pane

    def on_visible_page_changed(self, previous_name: str | None, current_name: str | None) -> None:
        """Materialize newly visible managed panes and track deactivation of previous ones."""
        if current_name in self._specs:
            self.ensure(current_name)
        if (
            previous_name
            and previous_name != current_name
            and previous_name in self._specs
            and self.get_mounted(previous_name) is not None
        ):
            self._idle_since[previous_name] = self._clock()
            self._ensure_idle_timer()
        if not self._idle_since:
            self.cancel_idle_timer()

    def teardown_pane(self, stack_name: str, *, force: bool = False) -> bool:
        """Clean up and unmount a hidden secondary pane back to a lightweight placeholder."""
        spec = self._specs.get(stack_name)
        if spec is None:
            return False
        pane = getattr(self._window, spec.attr_name, None)
        if pane is None:
            self._idle_since.pop(stack_name, None)
            return False

        stack = getattr(self._window, "stack", None)
        if not force:
            if stack is not None and stack.get_visible_child_name() == stack_name:
                self._idle_since.pop(stack_name, None)
                return False
            if not spec.can_teardown(self._window, pane):
                return False

        page = stack.get_child_by_name(stack_name) if stack is not None else None
        self._clear_focus_if_inside(page if page is not None else pane)

        try:
            spec.cleanup(pane)
        except Exception:
            logger.exception("Failed cleaning up secondary pane %s", stack_name)

        setattr(self._window, spec.attr_name, None)
        self._idle_since.pop(stack_name, None)

        if stack is not None and not getattr(self._window, "_subscriptions_cleaned", False):
            self._swapping_stack_page = True
            try:
                if page is not None:
                    stack.remove(page)
                if stack.get_child_by_name(stack_name) is None:
                    stack.add_named(Gtk.Box(), stack_name)
            finally:
                self._swapping_stack_page = False

        dispose_target = page if isinstance(page, Gtk.Widget) else pane
        if isinstance(dispose_target, Gtk.Widget) and dispose_target.get_parent() is None:
            dispose_detached_subtree(dispose_target)

        if not self._idle_since:
            self.cancel_idle_timer()
        return True

    def teardown_inactive_game_panes(self) -> list[str]:
        """Immediately tear down all hidden, teardown-safe game-scoped panes."""
        torn_down: list[str] = []
        for spec in self._specs.values():
            if not spec.game_scoped:
                continue
            if self.teardown_pane(spec.stack_name):
                torn_down.append(spec.stack_name)
        return torn_down

    def evict_idle_panes(self) -> list[str]:
        """Tear down any hidden mounted panes idle beyond the configured grace period."""
        if getattr(self._window, "_subscriptions_cleaned", False):
            self.cancel_idle_timer()
            return []
        now = self._clock()
        torn_down: list[str] = []
        for stack_name, since in list(self._idle_since.items()):
            if self.get_mounted(stack_name) is None:
                self._idle_since.pop(stack_name, None)
                continue
            if now - since < self._idle_timeout_seconds:
                continue
            if self.teardown_pane(stack_name):
                torn_down.append(stack_name)
            else:
                # Re-check after another grace window if currently blocked by active work.
                self._idle_since[stack_name] = now
        if not self._idle_since:
            self.cancel_idle_timer()
        if torn_down and self._on_reclaimed is not None:
            self._on_reclaimed()
        return torn_down

    def _ensure_idle_timer(self) -> None:
        if self._idle_timer_id or self._idle_timeout_seconds <= 0:
            return
        if getattr(self._window, "_subscriptions_cleaned", False):
            return
        interval = max(1, int(min(15.0, self._idle_timeout_seconds)))

        def _tick() -> bool:
            if getattr(self._window, "_subscriptions_cleaned", False) or not self._idle_since:
                self._idle_timer_id = 0
                return GLib.SOURCE_REMOVE
            self.evict_idle_panes()
            if not self._idle_since:
                self._idle_timer_id = 0
                return GLib.SOURCE_REMOVE
            return GLib.SOURCE_CONTINUE

        self._idle_timer_id = GLib.timeout_add_seconds(interval, _tick, priority=GLib.PRIORITY_LOW)

    def cancel_idle_timer(self) -> None:
        """Cancel any active idle eviction timer."""
        if self._idle_timer_id:
            GLib.source_remove(self._idle_timer_id)
            self._idle_timer_id = 0

    def cleanup_all(self) -> None:
        """Run cleanup hooks on all currently mounted secondary panes without creating new ones."""
        self.cancel_idle_timer()
        self._idle_since.clear()
        for spec in self._specs.values():
            pane = getattr(self._window, spec.attr_name, None)
            if pane is None:
                continue
            try:
                spec.cleanup(pane)
            except Exception:
                logger.exception("Failed cleaning up mounted pane %s on shutdown", spec.stack_name)

    def _clear_focus_if_inside(self, widget: Any) -> None:
        if not isinstance(widget, Gtk.Widget):
            return
        focus = self._window.get_focus()
        if focus is not None and (focus is widget or focus.is_ancestor(widget)):
            self._window.set_focus(None)
