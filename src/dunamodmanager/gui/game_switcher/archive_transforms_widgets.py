"""Interactive GTK 4 / Libadwaita widgets for managing and testing archive transforms."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any

import gi
import yaml

gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Gio", "2.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models.recipe import StagingRecipe
from dunamodmanager.core.plugins.archive_transforms import (
    SUPPORTED_ROUTE_TOKENS,
    ArchiveTransformOrigin,
    ArchiveTransformWarning,
    analyze_archive_transform_warnings,
    build_rule_from_template,
    classify_transform_rule,
    slugify_rule_id,
    validate_archive_transform_rule,
)
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import (
    ArchiveTransformCondition,
    ArchiveTransformMapping,
    ArchiveTransformRule,
)
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.archive_transform_service import (
    ArchiveTransformEngine,
    ArchiveTransformPreviewResult,
)
from dunamodmanager.core.services.staging_recipe_service import StagedModPreviewCandidate
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.game_switcher.game_config_widgets import PatternChipsGroup
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.keybindings import bind_escape_to_close
from dunamodmanager.gui.utils.markup import (
    make_plain_action_row,
    make_plain_preferences_group,
    make_plain_toast,
    safe_markup_escape,
)
from dunamodmanager.gui.utils.scroll_touch import configure_touch_friendly_nested_scroller
from dunamodmanager.gui.utils.window_sizing import clamp_size_to_monitor
from dunamodmanager.gui.wiki_help_window import WikiHelpWindow

logger = logging.getLogger(__name__)

_TOKEN_LEGEND = ", ".join(f"{{{tok}}}" for tok in sorted(SUPPORTED_ROUTE_TOKENS))


def format_transform_warning(warning: ArchiveTransformWarning) -> str:
    """Format a structured ArchiveTransformWarning into a localized message."""
    if warning.code == "empty_when":
        return translate("ui.game_config.transforms.warn_empty_when", name=warning.rule_name)
    if warning.code == "empty_route":
        return translate("ui.game_config.transforms.warn_empty_route", name=warning.rule_name)
    if warning.code == "unknown_token":
        return translate(
            "ui.game_config.transforms.warn_unknown_token",
            name=warning.rule_name,
            token=warning.params.get("token", ""),
        )
    if warning.code == "broad_before_specific":
        return translate(
            "ui.game_config.transforms.warn_broad_before_specific",
            name=warning.rule_name,
        )
    if warning.code == "bare_dll_unguarded":
        return translate(
            "ui.game_config.transforms.warn_bare_dll_unguarded",
            name=warning.rule_name,
        )
    return warning.rule_name


def _summarize_rule(rule: ArchiveTransformRule) -> str:
    """Build a compact human-readable plain-text summary of a rule's trigger and destinations."""
    destinations: list[str] = []
    seen_dests: set[str] = set()
    for entry in rule.route:
        dest = entry.to.strip()
        if dest and dest.lower() not in seen_dests:
            destinations.append(dest)
            seen_dests.add(dest.lower())

    if not destinations:
        base = translate("ui.game_config.transforms.summary_no_routes")
    else:
        dest_str = ", ".join(destinations[:3])
        if len(destinations) > 3:
            dest_str = f"{dest_str} (+{len(destinations) - 3})"
        triggers = rule.when.has_any[:3]
        if triggers:
            trig_str = ", ".join(triggers)
            if len(rule.when.has_any) > 3:
                trig_str = f"{trig_str} (+{len(rule.when.has_any) - 3})"
            base = translate(
                "ui.game_config.transforms.summary_route",
                triggers=trig_str,
                destinations=dest_str,
            )
        else:
            base = translate(
                "ui.game_config.transforms.summary_no_when",
                destinations=dest_str,
            )

    if rule.unwrap_single_folder:
        unwrap = translate("ui.game_config.transforms.summary_unwrap_suffix")
        return f"{base}  {unwrap}"
    return base


def _make_origin_icon(icon_name: str, status_label: str, css_class: str) -> Gtk.Image:
    icon = icons.create_symbolic_icon(icon_name, (css_class,))
    icon.set_valign(Gtk.Align.CENTER)
    icon.set_tooltip_text(status_label)
    return icon


def _disconnect_handlers(handlers: list[tuple[Any, int]]) -> None:
    """Safely disconnect tracked GObject signal handlers and clear the list."""
    for obj, hid in handlers:
        try:
            if GObject.signal_handler_is_connected(obj, hid):
                obj.disconnect(hid)
        except Exception as err:
            logger.debug("Signal disconnect skipped: %s", err)
    handlers.clear()


