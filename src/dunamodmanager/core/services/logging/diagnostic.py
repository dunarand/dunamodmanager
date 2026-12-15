"""Log diagnostic service coordinating discovery, parsing, crash detection, and mod correlation."""

import concurrent.futures
import json
import logging
import os
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from dunamodmanager.core.config import config
from dunamodmanager.core.models.game_logs import (
    CrashSignature,
    DiagnosticSessionReport,
    LogEntry,
    LogLevel,
    LogTimeWindow,
    SuspectMod,
)
from dunamodmanager.core.models.mod_identity import normalize_mod_uid
from dunamodmanager.core.services.logging.discovery import LogDiscoveryService
from dunamodmanager.core.services.logging.parser import LogParserEngine

logger = logging.getLogger(__name__)

# Known crash signature regexes
_SCRIPT_COMPILATION_FAILURE = re.compile(
    r"REDscript\s+compilation\s+(?:has\s+)?failed"
    r"|At\s+least\s+one\s+script\s+has\s+failed\s+to\s+compile",
    re.IGNORECASE,
)
_CRASH_PATTERNS = [
    (
        "Access Violation (0xC0000005)",
        re.compile(
            r"(?:EXCEPTION_ACCESS_VIOLATION|0xC0000005|Access\s+violation(?:\s+at\s+0x[0-9a-fA-F]+)?)",
            re.IGNORECASE,
        ),
    ),
    (
        "Assertion Failed",
        re.compile(r"(?:Assertion\s+failed|ASSERTION_FAILED|Assert\s+failed)", re.IGNORECASE),
    ),
    (
        "Unhandled Exception",
        re.compile(r"(?:Unhandled\s+exception|FATAL\s+UNHANDLED\s+EXCEPTION)", re.IGNORECASE),
    ),
    (
        "Pure Virtual Function Call",
        re.compile(r"(?:Pure\s+virtual\s+function\s+call|R6025)", re.IGNORECASE),
    ),
    (
        "Null Pointer Dereference",
        re.compile(
            r"(?:Null\s+pointer|nullptr\s+dereference|NullReferenceException|read\s+address\s+0x0+)",
            re.IGNORECASE,
        ),
    ),
    (
        "Segmentation Fault (SIGSEGV)",
        re.compile(r"(?:SIGSEGV|Segmentation\s+fault)", re.IGNORECASE),
    ),
    (
        "Stack Overflow (0xC00000FD)",
        re.compile(r"(?:EXCEPTION_STACK_OVERFLOW|0xC00000FD|Stack\s+overflow)", re.IGNORECASE),
    ),
    ("REDscript Compilation Failure", _SCRIPT_COMPILATION_FAILURE),
    (
        "Cyber Engine Tweaks Initialization Error",
        re.compile(
            r"(?:CET\s+initialization\s+failed|Cyber\s+Engine\s+Tweaks.*failed\s+to\s+initialize)",
            re.IGNORECASE,
        ),
    ),
    (
        "Missing DLL / Dependency",
        re.compile(
            r"(?:Failed\s+to\s+load\s+module|Could\s+not\s+find\s+module|The\s+specified\s+module\s+could\s+not\s+be\s+found)",
            re.IGNORECASE,
        ),
    ),
]

# Regex to detect referenced binary or script filenames
_MODULE_FILE_REGEX = re.compile(
    r"\b([a-zA-Z0-9_-]+\.(?:dll|reds|lua|asi|esp|esm|esl|ba2|archive|pak))\b",
    re.IGNORECASE,
)

# Regex to detect mod names mentioned in plugin logs (e.g. Plugin 'ArchiveXL' or Mod 'CET')
_MOD_NAME_MENTION_REGEX = re.compile(
    r"(?:Plugin|Mod)\s+['\"]([a-zA-Z0-9_\s-]+)['\"]",
    re.IGNORECASE,
)


