"""Resolution step view rendering diagnosis results and actionable remediation cards."""

from __future__ import annotations

import logging
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk, Pango

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.troubleshooting.models import (
    ResolutionAction,
    ResolutionActionType,
    TroubleshootSeverity,
)
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.utils.markup import safe_markup, safe_markup_escape

logger = logging.getLogger(__name__)


class ResolutionStepView(Gtk.Box):
    """View rendering the final diagnosis and suggested resolution actions."""

    def __init__(
        self,
        title: str,
        severity: TroubleshootSeverity,
        description: str,
        actions: list[ResolutionAction],
        on_action_execute: Callable[[ResolutionAction], None],
        *,
        on_continue: Callable[[], None] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=16, **kwargs)
        self.actions = actions
        self.on_action_execute = on_action_execute

        self.set_halign(Gtk.Align.FILL)
        self.set_valign(Gtk.Align.START)
        self.set_margin_top(8)
        self.set_margin_bottom(16)

        # Header Box with Severity Icon
        header_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        header_box.set_halign(Gtk.Align.START)

        # Icon based on severity
        if severity in (TroubleshootSeverity.CRITICAL, TroubleshootSeverity.ERROR):
            icon_name = icons.ERROR
            css_class = "error"
        elif severity == TroubleshootSeverity.WARNING:
            icon_name = icons.WARNING
            css_class = "warning"
        else:
            icon_name = icons.INFORMATION
            css_class = "dim-label"

        icon = icons.create_symbolic_icon(icon_name, css_classes=[css_class])
        icon.set_pixel_size(24)
        header_box.append(icon)

        text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        title_label = Gtk.Label()
        title_label.set_markup(
            safe_markup(
                "<span size='x-large' weight='bold'>{title}</span>",
                title=title or translate("ui.troubleshooting.resolution.diagnosis_complete"),
            )
        )
        title_label.set_halign(Gtk.Align.START)
        title_label.set_wrap(True)
        title_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        text_box.append(title_label)
        self.title_label = title_label

        self.desc_label: Gtk.Label | None = None
        if description:
            desc_label = Gtk.Label(label=description)
            desc_label.add_css_class("dim-label")
            desc_label.set_halign(Gtk.Align.START)
            desc_label.set_wrap(True)
            desc_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            text_box.append(desc_label)
            self.desc_label = desc_label

        header_box.append(text_box)
        self.append(header_box)

        # Remediation Actions Group
        self.action_rows: list[Adw.ActionRow] = []
        if actions:
            group = Adw.PreferencesGroup()
            group.set_title(translate("ui.troubleshooting.resolution.suggested_actions"))

            for action in actions:
                row = self._create_action_row(action)
                self.action_rows.append(row)
                group.add(row)

            self.append(group)

        if on_continue is not None:
            button = Gtk.Button(label=translate("ui.troubleshooting.diagnostics.proceed_button"))
            button.add_css_class("suggested-action")
            button.set_halign(Gtk.Align.END)
            button.connect("clicked", lambda *_: on_continue())
            self.append(button)

    def _create_action_row(self, action: ResolutionAction) -> Adw.ActionRow:
        """Create an executable row for a resolution action."""
        row = Adw.ActionRow()
        label = action.label or translate("ui.troubleshooting.resolution.default_action")
        if (
            not action.label
            and action.action_type == ResolutionActionType.DISABLE_MOD
            and action.target
        ):
            label = translate(
                "ui.troubleshooting.resolution.disable_culprit_mod",
                target=action.target,
            )
        elif (
            not action.label
            and action.action_type == ResolutionActionType.REINSTALL_MOD
            and action.target
        ):
            label = translate(
                "ui.troubleshooting.resolution.reinstall_mod",
                target=action.target,
            )
        row.set_title(safe_markup_escape(label))

        desc = action.description
        if (
            not desc
            and action.target
            and action.action_type
            in (
                ResolutionActionType.DISABLE_MOD,
                ResolutionActionType.REINSTALL_MOD,
            )
        ):
            desc = translate(
                "ui.troubleshooting.resolution.target_mod_id",
                target=action.target,
            )
        if desc:
            row.set_subtitle(safe_markup_escape(desc))

        act_type = action.action_type
        btn_label = translate("ui.troubleshooting.resolution.apply_fix")
        if act_type == ResolutionActionType.DISABLE_MOD:
            icon = icons.create_symbolic_icon(icons.DISABLE)
            btn_style = "destructive-action"
        elif act_type == ResolutionActionType.REINSTALL_MOD:
            icon = icons.create_symbolic_icon(icons.MOD_PLACEHOLDER)
            btn_style = "suggested-action"
        elif act_type == ResolutionActionType.RESTORE_SNAPSHOT:
            icon = icons.create_symbolic_icon(icons.RESTORE_SNAPSHOT)
            btn_style = "flat"
        elif act_type == ResolutionActionType.OPEN_URL:
            icon = icons.create_symbolic_icon(icons.OPEN_IN_BROWSER)
            btn_style = "flat"
            btn_label = translate("ui.troubleshooting.resolution.open")
        elif act_type == ResolutionActionType.NAVIGATE_VIEW:
            icon = icons.create_symbolic_icon(icons.INFORMATION)
            btn_style = "flat"
            btn_label = translate("ui.troubleshooting.resolution.open")
        elif act_type == ResolutionActionType.PARSE_LOGS:
            icon = icons.create_symbolic_icon(icons.OPEN_LOGS)
            btn_style = "suggested-action"
            btn_label = translate("ui.troubleshooting.resolution.open_logs")
        elif act_type == ResolutionActionType.LAUNCH_TOOL:
            icon = icons.create_symbolic_icon(icons.LAUNCH)
            btn_style = "suggested-action"
            btn_label = translate("ui.troubleshooting.resolution.launch_tool")
        else:
            icon = icons.create_symbolic_icon(icons.INFORMATION)
            btn_style = "flat"

        row.add_prefix(icon)

        is_disabled = (not action.enabled) or bool(action.payload.get("disabled", False))
        if is_disabled:
            btn = Gtk.Button(label=translate("ui.troubleshooting.resolution.coming_soon"))
            btn.add_css_class("flat")
            btn.set_sensitive(False)
            pkg = action.payload.get("conflict_package")
            if pkg and isinstance(pkg, dict):
                count = pkg.get("narrowed_candidate_count", len(pkg.get("mod_uids", [])))
                btn.set_tooltip_text(
                    translate(
                        "ui.troubleshooting.resolution.conflict_tool_tooltip",
                        count=count,
                    )
                )
            else:
                btn.set_tooltip_text(
                    translate("ui.troubleshooting.resolution.conflict_tool_coming_soon")
                )
        else:
            btn = Gtk.Button(label=btn_label)
            btn.add_css_class(btn_style)
            btn.connect("clicked", lambda *_: self._handle_execute(action))
        btn.set_valign(Gtk.Align.CENTER)
        row.add_suffix(btn)

        return row

    def _handle_execute(self, action: ResolutionAction) -> None:
        """Execute resolution action callback."""
        try:
            self.on_action_execute(action)
        except Exception as e:
            logger.error("Error executing resolution action: %s", e)
