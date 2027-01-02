import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from dunamodmanager.core.config import config
from dunamodmanager.core.events import (
    DependenciesUpdated,
    GamePluginsChanged,
    GameSelected,
    ModListUpdated,
    ModStatusChanged,
    ProfileActivated,
    event_bus,
)
from dunamodmanager.core.i18n import translate, translate_markup, translate_plural
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.dependency_graph.actions import GraphActionsHandler
from dunamodmanager.gui.dependency_graph.sandbox import (
    SandboxPreflightResult,
    SandboxPreflightStatus,
    check_webkit_sandbox,
)
from dunamodmanager.gui.dependency_graph.view import DependencyGraphView
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.markup import make_plain_toast, safe_markup, sanitize_display_text
from dunamodmanager.gui.utils.window_sizing import set_clamped_default_size
from dunamodmanager.gui.window.pane_lifecycle import dispose_detached_subtree

logger = logging.getLogger(__name__)


@dataclass
class _GraphOpenRequest:
    game_name: str
    mod_manager: ModManager
    focus_mod_uid: str | None
    parent_window: Any
    isolated_view: bool


class DependencyGraphWindow(Adw.Window):
    """Window displaying interactive mod dependency graph."""

    _instance: Any = None
    _sandbox_verified: bool = False
    _preflight_in_progress: bool = False
    _pending_request: _GraphOpenRequest | None = None
    _pending_cleanup: Callable[[], None] | None = None

    @classmethod
    def _take_pending_request(cls) -> _GraphOpenRequest | None:
        request, cls._pending_request = cls._pending_request, None
        cleanup, cls._pending_cleanup = cls._pending_cleanup, None
        if cleanup is not None:
            cleanup()
        if (
            request is not None
            and isinstance(request.parent_window, Gtk.Window)
            and request.parent_window not in Gtk.Window.get_toplevels()
        ):
            return None
        return request

    @classmethod
    def _queue_request(cls, request: _GraphOpenRequest) -> None:
        cls._take_pending_request()
        cls._pending_request = request
        parent = request.parent_window
        handlers: list[int] = []

        def _cancel(*_args: Any) -> bool:
            if cls._pending_request is request:
                cls._take_pending_request()
            return False

        def _game_selected(event: GameSelected) -> None:
            if event.game_id != request.game_name:
                _cancel()

        unsubscribe = event_bus.subscribe(GameSelected, _game_selected, dispatch_to_ui=True)
        if isinstance(parent, Gtk.Window):
            handlers.append(parent.connect("close-request", _cancel))
            handlers.append(parent.connect("destroy", _cancel))

        def _cleanup() -> None:
            unsubscribe()
            for handler in handlers:
                if parent.handler_is_connected(handler):
                    parent.disconnect(handler)

        cls._pending_cleanup = _cleanup

    @classmethod
    def _present_unavailable_dialog(cls, parent_window: Any, message: str) -> None:
        dialog = Adw.AlertDialog.new(translate("ui.dependency_graph.title"), message)
        dialog.add_response("close", translate("ui.common.close"))
        dialog.set_close_response("close")
        dialog.present(parent_window)

    @classmethod
    def _format_sandbox_error(cls, result: SandboxPreflightResult) -> str:
        if result.status is SandboxPreflightStatus.MISSING_TOOLS:
            return translate("ui.dependency_graph.sandbox_missing_tools", tools=result.detail)
        if result.status is SandboxPreflightStatus.STARTUP_FAILED:
            return translate("ui.dependency_graph.sandbox_blocked")
        return translate(
            "ui.dependency_graph.sandbox_check_failed",
            detail=result.detail or result.status.value,
        )

    @classmethod
    def _create_or_focus_window(
        cls,
        game_name: str,
        mod_manager: ModManager,
        focus_mod_uid: str | None = None,
        parent_window: Any = None,
        isolated_view: bool = False,
    ) -> Any:
        if cls._instance is not None:
            inst = cls._instance
            inst.game_name = game_name
            inst.manager = mod_manager
            inst.parent_window = parent_window
            if isinstance(parent_window, Gtk.Window):
                app = parent_window.get_application()
                if app is not None and inst.get_application() is None:
                    inst.set_application(app)
            inst.game_domain = get_game_domain(game_name)
            inst.sub_lbl.set_text(game_name)
            inst.sub_lbl.set_tooltip_text(game_name or None)
            inst.focus_mod_uid = focus_mod_uid
            inst._refresh_graph()
            if isolated_view and focus_mod_uid:
                inst.graph_view.set_isolated_view(True, focus_mod_uid)
            inst.present()
            return inst

        win = cls(
            game_name=game_name,
            mod_manager=mod_manager,
            focus_mod_uid=focus_mod_uid,
            parent_window=parent_window,
            isolated_view=isolated_view,
        )
        win.present()
        return win

    @classmethod
    def open(
        cls,
        game_name: str,
        mod_manager: ModManager,
        focus_mod_uid: str | None = None,
        parent_window: Any = None,
        isolated_view: bool = False,
    ) -> Any:
        """Open or focus the singleton DependencyGraphWindow instance."""
        if os.environ.get("DMM_DISABLE_DEPENDENCY_GRAPH") == "1":
            cls._present_unavailable_dialog(
                parent_window,
                translate("ui.dependency_graph.runtime_unavailable"),
            )
            return None

        if (
            cls._instance is not None
            or cls._sandbox_verified
            or os.environ.get("WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS") == "1"
        ):
            return cls._create_or_focus_window(
                game_name=game_name,
                mod_manager=mod_manager,
                focus_mod_uid=focus_mod_uid,
                parent_window=parent_window,
                isolated_view=isolated_view,
            )

        cls._queue_request(
            _GraphOpenRequest(game_name, mod_manager, focus_mod_uid, parent_window, isolated_view)
        )
        if cls._preflight_in_progress:
            return None

        cls._preflight_in_progress = True

        def _on_success(result: SandboxPreflightResult) -> None:
            cls._preflight_in_progress = False
            request = cls._take_pending_request()
            if request is None:
                return
            if result.is_available:
                cls._sandbox_verified = True
                cls._create_or_focus_window(
                    game_name=request.game_name,
                    mod_manager=request.mod_manager,
                    focus_mod_uid=request.focus_mod_uid,
                    parent_window=request.parent_window,
                    isolated_view=request.isolated_view,
                )
                return
            logger.warning(
                "WebKit sandbox preflight failed (%s): %s",
                result.status.value,
                result.detail,
            )
            cls._present_unavailable_dialog(
                request.parent_window, cls._format_sandbox_error(result)
            )

        def _on_error(exc: Exception) -> None:
            cls._preflight_in_progress = False
            request = cls._take_pending_request()
            if request is None:
                return
            logger.warning("WebKit sandbox preflight raised unexpectedly: %s", exc)
            cls._present_unavailable_dialog(
                request.parent_window,
                translate("ui.dependency_graph.sandbox_check_failed", detail=str(exc)),
            )

        run_in_background(check_webkit_sandbox, _on_success, _on_error)
        return None

    def __init__(
        self,
        game_name: str,
        mod_manager: ModManager,
        focus_mod_uid: str | None = None,
        parent_window: Any = None,
        isolated_view: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        DependencyGraphWindow._instance = self
        self._closed: bool = False
        self._refresh_generation = 0
        self._refresh_task: Any = None
        self._sync_in_progress = False
        self._close_request_handler_id: int = self.connect("close-request", self._on_window_close)
        self._destroy_handler_id: int = self.connect("destroy", self._on_window_close)

        self.game_name = game_name
        self.manager = mod_manager
        self.focus_mod_uid = focus_mod_uid
        self.parent_window = parent_window
        if isinstance(parent_window, Gtk.Window):
            app = parent_window.get_application()
            if app is not None:
                self.set_application(app)
        self.isolated_view = isolated_view
        self.game_domain = get_game_domain(game_name)

        self.actions = GraphActionsHandler(self)

        self.set_title(translate("ui.dependency_graph.title"))
        set_clamped_default_size(
            self,
            1000,
            680,
            parent=parent_window if isinstance(parent_window, Gtk.Window) else None,
            min_width=640,
            min_height=480,
        )
        self.set_size_request(640, 480)
        key_controller = Gtk.EventControllerKey()
        key_controller.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        key_controller.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key_controller)
        self._key_controller: Gtk.EventControllerKey | None = key_controller

        # Toast Overlay wrapper
        self.toast_overlay = Adw.ToastOverlay()
        self.set_content(self.toast_overlay)

        main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.toast_overlay.set_child(main_box)

        # Header Bar
        header = Adw.HeaderBar()
        header.set_show_start_title_buttons(False)
        header.set_show_end_title_buttons(True)
        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        title_lbl = Gtk.Label(label=translate("ui.dependency_graph.title"))
        title_lbl.add_css_class("heading")
        title_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self.sub_lbl = Gtk.Label(label=game_name)
        self.sub_lbl.add_css_class("caption")
        self.sub_lbl.add_css_class("dim-label")
        self.sub_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self.sub_lbl.set_tooltip_text(game_name or None)
        title_box.append(title_lbl)
        title_box.append(self.sub_lbl)
        header.set_title_widget(title_box)

        # Search Entry
        self.search_entry = Gtk.SearchEntry()
        self.search_entry.set_placeholder_text(translate("ui.dependency_graph.search_placeholder"))
        self.search_entry.set_size_request(240, -1)
        self.search_entry.connect("search-changed", self._on_search_changed)
        self.search_entry.connect("activate", self._on_search_activate)
        header.pack_start(self.search_entry)

        # Sync All Requirements button
        self.sync_all_btn = icons.create_symbolic_button(
            icons.SYNC_REQUIREMENTS,
            tooltip_text=translate("ui.dependency_graph.sync_tooltip"),
        )
        self.sync_all_btn.connect("clicked", self._on_sync_all_clicked)
        header.pack_start(self.sync_all_btn)

        # Zoom controls in header
        zoom_in_btn = icons.create_symbolic_button(
            icons.ZOOM_IN, tooltip_text=translate("ui.dependency_graph.zoom_in")
        )
        zoom_in_btn.connect(
            "clicked", lambda _: self.graph_view.zoom_in() if self.graph_view is not None else None
        )
        header.pack_end(zoom_in_btn)

        zoom_out_btn = icons.create_symbolic_button(
            icons.ZOOM_OUT, tooltip_text=translate("ui.dependency_graph.zoom_out")
        )
        zoom_out_btn.connect(
            "clicked", lambda _: self.graph_view.zoom_out() if self.graph_view is not None else None
        )
        header.pack_end(zoom_out_btn)

        reset_btn = icons.create_symbolic_button(
            icons.FIT_GRAPH, tooltip_text=translate("ui.dependency_graph.reset_view")
        )
        reset_btn.connect(
            "clicked",
            lambda _: self.graph_view.reset_view() if self.graph_view is not None else None,
        )
        header.pack_end(reset_btn)

        main_box.append(header)

        # WebKit WebGL Graph View
        self.graph_view = DependencyGraphView()
        self.graph_view.on_node_selected = self._on_node_selected
        self.graph_view.on_focus_dmm = self.actions.focus_dmm
        self.graph_view.on_toggle_ignore = self.actions.toggle_ignore
        self.graph_view.on_toggle_optional = self.actions.toggle_optional
        self.graph_view.on_edit_dependency = self.actions.edit_dependency_dialog
        self.graph_view.on_add_dependencies = self.actions.add_dependencies_dialog
        self.graph_view.on_connect_to_other = self.actions.add_dependencies_dialog
        self.graph_view.on_toggle_core = self.actions.toggle_core
        self.graph_view.on_toggle_utility = self.actions.toggle_utility
        self.graph_view.on_metrics_updated = self._on_metrics_updated
        self.graph_view.on_connect_two_nodes = self.actions.connect_two_nodes
        self.graph_view.on_connect_nodes = self.actions.connect_nodes
        self.graph_view.on_multi_nodes_selected = self._on_multi_nodes_selected
        self.graph_view.on_isolated_view_changed = self._on_graph_isolated_view_changed
        self.graph_view.on_toggle_isolated = self.actions.toggle_isolated_view
        self.graph_overlay = Gtk.Overlay()
        self.graph_overlay.set_vexpand(True)
        self.graph_overlay.set_hexpand(True)
        self.graph_overlay.set_child(self.graph_view)

        # Loading overlay box
        self.loading_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.loading_box.set_valign(Gtk.Align.CENTER)
        self.loading_box.set_halign(Gtk.Align.CENTER)
        self.loading_box.add_css_class("card")
        self.loading_box.set_margin_start(24)
        self.loading_box.set_margin_end(24)
        self.loading_box.set_margin_top(24)
        self.loading_box.set_margin_bottom(24)

        self.loading_spinner = Gtk.Spinner()
        self.loading_spinner.set_size_request(32, 32)
        self.loading_box.append(self.loading_spinner)

        self.loading_label = Gtk.Label(label=translate("ui.dependency_graph.loading"))
        self.loading_label.add_css_class("heading")
        self.loading_box.append(self.loading_label)

        self.graph_overlay.add_overlay(self.loading_box)

        # Floating Collapsible Legend (Docked bottom-right of graph overlay)
        self.legend_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.legend_card.add_css_class("card")
        self.legend_card.set_halign(Gtk.Align.END)
        self.legend_card.set_valign(Gtk.Align.END)
        self.legend_card.set_margin_end(16)
        self.legend_card.set_margin_bottom(16)

        self.legend_expander = Gtk.Expander(label=translate("ui.dependency_graph.legend_title"))
        self.legend_expander.set_expanded(True)
        self.legend_expander.set_margin_start(12)
        self.legend_expander.set_margin_end(12)
        self.legend_expander.set_margin_top(8)
        self.legend_expander.set_margin_bottom(8)

        legend_content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=20)
        legend_content.set_margin_top(6)
        legend_content.set_margin_bottom(6)

        col_nodes = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        col_edges = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)

        def _add_legend(col: Gtk.Box, text: str, color_hex: str, symbol: str = "●") -> None:
            item = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            dot = Gtk.Label(label=symbol)
            dot.set_markup(
                safe_markup(
                    "<span foreground='{color}' font_weight='bold'>{symbol}</span>",
                    color=color_hex,
                    symbol=symbol,
                )
            )
            lbl = Gtk.Label(label=text)
            lbl.set_halign(Gtk.Align.START)
            item.append(dot)
            item.append(lbl)
            col.append(item)

        _add_legend(col_nodes, translate("ui.dependency_graph.legend_core_engine"), "#a855f7")
        _add_legend(col_nodes, translate("ui.dependency_graph.legend_shared_utility"), "#06b6d4")
        _add_legend(
            col_nodes, translate("ui.dependency_graph.legend_enabled"), "#26a269", symbol="●"
        )
        _add_legend(
            col_nodes, translate("ui.dependency_graph.legend_disabled"), "#77767b", symbol="◌"
        )
        _add_legend(col_nodes, translate("ui.dependency_graph.legend_missing_required"), "#e01b24")
        _add_legend(col_nodes, translate("ui.dependency_graph.legend_missing_optional"), "#deddda")
        _add_legend(col_nodes, translate("ui.dependency_graph.legend_ignored"), "#c061cb")

        _add_legend(
            col_edges,
            translate("ui.dependency_graph.legend_link_required"),
            "#38bdf8",
            symbol="──▶",
        )
        _add_legend(
            col_edges,
            translate("ui.dependency_graph.legend_link_optional"),
            "#38bdf8",
            symbol="┄┄▶",
        )
        _add_legend(
            col_edges,
            translate("ui.dependency_graph.legend_link_dependent"),
            "#34d399",
            symbol="◀──",
        )

        legend_content.append(col_nodes)
        legend_content.append(col_edges)
        self.legend_expander.set_child(legend_content)
        self.legend_card.append(self.legend_expander)

        self.graph_overlay.add_overlay(self.legend_card)
        main_box.append(self.graph_overlay)

        # Bottom Quick Info Bar
        self.inspector_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self.inspector_box.set_margin_start(16)
        self.inspector_box.set_margin_end(16)
        self.inspector_box.set_margin_top(8)
        self.inspector_box.set_margin_bottom(8)
        self.inspector_box.add_css_class("card")

        self.inspector_label = Gtk.Label(label=translate("ui.dependency_graph.hint_default"))
        self.inspector_label.set_hexpand(True)
        self.inspector_label.set_halign(Gtk.Align.FILL)
        self.inspector_label.set_xalign(0.0)
        self.inspector_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.inspector_label.add_css_class("caption")
        self.inspector_box.append(self.inspector_label)

        self.metrics_label = Gtk.Label(label="")
        self.metrics_label.set_halign(Gtk.Align.END)
        self.metrics_label.add_css_class("caption")
        self.metrics_label.add_css_class("dim-label")
        self.inspector_box.append(self.metrics_label)

        main_box.append(self.inspector_box)

        if isolated_view and focus_mod_uid:
            self.graph_view.is_isolated_view = True

        self._refresh_debounce_id: int = 0
        self._event_unsubscribers: list[Callable[[], None]] = []
        self._subscribe_to_events()

        self._refresh_graph(silent=False)

    def _on_key_pressed(
        self,
        _controller: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        _state: Gdk.ModifierType,
    ) -> bool:
        if self._closed or self.graph_view is None:
            return False
        if keyval == Gdk.KEY_Escape:
            self.graph_view.handle_escape()
            return True
        return False

    def _on_metrics_updated(self, metrics: dict[str, Any]) -> None:
        if self._closed or self.metrics_label is None:
            return
        nodes = metrics.get("nodes", 0) or metrics.get("totalNodes", 0)
        edges = metrics.get("edges", 0) or metrics.get("totalEdges", 0)
        missing = metrics.get("missing", 0) or metrics.get("missingCount", 0)
        cycles = metrics.get("cycles", 0)
        is_isolated = bool(metrics.get("isIsolated", False))

        parts = [
            translate_plural("ui.dependency_graph.metrics_mods", nodes),
            translate_plural("ui.dependency_graph.metrics_dependencies", edges),
        ]
        if missing > 0:
            parts.append(translate_plural("ui.dependency_graph.metrics_missing", missing))
        if cycles > 0:
            parts.append(translate_plural("ui.dependency_graph.metrics_cycles", cycles))

        prefix = (
            f"[{translate('ui.dependency_graph.isolated_view_toggle')}] " if is_isolated else ""
        )
        self.metrics_label.set_text(prefix + " • ".join(parts))

    def _on_graph_isolated_view_changed(
        self, enabled: bool, mod_uid: str | None, mod_name: str | None
    ) -> None:
        logger.info(
            "DependencyGraphWindow: isolated view changed: enabled=%s, mod_uid=%s, mod_name=%s",
            enabled,
            mod_uid,
            mod_name,
        )
        if enabled:
            if mod_name:
                self.show_toast(
                    translate("ui.dependency_graph.isolated_view_enabled", name=mod_name)
                )
            else:
                self.show_toast(translate("ui.dependency_graph.isolated_view_select_hint"))
        else:
            self.show_toast(translate("ui.dependency_graph.isolated_view_disabled"))

    def _on_multi_nodes_selected(self, nodes: list[dict[str, Any]]) -> None:
        """Show count of multi-selected nodes in status bar."""
        if self._closed or self.inspector_label is None:
            return
        if len(nodes) > 1:
            names = ", ".join(n.get("name", "") for n in nodes[:3])
            if len(nodes) > 3:
                names += translate("ui.dependency_graph.multi_selected_more", count=len(nodes) - 3)
            self.inspector_label.set_text(
                translate("ui.dependency_graph.multi_selected_count", count=len(nodes), names=names)
            )
        elif len(nodes) == 1:
            self.inspector_label.set_text(
                translate(
                    "ui.dependency_graph.single_selected",
                    name=sanitize_display_text(nodes[0].get("name", "")),
                )
            )
        else:
            self.inspector_label.set_text(translate("ui.dependency_graph.hint_multi"))

    def show_toast(self, message: str) -> None:
        if self._closed or self.toast_overlay is None:
            return
        self.toast_overlay.add_toast(make_plain_toast(message, timeout=3))

    def _on_search_changed(self, entry: Gtk.SearchEntry) -> None:
        if self._closed or self.graph_view is None:
            return
        self.graph_view.set_search_query(entry.get_text(), cycle_next=False)

    def _on_search_activate(self, entry: Gtk.SearchEntry) -> None:
        if self._closed or self.graph_view is None:
            return
        self.graph_view.set_search_query(entry.get_text(), cycle_next=True)

    def _on_node_selected(self, node: dict[str, Any] | None) -> None:
        if self._closed:
            return
        if not node:
            self.inspector_label.set_text(translate("ui.dependency_graph.hint_single"))
            return

        deps_count = node.get("out_degree", 0)
        dependents_count = node.get("in_degree", 0)
        status = node.get("status", "")
        mod_uid = node.get("id", "")
        provider_mod_id = node.get("provider_mod_id")
        display_id = str(provider_mod_id or mod_uid)
        name = node.get("name") or f"Mod {display_id}"
        is_installed = node.get("is_installed", False)
        is_optional = node.get("is_optional", False)
        is_enabled = node.get("is_enabled", False) or status == "enabled"
        is_disabled = (
            node.get("is_disabled", False)
            or status in ("disabled", "staged")
            or (node.get("is_staged", False) and not is_enabled)
        )

        if is_enabled:
            st_desc = translate("ui.dependency_graph.legend_enabled")
        elif is_disabled:
            st_desc = translate("ui.dependency_graph.legend_disabled")
        elif is_installed:
            st_desc = translate("ui.common.mod_status.downloaded")
        elif node.get("is_ignored") or status == "ignored":
            st_desc = translate("ui.dependency_graph.status_ignored")
        elif is_optional or status == "missing_optional":
            st_desc = translate("ui.dependency_graph.status_missing_optional")
        else:
            st_desc = translate("ui.dependency_graph.status_missing_requirement")

        self.inspector_label.set_markup(
            translate_markup(
                "ui.dependency_graph.node_inspector_markup",
                name=str(name),
                mod_id=str(display_id),
                status=str(st_desc),
                deps_count=deps_count,
                dependents_count=dependents_count,
            )
        )

    def _on_sync_all_clicked(self, _btn: Gtk.Button) -> None:
        if self._closed or self._sync_in_progress:
            return
        manager = self.manager
        game_name, game_domain = self.game_name, self.game_domain
        self._sync_in_progress = True
        self.sync_all_btn.set_sensitive(False)
        self.show_toast(translate("ui.dependency_graph.syncing_banner"))

        def _worker() -> tuple[int, int, list[str]]:
            return manager.fetch_all_requirements(game_name)

        def _finish(message: str, *, refresh: bool) -> None:
            if self._closed:
                return
            self._sync_in_progress = False
            self.sync_all_btn.set_sensitive(True)
            if (
                self.manager is not manager
                or self.game_name != game_name
                or self.game_domain != game_domain
            ):
                return
            self.show_toast(message)
            if refresh:
                self._refresh_graph(preserve_camera=True)

        def _on_success(result: tuple[int, int, list[str]]) -> None:
            successful, failed, failed_names = result
            if failed and not successful:
                message = translate(
                    "ui.preferences.behavior.dependencies.fetch_failed",
                    error=", ".join(failed_names),
                )
            elif failed:
                message = translate(
                    "ui.preferences.behavior.dependencies.fetched_partial",
                    success=successful,
                    failed=failed,
                )
            else:
                message = translate("ui.dependency_graph.sync_complete")
            _finish(message, refresh=True)

        def _on_error(error: Exception) -> None:
            _finish(
                translate("ui.preferences.behavior.dependencies.fetch_failed", error=str(error)),
                refresh=False,
            )

        run_in_background(_worker, _on_success, _on_error)

    def _subscribe_to_events(self) -> None:
        """Subscribe to in-process domain events for real-time reactivity."""
        self._event_unsubscribers.append(
            event_bus.subscribe(
                DependenciesUpdated,
                self._on_dependencies_updated_evt,
                dispatch_to_ui=True,
            )
        )
        self._event_unsubscribers.append(
            event_bus.subscribe(
                ModStatusChanged,
                self._on_mod_status_changed_evt,
                dispatch_to_ui=True,
            )
        )
        self._event_unsubscribers.append(
            event_bus.subscribe(
                ModListUpdated,
                self._on_mod_list_updated_evt,
                dispatch_to_ui=True,
            )
        )
        self._event_unsubscribers.append(
            event_bus.subscribe(
                ProfileActivated,
                self._on_profile_activated_evt,
                dispatch_to_ui=True,
            )
        )
        self._event_unsubscribers.append(
            event_bus.subscribe(
                GameSelected,
                self._on_game_selected_evt,
                dispatch_to_ui=True,
            )
        )
        self._event_unsubscribers.append(
            event_bus.subscribe(
                GamePluginsChanged,
                self._on_game_plugins_changed_evt,
                dispatch_to_ui=True,
            )
        )

    def _on_dependencies_updated_evt(self, evt: DependenciesUpdated) -> None:
        if get_game_domain(evt.game_id) == self.game_domain:
            logger.debug(
                "DependencyGraph reacting to DependenciesUpdated (mod_uid=%s)", evt.mod_uid
            )
            self.debounced_refresh(preserve_camera=True)

    def _on_mod_status_changed_evt(self, evt: ModStatusChanged) -> None:
        if get_game_domain(evt.game_id) == self.game_domain:
            logger.debug(
                "DependencyGraph reacting to ModStatusChanged (%s -> %s for mod_uid=%s)",
                evt.old_status,
                evt.new_status,
                evt.mod_uid,
            )
            self.debounced_refresh(preserve_camera=True)

    def _on_mod_list_updated_evt(self, evt: ModListUpdated) -> None:
        if get_game_domain(evt.game_id) == self.game_domain:
            logger.debug("DependencyGraph reacting to ModListUpdated for %s", evt.game_id)
            self.debounced_refresh(preserve_camera=True)

    def _on_profile_activated_evt(self, evt: ProfileActivated) -> None:
        if get_game_domain(evt.game_id) == self.game_domain:
            logger.debug("DependencyGraph reacting to ProfileActivated (%s)", evt.profile_id)
            self.debounced_refresh(preserve_camera=True)

    def _on_game_selected_evt(self, evt: GameSelected) -> None:
        if self._closed:
            return
        if evt.game_id and evt.game_id != self.game_name:
            logger.info("DependencyGraph switching active game to %s", evt.game_id)
            self.game_name = evt.game_id
            self.game_domain = get_game_domain(evt.game_id)
            self.sub_lbl.set_text(evt.game_id)
            self.sub_lbl.set_tooltip_text(evt.game_id or None)
            self.focus_mod_uid = None
            if self._refresh_debounce_id != 0:
                GLib.source_remove(self._refresh_debounce_id)
                self._refresh_debounce_id = 0
            self._refresh_graph(preserve_camera=False, silent=False)

    def _on_game_plugins_changed_evt(self, evt: GamePluginsChanged) -> None:
        if self._closed:
            return
        if evt.domain_name is None or evt.domain_name == self.game_domain:
            if evt.removed:
                if self._refresh_debounce_id != 0:
                    GLib.source_remove(self._refresh_debounce_id)
                    self._refresh_debounce_id = 0
                active_game = config.get_active_game_id()
                if not active_game:
                    self.close()
                    return
                if get_game_domain(active_game) != self.game_domain:
                    self._on_game_selected_evt(GameSelected(game_id=active_game))
                    return
            self.debounced_refresh(preserve_camera=True)

    def debounced_refresh(
        self,
        preserve_camera: bool = True,
        delay_ms: int = 200,
        silent: bool = True,
    ) -> None:
        """Coalesce rapid successive events into a single smooth refresh."""
        if self._closed:
            return
        if self._refresh_debounce_id != 0:
            GLib.source_remove(self._refresh_debounce_id)
            self._refresh_debounce_id = 0
        refresh_task = getattr(self, "_refresh_task", None)
        if refresh_task is not None:
            self._refresh_task = None
            cancel = getattr(refresh_task, "cancel", None)
            if callable(cancel):
                cancel()

        def _do_refresh():
            self._refresh_debounce_id = 0
            if not self._closed:
                self._refresh_graph(preserve_camera=preserve_camera, silent=silent)
            return GLib.SOURCE_REMOVE

        self._refresh_debounce_id = GLib.timeout_add(delay_ms, _do_refresh)

    def refresh_graph(
        self,
        focus_mod_uid: str | None = None,
        preserve_camera: bool = False,
        focus_intent: bool = False,
        silent: bool = True,
    ) -> None:
        """Refresh the rendered dependency graph asynchronously."""
        self._refresh_graph(
            focus_mod_uid=focus_mod_uid,
            preserve_camera=preserve_camera,
            focus_intent=focus_intent,
            silent=silent,
        )

    def _refresh_graph(
        self,
        focus_mod_uid: str | None = None,
        preserve_camera: bool = False,
        focus_intent: bool = False,
        silent: bool = True,
    ) -> None:
        if self._closed:
            return
        if focus_mod_uid is not None:
            self.focus_mod_uid = str(focus_mod_uid)

        self._refresh_generation += 1
        generation = self._refresh_generation
        manager = self.manager
        game_name, game_domain = self.game_name, self.game_domain

        self.sync_all_btn.set_sensitive(False)
        if not silent:
            self.loading_box.set_visible(True)
            self.loading_spinner.start()

        def _worker() -> dict[str, Any]:
            # The graph builder includes provider identities in the node payload.
            return manager.get_library_dependency_graph(game_name, focus_mod_uid=None)

        def _on_done(graph_data: dict[str, Any]) -> None:
            if self._closed or generation != self._refresh_generation:
                return
            try:
                self.sync_all_btn.set_sensitive(not self._sync_in_progress)
                self.loading_spinner.stop()
                self.loading_box.set_visible(False)
                self.graph_view.set_graph_data(
                    graph_data.get("nodes", []),
                    graph_data.get("edges", []),
                    focus_mod_uid=self.focus_mod_uid,
                    filter_scope="all",
                    game_domain=game_domain,
                    preserve_camera=preserve_camera,
                    focus_intent=focus_intent,
                    isolated_view=self.graph_view.is_isolated_view,
                )
            except Exception as e:
                logger.error(f"Error rendering dependency graph: {e}")
                self.loading_spinner.stop()
                self.loading_box.set_visible(False)
                self.show_toast(translate("ui.dependency_graph.render_failed", error=str(e)))

        def _on_err(err: Exception) -> None:
            if self._closed or generation != self._refresh_generation:
                return
            self.sync_all_btn.set_sensitive(not self._sync_in_progress)
            self.loading_spinner.stop()
            self.loading_box.set_visible(False)
            self.show_toast(translate("ui.dependency_graph.load_failed", error=str(err)))

        prev_task = getattr(self, "_refresh_task", None)
        if prev_task is not None:
            self._refresh_task = None
            cancel = getattr(prev_task, "cancel", None)
            if callable(cancel):
                cancel()
        self._refresh_task = run_in_background(_worker, on_success=_on_done, on_error=_on_err)

    def close(self) -> None:
        """Override close to ensure cleanup executes even if window was unmapped."""
        self._on_window_close(self)
        super().close()

    def _on_window_close(self, _win: Any = None) -> bool:
        if getattr(self, "_closed", True):
            if DependencyGraphWindow._instance is self:
                DependencyGraphWindow._instance = None
            return False
        self._closed = True
        for attr in ("_close_request_handler_id", "_destroy_handler_id"):
            handler_id = getattr(self, attr, 0)
            if handler_id:
                setattr(self, attr, 0)
                if self.handler_is_connected(handler_id):
                    self.disconnect(handler_id)
        actions = getattr(self, "actions", None)
        if actions is not None:
            actions.close()

        if self._refresh_debounce_id != 0:
            GLib.source_remove(self._refresh_debounce_id)
            self._refresh_debounce_id = 0
        refresh_task = getattr(self, "_refresh_task", None)
        if refresh_task is not None:
            self._refresh_task = None
            cancel = getattr(refresh_task, "cancel", None)
            if callable(cancel):
                cancel()

        for unsub in self._event_unsubscribers:
            try:
                unsub()
            except Exception as e:
                logger.debug("Error unsubscribing event handler: %s", e)
        self._event_unsubscribers.clear()

        graph_view = getattr(self, "graph_view", None)
        if graph_view is not None:
            try:
                graph_view.cleanup()
            except Exception as e:
                logger.debug("Error cleaning up dependency graph view: %s", e)

        key_controller = getattr(self, "_key_controller", None)
        if key_controller is not None:
            self._key_controller = None
            try:
                self.remove_controller(key_controller)
            except Exception as e:
                logger.debug("Error removing key controller: %s", e)

        manager = getattr(self, "manager", None)
        parent_window = getattr(self, "parent_window", None)
        content = self.get_content()

        try:
            self.set_focus(None)
        except Exception as e:
            logger.debug("Error clearing window focus: %s", e)
        try:
            self.set_content(None)
        except Exception as e:
            logger.debug("Error detaching window content: %s", e)
        if isinstance(content, Gtk.Widget) and content.get_parent() is None:
            try:
                dispose_detached_subtree(content)
            except Exception as e:
                logger.debug("Error disposing dependency graph content subtree: %s", e)
        try:
            self.set_application(None)
        except Exception as e:
            logger.debug("Error detaching window from application: %s", e)

        # Break Python -> C widget-tree reference cycles so GTK/WebKit objects
        # are finalized immediately after close rather than staying pinned by
        # child GClosure handlers.
        for attr in (
            "graph_view",
            "toast_overlay",
            "graph_overlay",
            "search_entry",
            "sync_all_btn",
            "sub_lbl",
            "loading_box",
            "loading_spinner",
            "loading_label",
            "legend_card",
            "legend_expander",
            "inspector_box",
            "inspector_label",
            "metrics_label",
            "parent_window",
            "manager",
        ):
            if hasattr(self, attr):
                setattr(self, attr, None)

        if DependencyGraphWindow._instance is self:
            DependencyGraphWindow._instance = None

        self._schedule_post_close_reclaim(manager, parent_window)
        return False

    @staticmethod
    def _schedule_post_close_reclaim(manager: Any, parent_window: Any) -> None:
        """Close idle DB connections and schedule main-thread GC + native heap trimming."""

        def _trigger_ui_trim(_result: Any = None) -> None:
            schedule_fn = getattr(parent_window, "_schedule_memory_reclaim", None)
            if callable(schedule_fn) and not getattr(
                parent_window, "_subscriptions_cleaned", False
            ):
                schedule_fn()
                return

            def _reclaim() -> bool:
                from dunamodmanager.core.config import trim_memory

                trim_memory()
                return GLib.SOURCE_REMOVE

            GLib.idle_add(_reclaim, priority=GLib.PRIORITY_LOW)

        from dunamodmanager.core.db.connection import ConnectionManager

        db = getattr(manager, "db", None)
        conn_mgr = getattr(db, "conn_mgr", None)
        if isinstance(conn_mgr, ConnectionManager):
            run_in_background(
                lambda: conn_mgr.shrink_memory(close_idle=True),
                _trigger_ui_trim,
                lambda _err: _trigger_ui_trim(),
            )
        else:
            _trigger_ui_trim()
