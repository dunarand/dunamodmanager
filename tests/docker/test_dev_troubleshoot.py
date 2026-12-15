"""Unit tests for Troubleshooter diagnostics simulation harness (`dev_harness.fake_troubleshoot`).

Ensures pre-configured diagnostic issues, preflight failure injection,
and crash log analysis emulation.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.dev import dev_harness
from dunamodmanager.core.dev.fixtures import create_synthetic_troubleshoot_findings
from dunamodmanager.core.troubleshooting.engine import TroubleshootingEngine
from dunamodmanager.core.troubleshooting.models import PreflightCheck


def test_dev_harness_fake_troubleshoot_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flag evaluation via environment variable and runtime overrides."""
    assert not dev_harness.fake_troubleshoot
    assert not dev_harness.is_active

    monkeypatch.setenv("DMM_DEV_FAKE_TROUBLESHOOT", "1")
    assert dev_harness.fake_troubleshoot
    assert dev_harness.is_active

    dev_harness.set_override("fake_troubleshoot", False)
    assert not dev_harness.fake_troubleshoot

    dev_harness.set_override("fake_troubleshoot", True)
    assert dev_harness.fake_troubleshoot


def test_synthetic_troubleshoot_findings_structure() -> None:
    """Diagnostic issue profiles must cover crash logs, deployments, and dependencies."""
    findings = create_synthetic_troubleshoot_findings()

    assert "gamelogs_parser" in findings
    assert findings["gamelogs_parser"]["status"] == "fail"
    assert len(findings["gamelogs_parser"]["findings"]) >= 1

    assert "verify_deployments" in findings
    assert findings["verify_deployments"]["status"] == "warning"

    assert "check_dependencies" in findings
    assert findings["check_dependencies"]["status"] == "warning"

    assert "check_conflicts" in findings
    assert findings["check_conflicts"]["status"] == "warning"


def test_troubleshooting_engine_preflight_injection() -> None:
    """TroubleshootingEngine must return synthetic diagnostic findings when active."""
    engine = TroubleshootingEngine()
    mock_context = MagicMock()

    check_logs = PreflightCheck(
        id="check_logs",
        label="Analyze Game Crash Logs",
        tool="gamelogs_parser",
    )
    check_deps = PreflightCheck(
        id="check_deps",
        label="Check Mod Dependencies",
        tool="check_dependencies",
    )

    # Inactive: passes through to normal tools
    dev_harness.set_override("fake_troubleshoot", False)
    engine._tool_parse_game_logs = MagicMock(return_value={"status": "pass", "findings": []})  # type: ignore[assignment]
    res_clean = engine.run_preflight_check(check_logs, mock_context)
    assert res_clean["status"] == "pass"

    # Active: synthetic diagnostic findings injected
    dev_harness.set_override("fake_troubleshoot", True)
    res_injected_logs = engine.run_preflight_check(check_logs, mock_context)
    assert res_injected_logs["status"] == "fail"
    assert "EXCEPTION_ACCESS_VIOLATION" in res_injected_logs["findings"][0]

    res_injected_deps = engine.run_preflight_check(check_deps, mock_context)
    assert res_injected_deps["status"] == "warning"
    assert "Missing prerequisite" in res_injected_deps["message"]
