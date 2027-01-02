"""Deployment Health and Conflict Analysis View.

Provides a dedicated full-page presentation view for inspecting physical file collisions,
variant warnings, and deployment integrity / repair issues.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable, Sequence
from typing import Any

import gi  # type: ignore

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from pathlib import Path

from gi.repository import Adw, GLib, Gtk, Pango  # type: ignore

from dunamodmanager.core.config import config
from dunamodmanager.core.events import (
    GameSelected,
    ModStatusChanged,
    ProfileActivated,
    event_bus,
)
from dunamodmanager.core.i18n import translate, translate_plural
from dunamodmanager.core.models.mod_component import ModComponent
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.core.services.conflict_service import (
    CollisionType,
    DeploymentHealthReport,
    FileCollision,
)
from dunamodmanager.core.services.repair_service import RepairService
from dunamodmanager.core.staging import build_staging_index, get_mod_staging_dir
from dunamodmanager.core.verifier import (
    GameScanReport,
    ModVerificationIssue,
    verify_game_deployment,
)
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.components.adaptive_row import AdaptiveActionRow
from dunamodmanager.gui.components.compact_wrap_box import CompactWrapBox
from dunamodmanager.gui.models import ModItem
from dunamodmanager.gui.utils.async_helpers import DebounceTimer, run_in_background
from dunamodmanager.gui.utils.markup import make_plain_toast, safe_markup_escape
from dunamodmanager.gui.utils.text_overflow import TextKind, configure_label_overflow

logger = logging.getLogger(__name__)


class DeploymentHealthPane(Gtk.Box):
    """Full-page view for inspecting and resolving mod deployment collisions and health."""

    INITIAL_RENDER_CHUNK: int = 20
    PROGRESSIVE_RENDER_CHUNK: int = 25

    def __init__(self, window: Any, manager: Any, **kwargs: Any) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0, **kwargs)
        self.window: Any = window
        self.manager: Any = manager
        self._current_game: str = ""
        self._needs_game_refresh: bool = False

        self._current_report: DeploymentHealthReport | None = None
        self._current_scan_report: GameScanReport | None = None
        self._mod_titles: dict[str, str] = {}
        self._current_filter: str = "all"
        self._unsub_callbacks: list[Callable[[], None]] = []

        self._collision_rows: list[Adw.ExpanderRow] = []
        self._variant_rows: list[Adw.PreferencesRow] = []
        self._repair_rows: list[AdaptiveActionRow] = []
        self._collision_row_map: dict[str, Adw.ExpanderRow] = {}
        self._collision_group_row_map: dict[tuple[str, ...], Adw.ExpanderRow] = {}
        self._variant_row_map: dict[str, Adw.ExpanderRow] = {}
        self._variant_group_row_map: dict[tuple[str, ...], Adw.ExpanderRow] = {}

        self._collisions_expanded: bool = True
        self._variants_expanded: bool = True
        self._repairs_expanded: bool = True

        self._progressive_load_source_id: int = 0
        self._render_request_id: int = 0
        self._is_scanning: bool = False
        self._active_mutations: int = 0
        self._scan_generation = 0
        self._destroyed = False
        self._needs_refresh: bool = False
        self._status_debounce: DebounceTimer = DebounceTimer(300)
        self._badge_size_group: Gtk.SizeGroup = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        self._action_size_group: Gtk.SizeGroup = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        self._end_size_group: Gtk.SizeGroup = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        self._repair_ignore_size_group: Gtk.SizeGroup = Gtk.SizeGroup(
            mode=Gtk.SizeGroupMode.HORIZONTAL
        )
        self._repair_btn_size_group: Gtk.SizeGroup = Gtk.SizeGroup(
            mode=Gtk.SizeGroupMode.HORIZONTAL
        )

        self._build_ui()
        self._connect_signals()

    @property
    def current_game(self) -> str:
        if self._current_game:
            return self._current_game
        if hasattr(self.manager, "config") and hasattr(self.manager.config, "get_active_game_id"):
            return self.manager.config.get_active_game_id()
        return config.get_active_game_id()

    @current_game.setter
    def current_game(self, val: str) -> None:
        self._current_game = val

    def _cancel_progressive_render(self) -> None:
        self._render_request_id += 1
        if getattr(self, "_progressive_load_source_id", 0) != 0:
            try:
                GLib.source_remove(self._progressive_load_source_id)
            except Exception as e:
                logger.debug("Failed to remove health render source: %s", e)
            self._progressive_load_source_id = 0

    def _reset_size_groups(self) -> None:
        self._badge_size_group = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        self._action_size_group = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        self._end_size_group = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        self._repair_ignore_size_group = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        self._repair_btn_size_group = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)

    def _reset_to_initial(self) -> bool:
        if self._destroyed:
            return False
        self._scan_generation += 1
        self._is_scanning = False
        self._scan_btn.set_sensitive(True)
        self._initial_scan_btn.set_sensitive(True)
        self._scan_spinner.stop()
        self._scan_spinner.set_visible(False)
        self._scan_icon.set_visible(True)
        self._scan_btn.set_tooltip_text(translate("ui.deployment_health.scan_button"))
        self._cancel_progressive_render()
        self._current_report = None
        self._current_scan_report = None
        self._mod_titles.clear()
        self._empty_page.set_title(translate("ui.deployment_health.initial_title"))
        self._empty_page.set_description(translate("ui.deployment_health.initial_description"))
        if self._empty_page.get_child() is not self._initial_scan_btn:
            self._empty_page.set_child(self._initial_scan_btn)
        self._empty_page.set_visible(True)
        self._filter_bar.set_visible(False)
        self._collisions_group.set_visible(False)
        self._variants_group.set_visible(False)
        self._repairs_group.set_visible(False)

        for row in self._collision_rows:
            self._collisions_group.remove(row)
        self._collision_rows.clear()
        self._collision_row_map.clear()
        self._collision_group_row_map.clear()

        for row in self._variant_rows:
            self._variants_group.remove(row)
        self._variant_rows.clear()
        self._variant_row_map.clear()
        self._variant_group_row_map.clear()

        for row in self._repair_rows:
            self._repairs_group.remove(row)
        self._repair_rows.clear()
        self._reset_size_groups()
        return False

    def on_game_changed(self, game_name: str) -> None:
        """Called when active game changes in MainWindow."""
        if self._destroyed:
            return
        self._scan_generation += 1
        self._is_scanning = False
        self.current_game = game_name
        self._reset_to_initial()

    def _build_ui(self) -> None:
        # ── 1. Top HeaderBar ─────────────────────────────────────────────────
        self.header_bar = Adw.HeaderBar()
        self.header_bar.set_show_start_title_buttons(False)
        self.header_bar.set_show_end_title_buttons(True)

        self.title_widget = Adw.WindowTitle(
            title=translate("ui.deployment_health.title"),
            subtitle="",
        )
        self.header_bar.set_title_widget(self.title_widget)

        # Scan Button with Spinner (icon-only header button)
        self._scan_btn = Gtk.Button()
        self._scan_btn.add_css_class("flat")
        self._scan_btn.add_css_class("header-icon-btn")
        self._scan_btn.set_tooltip_text(translate("ui.deployment_health.scan_button"))
        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        btn_box.set_halign(Gtk.Align.CENTER)
        btn_box.set_valign(Gtk.Align.CENTER)
        self._scan_icon = icons.create_symbolic_icon(icons.SCAN)
        self._scan_spinner = Gtk.Spinner()
        self._scan_spinner.set_visible(False)
        btn_box.append(self._scan_icon)
        btn_box.append(self._scan_spinner)
        self._scan_btn.set_child(btn_box)
        self._scan_btn.connect("clicked", lambda _: self.run_scan())
        self.header_bar.pack_start(self._scan_btn)

        self.append(self.header_bar)

        # ── Filter Bar ───────────────────────────────────────────────────────
        self._filter_bar = CompactWrapBox(spacing=8)
        self._filter_bar.set_margin_top(8)
        self._filter_bar.set_margin_start(24)
        self._filter_bar.set_margin_end(24)
        self._filter_bar.set_margin_bottom(12)
        self._filter_bar.set_visible(False)

        self._filter_all_btn = Gtk.ToggleButton(
            label=translate("ui.deployment_health.filter_all", count=0)
        )
        self._filter_collisions_btn = Gtk.ToggleButton(
            label=translate("ui.deployment_health.filter_collisions", count=0)
        )
        self._filter_variants_btn = Gtk.ToggleButton(
            label=translate("ui.deployment_health.filter_variants", count=0)
        )
        self._filter_repairs_btn = Gtk.ToggleButton(
            label=translate("ui.deployment_health.filter_repairs", count=0)
        )

        self._filter_all_btn.set_active(True)
        self._filter_all_btn.connect(
            "toggled", lambda b: b.get_active() and self._set_filter("all")
        )
        self._filter_collisions_btn.connect(
            "toggled", lambda b: b.get_active() and self._set_filter("collisions")
        )
        self._filter_variants_btn.connect(
            "toggled", lambda b: b.get_active() and self._set_filter("variants")
        )
        self._filter_repairs_btn.connect(
            "toggled", lambda b: b.get_active() and self._set_filter("repairs")
        )

        # Group toggle buttons
        self._filter_collisions_btn.set_group(self._filter_all_btn)
        self._filter_variants_btn.set_group(self._filter_all_btn)
        self._filter_repairs_btn.set_group(self._filter_all_btn)

        self._filter_bar.append(self._filter_all_btn)
        self._filter_bar.append(self._filter_collisions_btn)
        self._filter_bar.append(self._filter_variants_btn)
        self._filter_bar.append(self._filter_repairs_btn)

        self.append(self._filter_bar)

        # ── Scrolled Content ─────────────────────────────────────────────────
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(1100)
        clamp.set_tightening_threshold(800)
        clamp.set_margin_top(12)
        clamp.set_margin_bottom(24)
        clamp.set_margin_start(16)
        clamp.set_margin_end(16)

        self._content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20)

        # Empty / Initial State
        self._empty_page = Adw.StatusPage()
        self._empty_page.set_icon_name(icons.HEALTHY)
        self._empty_page.set_title(translate("ui.deployment_health.initial_title"))
        self._empty_page.set_description(translate("ui.deployment_health.initial_description"))

        self._initial_scan_btn = Gtk.Button(
            label=translate("ui.deployment_health.btn_initial_scan")
        )
        self._initial_scan_btn.add_css_class("suggested-action")
        self._initial_scan_btn.set_halign(Gtk.Align.CENTER)
        self._initial_scan_btn.connect("clicked", lambda _: self.run_scan())
        self._empty_page.set_child(self._initial_scan_btn)

        self._content_box.append(self._empty_page)

        # Sections - hidden initially
        self._collisions_group = Adw.PreferencesGroup()
        self._collisions_group.set_title(
            safe_markup_escape(translate("ui.deployment_health.section_collisions", count=0))
        )
        self._collisions_group.set_description(
            translate("ui.deployment_health.section_collisions_desc")
        )
        self._collisions_group.set_visible(False)

        self._collisions_toggle_btn = icons.create_symbolic_button(
            icons.CHEVRON_UP,
            css_classes=["flat", "circular"],
            tooltip_text=translate("ui.deployment_health.collapse_section"),
        )
        self._collisions_toggle_btn.set_valign(Gtk.Align.CENTER)
        self._collisions_toggle_btn.connect("clicked", lambda _: self._toggle_section("collisions"))
        if hasattr(self._collisions_group, "set_header_suffix"):
            self._collisions_group.set_header_suffix(self._collisions_toggle_btn)

        self._content_box.append(self._collisions_group)

        self._variants_group = Adw.PreferencesGroup()
        self._variants_group.set_title(
            safe_markup_escape(translate("ui.deployment_health.section_variants", count=0))
        )
        self._variants_group.set_description(
            translate("ui.deployment_health.section_variants_desc")
        )
        self._variants_group.set_visible(False)

        self._variants_toggle_btn = icons.create_symbolic_button(
            icons.CHEVRON_UP,
            css_classes=["flat", "circular"],
            tooltip_text=translate("ui.deployment_health.collapse_section"),
        )
        self._variants_toggle_btn.set_valign(Gtk.Align.CENTER)
        self._variants_toggle_btn.connect("clicked", lambda _: self._toggle_section("variants"))
        if hasattr(self._variants_group, "set_header_suffix"):
            self._variants_group.set_header_suffix(self._variants_toggle_btn)

        self._content_box.append(self._variants_group)

        self._repairs_group = Adw.PreferencesGroup()
        self._repairs_group.set_title(
            safe_markup_escape(translate("ui.deployment_health.section_repairs", count=0))
        )
        self._repairs_group.set_description(translate("ui.deployment_health.section_repairs_desc"))
        self._repairs_group.set_visible(False)

        repairs_suffix_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        repairs_suffix_box.set_valign(Gtk.Align.CENTER)

        self._repair_all_btn = Gtk.Button(
            child=icons.create_symbolic_button_content(
                icons.NEEDS_REPAIR, translate("ui.deployment_health.btn_repair_all")
            )
        )
        self._repair_all_btn.add_css_class("suggested-action")
        self._repair_all_btn.connect("clicked", lambda _: self._on_repair_all())
        self._repair_all_btn.set_visible(False)
        repairs_suffix_box.append(self._repair_all_btn)

        self._repairs_toggle_btn = icons.create_symbolic_button(
            icons.CHEVRON_UP,
            css_classes=["flat", "circular"],
            tooltip_text=translate("ui.deployment_health.collapse_section"),
        )
        self._repairs_toggle_btn.connect("clicked", lambda _: self._toggle_section("repairs"))
        repairs_suffix_box.append(self._repairs_toggle_btn)

        if hasattr(self._repairs_group, "set_header_suffix"):
            self._repairs_group.set_header_suffix(repairs_suffix_box)

        self._content_box.append(self._repairs_group)

        # Generic Modding Tools Banner
        self._tools_group = Adw.PreferencesGroup()
        self._tools_group.set_title(translate("ui.deployment_health.tools_banner_title"))
        self._tools_group.set_description(translate("ui.deployment_health.tools_banner_desc"))

        self._tools_row = AdaptiveActionRow()
        self._tools_row.set_title(
            safe_markup_escape(translate("ui.navigation.sidebar.tools.modding_tools"))
        )
        self._tools_row.set_subtitle(
            safe_markup_escape(translate("ui.navigation.sidebar.tools.modding_tools_tooltip"))
        )
        tools_icon = icons.create_symbolic_icon(icons.MODDING_TOOLS, ["accent"])
        self._tools_row.add_prefix(tools_icon)

        self._tools_btn = Gtk.Button(label=translate("ui.deployment_health.btn_open_modding_tools"))
        self._tools_btn.set_valign(Gtk.Align.CENTER)
        self._tools_btn.connect("clicked", lambda _: self._on_open_modding_tools())
        self._tools_row.add_action(self._tools_btn)
        self._tools_group.add(self._tools_row)

        self._bisector_row = AdaptiveActionRow()
        self._bisector_row.set_title(translate("ui.deployment_health.conflict_bisector_row_title"))
        self._bisector_row.set_subtitle(
            translate("ui.deployment_health.conflict_bisector_row_desc")
        )
        bisector_icon = icons.create_symbolic_icon(icons.START_DIAGNOSTIC, ["accent"])
        self._bisector_row.add_prefix(bisector_icon)

        self._bisector_btn = Gtk.Button(
            label=translate("ui.deployment_health.btn_run_conflict_bisector")
        )
        self._bisector_btn.set_valign(Gtk.Align.CENTER)
        self._bisector_btn.set_tooltip_text(
            translate("ui.deployment_health.btn_run_conflict_bisector_tooltip")
        )
        self._bisector_btn.connect("clicked", lambda _: self._on_run_conflict_bisector())
        self._bisector_row.add_action(self._bisector_btn)
        self._tools_group.add(self._bisector_row)
        self._content_box.append(self._tools_group)
        clamp.set_child(self._content_box)
        scrolled.set_child(clamp)
        self.append(scrolled)

    def _connect_signals(self) -> None:
        self.connect("destroy", self._on_destroy)

        def _on_game(event: GameSelected) -> None:
            game_id = getattr(event, "game_id", "")

            def _apply_game_change() -> bool:
                if self._destroyed:
                    return False
                active_game = config.get_active_game_id()
                if game_id and active_game and game_id != active_game:
                    return False
                if game_id and self._current_game and game_id == self._current_game:
                    return False
                if game_id:
                    self.current_game = game_id
                return self._reset_to_initial()

            GLib.idle_add(_apply_game_change)

        unsub_game = event_bus.subscribe(GameSelected, _on_game)
        self._unsub_callbacks.append(unsub_game)

        def _on_profile(_e: ProfileActivated) -> None:
            GLib.idle_add(self._reset_to_initial)

        unsub_profile = event_bus.subscribe(ProfileActivated, _on_profile)
        self._unsub_callbacks.append(unsub_profile)

        def _on_status(_e: ModStatusChanged) -> None:
            GLib.idle_add(self._on_mod_status_changed)

        unsub_status = event_bus.subscribe(ModStatusChanged, _on_status)
        self._unsub_callbacks.append(unsub_status)

    def _on_mod_status_changed(self) -> bool:
        if self._destroyed or self._current_report is None:
            return False
        stack = getattr(self.window, "stack", None)
        if stack and hasattr(stack, "get_visible_child_name"):
            if stack.get_visible_child_name() != "deployment_health":
                self._needs_refresh = True
                return False
        self._status_debounce.debounce(self.run_scan)
        return False

    def _on_destroy(self, *_args: object) -> None:
        self._destroyed = True
        self._scan_generation += 1
        self._is_scanning = False
        self._cancel_progressive_render()
        self._status_debounce.cancel()
        self._current_report = None
        self._current_scan_report = None
        self._mod_titles.clear()
        self._collision_rows.clear()
        self._variant_rows.clear()
        self._repair_rows.clear()
        self._collision_row_map.clear()
        self._collision_group_row_map.clear()
        self._variant_row_map.clear()
        self._variant_group_row_map.clear()
        for unsub in self._unsub_callbacks:
            try:
                unsub()
            except Exception as e:
                logger.debug("Failed unsubscribing from event bus: %s", e)
        self._unsub_callbacks.clear()
        self.window = None
        self.manager = None

    def _toggle_section(self, section: str) -> None:
        if section == "collisions":
            self._collisions_expanded = not self._collisions_expanded
            expanded = self._collisions_expanded
            btn = self._collisions_toggle_btn
            rows = self._collision_rows
        elif section == "variants":
            self._variants_expanded = not self._variants_expanded
            expanded = self._variants_expanded
            btn = self._variants_toggle_btn
            rows = self._variant_rows
        elif section == "repairs":
            self._repairs_expanded = not self._repairs_expanded
            expanded = self._repairs_expanded
            btn = self._repairs_toggle_btn
            rows = self._repair_rows
        else:
            return

        icon_name = icons.CHEVRON_UP if expanded else icons.CHEVRON_DOWN
        btn.set_child(icons.create_symbolic_icon(icon_name))
        tooltip = (
            translate("ui.deployment_health.collapse_section")
            if expanded
            else translate("ui.deployment_health.expand_section")
        )
        btn.set_tooltip_text(tooltip)
        for r in rows:
            if r.get_visible() != expanded:
                r.set_visible(expanded)

    def _set_filter(self, filter_name: str) -> None:
        self._current_filter = filter_name
        self._apply_filter_visibility()

    def _apply_filter_visibility(self) -> None:
        unresolved_order_cols = (
            [c for c in self._current_report.order_collisions if not c.is_resolved]
            if self._current_report
            else []
        )
        has_collisions = bool(
            self._current_report
            and (self._current_report.physical_collisions or unresolved_order_cols)
        )
        has_variants = bool(self._current_report and self._current_report.variant_collisions)
        has_repairs = bool(
            self._current_scan_report and self._current_scan_report.mods_needing_repair_count > 0
        )

        show_collisions = has_collisions and (self._current_filter in ("all", "collisions"))
        show_variants = has_variants and (self._current_filter in ("all", "variants"))
        show_repairs = has_repairs and (self._current_filter in ("all", "repairs"))

        self._collisions_group.set_visible(show_collisions)
        self._variants_group.set_visible(show_variants)
        self._repairs_group.set_visible(show_repairs)

        total_issues = (
            (len(self._current_report.physical_collisions) if self._current_report else 0)
            + len(unresolved_order_cols)
            + (len(self._current_report.variant_collisions) if self._current_report else 0)
            + (
                self._current_scan_report.mods_needing_repair_count
                if self._current_scan_report
                else 0
            )
        )
        if total_issues == 0:
            self._empty_page.set_title(translate("ui.deployment_health.empty_title"))
            self._empty_page.set_description(translate("ui.deployment_health.empty_description"))
            self._empty_page.set_child(None)
            self._empty_page.set_visible(True)
            self._filter_bar.set_visible(False)
        else:
            self._empty_page.set_visible(False)
            self._filter_bar.set_visible(True)
        self._tools_group.set_visible(True)

    def _on_open_modding_tools(self) -> None:
        if hasattr(self.window, "stack") and self.window.stack:
            self.window.stack.set_visible_child_name("modding_tools")
            if hasattr(self.window, "modding_tools_pane"):
                self.window.modding_tools_pane.load_tools()

    def _on_run_conflict_bisector(self) -> None:
        """Switch to troubleshooting assistant and launch bisector in conflict mode."""
        active_gid = str(self.current_game or "")
        if hasattr(self.window, "stack") and self.window.stack:
            if hasattr(self.window, "library_pane") and hasattr(
                self.window.library_pane, "nav_list"
            ):
                row = getattr(
                    getattr(self.window.library_pane, "tools_section", None),
                    "troubleshooting_row",
                    None,
                )
                if row and self.window.library_pane.nav_list.get_selected_row() != row:
                    self.window.library_pane.nav_list.select_row(row)
            self.window.stack.set_visible_child_name("troubleshoot")
            if hasattr(self.window, "troubleshoot_pane") and self.window.troubleshoot_pane:
                tp = self.window.troubleshoot_pane
                if hasattr(tp, "start_bisection_flow"):
                    tp.start_bisection_flow(mode="conflict", game_id=active_gid or None)
                elif hasattr(tp, "load_config"):
                    tp.load_config(active_gid or None)

    def _on_repair_all(self) -> None:
        if self._destroyed:
            return
        request_game = self.current_game
        generation = self._scan_generation
        report = self._current_scan_report
        if not report or not report.issues_by_mod:
            return

        manager = self.manager
        if manager is None:
            return
        active_game = self.current_game
        repair_ids = list(report.issues_by_mod.keys())

        def _task() -> list[str]:
            repair_service = getattr(manager, "repair_service", None)
            if isinstance(repair_service, RepairService):
                return repair_service.repair_mods_batch(str(active_game), repair_ids, report=report)
            return manager.repair_mods_batch(str(active_game), repair_ids)

        def _on_success(repaired: list[str]) -> None:
            self._active_mutations = max(0, getattr(self, "_active_mutations", 0) - 1)
            if (
                self._destroyed
                or self.current_game != request_game
                or generation != self._scan_generation
            ):
                return
            self._show_toast(
                translate("ui.deployment_health.mod_repaired_all_toast", count=len(repaired))
            )
            for key in repaired:
                to_remove = [
                    r
                    for r in self._repair_rows
                    if getattr(r, "_report_key", getattr(r, "_mod_uid", None)) == key
                ]
                for r in to_remove:
                    self._repairs_group.remove(r)
                    self._repair_rows.remove(r)
                raw_uid = key
                if self._current_scan_report:
                    raw_uid = self._current_scan_report.mod_uids.get(key, key)
                    if key in self._current_scan_report.issues_by_mod:
                        del self._current_scan_report.issues_by_mod[key]
                self._mark_mod_repaired_in_library(raw_uid)
            self._update_counts_and_visibility()

        def _on_error(err: Exception) -> None:
            self._active_mutations = max(0, getattr(self, "_active_mutations", 0) - 1)
            if (
                self._destroyed
                or self.current_game != request_game
                or generation != self._scan_generation
            ):
                return
            logger.error("Failed repairing all mods: %s", err, exc_info=True)
            self._show_toast(
                translate("ui.deployment_health.repair_all_failed_toast", error=str(err))
            )

        self._active_mutations = getattr(self, "_active_mutations", 0) + 1
        try:
            run_in_background(_task, _on_success, _on_error)
        except Exception:
            self._active_mutations = max(0, getattr(self, "_active_mutations", 0) - 1)
            raise

    def run_scan(
        self,
        focus_mod_uid: str | None = None,
        preloaded_scan_report: GameScanReport | None = None,
    ) -> None:
        """Runs conflict analysis and integrity verification asynchronously."""
        active_game = self.current_game
        if self._destroyed or not active_game or self._is_scanning:
            return

        manager = self.manager
        if manager is None:
            return
        self._is_scanning = True
        self._scan_generation += 1
        generation = self._scan_generation
        self._needs_refresh = False

        try:
            game_domain = get_game_domain(str(active_game))
            self._scan_btn.set_sensitive(False)
            self._initial_scan_btn.set_sensitive(False)
            self._scan_icon.set_visible(False)
            self._scan_spinner.set_visible(True)
            self._scan_spinner.start()
            self._scan_btn.set_tooltip_text(translate("ui.deployment_health.scanning"))

            def _task() -> tuple[DeploymentHealthReport, GameScanReport, dict[str, str]]:
                prof = manager.db.profiles.get_active_profile(game_domain)
                profile_id = str(prof["profile_id"]) if prof else "default"
                health_report = manager.conflict_service.scan_for_collisions(
                    game_domain, profile_id
                )
                scan_report = (
                    preloaded_scan_report
                    if preloaded_scan_report is not None
                    else verify_game_deployment(str(active_game), skip_ignored=True)
                )
                titles: dict[str, str] = {}
                selectors: set[str] = set(scan_report.issues_by_mod)
                for collision in (
                    health_report.physical_collisions
                    + health_report.variant_collisions
                    + health_report.order_collisions
                ):
                    selectors.update(collision.competing_selectors)
                    for selector, title in collision.competing_titles.items():
                        if title:
                            titles.setdefault(selector, title)
                for mod_uid, title in scan_report.mod_titles.items():
                    if title:
                        titles.setdefault(mod_uid, title)

                missing_uids = {
                    selector.split("::", 1)[0] for selector in selectors if selector
                } - titles.keys()
                for mod_uid in missing_uids:
                    title = manager.db.mods.get_mod_title(game_domain, mod_uid)
                    if isinstance(title, str) and title:
                        titles[mod_uid] = title
                return health_report, scan_report, titles

            def _on_success(
                result: tuple[DeploymentHealthReport, GameScanReport, dict[str, str]],
            ) -> None:
                if (
                    self._destroyed
                    or self.current_game != active_game
                    or generation != self._scan_generation
                ):
                    return
                self._is_scanning = False
                health_rep, scan_rep, self._mod_titles = result
                self._current_report = health_rep
                self._current_scan_report = scan_rep
                self._render_results(focus_mod_uid=focus_mod_uid)
                self._update_mod_repair_status_in_library(scan_rep.issues_by_mod)
                self._update_mod_conflict_status_in_library(health_rep.unresolved_mods_map)

                self._scan_btn.set_sensitive(True)
                self._initial_scan_btn.set_sensitive(True)
                self._scan_spinner.stop()
                self._scan_spinner.set_visible(False)
                self._scan_icon.set_visible(True)
                self._scan_btn.set_tooltip_text(translate("ui.deployment_health.scan_button"))

                # Update sidebar badge if available
                unresolved = self._get_unresolved_issue_count()
                if hasattr(self.window, "update_conflict_badge"):
                    self.window.update_conflict_badge(unresolved)

                if self._needs_refresh:
                    self._needs_refresh = False
                    self._status_debounce.debounce(self.run_scan)

            def _on_error(err: Exception) -> None:
                if (
                    self._destroyed
                    or self.current_game != active_game
                    or generation != self._scan_generation
                ):
                    return
                self._is_scanning = False
                logger.error("Deployment health scan failed: %s", err, exc_info=True)
                self._scan_btn.set_sensitive(True)
                self._initial_scan_btn.set_sensitive(True)
                self._scan_spinner.stop()
                self._scan_spinner.set_visible(False)
                self._scan_icon.set_visible(True)
                self._scan_btn.set_tooltip_text(translate("ui.deployment_health.scan_button"))

                if self._needs_refresh:
                    self._needs_refresh = False
                    self._status_debounce.debounce(self.run_scan)

            run_in_background(_task, _on_success, _on_error)
        except Exception:
            self._is_scanning = False
            self._scan_btn.set_sensitive(True)
            self._initial_scan_btn.set_sensitive(True)
            self._scan_spinner.stop()
            self._scan_spinner.set_visible(False)
            self._scan_icon.set_visible(True)
            raise

    def _add_collision_group_row(
        self, group_key: tuple[str, ...], group_cols: list[FileCollision]
    ) -> None:
        row = self._create_collision_group_row(group_key, group_cols)
        row.set_visible(self._collisions_expanded)
        self._collisions_group.add(row)
        self._collision_rows.append(row)
        self._collision_group_row_map[group_key] = row
        for col in group_cols:
            self._collision_row_map[col.rel_path] = row

    def _add_variant_mod_row(self, mid: str, mod_variants: list[FileCollision]) -> None:
        row = self._create_variant_mod_row(mid, mod_variants)
        row.set_visible(self._variants_expanded)
        self._variants_group.add(row)
        self._variant_rows.append(row)
        self._variant_row_map[mid] = row
        competing_keys = tuple(
            sorted(dict.fromkeys(k for col in mod_variants for k in col.competing_selectors))
        )
        self._variant_group_row_map[competing_keys] = row

    def _add_repair_issue_row(
        self,
        mid: str,
        mod_title: str,
        file_name: str,
        issue: ModVerificationIssue,
        report_key: str | None = None,
    ) -> None:
        row = self._create_repair_row(mid, mod_title, file_name, issue, report_key=report_key)
        row.set_visible(self._repairs_expanded)
        self._repairs_group.add(row)
        self._repair_rows.append(row)

    def _render_results(self, focus_mod_uid: str | None = None) -> None:
        self._cancel_progressive_render()
        if not self._current_report or not self._current_scan_report:
            return

        collisions = self._current_report.physical_collisions + [
            c for c in self._current_report.order_collisions if not c.is_resolved
        ]
        variants = self._current_report.variant_collisions

        # Group physical collisions by competing mod set
        collisions_by_group: dict[tuple[str, ...], list[FileCollision]] = defaultdict(list)
        for col in collisions:
            key = tuple(sorted(col.competing_selectors))
            collisions_by_group[key].append(col)

        # Group variant collisions by mod
        variants_by_mod: dict[str, list[FileCollision]] = defaultdict(list)
        for var_col in variants:
            mid = (
                var_col.competing_selectors[0].split("::", 1)[0]
                if var_col.competing_selectors
                else ""
            )
            variants_by_mod[mid].append(var_col)

        repairs_count = self._current_scan_report.mods_needing_repair_count
        total_count = len(collisions_by_group) + len(variants_by_mod) + repairs_count

        # Update Filter Button Labels
        self._filter_all_btn.set_label(
            translate("ui.deployment_health.filter_all", count=total_count)
        )
        self._filter_collisions_btn.set_label(
            translate("ui.deployment_health.filter_collisions", count=len(collisions_by_group))
        )
        self._filter_variants_btn.set_label(
            translate("ui.deployment_health.filter_variants", count=len(variants_by_mod))
        )
        self._filter_repairs_btn.set_label(
            translate("ui.deployment_health.filter_repairs", count=repairs_count)
        )

        # Clear and Populate Collisions (grouped by competing mod set)
        self._collisions_group.set_title(
            safe_markup_escape(
                translate("ui.deployment_health.section_collisions", count=len(collisions_by_group))
            )
        )
        for r in self._collision_rows:
            self._collisions_group.remove(r)
        self._collision_rows.clear()
        self._collision_row_map.clear()
        self._collision_group_row_map.clear()

        # Clear and Populate Variants (grouped by mod)
        self._variants_group.set_title(
            safe_markup_escape(
                translate("ui.deployment_health.section_variants", count=len(variants_by_mod))
            )
        )
        for r in self._variant_rows:
            self._variants_group.remove(r)
        self._variant_rows.clear()
        self._variant_row_map.clear()
        self._variant_group_row_map.clear()

        # Clear and Populate Repairs
        self._repairs_group.set_title(
            safe_markup_escape(
                translate("ui.deployment_health.section_repairs", count=repairs_count)
            )
        )
        for r in self._repair_rows:
            self._repairs_group.remove(r)
        self._repair_rows.clear()
        self._reset_size_groups()

        render_tasks: list[Callable[[], None]] = []
        for group_key, group_cols in collisions_by_group.items():
            render_tasks.append(
                lambda gk=group_key, gc=group_cols: self._add_collision_group_row(gk, gc)
            )

        for mid, mod_variants in variants_by_mod.items():
            render_tasks.append(lambda m=mid, mv=mod_variants: self._add_variant_mod_row(m, mv))

        for key, issues in self._current_scan_report.issues_by_mod.items():
            raw_uid = self._current_scan_report.mod_uids.get(key, key)
            mod_title = self._current_scan_report.mod_titles.get(key) or self._resolve_mod_title(
                raw_uid
            )
            file_name = self._current_scan_report.mod_files.get(key, "")
            for issue in issues:
                render_tasks.append(
                    lambda m=raw_uid, mt=mod_title, fn=file_name, iss=issue, rk=key: (
                        self._add_repair_issue_row(m, mt, fn, iss, report_key=rk)
                    )
                )

        self._repair_all_btn.set_visible(repairs_count > 0)
        self._apply_filter_visibility()

        total_tasks = len(render_tasks)
        if total_tasks <= self.INITIAL_RENDER_CHUNK:
            for task in render_tasks:
                task()
            return

        for idx in range(self.INITIAL_RENDER_CHUNK):
            render_tasks[idx]()

        curr_idx = self.INITIAL_RENDER_CHUNK
        req_id = self._render_request_id

        def _chunk_tick() -> bool:
            nonlocal curr_idx
            if req_id != self._render_request_id:
                self._progressive_load_source_id = 0
                return False

            end_idx = min(curr_idx + self.PROGRESSIVE_RENDER_CHUNK, total_tasks)
            for i in range(curr_idx, end_idx):
                render_tasks[i]()

            curr_idx = end_idx
            if curr_idx < total_tasks:
                return True

            self._progressive_load_source_id = 0
            return False

        self._progressive_load_source_id = GLib.idle_add(
            _chunk_tick, priority=GLib.PRIORITY_DEFAULT_IDLE
        )

    def _resolve_mod_title(
        self,
        mod_uid: str,
        collisions: Sequence[FileCollision] | None = None,
        game_id: str | None = None,
    ) -> str:
        """Resolve a friendly mod title from the completed scan."""
        if not mod_uid:
            return ""
        if collisions:
            for c in collisions:
                if (
                    c.competing_titles
                    and mod_uid in c.competing_titles
                    and c.competing_titles[mod_uid]
                ):
                    return c.competing_titles[mod_uid]
        if (
            game_id is None or (self._current_report and self._current_report.game_id == game_id)
        ) and mod_uid in self._mod_titles:
            return self._mod_titles[mod_uid]
        if "::" in mod_uid:
            base_mid, sub_folder = mod_uid.split("::", 1)
            base_title = self._resolve_mod_title(base_mid, collisions, game_id)
            if sub_folder.startswith(f"{base_mid}_"):
                clean_sub = sub_folder[len(base_mid) + 1 :].replace("_", " ")
            else:
                clean_sub = sub_folder.replace("_", " ")
            return f"{base_title} ({clean_sub})" if clean_sub else base_title

        return str(mod_uid)

    def _create_collision_group_row(
        self, competing_selectors: tuple[str, ...], collisions: list[FileCollision]
    ) -> Adw.ExpanderRow:
        row = Adw.ExpanderRow()
        game_id = (
            self._current_report.game_id
            if self._current_report
            else get_game_domain(str(self.current_game))
        )

        mod_titles: list[str] = []
        for mid in competing_selectors:
            title = self._resolve_mod_title(mid, collisions, game_id)
            mod_titles.append(f'"{title}"')
        mods_text = " vs. ".join(mod_titles)
        row.set_title(safe_markup_escape(mods_text))
        row.set_title_lines(1)

        if len(collisions) == 1:
            esc_path = safe_markup_escape(collisions[0].rel_path)
            row.set_subtitle(f"<tt>{esc_path}</tt>")
        else:
            row.set_subtitle(
                safe_markup_escape(
                    translate(
                        "ui.deployment_health.grouped_collision_subtitle",
                        count=len(collisions),
                    )
                )
            )
        row.set_subtitle_lines(1)

        # Winner/conflict status column aligned via SizeGroups without rigid pixel widths
        status_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        status_box.set_valign(Gtk.Align.CENTER)
        status_box.set_halign(Gtk.Align.END)
        status_box.set_hexpand(False)

        action_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        action_box.set_valign(Gtk.Align.CENTER)
        action_box.set_halign(Gtk.Align.END)
        action_box.set_hexpand(False)
        self._action_size_group.add_widget(action_box)
        status_box.append(action_box)

        end_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        end_box.set_valign(Gtk.Align.CENTER)
        end_box.set_halign(Gtk.Align.CENTER)
        end_box.set_hexpand(False)
        self._end_size_group.add_widget(end_box)
        status_box.append(end_box)

        row.add_suffix(status_box)

        # Inner Content: Description & Individual Competing Mod Cards
        inner_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        inner_box.set_margin_top(8)
        inner_box.set_margin_bottom(12)
        inner_box.set_margin_start(16)
        inner_box.set_margin_end(16)

        desc_lbl = Gtk.Label()
        desc_lbl.set_wrap(True)
        desc_lbl.set_halign(Gtk.Align.START)
        desc_lbl.add_css_class("dim-label")
        inner_box.append(desc_lbl)

        # Store widget references on row for in-place updates
        row._competing_selectors = competing_selectors  # type: ignore[attr-defined]
        row._collisions = collisions  # type: ignore[attr-defined]
        row._col = collisions[0]  # type: ignore[attr-defined]
        row._action_box = action_box  # type: ignore[attr-defined]
        row._desc_lbl = desc_lbl  # type: ignore[attr-defined]
        row._mod_action_slots: dict[str, Gtk.Box] = {}  # type: ignore[attr-defined]

        for mid in competing_selectors:
            m_title = self._resolve_mod_title(mid, collisions, game_id)

            mod_card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            mod_card.set_margin_top(4)
            mod_card.set_margin_bottom(4)

            mod_lbl = Gtk.Label(label=m_title)
            mod_lbl.set_halign(Gtk.Align.START)
            mod_lbl.set_hexpand(True)
            mod_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            mod_card.append(mod_lbl)

            action_slot = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
            mod_card.append(action_slot)
            row._mod_action_slots[mid] = action_slot  # type: ignore[attr-defined]

            jump_btn = icons.create_symbolic_button(
                icons.JUMP_TO_MOD,
                tooltip_text=translate("ui.deployment_health.jump_to_mod_tooltip"),
            )
            jump_btn.connect("clicked", lambda _, m=mid: self._on_jump_to_mod(m))
            mod_card.append(jump_btn)

            dis_btn = icons.create_symbolic_button(
                icons.DISABLE,
                css_classes=["flat"],
                tooltip_text=translate("ui.deployment_health.btn_disable_mod", mod=m_title),
            )
            dis_btn.connect("clicked", lambda _, m=mid, t=m_title: self._on_disable_mod(m, t))
            mod_card.append(dis_btn)

            inner_box.append(mod_card)

        # Clashing files list
        files_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        files_box.set_margin_top(6)
        files_box.set_margin_bottom(2)
        for c in collisions:
            f_lbl = Gtk.Label()
            f_lbl.set_markup(f"<tt>{safe_markup_escape(c.rel_path)}</tt>")
            f_lbl.set_halign(Gtk.Align.START)
            f_lbl.set_hexpand(True)
            f_lbl.set_selectable(True)
            files_box.append(f_lbl)
        inner_box.append(files_box)

        row.add_row(inner_box)
        self._refresh_collision_group_row_state(row)
        return row

    @staticmethod
    def _build_conflict_status_indicator(
        *, is_resolved: bool, win_title: str | None = None
    ) -> Gtk.Box:
        """Build a non-interactive status indicator for conflict headers and mod cards."""
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        box.set_valign(Gtk.Align.CENTER)
        box.set_halign(Gtk.Align.END)
        if is_resolved and win_title:
            box.add_css_class("success")
            box.append(icons.create_symbolic_icon(icons.CHOOSE_CONFLICT_WINNER))
            lbl = Gtk.Label(label=win_title)
            configure_label_overflow(
                lbl,
                kind=TextKind.TITLE,
                max_width_chars=24,
                tooltip=win_title,
            )
            box.append(lbl)
        else:
            box.add_css_class("error")
            box.append(icons.create_symbolic_icon(icons.CLASH))
            lbl = Gtk.Label(label=translate("ui.deployment_health.status_unresolved"))
            box.append(lbl)
        return box

    def _refresh_collision_group_row_state(self, row: Adw.ExpanderRow) -> None:
        competing_selectors: tuple[str, ...] = getattr(row, "_competing_selectors", ())
        collisions: list[FileCollision] = getattr(row, "_collisions", [])
        if not collisions and hasattr(row, "_col"):
            collisions = [row._col]  # type: ignore[attr-defined]
            competing_selectors = tuple(sorted(collisions[0].competing_selectors))

        game_id = (
            self._current_report.game_id
            if self._current_report
            else get_game_domain(str(self.current_game))
        )

        winning_selector = next(
            (c.winning_selector for c in collisions if c.winning_selector), None
        )
        is_resolved = any(c.is_resolved for c in collisions) and winning_selector is not None

        action_box: Gtk.Box = row._action_box  # type: ignore[attr-defined]
        while child := action_box.get_first_child():
            action_box.remove(child)

        desc_lbl: Gtk.Label = row._desc_lbl  # type: ignore[attr-defined]

        if is_resolved and winning_selector:
            win_title = self._resolve_mod_title(winning_selector, collisions, game_id)
            action_box.append(
                self._build_conflict_status_indicator(is_resolved=True, win_title=win_title)
            )
            if len(collisions) == 1:
                desc_lbl.set_text(
                    translate("ui.deployment_health.desc_deployed", winning_mod=win_title)
                )
            else:
                desc_lbl.set_text(
                    translate(
                        "ui.deployment_health.desc_deployed_files",
                        winning_mod=win_title,
                        count=len(collisions),
                    )
                )
        else:
            action_box.append(self._build_conflict_status_indicator(is_resolved=False))
            if len(collisions) == 1:
                desc_lbl.set_text(translate("ui.deployment_health.desc_unresolved"))
            else:
                desc_lbl.set_text(
                    translate("ui.deployment_health.desc_unresolved_files", count=len(collisions))
                )

        # Update inner mod card action slots
        action_slots: dict[str, Gtk.Box] = getattr(row, "_mod_action_slots", {})
        for mid, slot in action_slots.items():
            while child := slot.get_first_child():
                slot.remove(child)

            if is_resolved and winning_selector == mid:
                slot.append(
                    self._build_conflict_status_indicator(
                        is_resolved=True,
                        win_title=self._resolve_mod_title(mid, collisions, game_id),
                    )
                )
            else:
                set_win_btn = Gtk.Button(
                    child=icons.create_symbolic_button_content(
                        icons.CHOOSE_CONFLICT_WINNER,
                        translate("ui.deployment_health.btn_set_winner"),
                    )
                )
                set_win_btn.add_css_class("flat")
                set_win_btn.connect(
                    "clicked",
                    lambda _, c=competing_selectors, w=mid: self._on_set_winner_for_group(c, w),
                )
                slot.append(set_win_btn)

    def _create_variant_mod_row(
        self, mid: str, mod_variants: list[FileCollision]
    ) -> Adw.ExpanderRow:
        row = Adw.ExpanderRow()
        game_id = (
            self._current_report.game_id
            if self._current_report
            else get_game_domain(str(self.current_game))
        )
        first_col = mod_variants[0]
        m_title = self._resolve_mod_title(mid, mod_variants, game_id)

        competing_keys = tuple(
            sorted(dict.fromkeys(k for col in mod_variants for k in col.competing_selectors))
        )
        row._competing_keys = competing_keys  # type: ignore[attr-defined]
        row._mod_variants = mod_variants  # type: ignore[attr-defined]

        row.set_title(safe_markup_escape(m_title))
        row.set_title_lines(1)
        if len(mod_variants) == 1:
            esc_path = safe_markup_escape(first_col.rel_path)
            row.set_subtitle(f"<tt>{esc_path}</tt>")
        else:
            sub = translate("ui.deployment_health.variant_row_subtitle", count=len(mod_variants))
            row.set_subtitle(safe_markup_escape(sub))
        row.set_subtitle_lines(1)

        if len(competing_keys) > 1:
            # Multi-package interactive resolution row
            status_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            status_box.set_valign(Gtk.Align.CENTER)
            status_box.set_halign(Gtk.Align.END)
            status_box.set_hexpand(False)

            action_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
            action_box.set_valign(Gtk.Align.CENTER)
            action_box.set_halign(Gtk.Align.END)
            action_box.set_hexpand(False)
            self._action_size_group.add_widget(action_box)
            status_box.append(action_box)

            end_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
            end_box.set_valign(Gtk.Align.CENTER)
            end_box.set_halign(Gtk.Align.CENTER)
            end_box.set_hexpand(False)
            self._end_size_group.add_widget(end_box)

            jump_btn = icons.create_symbolic_button(
                icons.JUMP_TO_MOD,
                tooltip_text=translate("ui.deployment_health.jump_to_mod_files_tooltip"),
            )
            jump_btn.connect("clicked", lambda _: self._on_jump_to_mod(mid, tab="files"))
            end_box.append(jump_btn)
            status_box.append(end_box)

            row.add_suffix(status_box)

            inner_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            inner_box.set_margin_top(8)
            inner_box.set_margin_bottom(12)
            inner_box.set_margin_start(16)
            inner_box.set_margin_end(16)

            desc_lbl = Gtk.Label()
            desc_lbl.set_wrap(True)
            desc_lbl.set_halign(Gtk.Align.START)
            desc_lbl.add_css_class("dim-label")
            inner_box.append(desc_lbl)

            row._action_box = action_box  # type: ignore[attr-defined]
            row._desc_lbl = desc_lbl  # type: ignore[attr-defined]
            row._mod_action_slots = {}  # type: ignore[attr-defined]

            for key in competing_keys:
                pkg_title = self._resolve_mod_title(key, mod_variants, game_id)
                mod_card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
                mod_card.set_margin_top(4)
                mod_card.set_margin_bottom(4)

                mod_lbl = Gtk.Label(label=pkg_title)
                mod_lbl.set_halign(Gtk.Align.START)
                mod_lbl.set_hexpand(True)
                mod_lbl.set_ellipsize(Pango.EllipsizeMode.END)
                mod_card.append(mod_lbl)

                action_slot = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
                mod_card.append(action_slot)
                row._mod_action_slots[key] = action_slot  # type: ignore[attr-defined]

                inner_box.append(mod_card)

            # Clashing files list
            files_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            files_box.set_margin_top(6)
            files_box.set_margin_bottom(2)
            for c in mod_variants:
                f_lbl = Gtk.Label()
                f_lbl.set_markup(f"<tt>{safe_markup_escape(c.rel_path)}</tt>")
                f_lbl.set_halign(Gtk.Align.START)
                f_lbl.set_hexpand(True)
                f_lbl.set_selectable(True)
                files_box.append(f_lbl)
            inner_box.append(files_box)

            row.add_row(inner_box)
            self._refresh_variant_row_state(row)
            return row

        # Fallback single variant row
        status_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        status_box.set_valign(Gtk.Align.CENTER)
        status_box.set_halign(Gtk.Align.END)
        status_box.set_hexpand(False)

        badge_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        badge_box.set_halign(Gtk.Align.CENTER)
        badge_box.set_valign(Gtk.Align.CENTER)
        badge_box.set_hexpand(False)

        badge = Gtk.Label(label=translate("ui.deployment_health.variant_badge"))
        badge.set_halign(Gtk.Align.CENTER)
        badge.set_valign(Gtk.Align.CENTER)
        badge.add_css_class("status-pill")
        badge.add_css_class("warning")
        badge.add_css_class("status-pill-warning")
        badge.add_css_class("mod-status-warning")
        badge_box.append(badge)
        self._badge_size_group.add_widget(badge_box)
        status_box.append(badge_box)

        action_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        action_box.set_valign(Gtk.Align.CENTER)
        action_box.set_hexpand(False)
        self._action_size_group.add_widget(action_box)
        status_box.append(action_box)

        end_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        end_box.set_valign(Gtk.Align.CENTER)
        end_box.set_halign(Gtk.Align.CENTER)
        end_box.set_hexpand(False)
        self._end_size_group.add_widget(end_box)

        jump_btn = icons.create_symbolic_button(
            icons.JUMP_TO_MOD,
            tooltip_text=translate("ui.deployment_health.jump_to_mod_files_tooltip"),
        )
        jump_btn.connect("clicked", lambda _: self._on_jump_to_mod(mid, tab="files"))
        end_box.append(jump_btn)
        status_box.append(end_box)

        row.add_suffix(status_box)

        inner_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        inner_box.set_margin_top(8)
        inner_box.set_margin_bottom(12)
        inner_box.set_margin_start(16)
        inner_box.set_margin_end(16)

        hint_lbl = Gtk.Label(label=translate("ui.deployment_health.variant_resolution_hint"))
        hint_lbl.set_wrap(True)
        hint_lbl.set_halign(Gtk.Align.START)
        hint_lbl.add_css_class("dim-label")
        inner_box.append(hint_lbl)

        for col in mod_variants:
            file_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            file_lbl = Gtk.Label()
            file_lbl.set_markup(f"<tt>{safe_markup_escape(col.rel_path)}</tt>")
            file_lbl.set_halign(Gtk.Align.START)
            file_lbl.set_hexpand(True)
            file_box.append(file_lbl)
            inner_box.append(file_box)

        row.add_row(inner_box)
        return row

    def _refresh_variant_row_state(self, row: Adw.ExpanderRow) -> None:
        competing_keys: tuple[str, ...] = getattr(row, "_competing_keys", ())
        mod_variants: list[FileCollision] = getattr(row, "_mod_variants", [])
        if not mod_variants or len(competing_keys) <= 1:
            return

        game_id = (
            self._current_report.game_id
            if self._current_report
            else get_game_domain(str(self.current_game))
        )

        winning_key = next((c.winning_selector for c in mod_variants if c.winning_selector), None)
        is_resolved = any(c.is_resolved for c in mod_variants) and winning_key is not None

        action_box: Gtk.Box | None = getattr(row, "_action_box", None)
        desc_lbl: Gtk.Label | None = getattr(row, "_desc_lbl", None)
        if not action_box:
            return

        while child := action_box.get_first_child():
            action_box.remove(child)

        if is_resolved and winning_key:
            win_title = self._resolve_mod_title(winning_key, mod_variants, game_id)
            action_box.append(
                self._build_conflict_status_indicator(is_resolved=True, win_title=win_title)
            )
            if desc_lbl:
                desc_lbl.set_text(
                    translate("ui.deployment_health.desc_deployed", winning_mod=win_title)
                )
        else:
            action_box.append(self._build_conflict_status_indicator(is_resolved=False))
            if desc_lbl:
                desc_lbl.set_text(
                    translate("ui.deployment_health.desc_unresolved_files", count=len(mod_variants))
                )

        # Update inner card action slots
        action_slots: dict[str, Gtk.Box] = getattr(row, "_mod_action_slots", {})
        for key, slot in action_slots.items():
            while child := slot.get_first_child():
                slot.remove(child)

            if is_resolved and winning_key == key:
                slot.append(
                    self._build_conflict_status_indicator(
                        is_resolved=True,
                        win_title=self._resolve_mod_title(key, mod_variants, game_id),
                    )
                )
            else:
                set_win_btn = Gtk.Button(
                    child=icons.create_symbolic_button_content(
                        icons.CHOOSE_CONFLICT_WINNER,
                        translate("ui.deployment_health.btn_set_winner"),
                    )
                )
                set_win_btn.add_css_class("flat")
                set_win_btn.connect(
                    "clicked",
                    lambda _, c=competing_keys, w=key: self._on_set_winner_for_group(c, w),
                )
                slot.append(set_win_btn)

    def _create_repair_row(
        self,
        mod_uid: str,
        title: str,
        file_name: str,
        issue: Any,
        report_key: str | None = None,
    ) -> AdaptiveActionRow:
        row = AdaptiveActionRow()
        row._mod_uid = mod_uid  # type: ignore[attr-defined]
        row._report_key = report_key or mod_uid  # type: ignore[attr-defined]
        row._file_name = file_name  # type: ignore[attr-defined]
        row.set_use_markup(True)
        row.set_title(
            f"<tt>{safe_markup_escape(issue.rel_path)}</tt>"
            if issue.rel_path
            else safe_markup_escape(title)
        )
        row.set_title_lines(1)
        if issue.issue_type == "missing_staging":
            issue_text = translate("ui.deployment_health.issue_missing_staging")
        elif issue.issue_type == "empty_staging":
            issue_text = translate("ui.deployment_health.issue_empty_staging")
        elif issue.issue_type == "missing_deployment_root":
            issue_text = translate("ui.deployment_health.issue_missing_deployment_root")
        elif issue.issue_type == "manifest_unreadable":
            issue_text = translate("ui.deployment_health.issue_manifest_unreadable")
        elif issue.issue_type == "unsupported_strategy":
            issue_text = translate("ui.deployment_health.issue_unsupported_strategy")
        elif issue.issue_type == "invalid_file_type":
            issue_text = translate("ui.deployment_health.issue_invalid_file_type")
        else:
            issue_text = translate("ui.deployment_health.issue_modified_link")
        issue_label = safe_markup_escape(issue_text)
        row.set_subtitle(
            f"{safe_markup_escape(title)} — {issue_label}" if issue.rel_path else issue_label
        )
        row.set_subtitle_lines(1)

        btn_box = CompactWrapBox(spacing=12)
        btn_box.set_valign(Gtk.Align.CENTER)
        btn_box.set_halign(Gtk.Align.END)
        btn_box.set_hexpand(False)

        ignore_btn = icons.create_symbolic_button(
            icons.IGNORED_DEPENDENCY,
            tooltip_text=translate("ui.deployment_health.ignore_tooltip"),
        )
        ignore_btn.connect(
            "clicked",
            lambda _, m=mod_uid, rk=report_key or mod_uid: self._on_ignore_item(m, report_key=rk),
        )
        self._repair_ignore_size_group.add_widget(ignore_btn)
        btn_box.append(ignore_btn)

        repair_btn = Gtk.Button(
            child=icons.create_symbolic_button_content(
                icons.NEEDS_REPAIR, translate("ui.deployment_health.btn_repair_selected")
            )
        )
        repair_btn.add_css_class("suggested-action")
        repair_btn.set_tooltip_text(translate("ui.deployment_health.repair_tooltip"))
        repair_btn.connect(
            "clicked",
            lambda _, m=mod_uid, t=title, fn=file_name, rk=report_key or mod_uid: (
                self._on_repair_item(m, t, fn, report_key=rk)
            ),
        )
        self._repair_btn_size_group.add_widget(repair_btn)
        btn_box.append(repair_btn)

        row.add_action(btn_box)
        return row

    def _update_counts_and_visibility(self) -> None:
        collisions_count = len(self._collision_rows)
        raw_variants_count = (
            len(self._current_report.variant_collisions)
            if self._current_report
            else len(self._variant_rows)
        )
        repairs_count = len(self._repair_rows)
        total_count = collisions_count + raw_variants_count + repairs_count

        self._filter_all_btn.set_label(
            translate("ui.deployment_health.filter_all", count=total_count)
        )
        self._filter_collisions_btn.set_label(
            translate("ui.deployment_health.filter_collisions", count=collisions_count)
        )
        self._filter_variants_btn.set_label(
            translate("ui.deployment_health.filter_variants", count=raw_variants_count)
        )
        self._filter_repairs_btn.set_label(
            translate("ui.deployment_health.filter_repairs", count=repairs_count)
        )

        self._collisions_group.set_title(
            safe_markup_escape(
                translate("ui.deployment_health.section_collisions", count=collisions_count)
            )
        )
        self._variants_group.set_title(
            safe_markup_escape(
                translate("ui.deployment_health.section_variants", count=raw_variants_count)
            )
        )
        self._repairs_group.set_title(
            safe_markup_escape(
                translate("ui.deployment_health.section_repairs", count=repairs_count)
            )
        )
        self._repair_all_btn.set_visible(repairs_count > 0)
        self._apply_filter_visibility()
        if hasattr(self.window, "update_conflict_badge"):
            self.window.update_conflict_badge(self._get_unresolved_issue_count())

    def _get_unresolved_issue_count(self) -> int:
        """Compute the total genuine pending issues (unresolved collisions and pending repairs)."""
        unresolved_conflicts = (
            self._current_report.unresolved_conflicts_count if self._current_report else 0
        )
        repairs = (
            self._current_scan_report.mods_needing_repair_count
            if self._current_scan_report
            else len(self._repair_rows)
        )
        return unresolved_conflicts + repairs

    def _update_after_winner_resolved(self, dominant_id: str, subordinate_id: str) -> None:
        if not self._current_report:
            return

        game_id = self._current_report.game_id
        profile_id = self._current_report.profile_id
        all_cols = (
            self._current_report.physical_collisions
            + self._current_report.variant_collisions
            + self._current_report.order_collisions
        )
        for col in all_cols:
            if dominant_id in col.competing_selectors and subordinate_id in col.competing_selectors:
                if col.collision_type == CollisionType.LOAD_ORDER and hasattr(
                    self.manager.conflict_service, "resolve_order_winner"
                ):
                    winner = self.manager.conflict_service.resolve_order_winner(
                        col.competing_selectors, game_id, profile_id
                    )
                else:
                    winner = self.manager.conflict_service.resolve_winner(
                        col.competing_selectors, game_id, profile_id
                    )
                col.winning_selector = winner
                col.is_resolved = winner is not None
        for group_key, row in self._collision_group_row_map.items():
            if dominant_id in group_key and subordinate_id in group_key:
                self._refresh_collision_group_row_state(row)

        for group_key, v_row in getattr(self, "_variant_group_row_map", {}).items():
            if dominant_id in group_key and subordinate_id in group_key:
                self._refresh_variant_row_state(v_row)

        self._update_counts_and_visibility()
        self._update_mod_conflict_status_in_library(self._current_report.unresolved_mods_map)

    def _remove_repair_rows_for_mod(self, mod_uid: str, report_key: str | None = None) -> None:
        target_key = report_key or mod_uid
        to_remove = [
            r
            for r in self._repair_rows
            if getattr(r, "_report_key", getattr(r, "_mod_uid", None)) == target_key
        ]
        for r in to_remove:
            self._repairs_group.remove(r)
            self._repair_rows.remove(r)
        if self._current_scan_report and target_key in self._current_scan_report.issues_by_mod:
            del self._current_scan_report.issues_by_mod[target_key]
        self._update_counts_and_visibility()

    def _update_mod_repair_status_in_library(
        self, issues_map: dict[str, Any] | None = None
    ) -> None:
        """Update needs_repair flags on ModItems in MainWindow list_store."""
        list_store = getattr(self.window, "list_store", None)
        if not list_store:
            return
        issues = (
            issues_map
            if issues_map is not None
            else (self._current_scan_report.issues_by_mod if self._current_scan_report else {})
        )
        issue_uids = set()
        mod_uids_map = self._current_scan_report.mod_uids if self._current_scan_report else {}
        for key in issues:
            issue_uids.add(str(key))
            if key in mod_uids_map:
                issue_uids.add(str(mod_uids_map[key]))
        refresh_fn = getattr(self.window, "_refresh_item_inplace", None)
        for i in range(list_store.get_n_items()):
            item = list_store.get_item(i)
            if isinstance(item, ModItem):
                needs_rep = (
                    str(item.mod_uid) in issue_uids or getattr(item, "group_id", "") in issue_uids
                )
                if item.needs_repair != needs_rep:
                    item.needs_repair = needs_rep
                    if refresh_fn:
                        refresh_fn(item)

    def _update_mod_conflict_status_in_library(
        self, colliding_mods: dict[str, list[str]] | None = None
    ) -> None:
        """Update has_conflict flags and tooltips on ModItems in MainWindow list_store."""
        list_store = getattr(self.window, "list_store", None)
        if not list_store:
            return
        conflicts = (
            colliding_mods
            if colliding_mods is not None
            else (self._current_report.unresolved_mods_map if self._current_report else {})
        )
        for i in range(list_store.get_n_items()):
            item = list_store.get_item(i)
            if item is None:
                continue
            mid_str = str(getattr(item, "mod_uid", ""))
            if mid_str in conflicts:
                paths = conflicts[mid_str]
                item.conflict_tooltip = translate_plural(
                    "ui.controllers.mod_actions.lifecycle.collision_tooltip",
                    len(paths),
                    paths=", ".join(paths[:3]),
                )
                item.has_conflict = True
            else:
                item.conflict_tooltip = ""
                item.has_conflict = False

    def _mark_mod_repaired_in_library(self, mod_uid: str) -> None:
        """Clear needs_repair flag for a specific mod when no component issues remain."""
        if self._current_scan_report:
            for remaining_key in self._current_scan_report.issues_by_mod:
                remaining_uid = self._current_scan_report.mod_uids.get(remaining_key, remaining_key)
                if str(remaining_uid) == str(mod_uid) or remaining_key == str(mod_uid):
                    return
        list_store = getattr(self.window, "list_store", None)
        if not list_store:
            return
        refresh_fn = getattr(self.window, "_refresh_item_inplace", None)
        for i in range(list_store.get_n_items()):
            item = list_store.get_item(i)
            if isinstance(item, ModItem):
                if str(item.mod_uid) == str(mod_uid) or getattr(item, "group_id", "") == str(
                    mod_uid
                ):
                    if item.needs_repair:
                        item.needs_repair = False
                        if refresh_fn:
                            refresh_fn(item)

    def _on_set_winner_for_group(
        self,
        competing_selectors: Sequence[str],
        dominant_id: str,
        collision_type: CollisionType | None = None,
    ) -> None:
        if self._destroyed:
            return
        request_game = self.current_game
        generation = self._scan_generation
        if not dominant_id or not competing_selectors:
            return

        game_id = (
            self._current_report.game_id
            if self._current_report
            else get_game_domain(str(self.current_game))
        )
        profile_id = self._current_report.profile_id if self._current_report else "default"
        selectors = list(competing_selectors)
        title_keys = {dominant_id, *selectors}
        title_keys.update({key.split("::", 1)[0] for key in title_keys})
        titles = {
            selector: self._resolve_mod_title(selector, game_id=game_id) for selector in title_keys
        }

        resolved_col_type = collision_type
        if resolved_col_type is None and self._current_report:
            matching_cols = [
                c
                for c in (
                    self._current_report.physical_collisions
                    + self._current_report.order_collisions
                    + self._current_report.variant_collisions
                )
                if any(m in competing_selectors for m in c.competing_selectors)
            ]
            if matching_cols and all(
                c.collision_type == CollisionType.LOAD_ORDER for c in matching_cols
            ):
                resolved_col_type = CollisionType.LOAD_ORDER

        manager = self.manager
        if manager is None:
            return

        def _task() -> None:
            def _get_stage(mid_key: str) -> Path | None:
                staging_root = config.get_game_staging_dir(game_id)
                if "::" in mid_key:
                    b_mid, folder = mid_key.split("::", 1)
                    cand = staging_root / folder
                    if cand.is_dir():
                        return cand
                    return get_mod_staging_dir(game_id, b_mid, titles.get(mid_key, mid_key))
                return get_mod_staging_dir(game_id, mid_key, titles.get(mid_key, mid_key))

            manager.conflict_service.apply_conflict_resolution(
                game_id=game_id,
                profile_id=profile_id,
                dominant_id=dominant_id,
                competing_selectors=selectors,
                stage_dir_getter=_get_stage,
                collision_type=resolved_col_type,
            )

        def _on_success(_result: None) -> None:
            self._active_mutations = max(0, getattr(self, "_active_mutations", 0) - 1)
            if (
                self._destroyed
                or self.current_game != request_game
                or generation != self._scan_generation
            ):
                return
            other_names = [titles[m] for m in selectors if m != dominant_id]
            self._show_toast(
                translate(
                    "ui.deployment_health.winner_set_toast",
                    dominant=titles[dominant_id],
                    subordinate=", ".join(str(n) for n in other_names),
                )
            )
            for other_id in selectors:
                if other_id != dominant_id:
                    self._update_after_winner_resolved(dominant_id, other_id)

        def _on_error(err: Exception) -> None:
            self._active_mutations = max(0, getattr(self, "_active_mutations", 0) - 1)
            if (
                self._destroyed
                or self.current_game != request_game
                or generation != self._scan_generation
            ):
                return
            logger.error("Failed setting overwrite winner: %s", err, exc_info=True)
            self._show_toast(translate("ui.deployment_health.set_winner_failed_toast", error=err))

        self._active_mutations = getattr(self, "_active_mutations", 0) + 1
        try:
            run_in_background(_task, _on_success, _on_error)
        except Exception:
            self._active_mutations = max(0, getattr(self, "_active_mutations", 0) - 1)
            raise

    def _on_disable_mod(self, mod_uid: str, title: str) -> None:
        if self._destroyed:
            return
        request_game = self.current_game
        generation = self._scan_generation
        component = ModComponent.from_key(mod_uid)
        target_id = component.mod_uid
        if not component.source_folder and hasattr(self.window, "on_disable_mod"):
            self.window.on_disable_mod(None, GLib.Variant.new_string(target_id))
            return

        manager = self.manager
        if manager is None:
            return
        active_game = self.current_game
        game_domain = get_game_domain(str(active_game))

        def _task() -> None:
            if component.source_folder:
                index = build_staging_index(game_domain)
                stage = index.staging_root / component.source_folder
                if stage not in index.mod_uid_dirs.get(target_id, []):
                    raise ValueError("Component does not belong to the selected mod")
                file_name = index.staged_files.get(stage)
                if not file_name:
                    raise ValueError("Component has no registered archive marker")
                manager.disable_mod(game_domain, target_id, "", file_name, staging_index=index)
            else:
                manager.disable_mod(game_domain, target_id, title, "")

        def _on_success(_result: None) -> None:
            self._active_mutations = max(0, getattr(self, "_active_mutations", 0) - 1)
            if (
                self._destroyed
                or self.current_game != request_game
                or generation != self._scan_generation
            ):
                return
            self._show_toast(translate("ui.deployment_health.mod_disabled_toast", mod=title))
            self.run_scan()

        def _on_error(err: Exception) -> None:
            self._active_mutations = max(0, getattr(self, "_active_mutations", 0) - 1)
            if (
                self._destroyed
                or self.current_game != request_game
                or generation != self._scan_generation
            ):
                return
            logger.error("Failed disabling mod %s: %s", mod_uid, err, exc_info=True)
            self._show_toast(translate("ui.deployment_health.disable_mod_failed_toast", error=err))

        self._active_mutations = getattr(self, "_active_mutations", 0) + 1
        try:
            run_in_background(_task, _on_success, _on_error)
        except Exception:
            self._active_mutations = max(0, getattr(self, "_active_mutations", 0) - 1)
            raise

    def _on_repair_item(
        self,
        mod_uid: str,
        title: str,
        file_name: str,
        *,
        report_key: str | None = None,
    ) -> None:
        if self._destroyed:
            return
        request_game = self.current_game
        generation = self._scan_generation
        active_game = self.current_game
        target_key = report_key or mod_uid
        report = self._current_scan_report
        target_issues = (
            list(report.issues_by_mod.get(target_key, ()))
            if report is not None and target_key in report.issues_by_mod
            else None
        )
        manager = self.manager
        if manager is None:
            return
        expected_profile_id = report.profile_id if report is not None else None

        def _task() -> bool:
            repair_service = getattr(manager, "repair_service", None)
            if isinstance(repair_service, RepairService):
                return repair_service.repair_mod(
                    str(active_game),
                    mod_uid,
                    title,
                    file_name=file_name or None,
                    issues=target_issues,
                    expected_profile_id=expected_profile_id,
                    require_enabled=True,
                )
            return manager.repair_mod(str(active_game), mod_uid, title)

        def _on_success(success: bool) -> None:
            self._active_mutations = max(0, getattr(self, "_active_mutations", 0) - 1)
            if (
                self._destroyed
                or self.current_game != request_game
                or generation != self._scan_generation
            ):
                return
            if success:
                self._show_toast(translate("ui.deployment_health.mod_repaired_toast", mod=title))
                self._remove_repair_rows_for_mod(mod_uid, report_key=target_key)
                self._mark_mod_repaired_in_library(mod_uid)
            else:
                self._show_toast(
                    translate("ui.deployment_health.repair_mod_failed_toast", mod=title)
                )

        def _on_error(err: Exception) -> None:
            self._active_mutations = max(0, getattr(self, "_active_mutations", 0) - 1)
            if (
                self._destroyed
                or self.current_game != request_game
                or generation != self._scan_generation
            ):
                return
            logger.error("Failed repairing mod: %s", err, exc_info=True)
            self._show_toast(translate("ui.deployment_health.repair_mod_error_toast", error=err))

        self._active_mutations = getattr(self, "_active_mutations", 0) + 1
        try:
            run_in_background(_task, _on_success, _on_error)
        except Exception:
            self._active_mutations = max(0, getattr(self, "_active_mutations", 0) - 1)
            raise

    def _on_ignore_item(self, mod_uid: str, *, report_key: str | None = None) -> None:
        if self._destroyed or self.manager is None:
            return
        active_game = self.current_game
        game_domain = get_game_domain(str(active_game))
        self.manager.ignore_mod_repair(game_domain, mod_uid, ignored=True)
        self._remove_repair_rows_for_mod(mod_uid, report_key=report_key)
        self._mark_mod_repaired_in_library(mod_uid)

    def _on_jump_to_mod(self, mod_uid: str, tab: str = "list") -> None:
        target_id = mod_uid.split("::", 1)[0] if "::" in mod_uid else mod_uid
        if hasattr(self.window, "select_mod_by_id"):
            self.window.select_mod_by_id(target_id)
        if hasattr(self.window, "stack"):
            self.window.stack.set_visible_child_name("list")
        if tab == "files":
            mod_details = getattr(self.window, "mod_details", None)
            if mod_details and hasattr(mod_details, "view_stack"):
                mod_details.view_stack.set_visible_child_name("files")

    def _show_toast(self, message: str) -> None:
        overlay = getattr(self.window, "toast_overlay", None)
        if overlay:
            overlay.add_toast(make_plain_toast(message))
