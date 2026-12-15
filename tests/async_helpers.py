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


def wait_until(predicate: Callable[[], bool], *, timeout: float = 5.0) -> None:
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

    source = GLib.timeout_add(5, check)
    try:
        loop.run()
    finally:
        if GLib.MainContext.default().find_source_by_id(source) is not None:
            GLib.source_remove(source)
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