class ArchiveTransformsGroup(Adw.PreferencesGroup):
    """Ordered preferences group for viewing, toggling, and editing archive transforms."""

    def __init__(
        self,
        *,
        get_plugin: Callable[[], BaseGamePlugin | None],
        get_parent_window: Callable[[], Gtk.Window | None],
        on_changed: Callable[[], None] | None = None,
        on_test_rules: Callable[[], None] | None = None,
        on_reevaluate_mods: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(
            title=safe_markup_escape(translate("ui.game_config.transforms.title")),
            description=safe_markup_escape(translate("ui.game_config.transforms.desc")),
        )
        self._get_plugin: Callable[[], BaseGamePlugin | None] | None = get_plugin
        self._get_parent_window: Callable[[], Gtk.Window | None] | None = get_parent_window
        self._on_changed = on_changed
        self._on_test_rules = on_test_rules
        self._on_reevaluate_mods = on_reevaluate_mods

        self.working_rules: list[ArchiveTransformRule] = []
        self._bundled_by_id: dict[str, ArchiveTransformRule] = {}
        self._bundled_order: list[ArchiveTransformRule] = []
        self._is_bundled_game = False
        self.tracked_rows: list[Gtk.Widget] = []
        self._persistent_handlers: list[tuple[Any, int]] = []
        self._row_handlers: list[tuple[Any, int]] = []
        self._disposed = False
        self._rebuild_idle_id: int | None = None

        self._persistent_handlers.append(
            (self, self.connect("destroy", ArchiveTransformsGroup._on_destroy))
        )
        self._build_header_actions()
        self._rebuild()

    def _on_destroy(self) -> None:
        self.dispose()

    def dispose(self) -> None:
        """Release signal handlers, idle sources, and callback references idempotently."""
        if self._disposed:
            return
        self._disposed = True
        if self._rebuild_idle_id is not None:
            GLib.source_remove(self._rebuild_idle_id)
            self._rebuild_idle_id = None
        _disconnect_handlers(self._row_handlers)
        _disconnect_handlers(self._persistent_handlers)
        for row in self.tracked_rows:
            self.remove(row)
        self.tracked_rows.clear()
        self._on_changed = None
        self._get_plugin = None
        self._get_parent_window = None
        self._on_test_rules = None
        self._on_reevaluate_mods = None

    def _schedule_rebuild(self) -> None:
        if self._disposed or self._rebuild_idle_id is not None:
            return

        def _run() -> bool:
            self._rebuild_idle_id = None
            if not self._disposed:
                self._rebuild()
            return GLib.SOURCE_REMOVE

        self._rebuild_idle_id = GLib.idle_add(_run)

    def _build_header_actions(self) -> None:
        header_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        header_box.set_valign(Gtk.Align.CENTER)

        self.reset_btn = icons.create_symbolic_button(
            icons.RESTORE_DEFAULTS,
            tooltip_text=translate("ui.game_config.transforms.reset_tooltip"),
            accessible_label=translate("ui.game_config.transforms.reset_tooltip"),
        )
        self.reset_btn.set_valign(Gtk.Align.CENTER)
        self._persistent_handlers.append(
            (self.reset_btn, self.reset_btn.connect("clicked", lambda _b: self._reset_to_bundled()))
        )
        header_box.append(self.reset_btn)

        self.test_btn = Gtk.Button(
            child=icons.create_symbolic_button_content(
                icons.TEST_RULES,
                translate("ui.game_config.transforms.test_btn"),
            )
        )
        self.test_btn.add_css_class("flat")
        self.test_btn.set_valign(Gtk.Align.CENTER)
        self.test_btn.set_tooltip_text(translate("ui.game_config.transforms.test_tooltip"))
        self._persistent_handlers.append(
            (self.test_btn, self.test_btn.connect("clicked", lambda _b: self._trigger_test_rules()))
        )
        header_box.append(self.test_btn)

        self.reeval_btn = icons.create_symbolic_button(
            icons.RERUN,
            tooltip_text=translate("ui.game_config.transforms.reevaluate_tooltip"),
            accessible_label=translate("ui.game_config.transforms.reevaluate_btn"),
        )
        self.reeval_btn.set_valign(Gtk.Align.CENTER)
        self._persistent_handlers.append(
            (
                self.reeval_btn,
                self.reeval_btn.connect("clicked", lambda _b: self._trigger_reevaluate()),
            )
        )
        header_box.append(self.reeval_btn)

        self.add_btn = Gtk.Button(
            child=icons.create_symbolic_button_content(
                icons.ADD,
                translate("ui.game_config.transforms.add_btn"),
            )
        )
        self.add_btn.add_css_class("suggested-action")
        self.add_btn.set_valign(Gtk.Align.CENTER)
        self.add_btn.set_tooltip_text(translate("ui.game_config.transforms.add_tooltip"))
        self._persistent_handlers.append(
            (self.add_btn, self.add_btn.connect("clicked", lambda _b: self.open_add_dialog()))
        )
        header_box.append(self.add_btn)

        self.set_header_suffix(header_box)

    def _trigger_test_rules(self) -> None:
        if not self._disposed and self._on_test_rules is not None:
            self._on_test_rules()

    def _trigger_reevaluate(self) -> None:
        if not self._disposed and self._on_reevaluate_mods is not None:
            self._on_reevaluate_mods()

    def _notify_changed(self) -> None:
        if not self._disposed and self._on_changed is not None:
            self._on_changed()

    def set_rules(
        self,
        working_rules: list[ArchiveTransformRule],
        bundled_rules: Sequence[ArchiveTransformRule] | None = None,
        *,
        is_bundled_game: bool = False,
    ) -> None:
        """Replace working rules and bundled reference metadata, then rebuild rows."""
        if self._disposed:
            return
        self.working_rules = working_rules
        self._is_bundled_game = is_bundled_game
        self._bundled_order = [deepcopy(r) for r in (bundled_rules or ())]
        self._bundled_by_id = {r.id: r for r in self._bundled_order}
        self._rebuild()

    def set_bundled_reference(
        self,
        bundled_rules: Sequence[ArchiveTransformRule],
        *,
        is_bundled_game: bool,
    ) -> None:
        """Update bundled provenance metadata asynchronously after initial load."""
        if self._disposed:
            return
        self._is_bundled_game = is_bundled_game
        self._bundled_order = [deepcopy(r) for r in bundled_rules]
        self._bundled_by_id = {r.id: r for r in self._bundled_order}
        self._rebuild()

    def _differs_from_bundled(self) -> bool:
        if not self._is_bundled_game:
            return False
        current_dicts = [r.to_dict() for r in self.working_rules]
        bundled_dicts = [r.to_dict() for r in self._bundled_order]
        return current_dicts != bundled_dicts

    def _reset_to_bundled(self) -> None:
        if self._disposed or not self._is_bundled_game:
            return
        self.working_rules[:] = [deepcopy(r) for r in self._bundled_order]
        self._rebuild()
        self._notify_changed()

    def open_add_dialog(self) -> None:
        """Open the ArchiveTransformRuleDialog to add a new custom rule."""
        if self._disposed:
            return
        existing_ids = {r.id for r in self.working_rules}
        plugin = self._get_plugin() if self._get_plugin is not None else None
        parent = self._get_parent_window() if self._get_parent_window is not None else None

        def _on_saved(rule: ArchiveTransformRule) -> None:
            if self._disposed:
                return
            # New custom rules default to top priority so they run before broad fallbacks
            self.working_rules.insert(0, deepcopy(rule))
            self._rebuild()
            self._notify_changed()

        dialog = ArchiveTransformRuleDialog(
            parent=parent,
            plugin=plugin,
            rule=None,
            existing_ids=existing_ids,
            is_bundled_rule=False,
            on_saved=_on_saved,
        )
        dialog.present()

    def _find_bundled_rule(self, rule_id: str) -> ArchiveTransformRule | None:
        direct = self._bundled_by_id.get(rule_id)
        if direct is not None:
            return direct
        key = rule_id.strip().lower()
        return next(
            (item for k, item in self._bundled_by_id.items() if k.strip().lower() == key),
            None,
        )

    def open_edit_dialog(self, index: int) -> None:
        """Open the ArchiveTransformRuleDialog for the rule at index."""
        if self._disposed or not (0 <= index < len(self.working_rules)):
            return
        target_rule = self.working_rules[index]
        other_ids = {r.id for i, r in enumerate(self.working_rules) if i != index}
        is_bundled = self._find_bundled_rule(target_rule.id) is not None
        plugin = self._get_plugin() if self._get_plugin is not None else None
        parent = self._get_parent_window() if self._get_parent_window is not None else None

        def _on_saved(updated: ArchiveTransformRule) -> None:
            if not self._disposed and 0 <= index < len(self.working_rules):
                self.working_rules[index] = deepcopy(updated)
                self._rebuild()
                self._notify_changed()

        def _on_duplicated(copied: ArchiveTransformRule) -> None:
            if not self._disposed:
                self.working_rules.insert(0, deepcopy(copied))
                self._rebuild()
                self._notify_changed()

        dialog = ArchiveTransformRuleDialog(
            parent=parent,
            plugin=plugin,
            rule=deepcopy(target_rule),
            existing_ids=other_ids,
            is_bundled_rule=is_bundled,
            on_saved=_on_saved,
            on_duplicated=_on_duplicated,
        )
        dialog.present()

    def _rebuild(self) -> None:
        if self._rebuild_idle_id is not None:
            GLib.source_remove(self._rebuild_idle_id)
            self._rebuild_idle_id = None
        _disconnect_handlers(self._row_handlers)
        for row in self.tracked_rows:
            self.remove(row)
        self.tracked_rows.clear()
        if self._disposed:
            return

        self.reset_btn.set_visible(self._is_bundled_game)
        self.reset_btn.set_sensitive(self._differs_from_bundled())
        self.reeval_btn.set_visible(self._on_reevaluate_mods is not None)
        self.test_btn.set_visible(self._on_test_rules is not None)

        warnings = analyze_archive_transform_warnings(self.working_rules)
        if warnings:
            warn_messages = "\n".join(f"• {format_transform_warning(w)}" for w in warnings[:4])
            if len(warnings) > 4:
                warn_messages = f"{warn_messages}\n• (+{len(warnings) - 4})"
            warn_row = make_plain_action_row(
                title=translate("ui.game_config.transforms.warnings_title"),
                subtitle=warn_messages,
            )
            warn_row.set_subtitle_lines(6)
            warn_icon = icons.create_symbolic_icon(icons.WARNING, ["warning"])
            warn_icon.set_valign(Gtk.Align.CENTER)
            warn_row.add_prefix(warn_icon)
            self.add(warn_row)
            self.tracked_rows.append(warn_row)

        if not self.working_rules:
            empty_row = make_plain_action_row(
                title=translate("ui.game_config.transforms.empty_title"),
                subtitle=translate("ui.game_config.transforms.empty_subtitle"),
            )
            self.add(empty_row)
            self.tracked_rows.append(empty_row)
            return

        total = len(self.working_rules)
        for idx, rule in enumerate(self.working_rules):
            status = classify_transform_rule(rule, self._bundled_by_id)
            row = make_plain_action_row(
                title=rule.name or rule.id,
                subtitle=_summarize_rule(rule),
            )
            row.set_subtitle_lines(2)
            if not rule.enabled:
                row.add_css_class("dim-label")

            # Prefix: priority index + colored status icon
            prefix_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            prefix_box.set_valign(Gtk.Align.CENTER)

            rank_lbl = Gtk.Label(label=f"#{idx + 1}")
            rank_lbl.add_css_class("monospace")
            rank_lbl.add_css_class("dim-label")
            rank_lbl.add_css_class("caption")
            prefix_box.append(rank_lbl)

            if not status.enabled:
                status_label = translate("ui.game_config.transforms.origin_disabled")
                status_icon = _make_origin_icon(icons.DISABLED, status_label, "dim-label")
            elif status.origin == ArchiveTransformOrigin.CUSTOM:
                status_label = translate("ui.game_config.transforms.origin_custom")
                status_icon = _make_origin_icon(icons.TRANSFORM_CUSTOM, status_label, "success")
            elif status.origin == ArchiveTransformOrigin.MODIFIED:
                status_label = translate("ui.game_config.transforms.origin_modified")
                status_icon = _make_origin_icon(icons.TRANSFORM_MODIFIED, status_label, "warning")
            else:
                status_label = translate("ui.game_config.transforms.origin_bundled")
                status_icon = _make_origin_icon(icons.TRANSFORM_BUNDLED, status_label, "accent")
            prefix_box.append(status_icon)
            row.update_property([Gtk.AccessibleProperty.DESCRIPTION], [status_label])
            row.add_prefix(prefix_box)

            # Suffix controls
            controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            controls.set_valign(Gtk.Align.CENTER)

            toggle_tip = translate("ui.game_config.transforms.toggle_tooltip")
            toggle = Gtk.Switch()
            toggle.set_active(rule.enabled)
            toggle.set_valign(Gtk.Align.CENTER)
            toggle.set_tooltip_text(toggle_tip)
            toggle.update_property([Gtk.AccessibleProperty.LABEL], [toggle_tip])

            def _on_toggled(sw: Gtk.Switch, _pspec: Any, i_idx: int = idx) -> None:
                if i_idx < len(self.working_rules):
                    self.working_rules[i_idx].enabled = sw.get_active()
                    self.reset_btn.set_sensitive(self._differs_from_bundled())
                    self._notify_changed()
                    self._schedule_rebuild()

            self._row_handlers.append((toggle, toggle.connect("notify::active", _on_toggled)))
            controls.append(toggle)

            up_tip = translate("ui.game_config.transforms.move_up_tooltip")
            up_btn = icons.create_symbolic_button(
                icons.MOVE_ROW_UP,
                tooltip_text=up_tip,
                accessible_label=up_tip,
            )
            up_btn.set_valign(Gtk.Align.CENTER)
            up_btn.set_sensitive(idx > 0)

            def _move_up(_btn: Gtk.Button, i_idx: int = idx) -> None:
                if 0 < i_idx < len(self.working_rules):
                    self.working_rules[i_idx - 1], self.working_rules[i_idx] = (
                        self.working_rules[i_idx],
                        self.working_rules[i_idx - 1],
                    )
                    self._rebuild()
                    self._notify_changed()

            self._row_handlers.append((up_btn, up_btn.connect("clicked", _move_up)))
            controls.append(up_btn)

            down_tip = translate("ui.game_config.transforms.move_down_tooltip")
            down_btn = icons.create_symbolic_button(
                icons.MOVE_ROW_DOWN,
                tooltip_text=down_tip,
                accessible_label=down_tip,
            )
            down_btn.set_valign(Gtk.Align.CENTER)
            down_btn.set_sensitive(idx < total - 1)

            def _move_down(_btn: Gtk.Button, i_idx: int = idx) -> None:
                if 0 <= i_idx < len(self.working_rules) - 1:
                    self.working_rules[i_idx + 1], self.working_rules[i_idx] = (
                        self.working_rules[i_idx],
                        self.working_rules[i_idx + 1],
                    )
                    self._rebuild()
                    self._notify_changed()

            self._row_handlers.append((down_btn, down_btn.connect("clicked", _move_down)))
            controls.append(down_btn)

            edit_tip = translate("ui.game_config.transforms.edit_tooltip")
            edit_btn = icons.create_symbolic_button(
                icons.EDIT,
                tooltip_text=edit_tip,
                accessible_label=edit_tip,
            )
            edit_btn.set_valign(Gtk.Align.CENTER)
            self._row_handlers.append(
                (
                    edit_btn,
                    edit_btn.connect("clicked", lambda _b, i_idx=idx: self.open_edit_dialog(i_idx)),
                )
            )
            controls.append(edit_btn)

            if status.is_bundled:
                revert_tip = translate("ui.game_config.transforms.revert_tooltip")
                revert_btn = icons.create_symbolic_button(
                    icons.RESTORE_DEFAULTS,
                    tooltip_text=revert_tip,
                    accessible_label=revert_tip,
                )
                revert_btn.set_valign(Gtk.Align.CENTER)
                revert_btn.set_sensitive(status.is_modified or status.differs_from_bundled_enabled)

                def _revert_rule(_btn: Gtk.Button, i_idx: int = idx, rid: str = rule.id) -> None:
                    bundled_orig = self._find_bundled_rule(rid)
                    if bundled_orig is not None and i_idx < len(self.working_rules):
                        self.working_rules[i_idx] = deepcopy(bundled_orig)
                        self._rebuild()
                        self._notify_changed()

                self._row_handlers.append((revert_btn, revert_btn.connect("clicked", _revert_rule)))
                controls.append(revert_btn)
            else:
                del_tip = translate("ui.game_config.transforms.delete_tooltip")
                del_btn = icons.create_symbolic_button(
                    icons.DELETE,
                    css_classes=("destructive-action",),
                    tooltip_text=del_tip,
                    accessible_label=del_tip,
                )
                del_btn.set_valign(Gtk.Align.CENTER)

                def _delete_rule(_btn: Gtk.Button, i_idx: int = idx) -> None:
                    if i_idx < len(self.working_rules):
                        self.working_rules.pop(i_idx)
                        self._rebuild()
                        self._notify_changed()

                self._row_handlers.append((del_btn, del_btn.connect("clicked", _delete_rule)))
                controls.append(del_btn)

            row.add_suffix(controls)
            self.add(row)
            self.tracked_rows.append(row)


class ArchiveTransformRuleDialog(Adw.Window):
    """Modal dialog for creating or editing a single ArchiveTransformRule."""

    def __init__(
        self,
        *,
        parent: Gtk.Window | None,
        plugin: BaseGamePlugin | None,
        rule: ArchiveTransformRule | None,
        existing_ids: set[str],
        is_bundled_rule: bool,
        on_saved: Callable[[ArchiveTransformRule], None],
        on_duplicated: Callable[[ArchiveTransformRule], None] | None = None,
        is_new: bool | None = None,
    ) -> None:
        creating = (rule is None) if is_new is None else is_new
        default_w, default_h = clamp_size_to_monitor(760, 740, parent=parent)
        super().__init__(
            title=translate(
                "ui.game_config.transforms.dialog.add_title"
                if creating
                else "ui.game_config.transforms.dialog.edit_title"
            ),
            modal=True,
            default_width=default_w,
            default_height=default_h,
        )
        if parent is not None:
            self.set_transient_for(parent)

        self._plugin: BaseGamePlugin | None = plugin
        self._is_new = creating
        self._is_bundled_rule = is_bundled_rule
        self._existing_ids = set(existing_ids)
        self._on_saved: Callable[[ArchiveTransformRule], None] | None = on_saved
        self._on_duplicated: Callable[[ArchiveTransformRule], None] | None = on_duplicated
        self._id_manually_edited = rule is not None
        self._setting_up = False
        self._disposed = False

        initial = (
            deepcopy(rule)
            if rule is not None
            else build_rule_from_template("blank", existing_ids, plugin)
        )
        self._working_has_any: list[str] = list(initial.when.has_any)
        self._working_missing_all: list[str] = list(initial.when.missing_all)
        self._working_routes: list[dict[str, Any]] = [
            {"match": r.match, "to": r.to, "exclude": list(r.exclude)} for r in initial.route
        ]
        self._route_rows: list[Gtk.Widget] = []
        self._persistent_handlers: list[tuple[Any, int]] = []
        self._route_handlers: list[tuple[Any, int]] = []
        self.template_buttons: dict[str, Gtk.CheckButton] = {}
        self.template_rows: dict[str, Adw.ActionRow] = {}
        self._new_route_match: Gtk.Entry | None = None
        self._new_route_to: Gtk.Entry | None = None
        self._dup_btn: Gtk.Button | None = None
        self._escape_controller: Gtk.EventControllerKey | None = None

        self._build_ui(initial)
        self._escape_controller = bind_escape_to_close(self)
        self._persistent_handlers.append(
            (self, self.connect("close-request", ArchiveTransformRuleDialog._on_close_request))
        )
        self._persistent_handlers.append(
            (self, self.connect("destroy", ArchiveTransformRuleDialog._on_destroy))
        )
        self._validate_live()

    def _on_close_request(self) -> bool:
        self.dispose()
        return False

    def _on_destroy(self) -> None:
        self.dispose()

    def dispose(self) -> None:
        """Release signal handlers, controllers, and callback references idempotently."""
        if self._disposed:
            return
        self._disposed = True
        _disconnect_handlers(self._route_handlers)
        _disconnect_handlers(self._persistent_handlers)
        for btn in self.template_buttons.values():
            btn.set_group(None)
        self.template_buttons.clear()
        self.template_rows.clear()
        for row in self._route_rows:
            self.route_group.remove(row)
        self._route_rows.clear()
        self._new_route_match = None
        self._new_route_to = None
        if self._escape_controller is not None:
            self.remove_controller(self._escape_controller)
            self._escape_controller = None
        self.has_any_group._on_changed = None
        self.missing_all_group._on_changed = None
        for row in list(self.has_any_group.tracked_rows):
            self.has_any_group.remove(row)
        self.has_any_group.tracked_rows.clear()
        for row in list(self.missing_all_group.tracked_rows):
            self.missing_all_group.remove(row)
        self.missing_all_group.tracked_rows.clear()
        self._on_saved = None
        self._on_duplicated = None
        self._plugin = None

    def _build_ui(self, initial: ArchiveTransformRule) -> None:
        toolbar_view = Adw.ToolbarView()

        header = Adw.HeaderBar()
        header.set_show_end_title_buttons(True)
        toolbar_view.add_top_bar(header)

        self.banner = Adw.Banner()
        self.banner.set_revealed(False)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_vexpand(True)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(720)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20)
        content.set_margin_top(16)
        content.set_margin_bottom(24)
        content.set_margin_start(20)
        content.set_margin_end(20)
        clamp.set_child(content)
        scrolled.set_child(clamp)

        body_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        body_box.append(self.banner)
        body_box.append(scrolled)
        toolbar_view.set_content(body_box)

        # Starter template single-choice list when creating a new rule
        if self._is_new:
            tpl_group = make_plain_preferences_group(
                title=translate("ui.game_config.transforms.dialog.template_group_title"),
                description=translate("ui.game_config.transforms.dialog.template_group_desc"),
            )
            template_choices = (
                (
                    "blank",
                    translate("ui.game_config.transforms.dialog.template_blank"),
                    translate("ui.game_config.transforms.dialog.template_blank_desc"),
                ),
                (
                    "route_extension",
                    translate("ui.game_config.transforms.dialog.template_route_extension"),
                    translate("ui.game_config.transforms.dialog.template_route_extension_desc"),
                ),
                (
                    "remap_subfolder",
                    translate("ui.game_config.transforms.dialog.template_remap_subfolder"),
                    translate("ui.game_config.transforms.dialog.template_remap_subfolder_desc"),
                ),
                (
                    "wrap_loose_files",
                    translate("ui.game_config.transforms.dialog.template_wrap_loose_files"),
                    translate("ui.game_config.transforms.dialog.template_wrap_loose_files_desc"),
                ),
            )
            first_check: Gtk.CheckButton | None = None
            for tpl_id, tpl_title, tpl_desc in template_choices:
                row = make_plain_action_row(
                    title=tpl_title,
                    subtitle=tpl_desc,
                )
                row.set_subtitle_lines(2)
                check = Gtk.CheckButton()
                check.set_valign(Gtk.Align.CENTER)
                if first_check is None:
                    first_check = check
                    check.set_active(True)
                else:
                    check.set_group(first_check)
                self._persistent_handlers.append(
                    (
                        check,
                        check.connect("toggled", self._on_template_toggled, tpl_id),
                    )
                )
                row.add_prefix(check)
                row.set_activatable_widget(check)
                self.template_buttons[tpl_id] = check
                self.template_rows[tpl_id] = row
                tpl_group.add(row)
            content.append(tpl_group)

        # Identity group
        ident_group = make_plain_preferences_group(
            title=translate("ui.game_config.transforms.dialog.identity_title"),
        )
        self.name_row = Adw.EntryRow(
            title=translate("ui.game_config.transforms.dialog.name_title"),
        )
        self.name_row.set_text(initial.name)
        self._persistent_handlers.append(
            (self.name_row, self.name_row.connect("notify::text", self._on_name_changed))
        )
        ident_group.add(self.name_row)

        self.id_row: Adw.EntryRow | Adw.ActionRow
        if self._is_bundled_rule:
            # Display immutable bundled rule IDs in a plain selectable ActionRow
            # rather than a read-only EntryRow to avoid Gtk.Text touch magnifier issues.
            id_row = make_plain_action_row(
                title=translate("ui.game_config.transforms.dialog.id_title"),
                subtitle=initial.id,
            )
            id_row.set_subtitle_selectable(True)
            id_row.set_activatable(False)
            self.id_row = id_row
        else:
            id_entry = Adw.EntryRow(
                title=translate("ui.game_config.transforms.dialog.id_title"),
            )
            id_entry.set_text(initial.id)
            self._persistent_handlers.append(
                (id_entry, id_entry.connect("notify::text", self._on_id_changed))
            )
            self.id_row = id_entry
        ident_group.add(self.id_row)

        self.desc_row = Adw.EntryRow(
            title=translate("ui.game_config.transforms.dialog.description_title"),
        )
        self.desc_row.set_text(initial.description)
        ident_group.add(self.desc_row)

        self.unwrap_row = Adw.SwitchRow(
            title=translate("ui.game_config.transforms.dialog.unwrap_title"),
            subtitle=translate("ui.game_config.transforms.dialog.unwrap_subtitle"),
        )
        self.unwrap_row.set_active(initial.unwrap_single_folder)
        ident_group.add(self.unwrap_row)

        self.enabled_row = Adw.SwitchRow(
            title=translate("ui.game_config.transforms.dialog.enabled_title"),
            subtitle=translate("ui.game_config.transforms.dialog.enabled_subtitle"),
        )
        self.enabled_row.set_active(initial.enabled)
        self._persistent_handlers.append(
            (
                self.enabled_row,
                self.enabled_row.connect("notify::active", lambda *_: self._validate_live()),
            )
        )
        ident_group.add(self.enabled_row)
        content.append(ident_group)

        # Trigger conditions (when)
        self.has_any_group = PatternChipsGroup(
            title=translate("ui.game_config.transforms.dialog.when_has_any_title"),
            description=translate("ui.game_config.transforms.dialog.when_has_any_desc"),
            working_items=self._working_has_any,
            placeholder_text=translate("ui.game_config.transforms.dialog.when_has_any_placeholder"),
            empty_title=translate("ui.game_config.transforms.dialog.when_has_any_empty_title"),
            empty_subtitle=translate(
                "ui.game_config.transforms.dialog.when_has_any_empty_subtitle"
            ),
            on_changed=self._on_when_changed,
        )
        content.append(self.has_any_group)

        self.missing_all_group = PatternChipsGroup(
            title=translate("ui.game_config.transforms.dialog.when_missing_all_title"),
            description=translate("ui.game_config.transforms.dialog.when_missing_all_desc"),
            working_items=self._working_missing_all,
            placeholder_text=translate(
                "ui.game_config.transforms.dialog.when_missing_all_placeholder"
            ),
            empty_title=translate("ui.game_config.transforms.dialog.when_missing_all_empty_title"),
            empty_subtitle=translate(
                "ui.game_config.transforms.dialog.when_missing_all_empty_subtitle"
            ),
            on_changed=self._on_when_changed,
        )
        content.append(self.missing_all_group)

        # Route mappings
        self.route_group = make_plain_preferences_group(
            title=translate("ui.game_config.transforms.dialog.route_title"),
            description=translate(
                "ui.game_config.transforms.dialog.route_desc",
                tokens=_TOKEN_LEGEND,
            ),
        )
        content.append(self.route_group)
        self._rebuild_routes()

        # Bottom ActionBar
        action_bar = Gtk.ActionBar()
        cancel_btn = Gtk.Button(label=translate("ui.common.cancel"))
        self._persistent_handlers.append(
            (cancel_btn, cancel_btn.connect("clicked", lambda _b: self.close()))
        )
        action_bar.pack_start(cancel_btn)

        if not self._is_new and self._on_duplicated is not None:
            dup_btn = Gtk.Button(
                child=icons.create_symbolic_button_content(
                    icons.COPY,
                    translate("ui.game_config.transforms.dialog.duplicate_btn"),
                )
            )
            dup_btn.set_tooltip_text(
                translate("ui.game_config.transforms.dialog.duplicate_tooltip")
            )
            self._persistent_handlers.append(
                (dup_btn, dup_btn.connect("clicked", lambda _b: self._on_duplicate_clicked()))
            )
            self._dup_btn = dup_btn
            action_bar.pack_start(dup_btn)

        self.save_btn = Gtk.Button(label=translate("ui.game_config.transforms.dialog.save_btn"))
        self.save_btn.add_css_class("suggested-action")
        self._persistent_handlers.append(
            (self.save_btn, self.save_btn.connect("clicked", lambda _b: self._on_save_clicked()))
        )
        action_bar.pack_end(self.save_btn)

        toolbar_view.add_bottom_bar(action_bar)
        self.set_content(toolbar_view)

    def _on_template_toggled(self, btn: Gtk.CheckButton, template_id: str) -> None:
        if self._disposed or self._setting_up or not btn.get_active():
            return
        self._apply_template(template_id)

    def _apply_template(self, template_id: str) -> None:
        tpl_rule = build_rule_from_template(template_id, self._existing_ids, self._plugin)
        self._setting_up = True
        try:
            self.name_row.set_text(tpl_rule.name)
            if isinstance(self.id_row, Adw.EntryRow):
                self.id_row.set_text(tpl_rule.id)
            self.desc_row.set_text(tpl_rule.description)
            self.unwrap_row.set_active(tpl_rule.unwrap_single_folder)
            self.enabled_row.set_active(tpl_rule.enabled)
            self._working_has_any[:] = list(tpl_rule.when.has_any)
            self._working_missing_all[:] = list(tpl_rule.when.missing_all)
            self._working_routes[:] = [
                {"match": r.match, "to": r.to, "exclude": list(r.exclude)} for r in tpl_rule.route
            ]
            self.has_any_group.set_items(self._working_has_any)
            self.missing_all_group.set_items(self._working_missing_all)
            self._rebuild_routes()
            self._id_manually_edited = False
        finally:
            self._setting_up = False
        self._validate_live()

    def _on_name_changed(self, *_args: Any) -> None:
        if self._setting_up:
            return
        if self._is_new and not self._id_manually_edited:
            name_text = self.name_row.get_text().strip()
            if name_text:
                self._setting_up = True
                try:
                    if isinstance(self.id_row, Adw.EntryRow):
                        self.id_row.set_text(slugify_rule_id(name_text, self._existing_ids))
                finally:
                    self._setting_up = False
        self._validate_live()

    def _on_id_changed(self, *_args: Any) -> None:
        if self._setting_up:
            return
        self._id_manually_edited = True
        self._validate_live()

    def _on_when_changed(self) -> None:
        self._validate_live()

    def _rebuild_routes(self) -> None:
        _disconnect_handlers(self._route_handlers)
        for row in self._route_rows:
            self.route_group.remove(row)
        self._route_rows.clear()
        self._new_route_match = None
        self._new_route_to = None
        if self._disposed:
            return

        if not self._working_routes:
            empty_row = make_plain_action_row(
                title=translate("ui.game_config.transforms.dialog.route_empty_title"),
                subtitle=translate("ui.game_config.transforms.dialog.route_empty_subtitle"),
            )
            self.route_group.add(empty_row)
            self._route_rows.append(empty_row)

        total = len(self._working_routes)
        for idx, item in enumerate(self._working_routes):
            row = Adw.ActionRow()
            row.set_activatable(False)
            outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            outer.set_hexpand(True)
            outer.set_margin_top(8)
            outer.set_margin_bottom(8)
            outer.set_margin_start(10)
            outer.set_margin_end(10)

            top_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            top_box.set_hexpand(True)

            match_entry = Gtk.Entry(
                text=str(item.get("match") or ""),
                placeholder_text=translate(
                    "ui.game_config.transforms.dialog.route_match_placeholder"
                ),
            )
            match_entry.set_hexpand(True)
            match_entry.add_css_class("monospace")

            def _on_match(entry: Gtk.Entry, i_idx: int = idx) -> None:
                if i_idx < len(self._working_routes):
                    self._working_routes[i_idx]["match"] = entry.get_text()
                    self._validate_live()

            self._route_handlers.append((match_entry, match_entry.connect("changed", _on_match)))
            top_box.append(match_entry)

            arrow = Gtk.Label(label="→")
            arrow.add_css_class("dim-label")
            top_box.append(arrow)

            to_entry = Gtk.Entry(
                text=str(item.get("to") or ""),
                placeholder_text=translate("ui.game_config.transforms.dialog.route_to_placeholder"),
            )
            to_entry.set_hexpand(True)
            to_entry.add_css_class("monospace")

            def _on_to(entry: Gtk.Entry, i_idx: int = idx) -> None:
                if i_idx < len(self._working_routes):
                    self._working_routes[i_idx]["to"] = entry.get_text()
                    self._validate_live()

            self._route_handlers.append((to_entry, to_entry.connect("changed", _on_to)))
            top_box.append(to_entry)

            up_tip = translate("ui.game_config.transforms.dialog.route_move_up_tooltip")
            up_btn = icons.create_symbolic_button(
                icons.MOVE_ROW_UP,
                tooltip_text=up_tip,
                accessible_label=up_tip,
            )
            up_btn.set_sensitive(idx > 0)

            def _move_up(_btn: Gtk.Button, i_idx: int = idx) -> None:
                if 0 < i_idx < len(self._working_routes):
                    self._working_routes[i_idx - 1], self._working_routes[i_idx] = (
                        self._working_routes[i_idx],
                        self._working_routes[i_idx - 1],
                    )
                    self._rebuild_routes()
                    self._validate_live()

            self._route_handlers.append((up_btn, up_btn.connect("clicked", _move_up)))
            top_box.append(up_btn)

            down_tip = translate("ui.game_config.transforms.dialog.route_move_down_tooltip")
            down_btn = icons.create_symbolic_button(
                icons.MOVE_ROW_DOWN,
                tooltip_text=down_tip,
                accessible_label=down_tip,
            )
            down_btn.set_sensitive(idx < total - 1)

            def _move_down(_btn: Gtk.Button, i_idx: int = idx) -> None:
                if 0 <= i_idx < len(self._working_routes) - 1:
                    self._working_routes[i_idx + 1], self._working_routes[i_idx] = (
                        self._working_routes[i_idx],
                        self._working_routes[i_idx + 1],
                    )
                    self._rebuild_routes()
                    self._validate_live()

            self._route_handlers.append((down_btn, down_btn.connect("clicked", _move_down)))
            top_box.append(down_btn)

            rm_tip = translate("ui.game_config.transforms.dialog.route_remove_tooltip")
            rm_btn = icons.create_symbolic_button(
                icons.DELETE,
                css_classes=("destructive-action",),
                tooltip_text=rm_tip,
                accessible_label=rm_tip,
            )

            def _remove(_btn: Gtk.Button, i_idx: int = idx) -> None:
                if i_idx < len(self._working_routes):
                    self._working_routes.pop(i_idx)
                    self._rebuild_routes()
                    self._validate_live()

            self._route_handlers.append((rm_btn, rm_btn.connect("clicked", _remove)))
            top_box.append(rm_btn)
            outer.append(top_box)

            excl_list = item.get("exclude") or []
            excl_entry = Gtk.Entry(
                text=", ".join(str(x) for x in excl_list),
                placeholder_text=translate(
                    "ui.game_config.transforms.dialog.route_exclude_placeholder"
                ),
            )
            excl_entry.set_hexpand(True)
            excl_entry.add_css_class("monospace")
            excl_entry.set_tooltip_text(
                translate("ui.game_config.transforms.dialog.route_col_exclude")
            )

            def _on_excl(entry: Gtk.Entry, i_idx: int = idx) -> None:
                if i_idx < len(self._working_routes):
                    parsed = [p.strip() for p in entry.get_text().split(",") if p.strip()]
                    self._working_routes[i_idx]["exclude"] = parsed
                    self._validate_live()

            self._route_handlers.append((excl_entry, excl_entry.connect("changed", _on_excl)))
            outer.append(excl_entry)

            row.set_child(outer)
            self.route_group.add(row)
            self._route_rows.append(row)

        # Inline add-route row
        add_row = Adw.ActionRow()
        add_row.set_activatable(False)
        add_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        add_box.set_hexpand(True)
        add_box.set_margin_top(6)
        add_box.set_margin_bottom(6)
        add_box.set_margin_start(10)
        add_box.set_margin_end(10)

        new_match = Gtk.Entry(
            placeholder_text=translate("ui.game_config.transforms.dialog.route_col_match")
        )
        new_match.set_hexpand(True)
        new_match.add_css_class("monospace")
        self._route_handlers.append(
            (new_match, new_match.connect("changed", lambda _e: self._validate_live()))
        )
        self._new_route_match = new_match
        add_box.append(new_match)

        new_to = Gtk.Entry(
            placeholder_text=translate("ui.game_config.transforms.dialog.route_col_to")
        )
        new_to.set_hexpand(True)
        new_to.add_css_class("monospace")
        self._route_handlers.append(
            (new_to, new_to.connect("changed", lambda _e: self._validate_live()))
        )
        self._new_route_to = new_to
        add_box.append(new_to)

        add_tip = translate("ui.game_config.transforms.dialog.route_add_tooltip")
        add_btn = icons.create_symbolic_button(
            icons.ADD,
            css_classes=("suggested-action",),
            tooltip_text=add_tip,
            accessible_label=add_tip,
        )
        add_btn.remove_css_class("flat")

        def _add_route(_w: Any = None) -> None:
            m = new_match.get_text().strip()
            t = new_to.get_text().strip()
            if not m or not t:
                return
            self._working_routes.append({"match": m, "to": t, "exclude": []})
            self._rebuild_routes()
            self._validate_live()

        self._route_handlers.append((new_match, new_match.connect("activate", _add_route)))
        self._route_handlers.append((new_to, new_to.connect("activate", _add_route)))
        self._route_handlers.append((add_btn, add_btn.connect("clicked", _add_route)))
        add_box.append(add_btn)

        add_row.set_child(add_box)
        self.route_group.add(add_row)
        self._route_rows.append(add_row)

    def build_rule(self) -> ArchiveTransformRule:
        """Assemble the current form inputs into an ArchiveTransformRule."""
        routes = [
            ArchiveTransformMapping(
                match=str(item.get("match") or "").strip(),
                to=str(item.get("to") or "").strip(),
                exclude=[str(e).strip() for e in (item.get("exclude") or []) if str(e).strip()],
            )
            for item in self._working_routes
        ]
        # Commit any pending inline "Add route" entry so typed values are not silently lost
        pending_match = (
            self._new_route_match.get_text().strip() if self._new_route_match is not None else ""
        )
        pending_to = self._new_route_to.get_text().strip() if self._new_route_to is not None else ""
        if pending_match or pending_to:
            routes.append(ArchiveTransformMapping(match=pending_match, to=pending_to, exclude=[]))
        rule_id = (
            (self.id_row.get_subtitle() or "").strip()
            if isinstance(self.id_row, Adw.ActionRow)
            else self.id_row.get_text().strip()
        )
        return ArchiveTransformRule(
            id=rule_id,
            name=self.name_row.get_text().strip(),
            description=self.desc_row.get_text().strip(),
            unwrap_single_folder=self.unwrap_row.get_active(),
            enabled=self.enabled_row.get_active(),
            when=ArchiveTransformCondition(
                has_any=[p.strip() for p in self._working_has_any if p.strip()],
                missing_all=[p.strip() for p in self._working_missing_all if p.strip()],
            ),
            route=routes,
        )

    def _validate_live(self) -> list[str]:
        rule = self.build_rule()
        errors = validate_archive_transform_rule(rule, existing_ids=self._existing_ids)
        warnings = analyze_archive_transform_warnings([rule]) if not errors else []
        if errors:
            self.banner.set_title(errors[0])
            self.banner.set_revealed(True)
            self.save_btn.set_sensitive(False)
            if self._dup_btn is not None:
                self._dup_btn.set_sensitive(False)
        elif warnings:
            self.banner.set_title(format_transform_warning(warnings[0]))
            self.banner.set_revealed(True)
            self.save_btn.set_sensitive(True)
            if self._dup_btn is not None:
                self._dup_btn.set_sensitive(True)
        else:
            self.banner.set_revealed(False)
            self.save_btn.set_sensitive(True)
            if self._dup_btn is not None:
                self._dup_btn.set_sensitive(True)
        return errors

    def _on_save_clicked(self) -> None:
        if self._disposed or self._on_saved is None:
            return
        errors = self._validate_live()
        if errors:
            return
        rule = self.build_rule()
        self._on_saved(rule)
        self.close()

    def _on_duplicate_clicked(self) -> None:
        if self._disposed or self._on_duplicated is None:
            return
        if self._validate_live():
            return
        rule = self.build_rule()
        taken = set(self._existing_ids)
        if rule.id:
            taken.add(rule.id)
        copied = deepcopy(rule)
        copied.id = slugify_rule_id(f"{rule.id or rule.name}_custom", taken)
        copied.name = (
            translate("ui.game_config.transforms.dialog.duplicate_name_format", name=rule.name)
            if rule.name
            else copied.id
        )
        self._on_duplicated(copied)
        self.close()


