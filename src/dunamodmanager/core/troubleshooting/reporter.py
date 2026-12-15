"""Diagnostic reporter for observing troubleshooting execution progress and findings."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from typing import Any, Callable

logger = logging.getLogger(__name__)


@dataclass
class DiagnosticStageEvent:
    """Event emitted when the diagnostic stage or title changes."""

    title: str
    description: str = ""
    icon_name: str | None = None


@dataclass
class DiagnosticLogEvent:
    """Event emitted when a diagnostic log line or detail is reported."""

    line: str
    level: str = "info"


@dataclass
class DiagnosticFindingEvent:
    """Event emitted when a structured diagnostic finding is discovered."""

    severity: str
    title: str
    message: str = ""
    raw_data: dict[str, Any] = field(default_factory=dict)


class DiagnosticReporter:
    """
    Observable reporter for streaming diagnostic progress and findings.
    Thread-safe to allow background execution threads to emit events.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._status_listeners: list[Callable[[DiagnosticStageEvent], None]] = []
        self._log_listeners: list[Callable[[DiagnosticLogEvent], None]] = []
        self._finding_listeners: list[Callable[[DiagnosticFindingEvent], None]] = []
        self._logs: list[DiagnosticLogEvent] = []
        self._findings: list[DiagnosticFindingEvent] = []
        self._current_stage: DiagnosticStageEvent | None = None

    def add_status_listener(
        self, listener: Callable[[DiagnosticStageEvent], None]
    ) -> Callable[[], None]:
        """Register a status listener. Returns an unsubscribe callable."""
        with self._lock:
            self._status_listeners.append(listener)

        def unsubscribe() -> None:
            with self._lock:
                if listener in self._status_listeners:
                    self._status_listeners.remove(listener)

        return unsubscribe

    def add_log_listener(
        self, listener: Callable[[DiagnosticLogEvent], None]
    ) -> Callable[[], None]:
        """Register a log listener. Returns an unsubscribe callable."""
        with self._lock:
            self._log_listeners.append(listener)

        def unsubscribe() -> None:
            with self._lock:
                if listener in self._log_listeners:
                    self._log_listeners.remove(listener)

        return unsubscribe

    def add_finding_listener(
        self, listener: Callable[[DiagnosticFindingEvent], None]
    ) -> Callable[[], None]:
        """Register a finding listener. Returns an unsubscribe callable."""
        with self._lock:
            self._finding_listeners.append(listener)

        def unsubscribe() -> None:
            with self._lock:
                if listener in self._finding_listeners:
                    self._finding_listeners.remove(listener)

        return unsubscribe

    def report_status(
        self, title: str, description: str = "", icon_name: str | None = None
    ) -> None:
        """Report a change in diagnostic status or task description."""
        event = DiagnosticStageEvent(title=title, description=description, icon_name=icon_name)
        with self._lock:
            self._current_stage = event
            listeners = list(self._status_listeners)

        for listener in listeners:
            try:
                listener(event)
            except Exception as e:
                logger.debug("Error in diagnostic status listener: %s", e)

    def report_log(self, line: str, level: str = "info") -> None:
        """Report a diagnostic log line or activity detail."""
        event = DiagnosticLogEvent(line=line, level=level)
        with self._lock:
            self._logs.append(event)
            listeners = list(self._log_listeners)

        for listener in listeners:
            try:
                listener(event)
            except Exception as e:
                logger.debug("Error in diagnostic log listener: %s", e)

    def report_finding(
        self,
        severity: str,
        title: str,
        message: str = "",
        raw_data: dict[str, Any] | None = None,
    ) -> None:
        """Report a structured diagnostic finding."""
        event = DiagnosticFindingEvent(
            severity=severity,
            title=title,
            message=message,
            raw_data=raw_data or {},
        )
        with self._lock:
            self._findings.append(event)
            listeners = list(self._finding_listeners)

        for listener in listeners:
            try:
                listener(event)
            except Exception as e:
                logger.debug("Error in diagnostic finding listener: %s", e)

    @property
    def current_stage(self) -> DiagnosticStageEvent | None:
        """Get the latest stage event if any."""
        with self._lock:
            return self._current_stage

    @property
    def logs(self) -> list[DiagnosticLogEvent]:
        """Get copy of all emitted log events."""
        with self._lock:
            return list(self._logs)

    @property
    def findings(self) -> list[DiagnosticFindingEvent]:
        """Get copy of all emitted finding events."""
        with self._lock:
            return list(self._findings)

    def clear(self) -> None:
        """Clear recorded logs and findings."""
        with self._lock:
            self._logs.clear()
            self._findings.clear()
            self._current_stage = None
