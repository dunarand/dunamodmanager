"""Deterministic dispatch and bounded polling for asynchronous tests."""

import gc
import time
import weakref
from collections.abc import Callable
from typing import Any

from gi.repository import GLib


def reclaim_weakrefs(*refs: weakref.ReferenceType[Any]) -> None:
    """Collect the minimum GC generations needed for target weakrefs to clear."""
    if not refs or all(ref() is None for ref in refs):
        return
    for generation in (0, 1, 2):
        gc.collect(generation)
        if all(ref() is None for ref in refs):
            return


def run_in_background_sync(
    task: Callable[..., Any],
    on_success: Callable[[Any], None] | None = None,
    on_error: Callable[[Exception], None] | None = None,
    *args: Any,
    heavy: bool = False,
    **kwargs: Any,
) -> None:
    """Run a task and deliver its result or error inline."""
    try:
        result = task(*args, **kwargs)
    except Exception as error:
        if on_error is None:
            raise
        on_error(error)
    else:
        if on_success is not None:
            on_success(result)


def wait_until(predicate: Callable[[], bool], *, timeout: float = 10.0) -> None:
    if predicate():
        return
    loop = GLib.MainLoop()
    deadline = time.monotonic() + timeout
    expired = False

    def check() -> bool:
        nonlocal expired
        if predicate():
            loop.quit()
            return GLib.SOURCE_REMOVE
        if time.monotonic() >= deadline:
            expired = True
            loop.quit()
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    def idle_check() -> bool:
        check()
        return GLib.SOURCE_REMOVE

    idle_source = GLib.idle_add(idle_check)
    timeout_source = GLib.timeout_add(5, check)
    try:
        loop.run()
    finally:
        ctx = GLib.MainContext.default()
        for source_id in (idle_source, timeout_source):
            if ctx.find_source_by_id(source_id) is not None:
                GLib.source_remove(source_id)
    assert not expired and predicate(), "Asynchronous outcome did not arrive before the deadline"


def find_widgets(widget, widget_type):
    """Find rendered controls without assuming their toolkit wrapper hierarchy."""
    found = []
    if isinstance(widget, widget_type):
        found.append(widget)
    child = widget.get_first_child()
    while child is not None:
        found.extend(find_widgets(child, widget_type))
        child = child.get_next_sibling()
    return found


def widget_markup_label(widget: Any, role: str) -> str:
    """Return the raw Pango markup string stored on an Adw widget's title/subtitle/description.

    Libadwaita 1.5 returns decoded plain text from PreferencesGroup/ActionRow getters,
    whereas newer Libadwaita returns the assigned markup string. Inspecting the underlying
    Gtk.Label's `get_label()` returns the assigned markup consistently across versions.
    """
    from gi.repository import Adw, Gtk

    from dunamodmanager.gui.components.adaptive_row import AdaptiveActionRow

    if isinstance(widget, (Adw.ActionRow, AdaptiveActionRow)):
        for label in find_widgets(widget, Gtk.Label):
            if label.has_css_class(role):
                return label.get_label() or ""
        return (widget.get_title() if role == "title" else widget.get_subtitle()) or ""
    if isinstance(widget, Adw.PreferencesGroup):
        header_labels: list[Gtk.Label] = []

        def _collect_header(node: Any) -> None:
            if isinstance(node, Gtk.ListBox):
                return
            if isinstance(node, Gtk.Label):
                header_labels.append(node)
                return
            child = node.get_first_child()
            while child is not None:
                _collect_header(child)
                child = child.get_next_sibling()

        _collect_header(widget)
        if role == "title":
            for label in header_labels:
                if label.has_css_class("heading"):
                    return label.get_label() or ""
        elif role == "description":
            for label in header_labels:
                if not label.has_css_class("heading") and (
                    label.has_css_class("description")
                    or label.has_css_class("dim-label")
                    or label.has_css_class("dimmed")
                    or label.has_css_class("body")
                ):
                    return label.get_label() or ""
        return (widget.get_title() if role == "title" else widget.get_description()) or ""
    raise TypeError(f"Unsupported widget type for markup inspection: {type(widget).__name__}")
