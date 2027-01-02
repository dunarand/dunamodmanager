"""Troubleshooting assistant full-page stack view for GTK 4 and Libadwaita."""

from __future__ import annotations

import logging
import time
from copy import copy
from functools import partial
from typing import Any, Callable, TypeAlias

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from dunamodmanager.core.config import config
from dunamodmanager.core.events import GameSelected, event_bus
from dunamodmanager.core.i18n import get_locale, translate
from dunamodmanager.core.models.enums import is_mod_dict_enabled
from dunamodmanager.core.plugins.paths import find_proton_prefix
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.troubleshooting.bisector import (
    BisectorEngine,
    BisectorStage,
    BisectorStepInfo,
)
from dunamodmanager.core.troubleshooting.constants import (
    TAG_ALWAYS_INCLUDE,
    TAG_NEVER_INCLUDE,
    TAG_SAVE_PREREQ,
)
from dunamodmanager.core.troubleshooting.context import (
    TroubleshootingContext,
)
from dunamodmanager.core.troubleshooting.engine import (
    TroubleshootingEngine,
)
from dunamodmanager.core.troubleshooting.models import (
    ResolutionAction,
    ResolutionActionType,
    StepResult,
    TroubleshootConfig,
    TroubleshootNodeType,
)
from dunamodmanager.core.troubleshooting.persistence import (
    TroubleshootingCheckpointError,
    clear_troubleshooting_session,
    has_saved_troubleshooting_session,
    load_troubleshooting_session,
    save_troubleshooting_session,
)
from dunamodmanager.core.troubleshooting.reporter import DiagnosticReporter
from dunamodmanager.core.troubleshooting.session import (
    RestoreResult,
    TroubleshootingSessionManager,
)
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.components.troubleshooting.bisector_step_view import (
    BisectorStepView,
)
from dunamodmanager.gui.components.troubleshooting.diagnostic_checkpoint_view import (
    DiagnosticCheckpointView,
)
from dunamodmanager.gui.components.troubleshooting.diagnostic_progress_view import (
    DiagnosticProgressView,
)
from dunamodmanager.gui.components.troubleshooting.pre_bisection_view import (
    PreBisectionView,
)
from dunamodmanager.gui.components.troubleshooting.preflight_step_view import (
    PreflightStepView,
)
from dunamodmanager.gui.components.troubleshooting.question_step_view import (
    QuestionStepView,
)
from dunamodmanager.gui.components.troubleshooting.resolution_step_view import (
    ResolutionStepView,
)
from dunamodmanager.gui.components.troubleshooting.scope_config_step_view import (
    ScopeConfigStepView,
)
from dunamodmanager.gui.components.troubleshooting.stage_0_triage_view import (
    Stage0TriageView,
)
from dunamodmanager.gui.components.troubleshooting.step_progress_bar import (
    StepProgressBar,
)
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.desktop import open_url
from dunamodmanager.gui.utils.markup import make_plain_toast, safe_markup_escape

logger = logging.getLogger(__name__)

_InitializationResult: TypeAlias = tuple[
    TroubleshootConfig,
    TroubleshootingContext,
    TroubleshootingSessionManager,
    BisectorEngine | None,
    BisectorStepInfo | None,
    bool,
]


def _run_checkpointed_bisection(
    session: TroubleshootingSessionManager,
    engine: BisectorEngine,
    manager: Any,
    game_id: str,
    operation: Callable[[], BisectorStepInfo],
    *,
    starting: bool = False,
) -> BisectorStepInfo:
    return session.run_checkpointed_bisection(
        engine,
        manager,
        game_id,
        operation,
        starting=starting,
    )


def _restore_checkpoint(
    session: TroubleshootingSessionManager,
    engine: BisectorEngine | None,
    manager: Any,
    game_id: str | None,
) -> RestoreResult:
    return session.restore_checkpoint(engine, manager, game_id)


def _format_restore_error_toast(result: RestoreResult) -> str:
    if result.cleanup_pending:
        return translate("ui.troubleshooting.toasts.restore_cleanup_pending")
    if result.conflict_reason == "profile_mismatch":
        return translate("ui.troubleshooting.toasts.restore_conflict_profile")
    if result.conflict_reason == "loadout_drift":
        return translate("ui.troubleshooting.toasts.restore_conflict_drift")
    if result.conflict_reason == "checkpoint_inconsistent":
        return translate("ui.troubleshooting.toasts.restore_conflict_inconsistent")
    return translate("ui.troubleshooting.toasts.restored_errors", count=result.error_count)


