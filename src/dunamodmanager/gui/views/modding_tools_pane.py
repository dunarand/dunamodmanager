"""Main view pane for managing and executing modding tools and external utilities."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import asdict
from typing import Any

from gi.repository import Adw, Gtk

from dunamodmanager.core.config import config
from dunamodmanager.core.events import GameSelected, event_bus
from dunamodmanager.core.i18n import translate, translate_plural
from dunamodmanager.core.models.tool import Tool
from dunamodmanager.core.models.tool_config import PreconfiguredTool, ToolMatchRule
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.core.services.tool_detection_snapshot import canonical_tool_identity
from dunamodmanager.core.services.tool_runner_service import ToolRunnerService
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.components.adaptive_row import AdaptiveActionRow
from dunamodmanager.gui.components.compact_wrap_box import CompactWrapBox
from dunamodmanager.gui.components.tools import ToolConfigView
from dunamodmanager.gui.constants import LOADING_INDICATOR_DELAY_MS, SPACING_COMPACT
from dunamodmanager.gui.utils.async_helpers import DebounceTimer, run_in_background
from dunamodmanager.gui.utils.desktop import open_path, open_url
from dunamodmanager.gui.utils.markup import make_plain_toast, safe_markup_escape
from dunamodmanager.gui.window.pane_lifecycle import dispose_detached_subtree

logger = logging.getLogger(__name__)


class ModdingToolsPane(Gtk.Box):
    """Full-page view dedicated to configuring, discovering, and executing modding tools."""

    def __init__(self, window: Any, manager: Any, **kwargs: Any) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, **kwargs)
        self.window: Any = window
        self.manager: Any = manager
        win_game = getattr(window, "current_game", None)
        active_gid = (
            win_game
            if isinstance(win_game, str) and win_game
            else (getattr(config, "active_game_id", None) or config.get_active_game_id() or "")
        )
        self.current_game = active_gid
        self._disposed = False
        self._generation = 0
        self._operations: dict[str, int] = {}
        self._loading_delay = DebounceTimer(LOADING_INDICATOR_DELAY_MS)
        self._loaded_game: str | None = None
        self._pending_saves: set[tuple[str, str, str]] = set()
        self._pending_mutations: set[tuple[str, str]] = set()
        self._candidates = "[]"
        self._candidate_revision = 0
        self._launches: dict[str, Any] = {}
        self._launch_busy: set[str] = set()
        self._feedback_tool: str | None = None
        self._discovered_rows: list[Gtk.Widget] = []
        self._registered_rows: list[Gtk.Widget] = []
        self._recommended_rows: list[Gtk.Widget] = []
        self._unsub_game: Any = None

        self.set_hexpand(True)
        self.set_vexpand(True)

        self._build_ui()
        self._connect_signals()

    def _connect_signals(self) -> None:
        self._unsub_game = event_bus.subscribe(
            GameSelected, self._on_game_selected_evt, dispatch_to_ui=True
        )
        self.connect("destroy", self._on_destroy)

    def _on_destroy(self, _widget: Any) -> None:
        if self._disposed:
            return
        self._disposed = True
        self._generation += 1
        self._loading_delay.cancel()
        self._dispose_rows(self.discovered_group, self._discovered_rows)
        self._dispose_rows(self.tools_group, self._registered_rows)
        self._dispose_rows(self.recommended_expander, self._recommended_rows)
        self.tool_config_view.dispose()
        self.tool_config_view.on_save_cb = None
        self.tool_config_view.on_close_cb = None
        for launch in self._launches.values():
            launch.dispose()
        self._launches.clear()
        self._launch_busy.clear()
        self._operations.clear()
        self._candidates = "[]"
        if self._unsub_game:
            self._unsub_game()
            self._unsub_game = None
        self.window = None
        self.manager = None

    def _on_game_selected_evt(self, event: GameSelected) -> None:
        if self._disposed:
            return
        visible = self.window.stack.get_visible_child_name() == "modding_tools"
        self.on_game_changed(event.game_id, reload=visible)

    def _submit(
        self,
        channel: str,
        task: Callable[[], Any],
        done: Callable[[Any], None],
        error: Callable[[Exception], None] | None = None,
        settled: Callable[[], None] | None = None,
    ) -> None:
        if self._disposed:
            return
        generation, game = self._generation, self.current_game
        operation = self._operations.get(channel, 0) + 1
        self._operations[channel] = operation

        def current() -> bool:
            return (
                not self._disposed
                and generation == self._generation
                and game == self.current_game
                and self._operations[channel] == operation
            )

        def success(result: Any) -> None:
            if settled:
                settled()
            if current():
                done(result)

        def failure(exc: Exception) -> None:
            if settled:
                settled()
            if current():
                if error:
                    error(exc)
                else:
                    self._show_error(exc)

        run_in_background(task, on_success=success, on_error=failure)

    def _show_error(self, exc: Exception) -> None:
        self.feedback_banner.set_title(
            translate("ui.modding_tools.operation_failed", error=str(exc))
        )
        self.feedback_banner.set_revealed(True)

    def _dispose_rows(self, container: Any, rows: list[Gtk.Widget]) -> None:
        if not rows:
            return
        root = self.get_root()
        win_root = root if isinstance(root, Gtk.Window) else None
        focus = win_root.get_focus() if win_root is not None else None
        for row in rows:
            if (
                win_root is not None
                and focus is not None
                and (focus is row or focus.is_ancestor(row))
            ):
                win_root.set_focus(None)
                focus = None
            container.remove(row)
            if row.get_parent() is None:
                dispose_detached_subtree(row)
        rows.clear()

    def _clear_discovered(self) -> None:
        self._dispose_rows(self.discovered_group, self._discovered_rows)
        self.discovered_group.set_visible(False)

    def _build_ui(self) -> None:
        self.main_stack = Gtk.Stack()
        self.main_stack.set_transition_type(Gtk.StackTransitionType.SLIDE_LEFT_RIGHT)
        self.main_stack.set_hexpand(True)
        self.main_stack.set_vexpand(True)
        self.append(self.main_stack)

        self.list_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.list_container.set_hexpand(True)
        self.list_container.set_vexpand(True)
        self.main_stack.add_named(self.list_container, "list")

        # ── 1. Top HeaderBar ─────────────────────────────────────────────────
        self.header_bar = Adw.HeaderBar()
        self.header_bar.set_show_start_title_buttons(False)
        self.header_bar.set_show_end_title_buttons(True)

        self.title_widget = Adw.WindowTitle(
            title=translate("ui.modding_tools.title"),
            subtitle="",
        )
        self.header_bar.set_title_widget(self.title_widget)

        # Actions in header
        self.add_btn = icons.create_symbolic_button(
            icons.ADD,
            css_classes=["suggested-action", "header-icon-btn"],
            tooltip_text=translate("ui.modding_tools.add_tool"),
        )
        self.add_btn.remove_css_class("flat")
        self.add_btn.connect("clicked", lambda _: self._open_add_dialog())
        self.header_bar.pack_start(self.add_btn)

        self.scan_btn = icons.create_symbolic_button(
            icons.SCAN,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.modding_tools.scan_tooltip"),
        )
        self.scan_btn.connect("clicked", lambda _: self._scan_installed_mods())
        self.header_bar.pack_start(self.scan_btn)

        self.log_folder_btn = icons.create_symbolic_button(
            icons.OPEN_FOLDER,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.modding_tools.log_folder_tooltip"),
        )
        self.log_folder_btn.connect("clicked", lambda _: self._open_log_folder())
        self.header_bar.pack_end(self.log_folder_btn)

        self.list_container.append(self.header_bar)

        # ── 2. System Readiness Banner ───────────────────────────────────────
        self.readiness_banner = Adw.Banner()
        self.readiness_banner.set_revealed(False)
        self.list_container.append(self.readiness_banner)

        self.flatpak_banner = Adw.Banner()
        self.flatpak_banner.set_revealed(False)
        self.flatpak_banner.set_title(translate("ui.modding_tools.flatpak_warning"))
        self.list_container.append(self.flatpak_banner)

        self.feedback_banner = Adw.Banner()
        self.list_container.append(self.feedback_banner)

        # ── 3. Content Scrolled Window & Stack ────────────────────────────────
        self.stack = Gtk.Stack()
        self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.stack.set_hexpand(True)
        self.stack.set_vexpand(True)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_hexpand(True)
        scrolled.set_vexpand(True)

        self.content_page = Adw.PreferencesPage()
        scrolled.set_child(self.content_page)

        # Discovered Tools Group
        self.discovered_group = Adw.PreferencesGroup(
            title=translate("ui.modding_tools.discovered_group_title"),
            description=translate("ui.modding_tools.discovered_group_desc"),
        )
        self.discovered_group.set_visible(False)
        self.content_page.add(self.discovered_group)

        # Registered Tools Group
        self.tools_group = Adw.PreferencesGroup(
            title=translate("ui.modding_tools.configured_group_title"),
            description=translate("ui.modding_tools.configured_group_desc"),
        )
        self.content_page.add(self.tools_group)

        # Recommended Tools Group
        self.recommended_group = Adw.PreferencesGroup()
        self.recommended_expander = Adw.ExpanderRow()
        self.recommended_expander.set_use_markup(False)
        self.recommended_expander.set_title(translate("ui.modding_tools.recommended_group_title"))
        self.recommended_expander.set_subtitle(translate("ui.modding_tools.recommended_group_desc"))
        self.recommended_expander.add_prefix(icons.create_symbolic_icon(icons.STAR))
        self.recommended_group.add(self.recommended_expander)
        self.content_page.add(self.recommended_group)

        # Empty State
        self.empty_status = Adw.StatusPage()
        self.empty_status.set_icon_name(icons.MODDING_TOOLS)
        self.empty_status.set_title(translate("ui.modding_tools.empty_title"))
        self.empty_status.set_description(translate("ui.modding_tools.empty_desc"))

        empty_actions = CompactWrapBox(spacing=12)
        empty_actions.set_halign(Gtk.Align.CENTER)

        empty_scan_btn = Gtk.Button()
        empty_scan_btn.add_css_class("suggested-action")
        scan_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        scan_box.append(icons.create_symbolic_icon(icons.SCAN))
        self.empty_scan_label = Gtk.Label(label=translate("ui.modding_tools.empty_scan_btn"))
        scan_box.append(self.empty_scan_label)
        empty_scan_btn.set_child(scan_box)
        empty_scan_btn.connect("clicked", lambda _: self._scan_installed_mods())
        empty_actions.append(empty_scan_btn)

        empty_add_btn = Gtk.Button()
        add_btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        add_btn_box.append(icons.create_symbolic_icon(icons.ADD))
        self.empty_add_label = Gtk.Label(label=translate("ui.modding_tools.empty_add_btn"))
        add_btn_box.append(self.empty_add_label)
        empty_add_btn.set_child(add_btn_box)
        empty_add_btn.connect("clicked", lambda _: self._open_add_dialog())
        empty_actions.append(empty_add_btn)

        self.empty_status.set_child(empty_actions)

        # Unsupported State
        self.unsupported_status = Adw.StatusPage()
        self.unsupported_status.set_icon_name(icons.MODDING_TOOLS)
        self.unsupported_status.set_title(translate("ui.modding_tools.unsupported_title"))
        self.unsupported_status.set_description(translate("ui.modding_tools.unsupported_desc"))

        self.stack.add_named(Gtk.Box(), "pending")
        self.loading_status = Adw.StatusPage(title=translate("ui.modding_tools.loading"))
        self.stack.add_named(self.loading_status, "loading")
        self.error_status = Adw.StatusPage(title=translate("ui.modding_tools.load_failed"))
        self.retry = Gtk.Button(label=translate("ui.modding_tools.retry"))
        self.retry.connect("clicked", lambda _: self.load_tools())
        self.error_status.set_child(self.retry)
        self.stack.add_named(self.error_status, "error")
        self.stack.add_named(scrolled, "content")
        self.stack.add_named(self.empty_status, "empty")
        self.stack.add_named(self.unsupported_status, "unsupported")
        self.list_container.append(self.stack)

        # ── 4. In-Page Tool Config Subview ───────────────────────────────────
        self.tool_config_view = ToolConfigView(
            manager=self.manager,
            on_save_cb=self._on_tool_saved,
            on_close_cb=self._on_form_closed,
        )
        self.main_stack.add_named(self.tool_config_view, "form")

    def on_game_changed(self, game_name: str, *, reload: bool = True) -> None:
        """Invalidate all work even when the pane is hidden."""
        if self._disposed:
            return
        self._generation += 1
        self._loading_delay.cancel()
        if self.current_game != game_name:
            self._loaded_game = None
            self.stack.set_visible_child_name("pending")
        self.current_game = game_name
        self._candidates = "[]"
        self._clear_discovered()
        if not reload:
            self._dispose_rows(self.tools_group, self._registered_rows)
            self._dispose_rows(self.recommended_expander, self._recommended_rows)
            self.recommended_group.set_visible(False)
            self.tools_group.set_visible(False)
        self.tool_config_view.invalidate()
        for launch in self._launches.values():
            launch.dispose()
        self._launches.clear()
        self._launch_busy.clear()
        self._feedback_tool = None
        self.scan_btn.set_sensitive(True)
        self.feedback_banner.set_revealed(False)
        self.main_stack.set_visible_child_name("list")
        if reload:
            self.load_tools()

    def refresh_language(self) -> None:
        """Replace pending display work without cancelling saves, launches or form edits."""
        if self._disposed:
            return
        self.title_widget.set_title(translate("ui.modding_tools.title"))
        self.add_btn.set_tooltip_text(translate("ui.modding_tools.add_tool"))
        self.scan_btn.set_tooltip_text(translate("ui.modding_tools.scan_tooltip"))
        self.log_folder_btn.set_tooltip_text(translate("ui.modding_tools.log_folder_tooltip"))
        self.discovered_group.set_title(
            safe_markup_escape(translate("ui.modding_tools.discovered_group_title"))
        )
        self.discovered_group.set_description(
            safe_markup_escape(translate("ui.modding_tools.discovered_group_desc"))
        )
        self.tools_group.set_title(
            safe_markup_escape(translate("ui.modding_tools.configured_group_title"))
        )
        self.tools_group.set_description(
            safe_markup_escape(translate("ui.modding_tools.configured_group_desc"))
        )
        self.recommended_expander.set_title(translate("ui.modding_tools.recommended_group_title"))
        self.recommended_expander.set_subtitle(translate("ui.modding_tools.recommended_group_desc"))
        self.flatpak_banner.set_title(translate("ui.modding_tools.flatpak_warning"))
        self.empty_status.set_title(translate("ui.modding_tools.empty_title"))
        self.empty_status.set_description(
            safe_markup_escape(translate("ui.modding_tools.empty_desc"))
        )
        self.unsupported_status.set_title(translate("ui.modding_tools.unsupported_title"))
        self.unsupported_status.set_description(
            safe_markup_escape(translate("ui.modding_tools.unsupported_desc"))
        )
        self.loading_status.set_title(translate("ui.modding_tools.loading"))
        self.error_status.set_title(translate("ui.modding_tools.load_failed"))
        self.empty_scan_label.set_label(translate("ui.modding_tools.empty_scan_btn"))
        self.empty_add_label.set_label(translate("ui.modding_tools.empty_add_btn"))
        self.retry.set_label(translate("ui.modding_tools.retry"))
        self.tool_config_view.refresh_language()
        self._operations["scan"] = self._operations.get("scan", 0) + 1
        self.load_tools()

    def load_tools(self) -> None:
        """Capture backend state on a worker; recursive discovery stays explicit."""
        manager = self.manager
        if self._disposed or manager is None:
            return
        game = self.current_game
        candidates = self._candidates
        candidate_revision = self._candidate_revision
        self.feedback_banner.set_revealed(False)
        if self._loaded_game != game:
            self.readiness_banner.set_revealed(False)
            self.flatpak_banner.set_revealed(False)
            if self.stack.get_visible_child_name() != "loading":
                self.stack.set_visible_child_name("pending")
                self._loading_delay.start(self.stack.set_visible_child_name, "loading")
        self.scan_btn.set_sensitive(False)
        self.add_btn.set_sensitive(False)

        def task() -> str:
            configured = manager.is_tool_system_configured(game)
            if not configured:
                return json.dumps({"configured": False})
            registered = manager.get_registered_tools(game)
            summaries = manager.db.get_installed_mod_summaries(get_game_domain(game))
            service = manager.tool_discovery_service
            snapshot = service.create_detection_snapshot(
                get_game_domain(game),
                registered_tools=registered,
                installed_mod_summaries=summaries,
            )
            found = [Tool(**item) for item in json.loads(candidates)]
            states = service.get_tool_detection_states(
                get_game_domain(game), snapshot=snapshot, candidates=found
            )
            recommendations = []
            for preset in manager.get_recommended_tools(game):
                state = states[preset.id]
                if not state.registered:
                    local = snapshot.game_local_candidates([preset])
                    recommendations.append(
                        {
                            "preset": asdict(preset),
                            "facts": [
                                key
                                for key in (
                                    "downloaded",
                                    "staged",
                                    "game_local_available",
                                    "runnable",
                                )
                                if getattr(state, key)
                            ],
                            "candidate": asdict(local[0]) if local else None,
                        }
                    )
            reconciled = service.reconcile_candidates(found, registered, snapshot.game_root)
            keys = {canonical_tool_identity(t, snapshot.game_root) for t in registered}
            available = [
                t
                for t in reconciled.tools
                if canonical_tool_identity(t, snapshot.game_root) not in keys
            ]
            return json.dumps(
                {
                    "configured": True,
                    "registered": [asdict(t) for t in registered],
                    "recommendations": recommendations,
                    "health": manager.check_tool_system_health(game),
                    "candidates": [asdict(t) for t in available],
                }
            )

        def done(payload: str) -> None:
            self._loading_delay.cancel()
            data = json.loads(payload)
            self._loaded_game = game
            configured = data["configured"]
            self.add_btn.set_sensitive(configured)
            self.scan_btn.set_sensitive(configured)
            self.log_folder_btn.set_sensitive(configured)
            if not configured:
                self.stack.set_visible_child_name("unsupported")
                return
            health = data["health"]
            self.readiness_banner.set_title(translate("ui.modding_tools.protontricks_missing"))
            self.readiness_banner.set_revealed(not health.get("protontricks_available", False))
            self.flatpak_banner.set_revealed(health.get("flatpak_steam", False))
            self._dispose_rows(self.tools_group, self._registered_rows)
            self._dispose_rows(self.recommended_expander, self._recommended_rows)
            for item in data["registered"]:
                row = self._create_tool_row(Tool(**item))
                self.tools_group.add(row)
                self._registered_rows.append(row)
            for item in data["recommendations"]:
                preset = item["preset"]
                preset["match"] = ToolMatchRule(**preset["match"])
                candidate = Tool(**item["candidate"]) if item["candidate"] else None
                row = self._create_recommended_tool_row(
                    PreconfiguredTool(**preset), item["facts"], candidate
                )
                self.recommended_expander.add_row(row)
                self._recommended_rows.append(row)
            self.recommended_group.set_visible(bool(self._recommended_rows))
            self.tools_group.set_visible(bool(self._registered_rows))
            self.recommended_expander.set_expanded(not self._registered_rows)
            if candidate_revision == self._candidate_revision:
                self._render_candidates(json.dumps(data["candidates"]))
            self._update_content_state()

        def failed(exc: Exception) -> None:
            self._loading_delay.cancel()
            self._loaded_game = None
            self.error_status.set_description(safe_markup_escape(str(exc)))
            self.stack.set_visible_child_name("error")
            self._show_error(exc)

        self._submit("load", task, done, failed)

    def _update_content_state(self) -> None:
        populated = self._registered_rows or self._recommended_rows or self._discovered_rows
        self.stack.set_visible_child_name("content" if populated else "empty")

    def _create_recommended_tool_row(
        self,
        tool_cfg: PreconfiguredTool,
        facts: list[str] | None = None,
        candidate: Tool | None = None,
    ) -> AdaptiveActionRow:
        row = AdaptiveActionRow()
        row.set_title(safe_markup_escape(tool_cfg.name))
        details = [tool_cfg.description] if tool_cfg.description else []
        details.extend(translate(f"ui.modding_tools.availability.{fact}") for fact in (facts or []))
        row.set_subtitle(safe_markup_escape(" • ".join(details)))

        icon = icons.create_symbolic_icon(icons.TERMINAL)
        row.add_prefix(icon)

        actions_box = CompactWrapBox(spacing=SPACING_COMPACT)
        actions_box.set_valign(Gtk.Align.CENTER)

        game_domain = get_game_domain(self.current_game)
        url = tool_cfg.get_url(game_domain)
        if url:
            url_btn = icons.create_symbolic_button(
                icons.OPEN_IN_BROWSER,
                css_classes=["image-button"],
                tooltip_text=translate("ui.modding_tools.row.open_url_tooltip"),
            )
            url_btn.set_valign(Gtk.Align.CENTER)
            url_btn.connect("clicked", lambda _, u=url: open_url(u))
            actions_box.append(url_btn)
            row.url_btn = url_btn

        config_btn = icons.create_symbolic_button(
            icons.ADD,
            css_classes=["image-button"],
            tooltip_text=translate("ui.modding_tools.row.configure_tooltip"),
        )
        config_btn.set_valign(Gtk.Align.CENTER)
        config_btn.connect(
            "clicked",
            lambda _, t=tool_cfg, c=candidate: (
                self._open_edit_dialog(c) if c else self._open_add_dialog(pre_fill=t)
            ),
        )
        actions_box.append(config_btn)
        row.config_btn = config_btn

        row.actions_box = actions_box
        row.add_action(actions_box)

        return row

    def _create_tool_row(self, tool: Tool) -> AdaptiveActionRow:
        row = AdaptiveActionRow()
        row.set_title(safe_markup_escape(tool.name))

        sub_parts: list[str] = [tool.executable_path]
        sub_parts.append(translate("ui.modding_tools.row.runner", runner=tool.runner_type))
        sub_parts.append(
            translate("ui.modding_tools.row.strategy", strategy=tool.deployment_strategy)
        )
        if tool.is_pre_launch:
            sub_parts.append(translate("ui.modding_tools.row.pre_launch"))
        if tool.is_post_launch:
            sub_parts.append(translate("ui.modding_tools.row.post_launch"))

        row.set_subtitle(safe_markup_escape(" • ".join(sub_parts)))

        icon = icons.create_symbolic_icon(icons.TERMINAL)
        row.add_prefix(icon)

        actions_box = CompactWrapBox(spacing=SPACING_COMPACT)
        actions_box.set_valign(Gtk.Align.CENTER)

        # Launch button
        launch_btn = Gtk.Button(
            child=icons.create_symbolic_button_content(
                icons.LAUNCH, translate("ui.modding_tools.row.launch_btn")
            )
        )
        launch_btn.set_sensitive(tool.tool_id not in self._launch_busy)
        launch_btn.add_css_class("suggested-action")
        launch_btn.set_valign(Gtk.Align.CENTER)
        launch_btn.connect("clicked", lambda _, t=tool: self._launch_tool(t))
        actions_box.append(launch_btn)

        # View log button
        log_btn = icons.create_symbolic_button(
            icons.OPEN_LOGS,
            css_classes=["image-button"],
            tooltip_text=translate("ui.modding_tools.row.view_log_tooltip"),
        )
        log_btn.set_valign(Gtk.Align.CENTER)
        log_btn.connect("clicked", lambda _, t=tool: self._view_tool_log(t))
        actions_box.append(log_btn)

        # Edit button
        edit_btn = icons.create_symbolic_button(
            icons.EDIT,
            css_classes=["image-button"],
            tooltip_text=translate("ui.modding_tools.row.edit_tooltip"),
        )
        edit_btn.set_valign(Gtk.Align.CENTER)
        edit_btn.connect("clicked", lambda _, t=tool: self._open_edit_dialog(t))
        actions_box.append(edit_btn)

        # Delete button
        del_btn = icons.create_symbolic_button(
            icons.DELETE,
            css_classes=["image-button"],
            tooltip_text=translate("ui.modding_tools.row.delete_tooltip"),
        )
        del_btn.set_valign(Gtk.Align.CENTER)
        del_btn.connect("clicked", lambda _, t=tool: self._confirm_delete_tool(t))
        actions_box.append(del_btn)

        row.tool_id = tool.tool_id
        row.actions_box = actions_box
        row.launch_btn = launch_btn
        row.log_btn = log_btn
        row.edit_btn = edit_btn
        row.del_btn = del_btn
        row.add_action(actions_box)

        return row

    def _scan_installed_mods(self) -> None:
        """Explicit library scan, reconciled by game/source/executable identity."""
        manager = self.manager
        if self._disposed or manager is None:
            return
        game = self.current_game
        self.scan_btn.set_sensitive(False)
        self.feedback_banner.set_title(translate("ui.modding_tools.scanning"))
        self.feedback_banner.set_revealed(True)

        def task() -> str:
            service = manager.tool_discovery_service
            found = manager.discover_all_staged_tools(game)
            registered = manager.get_registered_tools(game)
            snapshot = service.create_detection_snapshot(
                get_game_domain(game), registered_tools=registered
            )
            result = service.reconcile_candidates(found, registered, snapshot.game_root)
            keys = {canonical_tool_identity(t, snapshot.game_root) for t in registered}
            return json.dumps(
                [
                    asdict(t)
                    for t in result.tools
                    if canonical_tool_identity(t, snapshot.game_root) not in keys
                ]
            )

        def done(payload: str) -> None:
            self.scan_btn.set_sensitive(True)
            self.feedback_banner.set_revealed(False)
            self._candidates = payload
            self._candidate_revision += 1
            self._render_candidates(payload)
            self._update_content_state()
            count = len(self._discovered_rows)
            self._show_toast(
                translate_plural("ui.modding_tools.toasts.discovered_candidates", count)
                if count
                else translate("ui.modding_tools.toasts.no_candidates")
            )

        def failed(exc: Exception) -> None:
            self._show_error(exc)

        def settled() -> None:
            if not self._disposed:
                self.scan_btn.set_sensitive(True)
                self.feedback_banner.set_revealed(False)

        self._submit("scan", task, done, failed, settled)

    def _render_candidates(self, payload: str) -> None:
        self._clear_discovered()
        for item in json.loads(payload):
            candidate = Tool(**item)
            row = AdaptiveActionRow()
            row.set_use_markup(False)
            row.set_title(candidate.name)
            row.set_subtitle(candidate.executable_path)
            row.add_prefix(icons.create_symbolic_icon(icons.SCAN))
            button = Gtk.Button(label=translate("ui.modding_tools.row.register_btn"))
            button.set_valign(Gtk.Align.CENTER)
            button.connect("clicked", lambda _, c=candidate: self._register_candidate(c))
            row.add_action(button)
            self.discovered_group.add(row)
            self._discovered_rows.append(row)
        self.discovered_group.set_visible(bool(self._discovered_rows))

    def _register_candidate(self, candidate: Tool) -> None:
        self._save_tool(candidate, "ui.modding_tools.toasts.registered")

    def _launch_tool(self, tool: Tool) -> None:
        from dunamodmanager.gui.components.tools.tool_operations import ToolLaunchFeedback

        if tool.tool_id in self._launch_busy or self._disposed:
            return
        self._feedback_tool = tool.tool_id
        if previous := self._launches.pop(tool.tool_id, None):
            previous.dispose()
        generation = self._generation

        def feedback(message: str) -> None:
            if (
                not self._disposed
                and generation == self._generation
                and self._feedback_tool == tool.tool_id
            ):
                self.feedback_banner.set_title(message)
                self.feedback_banner.set_revealed(True)

        def busy(active: bool) -> None:
            if self._disposed or generation != self._generation:
                return
            if active:
                self._launch_busy.add(tool.tool_id)
            else:
                self._launch_busy.discard(tool.tool_id)
            for row in self._registered_rows:
                if row.tool_id == tool.tool_id:
                    row.launch_btn.set_sensitive(not active)

        launch = ToolLaunchFeedback(self.manager, feedback, busy)
        self._launches[tool.tool_id] = launch
        launch.launch(tool)

    def _view_tool_log(self, tool: Tool) -> None:
        game = tool.game_id or self.current_game

        def task() -> str | None:
            path = ToolRunnerService.get_tool_log_path(game, tool.tool_id)
            return str(path) if path.exists() else None

        def done(path: str | None) -> None:
            if path:
                open_path(path)
            else:
                self._show_toast(translate("ui.modding_tools.toasts.no_execution_log"))

        self._submit("log", task, done)

    def _open_log_folder(self) -> None:
        self._submit("log", lambda: str(ToolRunnerService.get_tool_log_dir()), open_path)

    def _open_add_dialog(self, pre_fill: PreconfiguredTool | None = None) -> None:
        self._open_form(pre_fill=pre_fill)

    def _open_edit_dialog(self, tool: Tool) -> None:
        self._open_form(tool=tool)

    def _open_form(
        self, *, tool: Tool | None = None, pre_fill: PreconfiguredTool | None = None
    ) -> None:
        manager = self.manager
        if self._disposed or manager is None:
            return
        self.tool_config_view.invalidate()
        game = self.current_game

        def task() -> str:
            return json.dumps(manager.db.get_installed_mod_summaries(get_game_domain(game)))

        def done(payload: str) -> None:
            summaries = json.loads(payload)
            self.tool_config_view.save_btn.set_sensitive(True)
            if tool:
                self.tool_config_view.setup_edit_tool(tool, summaries)
            else:
                self.tool_config_view.setup_new_tool(game, summaries, preconfigured=pre_fill)
            self.main_stack.set_visible_child_name("form")
            self.feedback_banner.set_revealed(False)

        self.feedback_banner.set_title(translate("ui.modding_tools.loading"))
        self.feedback_banner.set_revealed(True)
        self._submit("form", task, done)

    def _on_form_closed(self) -> None:
        self._operations["form"] = self._operations.get("form", 0) + 1
        self.tool_config_view.invalidate()
        self.main_stack.set_visible_child_name("list")

    def _on_tool_saved(self, tool: Tool) -> None:
        self._save_tool(tool, "ui.modding_tools.toasts.saved")

    def _save_tool(self, tool: Tool, message_key: str) -> None:
        manager = self.manager
        if tool.game_id != get_game_domain(self.current_game) or self._disposed or manager is None:
            return
        key = canonical_tool_identity(tool)
        mutation = (tool.game_id, tool.tool_id)
        if key in self._pending_saves or mutation in self._pending_mutations:
            return
        self._pending_saves.add(key)
        self._pending_mutations.add(mutation)
        payload = json.dumps(asdict(tool))
        form_operation = self._operations.get("form", 0)
        owns_form = self.main_stack.get_visible_child_name() == "form"

        def same_form() -> bool:
            return owns_form and self._operations.get("form", 0) == form_operation

        # Invalidate list/scan work that predates the mutation.
        self.scan_btn.set_sensitive(True)
        self._operations["scan"] = self._operations.get("scan", 0) + 1
        self._operations["load"] = self._operations.get("load", 0) + 1
        if owns_form:
            self.tool_config_view.save_btn.set_sensitive(False)

        def task() -> None:
            manager.save_tool(Tool(**json.loads(payload)))

        def settled() -> None:
            self._pending_saves.discard(key)
            self._pending_mutations.discard(mutation)

        def done(_: None) -> None:
            if same_form():
                self.tool_config_view.save_btn.set_sensitive(True)
                self._on_form_closed()
            # i18n-keys: ui.modding_tools.toasts.saved, ui.modding_tools.toasts.registered
            self._show_toast(translate(message_key, name=tool.name))
            self.load_tools()

        def failed(exc: Exception) -> None:
            self._show_error(exc)
            if same_form():
                self.tool_config_view.save_btn.set_sensitive(True)
                self.tool_config_view.banner.set_title(str(exc))
                self.tool_config_view.banner.set_revealed(True)

        self._submit(f"save:{tool.tool_id}", task, done, failed, settled)

    def _confirm_delete_tool(self, tool: Tool) -> None:
        """Confirm with the user before deleting a registered modding tool."""
        if self._disposed:
            return
        heading = translate("ui.modding_tools.row.delete_tooltip")
        body = f"{tool.name}\n{tool.executable_path}" if tool.executable_path else tool.name
        dialog = Adw.AlertDialog.new(heading, body)
        dialog.add_response("cancel", translate("ui.common.cancel"))
        dialog.add_response("delete", translate("ui.common.delete"))
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        target_game = self.current_game
        generation = self._generation
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def _on_response(_dlg: Any, response: str) -> None:
            if self._disposed or self._generation != generation or self.current_game != target_game:
                return
            if response == "delete":
                self._delete_tool(tool)

        dialog.connect("response", _on_response)
        root = self.get_root()
        parent = (
            root
            if isinstance(root, Gtk.Window)
            else (self.window if isinstance(self.window, Gtk.Window) else None)
        )
        dialog.present(parent)

    def _delete_tool(self, tool: Tool) -> None:
        manager = self.manager
        if self._disposed or manager is None:
            return
        game = self.current_game
        mutation = (get_game_domain(game), tool.tool_id)
        if mutation in self._pending_mutations:
            return
        self._pending_mutations.add(mutation)
        self.scan_btn.set_sensitive(True)
        self._operations["scan"] = self._operations.get("scan", 0) + 1
        self._operations["load"] = self._operations.get("load", 0) + 1

        def task() -> bool:
            return manager.delete_tool(game, tool.tool_id)

        def done(_: bool) -> None:
            self._show_toast(translate("ui.modding_tools.toasts.deleted", name=tool.name))
            self.load_tools()

        self._submit(
            f"delete:{tool.tool_id}",
            task,
            done,
            settled=lambda: self._pending_mutations.discard(mutation),
        )

    def _show_toast(self, message: str) -> None:
        if hasattr(self.window, "show_toast"):
            self.window.show_toast(message)
        elif hasattr(self.window, "toast_overlay"):
            self.window.toast_overlay.add_toast(make_plain_toast(message))
