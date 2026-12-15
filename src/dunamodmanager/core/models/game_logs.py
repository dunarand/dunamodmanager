"""Data models and domain enums for the game log diagnostic engine."""

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any


class LogLevel(StrEnum):
    """Normalized diagnostic severity levels."""

    CRITICAL = "CRITICAL"
    ERROR = "ERROR"
    WARNING = "WARNING"
    INFO = "INFO"
    DEBUG = "DEBUG"


class LogTimeWindow(StrEnum):
    """Preset time-window filters for log discovery."""

    LATEST_SESSION = "latest"
    LAST_15M = "15m"
    LAST_1H = "1h"
    LAST_24H = "24h"
    ALL = "all"


@dataclass
class LogEntry:
    """Represents a parsed, chronological diagnostic log event with folded traceback."""

    timestamp: datetime | None = None
    raw_timestamp: str = ""
    severity: LogLevel = LogLevel.INFO
    source_file: str = ""
    source_path: Path | None = None
    tag: str | None = None
    message: str = ""
    traceback_lines: list[str] = field(default_factory=list)
    line_number: int = 0

    @property
    def has_traceback(self) -> bool:
        """Returns whether this entry contains folded call stack frames."""
        return bool(self.traceback_lines)

    @property
    def full_traceback_text(self) -> str:
        """Returns formatted traceback string joined by newlines."""
        return "\n".join(self.traceback_lines)


@dataclass
class CrashSignature:
    """Represents a detected engine or framework crash pattern."""

    pattern_name: str
    matched_text: str
    source_file: str
    timestamp: datetime | None = None
    faulting_module: str | None = None


@dataclass
class SuspectMod:
    """Correlated mod potentially responsible for a crash or error."""

    mod_uid: str
    mod_name: str
    faulting_file: str
    confidence: str = "exact_filename"
    details: str = ""


@dataclass
class DiagnosticSessionReport:
    """Aggregated diagnostic analysis report for a game session."""

    game_id: str
    time_window: LogTimeWindow = LogTimeWindow.LATEST_SESSION
    cutoff_time: datetime | None = None
    total_sources: int = 0
    total_entries: int = 0
    critical_count: int = 0
    error_count: int = 0
    warning_count: int = 0
    info_count: int = 0
    debug_count: int = 0
    crash_signature: CrashSignature | None = None
    suspect_mods: list[SuspectMod] = field(default_factory=list)
    entries: list[LogEntry] = field(default_factory=list)
    sources: list[dict[str, Any]] = field(default_factory=list)
