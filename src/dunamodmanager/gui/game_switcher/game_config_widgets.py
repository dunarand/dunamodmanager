"""Modular wide-canvas preference groups for GameConfigView."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from gi.repository import Adw, Gio, Gtk, Pango

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import TargetRootConfig
from dunamodmanager.core.plugins.paths import (
    find_proton_prefix,
    find_wine_user_dir,
    get_xdg_directory,
    resolve_portable_path,
    to_portable_plugin_path,
)
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.components.compact_wrap_box import CompactWrapBox
from dunamodmanager.gui.components.tag_chip import TagChip
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.markup import make_plain_action_row, safe_markup_escape

logger = logging.getLogger(__name__)

_STRATEGIES = ("symlink", "hardlink", "copy")
_FALLBACKS = ("symlink", "copy")


def _strategy_index(strategy: str) -> int:
    normalized = strategy.strip().lower()
    if normalized in _STRATEGIES:
        return _STRATEGIES.index(normalized)
    return 0


def _fallback_index(fallback: str | None) -> int:
    normalized = (fallback or "symlink").strip().lower()
    return 1 if normalized == "copy" else 0


class DeploymentRulesGroup(Adw.PreferencesGroup):
    """Wide-canvas group for accepted mod patterns, target roots, strategies, and fallbacks."""

    def __init__(
        self,
        working_rules: list[dict[str, str | None]] | None = None,
        target_roots: dict[str, TargetRootConfig] | None = None,
        *,
        on_changed: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(
            title=safe_markup_escape(translate("ui.game_config.deployment.rules_title")),
            description=safe_markup_escape(translate("ui.game_config.deployment.rules_desc")),
        )
        self._on_changed = on_changed
        self.working_rules: list[dict[str, str | None]] = working_rules or []
        self.target_roots: dict[str, TargetRootConfig] = target_roots or {}
        self.tracked_rows: list[Adw.ActionRow] = []
        self._col_size_groups: list[Gtk.SizeGroup] = []
        self._rebuild()

    def set_rules(
        self,
        working_rules: list[dict[str, str | None]],
        target_roots: dict[str, TargetRootConfig] | None = None,
    ) -> None:
        """Replace working rules and target-root metadata, then rebuild rows."""
        self.working_rules = working_rules
        self.target_roots = target_roots or {}
        self._rebuild()

    def _notify_changed(self) -> None:
        if self._on_changed is not None:
            self._on_changed()

    def _target_root_choices(self) -> list[tuple[str, str]]:
        choices: list[tuple[str, str]] = []
        seen: set[str] = set()

        game_root_cfg = self.target_roots.get("game_root")
        game_root_label = (
            game_root_cfg.label
            if game_root_cfg and game_root_cfg.label
            else translate("ui.game_config.deployment.target_game_root")
        )
        choices.append(("game_root", game_root_label))
        seen.add("game_root")

        for root_id, cfg in self.target_roots.items():
            if root_id in seen:
                continue
            choices.append((root_id, cfg.label or root_id))
            seen.add(root_id)

        for rule in self.working_rules:
            root_id = str(rule.get("target_root") or "game_root").strip() or "game_root"
            if root_id not in seen:
                choices.append((root_id, root_id))
                seen.add(root_id)

        return choices

    def _rebuild(self) -> None:
        for row in self.tracked_rows:
            self.remove(row)
        self.tracked_rows.clear()
        self._col_size_groups.clear()

        target_choices = self._target_root_choices()
        show_target_root = len(target_choices) > 1
        target_ids = [root_id for root_id, _label in target_choices]
        target_labels = [label for _root_id, label in target_choices]

        target_sg = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        strategy_sg = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        fallback_sg = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        action_sg = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        self._col_size_groups = [target_sg, strategy_sg, fallback_sg, action_sg]

        def _make_col_header(text: str, *, expand: bool = False) -> Gtk.Label:
            lbl = Gtk.Label(label=text)
            lbl.set_xalign(0.0)
            lbl.set_hexpand(expand)
            lbl.set_valign(Gtk.Align.CENTER)
            lbl.set_margin_start(4)
            lbl.add_css_class("dim-label")
            lbl.add_css_class("caption")
            lbl.add_css_class("heading")
            return lbl

        def _make_fallback_cell(
            *,
            selected_fallback: str | None,
            is_hardlink: bool,
            on_fallback_selected: Callable[[Gtk.DropDown, Any], None] | None = None,
        ) -> tuple[Gtk.Stack, Gtk.DropDown]:
            stack = Gtk.Stack()
            stack.set_hhomogeneous(True)
            stack.set_vhomogeneous(True)
            stack.set_valign(Gtk.Align.CENTER)

            fb_drop = Gtk.DropDown.new_from_strings(list(_FALLBACKS))
            fb_drop.set_valign(Gtk.Align.CENTER)
            fb_drop.set_tooltip_text(translate("ui.game_config.deployment.fallback_tooltip"))
            fb_drop.set_selected(_fallback_index(selected_fallback))
            if on_fallback_selected is not None:
                fb_drop.connect("notify::selected", on_fallback_selected)
            stack.add_named(fb_drop, "dropdown")

            none_lbl = Gtk.Label(label="—")
            none_lbl.set_halign(Gtk.Align.CENTER)
            none_lbl.set_valign(Gtk.Align.CENTER)
            none_lbl.add_css_class("dim-label")
            stack.add_named(none_lbl, "none")

            stack.set_visible_child_name("dropdown" if is_hardlink else "none")
            fallback_sg.add_widget(stack)
            return stack, fb_drop

        # Column header row
        header_row = Adw.ActionRow()
        header_row.set_activatable(False)
        header_row.set_selectable(False)
        header_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        header_box.set_hexpand(True)
        header_box.set_valign(Gtk.Align.CENTER)
        header_box.set_margin_top(6)
        header_box.set_margin_bottom(6)
        header_box.set_margin_start(10)
        header_box.set_margin_end(10)

        header_box.append(
            _make_col_header(translate("ui.game_config.deployment.col_pattern"), expand=True)
        )
        if show_target_root:
            target_hdr = _make_col_header(translate("ui.game_config.deployment.col_target"))
            target_sg.add_widget(target_hdr)
            header_box.append(target_hdr)

        strat_hdr = _make_col_header(translate("ui.game_config.deployment.col_strategy"))
        strategy_sg.add_widget(strat_hdr)
        header_box.append(strat_hdr)

        fb_hdr = _make_col_header(translate("ui.game_config.deployment.col_fallback"))
        fallback_sg.add_widget(fb_hdr)
        header_box.append(fb_hdr)

        action_spacer = Gtk.Box()
        action_sg.add_widget(action_spacer)
        header_box.append(action_spacer)

        header_row.set_child(header_box)
        self.add(header_row)
        self.tracked_rows.append(header_row)

        if not self.working_rules:
            empty_row = make_plain_action_row(
                title=translate("ui.game_config.deployment.no_rules_title"),
                subtitle=translate("ui.game_config.deployment.no_rules_subtitle"),
            )
            self.add(empty_row)
            self.tracked_rows.append(empty_row)

        for idx, item in enumerate(self.working_rules):
            row = Adw.ActionRow()
            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            box.set_hexpand(True)
            box.set_valign(Gtk.Align.CENTER)
            box.set_margin_top(6)
            box.set_margin_bottom(6)
            box.set_margin_start(10)
            box.set_margin_end(10)

            pat_entry = Gtk.Entry(text=str(item.get("pattern") or ""))
            pat_entry.set_hexpand(True)
            pat_entry.set_valign(Gtk.Align.CENTER)
            pat_entry.add_css_class("monospace")

            def _on_pat_change(entry: Gtk.Entry, i_idx: int = idx) -> None:
                if i_idx < len(self.working_rules):
                    self.working_rules[i_idx]["pattern"] = entry.get_text()
                    self._notify_changed()

            pat_entry.connect("changed", _on_pat_change)
            box.append(pat_entry)

            if show_target_root:
                target_drop = Gtk.DropDown.new_from_strings(target_labels)
                target_drop.set_valign(Gtk.Align.CENTER)
                target_drop.set_tooltip_text(
                    translate("ui.game_config.deployment.target_root_tooltip")
                )
                cur_target = str(item.get("target_root") or "game_root").strip() or "game_root"
                target_idx = target_ids.index(cur_target) if cur_target in target_ids else 0
                target_drop.set_selected(target_idx)

                def _on_target_change(
                    drop: Gtk.DropDown,
                    _pspec: Any,
                    i_idx: int = idx,
                    ids: list[str] = target_ids,
                ) -> None:
                    if i_idx < len(self.working_rules):
                        sel = drop.get_selected()
                        if 0 <= sel < len(ids):
                            self.working_rules[i_idx]["target_root"] = ids[sel]
                            self._notify_changed()

                target_drop.connect("notify::selected", _on_target_change)
                target_sg.add_widget(target_drop)
                box.append(target_drop)

            strat_drop = Gtk.DropDown.new_from_strings(list(_STRATEGIES))
            strat_drop.set_valign(Gtk.Align.CENTER)
            strat_drop.set_tooltip_text(translate("ui.game_config.deployment.strategy_tooltip"))
            cur_strat = str(item.get("strategy") or "symlink").lower()
            strat_drop.set_selected(_strategy_index(cur_strat))
            strategy_sg.add_widget(strat_drop)
            box.append(strat_drop)

            def _on_fallback_change(drop: Gtk.DropDown, _pspec: Any, i_idx: int = idx) -> None:
                if i_idx < len(self.working_rules):
                    sel = drop.get_selected()
                    self.working_rules[i_idx]["fallback"] = (
                        _FALLBACKS[sel] if 0 <= sel < len(_FALLBACKS) else "symlink"
                    )
                    self._notify_changed()

            fb_stack, fb_drop = _make_fallback_cell(
                selected_fallback=item.get("fallback"),
                is_hardlink=cur_strat == "hardlink",
                on_fallback_selected=_on_fallback_change,
            )
            box.append(fb_stack)

            def _on_strat_change(
                drop: Gtk.DropDown,
                _pspec: Any,
                i_idx: int = idx,
                fallback_stack: Gtk.Stack = fb_stack,
                fallback_widget: Gtk.DropDown = fb_drop,
            ) -> None:
                if i_idx < len(self.working_rules):
                    sel = drop.get_selected()
                    strat = _STRATEGIES[sel] if 0 <= sel < len(_STRATEGIES) else "symlink"
                    self.working_rules[i_idx]["strategy"] = strat
                    is_hardlink = strat == "hardlink"
                    fallback_stack.set_visible_child_name("dropdown" if is_hardlink else "none")
                    if is_hardlink and not self.working_rules[i_idx].get("fallback"):
                        fb_sel = fallback_widget.get_selected()
                        self.working_rules[i_idx]["fallback"] = (
                            _FALLBACKS[fb_sel] if 0 <= fb_sel < len(_FALLBACKS) else "symlink"
                        )
                    elif not is_hardlink:
                        self.working_rules[i_idx]["fallback"] = None
                    self._notify_changed()

            strat_drop.connect("notify::selected", _on_strat_change)

            del_label = translate("ui.game_config.deployment.remove_rule_tooltip")
            del_btn = icons.create_symbolic_button(
                icons.DELETE,
                css_classes=("destructive-action",),
                tooltip_text=del_label,
                accessible_label=del_label,
            )
            del_btn.set_valign(Gtk.Align.CENTER)

            def _remove_rule(_btn: Gtk.Button, i_idx: int = idx) -> None:
                if i_idx < len(self.working_rules):
                    self.working_rules.pop(i_idx)
                    self._rebuild()
                    self._notify_changed()

            del_btn.connect("clicked", _remove_rule)
            action_sg.add_widget(del_btn)
            box.append(del_btn)

            row.set_child(box)
            self.add(row)
            self.tracked_rows.append(row)

        # Add new rule row
        add_row = Adw.ActionRow()
        add_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        add_box.set_hexpand(True)
        add_box.set_valign(Gtk.Align.CENTER)
        add_box.set_margin_top(6)
        add_box.set_margin_bottom(6)
        add_box.set_margin_start(10)
        add_box.set_margin_end(10)

        new_pat_entry = Gtk.Entry(
            placeholder_text=translate("ui.game_config.deployment.pattern_placeholder")
        )
        new_pat_entry.set_hexpand(True)
        new_pat_entry.set_valign(Gtk.Align.CENTER)
        new_pat_entry.add_css_class("monospace")
        add_box.append(new_pat_entry)

        new_target_drop: Gtk.DropDown | None = None
        if show_target_root:
            new_target_drop = Gtk.DropDown.new_from_strings(target_labels)
            new_target_drop.set_valign(Gtk.Align.CENTER)
            new_target_drop.set_tooltip_text(
                translate("ui.game_config.deployment.target_root_tooltip")
            )
            target_sg.add_widget(new_target_drop)
            add_box.append(new_target_drop)

        new_strat_drop = Gtk.DropDown.new_from_strings(list(_STRATEGIES))
        new_strat_drop.set_valign(Gtk.Align.CENTER)
        new_strat_drop.set_tooltip_text(translate("ui.game_config.deployment.strategy_tooltip"))
        strategy_sg.add_widget(new_strat_drop)
        add_box.append(new_strat_drop)

        new_fb_stack, new_fb_drop = _make_fallback_cell(
            selected_fallback="symlink",
            is_hardlink=False,
        )
        add_box.append(new_fb_stack)

        def _on_new_strat_change(drop: Gtk.DropDown, _pspec: Any) -> None:
            sel = drop.get_selected()
            is_hl = sel < len(_STRATEGIES) and _STRATEGIES[sel] == "hardlink"
            new_fb_stack.set_visible_child_name("dropdown" if is_hl else "none")

        new_strat_drop.connect("notify::selected", _on_new_strat_change)

        add_label = translate("ui.game_config.deployment.add_rule_tooltip")
        add_btn = icons.create_symbolic_button(
            icons.ADD,
            css_classes=("suggested-action",),
            tooltip_text=add_label,
            accessible_label=add_label,
        )
        add_btn.remove_css_class("flat")
        add_btn.set_valign(Gtk.Align.CENTER)

        def _add_rule(_widget: Any = None) -> None:
            val = new_pat_entry.get_text().strip()
            if not val:
                return
            strat_sel = new_strat_drop.get_selected()
            strat = _STRATEGIES[strat_sel] if 0 <= strat_sel < len(_STRATEGIES) else "symlink"
            fb_sel = new_fb_drop.get_selected()
            fallback = (
                (_FALLBACKS[fb_sel] if 0 <= fb_sel < len(_FALLBACKS) else "symlink")
                if strat == "hardlink"
                else None
            )
            target_root = "game_root"
            if new_target_drop is not None:
                t_sel = new_target_drop.get_selected()
                if 0 <= t_sel < len(target_ids):
                    target_root = target_ids[t_sel]
            self.working_rules.append(
                {
                    "pattern": val,
                    "strategy": strat,
                    "fallback": fallback,
                    "target_root": target_root,
                }
            )
            self._rebuild()
            self._notify_changed()

        new_pat_entry.connect("activate", _add_rule)
        add_btn.connect("clicked", _add_rule)
        action_sg.add_widget(add_btn)
        add_box.append(add_btn)

        add_row.set_child(add_box)
        self.add(add_row)
        self.tracked_rows.append(add_row)


class PatternChipsGroup(Adw.PreferencesGroup):
    """Compact removable-chip group for skip-deployment patterns or custom folders."""

    def __init__(
        self,
        title: str,
        description: str,
        working_items: list[str] | None = None,
        *,
        placeholder_text: str,
        empty_title: str,
        empty_subtitle: str,
        on_changed: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(
            title=safe_markup_escape(title),
            description=safe_markup_escape(description),
        )
        self.working_items: list[str] = working_items if working_items is not None else []
        self.placeholder_text = placeholder_text
        self.empty_title = empty_title
        self.empty_subtitle = empty_subtitle
        self._on_changed = on_changed
        self.tracked_rows: list[Adw.ActionRow] = []
        self._rebuild()

    def set_items(self, working_items: list[str]) -> None:
        """Replace items and rebuild the chip flow and input row."""
        self.working_items = working_items
        self._rebuild()

    def _notify_changed(self) -> None:
        if self._on_changed is not None:
            self._on_changed()

    def _rebuild(self) -> None:
        for row in self.tracked_rows:
            self.remove(row)
        self.tracked_rows.clear()

        if not self.working_items:
            empty_row = make_plain_action_row(
                title=self.empty_title,
                subtitle=self.empty_subtitle,
            )
            self.add(empty_row)
            self.tracked_rows.append(empty_row)
        else:
            chips_row = Adw.ActionRow()
            chips_row.set_activatable(False)
            wrap_box = CompactWrapBox(spacing=6)
            wrap_box.set_hexpand(True)
            wrap_box.set_margin_top(10)
            wrap_box.set_margin_bottom(10)
            wrap_box.set_margin_start(12)
            wrap_box.set_margin_end(12)

            for idx, item in enumerate(self.working_items):

                def _remove_item(_label: str, i_idx: int = idx) -> None:
                    if i_idx < len(self.working_items):
                        self.working_items.pop(i_idx)
                        self._rebuild()
                        self._notify_changed()

                chip = TagChip(
                    tag_name=item,
                    color=None,
                    removable=True,
                    on_removed=_remove_item,
                )
                chip.label.add_css_class("monospace")
                wrap_box.append(chip)

            chips_row.set_child(wrap_box)
            self.add(chips_row)
            self.tracked_rows.append(chips_row)

        add_row = Adw.ActionRow()
        add_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        add_box.set_hexpand(True)
        add_box.set_valign(Gtk.Align.CENTER)
        add_box.set_margin_top(6)
        add_box.set_margin_bottom(6)
        add_box.set_margin_start(10)
        add_box.set_margin_end(10)

        new_entry = Gtk.Entry(placeholder_text=self.placeholder_text)
        new_entry.set_hexpand(True)
        new_entry.set_valign(Gtk.Align.CENTER)
        new_entry.add_css_class("monospace")
        add_box.append(new_entry)

        add_label = translate("ui.game_config.deployment.add_item_tooltip")
        add_btn = icons.create_symbolic_button(
            icons.ADD,
            css_classes=("suggested-action",),
            tooltip_text=add_label,
            accessible_label=add_label,
        )
        add_btn.remove_css_class("flat")
        add_btn.set_valign(Gtk.Align.CENTER)

        def _add_item(_widget: Any = None) -> None:
            val = new_entry.get_text().strip()
            if not val:
                return
            if val in self.working_items:
                new_entry.set_text("")
                return
            self.working_items.append(val)
            self._rebuild()
            self._notify_changed()

        new_entry.connect("activate", _add_item)
        add_btn.connect("clicked", _add_item)
        add_box.append(add_btn)

        add_row.set_child(add_box)
        self.add(add_row)
        self.tracked_rows.append(add_row)


class LogDirectoriesGroup(Adw.PreferencesGroup):
    """Wide-canvas group for log directories with folder browsing and live path resolution."""

    def __init__(
        self,
        title: str,
        description: str,
        *,
        get_plugin: Callable[[], BaseGamePlugin | None],
        get_deployment_root: Callable[[], Path | None],
        get_parent_window: Callable[[], Gtk.Window | None],
        dialog_title: str,
        placeholder_text: str,
        empty_title: str,
        empty_subtitle: str,
        working_dirs: list[str] | None = None,
        on_changed: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(
            title=safe_markup_escape(title),
            description=safe_markup_escape(description),
        )
        self.working_dirs: list[str] = working_dirs if working_dirs is not None else []
        self._get_plugin = get_plugin
        self._get_deployment_root = get_deployment_root
        self._get_parent_window = get_parent_window
        self.dialog_title = dialog_title
        self.placeholder_text = placeholder_text
        self.empty_title = empty_title
        self.empty_subtitle = empty_subtitle
        self._on_changed = on_changed

        self.tracked_rows: list[Adw.ActionRow] = []
        self._resolution_targets: list[tuple[Gtk.Entry, Gtk.Image, Gtk.Label]] = []
        self._resolution_requests: dict[Gtk.Label, object] = {}
        self._generation = 0
        self._disposed = False
        self._destroy_handler_id = self.connect("destroy", LogDirectoriesGroup._on_destroy)
        self._rebuild()

    def _on_destroy(self) -> None:
        self.dispose()

    def invalidate(self) -> None:
        """Invalidate pending resolution and picker callbacks."""
        self._generation = getattr(self, "_generation", 0) + 1
        pending_resolutions = getattr(self, "_resolution_requests", None)
        if isinstance(pending_resolutions, dict):
            pending_resolutions.clear()

    def dispose(self) -> None:
        if getattr(self, "_disposed", True):
            return
        self._disposed = True
        hid = getattr(self, "_destroy_handler_id", 0)
        self._destroy_handler_id = 0
        if hid and self.handler_is_connected(hid):
            self.disconnect(hid)
        self.invalidate()

    def set_dirs(self, working_dirs: list[str]) -> None:
        """Replace working log directories and rebuild rows."""
        self.invalidate()
        self.working_dirs = working_dirs
        self._rebuild()

    def refresh_resolutions(self) -> None:
        """Re-resolve all displayed entries against the latest draft deployment root."""
        for entry, status_icon, res_lbl in self._resolution_targets:
            self._update_resolved_feedback(entry.get_text(), status_icon, res_lbl)

    def _notify_changed(self) -> None:
        if self._on_changed is not None:
            self._on_changed()

    def _open_folder_dialog(self, on_selected: Callable[[str], None]) -> None:
        plugin = self._get_plugin()
        if plugin is None or self._disposed:
            return
        generation = self._generation
        deployment_root = self._get_deployment_root()

        def _initial_folder() -> Path | None:
            prefix = find_proton_prefix(plugin)
            if prefix is not None and (prefix / "drive_c" / "users").is_dir():
                user_dir = find_wine_user_dir(prefix) or (prefix / "drive_c/users/steamuser")
                local_appdata = user_dir / "AppData/Local"
                return local_appdata if local_appdata.is_dir() else prefix
            if deployment_root and deployment_root.is_dir():
                return deployment_root
            xdg_config = get_xdg_directory("XDG_CONFIG_HOME")
            return xdg_config if xdg_config.is_dir() else None

        def _show_picker(initial_folder: Path | None) -> None:
            if self._disposed or generation != self._generation or self.get_root() is None:
                return
            file_dlg = Gtk.FileDialog(title=self.dialog_title)
            if initial_folder is not None:
                file_dlg.set_initial_folder(Gio.File.new_for_path(str(initial_folder)))
            file_dlg.select_folder(self._get_parent_window(), None, _picked)

        def _picked(dlg: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
            if self._disposed or generation != self._generation:
                return
            try:
                folder = dlg.select_folder_finish(res)
                if folder and (path := folder.get_path()):
                    run_in_background(
                        lambda: to_portable_plugin_path(path, plugin),
                        lambda portable: (
                            on_selected(portable)
                            if not self._disposed
                            and generation == self._generation
                            and self.get_root() is not None
                            else None
                        ),
                    )
            except Exception as e:
                logger.debug("Log folder picker error: %s", e)

        run_in_background(_initial_folder, _show_picker, lambda _err: _show_picker(None))

    def _update_resolved_feedback(
        self, raw_value: str, status_icon: Gtk.Image, lbl: Gtk.Label
    ) -> None:
        trimmed = raw_value.strip()
        if not trimmed:
            self._resolution_requests.pop(lbl, None)
            status_icon.set_visible(False)
            lbl.set_text("")
            lbl.set_tooltip_text(None)
            return

        plugin = self._get_plugin()
        deployment_root = self._get_deployment_root()
        generation = self._generation
        request = object()
        self._resolution_requests[lbl] = request

        def _resolve() -> tuple[str, bool]:
            prefix = find_proton_prefix(plugin) if plugin is not None else None
            path = resolve_portable_path(
                trimmed,
                prefix_dir=prefix,
                deployment_root=deployment_root,
            )
            return str(path or trimmed), path is not None and path.exists()

        def _show_result(result: tuple[str, bool]) -> None:
            if (
                self._disposed
                or generation != self._generation
                or self._resolution_requests.get(lbl) is not request
            ):
                return
            self._resolution_requests.pop(lbl, None)
            path_str, found = result
            status_icon.set_visible(True)
            status_icon.remove_css_class("success")
            status_icon.remove_css_class("dim-label")
            if found:
                status_icon.set_from_icon_name(icons.FOLDER_FOUND)
                status_icon.add_css_class("success")
                status_text = translate("ui.game_config.logs.status_found")
            else:
                status_icon.set_from_icon_name(icons.FOLDER_MISSING)
                status_icon.add_css_class("dim-label")
                status_text = translate("ui.game_config.logs.status_not_found")
            status_icon.set_tooltip_text(status_text)
            lbl.set_text(path_str)
            lbl.set_tooltip_text(f"{path_str} ({status_text})")

        run_in_background(
            _resolve,
            _show_result,
            lambda _err: _show_result((trimmed, False)),
        )

    def _create_resolution_row(self) -> tuple[Gtk.Box, Gtk.Image, Gtk.Label]:
        bottom_hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        bottom_hbox.set_hexpand(True)
        bottom_hbox.set_valign(Gtk.Align.CENTER)

        status_icon = icons.create_symbolic_icon(icons.FOLDER_MISSING, ["dim-label"])
        status_icon.set_pixel_size(15)
        status_icon.set_valign(Gtk.Align.CENTER)
        status_icon.set_visible(False)
        bottom_hbox.append(status_icon)

        lbl = Gtk.Label()
        lbl.set_xalign(0)
        lbl.set_hexpand(True)
        lbl.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        lbl.add_css_class("dim-label")
        lbl.add_css_class("caption")
        lbl.add_css_class("monospace")
        bottom_hbox.append(lbl)

        return bottom_hbox, status_icon, lbl

    def _rebuild(self) -> None:
        self._resolution_requests.clear()
        self._resolution_targets.clear()
        for row in self.tracked_rows:
            self.remove(row)
        self.tracked_rows.clear()

        if not self.working_dirs:
            empty_row = make_plain_action_row(
                title=self.empty_title,
                subtitle=self.empty_subtitle,
            )
            self.add(empty_row)
            self.tracked_rows.append(empty_row)

        for idx, path_val in enumerate(self.working_dirs):
            row = Adw.ActionRow()
            vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            vbox.set_hexpand(True)
            vbox.set_margin_top(6)
            vbox.set_margin_bottom(6)
            vbox.set_margin_start(10)
            vbox.set_margin_end(10)

            top_hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            top_hbox.set_hexpand(True)
            top_hbox.set_valign(Gtk.Align.CENTER)

            entry = Gtk.Entry(text=path_val)
            entry.set_hexpand(True)
            entry.set_valign(Gtk.Align.CENTER)
            entry.add_css_class("monospace")
            top_hbox.append(entry)

            browse_label = translate("ui.game_config.logs.browse_folder_tooltip")
            browse_btn = icons.create_symbolic_button(
                icons.OPEN_FOLDER,
                tooltip_text=browse_label,
                accessible_label=browse_label,
            )
            browse_btn.remove_css_class("flat")
            browse_btn.set_valign(Gtk.Align.CENTER)

            def _on_browse(_btn: Gtk.Button, ent: Gtk.Entry = entry, i_idx: int = idx) -> None:
                def _handle_pick(portable_path: str) -> None:
                    if ent.get_root() is None:
                        return
                    ent.set_text(portable_path)
                    if i_idx < len(self.working_dirs):
                        self.working_dirs[i_idx] = portable_path

                self._open_folder_dialog(_handle_pick)

            browse_btn.connect("clicked", _on_browse)
            top_hbox.append(browse_btn)

            del_label = translate("ui.game_config.logs.remove_log_dir_tooltip")
            del_btn = icons.create_symbolic_button(
                icons.DELETE,
                css_classes=("destructive-action",),
                tooltip_text=del_label,
                accessible_label=del_label,
            )
            del_btn.set_valign(Gtk.Align.CENTER)

            def _remove_dir(_btn: Gtk.Button, i_idx: int = idx) -> None:
                if i_idx < len(self.working_dirs):
                    self.working_dirs.pop(i_idx)
                    self._rebuild()
                    self._notify_changed()

            del_btn.connect("clicked", _remove_dir)
            top_hbox.append(del_btn)
            vbox.append(top_hbox)

            bottom_hbox, status_icon, res_lbl = self._create_resolution_row()
            self._resolution_targets.append((entry, status_icon, res_lbl))
            self._update_resolved_feedback(path_val, status_icon, res_lbl)

            def _on_entry_change(
                ent: Gtk.Entry,
                i_idx: int = idx,
                icon_w: Gtk.Image = status_icon,
                lbl_w: Gtk.Label = res_lbl,
            ) -> None:
                val = ent.get_text()
                if i_idx < len(self.working_dirs):
                    self.working_dirs[i_idx] = val
                self._update_resolved_feedback(val, icon_w, lbl_w)
                self._notify_changed()

            entry.connect("changed", _on_entry_change)
            vbox.append(bottom_hbox)

            row.set_child(vbox)
            self.add(row)
            self.tracked_rows.append(row)

        # Add new directory row
        add_row = Adw.ActionRow()
        add_vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        add_vbox.set_hexpand(True)
        add_vbox.set_margin_top(6)
        add_vbox.set_margin_bottom(6)
        add_vbox.set_margin_start(10)
        add_vbox.set_margin_end(10)

        add_top_hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        add_top_hbox.set_hexpand(True)
        add_top_hbox.set_valign(Gtk.Align.CENTER)

        new_entry = Gtk.Entry(placeholder_text=self.placeholder_text)
        new_entry.set_hexpand(True)
        new_entry.set_valign(Gtk.Align.CENTER)
        new_entry.add_css_class("monospace")
        add_top_hbox.append(new_entry)

        browse_new_label = translate("ui.game_config.logs.browse_folder_tooltip")
        browse_new_btn = icons.create_symbolic_button(
            icons.OPEN_FOLDER,
            tooltip_text=browse_new_label,
            accessible_label=browse_new_label,
        )
        browse_new_btn.remove_css_class("flat")
        browse_new_btn.set_valign(Gtk.Align.CENTER)
        browse_new_btn.connect(
            "clicked", lambda _b: self._open_folder_dialog(lambda p: new_entry.set_text(p))
        )
        add_top_hbox.append(browse_new_btn)

        add_label = translate("ui.game_config.logs.add_log_dir_tooltip")
        add_btn = icons.create_symbolic_button(
            icons.ADD,
            css_classes=("suggested-action",),
            tooltip_text=add_label,
            accessible_label=add_label,
        )
        add_btn.remove_css_class("flat")
        add_btn.set_valign(Gtk.Align.CENTER)

        def _add_dir(_widget: Any = None) -> None:
            val = new_entry.get_text().strip()
            if not val:
                return
            self.working_dirs.append(val)
            self._rebuild()
            self._notify_changed()

        new_entry.connect("activate", _add_dir)
        add_btn.connect("clicked", _add_dir)
        add_top_hbox.append(add_btn)
        add_vbox.append(add_top_hbox)

        add_bottom_hbox, add_status_icon, add_res_lbl = self._create_resolution_row()
        new_entry.connect(
            "changed",
            lambda e: self._update_resolved_feedback(e.get_text(), add_status_icon, add_res_lbl),
        )
        add_vbox.append(add_bottom_hbox)

        add_row.set_child(add_vbox)
        self.add(add_row)
        self.tracked_rows.append(add_row)