class TroubleshootingPane(Gtk.Box):
    """
    Dedicated full-page Troubleshooting Assistant in MainWindow.stack.
    Coordinates state transitions, preflights, bisection, and 1-click snapshot restore.
    """

    def __init__(
        self,
        parent_window: Any,
        manager: Any,
        **kwargs: Any,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0, **kwargs)
        self.parent_window = parent_window
        self.manager = manager
        self.engine = TroubleshootingEngine()
        self.session_manager = TroubleshootingSessionManager()
        self.context: TroubleshootingContext | None = None
        self.config: TroubleshootConfig | None = None
        self.bisector_engine: BisectorEngine | None = None
        self._current_step_info: BisectorStepInfo | None = None
        self.active_game_id: str | None = None
        self._initial_conflict_check: bool = True
        self._is_initializing: bool = False
        self._is_busy: bool = False
        self._busy_translation: Callable[[], str] | None = None
        self._busy_generation: int | None = None
        self._operation_generation: int = 0
        self._running_checks: dict[PreflightStepView, int] = {}
        self._refresh_checks: PreflightStepView | None = None
        self._destroyed = False
        self._owned_sources: set[int] = set()
        self._diagnostic_transition_source = 0
        self._pending_game_switch: str | None = None

        self._build_header_bar()

        # Breadcrumb Progress Bar
        self.progress_bar = StepProgressBar()
        self.append(self.progress_bar)

        # In-Place Busy Notification Revealer (non-blocking localized spinner)
        self.busy_revealer = Gtk.Revealer()
        self.busy_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)
        busy_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        busy_box.add_css_class("card")
        busy_box.set_halign(Gtk.Align.CENTER)
        busy_box.set_margin_top(6)
        busy_box.set_margin_bottom(6)
        busy_box.set_margin_start(16)
        busy_box.set_margin_end(16)

        self.busy_spinner = Gtk.Spinner()
        self.busy_spinner.set_size_request(20, 20)
        self.busy_label = Gtk.Label(label="")
        self.busy_label.add_css_class("caption")
        self.busy_label.add_css_class("dim-label")

        busy_box.append(self.busy_spinner)
        busy_box.append(self.busy_label)
        self.busy_revealer.set_child(busy_box)
        self.append(self.busy_revealer)

        # Main View Stack
        self.stack = Gtk.Stack()
        self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.stack.set_vexpand(True)
        self.stack.set_hexpand(True)

        # Empty view
        self.empty_page = Adw.StatusPage()
        self.empty_page.set_icon_name(icons.TROUBLESHOOTER)
        self.empty_page.set_title(translate("ui.troubleshooting.empty_state.title"))
        self.empty_page.set_description(
            safe_markup_escape(translate("ui.troubleshooting.empty_state.desc"))
        )
        self.stack.add_named(self.empty_page, "empty")

        # Loading view (for initial bootstrap only)
        self.loading_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        self.loading_box.set_halign(Gtk.Align.CENTER)
        self.loading_box.set_valign(Gtk.Align.CENTER)
        self.spinner = Gtk.Spinner()
        self.spinner.set_size_request(48, 48)
        self.loading_lbl = Gtk.Label(label=translate("ui.troubleshooting.empty_state.initializing"))
        self.loading_lbl.add_css_class("heading")
        self.loading_box.append(self.spinner)
        self.loading_box.append(self.loading_lbl)
        self.stack.add_named(self.loading_box, "loading")

        # Dynamic step container (scrolled + clamped)
        self.scrolled = Gtk.ScrolledWindow()
        self.scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.scrolled.set_vexpand(True)
        self.scrolled.set_hexpand(True)

        self.step_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.step_container.set_valign(Gtk.Align.START)
        self.step_container.set_halign(Gtk.Align.FILL)

        self.clamp = Adw.Clamp()
        self.clamp.set_maximum_size(720)
        self.clamp.set_tightening_threshold(600)
        self.clamp.set_margin_top(16)
        self.clamp.set_margin_bottom(24)
        self.clamp.set_margin_start(16)
        self.clamp.set_margin_end(16)
        self.clamp.set_child(self.step_container)

        self.scrolled.set_child(self.clamp)
        self.stack.add_named(self.scrolled, "step")

        self.stack.set_visible_child_name("empty")

        self.append(self.stack)

        def _on_game(ev: GameSelected) -> None:
            self._schedule_source(GLib.idle_add, self._on_game_selected, ev.game_id)

        self._unsub_game_selected: Callable[[], None] | None = event_bus.subscribe(
            GameSelected,
            _on_game,
        )
        self.connect("destroy", TroubleshootingPane._on_destroy)

    def _on_destroy(self) -> None:
        self.cleanup()

    def _clear_step_container(self) -> None:
        """Clean up and remove any active step widgets from the step container."""
        source_id = getattr(self, "_diagnostic_transition_source", 0)
        if source_id:
            GLib.source_remove(source_id)
            self._owned_sources.discard(source_id)
            self._diagnostic_transition_source = 0
        if not (
            hasattr(self, "step_container") and hasattr(self.step_container, "get_first_child")
        ):
            return
        while True:
            child = self.step_container.get_first_child()
            if not child:
                break
            cleanup_fn = getattr(child, "cleanup", None)
            if callable(cleanup_fn):
                cleanup_fn()
            self.step_container.remove(child)

    def reset_view_state(self) -> None:
        """Reset all wizard state, context, bisector engine, and views to pristine initial state."""
        old_session = self.session_manager
        old_engine = self.bisector_engine
        target_dir = config.config_dir
        revision = old_session.persistence_revision
        preserve_recovery = bool(old_session.state.get("restore_pending"))
        if preserve_recovery:
            run_in_background(
                lambda: save_troubleshooting_session(
                    old_session, old_engine, config_dir=target_dir, expected_revision=revision
                )
            )
        self._operation_generation = getattr(self, "_operation_generation", 0) + 1
        self._pending_game_switch = None
        self.context = None
        self.config = None
        self.active_game_id = None
        self.bisector_engine = None
        self._current_step_info = None
        self._initial_conflict_check = True
        self._is_initializing = False
        if getattr(self, "session_manager", None) and not preserve_recovery:
            self.session_manager.end_session(restore=False)
        self.session_manager = TroubleshootingSessionManager()
        self._set_busy(False)
        if hasattr(self, "spinner"):
            self.spinner.stop()
        if hasattr(self, "_update_revert_button"):
            self._update_revert_button()
        if hasattr(self, "progress_bar") and hasattr(self.progress_bar, "set_active_stage"):
            self.progress_bar.set_active_stage(0)
        if hasattr(self, "btn_back") and hasattr(self.btn_back, "set_sensitive"):
            self.btn_back.set_sensitive(False)
        if hasattr(self, "_hide_banner"):
            self._hide_banner()
        TroubleshootingPane._clear_step_container(self)
        if hasattr(self, "stack") and hasattr(self.stack, "set_visible_child_name"):
            self.stack.set_visible_child_name("empty")

    def _schedule_source(
        self, scheduler: Any, callback: Any, *args: Any, delay: int | None = None
    ) -> int:
        if self._destroyed:
            return 0
        source_id = 0

        def _run() -> bool:
            self._owned_sources.discard(source_id)
            if not self._destroyed:
                callback(*args)
            return GLib.SOURCE_REMOVE

        source_id = scheduler(_run) if delay is None else scheduler(delay, _run)
        if source_id:
            self._owned_sources.add(source_id)
        return source_id

    def cleanup(self) -> None:
        """Clean up event bus subscriptions and resources."""
        if self._destroyed:
            return
        self._destroyed = True
        self._operation_generation += 1
        TroubleshootingPane._clear_step_container(self)
        for source_id in self._owned_sources:
            GLib.source_remove(source_id)
        self._owned_sources.clear()
        if self._unsub_game_selected is not None:
            try:
                self._unsub_game_selected()
            except Exception as e:
                logger.error("Error unsubscribing GameSelected: %s", e)
            self._unsub_game_selected = None

        target_sm = self.session_manager
        target_engine = self.bisector_engine
        target_dir = config.config_dir
        revision = target_sm.persistence_revision
        if target_sm.state.get("restore_pending") or (
            target_engine
            and target_engine.stage not in (BisectorStage.COMPLETE, BisectorStage.ABORTED)
            and not getattr(getattr(self, "_current_step_info", None), "is_terminal", False)
        ):
            try:
                save_troubleshooting_session(
                    target_sm, target_engine, config_dir=target_dir, expected_revision=revision
                )
            except Exception:
                logger.exception("Could not save troubleshooting recovery during shutdown")
        self._hide_banner()

    def _resolve_active_game_switch(self, new_gid: str | None) -> None:
        """Persist old game state and decouple engine before switching active game."""
        old_gid = self.active_game_id
        if old_gid and old_gid != new_gid:
            self._operation_generation += 1
            target_sm = self.session_manager
            target_engine = self.bisector_engine
            target_dir = config.config_dir
            revision = target_sm.persistence_revision
            if target_sm.state.get("restore_pending") or (
                target_engine
                and target_engine.stage not in (BisectorStage.COMPLETE, BisectorStage.ABORTED)
                and not getattr(getattr(self, "_current_step_info", None), "is_terminal", False)
            ):
                run_in_background(
                    lambda: save_troubleshooting_session(
                        target_sm, target_engine, config_dir=target_dir, expected_revision=revision
                    )
                )
            self.bisector_engine = None
            self._current_step_info = None
            self.session_manager = TroubleshootingSessionManager()
            self._hide_banner()

    def _on_game_selected(self, game_id: str) -> None:
        """Handle active game switch while troubleshooting pane is loaded."""
        if self.active_game_id != game_id:
            if getattr(self, "_is_busy", False):
                self._pending_game_switch = game_id
                return
            if (
                hasattr(self.parent_window, "stack")
                and self.parent_window.stack
                and self.parent_window.stack.get_visible_child_name() == "troubleshoot"
            ):
                self.load_for_active_game(game_id)
            else:
                self._resolve_active_game_switch(game_id)
                self._clear_step_container()
                self.active_game_id = None
                self.context = None
                self.config = None
                self._is_initializing = False
                self.spinner.stop()
                self.stack.set_visible_child_name("empty")

    def load_config(self, game_id: str | None = None) -> None:
        """Alias for load_for_active_game."""
        self.load_for_active_game(game_id)

    _language_generation = 0

    def refresh_language(self) -> None:
        """Refresh the current presentation without replaying workflow transitions."""
        if self._destroyed:
            return
        self._language_generation += 1
        self.progress_bar.refresh_language()
        if self._busy_translation:
            self.busy_label.set_label(self._busy_translation())
        self._update_revert_button()
        self.empty_page.set_title(translate("ui.troubleshooting.empty_state.title"))
        self.empty_page.set_description(
            safe_markup_escape(translate("ui.troubleshooting.empty_state.desc"))
        )
        self.loading_lbl.set_label(translate("ui.troubleshooting.empty_state.initializing"))
        self.title_widget.set_title(translate("ui.troubleshooting.header.title"))
        self.btn_back.set_tooltip_text(translate("ui.troubleshooting.header.back_tooltip"))
        self.btn_reset.set_tooltip_text(translate("ui.troubleshooting.header.reset_tooltip"))
        if self._destroyed or self._is_initializing or not self.config:
            return
        generation = self._language_generation
        original = self.config
        operation = self._operation_generation

        def current() -> bool:
            return (
                not self._destroyed
                and generation == self._language_generation
                and operation == self._operation_generation
            )

        def display(cfg: TroubleshootConfig) -> None:
            if not current() or self.config is not original:
                return
            self.config = cfg
            view = self.step_container.get_first_child()
            if self._is_busy:
                return
            if isinstance(view, PreflightStepView):
                if view in self._running_checks:
                    self._refresh_checks = view
                else:
                    self._show_preflight_prompt(previous=view)
            elif isinstance(view, DiagnosticProgressView):
                step = cfg.steps.get(self._diagnostic_step_id)
                if step:
                    view.refresh_language(
                        step.title or translate("ui.troubleshooting.diagnostics.running_analysis"),
                        step.description
                        or translate("ui.troubleshooting.diagnostics.inspecting_system"),
                    )
            elif isinstance(view, QuestionStepView):
                step_id = view.step.id
                step = cfg.steps.get(step_id or cfg.entry_point)
                if step and step.type == TroubleshootNodeType.QUESTION:
                    self._present_step_view(
                        QuestionStepView(
                            step=step,
                            on_option_selected=lambda choice: self._navigate_to_step(
                                step.id, user_input=choice
                            ),
                        )
                    )
            elif isinstance(view, PreBisectionView):
                switch = getattr(view, "switch_conflict_check", None)
                self._present_step_view(
                    PreBisectionView(
                        on_start_full=view.on_start_full,
                        on_configure_scope=view.on_configure_scope,
                        on_skip_to_bisection=view.on_skip_to_bisection,
                        candidate_count=view.candidate_count,
                        pinned_mods=view.pinned_mods,
                        excluded_mods=view.excluded_mods,
                        initial_conflict_check=switch.get_active()
                        if switch
                        else view.initial_conflict_check,
                        mode=view.mode,
                    )
                )
            elif isinstance(view, ResolutionStepView) and self.context:
                step = cfg.steps.get(self.session_manager.get_current_step() or "")
                if step and step.type == TroubleshootNodeType.RESOLUTION:
                    ctx = copy(self.context)
                    ctx.state = ctx.state.copy()

                    def show_resolution(result: StepResult) -> None:
                        if current() and self.step_container.get_first_child() is view:
                            self._show_resolution_result(result)

                    run_in_background(
                        lambda: self.engine.render_resolution(step, ctx), show_resolution, failed
                    )
                elif self._current_step_info and self._current_step_info.is_terminal:
                    self._render_terminal_step(self._current_step_info)
            elif isinstance(view, (BisectorStepView, Stage0TriageView)) and self._current_step_info:
                self._render_non_terminal_step(self._current_step_info)

        def failed(error: Exception) -> None:
            logger.warning("Failed to refresh troubleshooting messages: %s", error)

        run_in_background(original.localized, display, failed)

    def _show_resolution_result(self, res: StepResult) -> None:
        self._present_step_view(
            ResolutionStepView(
                title=res.resolution_title
                or translate("ui.troubleshooting.resolution.diagnosis_complete"),
                severity=res.resolution_severity,
                description=res.resolution_description or "",
                actions=res.resolution_actions,
                on_action_execute=self._execute_resolution_action,
            )
        )

    def _build_header_bar(self) -> None:
        """Construct top toolbar with navigation and session actions."""
        self.header = Adw.HeaderBar()
        self.header.set_show_end_title_buttons(True)
        self.header.set_show_start_title_buttons(False)

        # Back Button
        self.btn_back = icons.create_symbolic_button(
            icons.GO_BACK,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.troubleshooting.header.back_tooltip"),
        )
        self.btn_back.set_sensitive(False)
        self.btn_back.connect("clicked", self._on_back_clicked)
        self.header.pack_start(self.btn_back)

        # Reset Button
        self.btn_reset = icons.create_symbolic_button(
            icons.RERUN,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.troubleshooting.header.reset_tooltip"),
        )
        self.btn_reset.connect("clicked", self._on_reset_clicked)
        self.header.pack_start(self.btn_reset)

        # Single-line Title widget
        self.title_widget = Adw.WindowTitle(
            title=translate("ui.troubleshooting.header.title"),
            subtitle="",
        )
        self.header.set_title_widget(self.title_widget)

        # The exit button changes when a snapshot can be restored.
        self.btn_revert = icons.create_symbolic_button(
            icons.EXIT_SESSION,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.troubleshooting.header.exit_tooltip"),
        )
        self.btn_revert.connect("clicked", self._on_revert_clicked)
        self.header.pack_start(self.btn_revert)

        self.append(self.header)

    def resume_saved_session(self) -> bool:
        """Schedule recovery of the selected game's checkpoint, if one exists."""
        if self._is_busy:
            return False
        gid = config.get_active_game_id() or self.active_game_id
        if not self._is_initializing or self.active_game_id != gid:
            self._initialize_for_game(gid, resume_only=True)
        return True

    def load_for_active_game(
        self,
        game_id: str | None = None,
        on_loaded: Callable[[], None] | None = None,
        force: bool = False,
    ) -> None:
        """Initialize or reload troubleshooting session for the active game."""
        gid = game_id or config.get_active_game_id()
        if not gid:
            self._is_initializing = False
            self.spinner.stop()
            self.stack.set_visible_child_name("empty")
            return

        if self._is_busy:
            self._pending_game_switch = gid
            return

        if (
            not force
            and self.active_game_id == gid
            and (
                (
                    self.context is not None
                    and not self._is_initializing
                    and self.stack.get_visible_child_name() in ("step", "loading")
                )
                or (self._is_initializing and on_loaded is None)
            )
        ):
            if on_loaded:
                on_loaded()
            return

        self._initialize_for_game(gid, on_loaded=on_loaded)

    def _initialize_for_game(
        self,
        gid: str | None,
        *,
        resume_only: bool = False,
        on_loaded: Callable[[], None] | None = None,
    ) -> None:
        if self.active_game_id != gid:
            self._resolve_active_game_switch(gid)
        self.active_game_id = gid
        self._checkpoint_unavailable = False
        self._operation_generation += 1
        op_gen = self._operation_generation
        self._is_initializing = True
        locale = get_locale()
        self._show_loading(translate("ui.troubleshooting.header.title"))

        def _bg_init() -> _InitializationResult | None:
            loaded = None
            if has_saved_troubleshooting_session(gid):
                loaded = load_troubleshooting_session(
                    self.manager,
                    dependency_service=getattr(self.engine, "dependency_service", None),
                    game_id=gid,
                )
                if (
                    loaded
                    and loaded[1]
                    and loaded[1].stage in (BisectorStage.COMPLETE, BisectorStage.ABORTED)
                    and loaded[0].state.get("restore_pending") is not True
                    and loaded[0].state.get("cleanup_pending") is not True
                    and loaded[0].state.get("reconciliation_required") is not True
                ):
                    loaded = None

            target_gid = loaded[0].game_id if loaded else gid
            if not target_gid or (resume_only and not loaded):
                return None

            cfg = self.engine.load_config(target_gid)
            plugin = plugin_registry.find_plugin(target_gid) or plugin_registry.get_plugin(
                target_gid
            )
            if loaded:
                session, bisector = loaded
            else:
                session = TroubleshootingSessionManager()
                initial_step = "__preflight__" if cfg.preflight_checks else cfg.entry_point
                session.start_session(
                    target_gid, self.manager, initial_step, capture_snapshot=False
                )
                bisector = None
            ctx = TroubleshootingContext(
                game_id=target_gid,
                game_path=getattr(plugin, "game_path", None) or plugin.deployment_root,
                deployment_root=plugin.deployment_root,
                prefix_path=find_proton_prefix(plugin),
                manager=self.manager,
                session=session,
            )
            step_info = None
            if bisector:
                bisector.set_resolution_hook_fn(self.engine.get_resolution_hook(ctx))
                step_info = bisector.get_current_step_info()
            return cfg, ctx, session, bisector, step_info, loaded is not None

        def _on_init_success(result: _InitializationResult | None) -> None:
            if self._operation_generation != op_gen:
                return
            if result is not None and locale != get_locale():
                self._initialize_for_game(gid, resume_only=resume_only, on_loaded=on_loaded)
                return
            self._is_initializing = False
            if result is None:
                self.spinner.stop()
                self.stack.set_visible_child_name("empty")
                return
            try:
                cfg, ctx, session, bisector, step_info, resumed = result
                self.config = cfg
                self.context = ctx
                self.session_manager = session
                self.active_game_id = ctx.game_id
                self.bisector_engine = bisector
                self._current_step_info = None
                self._update_revert_button()
                self._hide_banner()

                if resumed:
                    self._present_resumed_session(step_info)
                if on_loaded:
                    on_loaded()
                elif not resumed:
                    if cfg.preflight_checks:
                        self._show_preflight_prompt()
                    else:
                        self.progress_bar.set_active_stage(1)
                        self._navigate_to_step(cfg.entry_point)
            except Exception as error:
                logger.exception("Failed presenting troubleshooting session for %s", gid)
                _show_init_error(
                    translate("ui.troubleshooting.toasts.load_view_error", error=str(error))
                )

        def _show_init_error(message: str) -> None:
            self._is_initializing = False
            self.spinner.stop()
            self._show_toast(message)
            self.stack.set_visible_child_name("empty")

        def _on_init_error(err: Exception) -> None:
            if self._operation_generation != op_gen:
                return
            logger.error(
                "Failed loading troubleshooting session for %s: %s", gid, err, exc_info=err
            )
            if isinstance(err, TroubleshootingCheckpointError):
                self._checkpoint_unavailable = True
                self.context = None
                self.bisector_engine = None
                self.session_manager = TroubleshootingSessionManager()
                self._current_step_info = None
                self._update_revert_button()
                _show_init_error(
                    translate("ui.troubleshooting.toasts.checkpoint_unreadable", error=str(err))
                )
                return
            _show_init_error(translate("ui.troubleshooting.toasts.init_failed", error=str(err)))

        run_in_background(_bg_init, on_success=_on_init_success, on_error=_on_init_error)

    def _present_resumed_session(self, step_info: BisectorStepInfo | None) -> None:
        if self.session_manager.state.get("reconciliation_required"):
            self._hide_banner()
            self.stack.set_visible_child_name("empty")
            self._show_toast(
                translate("ui.troubleshooting.toasts.checkpoint_reconciliation_required")
            )
            return

        if step_info is not None and self.bisector_engine is not None:
            self.session_manager.state.setdefault(
                "bisection_step_id", self.session_manager.get_current_step()
            )
            self._initial_conflict_check = self.bisector_engine.initial_conflict_check
            if self.session_manager.state.get("cleanup_pending") or (
                self.session_manager.state.get("restore_pending") and not step_info.is_terminal
            ):
                self._current_step_info = step_info
                self._render_non_terminal_step(step_info)
                self._restore_before_navigation(reset=True)
            else:
                self._present_bisector_step(step_info)
                if step_info.deployment_drifted:
                    self._show_toast(translate("ui.troubleshooting.toasts.step_drifted"))
                else:
                    self._show_toast(translate("ui.troubleshooting.toasts.resumed_bisection"))
            return

        current_step = self.session_manager.get_current_step()
        if current_step == "__preflight__":
            self._show_preflight_prompt()
        elif current_step:
            self._navigate_to_step(current_step)
        if (
            self.session_manager.state.get("cleanup_pending")
            or self.session_manager.state.get("restore_pending")
        ) and not self._is_busy:
            self._restore_before_navigation(reset=True)
        self._show_toast(translate("ui.troubleshooting.toasts.resumed_troubleshooting"))

    def _show_preflight_prompt(self, previous: PreflightStepView | None = None) -> None:
        """Display preflight check overview requiring user confirmation to run or skip."""
        if not self.config or not self.context:
            return

        self.progress_bar.set_active_stage(0)
        self._hide_banner()
        self.btn_back.set_sensitive(self.session_manager.can_go_back())
        # Create un-run check result representations
        checks = [
            {
                "id": c.id,
                "label": c.label,
                "status": "pending",
                "message": c.description
                or translate(
                    "ui.troubleshooting.messages.check_description",
                    tool=c.tool,
                ),
                "findings": [],
            }
            for c in self.config.preflight_checks
        ]
        if previous:
            completed = {
                item["id"]: item
                for item in previous.checks_results
                if item.get("status") != "pending"
            }
            for check in checks:
                if prior := completed.get(check["id"]):
                    check.update({**prior, "label": check["label"]})
        view = PreflightStepView(
            checks_results=checks,
            on_continue=lambda: (
                self._navigate_to_step(self.config.entry_point) if self.config else None
            ),
            on_open_log_parser=self._open_game_log_parser,
            on_run_preflights=self._run_preflights,
            on_run_single_check=lambda cid: self._run_single_preflight(cid, view),
            has_run=previous.has_run if previous else False,
        )
        self._present_step_view(view)

    def _run_single_preflight(self, check_id: str, view: PreflightStepView) -> None:
        """Execute a single preflight check in background and update view row."""
        if not self.config or not self.context:
            return

        target_check = None
        for c in self.config.preflight_checks:
            if c.id == check_id:
                target_check = c
                break

        if not target_check:
            return

        target_ctx = self.context
        target_cfg = self.config
        target_gid = getattr(self, "active_game_id", None)
        op_gen = getattr(self, "_operation_generation", 0)

        def _bg_check() -> dict[str, Any]:
            assert target_cfg and target_ctx
            logger.info("Running single preflight check %s for %s", check_id, target_gid)
            return self.engine.run_preflight_check(target_check, target_ctx)

        self._running_checks[view] = self._running_checks.get(view, 0) + 1

        def _on_done(res: dict[str, Any]) -> None:
            self._running_checks[view] -= 1
            if not self._running_checks[view]:
                del self._running_checks[view]
            refresh = view is self._refresh_checks and view not in self._running_checks
            if refresh:
                self._refresh_checks = None
            if (
                self._operation_generation != op_gen
                or self.active_game_id != target_gid
                or self.step_container.get_first_child() is not view
            ):
                return
            view.update_check_result(res)
            if refresh and not self._is_busy:
                self._show_preflight_prompt(previous=view)

        def _on_err(err: Exception) -> None:
            logger.error("Single preflight check %s failed: %s", check_id, err, exc_info=True)
            res = {
                "id": check_id,
                "label": target_check.label,
                "status": "error",
                "message": translate("ui.troubleshooting.messages.check_failed", error=err),
                "findings": [str(err)],
            }
            _on_done(res)

        run_in_background(_bg_check, on_success=_on_done, on_error=_on_err)

    def _run_preflights(self) -> None:
        """Run configured preflight checks in background and present findings."""
        if not self.config or not self.context:
            return

        self.progress_bar.set_active_stage(0)
        self._set_busy(True, lambda: translate("ui.troubleshooting.busy.running_preflights"))

        target_ctx = self.context
        target_cfg = self.config
        target_gid = getattr(self, "active_game_id", None)
        op_gen = getattr(self, "_operation_generation", 0)
        language = self._language_generation

        def _bg_checks() -> list[dict[str, Any]]:
            assert target_cfg and target_ctx
            logger.info("Running preflight checks for game: %s", target_gid)
            return self.engine.run_all_preflights(target_cfg, target_ctx)

        def _on_checks_done(results: list[dict[str, Any]]) -> None:
            TroubleshootingPane._finish_busy(self, op_gen)
            if (
                getattr(self, "_operation_generation", 0) != op_gen
                or getattr(self, "active_game_id", None) != target_gid
            ):
                return
            try:
                assert target_cfg
                logger.info(
                    "Preflight checks completed for %s (%d results)",
                    target_gid,
                    len(results),
                )
                current_view = self.step_container.get_first_child()
                if isinstance(current_view, PreflightStepView):
                    current_view.update_all_results(results)
                    if language != self._language_generation:
                        self.refresh_language()
                else:
                    view = PreflightStepView(
                        checks_results=results,
                        on_continue=lambda: (
                            self._navigate_to_step(target_cfg.entry_point) if self.config else None
                        ),
                        on_open_log_parser=self._open_game_log_parser,
                        on_run_preflights=self._run_preflights,
                        on_run_single_check=lambda cid: self._run_single_preflight(cid, view),
                        has_run=True,
                    )
                    self._present_step_view(view)
            except Exception as e:
                logger.error("Error displaying preflight view: %s", e, exc_info=True)
                if self.config:
                    self._navigate_to_step(self.config.entry_point)

        def _on_checks_error(err: Exception) -> None:
            TroubleshootingPane._finish_busy(self, op_gen)
            if (
                getattr(self, "_operation_generation", 0) != op_gen
                or getattr(self, "active_game_id", None) != target_gid
            ):
                return
            logger.error("Preflight checks failed for %s: %s", target_gid, err, exc_info=True)
            if self.config:
                self._navigate_to_step(self.config.entry_point)

        run_in_background(_bg_checks, on_success=_on_checks_done, on_error=_on_checks_error)

    def _navigate_to_step(self, step_id: str, user_input: Any | None = None) -> None:
        """Evaluate state machine step and render resulting UI view."""
        if not self.config or not self.context:
            return

        step = self.config.steps.get(step_id)
        # If this is an action or custom_python step, run asynchronously with progress view
        if (
            step
            and step.type in (TroubleshootNodeType.CUSTOM_PYTHON, TroubleshootNodeType.ACTION)
            and user_input is None
        ):
            self._execute_async_diagnostic_step(step_id, step)
            return

        res = self.engine.execute_step(
            self.config,
            step_id,
            self.context,
            user_input=user_input,
            defer_bisection_snapshot=True,
        )
        self._handle_step_result(step_id, res)

    def _execute_async_diagnostic_step(self, step_id: str, step: Any) -> None:
        """Run automated diagnostic step with progress feedback and smooth debounce floor."""
        if not self.config or not self.context:
            return

        title = step.title or translate("ui.troubleshooting.diagnostics.running_analysis")
        desc = step.description or translate("ui.troubleshooting.diagnostics.inspecting_system")

        target_ctx = self.context
        target_cfg = self.config
        diagnostic_ctx = copy(target_ctx)
        # Accept diagnostic findings only while their progress view is still active.
        diagnostic_ctx.state = target_ctx.state.copy()
        diagnostic_ctx.reporter = DiagnosticReporter()

        self._diagnostic_step_id = step_id
        progress_view = DiagnosticProgressView(
            title=title,
            description=desc,
            reporter=diagnostic_ctx.reporter,
            on_cancel=self._on_back_clicked,
        )
        self._present_step_view(progress_view)
        self.btn_back.set_sensitive(True)

        start_time = time.monotonic()
        op_gen = self._operation_generation

        def _is_current() -> bool:
            return (
                self._operation_generation == op_gen
                and self.step_container.get_first_child() is progress_view
            )

        def _bg_task() -> Any:
            return self.engine.execute_step(target_cfg, step_id, diagnostic_ctx)

        def _on_success(res: Any) -> None:
            if not _is_current():
                return
            elapsed = time.monotonic() - start_time
            remaining_ms = max(0, int((0.5 - elapsed) * 1000))

            def _apply_transition() -> bool:
                self._diagnostic_transition_source = 0
                if not _is_current():
                    return False
                target_ctx.state.clear()
                target_ctx.state.update(diagnostic_ctx.state)
                self._handle_step_result(step_id, res)
                return False

            if remaining_ms > 0:
                self._diagnostic_transition_source = self._schedule_source(
                    GLib.timeout_add, _apply_transition, delay=remaining_ms
                )
            else:
                _apply_transition()

        def _on_error(err: Exception) -> None:
            if not _is_current():
                return
            logger.error("Error executing diagnostic step '%s': %s", step_id, err, exc_info=True)
            if self.config and self.context:
                fallback = (
                    getattr(step, "fallback_next", None)
                    or getattr(step, "default_next", None)
                    or getattr(step, "next", "")
                )
                res_err = StepResult.error(str(err), fallback_next=fallback, step_id=step_id)
                self._handle_step_result(step_id, res_err)

        run_in_background(_bg_task, on_success=_on_success, on_error=_on_error)

    def _handle_step_result(self, step_id: str, res: Any) -> None:
        """Process StepResult and transition views accordingly."""
        if not self.config or not self.context:
            return

        self._update_revert_button()

        if res.is_resolution:
            self.session_manager.push_step(step_id)
            self.btn_back.set_sensitive(self.session_manager.can_go_back())
            self.progress_bar.set_active_stage(3)
            self._hide_banner()
            self._set_busy(True, lambda: translate("ui.troubleshooting.busy.restoring_loadout"))
            language = self._language_generation

            target_sm = self.session_manager
            target_engine = self.bisector_engine
            target_mgr = self.manager
            target_ctx = self.context
            target_gid = getattr(self, "active_game_id", None) or (
                target_ctx.game_id if target_ctx else None
            )
            op_gen = getattr(self, "_operation_generation", 0)

            def _bg_restore_and_clear() -> RestoreResult:
                if target_sm.snapshot is None and target_engine is None:
                    if target_gid:
                        clear_troubleshooting_session(target_gid, session=target_sm)
                    return RestoreResult(0, 0)
                return _restore_checkpoint(target_sm, target_engine, target_mgr, target_gid)

            if target_sm.snapshot is not None or target_engine is not None:
                target_sm.state["restore_pending"] = True

            def _on_restore_done(result: RestoreResult) -> None:
                TroubleshootingPane._finish_busy(self, op_gen)
                if (
                    getattr(self, "_operation_generation", 0) != op_gen
                    or getattr(self, "active_game_id", None) != target_gid
                ):
                    return
                if result.error_count:
                    self._show_toast(
                        translate(
                            "ui.troubleshooting.toasts.restored_errors", count=result.error_count
                        )
                    )
                else:
                    self.bisector_engine = None
                self._update_revert_button()
                self._show_resolution_result(res)
                if language != self._language_generation:
                    self.refresh_language()

            def _on_restore_error(err: Exception) -> None:
                TroubleshootingPane._finish_busy(self, op_gen)
                if (
                    getattr(self, "_operation_generation", 0) != op_gen
                    or getattr(self, "active_game_id", None) != target_gid
                ):
                    return
                logger.error("Error restoring snapshot on resolution step: %s", err)
                view = ResolutionStepView(
                    title=res.resolution_title
                    or translate("ui.troubleshooting.resolution.diagnosis_complete"),
                    severity=res.resolution_severity,
                    description=res.resolution_description or "",
                    actions=res.resolution_actions,
                    on_action_execute=self._execute_resolution_action,
                )
                self._present_step_view(view)

            run_in_background(
                _bg_restore_and_clear,
                on_success=_on_restore_done,
                on_error=_on_restore_error,
            )
            return

        # Checkpoint / Informative notice handoff before moving to next step
        if res.notice and res.next_step_id:
            self.session_manager.push_step(step_id)
            self.btn_back.set_sensitive(self.session_manager.can_go_back())
            self.progress_bar.set_active_stage(1)
            self._hide_banner()

            notice = res.notice
            checkpoint_view = DiagnosticCheckpointView(
                title=notice.get(
                    "title", translate("ui.troubleshooting.diagnostics.checkpoint_title")
                ),
                message=notice.get("message", ""),
                findings=res.findings,
                severity=notice.get("severity", "info"),
                on_proceed=lambda: self._navigate_to_step(res.next_step_id),
                on_back=lambda: self._on_back_clicked(),
            )
            self._present_step_view(checkpoint_view)
            return

        # If step resulted in an automated transition (action, branch, hook returning next_step)
        if res.next_step_id and not res.data.get("type"):
            self._navigate_to_step(res.next_step_id)
            return

        node_type = res.data.get("type")

        if node_type == TroubleshootNodeType.QUESTION.value:
            self.session_manager.push_step(step_id)
            self.btn_back.set_sensitive(self.session_manager.can_go_back())
            self.progress_bar.set_active_stage(1)
            self._hide_banner()
            step = self.config.steps.get(step_id)
            if step:
                view = QuestionStepView(
                    step=step,
                    on_option_selected=lambda opt_id: self._navigate_to_step(
                        step_id, user_input=opt_id
                    ),
                )
                self._present_step_view(view)
            return

        if node_type == "bisector":
            self.session_manager.push_step(step_id)
            self.btn_back.set_sensitive(self.session_manager.can_go_back())
            mode = str(res.data.get("mode", "culprit"))
            self._initial_conflict_check = res.data.get("initial_conflict_check", True)
            self._pending_exclude_tiers = res.data.get("exclude_tiers") or []
            self._pending_depends_on = res.data.get("depends_on") or []
            self._pending_path_patterns = res.data.get("path_patterns") or []
            self._pending_filter_rules = res.data.get("filter_rules") or {}
            self._start_bisection_flow(mode=mode, workflow_step_id=step_id)
            return

    def start_bisection_flow(
        self,
        mode: str = "culprit",
        candidate_ids: list[str] | None = None,
        game_id: str | None = None,
    ) -> None:
        """Public entry point to start or advance the bisector in culprit or conflict mode."""
        gid = game_id or self.active_game_id or (self.context.game_id if self.context else None)
        if not self.context or (gid and self.active_game_id != gid):
            if gid:
                self.load_for_active_game(
                    gid,
                    on_loaded=lambda: self.start_bisection_flow(
                        mode=mode, candidate_ids=candidate_ids
                    ),
                )
            return
        self._start_bisection_flow(mode=mode, candidate_ids=candidate_ids)

    def _start_bisection_flow(
        self,
        mode: str = "culprit",
        candidate_ids: list[str] | None = None,
        *,
        workflow_step_id: str | None = None,
    ) -> None:
        """Start or advance the dependency-aware bisector in culprit or conflict mode."""
        if not self.context or getattr(self, "_is_busy", False):
            return

        self._pending_bisection_mode = mode
        self._pending_candidate_ids = list(candidate_ids) if candidate_ids is not None else None

        # If a bisection engine is already active, present its current step
        if self.bisector_engine:
            self._present_bisector_step(
                self.bisector_engine.get_current_step_info(allow_disk_probe=False)
            )
            return

        self._current_step_info = None
        self.session_manager.state["bisection_step_id"] = workflow_step_id
        # Otherwise orient the user with the pre-bisection guideline view
        self._present_pre_bisection(mode=mode, candidate_ids=candidate_ids)

    def _start_conflict_bisection_engine(self, candidate_ids: list[str] | None = None) -> None:
        """Instantiate bisector engine and launch conflict bisection."""
        if not self.context or self._is_busy or getattr(self, "_checkpoint_unavailable", False):
            return

        exclude_tiers = getattr(self, "_pending_exclude_tiers", None)
        depends_on = getattr(self, "_pending_depends_on", None)
        path_patterns = getattr(self, "_pending_path_patterns", None)
        filter_rules = getattr(self, "_pending_filter_rules", None)
        kwargs: dict[str, Any] = {"mode": "conflict"}
        if exclude_tiers is not None:
            kwargs["exclude_tiers"] = exclude_tiers
        if depends_on is not None:
            kwargs["depends_on"] = depends_on
        if path_patterns is not None:
            kwargs["path_patterns"] = path_patterns
        if filter_rules is not None:
            kwargs["filter_rules"] = filter_rules

        self._set_busy(True, lambda: translate("ui.troubleshooting.busy.init_conflict"))
        target_ctx = self.context
        target_gid = self.context.game_id
        target_sm = self.session_manager
        target_mgr = self.manager
        op_gen = getattr(self, "_operation_generation", 0)

        def _bg_conflict_start() -> tuple[BisectorStepInfo, BisectorEngine]:
            engine = self.engine.create_bisector(target_ctx, **kwargs)
            start_kwargs = {k: v for k, v in kwargs.items() if k != "mode"}
            step = _run_checkpointed_bisection(
                target_sm,
                engine,
                target_mgr,
                target_gid,
                lambda: engine.start_bisection(
                    target_gid, candidate_ids=candidate_ids, **start_kwargs
                ),
                starting=True,
            )
            return step, engine

        def _on_conflict_done(result: tuple[BisectorStepInfo, BisectorEngine]) -> None:
            TroubleshootingPane._finish_busy(self, op_gen)
            active_gid = getattr(self, "active_game_id", None)
            if getattr(self, "_operation_generation", 0) != op_gen or (
                active_gid is not None and target_gid is not None and active_gid != target_gid
            ):
                return
            step_info, engine = result
            self.bisector_engine = engine
            self._update_revert_button()
            self._present_bisector_step(step_info)

        def _on_conflict_error(err: Exception) -> None:
            TroubleshootingPane._finish_busy(self, op_gen)
            active_gid = getattr(self, "active_game_id", None)
            if getattr(self, "_operation_generation", 0) != op_gen or (
                active_gid is not None and target_gid is not None and active_gid != target_gid
            ):
                return
            logger.error("Conflict bisection failed to start: %s", err, exc_info=True)
            self._update_revert_button()
            self._show_toast(
                translate("ui.troubleshooting.toasts.bisection_failed", error=str(err))
            )

        run_in_background(
            _bg_conflict_start, on_success=_on_conflict_done, on_error=_on_conflict_error
        )

    def _present_pre_bisection(
        self, mode: str = "culprit", candidate_ids: list[str] | None = None
    ) -> None:
        """Load the mod scope in a worker, then show the bisection preview."""
        context = self.context
        if context is None:
            return

        manager = self.manager
        engine = self.engine
        initial_conflict_check = self._initial_conflict_check
        candidate_ids = list(candidate_ids) if candidate_ids is not None else None
        exclude_tiers = getattr(self, "_pending_exclude_tiers", None)
        depends_on = getattr(self, "_pending_depends_on", None)
        path_patterns = getattr(self, "_pending_path_patterns", None)
        filter_rules = getattr(self, "_pending_filter_rules", None)

        self._operation_generation += 1
        op_gen = self._operation_generation
        self.progress_bar.set_active_stage(2)
        self._hide_banner()
        self._clear_step_container()
        self.btn_back.set_sensitive(self.session_manager.can_go_back())
        self._show_loading(translate("ui.troubleshooting.busy.loading_bisection_scope"))

        def _is_current() -> bool:
            return (
                self._operation_generation == op_gen
                and self.stack.get_visible_child_name() == "loading"
            )

        def _load_scope() -> tuple[int, list[tuple[str, str]], list[tuple[str, str]]]:
            local_mods: list[Any] = []
            if manager and hasattr(manager, "get_local_mods"):
                res = manager.get_local_mods(context.game_id)
                if isinstance(res, list):
                    local_mods = res
            if not local_mods and hasattr(context, "database") and context.database:
                res = context.database.get_all_mods(context.game_id)
                if isinstance(res, list):
                    local_mods = res

            active_mods: list[Any] = []
            for m in local_mods:
                if isinstance(m, dict):
                    if is_mod_dict_enabled(m):
                        active_mods.append(m)
                elif isinstance(m, str):
                    active_mods.append(m)

            active_ids = {
                str(m.get("mod_uid") or m.get("id")) if isinstance(m, dict) else str(m)
                for m in active_mods
                if (isinstance(m, dict) and (m.get("mod_uid") or m.get("id"))) or isinstance(m, str)
            }

            title_map: dict[str, str] = {}
            for m in local_mods:
                if isinstance(m, dict):
                    mid = str(m.get("mod_uid") or m.get("id") or "")
                    if mid:
                        title_map[mid] = str(m.get("title") or m.get("name") or mid)
                elif isinstance(m, str):
                    title_map[m] = m

            pinned_ids: set[str] = set()
            excluded_ids: set[str] = set()

            if manager and hasattr(manager, "ensure_troubleshooting_tags"):
                try:
                    manager.ensure_troubleshooting_tags(context.game_id)
                except Exception as ex:
                    logger.debug("Failed ensuring troubleshooting tags: %s", ex)

            if manager and hasattr(manager, "get_all_mod_tags"):
                try:
                    all_tags = manager.get_all_mod_tags(context.game_id, include_internal=True)
                    if isinstance(all_tags, dict):
                        for mid, tags in all_tags.items():
                            if isinstance(tags, list):
                                t_ids = {str(t.get("tag_id")) for t in tags if isinstance(t, dict)}
                                if TAG_ALWAYS_INCLUDE in t_ids or TAG_SAVE_PREREQ in t_ids:
                                    pinned_ids.add(mid)
                                if TAG_NEVER_INCLUDE in t_ids:
                                    excluded_ids.add(mid)
                except Exception as ex:
                    logger.debug("Failed retrieving troubleshooting tags: %s", ex)

            pinned_active = pinned_ids & active_ids
            excluded_active = excluded_ids & active_ids

            candidate_count = len(active_ids - pinned_active - excluded_active)
            if candidate_ids is not None:
                candidate_count = len(candidate_ids)
            else:
                if exclude_tiers or depends_on or path_patterns or filter_rules:
                    init_kwargs: dict[str, Any] = {
                        "mode": mode,
                        "initial_conflict_check": initial_conflict_check,
                    }
                    if exclude_tiers is not None:
                        init_kwargs["exclude_tiers"] = exclude_tiers
                    if depends_on is not None:
                        init_kwargs["depends_on"] = depends_on
                    if path_patterns is not None:
                        init_kwargs["path_patterns"] = path_patterns
                    if filter_rules is not None:
                        init_kwargs["filter_rules"] = filter_rules
                    try:
                        preview_engine = engine.create_bisector(context, **init_kwargs)
                        preview_engine._initialize_bisection_scope(
                            context.game_id,
                            candidate_ids=None,
                            exclude_tiers=exclude_tiers,
                            filter_rules=filter_rules,
                            depends_on=depends_on,
                            path_patterns=path_patterns,
                        )
                        candidate_count = len(preview_engine.candidates)
                    except Exception as ex:
                        logger.debug("Failed pre-initializing bisector scope: %s", ex)

            pinned_mods = sorted(
                [(mid, title_map.get(mid, mid)) for mid in pinned_active],
                key=lambda x: x[1].lower(),
            )
            excluded_mods = sorted(
                [(mid, title_map.get(mid, mid)) for mid in excluded_active],
                key=lambda x: x[1].lower(),
            )
            return candidate_count, pinned_mods, excluded_mods

        def _on_loaded(result: tuple[int, list[tuple[str, str]], list[tuple[str, str]]]) -> None:
            if not _is_current():
                return
            candidate_count, pinned_mods, excluded_mods = result
            on_start = (
                (lambda *_: self._start_conflict_bisection_engine(candidate_ids))
                if mode == "conflict"
                else self._begin_stage_0_vanilla
            )
            view = PreBisectionView(
                on_start_full=on_start,
                on_configure_scope=self._on_open_bisection_scoping_mode,
                on_skip_to_bisection=self._on_skip_to_bisection,
                candidate_count=candidate_count,
                pinned_mods=pinned_mods,
                excluded_mods=excluded_mods,
                initial_conflict_check=initial_conflict_check,
                mode=mode,
            )
            self._present_step_view(view)

        def _on_error(error: Exception) -> None:
            if not _is_current():
                return
            logger.error("Failed loading bisection preview", exc_info=error)
            self._show_toast(
                translate("ui.troubleshooting.toasts.load_scope_failed", error=str(error))
            )
            _on_loaded((len(candidate_ids or ()), [], []))

        run_in_background(_load_scope, on_success=_on_loaded, on_error=_on_error)

    def _begin_stage_0_vanilla(self, initial_conflict_check: bool = True) -> None:
        """Initialize bisector engine and begin Stage 0 vanilla baseline testing."""
        if not self.context or self._is_busy or getattr(self, "_checkpoint_unavailable", False):
            return

        self._initial_conflict_check = initial_conflict_check
        self.progress_bar.set_active_stage(2)
        self._set_busy(True, lambda: translate("ui.troubleshooting.busy.init_bisector"))

        target_ctx = self.context
        target_gid = self.context.game_id
        target_engine = self.bisector_engine
        target_sm = self.session_manager
        target_mgr = self.manager
        op_gen = getattr(self, "_operation_generation", 0)

        exclude_tiers = getattr(self, "_pending_exclude_tiers", None)
        depends_on = getattr(self, "_pending_depends_on", None)
        path_patterns = getattr(self, "_pending_path_patterns", None)
        filter_rules = getattr(self, "_pending_filter_rules", None)
        kwargs: dict[str, Any] = {"initial_conflict_check": self._initial_conflict_check}
        if exclude_tiers is not None:
            kwargs["exclude_tiers"] = exclude_tiers
        if depends_on is not None:
            kwargs["depends_on"] = depends_on
        if path_patterns is not None:
            kwargs["path_patterns"] = path_patterns
        if filter_rules is not None:
            kwargs["filter_rules"] = filter_rules

        def _bg_start_bisect() -> tuple[BisectorStepInfo, BisectorEngine]:
            engine = target_engine or self.engine.create_bisector(target_ctx, **kwargs)
            step_info = _run_checkpointed_bisection(
                target_sm,
                engine,
                target_mgr,
                target_gid,
                lambda: engine.start_bisection(target_gid, **kwargs),
                starting=True,
            )
            return step_info, engine

        def _on_start_success(result: tuple[BisectorStepInfo, BisectorEngine]) -> None:
            TroubleshootingPane._finish_busy(self, op_gen)
            active_gid = getattr(self, "active_game_id", None)
            if getattr(self, "_operation_generation", 0) != op_gen or (
                active_gid is not None and target_gid is not None and active_gid != target_gid
            ):
                return
            step_info, engine = result
            self.bisector_engine = engine
            self._update_revert_button()
            self._present_bisector_step(step_info)

        def _on_start_error(err: Exception) -> None:
            TroubleshootingPane._finish_busy(self, op_gen)
            active_gid = getattr(self, "active_game_id", None)
            if getattr(self, "_operation_generation", 0) != op_gen or (
                active_gid is not None and target_gid is not None and active_gid != target_gid
            ):
                return
            logger.error("Bisection initialization failed: %s", err, exc_info=True)
            self._update_revert_button()
            self._show_toast(
                translate("ui.troubleshooting.toasts.bisection_failed", error=str(err))
            )

        run_in_background(_bg_start_bisect, on_success=_on_start_success, on_error=_on_start_error)

    def _present_bisector_step(self, step_info: BisectorStepInfo) -> None:
        """Render bisector step view or resolution if completed."""
        self._current_step_info = step_info
        if step_info.is_terminal:
            self.progress_bar.set_active_stage(3)
            self._hide_banner()
            self._set_busy(True, lambda: translate("ui.troubleshooting.busy.restoring_loadout"))

            target_sm = self.session_manager
            target_engine = self.bisector_engine
            target_mgr = self.manager
            target_gid = (
                self.active_game_id
                or target_sm.game_id
                or (self.context.game_id if self.context else None)
            )
            op_gen = getattr(self, "_operation_generation", 0)

            target_sm.state["restore_pending"] = True

            def _bg_terminal_restore() -> RestoreResult:
                return _restore_checkpoint(target_sm, target_engine, target_mgr, target_gid)

            def _on_terminal_restore_done(result: RestoreResult) -> None:
                TroubleshootingPane._finish_busy(self, op_gen)
                active_gid = getattr(self, "active_game_id", None)
                if getattr(self, "_operation_generation", 0) != op_gen or (
                    active_gid is not None and target_gid is not None and active_gid != target_gid
                ):
                    return
                if result.error_count == 0:
                    self.bisector_engine = None
                    self._show_toast(translate("ui.troubleshooting.toasts.restored_success"))
                else:
                    self._show_toast(_format_restore_error_toast(result))
                self._update_revert_button()
                self._render_terminal_step(step_info)

            def _on_terminal_restore_error(err: Exception) -> None:
                TroubleshootingPane._finish_busy(self, op_gen)
                active_gid = getattr(self, "active_game_id", None)
                if getattr(self, "_operation_generation", 0) != op_gen or (
                    active_gid is not None and target_gid is not None and active_gid != target_gid
                ):
                    return
                logger.error("Error during terminal restoration: %s", err)
                self._show_toast(
                    translate("ui.troubleshooting.toasts.restore_failed", error=str(err))
                )
                self._render_terminal_step(step_info)

            run_in_background(
                _bg_terminal_restore,
                on_success=_on_terminal_restore_done,
                on_error=_on_terminal_restore_error,
            )
            return

        self._render_non_terminal_step(step_info)

    def _render_terminal_step(self, step_info: BisectorStepInfo) -> None:
        """Build and display terminal bisection outcome view."""
        restore_pending = self.session_manager.state.get("restore_pending")
        on_continue = None
        if not restore_pending and self.config:
            origin_id = self.session_manager.state.get("bisection_step_id")
            origin = self.config.steps.get(origin_id) if isinstance(origin_id, str) else None
            if origin and origin.type == TroubleshootNodeType.BISECTOR:
                destination = origin.on_complete
                if destination and destination in self.config.steps:
                    on_continue = partial(self._navigate_to_step, destination)

        res_title = step_info.resolution_title or (
            translate("ui.troubleshooting.conflict.confirmed_title")
            if step_info.bisection_mode == "conflict" and len(step_info.conflicting_mod_uids) >= 2
            else translate("ui.troubleshooting.resolution.diagnosis_complete")
        )
        res_desc = step_info.resolution_description or ""
        if (
            not res_desc
            and step_info.bisection_mode == "conflict"
            and len(step_info.conflicting_mod_titles) >= 2
        ):
            res_desc = translate(
                "ui.troubleshooting.conflict.confirmed_desc",
                mod_a=step_info.conflicting_mod_titles[0],
                mod_b=step_info.conflicting_mod_titles[1],
            )
        view = ResolutionStepView(
            title=res_title,
            severity=step_info.resolution_severity,
            description=res_desc,
            actions=[
                action
                for action in step_info.resolution_actions
                if action.action_type != ResolutionActionType.RESTORE_SNAPSHOT or restore_pending
            ],
            on_action_execute=self._execute_resolution_action,
            on_continue=on_continue,
        )
        self._present_step_view(view)

    def _render_non_terminal_step(self, step_info: BisectorStepInfo) -> None:
        """Build and display non-terminal step view."""
        self.progress_bar.set_active_stage(2)
        self.btn_back.set_sensitive(step_info.can_go_back or self.session_manager.can_go_back())

        if step_info.stage == BisectorStage.STAGE_0_TRIAGE:
            self._update_banner_status(translate("ui.troubleshooting.banners.stage_0_triage"))
            view = Stage0TriageView(
                step_info=step_info,
                on_verify_steam=self._on_triage_verify_steam,
                on_retest_vanilla=self._on_triage_retest_vanilla,
                on_new_game_outcome=self._on_triage_new_game_outcome,
                on_start_prereq_bisection=self._on_triage_start_prereq_bisection,
                on_launch_game=lambda: self._on_launch_game(target_id="vanilla"),
            )
            self._present_step_view(view)
            return

        if step_info.stage == BisectorStage.STAGE_SCOPE_CONFIG:
            self._hide_banner()
            initial_conflict = (
                self.bisector_engine.initial_conflict_check
                if self.bisector_engine
                else self._initial_conflict_check
            )
            view = ScopeConfigStepView(
                step_info=step_info,
                on_refine_scope=self._on_open_bisection_scoping_mode,
                on_proceed_bisection=self._on_proceed_from_scope_config,
                initial_conflict_check=initial_conflict,
            )
            self._present_step_view(view)
            return

        if step_info.stage == BisectorStage.STAGE_ISOLATED_VERIFY:
            culprit = step_info.culprit_mod_title or translate(
                "ui.troubleshooting.prompts.titles.candidate_default"
            )
            self._update_banner_status(
                translate("ui.troubleshooting.banners.stage_isolated_verify", culprit=culprit)
            )
        elif step_info.stage == BisectorStage.STAGE_0_PREREQ_BISECT:
            self._update_banner_status(
                translate(
                    "ui.troubleshooting.banners.stage_0_prereq_bisect",
                    step=step_info.step_number,
                )
            )
        elif step_info.stage == BisectorStage.STAGE_0_VANILLA:
            self._update_banner_status(translate("ui.troubleshooting.banners.stage_0_vanilla"))
        elif step_info.stage == BisectorStage.STAGE_1_FRAMEWORK:
            self._update_banner_status(translate("ui.troubleshooting.banners.stage_1_framework"))
        elif step_info.stage == BisectorStage.STAGE_CONFLICT_MINIMIZE:
            self._update_banner_status(
                translate("ui.troubleshooting.conflict.step_title", step=step_info.step_number)
            )
        elif step_info.stage == BisectorStage.STAGE_CONFLICT_CONFIRM:
            self._update_banner_status(
                translate(
                    "ui.troubleshooting.conflict.step_confirm_title",
                    step=step_info.step_number,
                )
            )
        else:
            self._update_banner_status(
                translate(
                    "ui.troubleshooting.banners.ongoing_bisection",
                    step=step_info.step_number,
                    total=step_info.total_steps,
                )
            )

        view = BisectorStepView(
            step_info=step_info,
            on_outcome=self._on_bisector_outcome,
            on_launch_game=self._on_launch_game,
            on_skip_to_bisection=self._on_skip_to_bisection,
            on_apply_deployment=self._on_apply_bisector_step,
            on_configure_scope=self._on_open_bisection_scoping_mode,
            on_select_mod=self._select_mod_in_library,
            on_previous_step=self._on_bisector_step_back,
        )
        self._present_step_view(view)

    def _select_mod_in_library(self, mod_uid: str) -> None:
        """Focus and select a mod in the main library pane."""
        if hasattr(self.parent_window, "select_mod_by_id"):
            try:
                self.parent_window.select_mod_by_id(mod_uid)
            except Exception as e:
                logger.error("Failed selecting mod %s in parent window: %s", mod_uid, e)

    def _on_triage_verify_steam(self) -> None:
        """Handle Option (a): Open Steam file validation URL."""
        if not self.context or not self.bisector_engine:
            return
        step_info = getattr(self, "_current_step_info", None)
        triage_data = getattr(step_info, "triage_data", None) or {}
        steam_app_id = triage_data.get("steam_app_id") or getattr(step_info, "steam_app_id", None)
        if steam_app_id:
            open_url(f"steam://validate/{steam_app_id}")
            return

        target_game_id = self.context.game_id
        plugin = plugin_registry.find_plugin(target_game_id) if target_game_id else None
        from dunamodmanager.core.steam import normalize_steam_app_id

        static_app_id = normalize_steam_app_id(getattr(plugin, "steam_app_id", None))
        if static_app_id:
            open_url(f"steam://validate/{static_app_id}")
            return

        if not plugin or not getattr(plugin, "deployment_root", None):
            open_url("steam://validate")
            return

        op_gen = getattr(self, "_operation_generation", 0)

        def _bg_resolve() -> str | None:
            from dunamodmanager.core.steam import resolve_plugin_steam_app_id

            return resolve_plugin_steam_app_id(plugin)

        def _on_resolved(resolved_app_id: str | None) -> None:
            if getattr(self, "_operation_generation", 0) != op_gen:
                return
            url = f"steam://validate/{resolved_app_id}" if resolved_app_id else "steam://validate"
            open_url(url)

        def _on_resolve_error(err: Exception) -> None:
            logger.debug("Failed resolving Steam App ID for %s: %s", target_game_id, err)
            if getattr(self, "_operation_generation", 0) != op_gen:
                return
            open_url("steam://validate")

        run_in_background(_bg_resolve, on_success=_on_resolved, on_error=_on_resolve_error)

    def _on_triage_retest_vanilla(self) -> None:
        """Re-test Stage 0 vanilla baseline after Steam validation."""
        if not self.bisector_engine or not self.context:
            return
        self.bisector_engine.stage = BisectorStage.STAGE_0_VANILLA
        self.bisector_engine.current_test_group = set()
        self.bisector_engine.is_step_deployed = False
        self._present_bisector_step(
            self.bisector_engine.get_current_step_info(allow_disk_probe=False)
        )

    def _on_triage_new_game_outcome(self, new_game_crashed: bool) -> None:
        """Handle the result of testing a new save."""
        self._advance_bisector(
            lambda engine, gid: engine.handle_stage_0_triage_new_game_outcome(gid, new_game_crashed)
        )

    def _on_triage_start_prereq_bisection(self) -> None:
        """Begin prerequisite bisection for a broken save."""
        self._advance_bisector(lambda engine, gid: engine.start_prerequisite_bisection(gid))

    def _on_open_bisection_scoping_mode(self) -> None:
        """Open MainWindow mod list in Bisection Scoping Mode."""
        if not self.context or not self.parent_window:
            return
        self._hide_banner()
        if hasattr(self.parent_window, "enter_bisection_scoping_mode"):
            self.parent_window.enter_bisection_scoping_mode(
                self.context.game_id, on_done=self._on_scoping_mode_done
            )

    def _on_scoping_mode_done(self) -> None:
        """Called when user finishes scoping mode in library and returns to wizard."""
        if not self.context:
            return
        if not self.bisector_engine:
            mode = getattr(self, "_pending_bisection_mode", "culprit")
            cands = getattr(self, "_pending_candidate_ids", None)
            self._present_pre_bisection(mode=mode, candidate_ids=cands)
            return

        def _refresh(engine: BisectorEngine, game_id: str) -> BisectorStepInfo:
            engine.refresh_scope_tags(game_id)
            return engine.get_current_step_info()

        self._advance_bisector(_refresh)

    def _on_proceed_from_scope_config(self, initial_conflict_check: bool = True) -> None:
        """Advance from Scope Configuration to Stage 2 candidate testing."""
        if not self.bisector_engine or not self.context:
            return
        self._initial_conflict_check = initial_conflict_check

        def _proceed(engine: BisectorEngine, gid: str) -> BisectorStepInfo:
            engine.set_initial_conflict_check(initial_conflict_check)
            return engine._prepare_stage_2_start(gid)

        self._advance_bisector(_proceed)

    def _on_apply_bisector_step(self) -> None:
        """Explicitly deploy the current bisection step's mod loadout to disk."""
        if not self.bisector_engine or not self.context or self._is_busy:
            return

        target_game_id = self.context.game_id
        target_engine = self.bisector_engine
        target_sm = self.session_manager
        target_mgr = self.manager
        op_gen = getattr(self, "_operation_generation", 0)

        self._set_busy(True, lambda: translate("ui.troubleshooting.busy.applying_loadout"))

        def _bg_apply() -> BisectorStepInfo:
            return _run_checkpointed_bisection(
                target_sm,
                target_engine,
                target_mgr,
                target_game_id,
                lambda: target_engine.deploy_current_step(target_game_id),
            )

        def _on_apply_done(updated_step: BisectorStepInfo) -> None:
            TroubleshootingPane._finish_busy(self, op_gen)
            active_gid = getattr(self, "active_game_id", None)
            if (
                getattr(self, "_operation_generation", 0) != op_gen
                or (
                    active_gid is not None
                    and target_game_id is not None
                    and active_gid != target_game_id
                )
                or getattr(self, "bisector_engine", None) is not target_engine
            ):
                logger.debug("Discarding stale apply completion")
                return
            self._present_bisector_step(updated_step)
            if updated_step.is_deployed:
                self._show_toast(translate("ui.troubleshooting.toasts.loadout_applied"))
            elif updated_step.deployment_drifted:
                self._show_toast(translate("ui.troubleshooting.toasts.step_drifted"))
            else:
                failures = target_engine.deployer.last_failed_items
                error = "; ".join(str(exc) for _, exc in failures) or str(
                    target_engine.deployer.last_error
                )
                self._show_toast(translate("ui.troubleshooting.toasts.apply_failed", error=error))

        def _on_apply_error(err: Exception) -> None:
            TroubleshootingPane._finish_busy(self, op_gen)
            active_gid = getattr(self, "active_game_id", None)
            if (
                getattr(self, "_operation_generation", 0) != op_gen
                or (
                    active_gid is not None
                    and target_game_id is not None
                    and active_gid != target_game_id
                )
                or getattr(self, "bisector_engine", None) is not target_engine
            ):
                return
            logger.error("Failed to apply bisection loadout: %s", err, exc_info=True)
            self._show_toast(translate("ui.troubleshooting.toasts.apply_failed", error=str(err)))
            current_step = getattr(self, "_current_step_info", None)
            if current_step is not None:
                self._present_bisector_step(current_step)

        run_in_background(_bg_apply, on_success=_on_apply_done, on_error=_on_apply_error)

    def _on_skip_to_bisection(self, initial_conflict_check: bool | None = None) -> None:
        """Skip baseline verification phases directly to Stage 2 candidate bisection."""
        if not self.context or self._is_busy or getattr(self, "_checkpoint_unavailable", False):
            return
        if initial_conflict_check is not None:
            self._initial_conflict_check = initial_conflict_check

        target_ctx = self.context
        target_game_id = target_ctx.game_id
        target_sm = self.session_manager
        target_mgr = self.manager
        op_gen = getattr(self, "_operation_generation", 0)

        exclude_tiers = getattr(self, "_pending_exclude_tiers", None)
        depends_on = getattr(self, "_pending_depends_on", None)
        path_patterns = getattr(self, "_pending_path_patterns", None)
        filter_rules = getattr(self, "_pending_filter_rules", None)
        kwargs: dict[str, Any] = {"initial_conflict_check": self._initial_conflict_check}
        if exclude_tiers is not None:
            kwargs["exclude_tiers"] = exclude_tiers
        if depends_on is not None:
            kwargs["depends_on"] = depends_on
        if path_patterns is not None:
            kwargs["path_patterns"] = path_patterns
        if filter_rules is not None:
            kwargs["filter_rules"] = filter_rules

        target_engine = self.bisector_engine
        engine = target_engine or self.engine.create_bisector(target_ctx, **kwargs)
        self._set_busy(True, lambda: translate("ui.troubleshooting.busy.partitioning_candidates"))

        def _bg_skip() -> BisectorStepInfo:
            return _run_checkpointed_bisection(
                target_sm,
                engine,
                target_mgr,
                target_game_id,
                lambda: engine.skip_to_bisection(target_game_id, **kwargs),
                starting=True,
            )

        def _on_skip_done(next_step_info: BisectorStepInfo) -> None:
            TroubleshootingPane._finish_busy(self, op_gen)
            active_gid = getattr(self, "active_game_id", None)
            if (
                getattr(self, "_operation_generation", 0) != op_gen
                or (
                    active_gid is not None
                    and target_game_id is not None
                    and active_gid != target_game_id
                )
                or getattr(self, "bisector_engine", None) is not target_engine
            ):
                return
            self.bisector_engine = engine
            self._update_revert_button()
            self._present_bisector_step(next_step_info)

        def _on_skip_error(err: Exception) -> None:
            TroubleshootingPane._finish_busy(self, op_gen)
            active_gid = getattr(self, "active_game_id", None)
            if (
                getattr(self, "_operation_generation", 0) != op_gen
                or (
                    active_gid is not None
                    and target_game_id is not None
                    and active_gid != target_game_id
                )
                or getattr(self, "bisector_engine", None) is not target_engine
            ):
                return
            logger.error("Error skipping to bisection: %s", err)
            self._update_revert_button()
            self._show_toast(translate("ui.troubleshooting.toasts.skip_failed", error=str(err)))

        run_in_background(_bg_skip, on_success=_on_skip_done, on_error=_on_skip_error)

    def _on_bisector_outcome(self, crashed: bool) -> None:
        """Record user test outcome and advance the bisection state machine."""
        self._advance_bisector(lambda engine, gid: engine.record_outcome(gid, crashed=crashed))

    def _advance_bisector(
        self, operation: Callable[[BisectorEngine, str], BisectorStepInfo]
    ) -> None:
        if not self.bisector_engine or not self.context or self._is_busy:
            return

        target_game_id = self.context.game_id
        target_engine = self.bisector_engine
        target_sm = self.session_manager
        target_mgr = self.manager
        op_gen = self._operation_generation

        self._set_busy(True, lambda: translate("ui.troubleshooting.busy.calculating_loadout"))

        def _bg_outcome() -> BisectorStepInfo:
            return _run_checkpointed_bisection(
                target_sm,
                target_engine,
                target_mgr,
                target_game_id,
                lambda: operation(target_engine, target_game_id),
            )

        def _on_outcome_done(next_step_info: BisectorStepInfo) -> None:
            TroubleshootingPane._finish_busy(self, op_gen)
            active_gid = getattr(self, "active_game_id", None)
            if (
                getattr(self, "_operation_generation", 0) != op_gen
                or (
                    active_gid is not None
                    and target_game_id is not None
                    and active_gid != target_game_id
                )
                or getattr(self, "bisector_engine", None) is not target_engine
            ):
                return
            self._present_bisector_step(next_step_info)

        def _on_outcome_error(err: Exception) -> None:
            TroubleshootingPane._finish_busy(self, op_gen)
            active_gid = getattr(self, "active_game_id", None)
            if (
                getattr(self, "_operation_generation", 0) != op_gen
                or (
                    active_gid is not None
                    and target_game_id is not None
                    and active_gid != target_game_id
                )
                or getattr(self, "bisector_engine", None) is not target_engine
            ):
                return
            logger.error("Error processing bisection outcome: %s", err)
            self._show_toast(translate("ui.troubleshooting.toasts.update_failed", error=str(err)))

        run_in_background(_bg_outcome, on_success=_on_outcome_done, on_error=_on_outcome_error)

    def _execute_resolution_action(self, action: ResolutionAction) -> None:
        """Handle executing a suggested remediation action."""
        if not self.context:
            return

        act_type = action.action_type

        if act_type == ResolutionActionType.NAVIGATE_VIEW:
            # Resolution buttons run on the GTK main loop. Navigation needs no worker.
            result = self.engine.execute_resolution_action(action, self.context)
            if not result["success"]:
                self._show_toast(
                    translate("ui.troubleshooting.toasts.action_error", error=result["error"])
                )
                return

            target = result["navigate_to"]
            stack = getattr(self.parent_window, "stack", None)
            if stack is None or stack.get_child_by_name(target) is None:
                logger.warning("Troubleshooting navigation destination is unavailable: %r", target)
                self._show_toast(translate("ui.troubleshooting.toasts.action_error", error=target))
            elif target == "list":
                self._return_to_mod_list()
            elif target == "game_logs":
                self._open_game_log_parser()
            elif target == "deployment_health" and hasattr(
                self.parent_window, "open_deployment_health"
            ):
                self.parent_window.open_deployment_health()
            else:
                stack.set_visible_child_name(target)
            return

        if act_type == ResolutionActionType.OPEN_URL and action.url:
            open_url(action.url)
            self._show_toast(translate("ui.troubleshooting.toasts.opened_url", url=action.url))
            return

        if act_type == ResolutionActionType.RESTORE_SNAPSHOT:
            self._revert_and_exit()
            return

        if act_type in (
            ResolutionActionType.CAPTURE_SNAPSHOT,
            "capture_snapshot",
            "create_snapshot",
        ):
            if self.session_manager and self.manager:
                self._set_busy(
                    True, lambda: translate("ui.troubleshooting.busy.capturing_snapshot")
                )
                target_sm = self.session_manager
                target_mgr = self.manager
                target_gid = self.active_game_id
                op_gen = getattr(self, "_operation_generation", 0)

                def _bg_snap() -> Any:
                    return target_sm.capture_session_snapshot(target_mgr)

                def _on_snap_done(_: Any) -> None:
                    TroubleshootingPane._finish_busy(self, op_gen)
                    active_gid = getattr(self, "active_game_id", None)
                    if getattr(self, "_operation_generation", 0) != op_gen or (
                        active_gid is not None
                        and target_gid is not None
                        and active_gid != target_gid
                    ):
                        return
                    self._update_revert_button()
                    self._show_toast(translate("ui.troubleshooting.toasts.snapshot_captured"))

                def _on_snap_error(err: Exception) -> None:
                    TroubleshootingPane._finish_busy(self, op_gen)
                    logger.error("Failed capturing snapshot: %s", err)

                run_in_background(_bg_snap, on_success=_on_snap_done, on_error=_on_snap_error)
            return

        if act_type == ResolutionActionType.PARSE_LOGS:
            TroubleshootingPane._exit_without_revert(self, open_logs=True)
            return

        if (
            act_type == ResolutionActionType.CUSTOM
            and action.payload.get("action") == "start_conflict_bisection"
        ):
            cands = action.payload.get("conflict_package", {}).get("mod_uids", [])
            saved_ctx = self.context
            saved_cfg = getattr(self, "config", None)
            saved_gid = getattr(self, "active_game_id", None) or (
                saved_ctx.game_id if saved_ctx else None
            )
            self.bisector_engine = None
            self._current_step_info = None
            if hasattr(self, "_hide_banner"):
                self._hide_banner()
            if hasattr(self, "btn_back") and hasattr(self.btn_back, "set_sensitive"):
                self.btn_back.set_sensitive(False)
            if hasattr(self, "progress_bar") and hasattr(self.progress_bar, "set_active_stage"):
                self.progress_bar.set_active_stage(0)
            self.context = saved_ctx
            self.config = saved_cfg
            self.active_game_id = saved_gid
            self._start_bisection_flow(mode="conflict", candidate_ids=cands)
            return

        if act_type == ResolutionActionType.LAUNCH_TOOL:
            tool_id = str(action.target or action.payload.get("tool_id", ""))
            target_context = self.context
            if target_context is None:
                self._show_toast(
                    translate("ui.troubleshooting.toasts.tool_not_registered", tool_id=tool_id)
                )
                return
            operation_generation = self._operation_generation

            def _bg_launch() -> dict[str, Any]:
                return self.engine.execute_resolution_action(action, target_context)

            def _on_launch_error(err: Exception | str) -> None:
                if (
                    self.context is target_context
                    and self._operation_generation == operation_generation
                ):
                    self._show_toast(
                        translate("ui.troubleshooting.toasts.tool_launch_failed", error=str(err))
                    )

            def _on_launch_result(result: dict[str, Any]) -> None:
                if (
                    self.context is not target_context
                    or self._operation_generation != operation_generation
                ):
                    return
                if result.get("success"):
                    self._show_toast(
                        translate(
                            "ui.troubleshooting.toasts.launched_tool", name=result["tool_name"]
                        )
                    )
                elif result.get("unregistered_tool") and action.url:
                    open_url(action.url)
                    self._show_toast(
                        translate(
                            "ui.troubleshooting.toasts.opened_unregistered",
                            url=action.url,
                            tool_id=tool_id,
                        )
                    )
                else:
                    _on_launch_error(result.get("error", ""))

            run_in_background(_bg_launch, on_success=_on_launch_result, on_error=_on_launch_error)
            return

        target_ctx = self.context
        target_sm = self.session_manager
        target_gid = target_sm.game_id or self.active_game_id
        target_engine = self.bisector_engine
        target_mgr = self.manager
        op_gen = getattr(self, "_operation_generation", 0)
        target_mod_uid = action.target or action.payload.get("mod_uid")

        self._set_busy(
            True,
            lambda: translate("ui.troubleshooting.busy.executing_action", action=action.label),
        )

        def _bg_action() -> dict[str, Any]:
            assert target_ctx
            if target_engine is not None and act_type in (
                ResolutionActionType.DISABLE_MOD,
                ResolutionActionType.REINSTALL_MOD,
                ResolutionActionType.UPDATE_MOD,
            ):
                target_sm.require_snapshot(target_ctx.game_id, target_mgr, capture=False)
            result = self.engine.execute_resolution_action(action, target_ctx)
            if target_gid and result.get("success") and not target_sm.state.get("restore_pending"):
                clear_troubleshooting_session(target_gid, session=target_sm)
            return result

        def _on_action_done(res: dict[str, Any]) -> None:
            TroubleshootingPane._finish_busy(self, op_gen)
            active_gid = getattr(self, "active_game_id", None)
            if getattr(self, "_operation_generation", 0) != op_gen or (
                active_gid is not None and target_gid is not None and active_gid != target_gid
            ):
                return
            self._update_revert_button()
            if res.get("success"):
                msg = res.get(
                    "message",
                    translate("ui.troubleshooting.messages.action_applied", action=action.label),
                )
                self._show_toast(msg)
                # Return to the Mod Library, focus the affected mod, and reset troubleshooting state
                self.reset_view_state()
                self._return_to_mod_list(target_mod_uid=target_mod_uid)
            else:
                err = res.get("error", translate("ui.troubleshooting.messages.action_failed"))
                self._show_toast(
                    translate("ui.troubleshooting.toasts.action_error", error=str(err))
                )

        def _on_action_error(err: Exception) -> None:
            TroubleshootingPane._finish_busy(self, op_gen)
            active_gid = getattr(self, "active_game_id", None)
            if getattr(self, "_operation_generation", 0) != op_gen or (
                active_gid is not None and target_gid is not None and active_gid != target_gid
            ):
                return
            logger.error("Failed executing resolution action: %s", err)
            self._show_toast(translate("ui.troubleshooting.toasts.action_failed", error=str(err)))

        run_in_background(_bg_action, on_success=_on_action_done, on_error=_on_action_error)

    def _on_bisector_step_back(self) -> None:
        """Roll back to previous bisection step and re-apply its mod configuration."""
        if not self.bisector_engine or not self.context:
            return

        target_game_id = self.context.game_id
        target_engine = self.bisector_engine
        target_sm = self.session_manager
        target_mgr = self.manager
        op_gen = getattr(self, "_operation_generation", 0)

        self._set_busy(True, lambda: translate("ui.troubleshooting.busy.returning_previous_step"))

        def _bg_step_back() -> BisectorStepInfo:
            return _run_checkpointed_bisection(
                target_sm,
                target_engine,
                target_mgr,
                target_game_id,
                lambda: target_engine.step_back(target_game_id),
            )

        def _on_back_done(prev_step_info: BisectorStepInfo) -> None:
            TroubleshootingPane._finish_busy(self, op_gen)
            active_gid = getattr(self, "active_game_id", None)
            if (
                getattr(self, "_operation_generation", 0) != op_gen
                or (
                    active_gid is not None
                    and target_game_id is not None
                    and active_gid != target_game_id
                )
                or getattr(self, "bisector_engine", None) is not target_engine
            ):
                return
            self._present_bisector_step(prev_step_info)
            self._show_toast(
                translate(
                    "ui.troubleshooting.toasts.returned_step",
                    step=prev_step_info.step_number,
                )
            )

        def _on_back_error(err: Exception) -> None:
            TroubleshootingPane._finish_busy(self, op_gen)
            active_gid = getattr(self, "active_game_id", None)
            if (
                getattr(self, "_operation_generation", 0) != op_gen
                or (
                    active_gid is not None
                    and target_game_id is not None
                    and active_gid != target_game_id
                )
                or getattr(self, "bisector_engine", None) is not target_engine
            ):
                return
            logger.error("Failed rolling back bisection step: %s", err, exc_info=True)
            self._show_toast(translate("ui.troubleshooting.toasts.rollback_failed", error=str(err)))

        run_in_background(_bg_step_back, on_success=_on_back_done, on_error=_on_back_error)

    def _on_back_clicked(self, *_: Any) -> None:
        """Handle back button: pop previous step and re-render."""
        if getattr(self, "_is_busy", False):
            return
        if self.bisector_engine and self.bisector_engine.can_step_back():
            self._on_bisector_step_back()
            return

        if self.bisector_engine or self.session_manager.snapshot is not None:
            self._restore_before_navigation(reset=False)
            return

        if isinstance(self.step_container.get_first_child(), DiagnosticProgressView):
            current_step = self.session_manager.get_current_step()
            if current_step == "__preflight__":
                self._show_preflight_prompt()
                return
            step = self.config.steps.get(current_step) if self.config and current_step else None
            if step and step.type == TroubleshootNodeType.QUESTION:
                self._navigate_to_step(step.id)
                return

        self._pop_and_navigate_back()

    def _pop_and_navigate_back(self) -> None:
        """Pop previous step and navigate back."""
        prev_step = self.session_manager.pop_step()
        # Skip any non-interactive intermediate steps if present
        while (
            prev_step
            and prev_step != "__preflight__"
            and self.config
            and self.config.steps.get(prev_step)
            and self.config.steps[prev_step].type
            not in (
                TroubleshootNodeType.QUESTION,
                TroubleshootNodeType.BISECTOR,
                TroubleshootNodeType.RESOLUTION,
            )
            and self.session_manager.can_go_back()
        ):
            prev_step = self.session_manager.pop_step()

        if prev_step == "__preflight__":
            self._show_preflight_prompt()
        elif (
            prev_step
            and prev_step == self.session_manager.state.get("bisection_step_id")
            and self._current_step_info
            and self._current_step_info.is_terminal
        ):
            self._render_terminal_step(self._current_step_info)
        elif prev_step:
            self._navigate_to_step(prev_step)
        else:
            target_gid = self.active_game_id
            target_sm = self.session_manager
            if target_gid:
                run_in_background(
                    lambda: clear_troubleshooting_session(target_gid, session=target_sm)
                )
        self.btn_back.set_sensitive(self.session_manager.can_go_back())

    def _confirm_active_bisection_abort(self, *, on_confirm: Callable[[], None]) -> None:
        """Prompt for confirmation before aborting an active bisection or snapshot."""
        heading = translate("ui.troubleshooting.header.reset_tooltip")
        body = translate("ui.troubleshooting.header.revert_tooltip")
        dialog = Adw.AlertDialog.new(heading, body)
        dialog.add_response("cancel", translate("ui.common.cancel"))
        dialog.add_response("abort", translate("ui.main_window.bisection_restore.restore_initial"))
        dialog.set_response_appearance("abort", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        op_gen = self._operation_generation

        def _on_response(_dlg: Any, response: str) -> None:
            if (
                response == "abort"
                and self._operation_generation == op_gen
                and not getattr(self, "_is_busy", False)
            ):
                on_confirm()

        dialog.connect("response", _on_response)
        root = self.get_root() if hasattr(self, "get_root") else None
        parent = (
            root
            if isinstance(root, Gtk.Window)
            else (
                getattr(self, "parent_window", None)
                if isinstance(getattr(self, "parent_window", None), Gtk.Window)
                else None
            )
        )
        dialog.present(parent)

    def _on_reset_clicked(self, *_: Any) -> None:
        """Restart troubleshooting session, confirming when bisection/snapshot is active."""
        if getattr(self, "_is_busy", False):
            return
        ctx = getattr(self, "context", None)
        target_gid = getattr(self, "active_game_id", None) or (
            getattr(ctx, "game_id", None) if ctx is not None else None
        )
        if self.bisector_engine or (
            getattr(self, "session_manager", None) and self.session_manager.snapshot is not None
        ):
            TroubleshootingPane._confirm_active_bisection_abort(
                self,
                on_confirm=lambda: self._restore_before_navigation(reset=True),
            )
            return

        target_sm = self.session_manager
        op_gen = self._operation_generation

        def _on_cleared(_: Any) -> None:
            TroubleshootingPane._finish_busy(self, op_gen)
            if self._operation_generation != op_gen or self.session_manager is not target_sm:
                return
            if target_gid:
                self.load_for_active_game(target_gid, force=True)

        def _on_error(err: Exception) -> None:
            TroubleshootingPane._finish_busy(self, op_gen)
            if self._operation_generation == op_gen:
                self._show_toast(
                    translate("ui.troubleshooting.toasts.action_failed", error=str(err))
                )

        self.bisector_engine = None
        self.context = None
        self._current_step_info = None
        if hasattr(self, "_hide_banner"):
            self._hide_banner()
        if getattr(self, "session_manager", None):
            self.session_manager.end_session(restore=False)
        if target_gid:
            self._set_busy(True, lambda: translate("ui.troubleshooting.header.title"))
            run_in_background(
                lambda: clear_troubleshooting_session(target_gid, session=target_sm),
                on_success=_on_cleared,
                on_error=_on_error,
            )
        else:
            self.reset_view_state()

    def _restore_before_navigation(self, *, reset: bool) -> None:
        """Keep recovery material until restoration has been confirmed."""
        self._set_busy(True, lambda: translate("ui.troubleshooting.busy.aborting_bisection"))
        target_engine = self.bisector_engine
        target_sm = self.session_manager
        target_mgr = self.manager
        target_gid = self.context.game_id if self.context else self.active_game_id
        target_ctx = self.context
        active_gid = self.active_game_id
        op_gen = self._operation_generation
        target_sm.state["restore_pending"] = True

        def _bg_restore() -> RestoreResult:
            return _restore_checkpoint(target_sm, target_engine, target_mgr, target_gid)

        def _is_current() -> bool:
            return (
                self._operation_generation == op_gen
                and self.active_game_id == active_gid
                and self.context is target_ctx
                and self.bisector_engine is target_engine
                and self.session_manager is target_sm
            )

        def _on_done(result: RestoreResult) -> None:
            TroubleshootingPane._finish_busy(self, op_gen)
            if not _is_current():
                return
            if result.error_count:
                self._show_toast(_format_restore_error_toast(result))
                self._update_revert_button()
                return
            self.bisector_engine = None
            self._hide_banner()
            if reset:
                self.context = None
                self._current_step_info = None
                target_sm.end_session(restore=False)
                if target_gid:
                    self.load_for_active_game(target_gid, force=True)
            else:
                self._pop_and_navigate_back()

        def _on_error(err: Exception) -> None:
            TroubleshootingPane._finish_busy(self, op_gen)
            if not _is_current():
                return
            logger.error("Failed restoring before troubleshooting navigation: %s", err)
            self._show_toast(translate("ui.troubleshooting.toasts.restore_failed", error=str(err)))
            self._update_revert_button()

        run_in_background(_bg_restore, on_success=_on_done, on_error=_on_error)

    def _update_revert_button(self) -> None:
        """Update header exit button based on whether a snapshot has been captured."""
        has_snapshot = bool(
            self.bisector_engine
            or (self.session_manager and self.session_manager.snapshot is not None)
        )
        if has_snapshot:
            icon_name = icons.RESTORE_SNAPSHOT
            label = translate("ui.troubleshooting.header.revert_tooltip")
        else:
            icon_name = icons.EXIT_SESSION
            label = translate("ui.troubleshooting.header.exit_tooltip")
        child = self.btn_revert.get_child()
        if isinstance(child, Gtk.Image):
            child.set_from_icon_name(icon_name)
        self.btn_revert.set_tooltip_text(label)
        self.btn_revert.update_property([Gtk.AccessibleProperty.LABEL], [label])

    def _on_revert_clicked(self, *_: Any) -> None:
        """User clicked header exit or 'Revert & Exit' button."""
        if getattr(self, "_is_busy", False):
            return
        if self.bisector_engine or (
            self.session_manager and self.session_manager.snapshot is not None
        ):
            self._revert_and_exit()
        else:
            self._exit_without_revert()

    def _exit_without_revert(self, *, open_logs: bool = False) -> None:
        """Dismiss the wizard, preserving any pending recovery when opening game logs."""
        target_sm = self.session_manager
        target_gid = self.active_game_id or target_sm.game_id
        op_gen = self._operation_generation

        def _leave() -> None:
            self.reset_view_state()
            if open_logs:
                self._open_game_log_parser()
                self._show_toast(translate("ui.troubleshooting.toasts.switched_logs"))
            else:
                self._return_to_mod_list()

        if target_sm.state.get("restore_pending") or not target_gid:
            _leave()
            return

        def _on_cleared(_: Any) -> None:
            TroubleshootingPane._finish_busy(self, op_gen)
            if self._operation_generation == op_gen and self.session_manager is target_sm:
                _leave()

        def _on_error(err: Exception) -> None:
            TroubleshootingPane._finish_busy(self, op_gen)
            if self._operation_generation == op_gen:
                self._show_toast(
                    translate("ui.troubleshooting.toasts.action_failed", error=str(err))
                )

        self._set_busy(True)
        run_in_background(
            lambda: clear_troubleshooting_session(target_gid, session=target_sm),
            on_success=_on_cleared,
            on_error=_on_error,
        )

    def _revert_and_exit(self) -> None:
        """Restore initial mod loadout and exit wizard."""
        if self.bisector_engine is None and self.session_manager.snapshot is None:
            self._exit_without_revert()
            return
        self._set_busy(True, lambda: translate("ui.troubleshooting.busy.restoring_loadout"))
        target_engine = self.bisector_engine
        target_sm = self.session_manager
        target_mgr = self.manager
        target_gid = self.context.game_id if self.context else self.active_game_id
        op_gen = getattr(self, "_operation_generation", 0)
        target_sm.state["restore_pending"] = True

        def _bg_revert() -> RestoreResult:
            return _restore_checkpoint(target_sm, target_engine, target_mgr, target_gid)

        def _on_revert_done(result: RestoreResult) -> None:
            TroubleshootingPane._finish_busy(self, op_gen)
            active_gid = getattr(self, "active_game_id", None)
            if getattr(self, "_operation_generation", 0) != op_gen or (
                active_gid is not None and target_gid is not None and active_gid != target_gid
            ):
                return
            if result.error_count:
                self._show_toast(_format_restore_error_toast(result))
                self._update_revert_button()
                return

            self.bisector_engine = None
            self._hide_banner()
            self._show_toast(translate("ui.troubleshooting.toasts.restored_success"))
            self.reset_view_state()
            self._return_to_mod_list()

        def _on_revert_error(err: Exception) -> None:
            TroubleshootingPane._finish_busy(self, op_gen)
            active_gid = getattr(self, "active_game_id", None)
            if getattr(self, "_operation_generation", 0) != op_gen or (
                active_gid is not None and target_gid is not None and active_gid != target_gid
            ):
                return
            logger.error("Failed restoring snapshot: %s", err)
            self._show_toast(translate("ui.troubleshooting.toasts.restore_failed", error=str(err)))
            self._update_revert_button()

        run_in_background(_bg_revert, on_success=_on_revert_done, on_error=_on_revert_error)

    def _on_launch_game(self, target_id: str | None = None) -> None:
        """Launch the current game for testing with unified UI feedback."""
        if hasattr(self.parent_window, "game_launcher") and self.parent_window.game_launcher:
            try:
                if target_id is not None:
                    self.parent_window.game_launcher.launch_game(
                        self.active_game_id, target_id=target_id
                    )
                else:
                    self.parent_window.game_launcher.launch_game(self.active_game_id)
                return
            except Exception as e:
                logger.error("Error launching game from troubleshooting via game_launcher: %s", e)
        if hasattr(self.parent_window, "on_launch_game_clicked"):
            try:
                self.parent_window.on_launch_game_clicked()
                return
            except Exception as e:
                logger.error(
                    "Error launching game from troubleshooting via on_launch_game_clicked: %s", e
                )
        if hasattr(self.parent_window, "on_play_clicked"):
            try:
                self.parent_window.on_play_clicked()
                return
            except Exception as e:
                logger.error("Error launching game from troubleshooting via on_play_clicked: %s", e)

    def _open_game_log_parser(self) -> None:
        """Switch view stack to Game Log Parser and synchronize sidebar selection."""
        if hasattr(self.parent_window, "_on_open_game_log_parser"):
            self.parent_window._on_open_game_log_parser()
        elif hasattr(self.parent_window, "stack") and self.parent_window.stack:
            self.parent_window.stack.set_visible_child_name("game_logs")
            if hasattr(self.parent_window, "game_log_parser_pane"):
                self.parent_window.game_log_parser_pane.load_logs()

    def _return_to_mod_list(self, target_mod_uid: str | None = None) -> None:
        """Switch view stack back to main mod library view and synchronize sidebar selection."""
        if hasattr(self.parent_window, "refresh_mods"):
            try:
                self.parent_window.refresh_mods(immediate=True)
            except Exception as e:
                logger.error("Error refreshing mods after troubleshooting: %s", e)
        elif hasattr(self.parent_window, "load_mods_from_db"):
            try:
                self.parent_window.load_mods_from_db(immediate=True)
            except Exception as e:
                logger.error("Error reloading mods after troubleshooting: %s", e)

        if hasattr(self.parent_window, "navigation") and self.parent_window.navigation:
            self.parent_window.navigation.switch_to_mods()
        elif hasattr(self.parent_window, "nav_controller") and self.parent_window.nav_controller:
            self.parent_window.nav_controller.switch_to_mods()
        elif hasattr(self.parent_window, "stack") and self.parent_window.stack:
            self.parent_window.stack.set_visible_child_name("list")

        if target_mod_uid:
            self._select_mod_in_library(target_mod_uid)

    def _present_step_view(self, view: Gtk.Widget) -> None:
        """Place dynamic view into step container and reveal."""
        self._set_busy(False)
        self.spinner.stop()
        TroubleshootingPane._clear_step_container(self)

        self.step_container.append(view)
        self.stack.set_visible_child_name("step")

    def _show_loading(self, message: str) -> None:
        """Display the loading page with a spinner and status message."""
        self.loading_lbl.set_label(message)
        self.spinner.start()
        self.stack.set_visible_child_name("loading")

    def _finish_busy(self, operation_generation: int) -> None:
        """Release this operation's overlay without interrupting a newer operation."""
        owner = getattr(self, "_busy_generation", None)
        if owner == operation_generation or (
            owner is None and getattr(self, "_operation_generation", 0) == operation_generation
        ):
            self._set_busy(False)

    def _set_busy(self, busy: bool, message: str | Callable[[], str] = "") -> None:
        """Toggle in-place non-blocking busy state with localized spinner without page flashes."""
        self._is_busy = busy
        self._busy_translation = message if callable(message) else None
        if callable(message):
            message = message()
        self._busy_generation = self._operation_generation if busy else None
        self.btn_reset.set_sensitive(not busy)
        self.btn_revert.set_sensitive(not busy)
        self.btn_back.set_sensitive(
            not busy
            and (
                self.session_manager.can_go_back()
                or bool(self.bisector_engine and self.bisector_engine.can_step_back())
            )
        )
        if busy:
            self.busy_label.set_label(message)
            self.busy_spinner.start()
            self.busy_revealer.set_reveal_child(True)
            self.step_container.set_sensitive(False)
            current_child = self.step_container.get_first_child()
            if current_child and hasattr(current_child, "set_busy"):
                try:
                    current_child.set_busy(True, message)
                except Exception as e:
                    logger.debug("Error calling child set_busy: %s", e)
        else:
            self.busy_revealer.set_reveal_child(False)
            self.busy_spinner.stop()
            self.step_container.set_sensitive(True)
            current_child = self.step_container.get_first_child()
            if current_child and hasattr(current_child, "set_busy"):
                try:
                    current_child.set_busy(False)
                except Exception as e:
                    logger.debug("Error calling child set_busy: %s", e)
            pending = getattr(self, "_pending_game_switch", None)
            if pending is not None:
                self._pending_game_switch = None
                self._schedule_source(
                    GLib.idle_add, lambda: self.load_for_active_game(pending, force=True)
                )

    def _update_banner_status(self, text: str) -> None:
        """Update top sticky banner if available."""
        if (
            hasattr(self.parent_window, "troubleshoot_banner")
            and self.parent_window.troubleshoot_banner
        ):
            self.parent_window.troubleshoot_banner.show_session(text)

    def _hide_banner(self) -> None:
        """Hide top sticky banner if available."""
        if (
            hasattr(self.parent_window, "troubleshoot_banner")
            and self.parent_window.troubleshoot_banner
        ):
            self.parent_window.troubleshoot_banner.hide_session()

    def _show_toast(self, message: str) -> None:
        """Display Adwaita toast notification on parent window."""
        if hasattr(self.parent_window, "toast_overlay") and self.parent_window.toast_overlay:
            self.parent_window.toast_overlay.add_toast(make_plain_toast(message))
