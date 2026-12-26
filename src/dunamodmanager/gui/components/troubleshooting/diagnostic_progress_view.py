"""Diagnostic progress view displaying animated status and collapsible activity logs."""

from __future__ import annotations

import logging
import threading
import weakref
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk, Pango

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.troubleshooting.reporter import (
    DiagnosticLogEvent,
    DiagnosticReporter,
    DiagnosticStageEvent,
)
from dunamodmanager.gui.utils.markup import safe_markup
from dunamodmanager.gui.utils.scroll_touch import configure_touch_friendly_nested_scroller

logger = logging.getLogger(__name__)


class DiagnosticProgressView(Gtk.Box):
    """
    Intermediate view displaying a spinner, task description, and live activity expander.
    Adheres strictly to GNOME HIG and safe Pango markup escaping.
    """

    def __init__(
        self,
        title: str,
        description: str = "",
        reporter: DiagnosticReporter | None = None,
        on_cancel: Callable[[], None] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=20, **kwargs)
        self.reporter = reporter
        self.on_cancel = on_cancel
        self._unsub_callbacks: list[Callable[[], None]] = []
        self._idle_lock = threading.Lock()
        self._pending_idle_ids: set[int] = set()
        self._closed = False
        self._reported_status = False

        self.set_halign(Gtk.Align.CENTER)
        self.set_valign(Gtk.Align.CENTER)
        self.set_margin_top(40)
        self.set_margin_bottom(40)
        self.set_margin_start(24)
        self.set_margin_end(24)

        status_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        status_box.set_halign(Gtk.Align.CENTER)

        self.spinner = Gtk.Spinner(spinning=True)
        self.spinner.set_size_request(48, 48)
        self.spinner.set_halign(Gtk.Align.CENTER)
        status_box.append(self.spinner)

        self.title_label = Gtk.Label()
        self.title_label.set_markup(
            safe_markup("<span size='x-large' weight='bold'>{title}</span>", title=title)
        )
        self.title_label.set_halign(Gtk.Align.CENTER)
        self.title_label.set_justify(Gtk.Justification.CENTER)
        self.title_label.set_wrap(True)
        self.title_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        status_box.append(self.title_label)

        self.desc_label = Gtk.Label(label=description)
        self.desc_label.add_css_class("dim-label")
        self.desc_label.set_halign(Gtk.Align.CENTER)
        self.desc_label.set_justify(Gtk.Justification.CENTER)
        self.desc_label.set_wrap(True)
        self.desc_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        if not description:
            self.desc_label.set_visible(False)
        status_box.append(self.desc_label)

        self.append(status_box)

        expander_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        expander_box.set_size_request(520, -1)
        expander_box.set_halign(Gtk.Align.CENTER)

        group = Adw.PreferencesGroup()
        self.expander_row = Adw.ExpanderRow()
        self.expander_row.set_title(translate("ui.troubleshooting.diagnostics.activity_details"))
        self.expander_row.set_subtitle(
            translate("ui.troubleshooting.diagnostics.activity_subtitle")
        )
        self.expander_row.set_expanded(False)

        log_scroller = Gtk.ScrolledWindow()
        log_scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        log_scroller.set_min_content_height(140)
        log_scroller.set_max_content_height(220)
        configure_touch_friendly_nested_scroller(log_scroller)

        self.log_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.log_box.set_margin_top(8)
        self.log_box.set_margin_bottom(8)
        self.log_box.set_margin_start(12)
        self.log_box.set_margin_end(12)
        log_scroller.set_child(self.log_box)

        action_row = Adw.ActionRow()
        action_row.set_child(log_scroller)
        self.expander_row.add_row(action_row)
        group.add(self.expander_row)
        expander_box.append(group)

        self.append(expander_box)

        self._cancel_handler_id: int = 0
        if on_cancel:
            btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
            btn_box.set_halign(Gtk.Align.CENTER)
            self.btn_cancel = Gtk.Button(label=translate("ui.common.cancel"))
            self._cancel_handler_id = self.btn_cancel.connect("clicked", lambda *_: on_cancel())
            btn_box.append(self.btn_cancel)
            self.append(btn_box)

        if self.reporter:
            for log_ev in self.reporter.logs:
                self._append_log_line(log_ev.line)

            view_ref = weakref.ref(self)

            def _handle_status_cb(ev: DiagnosticStageEvent) -> None:
                view = view_ref()
                if view is not None:
                    view._dispatch_ui(view._on_status_event, ev)

            def _handle_log_cb(ev: DiagnosticLogEvent) -> None:
                view = view_ref()
                if view is not None:
                    view._dispatch_ui(view._on_log_event, ev)

            self._unsub_callbacks.append(self.reporter.add_status_listener(_handle_status_cb))
            self._unsub_callbacks.append(self.reporter.add_log_listener(_handle_log_cb))

        self.connect("destroy", DiagnosticProgressView._on_destroy)

    def refresh_language(self, title: str, description: str) -> None:
        if not self._reported_status:
            self.update_status(title, description)
        self.expander_row.set_title(translate("ui.troubleshooting.diagnostics.activity_details"))
        self.expander_row.set_subtitle(
            translate("ui.troubleshooting.diagnostics.activity_subtitle")
        )
        if self.on_cancel:
            self.btn_cancel.set_label(translate("ui.common.cancel"))

    def update_status(self, title: str, description: str = "") -> None:
        """Update displayed title and description."""
        if self._closed:
            return
        self.title_label.set_markup(
            safe_markup("<span size='x-large' weight='bold'>{title}</span>", title=title)
        )
        if description:
            self.desc_label.set_text(description)
            self.desc_label.set_visible(True)
        else:
            self.desc_label.set_visible(False)

    def _dispatch_ui(self, callback: Callable[[Any], bool], event: Any) -> None:
        """Marshal reporter callbacks to the GTK main loop while guarding teardown."""
        with self._idle_lock:
            if self._closed:
                return
            state = {"id": 0, "done": False}

            def _run() -> bool:
                with self._idle_lock:
                    state["done"] = True
                    sid = state["id"]
                    if sid:
                        self._pending_idle_ids.discard(sid)
                    if self._closed:
                        return GLib.SOURCE_REMOVE
                return callback(event)

            sid = GLib.idle_add(_run)
            state["id"] = sid
            if sid and not state["done"]:
                self._pending_idle_ids.add(sid)

    def _append_log_line(self, line: str) -> None:
        label = Gtk.Label()
        label.set_markup(safe_markup("<tt>{line}</tt>", line=line))
        label.set_halign(Gtk.Align.START)
        label.set_wrap(True)
        label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.log_box.append(label)

    def _on_status_event(self, event: DiagnosticStageEvent) -> bool:
        if self._closed:
            return GLib.SOURCE_REMOVE
        self._reported_status = True
        self.update_status(event.title, event.description)
        return GLib.SOURCE_REMOVE

    def _on_log_event(self, event: DiagnosticLogEvent) -> bool:
        if self._closed:
            return GLib.SOURCE_REMOVE
        self._append_log_line(event.line)
        return GLib.SOURCE_REMOVE

    def _on_destroy(self) -> None:
        self.cleanup()

    def cleanup(self) -> None:
        """Unsubscribe from reporter events and cancel queued main-loop callbacks."""
        with self._idle_lock:
            self._closed = True
            pending_ids = list(self._pending_idle_ids)
            self._pending_idle_ids.clear()
        for sid in pending_ids:
            GLib.source_remove(sid)
        for unsub in self._unsub_callbacks:
            try:
                unsub()
            except Exception as e:
                logger.debug("Error unsubscribing reporter: %s", e)
        self._unsub_callbacks.clear()
        btn_cancel = getattr(self, "btn_cancel", None)
        if (
            btn_cancel is not None
            and self._cancel_handler_id
            and btn_cancel.handler_is_connected(self._cancel_handler_id)
        ):
            btn_cancel.disconnect(self._cancel_handler_id)
        self._cancel_handler_id = 0
        self.on_cancel = None
        self.reporter = None