class LogDiagnosticService:
    """Headless diagnostic engine for session analysis, crash detection, and mod correlation."""

    def __init__(
        self,
        discovery_service: LogDiscoveryService | None = None,
        parser_engine: LogParserEngine | None = None,
    ) -> None:
        self.discovery = discovery_service or LogDiscoveryService()
        self.parser = parser_engine or LogParserEngine()
        self._report_cache: dict[tuple[str, LogTimeWindow], DiagnosticSessionReport] = {}
        self._cache_lock = threading.Lock()

    def get_cached_report(
        self, game_name: str, time_window: LogTimeWindow
    ) -> DiagnosticSessionReport | None:
        """Retrieves cached report if available."""
        with self._cache_lock:
            return self._report_cache.get((game_name, time_window))

    def invalidate_cache(self, game_name: str | None = None) -> None:
        """Invalidates cached reports for a specific game or all games."""
        with self._cache_lock:
            if game_name is None:
                self._report_cache.clear()
            else:
                keys_to_del = [k for k in self._report_cache if k[0] == game_name]
                for k in keys_to_del:
                    del self._report_cache[k]

    def trim_memory(self) -> None:
        """Release cached reports without forcing process-wide collection on selection."""
        self.invalidate_cache()

    def analyze_session(
        self,
        game_name: str,
        time_window: LogTimeWindow = LogTimeWindow.LATEST_SESSION,
        custom_cutoff: datetime | None = None,
        last_launch_time: datetime | None = None,
        force_refresh: bool = False,
        progress_cb: Callable[[int, int, str], None] | None = None,
    ) -> DiagnosticSessionReport:
        """
        Gathers, filters, parses, and correlates all log files for game_name within time_window.
        Supports multi-threaded parallel parsing, progress callback, and caching.
        """
        if not force_refresh and custom_cutoff is None:
            cached = self.get_cached_report(game_name, time_window)
            if cached is not None:
                return cached

        filtered_files, cutoff, sources_meta = self.discovery.discover_logs(
            game_name,
            time_window=time_window,
            last_launch_time=last_launch_time,
        )

        effective_cutoff = custom_cutoff if custom_cutoff is not None else cutoff
        if effective_cutoff is not None and effective_cutoff.tzinfo is not None:
            effective_cutoff = effective_cutoff.astimezone().replace(tzinfo=None)

        all_entries: list[LogEntry] = []
        total_files = len(filtered_files)
        completed_count = 0

        if total_files > 0:
            max_workers = min(8, max(1, os.cpu_count() or 4))
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
                future_to_file = {
                    executor.submit(self.parser.parse_file, fp): fp for fp in filtered_files
                }
                for future in concurrent.futures.as_completed(future_to_file):
                    fp = future_to_file[future]
                    completed_count += 1
                    if progress_cb:
                        try:
                            progress_cb(completed_count, total_files, fp.name)
                        except Exception as e:
                            logger.debug("Progress callback failed during log parsing: %s", e)
                    try:
                        file_entries = future.result()
                        for entry in file_entries:
                            # Filter entry timestamp against cutoff
                            if effective_cutoff is not None:
                                entry_ts = entry.timestamp
                                if entry_ts is not None and entry_ts.tzinfo is not None:
                                    entry_ts = entry_ts.astimezone().replace(tzinfo=None)
                                if entry_ts is not None and entry_ts < effective_cutoff:
                                    continue
                                if entry_ts is None:
                                    try:
                                        if fp.stat().st_mtime < effective_cutoff.timestamp():
                                            continue
                                    except OSError as e:
                                        logger.debug(
                                            "Failed getting mtime for %s during cutoff check: %s",
                                            fp,
                                            e,
                                        )
                                        continue
                            all_entries.append(entry)
                    except Exception as err:
                        logger.warning("Error parsing log file %s: %s", fp, err)

        # Sort chronologically (entries without timestamp placed at top of their line order)
        def _sort_key(e: LogEntry) -> tuple[datetime, str, int]:
            ts = e.timestamp
            if ts is not None and ts.tzinfo is not None:
                ts = ts.astimezone().replace(tzinfo=None)
            return (ts or datetime.min, e.source_file, e.line_number)

        all_entries.sort(key=_sort_key)

        # Aggregate counts
        crit_count = sum(1 for e in all_entries if e.severity == LogLevel.CRITICAL)
        err_count = sum(1 for e in all_entries if e.severity == LogLevel.ERROR)
        warn_count = sum(1 for e in all_entries if e.severity == LogLevel.WARNING)
        info_count = sum(1 for e in all_entries if e.severity == LogLevel.INFO)
        debug_count = sum(1 for e in all_entries if e.severity == LogLevel.DEBUG)

        crash_sig = self.detect_crash_signature(all_entries)
        suspects = self.correlate_faulting_mods(all_entries, game_name)

        report = DiagnosticSessionReport(
            game_id=game_name,
            time_window=time_window,
            cutoff_time=effective_cutoff,
            total_sources=len(filtered_files),
            total_entries=len(all_entries),
            critical_count=crit_count,
            error_count=err_count,
            warning_count=warn_count,
            info_count=info_count,
            debug_count=debug_count,
            crash_signature=crash_sig,
            suspect_mods=suspects,
            entries=all_entries,
            sources=sources_meta,
        )

        if custom_cutoff is None:
            with self._cache_lock:
                self._report_cache[(game_name, time_window)] = report

        return report

    def detect_crash_signature(self, entries: list[LogEntry]) -> CrashSignature | None:
        """Inspects entries for recognizable crash patterns."""
        for entry in entries:
            if entry.severity in (LogLevel.CRITICAL, LogLevel.ERROR, LogLevel.WARNING):
                haystack = f"{entry.message}\n{entry.full_traceback_text}"
                for pat_name, pat_regex in _CRASH_PATTERNS:
                    # The framework loader can forward compiler failures as warnings.
                    if (
                        entry.severity == LogLevel.WARNING
                        and pat_regex is not _SCRIPT_COMPILATION_FAILURE
                    ):
                        continue
                    match = pat_regex.search(haystack)
                    if match:
                        matched_text = match.group(0)
                        # Attempt to extract faulting module name
                        mod_match = _MODULE_FILE_REGEX.search(haystack)
                        faulting_mod = mod_match.group(1) if mod_match else None

                        return CrashSignature(
                            pattern_name=pat_name,
                            matched_text=matched_text,
                            source_file=entry.source_file,
                            timestamp=entry.timestamp,
                            faulting_module=faulting_mod,
                        )

        return None

    def correlate_faulting_mods(
        self,
        entries: list[LogEntry],
        game_name: str,
    ) -> list[SuspectMod]:
        """
        Correlates faulting filenames and mentions in error entries with active/staged mod files.
        """
        # Gather all module names and mod titles mentioned in errors/criticals
        mentioned_files: set[str] = set()
        mentioned_titles: set[str] = set()

        for entry in entries:
            if entry.severity in (LogLevel.CRITICAL, LogLevel.ERROR):
                text_to_scan = f"{entry.message}\n{entry.full_traceback_text}"
                for file_match in _MODULE_FILE_REGEX.findall(text_to_scan):
                    mentioned_files.add(file_match.lower())
                for title_match in _MOD_NAME_MENTION_REGEX.findall(text_to_scan):
                    mentioned_titles.add(title_match.lower().strip())

        if not mentioned_files and not mentioned_titles:
            return []

        # Load deployed mod manifests
        manifests = self._load_staged_mod_manifests(game_name)

        suspects: list[SuspectMod] = []
        seen_mods: set[str] = set()

        for mod_uid, mod_name, deployed_files in manifests:
            if mod_uid in seen_mods:
                continue

            # Check exact filename match in deployed files
            for rel_path in deployed_files:
                filename = Path(rel_path).name.lower()
                if filename in mentioned_files:
                    seen_mods.add(mod_uid)
                    suspects.append(
                        SuspectMod(
                            mod_uid=mod_uid,
                            mod_name=mod_name,
                            faulting_file=filename,
                            confidence="exact_filename",
                            details=(
                                f"File '{filename}' referenced in crash log "
                                f"belongs to mod '{mod_name}'"
                            ),
                        )
                    )
                    break

            # Check mod title mention
            if mod_uid not in seen_mods:
                mod_name_lower = mod_name.lower()
                for title in mentioned_titles:
                    if title in mod_name_lower or mod_name_lower in title:
                        seen_mods.add(mod_uid)
                        suspects.append(
                            SuspectMod(
                                mod_uid=mod_uid,
                                mod_name=mod_name,
                                faulting_file=title,
                                confidence="mod_mention",
                                details=(
                                    f"Mod name '{title}' explicitly cited "
                                    "in diagnostic failure logs"
                                ),
                            )
                        )
                        break

        return suspects

    def _load_staged_mod_manifests(self, game_name: str) -> list[tuple[str, str, list[str]]]:
        """
        Loads all staged mod manifests for game_name.
        Returns list of (mod_uid, mod_name, [rel_paths]).
        """
        staging_root = config.get_game_staging_dir(game_name)
        if not staging_root.exists():
            return []

        results: list[tuple[str, str, list[str]]] = []
        try:
            for mod_dir in staging_root.iterdir():
                if not mod_dir.is_dir():
                    continue

                manifest_file = mod_dir / ".dmm_manifest.json"
                if not manifest_file.exists():
                    continue

                try:
                    data = json.loads(manifest_file.read_text(encoding="utf-8"))
                    mod_uid = normalize_mod_uid(data["mod_uid"])
                    file_name = data.get("file_name") or mod_dir.name
                    deployed = [rec.get("rel_path", "") for rec in data.get("deployed_files", [])]
                    results.append((str(mod_uid), file_name, deployed))
                except (OSError, ValueError, KeyError) as err:
                    logger.debug("Failed to read manifest %s: %s", manifest_file, err)

        except OSError as err:
            logger.warning("Error accessing staging directory %s: %s", staging_root, err)

        return results

    def get_available_sources(self, game_name: str) -> list[dict[str, Any]]:
        """Returns metadata for all discovered log sources for game_name."""
        _, _, sources = self.discovery.discover_logs(game_name, time_window=LogTimeWindow.ALL)
        return sources
