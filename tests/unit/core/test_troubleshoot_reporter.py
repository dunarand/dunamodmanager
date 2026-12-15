"""Unit tests for DiagnosticReporter and context event streaming."""

from dunamodmanager.core.troubleshooting.context import TroubleshootingContext
from dunamodmanager.core.troubleshooting.models import StepResult
from dunamodmanager.core.troubleshooting.reporter import (
    DiagnosticFindingEvent,
    DiagnosticLogEvent,
    DiagnosticReporter,
    DiagnosticStageEvent,
)


def test_diagnostic_reporter_event_streaming():
    """Verify listener registration, event emission, and historical access."""
    reporter = DiagnosticReporter()

    statuses: list[DiagnosticStageEvent] = []
    logs: list[DiagnosticLogEvent] = []
    findings: list[DiagnosticFindingEvent] = []

    unsub_status = reporter.add_status_listener(lambda ev: statuses.append(ev))
    unsub_log = reporter.add_log_listener(lambda ev: logs.append(ev))
    unsub_finding = reporter.add_finding_listener(lambda ev: findings.append(ev))

    reporter.report_status("Analyzing", "Checking logs")
    reporter.report_log("Reading line 1")
    reporter.report_finding("info", "Test Finding", "All good")

    assert len(statuses) == 1
    assert statuses[0].title == "Analyzing"
    assert statuses[0].description == "Checking logs"

    assert len(logs) == 1
    assert logs[0].line == "Reading line 1"

    assert len(findings) == 1
    assert findings[0].title == "Test Finding"

    # Verify history
    assert len(reporter.logs) == 1
    assert len(reporter.findings) == 1
    assert reporter.current_stage is not None

    # Test unsubscribe
    unsub_status()
    unsub_log()
    unsub_finding()

    reporter.report_status("Next Stage")
    assert len(statuses) == 1  # Not called again


def test_troubleshooting_context_reporter_facade():
    """Verify context facade delegates to internal DiagnosticReporter."""
    ctx = TroubleshootingContext(game_id="test_game")
    assert ctx.reporter is not None

    logs: list[str] = []
    ctx.reporter.add_log_listener(lambda ev: logs.append(ev.line))

    ctx.report_status("Scanning", "Looking up files")
    ctx.report_log("File checked")
    ctx.report_finding("warning", "Missing file", "Warning detail")

    assert len(logs) == 1
    assert logs[0] == "File checked"
    assert len(ctx.reporter.findings) == 1
    assert ctx.reporter.findings[0].severity == "warning"


def test_step_result_checkpoint_factory():
    """Verify StepResult.checkpoint creates notice dictionary and next step id."""
    res = StepResult.checkpoint(
        next_step_id="start_bisection",
        title="Logs Clean",
        message="No issues detected in engine log",
        findings=["Log scanned: 100 lines", "0 errors"],
    )

    assert res.next_step_id == "start_bisection"
    assert res.notice is not None
    assert res.notice["title"] == "Logs Clean"
    assert res.notice["message"] == "No issues detected in engine log"
    assert len(res.findings) == 2
