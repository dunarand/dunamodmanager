import json
import logging
import os
from pathlib import Path
from typing import Any

import gi

from dunamodmanager.core.i18n import translate
from dunamodmanager.gui.utils.desktop import open_url

gi.require_version("Gtk", "4.0")
gi.require_version("WebKit", "6.0")
gi.require_version("JavaScriptCore", "6.0")
from gi.repository import Gtk, WebKit

logger = logging.getLogger(__name__)
_REGISTERED_APPDIR_SANDBOX_PATHS: set[str] = set()


def _ensure_appimage_sandbox_path(web_context: WebKit.WebContext | None = None) -> None:
    """Register the AppImage mount directory before WebKit spawns subprocesses."""
    appdir = os.environ.get("APPDIR")
    if not appdir:
        return
    resolved = str(Path(appdir).resolve())
    if web_context is not None:
        web_context.add_path_to_sandbox(resolved, True)
        return
    if resolved in _REGISTERED_APPDIR_SANDBOX_PATHS:
        return
    WebKit.WebContext.get_default().add_path_to_sandbox(resolved, True)
    _REGISTERED_APPDIR_SANDBOX_PATHS.add(resolved)


class DependencyGraphView(Gtk.Box):
    """
    Hardware-accelerated WebGL / Canvas Dependency Graph View
    powered by WebKitGTK 6.0 and Cytoscape.js.
    """

    _CALLBACK_ATTRS: tuple[str, ...] = (
        "on_node_selected",
        "on_focus_dmm",
        "on_toggle_ignore",
        "on_add_to_ignore",
        "on_toggle_optional",
        "on_edit_dependency",
        "on_add_dependencies",
        "on_connect_to_other",
        "on_toggle_core",
        "on_toggle_utility",
        "on_metrics_updated",
        "on_connect_two_nodes",
        "on_connect_nodes",
        "on_multi_nodes_selected",
        "on_isolated_view_changed",
        "on_toggle_isolated",
    )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, **kwargs)
        self.set_hexpand(True)
        self.set_vexpand(True)

        self._web_context: WebKit.WebContext | None = WebKit.WebContext.new()
        _ensure_appimage_sandbox_path(self._web_context)
        self._network_session: WebKit.NetworkSession | None = WebKit.NetworkSession.new_ephemeral()

        self.webview: WebKit.WebView | None = WebKit.WebView(
            web_context=self._web_context,
            network_session=self._network_session,
        )
        self.webview.set_hexpand(True)
        self.webview.set_vexpand(True)

        settings = self.webview.get_settings()
        settings.set_enable_developer_extras(False)
        settings.set_allow_file_access_from_file_urls(True)
        settings.set_allow_universal_access_from_file_urls(True)
        settings.set_enable_webgl(True)
        settings.set_enable_2d_canvas_acceleration(True)

        # Register message handler for bi-directional JS-to-Python communication
        ucm = self.webview.get_user_content_manager()
        ucm.register_script_message_handler("dmm", None)
        self._script_message_handler = ucm.connect(
            "script-message-received::dmm", self._on_script_message
        )

        self._is_loaded = False
        self._pending_payload: dict[str, Any] | None = None
        self.on_node_selected: Any = None
        self.selected_node_id: str | None = None
        self.game_domain: str = ""
        self.is_isolated_view: bool = False
        self.on_isolated_view_changed: Any = None

        self._load_changed_handler = self.webview.connect("load-changed", self._on_load_changed)

        assets_dir = Path(__file__).parent / "graph_assets"
        if not (assets_dir / "graph.html").exists():
            assets_dir = Path(__file__).parent.parent / "graph_assets"
        html_file = assets_dir / "graph.html"
        self.webview.load_uri(f"file://{html_file.resolve()}")

        self.append(self.webview)

    def cleanup(self) -> None:
        """Disconnect graph callbacks, terminate WebKit process, and detach WebView."""
        self._pending_payload = None
        self._is_loaded = False
        for attr in self._CALLBACK_ATTRS:
            if hasattr(self, attr):
                setattr(self, attr, None)

        webview = self.webview
        self.webview = None
        if webview is None:
            self._load_changed_handler = 0
            self._script_message_handler = 0
            return

        if self._load_changed_handler:
            try:
                webview.disconnect(self._load_changed_handler)
            except Exception as e:
                logger.debug("Error disconnecting WebKit load-changed handler: %s", e)
            self._load_changed_handler = 0
        if self._script_message_handler:
            try:
                ucm = webview.get_user_content_manager()
                ucm.disconnect(self._script_message_handler)
                ucm.unregister_script_message_handler("dmm", None)
            except Exception as e:
                logger.debug("Error unregistering WebKit script message handler: %s", e)
            self._script_message_handler = 0

        try:
            webview.stop_loading()
        except Exception as e:
            logger.debug("Error stopping WebKit load: %s", e)
        try:
            webview.terminate_web_process()
        except Exception as e:
            logger.debug("Error terminating WebKit web process: %s", e)

        try:
            if webview.get_parent() is self:
                self.remove(webview)
            elif webview.get_parent() is not None:
                webview.unparent()
        except Exception as e:
            logger.debug("Error detaching WebKit view: %s", e)
        self._web_context = None
        self._network_session = None

    def _on_load_changed(self, _view: WebKit.WebView, event: WebKit.LoadEvent) -> None:
        if getattr(self, "webview", None) is None:
            return
        if event == WebKit.LoadEvent.FINISHED:
            self._is_loaded = True
            self._send_i18n_strings()
            if self._pending_payload is not None:
                self._send_load_graph(self._pending_payload)
                self._pending_payload = None
            if hasattr(self, "_hide_hidden_tags") and self._hide_hidden_tags:
                self.set_hide_hidden_tags(self._hide_hidden_tags)

    def _send_i18n_strings(self) -> None:
        translations = {
            "title": translate("ui.dependency_graph.title"),
            "focus_on_dmm": translate("ui.dependency_graph.html.focus_on_dmm"),
            "manage_deps_aliases": translate("ui.dependency_graph.html.manage_deps_aliases"),
            "mark_optional": translate("ui.dependency_graph.html.mark_optional"),
            "unmark_optional": translate("ui.dependency_graph.html.unmark_optional"),
            "add_ignore": translate("ui.dependency_graph.html.add_ignore"),
            "remove_ignore": translate("ui.dependency_graph.html.remove_ignore"),
            "toggle_core": translate("ui.dependency_graph.html.toggle_core"),
            "toggle_utility": translate("ui.dependency_graph.html.toggle_utility"),
            "isolate_mod": translate("ui.dependency_graph.html.isolate_mod"),
            "exit_isolated": translate("ui.dependency_graph.html.exit_isolated"),
            "open_nexus": translate("ui.dependency_graph.html.open_nexus"),
            "open_github": translate("ui.dependency_graph.html.open_github"),
            "open_thunderstore": translate("ui.dependency_graph.html.open_thunderstore"),
            "open_mod_page": translate("ui.dependency_graph.html.open_mod_page"),
            "filters_visibility": translate("ui.dependency_graph.html.filters_visibility"),
            "connected_only": translate("ui.dependency_graph.html.connected_only"),
            "isolated_view": translate("ui.dependency_graph.html.isolated_view"),
            "hide_ignored": translate("ui.dependency_graph.html.hide_ignored"),
            "hide_missing_optional": translate("ui.dependency_graph.html.hide_missing_optional"),
            "hide_hidden_tags": translate("ui.dependency_graph.html.hide_hidden_tags"),
            "two_hop": translate("ui.dependency_graph.html.two_hop"),
            "directional_arrows": translate("ui.dependency_graph.html.directional_arrows"),
            "smart_culling": translate("ui.dependency_graph.html.smart_culling"),
            "cull_zoom": translate("ui.dependency_graph.html.cull_zoom"),
            "show_minor_labels": translate("ui.dependency_graph.html.show_minor_labels"),
            "galaxy_physics": translate("ui.dependency_graph.html.galaxy_physics"),
            "mode_preset": translate("ui.dependency_graph.html.mode_preset"),
            "preset_galaxy": translate("ui.dependency_graph.html.preset_galaxy"),
            "preset_orbit": translate("ui.dependency_graph.html.preset_orbit"),
            "preset_radial": translate("ui.dependency_graph.html.preset_radial"),
            "preset_zerog": translate("ui.dependency_graph.html.preset_zerog"),
            "preset_hive": translate("ui.dependency_graph.html.preset_hive"),
            "repulsion": translate("ui.dependency_graph.html.repulsion"),
            "link_distance": translate("ui.dependency_graph.html.link_distance"),
            "gravity": translate("ui.dependency_graph.html.gravity"),
            "edge_tension": translate("ui.dependency_graph.html.edge_tension"),
            "friction": translate("ui.dependency_graph.html.friction"),
            "collision_buffer": translate("ui.dependency_graph.html.collision_buffer"),
            "reheat_physics": translate("ui.dependency_graph.html.reheat_physics"),
            "center_view": translate("ui.dependency_graph.html.center_view"),
            "tooltip_deps": translate(
                "ui.dependency_graph.html.tooltip_deps",
                required="{required}",
                dependents="{dependents}",
            ),
            "status_ignored": translate("ui.dependency_graph.status_ignored"),
            "status_missing_optional": translate("ui.dependency_graph.status_missing_optional"),
            "status_missing_requirement": translate(
                "ui.dependency_graph.status_missing_requirement"
            ),
            "legend_core_engine": translate("ui.dependency_graph.legend_core_engine"),
            "legend_shared_utility": translate("ui.dependency_graph.legend_shared_utility"),
            "legend_enabled": translate("ui.dependency_graph.legend_enabled"),
            "legend_disabled": translate("ui.dependency_graph.legend_disabled"),
            "status_downloaded": translate("ui.common.mod_status.downloaded"),
        }
        webview = getattr(self, "webview", None)
        if webview is None:
            return
        script = f"if (window.setTranslations) window.setTranslations({json.dumps(translations)});"
        webview.evaluate_javascript(script, -1, None, None, None, None, None)

    def _on_script_message(self, _manager: Any, js_value: Any) -> None:
        try:
            raw = js_value.to_string()
            msg = json.loads(raw)
            action = msg.get("action")

            if action == "nodeSelected":
                node = msg.get("node")
                self.selected_node_id = node.get("id") if node else None
                if self.on_node_selected:
                    self.on_node_selected(node)

            elif action in ("openNexus", "openUpstream"):
                target_url = msg.get("upstream_url")
                if target_url:
                    open_url(target_url)

            elif action == "focusOnDMM":
                mod_uid = msg.get("modUid")
                mod_name = msg.get("modName", f"Mod {mod_uid}")
                if hasattr(self, "on_focus_dmm") and self.on_focus_dmm:
                    self.on_focus_dmm(mod_uid, mod_name)

            elif action in ("addToIgnoreList", "toggleIgnore"):
                mod_uid = msg.get("modUid")
                mod_name = msg.get("modName", f"Mod {mod_uid}")
                is_ign = msg.get("is_ignored")
                if hasattr(self, "on_toggle_ignore") and self.on_toggle_ignore:
                    self.on_toggle_ignore(mod_uid, mod_name, is_ign)
                elif hasattr(self, "on_add_to_ignore") and self.on_add_to_ignore:
                    self.on_add_to_ignore(mod_uid, mod_name)

            elif action == "toggleOptional":
                mod_uid = msg.get("modUid")
                mod_name = msg.get("modName", f"Mod {mod_uid}")
                is_opt = msg.get("is_optional")
                if hasattr(self, "on_toggle_optional") and self.on_toggle_optional:
                    self.on_toggle_optional(mod_uid, mod_name, is_opt)

            elif action == "editDependency":
                mod_uid = msg.get("modUid")
                mod_name = msg.get("modName", f"Mod {mod_uid}")
                if hasattr(self, "on_edit_dependency") and self.on_edit_dependency:
                    self.on_edit_dependency(mod_uid, mod_name)

            elif action in ("connectToOther", "addDependencies"):
                mod_uid = msg.get("modUid")
                mod_name = msg.get("modName", f"Mod {mod_uid}")
                if hasattr(self, "on_add_dependencies") and self.on_add_dependencies:
                    self.on_add_dependencies(mod_uid, mod_name)
                elif hasattr(self, "on_connect_to_other") and self.on_connect_to_other:
                    self.on_connect_to_other(mod_uid, mod_name)

            elif action in ("toggleCore", "toggleFramework"):
                mod_uid = msg.get("modUid")
                mod_name = msg.get("modName", f"Mod {mod_uid}")
                if hasattr(self, "on_toggle_core") and self.on_toggle_core:
                    self.on_toggle_core(mod_uid, mod_name)

            elif action == "toggleUtility":
                mod_uid = msg.get("modUid")
                mod_name = msg.get("modName", f"Mod {mod_uid}")
                if hasattr(self, "on_toggle_utility") and self.on_toggle_utility:
                    self.on_toggle_utility(mod_uid, mod_name)

            elif action == "metricsUpdated":
                metrics = msg.get("metrics", {})
                if hasattr(self, "on_metrics_updated") and self.on_metrics_updated:
                    self.on_metrics_updated(metrics)

            elif action == "connectNodes":
                sources = msg.get("sources", [])
                tgt = msg.get("target", {})
                if hasattr(self, "on_connect_nodes") and self.on_connect_nodes:
                    self.on_connect_nodes(sources, tgt)
                elif (
                    hasattr(self, "on_connect_two_nodes") and self.on_connect_two_nodes and sources
                ):
                    self.on_connect_two_nodes(sources[0], tgt)

            elif action == "connectTwoNodes":
                src = msg.get("source", {})
                tgt = msg.get("target", {})
                if hasattr(self, "on_connect_nodes") and self.on_connect_nodes and src:
                    self.on_connect_nodes([src], tgt)
                elif hasattr(self, "on_connect_two_nodes") and self.on_connect_two_nodes:
                    self.on_connect_two_nodes(src, tgt)

            elif action == "multiNodesSelected":
                nodes = msg.get("nodes", [])
                if hasattr(self, "on_multi_nodes_selected") and self.on_multi_nodes_selected:
                    self.on_multi_nodes_selected(nodes)

            elif action == "isolatedViewChanged":
                enabled = bool(msg.get("enabled", False))
                mod_uid = msg.get("modUid")
                mod_name = msg.get("modName")
                self.is_isolated_view = enabled
                logger.info(
                    "Isolated view changed: enabled=%s, mod_uid=%s, mod_name=%s",
                    enabled,
                    mod_uid,
                    mod_name,
                )
                if hasattr(self, "on_isolated_view_changed") and self.on_isolated_view_changed:
                    self.on_isolated_view_changed(enabled, mod_uid, mod_name)

            elif action == "log":
                level = msg.get("level", "info")
                message = msg.get("message", "")
                log_fn = getattr(logger, level, logger.info)
                log_fn(f"[DependencyGraph JS] {message}")

        except Exception as e:
            logger.error(f"Error handling graph script message: {e}")

    def _send_load_graph(self, payload: dict[str, Any]) -> None:
        webview = self.webview
        if webview is None:
            return
        json_str = json.dumps(payload)
        script = f"window.loadGraph({json_str});"
        webview.evaluate_javascript(script, -1, None, None, None, None, None)

    def set_graph_data(
        self,
        nodes_data: list[dict[str, Any]],
        edges_data: list[dict[str, Any]],
        focus_mod_uid: str | None = None,
        filter_scope: str = "all",
        game_domain: str = "",
        preserve_camera: bool = False,
        focus_intent: bool = False,
        isolated_view: bool = False,
    ) -> None:
        if not self._load_changed_handler or self.webview is None:
            return
        self.game_domain = game_domain
        self.selected_node_id = focus_mod_uid
        self.is_isolated_view = isolated_view

        payload = {
            "nodes": nodes_data,
            "edges": edges_data,
            "focus_mod_uid": focus_mod_uid,
            "filter_scope": filter_scope,
            "game_domain": game_domain,
            "preserve_camera": preserve_camera,
            "focus_intent": focus_intent,
            "isolated_view": isolated_view,
        }

        if self._is_loaded:
            self._send_load_graph(payload)
        else:
            self._pending_payload = payload

    def set_search_query(self, query: str, cycle_next: bool = False) -> None:
        webview = self.webview
        if self._is_loaded and webview is not None:
            q_esc = json.dumps(query)
            cycle_js = "true" if cycle_next else "false"
            script = f"window.searchNode({q_esc}, {cycle_js});"
            webview.evaluate_javascript(script, -1, None, None, None, None, None)

    def handle_escape(self) -> None:
        """Clear graph interaction state without dismissing the containing window."""
        webview = self.webview
        if self._is_loaded and webview is not None:
            webview.evaluate_javascript("window.handleEscape();", -1, None, None, None, None, None)

    def zoom_in(self) -> None:
        webview = self.webview
        if self._is_loaded and webview is not None:
            webview.evaluate_javascript("window.zoomIn();", -1, None, None, None, None, None)

    def zoom_out(self) -> None:
        webview = self.webview
        if self._is_loaded and webview is not None:
            webview.evaluate_javascript("window.zoomOut();", -1, None, None, None, None, None)

    def reset_view(self) -> None:
        webview = self.webview
        if self._is_loaded and webview is not None:
            webview.evaluate_javascript("window.resetView();", -1, None, None, None, None, None)

    def set_hide_hidden_tags(self, hide: bool) -> None:
        self._hide_hidden_tags = hide
        webview = self.webview
        if self._is_loaded and webview is not None:
            val_str = "true" if hide else "false"
            script = f"window.setHideHiddenTags({val_str});"
            webview.evaluate_javascript(script, -1, None, None, None, None, None)

    def set_isolated_view(self, enabled: bool, target_mod_uid: str | None = None) -> None:
        self.is_isolated_view = enabled
        logger.info(
            "DependencyGraphView.set_isolated_view: enabled=%s, target_mod_uid=%s (loaded=%s)",
            enabled,
            target_mod_uid,
            self._is_loaded,
        )
        webview = self.webview
        if self._is_loaded and webview is not None:
            val_str = "true" if enabled else "false"
            target_arg = json.dumps(str(target_mod_uid)) if target_mod_uid else "null"
            script = f"window.setIsolatedView({val_str}, {target_arg});"
            webview.evaluate_javascript(script, -1, None, None, None, None, None)
