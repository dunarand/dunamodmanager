"""Generalized log parser engine with severity tokenization and traceback folding."""

import json
import logging
import os
import re
import stat
from datetime import date, datetime
from pathlib import Path
from typing import Any

from dunamodmanager.core.models.game_logs import LogEntry, LogLevel

logger = logging.getLogger(__name__)

# Max lines to parse per single log file to prevent runaway memory usage
MAX_LOG_LINES_PER_FILE = 5000
MAX_LOG_BYTES_PER_FILE = 512 * 1024

# Timestamp matching patterns
_ISO_DATE_TIME = (
    r"\d{4}[-/.]\d{2}[-/.]\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.:]\d+)?"
    r"(?:\s*(?:UTC|GMT)?[+-]\d{2}:?\d{2}|\s*Z)?"
)
_DATE_SLASH_TIME = r"\d{2}/\d{2}/\d{4}\s*-\s*\d{2}:\d{2}:\d{2}(?:[AP]M)?"
_TIME_ONLY = r"\d{2}:\d{2}:\d{2}(?:\.\d+)?"
_TIMESTAMP_PATTERN = rf"(?:{_ISO_DATE_TIME}|{_DATE_SLASH_TIME}|{_TIME_ONLY})"

# Regex for line header
_LOG_HEADER_REGEX = re.compile(
    rf"^(?:\[?(?P<timestamp>{_TIMESTAMP_PATTERN})\]?[\s-]*)?"
    rf"(?:\[(?P<bracket_token>[^\]]+)\][\s-]*)?"
    rf"(?:\[(?P<bracket_token2>[^\]]+)\][\s-]*)?"
    rf"(?:(?P<bare_severity>CRITICAL|FATAL|ERROR|ERR|WARNING|WARN|INFO|DEBUG|TRACE)[:\s-]*)?"
    rf"(?P<message>.*)$",
    re.IGNORECASE,
)

# Severity mappings from keywords
_SEVERITY_KEYWORDS = {
    "critical": LogLevel.CRITICAL,
    "fatal": LogLevel.CRITICAL,
    "crash": LogLevel.CRITICAL,
    "error": LogLevel.ERROR,
    "err": LogLevel.ERROR,
    "warning": LogLevel.WARNING,
    "warn": LogLevel.WARNING,
    "wrn": LogLevel.WARNING,
    "info": LogLevel.INFO,
    "inf": LogLevel.INFO,
    "debug": LogLevel.DEBUG,
    "trace": LogLevel.DEBUG,
}

# Substring indicators when explicit severity token is missing
_CRITICAL_SUBSTRINGS = (
    "unhandled exception",
    "access violation",
    "exception_access_violation",
    "assertion failed",
    "fatal error",
    "pure virtual function call",
    "null pointer",
)
_ERROR_SUBSTRINGS = (
    "failed to load",
    "missing dependency",
    "unable to find",
    "corrupt",
    "cannot load library",
    "runtime error",
    "call failed",
    "compilation failed",
    "compilation has failed",
    "unresolved type",
    "unresolved reference",
    "no function named",
    "cannot find method",
    "could not find function",
    "type mismatch",
)
_WARNING_SUBSTRINGS = (
    "deprecated",
    "skipped",
    "falling back",
    "fallback to",
    "could not find optional",
    "compilation warning",
    "already defined",
)

# Traceback continuation regex
_TRACEBACK_CONTINUATION_REGEX = re.compile(
    r"^(?:\s{2,}|\t+|at\s+|File\s+\"|Frame\s+#|\d+:\s+0x|0x[0-9a-fA-F]+|Stack\s*trace:|\s*--->)",
    re.IGNORECASE,
)


