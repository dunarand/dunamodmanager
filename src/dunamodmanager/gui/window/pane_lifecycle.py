"""Lazy construction and lifecycle teardown coordinator for MainWindow secondary stack panes."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk

if TYPE_CHECKING:
    from dunamodmanager.gui.main_window import MainWindow

logger = logging.getLogger(__name__)

DEFAULT_PANE_IDLE_TIMEOUT_SECONDS = 60.0


def get_mounted_pane(window: Any, stack_name: str, attr_name: str | None = None) -> Any | None:
    """Return a mounted secondary pane without triggering lazy instantiation.

    Falls back to ``attr_name`` only for lightweight test stubs that do not
    implement ``MainWindow.get_mounted_pane``.
    """
    if window is None:
        return None
    if hasattr(type(window), "get_mounted_pane"):
        return window.get_mounted_pane(stack_name)
    if attr_name:
        return getattr(window, attr_name, None)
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


def _can_teardown_onboarding(_window: MainWindow, pane: Any) -> bool:
    return not bool(getattr(pane, "_is_scanning", False))


def _can_teardown_downloads(_window: MainWindow, pane: Any) -> bool:
    return getattr(pane, "_clear_dialog", None) is None


def _can_teardown_activity(_window: MainWindow, pane: Any) -> bool:
    return not bool(getattr(pane, "_dismiss_all_in_flight", False)) and not bool(
        getattr(pane, "_pending_dismiss_suppressions", None)
    )


def _can_teardown_game_switcher(_window: MainWindow, pane: Any) -> bool:
    config_view = getattr(pane, "_game_config_view", None)
    if config_view is not None:
        if getattr(config_view, "removing_profile", False):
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
    return not bool(getattr(pane, "_is_scanning", False))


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
                    can_teardown=_can_teardown_downloads,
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
                    can_teardown=_can_teardown_always,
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

    def set_mounted(self, stack_name: str, pane: Any | None) -> None:
        """Explicitly set the backing attribute for ``stack_name`` (used by setters/tests)."""
        spec = self._specs.get(stack_name)
        if spec is None:
            raise KeyError(f"Unknown managed stack pane: {stack_name}")
        setattr(self._window, spec.attr_name, pane)
        if pane is None:
            self._idle_since.pop(stack_name, None)

    def ensure(self, stack_name: str) -> Any:
        """Return the pane for ``stack_name``, lazily instantiating and mounting it if needed."""
        spec = self._specs[stack_name]
        existing = getattr(self._window, spec.attr_name, None)
        if existing is not None:
            self._idle_since.pop(stack_name, None)
            return existing

        pane = spec.factory(self._window)
        setattr(self._window, spec.attr_name, pane)
        self._idle_since.pop(stack_name, None)

        stack = getattr(self._window, "stack", None)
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
