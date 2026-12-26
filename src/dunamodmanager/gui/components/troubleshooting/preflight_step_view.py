"""Preflight diagnostic checks view displaying results of automated baseline checks."""

from __future__ import annotations

import logging
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

from dunamodmanager.core.i18n import (
    translate,
    translate_markup,
    translate_plural,
)
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.utils.markup import safe_markup_escape

logger = logging.getLogger(__name__)


def _get_check_icon(check_id: str, label: str = "") -> str:
    """Choose an icon for the check's subject."""
    combined = f"{check_id} {label}".lower()
    if any(k in combined for k in ("deploy", "staging", "link", "symlink")):
        return icons.DEPLOYMENT_HEALTH
    if any(k in combined for k in ("depend", "prereq", "require")):
        return icons.DEPENDENCIES
    if any(k in combined for k in ("log", "crash", "parser")):
        return icons.PARSE_GAME_LOGS
    if any(k in combined for k in ("file", "mod", "asset", "conflict")):
        return icons.PACKAGE_SEARCH
    return icons.SEARCH


class PreflightStepView(Gtk.Box):
    """View rendering preflight check executions and results."""

    def __init__(
        self,
        checks_results: list[dict[str, Any]],
        on_continue: Callable[[], None],
        on_open_log_parser: Callable[[], None] | None = None,
        on_run_preflights: Callable[[], None] | None = None,
        on_run_single_check: Callable[[str], None] | None = None,
        has_run: bool = True,
        **kwargs: Any,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=16, **kwargs)
        self.checks_results = [dict(item) for item in checks_results]
        self.on_continue = on_continue
        self.on_open_log_parser = on_open_log_parser
        self.on_run_preflights = on_run_preflights
        self.on_run_single_check = on_run_single_check
        self.has_run = has_run
        self._rows: dict[str, Adw.ActionRow] = {}
        self._row_labels: dict[str, str] = {}
        self._row_icons: dict[str, Gtk.Image] = {}
        self._row_status_icons: dict[str, Gtk.Image] = {}
        self._row_buttons: dict[str, Gtk.Button] = {}
        self._row_badges: dict[str, Gtk.Label] = {}
        self._check_statuses: dict[str, str] = {}
        self._check_tools: dict[str, str] = {}

        self._status_size_group = Gtk.SizeGroup.new(Gtk.SizeGroupMode.HORIZONTAL)
        self._button_size_group = Gtk.SizeGroup.new(Gtk.SizeGroupMode.HORIZONTAL)
        self._badge_size_group = Gtk.SizeGroup.new(Gtk.SizeGroupMode.HORIZONTAL)

        for item in checks_results:
            cid = str(item.get("id", ""))
            self._check_statuses[cid] = str(
                item.get("status", "pending" if not self.has_run else "pass")
            ).lower()
            self._check_tools[cid] = str(item.get("tool", cid))

        self.set_halign(Gtk.Align.FILL)
        self.set_valign(Gtk.Align.START)
        self.set_margin_top(8)
        self.set_margin_bottom(16)

        # Header Box
        header_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        title_label = Gtk.Label()
        title_label.set_markup(translate_markup("ui.troubleshooting.preflight.title_markup"))
        title_label.set_halign(Gtk.Align.START)
        header_box.append(title_label)

        desc_text = translate("ui.troubleshooting.preflight.description")
        desc_label = Gtk.Label(label=desc_text)
        desc_label.add_css_class("dim-label")
        desc_label.set_halign(Gtk.Align.START)
        header_box.append(desc_label)
        self.append(header_box)

        # Methodology Help Card (always available)
        help_group = Adw.PreferencesGroup()
        help_group.set_title(translate("ui.troubleshooting.preflight.methodology_title"))
        expander = Adw.ExpanderRow()
        expander.set_title(
            safe_markup_escape(translate("ui.troubleshooting.preflight.how_it_works"))
        )
        expander.set_subtitle(
            safe_markup_escape(translate("ui.troubleshooting.preflight.how_it_works_sub"))
        )
        expander.add_prefix(icons.create_symbolic_icon(icons.HELP))

        step1 = Adw.ActionRow()
        step1.set_title(safe_markup_escape(translate("ui.troubleshooting.preflight.step1_title")))
        step1.set_subtitle(safe_markup_escape(translate("ui.troubleshooting.preflight.step1_sub")))
        step1.add_prefix(icons.create_symbolic_icon(icons.SCAN))
        expander.add_row(step1)

        step2 = Adw.ActionRow()
        step2.set_title(safe_markup_escape(translate("ui.troubleshooting.preflight.step2_title")))
        step2.set_subtitle(safe_markup_escape(translate("ui.troubleshooting.preflight.step2_sub")))
        step2.add_prefix(icons.create_symbolic_icon(icons.SEARCH))
        expander.add_row(step2)

        step3 = Adw.ActionRow()
        step3.set_title(safe_markup_escape(translate("ui.troubleshooting.preflight.step3_title")))
        step3.set_subtitle(safe_markup_escape(translate("ui.troubleshooting.preflight.step3_sub")))
        step3.add_prefix(icons.create_symbolic_icon(icons.PACKAGE_SEARCH))
        expander.add_row(step3)

        step4 = Adw.ActionRow()
        step4.set_title(safe_markup_escape(translate("ui.troubleshooting.preflight.step4_title")))
        step4.set_subtitle(safe_markup_escape(translate("ui.troubleshooting.preflight.step4_sub")))
        step4.add_prefix(icons.create_symbolic_icon(icons.HEALTHY))
        expander.add_row(step4)

        help_group.add(expander)
        self.append(help_group)

        # Results Group
        group = Adw.PreferencesGroup()
        group.set_title(translate("ui.troubleshooting.preflight.checks_group_title"))

        for item in checks_results:
            row = self._create_result_row(item)
            group.add(row)

        self.append(group)

        # Bottom Actions Bar
        actions_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        actions_box.set_margin_top(12)
        actions_box.set_halign(Gtk.Align.END)

        self.btn_run_all = Gtk.Button(label=translate("ui.troubleshooting.preflight.run_all"))
        self.btn_run_all.connect("clicked", lambda *_: self._handle_run())
        actions_box.append(self.btn_run_all)

        self.btn_continue = Gtk.Button(label=translate("ui.troubleshooting.preflight.skip_symptom"))
        self.btn_continue.connect("clicked", lambda *_: self._handle_continue())
        actions_box.append(self.btn_continue)

        self.append(actions_box)
        self._update_action_buttons()

    def _update_status_icon(self, icon: Gtk.Image, status: str) -> None:
        """Update a status icon widget according to check status."""
        icon.remove_css_class("success")
        icon.remove_css_class("warning")
        icon.remove_css_class("error")
        icon.remove_css_class("dim-label")
        if status == "pass":
            icon.set_from_icon_name(icons.PASSED)
            icon.add_css_class("success")
            label = translate("ui.troubleshooting.preflight.check_passed")
        elif status == "warning":
            icon.set_from_icon_name(icons.WARNING)
            icon.add_css_class("warning")
            label = translate("ui.troubleshooting.preflight.check_warning")
        elif status == "pending":
            icon.set_from_icon_name(icons.PENDING)
            icon.add_css_class("dim-label")
            label = translate("ui.troubleshooting.preflight.check_pending")
        else:
            icon.set_from_icon_name(icons.ERROR)
            icon.add_css_class("error")
            label = translate("ui.troubleshooting.preflight.check_failed")
        icon.set_tooltip_text(label)
        icon.update_property([Gtk.AccessibleProperty.LABEL], [label])

    def _all_checks_completed(self) -> bool:
        """Check if all preflight checks have run (none pending)."""
        return len(self._check_statuses) > 0 and all(
            st != "pending" for st in self._check_statuses.values()
        )

    def _update_action_buttons(self) -> None:
        """Update bottom action buttons dynamically based on check completion state."""
        if not hasattr(self, "btn_run_all") or not hasattr(self, "btn_continue"):
            return
        all_done = self._all_checks_completed()
        if all_done:
            self.btn_run_all.set_label(translate("ui.troubleshooting.preflight.rerun_all"))
            self.btn_run_all.remove_css_class("suggested-action")
            self.btn_run_all.add_css_class("flat")

            self.btn_continue.set_label(
                translate("ui.troubleshooting.preflight.continue_diagnosis")
            )
            self.btn_continue.remove_css_class("flat")
            self.btn_continue.add_css_class("suggested-action")
        else:
            self.btn_run_all.set_label(translate("ui.troubleshooting.preflight.run_all"))
            self.btn_run_all.remove_css_class("flat")
            self.btn_run_all.add_css_class("suggested-action")

            self.btn_continue.set_label(translate("ui.troubleshooting.preflight.skip_symptom"))
            self.btn_continue.remove_css_class("suggested-action")
            self.btn_continue.add_css_class("flat")

    def _handle_button_action(self, check_id: str) -> None:
        """Handle button activation: run check or open log parser if complete."""
        is_gamelogs = (
            check_id == "gamelogs_parser" or self._check_tools.get(check_id) == "gamelogs_parser"
        )
        status = self._check_statuses.get(check_id, "pending")
        if is_gamelogs and status != "pending":
            if self.on_open_log_parser:
                self.on_open_log_parser()
        else:
            self._handle_run_single(check_id)

    def _update_check_button(self, btn: Gtk.Button, check_id: str, status: str) -> None:
        """Keep the icon and accessible name aligned with the check action."""
        check_label = self._row_labels.get(check_id, check_id)
        if status == "pending":
            icon_name = icons.TROUBLESHOOTER
            label = translate("ui.troubleshooting.preflight.run_check_tooltip", check=check_label)
        elif check_id == "gamelogs_parser" or self._check_tools.get(check_id) == "gamelogs_parser":
            icon_name = icons.OPEN_LOGS
            label = translate("ui.troubleshooting.preflight.open_game_logs")
        else:
            icon_name = icons.RERUN
            label = translate("ui.troubleshooting.preflight.rerun_check_tooltip", check=check_label)

        child = btn.get_child()
        if isinstance(child, Gtk.Image):
            child.set_from_icon_name(icon_name)
        else:
            btn.set_child(icons.create_symbolic_icon(icon_name))
        btn.set_tooltip_text(label)
        btn.update_property([Gtk.AccessibleProperty.LABEL], [label])

    def _create_result_row(self, item: dict[str, Any]) -> Adw.ActionRow:
        """Create a summary row for a preflight check."""
        row = Adw.ActionRow()
        check_id = str(item.get("id", ""))
        raw_label = str(
            item.get("label") or check_id or translate("ui.troubleshooting.messages.check")
        )
        label_text = safe_markup_escape(raw_label)
        msg_text = safe_markup_escape(item.get("message") or "")

        self._row_labels[check_id] = raw_label
        row.set_title(label_text)
        if msg_text:
            row.set_subtitle(msg_text)

        prefix_icon = icons.create_symbolic_icon(
            _get_check_icon(check_id, raw_label), css_classes=["accent"]
        )
        row.add_prefix(prefix_icon)

        # Suffix 1: Issues found badge
        findings = item.get("findings", [])
        badge_text = (
            translate_plural(
                "ui.troubleshooting.preflight.issues_found",
                count=len(findings),
            )
            if findings
            else ""
        )
        badge = Gtk.Label(label=badge_text)
        badge.add_css_class("dim-label")
        badge.add_css_class("caption")
        badge.set_xalign(1.0)
        badge.set_valign(Gtk.Align.CENTER)
        self._badge_size_group.add_widget(badge)
        row.add_suffix(badge)
        self._row_badges[check_id] = badge

        # Suffix 2: Status indicator
        status = self._check_statuses.get(
            check_id, str(item.get("status", "pending" if not self.has_run else "pass")).lower()
        )
        status_icon = Gtk.Image()
        self._update_status_icon(status_icon, status)
        self._status_size_group.add_widget(status_icon)
        row.add_suffix(status_icon)

        self._rows[check_id] = row
        self._row_icons[check_id] = status_icon
        self._row_status_icons[check_id] = status_icon

        # Suffix 3: Single check action button (rightmost)
        if self.on_run_single_check:
            btn_single = Gtk.Button()
            btn_single.add_css_class("flat")
            btn_single.set_valign(Gtk.Align.CENTER)
            self._update_check_button(btn_single, check_id, status)
            btn_single.connect("clicked", lambda *_, cid=check_id: self._handle_button_action(cid))
            self._button_size_group.add_widget(btn_single)
            row.add_suffix(btn_single)
            self._row_buttons[check_id] = btn_single

        return row

    def update_check_result(self, item: dict[str, Any]) -> None:
        """Update an individual check row with fresh execution results."""
        cid = str(item.get("id", ""))
        row = self._rows.get(cid)
        if not row:
            return

        for record in self.checks_results:
            if record.get("id") == cid:
                record.update(item)
                break
        msg_text = safe_markup_escape(item.get("message") or "")
        if msg_text:
            row.set_subtitle(msg_text)

        status = str(item.get("status", "pass")).lower()
        self._check_statuses[cid] = status
        if "tool" in item:
            self._check_tools[cid] = str(item["tool"])

        icon = self._row_status_icons.get(cid) or self._row_icons.get(cid)
        if icon:
            self._update_status_icon(icon, status)

        findings = item.get("findings", [])
        badge = self._row_badges.get(cid)
        badge_text = (
            translate_plural(
                "ui.troubleshooting.preflight.issues_found",
                count=len(findings),
            )
            if findings
            else ""
        )
        if badge:
            badge.set_label(badge_text)

        btn = self._row_buttons.get(cid)
        if btn:
            btn.set_sensitive(True)
            self._update_check_button(btn, cid, status)

        self._update_action_buttons()

    def update_all_results(self, results: list[dict[str, Any]]) -> None:
        """Update all check rows in-place with fresh execution results."""
        self.has_run = True
        for item in results:
            self.update_check_result(item)
        self._update_action_buttons()

    def _handle_run_single(self, check_id: str) -> None:
        """Execute on_run_single_check safely for a specific check ID."""
        btn = self._row_buttons.get(check_id)
        if btn:
            btn.set_sensitive(False)
        if self.on_run_single_check:
            try:
                self.on_run_single_check(check_id)
            except Exception as e:
                logger.error("Error running single preflight check %s: %s", check_id, e)
                if btn:
                    btn.set_sensitive(True)

    def _handle_continue(self) -> None:
        """Execute on_continue safely."""
        try:
            self.on_continue()
        except Exception as e:
            logger.error("Error continuing from preflight view: %s", e)

    def _handle_run(self) -> None:
        """Execute on_run_preflights safely."""
        if self.on_run_preflights:
            try:
                self.on_run_preflights()
            except Exception as e:
                logger.error("Error running preflights: %s", e)
