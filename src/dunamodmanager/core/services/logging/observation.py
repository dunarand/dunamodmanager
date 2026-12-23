"""Finite, bounded log reads using the shared discovery and parser engines."""

from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

from dunamodmanager.core.models.game_logs import LogLevel
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.services.logging.discovery import LogDiscoveryService
from dunamodmanager.core.services.logging.parser import LogParserEngine
from dunamodmanager.core.services.logging.sanitizing import sanitize

MAX_LOG_SOURCES = 16
LEVELS = list(reversed(list(LogLevel)))


def read_logs(
    logs_dir: Path,
    *,
    plugin: BaseGamePlugin | None = None,
    registry: Any = None,
    category: str = "all",
    level: str = "DEBUG",
    tail: int = 100,
) -> dict[str, Any]:
    if tail < 0:
        raise ValueError("tail must be non-negative")
    candidates: list[tuple[Path, str]] = []
    if plugin is None:
        if logs_dir.is_dir():
            paths = [
                p
                for p in logs_dir.iterdir()
                if p.name.startswith("dmm_") and p.suffix == ".log" and not p.is_symlink()
            ]
            valid_paths: list[tuple[int, str, Path]] = []
            for p in paths:
                try:
                    valid_paths.append((p.stat().st_mtime_ns, str(p), p))
                except OSError:
                    continue
            if valid_paths:
                newest = max(valid_paths, key=lambda item: (item[0], item[1]))[2]
                candidates = [(newest, "app")]
    else:
        candidates = LogDiscoveryService(
            registry, read_only=True, logs_dir=logs_dir
        ).scan_candidate_files(plugin, limit=MAX_LOG_SOURCES + 1, selected_category=category)
        candidates = [(p, c) for p, c in candidates if category in ("all", c)]

        def _safe_sort_key(item: tuple[Path, str]) -> tuple[int, str]:
            try:
                return (item[0].stat().st_mtime_ns, str(item[0]))
            except OSError:
                return (-1, str(item[0]))

        candidates.sort(key=_safe_sort_key, reverse=True)
    sources: list[dict[str, Any]] = []
    entries = []
    parser = LogParserEngine()
    complete = True
    for index, (path, source_category) in enumerate(candidates):
        source: dict[str, Any] = {"path": str(path), "category": source_category, "included": False}
        if index >= MAX_LOG_SOURCES:
            source.update(status="skipped", reason="source_limit", truncated=True)
            sources.append(source)
            continue
        limits: dict[str, Any] = {}
        try:
            parsed = parser.parse_file(path, strict=True, limits=limits)
            entries.extend(
                e for e in parsed if LEVELS.index(e.severity) >= LEVELS.index(LogLevel(level))
            )
            source.update(status="completed", included=True, **limits)
        except OSError as exc:
            source.update(status="failed", reason="log_read_failed", errno=exc.errno, **limits)
            complete = False
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            source.update(
                status="failed", reason="log_parse_failed", error_type=type(exc).__name__, **limits
            )
            complete = False
        sources.append(source)
    entries.sort(key=lambda e: (e.timestamp or datetime.min, str(e.source_path), e.line_number))
    tail_truncated = len(entries) > tail
    selected_entries = [] if tail == 0 else entries[-tail:]
    data = {
        "complete": complete,
        "sources": sources,
        "entries": [
            {
                **asdict(e),
                "timestamp": e.timestamp.isoformat() if e.timestamp else None,
                "source_path": str(e.source_path) if e.source_path else None,
            }
            for e in selected_entries
        ],
        "truncated": tail_truncated or any(s.get("truncated", False) for s in sources),
        "tail_truncated": tail_truncated,
        "source_limit": MAX_LOG_SOURCES,
        "discovery_truncated": len(candidates) > MAX_LOG_SOURCES,
        "tail": tail,
        "minimum_level": level,
    }
    return sanitize(data)