class LogParserEngine:
    """Parses arbitrary game and framework log files into structured LogEntry records."""

    def parse_file(
        self,
        file_path: Path,
        source_name: str | None = None,
        *,
        strict: bool = False,
        limits: dict[str, Any] | None = None,
    ) -> list[LogEntry]:
        """Parses a log file into structured LogEntry events with folded tracebacks."""
        source = source_name or file_path.name
        if file_path.suffix.lower() == ".json":
            return self.parse_json_crash_log(file_path, source, strict=strict, limits=limits)

        entries: list[LogEntry] = []
        current_entry: LogEntry | None = None

        try:
            st = file_path.stat()
            file_mtime = datetime.fromtimestamp(st.st_mtime)
            base_date = file_mtime.date()
            current_dt: datetime | None = None

            raw, byte_truncated = self._read_bounded(file_path, tail=True)
            raw_lines = raw.decode("utf-8", errors="replace").splitlines()
            line_truncated = len(raw_lines) > MAX_LOG_LINES_PER_FILE
            raw_lines = raw_lines[-MAX_LOG_LINES_PER_FILE:]
            if limits is not None:
                limits.update(
                    byte_limit=MAX_LOG_BYTES_PER_FILE,
                    line_limit=MAX_LOG_LINES_PER_FILE,
                    byte_truncated=byte_truncated,
                    line_truncated=line_truncated,
                    line_numbers_relative_to_tail=byte_truncated or line_truncated,
                    truncated=byte_truncated or line_truncated,
                )

            for line_idx, line in enumerate(raw_lines, start=1):
                stripped = line.rstrip("\r\n")
                if not stripped:
                    continue

                # Check for traceback continuation
                if current_entry and self._is_traceback_line(stripped):
                    current_entry.traceback_lines.append(stripped)
                    continue

                # Attempt to parse as new log entry
                new_entry = self._parse_line(
                    stripped, source, file_path, line_idx, base_date=base_date
                )
                if new_entry:
                    if new_entry.timestamp is not None:
                        current_dt = new_entry.timestamp
                    elif current_dt is not None:
                        new_entry.timestamp = current_dt

                    if current_entry:
                        entries.append(current_entry)
                    current_entry = new_entry
                else:
                    if current_entry:
                        current_entry.traceback_lines.append(stripped)
                    else:
                        # Orphaned first line
                        entries.append(
                            LogEntry(
                                timestamp=current_dt or file_mtime,
                                source_file=source,
                                source_path=file_path,
                                message=stripped,
                                severity=self._classify_severity(stripped, None),
                                line_number=line_idx,
                            )
                        )

            if current_entry:
                entries.append(current_entry)

        except OSError as err:
            if strict:
                raise
            logger.warning("Failed to read log file %s: %s", file_path, err)

        return entries

    @staticmethod
    def _read_bounded(path: Path, *, tail: bool) -> tuple[bytes, bool]:
        # Nonblocking open plus fstat rejects pipes/devices and symlinks,
        # including replacement races.
        flags = os.O_RDONLY | os.O_NONBLOCK
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        descriptor = os.open(path, flags)
        with os.fdopen(descriptor, "rb") as stream:
            st = os.fstat(stream.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise OSError("log source is not a regular file")
            truncated = st.st_size > MAX_LOG_BYTES_PER_FILE
            if truncated and tail:
                stream.seek(st.st_size - MAX_LOG_BYTES_PER_FILE)
            raw = stream.read(MAX_LOG_BYTES_PER_FILE)
            if truncated and tail:
                first_nl = raw.find(b"\n")
                raw = raw[first_nl + 1 :] if first_nl >= 0 else b""
            return raw, truncated

    def _is_traceback_line(self, line: str) -> bool:
        """Determines if a line is a continuation or stack frame of the previous entry."""
        return bool(_TRACEBACK_CONTINUATION_REGEX.match(line))

    def _parse_timestamp(
        self, ts_str: str, base_date: date | None = None
    ) -> tuple[datetime | None, str]:
        """Attempts to parse varied timestamp formats into a datetime object."""
        clean = ts_str.strip("[]")
        # RFC 2822 / Redscript date format (e.g. "Tue, 15 Sep 2026 02:08:50 +0300")
        try:
            from email.utils import parsedate_to_datetime

            parsed_dt = parsedate_to_datetime(clean)
            if parsed_dt:
                if parsed_dt.tzinfo is not None:
                    parsed_dt = parsed_dt.astimezone().replace(tzinfo=None)
                return parsed_dt, clean
        except Exception as e:
            logger.debug("Failed parsing RFC 2822 timestamp '%s': %s", clean, e)

        # Strip optional UTC/GMT prefix from timezone offset for strptime / fromisoformat
        # e.g., "2026-09-15 05:00:31 UTC+03:00" -> "2026-09-15 05:00:31+03:00"
        normalized_clean = re.sub(r"\s*(?:UTC|GMT)\s*([+-])", r"\1", clean)
        try:
            iso_dt = datetime.fromisoformat(normalized_clean)
            if iso_dt.tzinfo is not None:
                iso_dt = iso_dt.astimezone().replace(tzinfo=None)
            return iso_dt, clean
        except ValueError as e:
            logger.debug("Failed parsing ISO timestamp '%s': %s", normalized_clean, e)

        for fmt in (
            "%Y-%m-%d %H:%M:%S.%f",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%dT%H:%M:%S.%f",
            "%Y-%m-%dT%H:%M:%S",
            "%Y.%m.%d-%H.%M.%S:%f",
            "%Y/%m/%d %H:%M:%S",
            "%Y-%m-%d %H:%M:%S%z",
            "%Y-%m-%dT%H:%M:%S%z",
        ):
            try:
                dt = datetime.strptime(clean, fmt)
                if dt.tzinfo is not None:
                    dt = dt.astimezone().replace(tzinfo=None)
                return dt, clean
            except ValueError as e:
                logger.debug("Candidate timestamp format %s did not match '%s': %s", fmt, clean, e)
                continue

        # Time-only (e.g. 14:22:04 or 14:22:04.123)
        for fmt in ("%H:%M:%S.%f", "%H:%M:%S"):
            try:
                parsed_time = datetime.strptime(clean, fmt).time()
                day = base_date if base_date is not None else datetime.now().date()
                return datetime.combine(day, parsed_time), clean
            except ValueError as e:
                logger.debug("Candidate time format %s did not match '%s': %s", fmt, clean, e)
                continue

        return None, clean

    def _classify_severity(self, message: str, explicit_token: str | None) -> LogLevel:
        """Normalizes severity using explicit token or message heuristic matching."""
        if explicit_token:
            token_clean = explicit_token.strip("[]: ").lower()
            if token_clean in _SEVERITY_KEYWORDS:
                return _SEVERITY_KEYWORDS[token_clean]

        msg_lower = message.lower()
        for sub in _CRITICAL_SUBSTRINGS:
            if sub in msg_lower:
                return LogLevel.CRITICAL
        for sub in _ERROR_SUBSTRINGS:
            if sub in msg_lower:
                return LogLevel.ERROR
        for sub in _WARNING_SUBSTRINGS:
            if sub in msg_lower:
                return LogLevel.WARNING

        return LogLevel.INFO

    def _parse_line(
        self,
        line: str,
        source: str,
        file_path: Path,
        line_number: int,
        base_date: date | None = None,
    ) -> LogEntry | None:
        """Parses a single line into a LogEntry candidate."""
        match = _LOG_HEADER_REGEX.match(line)
        if not match:
            return None

        raw_ts = match.group("timestamp")
        tok1 = match.group("bracket_token")
        tok2 = match.group("bracket_token2")
        bare_sev = match.group("bare_severity")
        msg = match.group("message").strip()

        dt: datetime | None = None
        ts_str = ""
        if raw_ts:
            dt, ts_str = self._parse_timestamp(raw_ts, base_date=base_date)

        # Disambiguate bracket tokens (could be severity or component tag)
        severity_token: str | None = bare_sev
        tag: str | None = None

        for tok in (tok1, tok2):
            if not tok:
                continue
            tok_stripped = tok.strip()
            # Handle combined Redscript-style "[LEVEL - TIMESTAMP]" bracket token
            if " - " in tok_stripped:
                parts = tok_stripped.split(" - ", 1)
                lvl_cand = parts[0].strip().lower()
                if lvl_cand in _SEVERITY_KEYWORDS:
                    if not severity_token:
                        severity_token = parts[0].strip()
                    if not raw_ts:
                        raw_ts = parts[1].strip()
                        dt, ts_str = self._parse_timestamp(raw_ts, base_date=base_date)
                    continue

            tok_lower = tok_stripped.lower()
            if tok_lower in _SEVERITY_KEYWORDS and not severity_token:
                severity_token = tok_stripped
            elif tag is None:
                tag = tok_stripped

        # Check if the remaining message starts with an explicit severity token (e.g. "ERROR: ...")
        if not severity_token and msg:
            sev_match = re.match(
                r"^(?P<lead_sev>CRITICAL|FATAL|ERROR|ERR|WARNING|WARN|INFO|DEBUG|TRACE)[:\s-]+(?P<rest>.*)$",
                msg,
                re.IGNORECASE,
            )
            if sev_match:
                severity_token = sev_match.group("lead_sev")
                msg = sev_match.group("rest").strip()

        # If line has no timestamp, no severity, and no bracket tag, treat as continuation
        if not raw_ts and not severity_token and not tag:
            return None

        severity = self._classify_severity(msg, severity_token)

        return LogEntry(
            timestamp=dt,
            raw_timestamp=ts_str,
            severity=severity,
            source_file=source,
            source_path=file_path,
            tag=tag,
            message=msg,
            line_number=line_number,
        )

    def parse_json_crash_log(
        self,
        file_path: Path,
        source_name: str,
        *,
        strict: bool = False,
        limits: dict[str, Any] | None = None,
    ) -> list[LogEntry]:
        """Parses structured JSON crash reports (such as REDengine CrashInfo.json)."""
        entries: list[LogEntry] = []
        try:
            raw, truncated = self._read_bounded(file_path, tail=False)
            if limits is not None:
                limits.update(
                    byte_limit=MAX_LOG_BYTES_PER_FILE,
                    line_limit=MAX_LOG_LINES_PER_FILE,
                    truncated=truncated,
                    byte_truncated=truncated,
                    line_truncated=False,
                )
            if truncated:
                if strict:
                    raise ValueError("oversized JSON log")
                return entries
            data: Any = json.loads(raw.decode("utf-8", errors="replace"))
            if not isinstance(data, dict):
                return entries
        except (OSError, json.JSONDecodeError) as err:
            if strict:
                raise
            logger.debug("Failed to parse JSON crash log %s: %s", file_path, err)
            return entries

        # Verify this is actually a crash report and not a normal game configuration
        crash_info = data.get("CrashInfo")
        if not isinstance(crash_info, dict):
            # Check for top-level crash markers
            has_crash_marker = any(
                k in data
                for k in (
                    "CrashReason",
                    "ErrorMessage",
                    "FaultingModule",
                    "ExceptionCode",
                    "Callstack",
                    "StackTrace",
                )
            )
            if not has_crash_marker:
                return entries
            crash_info = data

        reason = (
            crash_info.get("Reason")
            or crash_info.get("ErrorMessage")
            or crash_info.get("CrashReason")
        )
        if not reason:
            exc = crash_info.get("ExceptionCode")
            if exc:
                reason = f"Exception Code: {exc}"
            else:
                return entries

        module_name = crash_info.get("ModuleName") or crash_info.get("FaultingModule")

        mtime_dt = None
        try:
            mtime_dt = datetime.fromtimestamp(file_path.stat().st_mtime)
        except OSError as e:
            logger.debug("Could not read mtime for crash log %s: %s", file_path, e)

        tag = "Engine Crash"
        if module_name:
            tag = f"Crash ({module_name})"

        traceback_frames: list[str] = []
        callstack = crash_info.get("Callstack") or crash_info.get("StackTrace") or []
        if isinstance(callstack, list):
            for frame in callstack:
                traceback_frames.append(str(frame))
        elif isinstance(callstack, str):
            traceback_frames.extend(callstack.splitlines())

        entries.append(
            LogEntry(
                timestamp=mtime_dt,
                raw_timestamp=mtime_dt.strftime("%Y-%m-%d %H:%M:%S") if mtime_dt else "",
                severity=LogLevel.CRITICAL,
                source_file=source_name,
                source_path=file_path,
                tag=tag,
                message=str(reason),
                traceback_lines=traceback_frames,
                line_number=1,
            )
        )

        return entries
