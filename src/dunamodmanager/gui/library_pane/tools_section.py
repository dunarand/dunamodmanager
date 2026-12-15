from __future__ import annotations

from typing import Any, Callable

from gi.repository import Gtk  # type: ignore

from dunamodmanager.core.i18n import translate
from dunamodmanager.gui import symbolic_icons as icons


def _make_action_nav_item(
    icon_name: str,
    label: str,
    on_activate_cb: Callable[..., Any] | None,
    tooltip_text: str | None = None,
) -> Gtk.ListBoxRow:
    row = Gtk.ListBoxRow()
    row.set_selectable(False)
    row.set_activatable(True)
    row.set_cursor_from_name("pointer")
    row._is_action_row = True  # type: ignore[attr-defined]
    row._action_cb = on_activate_cb  # type: ignore[attr-defined]
    if tooltip_text:
        row.set_tooltip_text(tooltip_text)
    box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    box.set_margin_top(5)
    box.set_margin_bottom(5)
    box.set_margin_start(12)
    box.set_margin_end(12)
    icon = icons.create_symbolic_icon(icon_name, ["accent"])
    lbl = Gtk.Label(label=label)
    lbl.set_halign(Gtk.Align.START)
    box.append(icon)
    box.append(lbl)
    row.set_child(box)
    return row


def _make_view_nav_item(
    icon_name: str,
    label: str,
    target_id: str,
    on_activate_cb: Callable[..., Any] | None = None,
    tooltip_text: str | None = None,
) -> Gtk.ListBoxRow:
    """Creates a selectable navigation item for full-page stack views."""
    row = Gtk.ListBoxRow()
    row.target_id = target_id  # type: ignore[attr-defined]
    row.set_selectable(True)
    row.set_activatable(True)
    row.set_cursor_from_name("pointer")
    row._is_action_row = False  # type: ignore[attr-defined]
    row._action_cb = on_activate_cb  # type: ignore[attr-defined]
    if tooltip_text:
        row.set_tooltip_text(tooltip_text)
    box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    box.set_margin_top(5)
    box.set_margin_bottom(5)
    box.set_margin_start(12)
    box.set_margin_end(12)
    icon = icons.create_symbolic_icon(icon_name, ["accent"])
    lbl = Gtk.Label(label=label)
    lbl.set_halign(Gtk.Align.START)
    box.append(icon)
    box.append(lbl)
    row.set_child(box)
    return row


def _make_view_nav_item_with_badge(
    icon_name: str,
    label: str,
    target_id: str,
    on_activate_cb: Callable[..., Any] | None = None,
    tooltip_text: str | None = None,
) -> tuple[Gtk.ListBoxRow, Gtk.Label]:
    """Creates a selectable navigation item with a dynamic status badge."""
    row = Gtk.ListBoxRow()
    row.target_id = target_id  # type: ignore[attr-defined]
    row.set_selectable(True)
    row.set_activatable(True)
    row.set_cursor_from_name("pointer")
    row._is_action_row = False  # type: ignore[attr-defined]
    row._action_cb = on_activate_cb  # type: ignore[attr-defined]
    if tooltip_text:
        row.set_tooltip_text(tooltip_text)
    box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    box.set_margin_top(5)
    box.set_margin_bottom(5)
    box.set_margin_start(12)
    box.set_margin_end(12)
    icon = icons.create_symbolic_icon(icon_name, ["accent"])
    lbl = Gtk.Label(label=label)
    lbl.set_halign(Gtk.Align.START)
    box.append(icon)
    box.append(lbl)

    spacer = Gtk.Box()
    spacer.set_hexpand(True)
    box.append(spacer)

    badge = Gtk.Label()
    badge.add_css_class("numeric")
    badge.add_css_class("caption")
    badge.add_css_class("status-pill")
    badge.set_visible(False)
    box.append(badge)

    row.set_child(box)
    return row, badge


def _make_section_header_row(title: str) -> Gtk.ListBoxRow:
    row = Gtk.ListBoxRow()
    row.set_activatable(False)
    row.set_selectable(False)
    vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    vbox.set_margin_top(12)
    vbox.set_margin_bottom(4)
    sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
    sep.set_margin_start(10)
    sep.set_margin_end(10)
    vbox.append(sep)
    lbl = Gtk.Label(label=title)
    lbl.add_css_class("dim-label")
    lbl.add_css_class("caption")
    lbl.set_halign(Gtk.Align.START)
    lbl.set_margin_start(12)
    lbl.set_margin_top(2)
    vbox.append(lbl)
    row.set_child(vbox)
    return row


