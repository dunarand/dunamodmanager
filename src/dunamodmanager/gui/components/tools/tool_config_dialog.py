"""Dialog for creating and editing modding tool registrations."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from gi.repository import Adw, Gio, Gtk

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models.enums import (
    ToolDeploymentStrategy,
    ToolRunnerType,
)
from dunamodmanager.core.models.tool import Tool
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.components.tools.tool_operations import ToolLaunchFeedback
from dunamodmanager.gui.utils.keybindings import bind_escape_to_close
from dunamodmanager.gui.utils.markup import safe_markup_escape
from dunamodmanager.gui.utils.text_overflow import TextKind, configure_combo_row_overflow

logger = logging.getLogger(__name__)


class ToolConfigDialog(Adw.Window):
    """Presents a native Libadwaita modal window to add or configure a modding tool."""

    def __init__(
        self,
        parent: Gtk.Window | None = None,
        game_id: str = "",
        existing_tool: Tool | None = None,
        installed_mods: list[dict[str, Any]] | None = None,
        on_save_cb: Callable[[Tool], None] | None = None,
        manager: Any = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.game_id = game_id
        self.existing_tool = replace(existing_tool) if existing_tool is not None else None
        self.installed_mods = [dict(mod) for mod in installed_mods or []]
        if (
            existing_tool
            and existing_tool.mod_uid
            and not any(
                str(mod.get("mod_uid") or mod.get("id")) == existing_tool.mod_uid
                for mod in self.installed_mods
            )
        ):
            self.installed_mods.append(
                {"mod_uid": existing_tool.mod_uid, "name": existing_tool.mod_uid}
            )
        self.on_save_cb = on_save_cb
        self.manager = manager
        self._tool_id = existing_tool.tool_id if existing_tool else f"tool_{uuid.uuid4().hex}"
        self._closed = False
        self._chooser_cancel: Gio.Cancellable | None = None
        self._chooser_generation = 0

        is_edit = existing_tool is not None
        title = (
            translate("ui.tool_config.title_edit", name=existing_tool.name)
            if is_edit and existing_tool
            else translate("ui.tool_config.title_add")
        )
        self.set_title(title)
        self.set_modal(True)
        if parent and isinstance(parent, Gtk.Window):
            self.set_transient_for(parent)
        self.set_default_size(580, 620)
        self.set_size_request(460, 420)
        bind_escape_to_close(self)

        toolbar_view = Adw.ToolbarView()
        header_bar = Adw.HeaderBar()
        header_bar.set_show_end_title_buttons(True)

        cancel_btn = Gtk.Button(label=translate("ui.common.cancel"))
        cancel_btn.connect("clicked", lambda _: self.close())
        header_bar.pack_start(cancel_btn)

        save_btn = Gtk.Button(
            label=translate("ui.common.save") if is_edit else translate("ui.common.add")
        )
        save_btn.add_css_class("suggested-action")
        save_btn.connect("clicked", self._on_save_clicked)
        header_bar.pack_end(save_btn)

        toolbar_view.add_top_bar(header_bar)

        page = Adw.PreferencesPage()

        # ── 1. General Configuration Group ───────────────────────────────────
        general_group = Adw.PreferencesGroup(
            title=safe_markup_escape(translate("ui.tool_config.details_group"))
        )
        page.add(general_group)

        self.name_entry = Adw.EntryRow(title=translate("ui.tool_config.name_label"))
        if existing_tool:
            self.name_entry.set_text(existing_tool.name)
        general_group.add(self.name_entry)

        self.desc_entry = Adw.EntryRow(title=translate("ui.tool_config.description_label"))
        if existing_tool:
            self.desc_entry.set_text(existing_tool.description)
        general_group.add(self.desc_entry)

        # ── 2. Source & Executable Group ─────────────────────────────────────
        source_group = Adw.PreferencesGroup(
            title=safe_markup_escape(translate("ui.tool_config.source_group"))
        )
        page.add(source_group)

        self.source_model = Gtk.StringList.new(
            [
                translate("ui.tool_config.source_external"),
                translate("ui.tool_config.source_mod"),
            ]
        )
        self.source_row = Adw.ComboRow(
            title=translate("ui.tool_config.source_type_label"),
            model=self.source_model,
        )
        configure_combo_row_overflow(self.source_row, kind=TextKind.TITLE)
        if existing_tool and existing_tool.is_mod_backed:
            self.source_row.set_selected(1)
        else:
            self.source_row.set_selected(0)
        self.source_row.connect("notify::selected", self._on_source_type_changed)
        source_group.add(self.source_row)

        # Mod selection row (visible only if "From Installed Mod")
        mod_titles = [
            str(m.get("name") or m.get("title") or m.get("id")) for m in self.installed_mods
        ]
        self.mod_model = Gtk.StringList.new(
            mod_titles if mod_titles else [translate("ui.tool_config.no_mods_found")]
        )
        self.mod_row = Adw.ComboRow(
            title=translate("ui.tool_config.associated_mod_label"),
            model=self.mod_model,
        )
        configure_combo_row_overflow(self.mod_row, kind=TextKind.TITLE)
        self.mod_row.set_visible(existing_tool is not None and existing_tool.is_mod_backed)
        if existing_tool and existing_tool.mod_uid:
            selected = next(
                (
                    index
                    for index, mod in enumerate(self.installed_mods)
                    if str(mod.get("mod_uid") or mod.get("id")) == existing_tool.mod_uid
                ),
                None,
            )
            if selected is not None:
                self.mod_row.set_selected(selected)
        source_group.add(self.mod_row)

        self.exe_entry = Adw.EntryRow(title=translate("ui.tool_config.exe_path_label"))
        if existing_tool:
            self.exe_entry.set_text(existing_tool.executable_path)
        browse_exe_btn = icons.create_symbolic_button(
            icons.SELECT_EXECUTABLE,
            tooltip_text=translate("ui.tool_config.browse_exe_tooltip"),
        )
        browse_exe_btn.set_valign(Gtk.Align.CENTER)
        browse_exe_btn.connect("clicked", self._on_browse_exe)
        self.exe_entry.add_suffix(browse_exe_btn)
        source_group.add(self.exe_entry)

        # ── 3. Runtime & Strategy Group ──────────────────────────────────────
        runtime_group = Adw.PreferencesGroup(
            title=safe_markup_escape(translate("ui.tool_config.deploy_group"))
        )
        page.add(runtime_group)

        self.strategy_model = Gtk.StringList.new(
            [
                translate("ui.tool_config.strategy_isolated"),
                translate("ui.tool_config.strategy_game_dir_inject"),
            ]
        )
        self.strategy_row = Adw.ComboRow(
            title=translate("ui.tool_config.strategy_label"),
            subtitle=translate("ui.tool_config.strategy_subtitle"),
            model=self.strategy_model,
        )
        configure_combo_row_overflow(self.strategy_row, kind=TextKind.TITLE)
        if (
            existing_tool
            and existing_tool.deployment_strategy == ToolDeploymentStrategy.GAME_DIRECTORY
        ):
            self.strategy_row.set_selected(1)
        else:
            self.strategy_row.set_selected(0)
        runtime_group.add(self.strategy_row)

        self.runner_model = Gtk.StringList.new(
            [
                translate("ui.tool_config.runner_proton_default"),
                translate("ui.tool_config.runner_native_script"),
                translate("ui.tool_config.runner_custom_template"),
            ]
        )
        self.runner_row = Adw.ComboRow(
            title=translate("ui.tool_config.runner_label"),
            model=self.runner_model,
        )
        configure_combo_row_overflow(self.runner_row, kind=TextKind.TITLE)
        if existing_tool:
            if existing_tool.runner_type == ToolRunnerType.NATIVE:
                self.runner_row.set_selected(1)
            elif existing_tool.runner_type == ToolRunnerType.CUSTOM:
                self.runner_row.set_selected(2)
            else:
                self.runner_row.set_selected(0)
        else:
            self.runner_row.set_selected(0)
        runtime_group.add(self.runner_row)

        self.cwd_entry = Adw.EntryRow(title=translate("ui.tool_config.working_dir_label"))
        self.cwd_entry.set_text(existing_tool.working_dir or "" if existing_tool else "")
        runtime_group.add(self.cwd_entry)

        self.args_entry = Adw.EntryRow(title=translate("ui.tool_config.command_args_label"))
        if existing_tool:
            self.args_entry.set_text(existing_tool.command_args)
        runtime_group.add(self.args_entry)

        # ── 4. Lifecycle Hooks Group ─────────────────────────────────────────
        hooks_group = Adw.PreferencesGroup(
            title=safe_markup_escape(translate("ui.tool_config.lifecycle_group"))
        )
        page.add(hooks_group)

        self.pre_launch_row = Adw.SwitchRow(
            title=translate("ui.tool_config.run_before_title"),
            subtitle=translate("ui.tool_config.run_before_subtitle"),
        )
        if existing_tool:
            self.pre_launch_row.set_active(existing_tool.is_pre_launch)
        hooks_group.add(self.pre_launch_row)

        self.post_launch_row = Adw.SwitchRow(
            title=translate("ui.tool_config.run_after_title"),
            subtitle=translate("ui.tool_config.run_after_subtitle"),
        )
        if existing_tool:
            self.post_launch_row.set_active(existing_tool.is_post_launch)
        hooks_group.add(self.post_launch_row)

        # ── 5. Test Launch Button Row ────────────────────────────────────────
        test_group = Adw.PreferencesGroup()
        page.add(test_group)

        test_row = Adw.ActionRow(
            title=translate("ui.tool_config.test_launch_group"),
            subtitle=translate("ui.tool_config.test_launch_subtitle"),
        )
        test_btn = Gtk.Button(label=translate("ui.tool_config.test_launch_btn"))
        test_btn.set_valign(Gtk.Align.CENTER)
        test_btn.connect("clicked", self._on_test_launch_clicked)
        test_row.add_suffix(test_btn)
        test_group.add(test_row)
        self.feedback_row = Adw.ActionRow()
        self.feedback_row.set_use_markup(False)
        self.feedback_row.set_visible(False)
        test_group.add(self.feedback_row)
        self._launch_feedback = ToolLaunchFeedback(
            manager, self._show_feedback, lambda busy: test_btn.set_sensitive(not busy)
        )
        self.connect("close-request", self._on_close_request)
        self.connect("destroy", ToolConfigDialog._on_destroy)

        toolbar_view.set_content(page)
        self.set_content(toolbar_view)

    def _on_destroy(self) -> None:
        self.dispose()

    def _on_source_type_changed(self, _row: Adw.ComboRow, _param: Any) -> None:
        is_mod = self.source_row.get_selected() == 1
        self.mod_row.set_visible(is_mod)

    def _on_browse_exe(self, _btn: Gtk.Button) -> None:
        file_dialog = Gtk.FileDialog(title=translate("ui.tool_config.chooser_title"))
        filter_all = Gtk.FileFilter()
        filter_all.set_name(translate("ui.tool_config.chooser_filter_exe"))
        filter_all.add_pattern("*.exe")
        filter_all.add_pattern("*.sh")
        filter_all.add_pattern("*.py")
        filter_all.add_mime_type("application/x-executable")
        filter_all.add_mime_type("application/x-msdos-program")

        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(filter_all)
        file_dialog.set_filters(filters)

        if self._chooser_cancel is not None:
            self._chooser_cancel.cancel()
        self._chooser_generation += 1
        chooser_generation = self._chooser_generation
        self._chooser_cancel = Gio.Cancellable()
        file_dialog.open(
            self,
            self._chooser_cancel,
            lambda dialog, result: self._on_exe_file_chosen(dialog, result, chooser_generation),
        )

    def _on_exe_file_chosen(
        self, dialog: Gtk.FileDialog, res: Gio.AsyncResult, chooser_generation: int | None = None
    ) -> None:
        if self._closed or (
            chooser_generation is not None and chooser_generation != self._chooser_generation
        ):
            return
        try:
            gfile = dialog.open_finish(res)
            if gfile:
                path_str = gfile.get_path()
                if path_str:
                    self.exe_entry.set_text(path_str)
                    if not self.name_entry.get_text():
                        self.name_entry.set_text(Path(path_str).stem)
        except Exception as e:
            logger.debug("Executable selection cancelled or failed: %s", e)

    def _collect_tool_from_ui(self) -> Tool:
        name = self.name_entry.get_text()
        desc = self.desc_entry.get_text()
        exe_path = self.exe_entry.get_text()
        args = self.args_entry.get_text()

        is_mod = self.source_row.get_selected() == 1
        mod_uid: str | None = None
        if is_mod and self.installed_mods:
            idx = self.mod_row.get_selected()
            if 0 <= idx < len(self.installed_mods):
                mod = self.installed_mods[idx]
                mod_uid = str(mod.get("mod_uid") or mod.get("id") or "")
        strat_idx = self.strategy_row.get_selected()
        strategy = (
            ToolDeploymentStrategy.GAME_DIRECTORY
            if strat_idx == 1
            else ToolDeploymentStrategy.ISOLATED
        )

        runner_idx = self.runner_row.get_selected()
        if runner_idx == 1:
            runner_type = ToolRunnerType.NATIVE
        elif runner_idx == 2:
            runner_type = ToolRunnerType.CUSTOM
        else:
            runner_type = ToolRunnerType.PROTON

        base = self.existing_tool or Tool(
            tool_id=self._tool_id, game_id=self.game_id, name=name, executable_path=exe_path
        )

        cwd_text = self.cwd_entry.get_text()
        cwd_val = base.working_dir if cwd_text == (base.working_dir or "") else cwd_text or None
        return replace(
            base,
            game_id=self.game_id,
            mod_uid=mod_uid,
            name=name,
            description=desc,
            executable_path=exe_path,
            working_dir=cwd_val,
            command_args=args,
            runner_type=runner_type,
            deployment_strategy=strategy,
            is_pre_launch=self.pre_launch_row.get_active(),
            is_post_launch=self.post_launch_row.get_active(),
        )

    def _show_feedback(self, message: str) -> None:
        self.feedback_row.set_title(message)
        self.feedback_row.set_visible(True)

    def _on_close_request(self, _window: Adw.Window) -> bool:
        self.dispose()
        return False

    def dispose(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._chooser_cancel is not None:
            self._chooser_cancel.cancel()
            self._chooser_cancel = None
        self._launch_feedback.dispose()

    def _on_test_launch_clicked(self, btn: Gtk.Button) -> None:
        tool = self._collect_tool_from_ui()
        if not tool.executable_path or not tool.name:
            self._show_feedback(translate("ui.tool_config.error_no_exe"))
            return
        self._launch_feedback.launch(tool, override=True)

    def _on_save_clicked(self, _btn: Gtk.Button) -> None:
        tool = self._collect_tool_from_ui()
        if not tool.executable_path.strip():
            self._show_feedback(translate("ui.tool_config.error_no_exe"))
            return

        if self.on_save_cb:
            self.on_save_cb(tool)
        self.close()
