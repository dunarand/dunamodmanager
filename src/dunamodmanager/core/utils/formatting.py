"""Formatting utilities for sizes, dates, and version representations."""

import logging
import time
from datetime import datetime, timezone

from dunamodmanager.core.i18n import translate, translate_plural

logger = logging.getLogger(__name__)

_RELATIVE_TIME_UNITS = (
    ("years", 31536000),
    ("months", 2592000),
    ("weeks", 604800),
    ("days", 86400),
    ("hours", 3600),
    ("minutes", 60),
)


def format_bytes(num_bytes: int | float | None) -> str:
    """Format byte count into a human-readable string (B, KB, MB, GB)."""
    if num_bytes is None or not isinstance(num_bytes, (int, float)) or num_bytes == 0:
        return "0 B"
    sign = "-" if num_bytes < 0 else ""
    size = abs(float(num_bytes))
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if size < 1024.0 or unit == "TB":
            if unit in ("B", "KB"):
                return f"{sign}{size:.0f} {unit}"
            return f"{sign}{size:.1f} {unit}"
        size /= 1024.0
    return f"{sign}{size:.1f} TB"


def format_size(size: int | float | None) -> str:
    """Format byte count into a human-readable string (alias/wrapper of format_bytes)."""
    return format_bytes(size)


def format_speed(bytes_per_sec: float | int | None) -> str:
    """Format bytes per second into human-readable rate string (e.g. '5.2 MB/s')."""
    if bytes_per_sec is None or bytes_per_sec <= 0:
        return "0 B/s"
    return f"{format_bytes(bytes_per_sec)}/s"


def format_date(timestamp_or_iso: int | float | str | None) -> str:
    """Format Unix timestamp or ISO string into a standardized date/time string."""
    if timestamp_or_iso is None:
        return translate("ui.common.unknown")

    if isinstance(timestamp_or_iso, (int, float)):
        if timestamp_or_iso <= 0:
            return translate("ui.common.unknown")
        try:
            dt = datetime.fromtimestamp(timestamp_or_iso, tz=timezone.utc)
            return dt.strftime("%Y-%m-%d %H:%M")
        except (ValueError, OSError) as e:
            logger.debug("Invalid timestamp value '%s' during formatting: %s", timestamp_or_iso, e)
            return translate("ui.common.unknown")

    if isinstance(timestamp_or_iso, str):
        cleaned = timestamp_or_iso.strip()
        if not cleaned:
            return translate("ui.common.unknown")
        # Try numeric string first
        try:
            ts = float(cleaned)
            return format_date(ts)
        except ValueError as e:
            logger.debug("Value '%s' is not numeric timestamp, falling back to ISO: %s", cleaned, e)
        # Try ISO format
        try:
            dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
            return dt.strftime("%Y-%m-%d %H:%M")
        except (ValueError, TypeError) as e:
            logger.debug("Failed parsing ISO date '%s', returning raw string: %s", cleaned, e)
            return cleaned

    return translate("ui.common.unknown")


def format_version(version_str: str | None) -> str:
    """Format and normalize version strings."""
    if not version_str:
        return ""
    v = version_str.strip()
    if v.lower().startswith("v") and len(v) > 1 and v[1].isdigit():
        return v[1:].strip()
    return v


def format_duration(seconds: float | int) -> str:
    """Format duration in seconds to human-readable string (e.g. '1m 20s')."""
    total_seconds = max(0, int(seconds))
    if total_seconds < 60:
        return f"{total_seconds}s"
    elif total_seconds < 3600:
        mins = total_seconds // 60
        secs = total_seconds % 60
        return f"{mins}m {secs:02d}s"
    else:
        hrs = total_seconds // 3600
        mins = (total_seconds % 3600) // 60
        secs = total_seconds % 60
        return f"{hrs}h {mins:02d}m {secs:02d}s"


def format_relative_time(ts: int | float) -> str:
    """Format Unix timestamp into a relative time string (e.g. '5 minutes ago')."""
    if not ts:
        return ""
    return _format_long_relative_time(*_relative_time_parts(ts))


def format_relative_time_variants(ts: int | float) -> tuple[str, str]:
    """Return full and compact relative text for the same timestamp and clock reading."""
    if not ts:
        return "", ""
    unit, count = _relative_time_parts(ts)
    full = _format_long_relative_time(unit, count)
    compact = translate(f"formatting.relative_time.compact.{unit}", count=count)
    return full, compact


def _relative_time_parts(ts: int | float) -> tuple[str, int]:
    diff = int(time.time()) - int(ts)
    for unit, seconds in _RELATIVE_TIME_UNITS:
        if diff >= seconds:
            return unit, diff // seconds
    return "just_now", 0


def _format_long_relative_time(unit: str, count: int) -> str:
    if unit == "just_now":
        return translate("formatting.relative_time.just_now")
    return translate_plural(f"formatting.relative_time.{unit}_ago", count)


def parse_iso_timestamp(val: str | int | float | None) -> float | None:
    """Parse ISO 8601 string or numeric timestamp into epoch seconds float."""
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    val_str = str(val).strip()
    if not val_str:
        return None
    try:
        return float(val_str)
    except ValueError as e:
        logger.debug("Timestamp '%s' not numeric, falling back to ISO format: %s", val_str, e)
    try:
        return datetime.fromisoformat(val_str.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError) as e:
        logger.debug("Invalid ISO date format for '%s': %s", val_str, e)
        return None


__all__ = [
    "format_bytes",
    "format_date",
    "format_duration",
    "format_relative_time",
    "format_relative_time_variants",
    "format_size",
    "format_speed",
    "format_version",
    "parse_iso_timestamp",
]
