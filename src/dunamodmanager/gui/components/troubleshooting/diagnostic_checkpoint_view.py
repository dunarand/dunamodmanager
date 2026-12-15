"""Diagnostic checkpoint view displaying completed findings with confirmation."""

from __future__ import annotations

import logging
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk, Pango

from dunamodmanager.core.i18n import translate
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.utils.markup import safe_markup, safe_markup_escape

logger = logging.getLogger(__name__)


class DiagnosticCheckpointView(Gtk.Box):
    """
    Checkpoint card summarizing automated diagnostic findings.
    Prevents silent, unexpected jumps to deeper workflows like bisection.
    """

    def __init__(
        self,
        title: str,
        message: str,
        findings: list[str] | None = None,
        severity: str = "info",
        next_step_label: str | None = None,
        on_proceed: Callable[[], None] | None = None,
        on_back: Callable[[], None] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=20, **kwargs)
        self.on_proceed = on_proceed
        self.on_back = on_back

        self.set_halign(Gtk.Align.CENTER)
        self.set_valign(Gtk.Align.START)
        self.set_margin_top(24)
        self.set_margin_bottom(32)
        self.set_margin_start(24)
        self.set_margin_end(24)
        self.set_size_request(600, -1)

        header_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        header_box.set_halign(Gtk.Align.CENTER)

        icon_name = icons.INFORMATION
        color_class = "accent"
        sev_lower = severity.lower()
        if "error" in sev_lower or "critical" in sev_lower:
            icon_name = icons.ERROR
            color_class = "error"
        elif "warn" in sev_lower:
            icon_name = icons.WARNING
            color_class = "warning"
        elif "success" in sev_lower or "ok" in sev_lower:
            icon_name = icons.PASSED
            color_class = "success"

        emblem = icons.create_symbolic_icon(icon_name, css_classes=[color_class])
        emblem.set_pixel_size(32)
        emblem.set_halign(Gtk.Align.CENTER)
        header_box.append(emblem)

        title_lbl = Gtk.Label()
        title_lbl.set_markup(
            safe_markup("<span size='x-large' weight='bold'>{title}</span>", title=title)
        )
        title_lbl.set_halign(Gtk.Align.CENTER)
        title_lbl.set_justify(Gtk.Justification.CENTER)
        title_lbl.set_wrap(True)
        title_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        header_box.append(title_lbl)

        self.append(header_box)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(600)

        content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)

        msg_label = Gtk.Label()
        msg_label.set_text(message)
        msg_label.set_wrap(True)
        msg_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        msg_label.set_halign(Gtk.Align.START)
        msg_label.set_xalign(0.0)
        content_box.append(msg_label)

        if findings:
            findings_group = Adw.PreferencesGroup()
            findings_group.set_title(
                safe_markup_escape(translate("ui.troubleshooting.diagnostics.findings_title"))
            )
            for finding in findings:
                row = Adw.ActionRow()
                row.set_title(safe_markup_escape(finding))
                row.add_prefix(icons.create_symbolic_icon(icons.PASSED))
                findings_group.add(row)
            content_box.append(findings_group)

        clamp.set_child(content_box)
        self.append(clamp)

        actions_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        actions_box.set_halign(Gtk.Align.CENTER)
        actions_box.set_margin_top(12)

        if on_back:
            self.btn_back = Gtk.Button(label=translate("ui.common.back"))
            self.btn_back.connect("clicked", lambda *_: on_back())
            actions_box.append(self.btn_back)

        if on_proceed:
            proceed_label = next_step_label or translate(
                "ui.troubleshooting.diagnostics.proceed_button"
            )
            self.btn_proceed = Gtk.Button(
                child=icons.create_symbolic_button_content(icons.CONTINUE, proceed_label)
            )
            self.btn_proceed.add_css_class("suggested-action")
            self.btn_proceed.connect("clicked", lambda *_: on_proceed())
            actions_box.append(self.btn_proceed)

        self.append(actions_box)
