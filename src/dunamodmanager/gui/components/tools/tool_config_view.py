from __future__ import annotations

import logging
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from gi.repository import Adw, Gio, Gtk

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models.enums import (
    ToolDeploymentStrategy,
    ToolRunnerType,
)
from dunamodmanager.core.models.tool import Tool
from dunamodmanager.core.models.tool_config import PreconfiguredTool
from dunamodmanager.core.plugins.models import validate_manifest_rel_path
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.components.search_picker import SearchPickerRow
from dunamodmanager.gui.components.tools.tool_operations import ToolData, ToolLaunchFeedback
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.markup import make_plain_preferences_group, safe_markup_escape
from dunamodmanager.gui.utils.text_overflow import TextKind, configure_combo_row_overflow

logger = logging.getLogger(__name__)


class ToolConfigView(Gtk.Box):
    """In-page subview for creating and editing modding tools."""

    def __init__(
        self,
        manager: Any,
        on_save_cb: Callable[[Tool], None] | None = None,
        on_close_cb: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.manager: Any = manager
        self.on_save_cb = on_save_cb
        self.on_close_cb = on_close_cb

        self.current_game: str = ""
        self.editing_tool: Tool | None = None
        self.selected_mod_uid: str | None = None
        self.selected_folder_path: str | None = None
        self.installed_mods: list[dict[str, Any]] = []
        self._detected_candidates: list[Tool] = []
        self._updating_detected_combo: bool = False

        self._generation = 0
        self._scan_generation = 0
        self._disposed = False
        self._chooser_cancel: Gio.Cancellable | None = None
        self._chooser_generation = 0
        self._setting_up = False
        self._tool_id = f"tool_{uuid.uuid4().hex}"
        self._signal_connections: list[tuple[Any, int]] = []
        self._breakpoints: list[tuple[Adw.Breakpoint, int, int]] = []
        self._build_ui()
        self._launch_feedback = ToolLaunchFeedback(
            manager, self._show_feedback, lambda busy: self.test_btn.set_sensitive(not busy)
        )
        self.connect("destroy", ToolConfigView._on_destroy)

    def _on_destroy(self) -> None:
        self.dispose()

    def _build_ui(self) -> None:
        # ── 1. Top HeaderBar ─────────────────────────────────────────────────
        self.header_bar = Adw.HeaderBar()
        self.header_bar.set_show_start_title_buttons(False)
        self.header_bar.set_show_end_title_buttons(True)

        self.back_btn = icons.create_symbolic_button(
            icons.GO_BACK,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.tool_config.back_tooltip"),
        )
        self.back_btn.connect("clicked", lambda _: self._on_close())
        self.header_bar.pack_start(self.back_btn)

        self.title_widget = Adw.WindowTitle(
            title=translate("ui.tool_config.add_title"),
            subtitle="",
        )
        self.header_bar.set_title_widget(self.title_widget)

        self.save_btn = icons.create_symbolic_button(
            icons.SAVE,
            css_classes=["suggested-action", "header-icon-btn"],
            tooltip_text=translate("ui.tool_config.save_tool"),
        )
        self.save_btn.remove_css_class("flat")
        self.save_btn.connect("clicked", lambda _: self._on_save())
        self.header_bar.pack_end(self.save_btn)

        self.test_btn = icons.create_symbolic_button(
            icons.LAUNCH,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.tool_config.test_launch_tooltip"),
        )
        self.test_btn.connect("clicked", lambda _: self._on_test_launch())
        self.header_bar.pack_end(self.test_btn)

        self.append(self.header_bar)

        # ── 2. Error / Feedback Banner ───────────────────────────────────────
        self.banner = Adw.Banner()
        self.banner.set_revealed(False)
        self.append(self.banner)

        # ── 3. Form Content inside PreferencesPage ───────────────────────────
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_hexpand(True)
        scrolled.set_vexpand(True)

        self.pref_page = Adw.PreferencesPage()
        scrolled.set_child(self.pref_page)

        form = Adw.BreakpointBin(child=scrolled)
        form.set_size_request(1, 1)
        form.set_vexpand(True)
        self._form_bin = form
        self.append(form)

        # ── Group 1: Tool Identity & Source ──────────────────────────────────
        self.group_identity = make_plain_preferences_group(
            title=translate("ui.tool_config.identity_group_title"),
            description=translate("ui.tool_config.identity_group_desc"),
        )
        self.pref_page.add(self.group_identity)

        self.name_row = Adw.EntryRow()
        self.name_row.set_use_markup(False)
        self.name_row.set_title(translate("ui.tool_config.name_label"))
        self.group_identity.add(self.name_row)

        source_model = Gtk.StringList.new(
            [
                translate("ui.tool_config.source_mod"),
                translate("ui.tool_config.source_external_dir"),
            ]
        )
        self.source_combo = Adw.ComboRow(title=translate("ui.tool_config.source_type_label"))
        self.source_combo.set_model(source_model)
        configure_combo_row_overflow(self.source_combo, kind=TextKind.TITLE)
        self._signal_connections.append(
            (
                self.source_combo,
                self.source_combo.connect("notify::selected", self._on_source_type_changed),
            )
        )
        self.group_identity.add(self.source_combo)

        # SearchPickerRow for searching across installed mods
        self.mod_picker_row = SearchPickerRow(
            placeholder_text=translate("ui.tool_config.search_mod_placeholder"),
            items=[],
            on_item_selected=self._on_mod_selected,
        )
        self.group_identity.add(self.mod_picker_row)

        # Leave room for the identity fields above the picker in shorter forms.
        for height, visible_results in ((520, 4), (465, 3), (410, 2), (355, 1)):
            breakpoint = Adw.Breakpoint.new(
                Adw.breakpoint_condition_parse(f"max-height: {height}sp")
            )
            apply_id = breakpoint.connect(
                "apply",
                lambda _, count=visible_results: self.mod_picker_row.set_visible_result_limit(
                    count
                ),
            )
            unapply_id = breakpoint.connect(
                "unapply", lambda _: self.mod_picker_row.set_visible_result_limit()
            )
            form.add_breakpoint(breakpoint)
            self._breakpoints.append((breakpoint, apply_id, unapply_id))

        # Standalone tool folder chooser row
        # Standalone tool folder chooser row
        self.standalone_folder_row = Adw.ActionRow(
            title=translate("ui.tool_config.tool_dir_title"),
            subtitle=translate("ui.tool_config.tool_dir_subtitle"),
        )
        self.standalone_folder_row.set_use_markup(False)
        self.browse_btn = Gtk.Button(label=translate("ui.tool_config.browse_folder_btn"))
        self.browse_btn.set_valign(Gtk.Align.CENTER)
        self.browse_btn.connect("clicked", self._on_browse_folder_clicked)
        self.standalone_folder_row.add_suffix(self.browse_btn)
        self.standalone_folder_row.set_visible(False)
        self.group_identity.add(self.standalone_folder_row)

        # ── Group 2: Executable & Deployment ─────────────────────────────────
        self.group_exec = make_plain_preferences_group(
            title=translate("ui.tool_config.deploy_group"),
            description=translate("ui.tool_config.identity_group_desc"),
        )
        self.pref_page.add(self.group_exec)

        self.detected_binary_combo = Adw.ComboRow(
            title=translate("ui.tool_config.detected_exe_title"),
            subtitle=translate("ui.tool_config.detected_exe_subtitle"),
        )
        self.detected_binary_combo.set_model(Gtk.StringList.new([]))
        configure_combo_row_overflow(self.detected_binary_combo, kind=TextKind.IDENTIFIER)
        self._signal_connections.append(
            (
                self.detected_binary_combo,
                self.detected_binary_combo.connect(
                    "notify::selected", self._on_detected_binary_selected
                ),
            )
        )
        self.detected_binary_combo.set_visible(False)
        self.group_exec.add(self.detected_binary_combo)

        self.exe_row = Adw.EntryRow()
        self.exe_row.set_use_markup(False)
        self.exe_row.set_title(translate("ui.tool_config.exe_path_label"))
        self.browse_file_btn = Gtk.Button(label=translate("ui.tool_config.browse_exe_btn"))
        self.browse_file_btn.set_valign(Gtk.Align.CENTER)
        self.browse_file_btn.connect("clicked", self._on_browse_exe_file)
        self.exe_row.add_suffix(self.browse_file_btn)
        self.group_exec.add(self.exe_row)

        strategy_model = Gtk.StringList.new(
            [
                translate("ui.tool_config.strategy_isolated"),
                translate("ui.tool_config.strategy_game_dir"),
            ]
        )
        self.strategy_combo = Adw.ComboRow(
            title=translate("ui.tool_config.strategy_label"),
            subtitle=translate("ui.tool_config.strategy_subtitle"),
        )
        self.strategy_combo.set_model(strategy_model)
        configure_combo_row_overflow(self.strategy_combo, kind=TextKind.TITLE)
        self.group_exec.add(self.strategy_combo)

        self.working_dir_row = Adw.EntryRow()
        self.working_dir_row.set_use_markup(False)
        self.working_dir_row.set_title(translate("ui.tool_config.working_dir_label"))
        self.group_exec.add(self.working_dir_row)

        self.args_row = Adw.EntryRow()
        self.args_row.set_use_markup(False)
        self.args_row.set_title(translate("ui.tool_config.args_title"))
        self.group_exec.add(self.args_row)

        # ── Group 3: Runtime & Hooks ─────────────────────────────────────────
        self.group_runtime = make_plain_preferences_group(
            title=translate("ui.tool_config.runtime_group_title"),
            description=translate("ui.tool_config.runtime_group_desc"),
        )
        self.pref_page.add(self.group_runtime)

        runner_model = Gtk.StringList.new(
            [
                translate("ui.tool_config.runner_proton"),
                translate("ui.tool_config.runner_native"),
                translate("ui.tool_config.runner_custom_template"),
            ]
        )
        self.runner_combo = Adw.ComboRow(title=translate("ui.tool_config.runner_label"))
        self.runner_combo.set_model(runner_model)
        self.runner_combo.set_use_subtitle(True)
        configure_combo_row_overflow(self.runner_combo, kind=TextKind.TITLE)
        self.group_runtime.add(self.runner_combo)

        self.pre_launch_row = Adw.SwitchRow()
        self.pre_launch_row.set_use_markup(False)
        self.pre_launch_row.set_title(translate("ui.tool_config.run_before_title"))
        self.pre_launch_row.set_subtitle(translate("ui.tool_config.run_before_subtitle"))
        self.group_runtime.add(self.pre_launch_row)
        self.post_launch_row = Adw.SwitchRow()
        self.post_launch_row.set_use_markup(False)
        self.post_launch_row.set_title(translate("ui.tool_config.run_after_title"))
        self.post_launch_row.set_subtitle(translate("ui.tool_config.run_after_subtitle"))
        self.group_runtime.add(self.post_launch_row)

    def refresh_language(self) -> None:
        """Relabel an open form without resetting edits or triggering source scans."""
        self.title_widget.set_title(
            translate("ui.tool_config.edit_title", name=self.editing_tool.name)
            if self.editing_tool
            else translate("ui.tool_config.add_title")
        )
        self.back_btn.set_tooltip_text(translate("ui.tool_config.back_tooltip"))
        self.save_btn.set_tooltip_text(translate("ui.tool_config.save_tool"))
        self.test_btn.set_tooltip_text(translate("ui.tool_config.test_launch_tooltip"))
        self.group_identity.set_title(
            safe_markup_escape(translate("ui.tool_config.identity_group_title"))
        )
        self.group_identity.set_description(
            safe_markup_escape(translate("ui.tool_config.identity_group_desc"))
        )
        self.group_exec.set_title(safe_markup_escape(translate("ui.tool_config.deploy_group")))
        self.group_exec.set_description(
            safe_markup_escape(translate("ui.tool_config.identity_group_desc"))
        )
        self.group_runtime.set_title(
            safe_markup_escape(translate("ui.tool_config.runtime_group_title"))
        )
        self.group_runtime.set_description(
            safe_markup_escape(translate("ui.tool_config.runtime_group_desc"))
        )
        self.mod_picker_row.search_entry.set_placeholder_text(
            translate("ui.tool_config.search_mod_placeholder")
        )
        detected = self.detected_binary_combo.get_model()
        if isinstance(detected, Gtk.StringList) and detected.get_n_items():
            selected = self.detected_binary_combo.get_selected()
            self._updating_detected_combo = True
            try:
                detected.splice(
                    detected.get_n_items() - 1, 1, [translate("ui.tool_config.custom_path")]
                )
                self.detected_binary_combo.set_selected(selected)
            finally:
                self._updating_detected_combo = False
        self.name_row.set_title(translate("ui.tool_config.name_label"))
        self.source_combo.set_title(translate("ui.tool_config.source_type_label"))
        self.standalone_folder_row.set_title(translate("ui.tool_config.tool_dir_title"))
        if not self.selected_folder_path:
            self.standalone_folder_row.set_subtitle(translate("ui.tool_config.tool_dir_subtitle"))
        self.browse_btn.set_label(translate("ui.tool_config.browse_folder_btn"))
        self.detected_binary_combo.set_title(translate("ui.tool_config.detected_exe_title"))
        self.detected_binary_combo.set_subtitle(translate("ui.tool_config.detected_exe_subtitle"))
        self.exe_row.set_title(translate("ui.tool_config.exe_path_label"))
        self.browse_file_btn.set_label(translate("ui.tool_config.browse_exe_btn"))
        self.strategy_combo.set_title(translate("ui.tool_config.strategy_label"))
        self.strategy_combo.set_subtitle(translate("ui.tool_config.strategy_subtitle"))
        self.working_dir_row.set_title(translate("ui.tool_config.working_dir_label"))
        self.args_row.set_title(translate("ui.tool_config.args_title"))
        self.runner_combo.set_title(translate("ui.tool_config.runner_label"))
        self.pre_launch_row.set_title(translate("ui.tool_config.run_before_title"))
        self.pre_launch_row.set_subtitle(translate("ui.tool_config.run_before_subtitle"))
        self.post_launch_row.set_title(translate("ui.tool_config.run_after_title"))
        self.post_launch_row.set_subtitle(translate("ui.tool_config.run_after_subtitle"))
        self._setting_up = True
        try:
            for combo, labels in (
                (
                    self.source_combo,
                    [
                        translate("ui.tool_config.source_mod"),
                        translate("ui.tool_config.source_external_dir"),
                    ],
                ),
                (
                    self.strategy_combo,
                    [
                        translate("ui.tool_config.strategy_isolated"),
                        translate("ui.tool_config.strategy_game_dir"),
                    ],
                ),
                (
                    self.runner_combo,
                    [
                        translate("ui.tool_config.runner_proton"),
                        translate("ui.tool_config.runner_native"),
                        translate("ui.tool_config.runner_custom_template"),
                    ],
                ),
            ):
                selected = combo.get_selected()
                combo.set_model(Gtk.StringList.new(labels))
                combo.set_selected(selected)
        finally:
            self._setting_up = False

    def invalidate(self) -> None:
        """Detach work belonging to a closed form or former game/source selection."""
        self._generation += 1
        self._scan_generation += 1
        self._chooser_generation += 1
        if self._chooser_cancel is not None:
            self._chooser_cancel.cancel()
            self._chooser_cancel = None
        self._launch_feedback.invalidate()

    def dispose(self) -> None:
        if self._disposed:
            return
        self.invalidate()
        self._disposed = True
        self._launch_feedback.dispose()
        for owner, handler_id in self._signal_connections:
            if handler_id and owner.handler_is_connected(handler_id):
                owner.disconnect(handler_id)
        self._signal_connections.clear()
        for bp, apply_id, unapply_id in self._breakpoints:
            if apply_id and bp.handler_is_connected(apply_id):
                bp.disconnect(apply_id)
            if unapply_id and bp.handler_is_connected(unapply_id):
                bp.disconnect(unapply_id)
            try:
                self._form_bin.remove_breakpoint(bp)
            except Exception as err:
                logger.debug("Failed removing ToolConfigView breakpoint: %s", err)
            bp.run_dispose()
        self._breakpoints.clear()
        self.mod_picker_row.cleanup()
        self.installed_mods = []
        self._detected_candidates = []
        self.editing_tool = None
        self.on_save_cb = None
        self.on_close_cb = None
        self.manager = None

    def _show_feedback(self, message: str) -> None:
        self.banner.set_title(message)
        self.banner.set_revealed(True)

    def _source_identity(self) -> tuple[str, int, str | None]:
        is_mod = self.source_combo.get_selected() == 0
        return (
            self.current_game,
            self.source_combo.get_selected(),
            self.selected_mod_uid if is_mod else self.selected_folder_path,
        )

    def _scan_source(self) -> None:
        self._scan_generation += 1
        generation = self._scan_generation
        identity = self._source_identity()
        game_id, source_type, source = identity
        self._update_detected_binaries([])
        if not source:
            return
        manager = self.manager
        mod_title = next(
            (
                str(m.get("title") or m.get("name") or source)
                for m in self.installed_mods
                if str(m.get("mod_uid") or m.get("id")) == source
            ),
            source,
        )
        self._show_feedback(translate("ui.tool_config.scan_loading"))

        def task() -> tuple[ToolData, ...]:
            if source_type == 0:
                candidates = manager.discover_candidate_tools_for_mod(game_id, source, mod_title)
            else:
                candidates = manager.discover_candidate_tools_in_directory(game_id, source)
            return tuple(ToolData.from_tool(candidate) for candidate in candidates)

        def is_current() -> bool:
            return (
                not self._disposed
                and generation == self._scan_generation
                and identity == self._source_identity()
            )

        def success(candidates: tuple[ToolData, ...]) -> None:
            if not is_current():
                return
            self.banner.set_revealed(False)
            self._update_detected_binaries([candidate.to_tool() for candidate in candidates])

        def error(exc: Exception) -> None:
            if is_current():
                self._show_feedback(translate("ui.tool_config.scan_failed", error=str(exc)))

        run_in_background(task, on_success=success, on_error=error)

    def _on_source_type_changed(self, _combo: Adw.ComboRow, _param: Any) -> None:
        if self._setting_up:
            return
        self.invalidate()
        is_mod = self.source_combo.get_selected() == 0
        self.mod_picker_row.set_visible(is_mod)
        self.standalone_folder_row.set_visible(not is_mod)
        exe_text = self.exe_row.get_text().strip()
        if exe_text:
            exe_is_abs = Path(exe_text).is_absolute()
            if (is_mod and exe_is_abs) or (not is_mod and not exe_is_abs):
                self.exe_row.set_text("")
        if is_mod:
            self.selected_folder_path = None
        else:
            self.selected_mod_uid = None
        self._scan_source()

    def _on_mod_selected(self, item: dict[str, Any]) -> None:
        if self._setting_up:
            return
        self.invalidate()
        self.selected_mod_uid = str(item.get("mod_uid") or item.get("id") or "")
        mod_name = str(item.get("name") or item.get("title") or self.selected_mod_uid)
        if not self.name_row.get_text().strip():
            self.name_row.set_text(mod_name)
        self._scan_source()

    def _on_browse_folder_clicked(self, _btn: Gtk.Button) -> None:
        try:
            dialog = Gtk.FileDialog.new()
            dialog.set_title(translate("ui.tool_config.select_tool_dir_dialog"))
            generation = self._generation
            self._chooser_generation += 1
            chooser_generation = self._chooser_generation
            if self._chooser_cancel is not None:
                self._chooser_cancel.cancel()
            self._chooser_cancel = Gio.Cancellable()
            root = self.get_root()
            parent_win = root if isinstance(root, Gtk.Window) else None
            dialog.select_folder(
                parent_win,
                self._chooser_cancel,
                lambda source, result: self._on_folder_selected(
                    source, result, generation, chooser_generation
                ),
            )
        except Exception as e:
            logger.debug("Failed opening folder dialog: %s", e)

    def _on_folder_selected(
        self,
        source: Any,
        result: Any,
        generation: int | None = None,
        chooser_generation: int | None = None,
    ) -> None:
        if (
            self._disposed
            or (generation is not None and generation != self._generation)
            or (chooser_generation is not None and chooser_generation != self._chooser_generation)
        ):
            return
        try:
            folder = source.select_folder_finish(result)
            if folder:
                path = folder.get_path()
                if path:
                    self.invalidate()
                    self.selected_folder_path = path
                    self.standalone_folder_row.set_subtitle(path)
                    folder_name = Path(path).name
                    if not self.name_row.get_text().strip():
                        self.name_row.set_text(folder_name)
                    if not self.working_dir_row.get_text():
                        self.working_dir_row.set_text(path)
                    self._scan_source()
        except Exception as e:
            logger.debug("Failed finishing folder dialog: %s", e)

    def _update_detected_binaries(self, candidates: list[Tool], default_name: str = "") -> None:
        self._updating_detected_combo = True
        self._detected_candidates = [replace(candidate) for candidate in candidates]
        labels = [Path(candidate.executable_path).name for candidate in candidates]
        labels.append(translate("ui.tool_config.custom_path"))
        self.detected_binary_combo.set_model(Gtk.StringList.new(labels))
        # Discovery is informational; only a deliberate selection applies defaults.
        self.detected_binary_combo.set_selected(len(candidates))
        self.detected_binary_combo.set_visible(bool(candidates))
        self.exe_row.set_visible(True)
        self._updating_detected_combo = False

    def _on_detected_binary_selected(self, combo: Adw.ComboRow, _param: Any) -> None:
        if self._updating_detected_combo:
            return
        idx = combo.get_selected()
        if idx < len(self._detected_candidates):
            cand = self._detected_candidates[idx]
            self.exe_row.set_text(cand.executable_path)
            self.runner_combo.set_selected(list(ToolRunnerType).index(cand.runner_type))
            self.strategy_combo.set_selected(
                1 if cand.deployment_strategy == ToolDeploymentStrategy.GAME_DIRECTORY else 0
            )
            self.working_dir_row.set_text(cand.working_dir or "")
            self.args_row.set_text(cand.command_args)
            self.pre_launch_row.set_active(cand.is_pre_launch)
            self.post_launch_row.set_active(cand.is_post_launch)
            self.exe_row.set_visible(False)
        else:
            self.exe_row.set_visible(True)

    def _on_browse_exe_file(self, _btn: Gtk.Button) -> None:
        try:
            dialog = Gtk.FileDialog.new()
            dialog.set_title(translate("ui.tool_config.chooser_title"))

            filter_exec = Gtk.FileFilter.new()
            filter_exec.set_name(translate("ui.tool_config.filter_executables"))
            filter_exec.add_pattern("*.exe")
            filter_exec.add_pattern("*.sh")
            filter_exec.add_pattern("*.bin")
            filter_exec.add_pattern("*.py")
            filter_exec.add_mime_type("application/x-executable")
            filter_exec.add_mime_type("application/x-msdos-program")

            filters = Gio.ListStore.new(Gtk.FileFilter)
            filters.append(filter_exec)
            dialog.set_filters(filters)

            generation = self._generation
            self._chooser_generation += 1
            chooser_generation = self._chooser_generation
            if self._chooser_cancel is not None:
                self._chooser_cancel.cancel()
            self._chooser_cancel = Gio.Cancellable()
            root = self.get_root()
            parent_win = root if isinstance(root, Gtk.Window) else None
            dialog.open(
                parent_win,
                self._chooser_cancel,
                lambda source, result: self._on_file_selected(
                    source, result, generation, chooser_generation
                ),
            )
        except Exception as e:
            logger.debug("Failed opening file dialog: %s", e)

    def _resolve_mod_relative_path(self, selected_path: str) -> str | None:
        """Convert an absolute file chooser path into a relative path for a mod-backed tool."""
        raw = Path(selected_path)
        if not raw.is_absolute():
            return validate_manifest_rel_path(selected_path, "executable_path")
        if not self.selected_mod_uid:
            return None
        from dunamodmanager.core.plugins.registry import plugin_registry
        from dunamodmanager.core.staging import get_mod_staging_dir

        mod_entry = next(
            (
                m
                for m in self.installed_mods
                if str(m.get("mod_uid") or m.get("id")) == self.selected_mod_uid
            ),
            {},
        )
        mod_title = str(mod_entry.get("title") or mod_entry.get("name") or self.selected_mod_uid)
        file_name = str(mod_entry.get("active_file_name") or "") or None
        roots: list[Path] = []
        try:
            staging_dir = get_mod_staging_dir(
                self.current_game, self.selected_mod_uid, mod_title, file_name=file_name
            )
            roots.append(staging_dir.resolve())
        except OSError as err:
            logger.debug("Could not resolve staging directory for mod tool path: %s", err)
        if self.strategy_combo.get_selected() == 1:
            try:
                plugin = plugin_registry.find_plugin(self.current_game)
                if plugin is not None and plugin.deployment_root:
                    roots.append(Path(plugin.deployment_root).resolve())
            except OSError as err:
                logger.debug("Could not resolve deployment root for mod tool path: %s", err)
        resolved = raw.resolve()
        for root in roots:
            if resolved.is_relative_to(root):
                rel = resolved.relative_to(root).as_posix()
                return validate_manifest_rel_path(rel, "executable_path")
        return None

    def _on_file_selected(
        self,
        source: Any,
        result: Any,
        generation: int | None = None,
        chooser_generation: int | None = None,
    ) -> None:
        if (
            self._disposed
            or (generation is not None and generation != self._generation)
            or (chooser_generation is not None and chooser_generation != self._chooser_generation)
        ):
            return
        try:
            file = source.open_finish(result)
            if file:
                path = file.get_path()
                if path:
                    is_mod = self.source_combo.get_selected() == 0
                    if is_mod:
                        rel_path = self._resolve_mod_relative_path(path)
                        if rel_path is None:
                            self._show_feedback(
                                translate("ui.tool_config.error_mod_path_outside_staging")
                            )
                            return
                        self.banner.set_revealed(False)
                        self.exe_row.set_text(rel_path)
                        p = Path(rel_path)
                        if not self.name_row.get_text().strip():
                            self.name_row.set_text(p.stem)
                        self.runner_combo.set_selected(0 if p.suffix.lower() == ".exe" else 1)
                        return
                    self.exe_row.set_text(path)
                    p = Path(path)
                    if not self.name_row.get_text().strip():
                        self.name_row.set_text(p.stem)
                    if p.suffix.lower() == ".exe":
                        self.runner_combo.set_selected(0)
                    else:
                        self.runner_combo.set_selected(1)
                    if not self.working_dir_row.get_text().strip():
                        self.working_dir_row.set_text(str(p.parent))
        except Exception as e:
            logger.debug("Failed finishing file dialog: %s", e)

    def setup_new_tool(
        self,
        game_id: str,
        installed_mods: list[dict[str, Any]],
        preconfigured: PreconfiguredTool | None = None,
    ) -> None:
        """Initializes the view for creating a new tool."""
        self.invalidate()
        self._setting_up = True
        self._tool_id = f"tool_{uuid.uuid4().hex}"
        self.current_game = game_id
        self.editing_tool = None
        self.selected_mod_uid = None
        self.selected_folder_path = None
        self._detected_candidates = []
        self.installed_mods = installed_mods

        self.title_widget.set_title(translate("ui.tool_config.add_title"))
        self.banner.set_revealed(False)

        self.name_row.set_text(preconfigured.name if preconfigured else "")
        self.exe_row.set_text(
            preconfigured.executable_path if preconfigured and preconfigured.executable_path else ""
        )
        self.exe_row.set_visible(True)
        self.detected_binary_combo.set_visible(False)
        self.working_dir_row.set_text(
            preconfigured.working_dir if preconfigured and preconfigured.working_dir else ""
        )
        self.args_row.set_text(
            preconfigured.command_args if preconfigured and preconfigured.command_args else ""
        )
        self.pre_launch_row.set_active(preconfigured.is_pre_launch if preconfigured else False)
        self.post_launch_row.set_active(preconfigured.is_post_launch if preconfigured else False)

        self.source_combo.set_selected(0)
        strat_idx = 0
        if (
            preconfigured
            and preconfigured.deployment_strategy == ToolDeploymentStrategy.GAME_DIRECTORY
        ):
            strat_idx = 1
        self.strategy_combo.set_selected(strat_idx)

        runner_idx = list(ToolRunnerType).index(preconfigured.runner_type) if preconfigured else 0
        self.runner_combo.set_selected(runner_idx)

        self.mod_picker_row.clear()
        self.mod_picker_row.set_items(installed_mods)
        self.mod_picker_row.set_visible(True)
        self.standalone_folder_row.set_visible(False)
        self.standalone_folder_row.set_subtitle(translate("ui.tool_config.tool_dir_subtitle"))
        self._setting_up = False

    def setup_edit_tool(self, tool: Tool, installed_mods: list[dict[str, Any]]) -> None:
        """Initializes the view for editing an existing tool."""
        self.invalidate()
        self._setting_up = True
        self.current_game = tool.game_id
        self.editing_tool = replace(tool)
        self._tool_id = tool.tool_id
        self.installed_mods = installed_mods
        self.selected_mod_uid = tool.mod_uid
        self.selected_folder_path = (
            str(Path(tool.executable_path).parent)
            if not tool.mod_uid and Path(tool.executable_path).is_absolute()
            else None
        )
        self.title_widget.set_title(translate("ui.tool_config.edit_title", name=tool.name))
        self.banner.set_revealed(False)
        self.name_row.set_text(tool.name)
        self.exe_row.set_text(tool.executable_path)
        self.working_dir_row.set_text(tool.working_dir or "")
        self.args_row.set_text(tool.command_args)
        self.pre_launch_row.set_active(tool.is_pre_launch)
        self.post_launch_row.set_active(tool.is_post_launch)
        self.strategy_combo.set_selected(
            1 if tool.deployment_strategy == ToolDeploymentStrategy.GAME_DIRECTORY else 0
        )
        self.runner_combo.set_selected(list(ToolRunnerType).index(tool.runner_type))
        self.mod_picker_row.clear()
        self.mod_picker_row.set_items(installed_mods)
        self.source_combo.set_selected(0 if tool.mod_uid else 1)
        self.mod_picker_row.set_visible(bool(tool.mod_uid))
        self.standalone_folder_row.set_visible(not bool(tool.mod_uid))
        self.standalone_folder_row.set_subtitle(
            self.selected_folder_path or translate("ui.tool_config.tool_dir_subtitle")
        )
        if tool.mod_uid:
            title = next(
                (
                    str(mod.get("title") or mod.get("name") or tool.mod_uid)
                    for mod in installed_mods
                    if str(mod.get("mod_uid") or mod.get("id")) == tool.mod_uid
                ),
                tool.mod_uid,
            )
            self.mod_picker_row.set_text(title)
        self._update_detected_binaries([])
        self._setting_up = False
        self._scan_source()

    def _collect_tool(self) -> Tool | None:
        name = self.name_row.get_text()
        exe_path = self.exe_row.get_text()
        is_mod = self.source_combo.get_selected() == 0

        if not name.strip():
            self.banner.set_title(translate("ui.tool_config.error_name_empty"))
            self.banner.set_revealed(True)
            return None

        if not exe_path.strip():
            self.banner.set_title(translate("ui.tool_config.error_exe_empty"))
            self.banner.set_revealed(True)
            return None

        if is_mod and not self.selected_mod_uid:
            self.banner.set_title(translate("ui.tool_config.error_mod_empty"))
            self.banner.set_revealed(True)
            return None

        if is_mod:
            if Path(exe_path).is_absolute():
                rel_path = self._resolve_mod_relative_path(exe_path)
                if rel_path is None:
                    self.banner.set_title(translate("ui.tool_config.error_exe_empty"))
                    self.banner.set_revealed(True)
                    return None
                exe_path = rel_path
            else:
                try:
                    exe_path = validate_manifest_rel_path(exe_path, "executable_path")
                except ValueError as err:
                    logger.debug("Rejected invalid mod-backed executable path: %s", err)
                    self.banner.set_title(translate("ui.tool_config.error_exe_empty"))
                    self.banner.set_revealed(True)
                    return None

        strategy = (
            ToolDeploymentStrategy.GAME_DIRECTORY
            if self.strategy_combo.get_selected() == 1
            else ToolDeploymentStrategy.ISOLATED
        )
        runner = list(ToolRunnerType)[self.runner_combo.get_selected()]

        base = self.editing_tool or Tool(
            tool_id=self._tool_id, game_id=self.current_game, name=name, executable_path=exe_path
        )

        working_dir_text = self.working_dir_row.get_text()
        working_dir = (
            base.working_dir
            if working_dir_text == (base.working_dir or "")
            else working_dir_text or None
        )
        command_args = self.args_row.get_text()

        return replace(
            base,
            tool_id=base.tool_id,
            game_id=self.current_game,
            mod_uid=self.selected_mod_uid if is_mod else None,
            name=name,
            executable_path=exe_path,
            working_dir=working_dir,
            command_args=command_args,
            runner_type=runner,
            deployment_strategy=strategy,
            is_pre_launch=self.pre_launch_row.get_active(),
            is_post_launch=self.post_launch_row.get_active(),
        )

    def _on_save(self) -> None:
        tool = self._collect_tool()
        if not tool:
            return

        self.banner.set_revealed(False)
        if self.on_save_cb:
            self.on_save_cb(tool)

    def _on_test_launch(self) -> None:
        tool = self._collect_tool()
        if not tool:
            return

        self._scan_generation += 1
        self._launch_feedback.launch(tool, override=True)

    def _on_close(self) -> None:
        self.invalidate()
        self.banner.set_revealed(False)
        if self.on_close_cb:
            self.on_close_cb()
