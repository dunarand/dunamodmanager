"""Unit tests for DiagnosticProgressView and DiagnosticCheckpointView in GTK."""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk  # noqa: E402

from dunamodmanager.core.troubleshooting.reporter import DiagnosticReporter  # noqa: E402
from dunamodmanager.gui.components.troubleshooting.diagnostic_checkpoint_view import (  # noqa: E402
    DiagnosticCheckpointView,
)
from dunamodmanager.gui.components.troubleshooting.diagnostic_progress_view import (  # noqa: E402
    DiagnosticProgressView,
)


def test_diagnostic_progress_view_instantiation():
    """Verify creation and dynamic log updates of DiagnosticProgressView."""
    reporter = DiagnosticReporter()
    view = DiagnosticProgressView(
        title="Checking Engine Logs",
        description="Scanning files...",
        reporter=reporter,
    )

    assert isinstance(view, Gtk.Box)
    assert view.title_label.get_text() == "Checking Engine Logs"

    # Emit logs and verify view updates
    reporter.report_log("Opening config.ini")
    reporter.report_status("Processing", "Examining entries")

    from tests.async_helpers import wait_until

    def log_text():
        return [child.get_text() for child in iter_labels(view.log_box)]

    def iter_labels(box):
        child = box.get_first_child()
        while child is not None:
            yield child
            child = child.get_next_sibling()

    wait_until(lambda: view.title_label.get_text() == "Processing" and bool(log_text()))
    assert view.desc_label.get_text() == "Examining entries"
    assert "Opening config.ini" in log_text()
    assert "dim-label" in view.desc_label.get_css_classes()
    assert "<span" not in view.desc_label.get_label()

    view.cleanup()

    # Late events emitted after cleanup must be ignored without scheduling UI mutations
    scheduled: list[object] = []
    view._dispatch_ui = lambda cb, ev: scheduled.append((cb, ev))  # type: ignore[method-assign]
    reporter.report_log("Late log line")
    reporter.report_status("Late Title", "Late Description")
    assert scheduled == []
    assert view.title_label.get_text() == "Processing"
    assert view.desc_label.get_text() == "Examining entries"
    assert "Late log line" not in log_text()


def test_diagnostic_progress_view_cancels_queued_idle_callbacks_on_destroy() -> None:
    """Verify queued GLib idle callbacks are cancelled and ignored after destroy."""
    from gi.repository import GLib

    reporter = DiagnosticReporter()
    view = DiagnosticProgressView(
        title="Initial",
        description="Starting",
        reporter=reporter,
    )
    reporter.report_log("Queued log line")
    reporter.report_status("Queued Title", "Queued Desc")
    assert len(view._pending_idle_ids) == 2

    view.run_dispose()
    assert view._closed is True
    assert len(view._pending_idle_ids) == 0

    ctx = GLib.MainContext.default()
    while ctx.pending():
        ctx.iteration(False)

    assert view.title_label.get_text() == "Initial"


def test_diagnostic_checkpoint_view_instantiation():
    """Verify creation and button signals of DiagnosticCheckpointView."""
    proceed_called = False
    back_called = False

    def on_proceed():
        nonlocal proceed_called
        proceed_called = True

    def on_back():
        nonlocal back_called
        back_called = True

    view = DiagnosticCheckpointView(
        title="Diagnostic Complete",
        message="Logs are clean. Proceeding to bisection.",
        findings=["Log scanned: 250 lines", "0 syntax errors"],
        severity="info",
        on_proceed=on_proceed,
        on_back=on_back,
    )

    assert isinstance(view, Gtk.Box)
    assert hasattr(view, "btn_proceed")
    assert hasattr(view, "btn_back")

    # Simulate clicks
    view.btn_proceed.emit("clicked")
    assert proceed_called is True

    view.btn_back.emit("clicked")
    assert back_called is True


def test_diagnostic_progress_view_gc_destroy_without_name_error() -> None:
    """Garbage-collecting an uncleaned DiagnosticProgressView must not fail in destroy."""
    import sys
    import weakref

    from tests.async_helpers import reclaim_weakrefs

    uncaught: list[BaseException] = []
    orig_hook = sys.excepthook

    def _capture_hook(exc_type, exc_value, exc_tb):
        uncaught.append(exc_value)

    sys.excepthook = _capture_hook
    try:
        reporter = DiagnosticReporter()
        container = Gtk.Box()
        view = DiagnosticProgressView(
            title="Scanning",
            description="Checking integrity",
            reporter=reporter,
            on_cancel=lambda: None,
        )
        view_ref = weakref.ref(view)
        container.append(view)
        container.remove(view)
        del view
        reclaim_weakrefs(view_ref)

        assert uncaught == []
        assert view_ref() is None
        reporter.report_log("After collection")
        reporter.report_status("After collection", "")
        assert uncaught == []
    finally:
        sys.excepthook = orig_hook


def test_troubleshooting_pane_cleans_up_replaced_step_view() -> None:
    """Replacing or clearing a troubleshooting step view must invoke cleanup on it."""
    from unittest.mock import MagicMock

    from dunamodmanager.gui.views.troubleshooting_pane import TroubleshootingPane

    pane = TroubleshootingPane(parent_window=MagicMock(), manager=MagicMock())
    try:
        reporter = DiagnosticReporter()
        progress = DiagnosticProgressView(
            title="Running",
            description="Checking...",
            reporter=reporter,
        )
        pane._present_step_view(progress)
        assert progress._closed is False

        replacement = Gtk.Label(label="Next Step")
        pane._present_step_view(replacement)
        assert progress._closed is True
        assert progress._unsub_callbacks == []
    finally:
        pane.cleanup()