class ToolsSection:
    """Manages game-specific tool rows in the library sidebar navigation list."""

    def __init__(
        self,
        window: Any,
        on_open_dep_graph: Callable[..., Any] | None = None,
        on_open_missing_deps: Callable[..., Any] | None = None,
        on_open_log_parser: Callable[..., Any] | None = None,
        on_open_troubleshooting: Callable[..., Any] | None = None,
        on_open_modding_tools: Callable[..., Any] | None = None,
        on_open_deploy_order: Callable[..., Any] | None = None,
        on_open_deployment_health: Callable[..., Any] | None = None,
    ) -> None:
        self.window = window
        dep_graph_cb = (
            on_open_dep_graph
            if on_open_dep_graph is not None
            else getattr(window, "_on_open_dependency_graph", None)
        )

        def _default_open_missing_deps() -> None:
            if hasattr(self.window, "stack") and self.window.stack:
                self.window.stack.set_visible_child_name("dependency_analyzer")
                if hasattr(self.window, "dependency_analyzer_pane"):
                    self.window.dependency_analyzer_pane.refresh_data()

        missing_deps_cb = (
            on_open_missing_deps
            if on_open_missing_deps is not None
            else getattr(window, "open_dependency_analyzer", None)
            or getattr(window, "_on_open_missing_deps_dialog", None)
        ) or _default_open_missing_deps

        def _default_open_log_parser() -> None:
            if hasattr(self.window, "stack") and self.window.stack:
                self.window.stack.set_visible_child_name("game_logs")
                if hasattr(self.window, "game_log_parser_pane"):
                    self.window.game_log_parser_pane.load_logs()

        log_parser_cb = (
            on_open_log_parser
            if on_open_log_parser is not None
            else getattr(window, "_on_open_game_log_parser", None)
        ) or _default_open_log_parser

        def _default_open_troubleshooting() -> None:
            if hasattr(self.window, "stack") and self.window.stack:
                self.window.stack.set_visible_child_name("troubleshoot")
                if hasattr(self.window, "troubleshoot_pane"):
                    self.window.troubleshoot_pane.load_config()

        troubleshoot_cb = (
            on_open_troubleshooting
            if on_open_troubleshooting is not None
            else getattr(window, "_on_open_troubleshooting", None)
        ) or _default_open_troubleshooting

        def _default_open_modding_tools() -> None:
            if hasattr(self.window, "stack") and self.window.stack:
                self.window.stack.set_visible_child_name("modding_tools")
                if hasattr(self.window, "modding_tools_pane"):
                    from dunamodmanager.core.config import config

                    active_gid = (
                        getattr(config, "active_game_id", None) or config.get_active_game_id()
                    )
                    if (
                        active_gid
                        and getattr(self.window.modding_tools_pane, "current_game", None)
                        != active_gid
                    ):
                        self.window.modding_tools_pane.on_game_changed(active_gid)
                    else:
                        self.window.modding_tools_pane.load_tools()

        modding_tools_cb = (
            on_open_modding_tools
            if on_open_modding_tools is not None
            else getattr(window, "_on_open_modding_tools", None)
        ) or _default_open_modding_tools

        def _default_open_deploy_order() -> None:
            if hasattr(self.window, "stack") and self.window.stack:
                self.window.stack.set_visible_child_name("deploy_order")
                if hasattr(self.window, "deploy_order_pane"):
                    from dunamodmanager.core.config import config

                    active_gid = (
                        getattr(config, "active_game_id", None) or config.get_active_game_id()
                    )
                    if (
                        active_gid
                        and getattr(self.window.deploy_order_pane, "current_game", None)
                        != active_gid
                    ):
                        self.window.deploy_order_pane.on_game_changed(active_gid)
                    else:
                        self.window.deploy_order_pane.load_orders()

        deploy_order_cb = (
            on_open_deploy_order
            if on_open_deploy_order is not None
            else getattr(window, "_on_open_deploy_order", None)
        ) or _default_open_deploy_order

        def _default_open_deployment_health() -> None:
            if hasattr(self.window, "stack") and self.window.stack:
                self.window.stack.set_visible_child_name("deployment_health")

        deployment_health_cb = (
            on_open_deployment_health
            if on_open_deployment_health is not None
            else getattr(window, "open_deployment_health", None)
        ) or _default_open_deployment_health

        def _default_open_analytics() -> None:
            if hasattr(self.window, "stack") and self.window.stack:
                self.window.stack.set_visible_child_name("analytics")
                if hasattr(self.window, "analytics_pane"):
                    self.window.analytics_pane.load_analytics()

        analytics_cb = getattr(window, "_on_open_analytics", None) or _default_open_analytics

        self.header_row = _make_section_header_row(
            translate("ui.navigation.sidebar.game_tools_header")
        )
        self.dep_graph_row = _make_action_nav_item(
            icons.DEPENDENCY_GRAPH,
            translate("ui.navigation.sidebar.tools.dependency_graph"),
            dep_graph_cb,
            translate("ui.navigation.sidebar.tools.dependency_graph_tooltip"),
        )
        self.missing_deps_row, self.missing_deps_badge = _make_view_nav_item_with_badge(
            icons.MANAGE_DEPENDENCIES,
            translate("ui.navigation.sidebar.tools.dependency_analyzer"),
            target_id="dependency_analyzer",
            on_activate_cb=missing_deps_cb,
            tooltip_text=translate("ui.navigation.sidebar.tools.dependency_analyzer_tooltip"),
        )
        self.conflict_row, self.conflict_badge = _make_view_nav_item_with_badge(
            icons.DEPLOYMENT_HEALTH,
            translate("ui.navigation.sidebar.tools.deployment_health"),
            target_id="deployment_health",
            on_activate_cb=deployment_health_cb,
            tooltip_text=translate("ui.navigation.sidebar.tools.deployment_health_tooltip"),
        )
        self.deploy_order_row = _make_view_nav_item(
            icons.DEPLOY_ORDER,
            translate("ui.navigation.sidebar.tools.deploy_order"),
            target_id="deploy_order",
            on_activate_cb=deploy_order_cb,
            tooltip_text=translate("ui.navigation.sidebar.tools.deploy_order_tooltip"),
        )
        self.modding_tools_row = _make_view_nav_item(
            icons.MODDING_TOOLS,
            translate("ui.navigation.sidebar.tools.modding_tools"),
            target_id="modding_tools",
            on_activate_cb=modding_tools_cb,
            tooltip_text=translate("ui.navigation.sidebar.tools.modding_tools_tooltip"),
        )
        self.custom_tools_row = self.modding_tools_row
        self.log_parser_row = _make_view_nav_item(
            icons.GAME_LOG_PARSER,
            translate("ui.navigation.sidebar.tools.log_parser"),
            target_id="game_logs",
            on_activate_cb=log_parser_cb,
            tooltip_text=translate("ui.navigation.sidebar.tools.log_parser_tooltip"),
        )
        self.troubleshooting_row = _make_view_nav_item(
            icons.TROUBLESHOOTER,
            translate("ui.navigation.sidebar.tools.troubleshooting"),
            target_id="troubleshoot",
            on_activate_cb=troubleshoot_cb,
            tooltip_text=translate("ui.navigation.sidebar.tools.troubleshooting_tooltip"),
        )
        self.analytics_row = _make_view_nav_item(
            icons.ANALYTICS,
            translate("ui.navigation.sidebar.tools.analytics"),
            target_id="analytics",
            on_activate_cb=analytics_cb,
            tooltip_text=translate("ui.navigation.sidebar.tools.analytics_tooltip"),
        )

    def set_conflict_badge_count(self, count: int) -> None:
        """Update the conflict count badge on the Deployment Health row."""
        if count > 0:
            self.conflict_badge.set_label(str(count))
            self.conflict_badge.set_visible(True)
        else:
            self.conflict_badge.set_visible(False)

    def set_missing_deps_badge_count(self, count: int) -> None:
        """Update the missing dependency count badge on the Dependency Analyzer row."""
        if count > 0:
            self.missing_deps_badge.set_label(str(count))
            self.missing_deps_badge.set_visible(True)
        else:
            self.missing_deps_badge.set_visible(False)

    def set_visible(self, visible: bool) -> None:
        """Show or hide all game-specific tool rows in the library sidebar."""
        self.header_row.set_visible(visible)
        self.dep_graph_row.set_visible(visible)
        self.missing_deps_row.set_visible(visible)
        self.conflict_row.set_visible(visible)
        self.deploy_order_row.set_visible(visible)
        self.modding_tools_row.set_visible(visible)
        self.log_parser_row.set_visible(visible)
        self.troubleshooting_row.set_visible(visible)
        self.analytics_row.set_visible(visible)

    def attach_to_list(self, nav_list: Gtk.ListBox) -> None:
        nav_list.append(self.analytics_row)
        nav_list.append(self.header_row)
        nav_list.append(self.dep_graph_row)
        nav_list.append(self.missing_deps_row)
        nav_list.append(self.conflict_row)
        nav_list.append(self.deploy_order_row)
        nav_list.append(self.modding_tools_row)
        nav_list.append(self.log_parser_row)
        nav_list.append(self.troubleshooting_row)
