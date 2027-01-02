"""Deterministic dispatch and bounded polling for asynchronous tests."""

import gc
import time
import weakref
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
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
    cover: bool = False,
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


@dataclass
class QueuedBackgroundJob:
    """Captured run_in_background submission that can be executed deterministically."""

    task: Callable[..., Any]
    on_success: Callable[[Any], None] | None = None
    on_error: Callable[[Exception], None] | None = None
    args: tuple[Any, ...] = ()
    kwargs: dict[str, Any] = field(default_factory=dict)
    heavy: bool = False

    def run(self) -> Any:
        try:
            result = self.task(*self.args, **self.kwargs)
        except Exception as error:
            if self.on_error is None:
                raise
            self.on_error(error)
            return None
        if self.on_success is not None:
            self.on_success(result)
        return result


class BackgroundTaskQueue:
    """Deterministic FIFO queue capturing run_in_background submissions."""

    def __init__(self, *, predicate: Callable[[Callable[..., Any]], bool] | None = None) -> None:
        self.jobs: list[QueuedBackgroundJob] = []
        self._predicate = predicate

    def __call__(
        self,
        task: Callable[..., Any],
        on_success: Callable[[Any], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
        *args: Any,
        heavy: bool = False,
        cover: bool = False,
        **kwargs: Any,
    ) -> None:
        if self._predicate is not None and not self._predicate(task):
            run_in_background_sync(
                task, on_success, on_error, *args, heavy=heavy, cover=cover, **kwargs
            )
            return
        self.jobs.append(QueuedBackgroundJob(task, on_success, on_error, args, kwargs, heavy))

    def run_next(self, index: int = 0) -> Any:
        return self.jobs.pop(index).run()

    def drain(self) -> None:
        while self.jobs:
            self.run_next(0)

    def __len__(self) -> int:
        return len(self.jobs)


def iter_widgets(
    widget: Any,
    *,
    include_root: bool = True,
    include_expander_parts: bool = False,
    include_popover_child: bool = False,
    prune: Callable[[Any], bool] | None = None,
) -> Iterator[Any]:
    """Depth-first walk of a GTK widget subtree with GObject-safe deduplication."""
    seen: set[Any] = set()

    def _walk(node: Any, is_root: bool) -> Iterator[Any]:
        if node is None:
            return
        try:
            if node in seen:
                return
            seen.add(node)
        except TypeError:
            pass
        if include_root or not is_root:
            yield node
        if not is_root and prune is not None and prune(node):
            return
        if include_expander_parts:
            for getter_name in ("get_label_widget", "get_child"):
                getter = getattr(node, getter_name, None)
                if callable(getter):
                    part = getter()
                    if part is not None:
                        yield from _walk(part, False)
        if include_popover_child:
            get_popover = getattr(node, "get_popover", None)
            if callable(get_popover):
                popover = get_popover()
                if popover is not None:
                    yield from _walk(popover, False)
            if hasattr(node, "get_child") and type(node).__name__ == "Popover":
                yield from _walk(node.get_child(), False)
        child = node.get_first_child() if hasattr(node, "get_first_child") else None
        while child is not None:
            yield from _walk(child, False)
            child = child.get_next_sibling()

    yield from _walk(widget, True)


def find_widgets(
    widget: Any,
    widget_type: type | tuple[type, ...] = object,
    *,
    predicate: Callable[[Any], bool] | None = None,
    include_root: bool = True,
    include_expander_parts: bool = False,
    include_popover_child: bool = False,
    prune: Callable[[Any], bool] | None = None,
) -> list[Any]:
    """Find rendered controls without assuming their toolkit wrapper hierarchy."""
    return [
        node
        for node in iter_widgets(
            widget,
            include_root=include_root,
            include_expander_parts=include_expander_parts,
            include_popover_child=include_popover_child,
            prune=prune,
        )
        if isinstance(node, widget_type) and (predicate is None or predicate(node))
    ]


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
    if isinstance(widget, Adw.StatusPage):
        labels = find_widgets(widget, Gtk.Label)
        if role == "title":
            for label in labels:
                if label.has_css_class("title-1") or label.has_css_class("title"):
                    return label.get_label() or ""
            return widget.get_title() or ""
        if role == "description":
            for label in labels:
                if label.has_css_class("description") or label.has_css_class("body"):
                    return label.get_label() or ""
            return widget.get_description() or ""
        return (widget.get_title() if role == "title" else widget.get_description()) or ""
    raise TypeError(f"Unsupported widget type for markup inspection: {type(widget).__name__}")