class ArchiveTransformTesterDialog(Adw.Window):
    """Read-only dry-run tester evaluating draft rules against a staged mod or folder."""

    def __init__(
        self,
        *,
        parent: Gtk.Window | None,
        manager: Any,
        plugin: BaseGamePlugin,
        draft_rules: Sequence[ArchiveTransformRule],
    ) -> None:
        default_w, default_h = clamp_size_to_monitor(700, 620, parent=parent)
        super().__init__(
            title=translate("ui.game_config.transforms.tester.title"),
            modal=True,
            default_width=default_w,
            default_height=default_h,
        )
        if parent is not None:
            self.set_transient_for(parent)

        self._manager: Any = manager
        self._plugin: BaseGamePlugin | None = plugin
        self._draft_rules = [deepcopy(r) for r in draft_rules]
        self._candidates: list[StagedModPreviewCandidate] = []
        self._custom_folder: Path | None = None
        self._populating_candidates = False
        self._disposed = False
        self._load_generation = 0
        self._browse_generation = 0
        self._test_generation = 0
        self._chooser_cancel: Gio.Cancellable | None = None
        self._result_rows: list[Gtk.Widget] = []
        self._mapping_rows: list[Gtk.Widget] = []
        self._persistent_handlers: list[tuple[Any, int]] = []
        self._escape_controller: Gtk.EventControllerKey | None = None

        self._build_ui()
        self._escape_controller = bind_escape_to_close(self)
        self._persistent_handlers.append(
            (self, self.connect("close-request", ArchiveTransformTesterDialog._on_close_request))
        )
        self._persistent_handlers.append(
            (self, self.connect("destroy", ArchiveTransformTesterDialog._on_destroy))
        )
        self._load_candidates_async()

    def _on_close_request(self) -> bool:
        self.dispose()
        return False

    def _on_destroy(self) -> None:
        self.dispose()

    def dispose(self) -> None:
        """Release signal handlers, async operations, and references idempotently."""
        if self._disposed:
            return
        self._disposed = True
        self._load_generation += 1
        self._browse_generation += 1
        self._test_generation += 1
        if self._chooser_cancel is not None:
            self._chooser_cancel.cancel()
            self._chooser_cancel = None
        _disconnect_handlers(self._persistent_handlers)
        if self._escape_controller is not None:
            self.remove_controller(self._escape_controller)
            self._escape_controller = None
        self._clear_results()
        self._manager = None
        self._plugin = None
        self._candidates.clear()
        self._draft_rules.clear()
        self._custom_folder = None

    def _build_ui(self) -> None:
        toolbar_view = Adw.ToolbarView()

        header = Adw.HeaderBar()
        header.set_show_end_title_buttons(True)
        header.set_title_widget(
            Adw.WindowTitle(
                title=translate("ui.game_config.transforms.tester.title"),
                subtitle=translate("ui.game_config.transforms.tester.subtitle"),
            )
        )
        toolbar_view.add_top_bar(header)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_vexpand(True)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(660)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20)
        content.set_margin_top(16)
        content.set_margin_bottom(24)
        content.set_margin_start(20)
        content.set_margin_end(20)
        clamp.set_child(content)
        scrolled.set_child(clamp)
        toolbar_view.set_content(scrolled)

        # Source picker group
        source_group = make_plain_preferences_group(
            title=translate("ui.game_config.transforms.tester.source_group_title"),
            description=translate("ui.game_config.transforms.tester.source_group_desc"),
        )
        self.mod_combo = Adw.ComboRow(
            title=translate("ui.game_config.transforms.tester.staged_mod_row"),
        )
        self.mod_combo.set_model(
            Gtk.StringList.new([translate("ui.game_config.transforms.tester.no_staged_mods")])
        )
        self.mod_combo.set_sensitive(False)
        self._persistent_handlers.append(
            (self.mod_combo, self.mod_combo.connect("notify::selected", self._on_mod_selected))
        )
        source_group.add(self.mod_combo)

        self.folder_row = make_plain_action_row(
            title=translate("ui.game_config.transforms.tester.selected_folder_row"),
            subtitle=translate("ui.game_config.general.no_file_selected"),
        )
        browse_btn = Gtk.Button(
            label=translate("ui.game_config.transforms.tester.browse_folder_btn")
        )
        browse_btn.set_valign(Gtk.Align.CENTER)
        self._persistent_handlers.append(
            (browse_btn, browse_btn.connect("clicked", lambda _b: self._on_browse_folder()))
        )
        self.folder_row.add_suffix(browse_btn)
        source_group.add(self.folder_row)
        content.append(source_group)

        # Result group
        self.result_group = make_plain_preferences_group(
            title=translate("ui.game_config.transforms.tester.result_group_title"),
        )
        content.append(self.result_group)

        # Mappings group
        self.mappings_group = make_plain_preferences_group(
            title=translate("ui.game_config.transforms.tester.mappings_group_title"),
        )
        content.append(self.mappings_group)

        self._show_idle_state()

        action_bar = Gtk.ActionBar()
        close_btn = Gtk.Button(label=translate("ui.common.close"))
        self._persistent_handlers.append(
            (close_btn, close_btn.connect("clicked", lambda _b: self.close()))
        )
        action_bar.pack_start(close_btn)

        self.run_btn = Gtk.Button(label=translate("ui.game_config.transforms.tester.run_btn"))
        self.run_btn.add_css_class("suggested-action")
        self.run_btn.set_sensitive(False)
        self._persistent_handlers.append(
            (self.run_btn, self.run_btn.connect("clicked", lambda _b: self.run_dry_test()))
        )
        action_bar.pack_end(self.run_btn)

        toolbar_view.add_bottom_bar(action_bar)
        self.set_content(toolbar_view)

    def _clear_results(self) -> None:
        for row in self._result_rows:
            self.result_group.remove(row)
        self._result_rows.clear()
        for row in self._mapping_rows:
            self.mappings_group.remove(row)
        self._mapping_rows.clear()

    def _append_empty_mappings_row(self) -> None:
        empty_map = make_plain_action_row(
            title=translate("ui.game_config.transforms.tester.mappings_empty_title"),
            subtitle=translate("ui.game_config.transforms.tester.mappings_empty_subtitle"),
        )
        self.mappings_group.add(empty_map)
        self._mapping_rows.append(empty_map)

    def _show_idle_state(self) -> None:
        self._clear_results()
        idle = make_plain_action_row(
            title=translate("ui.game_config.transforms.tester.result_idle_title"),
            subtitle=translate("ui.game_config.transforms.tester.result_idle_subtitle"),
        )
        self.result_group.add(idle)
        self._result_rows.append(idle)
        self._append_empty_mappings_row()

    def _load_candidates_async(self) -> None:
        if self._disposed or self._plugin is None:
            return
        service = getattr(self._manager, "staging_recipe_service", None)
        if service is None or not hasattr(service, "list_staged_mods_for_transform_preview"):
            return
        domain = self._plugin.domain_name
        self._load_generation += 1
        gen = self._load_generation

        def _task() -> list[StagedModPreviewCandidate]:
            return service.list_staged_mods_for_transform_preview(domain)

        def _done(candidates: list[StagedModPreviewCandidate]) -> None:
            if self._disposed or gen != self._load_generation:
                return
            self._candidates = candidates
            if candidates:
                labels = [
                    f"{c.title} ({c.file_name})" if c.file_name else c.title for c in candidates
                ]
                self._populating_candidates = True
                try:
                    self.mod_combo.set_model(Gtk.StringList.new(labels))
                    self.mod_combo.set_sensitive(True)
                    self.mod_combo.set_selected(0)
                finally:
                    self._populating_candidates = False
                if self._custom_folder is None:
                    self.folder_row.set_subtitle(str(candidates[0].staging_dir))
                self.run_btn.set_sensitive(True)
            else:
                self.mod_combo.set_sensitive(False)
                self.run_btn.set_sensitive(self._custom_folder is not None)

        run_in_background(
            _task,
            _done,
            lambda err: logger.debug("Could not load staged mods for transform tester: %s", err),
        )

    def _on_mod_selected(self, _combo: Adw.ComboRow, _pspec: Any) -> None:
        if self._disposed or self._populating_candidates:
            return
        if self._candidates:
            self._custom_folder = None
            sel = self.mod_combo.get_selected()
            if 0 <= sel < len(self._candidates):
                self.folder_row.set_subtitle(str(self._candidates[sel].staging_dir))
                self.run_btn.set_sensitive(True)

    def _on_browse_folder(self) -> None:
        if self._disposed:
            return
        if self._chooser_cancel is not None:
            self._chooser_cancel.cancel()
        self._chooser_cancel = Gio.Cancellable()
        self._browse_generation += 1
        gen = self._browse_generation
        dlg = Gtk.FileDialog(
            title=translate("ui.game_config.transforms.tester.browse_folder_dialog")
        )

        def _finish(source: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
            if self._disposed or gen != self._browse_generation:
                return
            try:
                folder = source.select_folder_finish(res)
                if folder and (path_str := folder.get_path()):
                    self._custom_folder = Path(path_str)
                    self.folder_row.set_subtitle(path_str)
                    self.run_btn.set_sensitive(True)
                    self.run_dry_test()
            except GLib.Error as err:
                logger.debug("Dry-run folder picker cancelled or failed: %s", err)

        dlg.select_folder(self, self._chooser_cancel, _finish)

    def _selected_target(self) -> tuple[Path, Path | None, str, str, str] | None:
        if self._custom_folder is not None:
            return (self._custom_folder, None, "preview", self._custom_folder.name, "")
        sel = self.mod_combo.get_selected()
        if 0 <= sel < len(self._candidates):
            cand = self._candidates[sel]
            # For already-transformed staged mods, preview against the pristine archive if available
            pristine_archive = (
                cand.archive_path
                if cand.current_auto_transform_id
                and cand.current_auto_transform_id != StagingRecipe.AUTO_TRANSFORM_DISABLED
                and cand.archive_path is not None
                else None
            )
            return (cand.staging_dir, pristine_archive, cand.mod_uid, cand.title, cand.file_name)
        return None

    def run_dry_test(self) -> None:
        """Execute a background read-only preview against the chosen folder or staged mod."""
        if self._disposed or self._plugin is None:
            return
        target = self._selected_target()
        if target is None:
            return
        staging_dir, archive_path, mod_uid, mod_title, file_name = target
        plugin = self._plugin
        draft_rules = list(self._draft_rules)
        self._test_generation += 1
        gen = self._test_generation
        self.run_btn.set_sensitive(False)

        engine = getattr(self._manager, "archive_transform_service", None)
        if engine is None:
            engine = ArchiveTransformEngine()

        def _task() -> ArchiveTransformPreviewResult:
            return engine.preview_transforms(
                staging_dir,
                plugin,
                rules_override=draft_rules,
                archive_path=archive_path,
                mod_uid=mod_uid,
                mod_title=mod_title,
                file_name=file_name,
            )

        def _done(result: ArchiveTransformPreviewResult) -> None:
            if self._disposed or gen != self._test_generation:
                return
            self.run_btn.set_sensitive(True)
            self._render_result(result)

        def _error(err: Exception) -> None:
            if self._disposed or gen != self._test_generation:
                return
            self.run_btn.set_sensitive(True)
            logger.warning("Dry-run archive transform test failed: %s", err)
            self._render_error(err)

        run_in_background(_task, _done, _error)

    def _render_error(self, err: Exception) -> None:
        self._clear_results()
        row = make_plain_action_row(
            title=translate("ui.game_config.transforms.tester.result_error_title"),
            subtitle=translate(
                "ui.game_config.transforms.tester.result_error_subtitle",
                error=str(err),
            ),
        )
        row.set_subtitle_lines(4)
        row.add_prefix(icons.create_symbolic_icon(icons.WARNING, ["warning"]))
        self.result_group.add(row)
        self._result_rows.append(row)
        self._append_empty_mappings_row()

    def _render_result(self, result: ArchiveTransformPreviewResult) -> None:
        self._clear_results()

        if result.skipped_reason == "missing_dir":
            row = make_plain_action_row(
                title=translate("ui.game_config.transforms.tester.result_missing_title"),
                subtitle=translate("ui.game_config.transforms.tester.result_missing_subtitle"),
            )
            row.add_prefix(icons.create_symbolic_icon(icons.WARNING, ["warning"]))
        elif result.skipped_reason == "fomod":
            row = make_plain_action_row(
                title=translate("ui.game_config.transforms.tester.result_fomod_title"),
                subtitle=translate("ui.game_config.transforms.tester.result_fomod_subtitle"),
            )
            row.add_prefix(icons.create_symbolic_icon(icons.INFORMATION, ["accent"]))
        elif result.matched_rule_id == "unwrap_single_folder":
            row = make_plain_action_row(
                title=translate("ui.game_config.transforms.tester.result_unwrap_only_title"),
                subtitle=translate(
                    "ui.game_config.transforms.tester.result_unwrap_only_subtitle",
                    wrapper=result.unwrapped_wrapper or "",
                    count=result.evaluated_files,
                ),
            )
            row.add_prefix(icons.create_symbolic_icon(icons.CHECKED, ["success"]))
        elif result.matched_rule_id is not None:
            row = make_plain_action_row(
                title=translate(
                    "ui.game_config.transforms.tester.result_matched_title",
                    name=result.matched_rule_name or result.matched_rule_id,
                ),
                subtitle=translate(
                    "ui.game_config.transforms.tester.result_matched_subtitle",
                    rule_id=result.matched_rule_id,
                    count=result.evaluated_files,
                ),
            )
            row.add_prefix(icons.create_symbolic_icon(icons.CHECKED, ["success"]))
        else:
            row = make_plain_action_row(
                title=translate("ui.game_config.transforms.tester.result_no_match_title"),
                subtitle=translate(
                    "ui.game_config.transforms.tester.result_no_match_subtitle",
                    count=result.evaluated_files,
                ),
            )
            row.add_prefix(icons.create_symbolic_icon(icons.INFORMATION, ["dim-label"]))

        self.result_group.add(row)
        self._result_rows.append(row)

        if result.unwrapped_wrapper:
            wrap_row = make_plain_action_row(
                title=translate("ui.game_config.transforms.tester.result_wrapper_row"),
                subtitle=result.unwrapped_wrapper,
            )
            self.result_group.add(wrap_row)
            self._result_rows.append(wrap_row)

        if not result.folder_mappings:
            self._append_empty_mappings_row()
            return

        for src, dest in sorted(result.folder_mappings.items()):
            map_row = make_plain_action_row(
                title=src,
                subtitle=f"→ {dest}",
            )
            map_row.add_css_class("monospace")
            self.mappings_group.add(map_row)
            self._mapping_rows.append(map_row)


class EffectivePluginYamlDialog(Adw.Window):
    """Read-only inspector displaying both the merged effective YAML and sparse user overrides."""

    def __init__(
        self,
        *,
        parent: Gtk.Window | None,
        plugin: BaseGamePlugin,
    ) -> None:
        default_w, default_h = clamp_size_to_monitor(760, 640, parent=parent)
        super().__init__(
            title=translate("ui.game_config.transforms.yaml_viewer.title"),
            modal=True,
            default_width=default_w,
            default_height=default_h,
        )
        if parent is not None:
            self.set_transient_for(parent)

        self._plugin: BaseGamePlugin | None = plugin
        self._disposed = False
        self._effective_yaml = ""
        self._override_yaml = ""
        self._persistent_handlers: list[tuple[Any, int]] = []
        self._escape_controller: Gtk.EventControllerKey | None = None

        self._build_ui()
        self._escape_controller = bind_escape_to_close(self)
        self._persistent_handlers.append(
            (self, self.connect("close-request", EffectivePluginYamlDialog._on_close_request))
        )
        self._persistent_handlers.append(
            (self, self.connect("destroy", EffectivePluginYamlDialog._on_destroy))
        )
        self._load_yaml_async()

    def _on_close_request(self) -> bool:
        self.dispose()
        return False

    def _on_destroy(self) -> None:
        self.dispose()

    def dispose(self) -> None:
        """Release signal handlers, controllers, and plugin references idempotently."""
        if self._disposed:
            return
        self._disposed = True
        _disconnect_handlers(self._persistent_handlers)
        if self._escape_controller is not None:
            self.remove_controller(self._escape_controller)
            self._escape_controller = None
        self._plugin = None
        self._effective_yaml = ""
        self._override_yaml = ""

    def _build_ui(self) -> None:
        self.toast_overlay = Adw.ToastOverlay()
        toolbar_view = Adw.ToolbarView()

        header = Adw.HeaderBar()
        header.set_show_end_title_buttons(True)
        self.view_stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher(
            stack=self.view_stack,
            policy=Adw.ViewSwitcherPolicy.WIDE,
        )
        header.set_title_widget(switcher)
        toolbar_view.add_top_bar(header)

        self.effective_buffer = Gtk.TextBuffer()
        self.override_buffer = Gtk.TextBuffer()

        eff_page, _ = self._make_yaml_page(
            self.effective_buffer,
            translate("ui.game_config.transforms.yaml_viewer.effective_desc"),
        )
        self.view_stack.add_titled_with_icon(
            eff_page,
            "effective",
            translate("ui.game_config.transforms.yaml_viewer.tab_effective"),
            icons.SETTINGS_FILE,
        )

        assert self._plugin is not None
        self._override_desc_label: Gtk.Label | None = None
        ovr_page, self._override_desc_label = self._make_yaml_page(
            self.override_buffer,
            translate(
                "ui.game_config.transforms.yaml_viewer.overrides_desc",
                path=str(
                    plugin_registry.overlay_loader.user_dir
                    / f"{self._plugin.domain_name.lower()}.yaml"
                ),
            ),
        )
        self.view_stack.add_titled_with_icon(
            ovr_page,
            "overrides",
            translate("ui.game_config.transforms.yaml_viewer.tab_overrides"),
            icons.EDIT_CONFIG_FILE,
        )

        toolbar_view.set_content(self.view_stack)

        action_bar = Gtk.ActionBar()
        docs_btn = Gtk.Button(
            child=icons.create_symbolic_button_content(
                icons.DOCUMENTATION,
                translate("ui.game_config.transforms.yaml_viewer.schema_docs_btn"),
            )
        )
        self._persistent_handlers.append(
            (
                docs_btn,
                docs_btn.connect(
                    "clicked",
                    lambda _b: WikiHelpWindow.open(
                        transient_for=self,
                        initial_file="Game-Config-Schema.md",
                    ),
                ),
            )
        )
        action_bar.pack_start(docs_btn)

        copy_btn = Gtk.Button(
            child=icons.create_symbolic_button_content(
                icons.COPY,
                translate("ui.game_config.transforms.yaml_viewer.copy_btn"),
            )
        )
        copy_btn.add_css_class("suggested-action")
        self._persistent_handlers.append(
            (copy_btn, copy_btn.connect("clicked", lambda _b: self._copy_active_yaml()))
        )
        action_bar.pack_end(copy_btn)

        toolbar_view.add_bottom_bar(action_bar)
        self.toast_overlay.set_child(toolbar_view)
        self.set_content(self.toast_overlay)

    @staticmethod
    def _make_yaml_page(
        text_buffer: Gtk.TextBuffer, caption_text: str
    ) -> tuple[Gtk.Box, Gtk.Label]:
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        page.set_margin_top(12)
        page.set_margin_bottom(12)
        page.set_margin_start(16)
        page.set_margin_end(16)

        caption = Gtk.Label(label=caption_text)
        caption.set_xalign(0.0)
        caption.set_wrap(True)
        caption.add_css_class("dim-label")
        caption.add_css_class("caption")
        page.append(caption)

        text_view = Gtk.TextView(buffer=text_buffer)
        text_view.set_editable(False)
        text_view.set_cursor_visible(False)
        text_view.set_monospace(True)
        text_view.set_top_margin(10)
        text_view.set_bottom_margin(10)
        text_view.set_left_margin(12)
        text_view.set_right_margin(12)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)
        scrolled.add_css_class("card")
        configure_touch_friendly_nested_scroller(scrolled)
        scrolled.set_child(text_view)
        page.append(scrolled)
        return page, caption

    def _load_yaml_async(self) -> None:
        if self._disposed or self._plugin is None:
            return
        domain = self._plugin.domain_name
        effective_dict = self._plugin.to_dict()

        def _task() -> tuple[str, str]:
            loader = plugin_registry.overlay_loader
            raw_override = loader.load_user_overlay_raw(domain)
            overlay_err = (
                loader.get_overlay_error(domain) if hasattr(loader, "get_overlay_error") else None
            )
            eff_str = yaml.safe_dump(
                effective_dict,
                sort_keys=False,
                allow_unicode=True,
                default_flow_style=False,
            )
            if raw_override:
                ovr_str = yaml.safe_dump(
                    raw_override,
                    sort_keys=False,
                    allow_unicode=True,
                    default_flow_style=False,
                )
            elif isinstance(overlay_err, str) and overlay_err:
                ovr_str = translate(
                    "ui.game_config.transforms.yaml_viewer.overrides_error",
                    error=overlay_err,
                )
            else:
                ovr_str = translate("ui.game_config.transforms.yaml_viewer.overrides_empty")
            return eff_str, ovr_str

        def _done(result: tuple[str, str]) -> None:
            if self._disposed:
                return
            self._effective_yaml, self._override_yaml = result
            self.effective_buffer.set_text(self._effective_yaml)
            self.override_buffer.set_text(self._override_yaml)

        run_in_background(
            _task,
            _done,
            lambda err: logger.warning("Failed loading YAML preview for %s: %s", domain, err),
        )

    def _copy_active_yaml(self) -> None:
        active = self.view_stack.get_visible_child_name()
        content = self._override_yaml if active == "overrides" else self._effective_yaml
        display = Gdk.Display.get_default()
        if display is not None:
            display.get_clipboard().set(content)
            self.toast_overlay.add_toast(
                make_plain_toast(translate("ui.game_config.transforms.yaml_viewer.copied_toast"))
            )
