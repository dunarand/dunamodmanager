"""Utilities for formatting and exporting sanitized diagnostic reports."""

import logging
import os
import re
from datetime import datetime
from pathlib import Path

import gi

gi.require_version("Gdk", "4.0")
from gi.repository import Gdk

from dunamodmanager.core.models.game_logs import DiagnosticSessionReport, LogLevel
from dunamodmanager.core.services.logging.sanitizing import sanitize_text

logger = logging.getLogger(__name__)


class LogExportUtil:
    """Formatter and clipboard exporter for anonymized diagnostic reports."""

    @staticmethod
    def anonymize_text(text: str) -> str:
        """Sanitizes text by stripping user home directory paths and usernames."""
        home_path = str(Path.home())
        username = os.environ.get("USER") or os.environ.get("USERNAME") or ""

        sanitized = text.replace(home_path, "~")

        # Strip Linux/Unix user path variants
        if username and len(username) >= 3:
            sanitized = re.sub(
                rf"/home/{re.escape(username)}\b",
                "/home/<user>",
                sanitized,
            )
            # Strip Windows user path variants (e.g. C:\users\username or C:/users/username)
            sanitized = re.sub(
                rf"(?i)[a-z]:[\\/]users[\\/]{re.escape(username)}\b",
                "C:/users/<user>",
                sanitized,
            )

        return sanitize_text(sanitized)

    @classmethod
    def format_game_diagnostic_report(
        cls, report: DiagnosticSessionReport, app_version: str = ""
    ) -> str:
        """Formats a DiagnosticSessionReport into a clean, forum-ready Markdown report."""
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        lines = [
            f"# Diagnostic Report — {report.game_id}",
            f"*Generated on: {now_str}*",
        ]
        if app_version:
            lines.append(f"*DunaModManager Version: {app_version}*")
        lines.append("")

        # Metrics Summary
        lines.append("## Overview")
        lines.append(f"- **Time Window**: `{report.time_window.value}`")
        lines.append(f"- **Sources Evaluated**: {report.total_sources}")
        lines.append(
            f"- **Issues Detected**: {report.critical_count} Critical, "
            f"{report.error_count} Errors, {report.warning_count} Warnings"
        )
        lines.append("")

        # Crash Signature
        if report.crash_signature:
            sig = report.crash_signature
            lines.append("## Crash Signature")
            lines.append(f"- **Pattern**: `{sig.pattern_name}`")
            if sig.faulting_module:
                lines.append(f"- **Faulting Module**: `{sig.faulting_module}`")
            lines.append(f"- **Source Log**: `{sig.source_file}`")
            lines.append(f"- **Matched Signature**: `{sig.matched_text}`")
            lines.append("")

        # Suspect Mods
        if report.suspect_mods:
            lines.append("## Potential Faulting Mods")
            for mod in report.suspect_mods:
                lines.append(
                    f"- **{mod.mod_name}** (ID: `{mod.mod_uid}`): "
                    f"file `{mod.faulting_file}` ({mod.confidence})"
                )
                if mod.details:
                    lines.append(f"  *{mod.details}*")
            lines.append("")

        # Captured Critical & Error Logs
        critical_and_error_entries = [
            e for e in report.entries if e.severity in (LogLevel.CRITICAL, LogLevel.ERROR)
        ]

        if critical_and_error_entries:
            lines.append("## Captured Diagnostic Errors")
            lines.append("```log")
            for entry in critical_and_error_entries:
                ts = f"[{entry.raw_timestamp}] " if entry.raw_timestamp else ""
                tag = f"[{entry.tag}] " if entry.tag else ""
                lines.append(f"{ts}[{entry.severity.value}] {tag}{entry.message}")
                if entry.traceback_lines:
                    for tb_line in entry.traceback_lines:
                        lines.append(f"    {tb_line}")
            lines.append("```")
            lines.append("")
        else:
            lines.append("## Diagnostic Log Status")
            lines.append("No critical exceptions or unhandled errors were found.")
            lines.append("")

        return cls.anonymize_text("\n".join(lines))

    @classmethod
    def format_app_logs_report(cls, log_lines: list[str], app_version: str = "") -> str:
        """Formats internal DMM application logs into an anonymized bug report."""
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        lines = [
            "# DunaModManager Application Logs",
            f"*Captured on: {now_str}*",
        ]
        if app_version:
            lines.append(f"*Version: {app_version}*")
        lines.append("")
        lines.append("```log")
        for line in log_lines[-500:]:  # Keep last 500 lines for diagnostic dump
            lines.append(line.rstrip())
        lines.append("```")
        lines.append("")

        return cls.anonymize_text("\n".join(lines))

    @staticmethod
    def copy_to_clipboard(text: str) -> bool:
        """Copies given text to the system clipboard via Gdk."""
        try:
            display = Gdk.Display.get_default()
            if display:
                clipboard = display.get_clipboard()
                clipboard.set(LogExportUtil.anonymize_text(text))
                return True
        except Exception as e:
            logger.warning("Failed to set clipboard content: %s", e)
        return False
