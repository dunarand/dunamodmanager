"""Tests for game log parser engine, discovery service, and diagnostic correlation."""

import errno
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.models.game_logs import (
    LogLevel,
    LogTimeWindow,
)
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.services.game_launcher_service import GameLauncherService
from dunamodmanager.core.services.logging.diagnostic import LogDiagnosticService
from dunamodmanager.core.services.logging.discovery import LogDiscoveryService
from dunamodmanager.core.services.logging.parser import MAX_LOG_BYTES_PER_FILE, LogParserEngine


def test_log_parser_engine_severities_and_timestamps(tmp_path: Path) -> None:
    """Test parsing varied engine and mod framework logs with severity and timestamps."""
    log_content = (
        "[2026-09-14 14:21:58.100] [CoreFramework] [info] Initializing CoreFramework v1\n"
        "[2026-09-14 14:21:59.200] [warn] Deprecated function called in script\n"
        "[2026-09-14 14:22:01.300] [AssetLibrary] [error] Plugin 'AssetLibrary.dll' failed\n"
        "[2026-09-14 14:22:04.400] [CRITICAL] Access violation at 0x00007FF612345678\n"
        "[14:22:05.500] [DEBUG] Garbage collection executed\n"
    )
    log_file = tmp_path / "test_engine.log"
    log_file.write_text(log_content, encoding="utf-8")

    engine = LogParserEngine()
    entries = engine.parse_file(log_file)

    assert len(entries) == 5

    # Entry 1: CoreFramework Info
    assert entries[0].severity == LogLevel.INFO
    assert entries[0].tag == "CoreFramework"
    assert "Initializing CoreFramework" in entries[0].message
    assert entries[0].timestamp is not None
    assert entries[0].timestamp.hour == 14
    assert entries[0].timestamp.minute == 21

    # Entry 2: Warning
    assert entries[1].severity == LogLevel.WARNING
    assert "Deprecated function" in entries[1].message

    # Entry 3: AssetLibrary Error
    assert entries[2].severity == LogLevel.ERROR
    assert entries[2].tag == "AssetLibrary"
    assert "Plugin 'AssetLibrary.dll' failed" in entries[2].message

    # Entry 4: Critical Access Violation
    assert entries[3].severity == LogLevel.CRITICAL
    assert "Access violation" in entries[3].message

    # Entry 5: Time-only Debug
    assert entries[4].severity == LogLevel.DEBUG
    assert "Garbage collection" in entries[4].message


def test_log_parser_engine_pid_and_timezone_error_log(tmp_path: Path) -> None:
    """Test log entries with timezone and bracketed PID followed by explicit ERROR:."""
    line = (
        "[2026-09-15 05:00:31 UTC+03:00] [552] ERROR: "
        "GetVariant -> setting 'lighting.interior.brightnessMode' does not exist\n"
    )
    log_file = tmp_path / "game_error.log"
    log_file.write_text(line, encoding="utf-8")

    engine = LogParserEngine()
    entries = engine.parse_file(log_file)

    assert len(entries) == 1
    entry = entries[0]
    assert entry.severity == LogLevel.ERROR
    assert entry.tag == "552"
    assert "setting 'lighting.interior.brightnessMode' does not exist" in entry.message
    expected_local = (
        datetime(2026, 9, 15, 5, 0, 31, tzinfo=timezone(timedelta(hours=3)))
        .astimezone()
        .replace(tzinfo=None)
    )
    assert entry.timestamp is not None
    assert entry.timestamp.tzinfo is None
    assert entry.timestamp == expected_local


def test_log_parser_engine_compiler_tool_timestamps_and_severity(tmp_path: Path) -> None:
    """Test parsing CompilerTool combined LEVEL - RFC 2822 TIMESTAMP logs and compilation errors."""
    log_content = (
        "[INFO - Tue, 15 Sep 2026 02:08:49 +0300] CompilerTool compiler initialized\n"
        "[WARN - Tue, 15 Sep 2026 02:08:50 +0300] Deprecated method used in mod script\n"
        "[ERROR - Tue, 15 Sep 2026 02:08:51 +0300] "
        "CompilerTool compilation failed: unresolved type\n"
        "[ERROR - Tue, 15 Sep 2026 02:08:52 +0300] [CompilerTool] "
        "At mods/scripts/sample.lua:42: no function named 'DoFoo'\n"
    )
    log_file = tmp_path / "compiler_tool.log"
    log_file.write_text(log_content, encoding="utf-8")

    engine = LogParserEngine()
    entries = engine.parse_file(log_file)

    assert len(entries) == 4

    expected_entry0 = (
        datetime(2026, 9, 15, 2, 8, 49, tzinfo=timezone(timedelta(hours=3)))
        .astimezone()
        .replace(tzinfo=None)
    )
    # Entry 0: Info
    assert entries[0].severity == LogLevel.INFO
    assert entries[0].timestamp is not None
    assert entries[0].timestamp == expected_entry0
    assert "CompilerTool compiler initialized" in entries[0].message
    assert entries[0].tag is None

    # Entry 1: Warning
    assert entries[1].severity == LogLevel.WARNING
    assert entries[1].timestamp is not None
    assert entries[1].timestamp.second == 50
    assert "Deprecated method" in entries[1].message

    # Entry 2: Error (compilation failed)
    assert entries[2].severity == LogLevel.ERROR
    assert entries[2].timestamp is not None
    assert entries[2].timestamp.second == 51
    assert "compilation failed: unresolved type" in entries[2].message

    # Entry 3: Error with tag
    assert entries[3].severity == LogLevel.ERROR
    assert entries[3].tag == "CompilerTool"
    assert "no function named 'DoFoo'" in entries[3].message


@pytest.mark.parametrize(
    "line",
    [
        "REDScript compilation has failed",
        "[Framework] [warning] scc invocation failed with an error: "
        "REDScript compilation has failed",
    ],
)
def test_log_diagnostic_recognizes_reported_script_compilation_failure(
    tmp_path: Path, line: str
) -> None:
    log = tmp_path / "framework.log"
    log.write_text(f"[warning] Access violation example\n{line}\n", encoding="utf-8")
    diagnostic = LogDiagnosticService()

    signature = diagnostic.detect_crash_signature(diagnostic.parser.parse_file(log))

    assert signature is not None
    assert signature.pattern_name == "REDscript Compilation Failure"
    assert signature.matched_text == "REDScript compilation has failed"


def test_log_parser_engine_traceback_folding(tmp_path: Path) -> None:
    """Test folding multi-line call stacks into parent LogEntry.traceback_lines."""
    log_content = (
        "[2026-09-14 14:22:04.000] [CRITICAL] Unhandled exception occurred\n"
        "    at Game::ScriptExecution::Run(ScriptContext* ctx) in scripts.cpp:line 142\n"
        "    at 0x00007FF612345678 AssetLibrary.dll+0x0001234\n"
        "    Frame #2: CoreEngine::Update()\n"
        "[2026-09-14 14:22:05.000] [INFO] Shutdown started\n"
    )
    log_file = tmp_path / "crash_traceback.log"
    log_file.write_text(log_content, encoding="utf-8")

    engine = LogParserEngine()
    entries = engine.parse_file(log_file)

    assert len(entries) == 2

    # First entry has 3 folded traceback frames
    crit_entry = entries[0]
    assert crit_entry.severity == LogLevel.CRITICAL
    assert crit_entry.has_traceback is True
    assert len(crit_entry.traceback_lines) == 3
    assert "AssetLibrary.dll" in crit_entry.full_traceback_text
    assert "scripts.cpp:line 142" in crit_entry.traceback_lines[0]

    # Second entry is clean
    assert entries[1].severity == LogLevel.INFO
    assert entries[1].has_traceback is False


def test_log_parser_engine_json_crash_log(tmp_path: Path) -> None:
    """Test parsing structured JSON crash dump files like CrashInfo.json."""
    crash_data = {
        "CrashInfo": {
            "Reason": "EXCEPTION_ACCESS_VIOLATION (0xC0000005)",
            "ModuleName": "TestGame.exe",
            "Callstack": [
                "TestGame.exe+0x1A2B3C",
                "AssetLibrary.dll+0x4D5E6F",
                "KERNEL32.DLL+0x1234",
            ],
        }
    }
    json_file = tmp_path / "CrashInfo.json"
    json_file.write_text(json.dumps(crash_data), encoding="utf-8")

    engine = LogParserEngine()
    entries = engine.parse_file(json_file)

    assert len(entries) == 1
    crash_entry = entries[0]
    assert crash_entry.severity == LogLevel.CRITICAL
    assert "EXCEPTION_ACCESS_VIOLATION" in crash_entry.message
    assert crash_entry.tag == "Crash (TestGame.exe)"
    assert len(crash_entry.traceback_lines) == 3
    assert "AssetLibrary.dll" in crash_entry.full_traceback_text


def test_log_discovery_service_time_window_filtering(tmp_path: Path) -> None:
    """Test log discovery mtime calculation and filtering."""
    now = datetime(2026, 9, 14, 15, 0, 0)

    # Create dummy logs with different ages
    log_dir = tmp_path / "logs"
    log_dir.mkdir()

    recent_log = log_dir / "recent.log"
    recent_log.write_text("recent", encoding="utf-8")

    # 10 minutes ago
    ts_10m = (now - timedelta(minutes=10)).timestamp()
    os.utime(recent_log, (ts_10m, ts_10m))

    old_log = log_dir / "old.log"
    old_log.write_text("old", encoding="utf-8")
    # 5 hours ago
    ts_5h = (now - timedelta(hours=5)).timestamp()
    os.utime(old_log, (ts_5h, ts_5h))

    discovery = LogDiscoveryService()

    # 15m window -> only recent_log
    cutoff_15m = discovery.calculate_cutoff(LogTimeWindow.LAST_15M, [recent_log, old_log], now=now)
    assert cutoff_15m is not None
    assert datetime.fromtimestamp(recent_log.stat().st_mtime) >= cutoff_15m
    assert datetime.fromtimestamp(old_log.stat().st_mtime) < cutoff_15m

    # All window -> None cutoff
    cutoff_all = discovery.calculate_cutoff(LogTimeWindow.ALL, [recent_log, old_log], now=now)
    assert cutoff_all is None

    # Latest session with clustering: clusters within 2 hours of newest file (ts_10m - 2h)
    cutoff_cluster = discovery.calculate_cutoff(
        LogTimeWindow.LATEST_SESSION, [recent_log, old_log], last_launch_time=None
    )
    assert cutoff_cluster is not None
    assert datetime.fromtimestamp(recent_log.stat().st_mtime) >= cutoff_cluster
    assert datetime.fromtimestamp(old_log.stat().st_mtime) < cutoff_cluster


def test_log_diagnostic_service_crash_signatures_and_correlation(
    tmp_path: Path, monkeypatch
) -> None:
    """Test crash signature detection and faulting mod correlation with staged manifests."""
    # Setup mock staging directory with deployed mod
    staging_root = tmp_path / "staging" / "Test Game"
    staging_root.mkdir(parents=True)
    mod_dir = staging_root / "mod_123"
    mod_dir.mkdir()

    manifest_data = {
        "mod_uid": "00000000-0000-4000-8000-000000000123",
        "file_name": "AssetLibrary Mod",
        "deployed_files": [
            {"rel_path": "mods/plugins/AssetLibrary/AssetLibrary.dll", "strategy": "symlink"}
        ],
    }
    (mod_dir / ".dmm_manifest.json").write_text(json.dumps(manifest_data), encoding="utf-8")
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _: staging_root)

    # Create log files
    log_dir = tmp_path / "gamelogs"
    log_dir.mkdir()
    log_file = log_dir / "framework.log"
    log_file.write_text(
        "[2026-09-14 14:22:04.000] [CRITICAL] EXCEPTION_ACCESS_VIOLATION (0xC0000005) at 0x1234\n"
        "    Fault in module AssetLibrary.dll\n",
        encoding="utf-8",
    )

    mock_plugin = BaseGamePlugin(
        game_id="Test Game",
        domain_name="test_game",
        display_name="Test Game",
        game_log_dirs=[str(log_dir)],
        mod_log_dirs=[],
    )

    discovery = LogDiscoveryService()
    monkeypatch.setattr(discovery, "get_plugin", lambda _: mock_plugin)

    diagnostic = LogDiagnosticService(discovery_service=discovery)
    report = diagnostic.analyze_session("Test Game", time_window=LogTimeWindow.ALL)

    assert report.total_entries == 1
    assert report.critical_count == 1
    assert report.error_count == 0

    # Verify Crash Signature
    assert report.crash_signature is not None
    assert "Access Violation" in report.crash_signature.pattern_name
    assert report.crash_signature.faulting_module == "AssetLibrary.dll"

    # Verify Suspect Mod Correlation
    assert len(report.suspect_mods) == 1
    suspect = report.suspect_mods[0]
    assert suspect.mod_uid == "00000000-0000-4000-8000-000000000123"
    assert suspect.mod_name == "AssetLibrary Mod"
    assert suspect.faulting_file == "assetlibrary.dll"
    assert suspect.confidence == "exact_filename"


def test_game_launcher_service_last_launch_tracking() -> None:
    """Test GameLauncherService recording and querying last launch timestamp."""
    launcher = GameLauncherService()
    assert launcher.get_last_launch_time("Test Game") is None

    launcher._last_launch_times["Test Game"] = datetime(2026, 9, 14, 12, 0, 0)
    assert launcher.get_last_launch_time("Test Game") == datetime(2026, 9, 14, 12, 0, 0)


def test_mod_manager_analyze_game_logs_facade(monkeypatch) -> None:
    """Test ModManager facade wiring to LogDiagnosticService."""
    from dunamodmanager.core.manager import ModManager

    mock_db = MagicMock()
    with ModManager(db=mock_db) as manager:
        mock_report = MagicMock()
        monkeypatch.setattr(
            manager.log_diagnostic_service,
            "analyze_session",
            lambda **kwargs: mock_report,
        )
        monkeypatch.setattr(
            manager.log_diagnostic_service,
            "get_available_sources",
            lambda game_name: [{"name": "test.log", "exists": True}],
        )

        report = manager.analyze_game_logs("Test Game")
        assert report is mock_report

        sources = manager.get_game_log_sources("Test Game")
        assert len(sources) == 1
        assert sources[0]["name"] == "test.log"


def test_log_parser_engine_ignores_non_crash_json(tmp_path: Path) -> None:
    """Test that arbitrary configuration JSONs are not falsely parsed as crashes."""
    config_data = {
        "Resolution": {"Width": 1920, "Height": 1080},
        "Graphics": {"Quality": "Ultra"},
    }
    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps(config_data), encoding="utf-8")

    engine = LogParserEngine()
    entries = engine.parse_file(config_file)
    assert len(entries) == 0


def test_log_diagnostic_caching_and_progress(tmp_path: Path, monkeypatch) -> None:
    """Test caching, progress reporting callback, and memory trimming in diagnostic service."""
    log_dir = tmp_path / "gamelogs"
    log_dir.mkdir()
    log1 = log_dir / "engine.log"
    log1.write_text("[2026-09-14 14:00:00.000] [INFO] Engine ready\n", encoding="utf-8")
    log2 = log_dir / "mod.log"
    log2.write_text("[2026-09-14 14:01:00.000] [WARN] Mod warning\n", encoding="utf-8")

    mock_plugin = BaseGamePlugin(
        game_id="Test Game",
        domain_name="test_game",
        display_name="Test Game",
        game_log_dirs=[str(log_dir)],
        mod_log_dirs=[],
    )

    discovery = LogDiscoveryService()
    monkeypatch.setattr(discovery, "get_plugin", lambda _: mock_plugin)

    diagnostic = LogDiagnosticService(discovery_service=discovery)

    progress_calls = []

    def _on_progress(cur: int, tot: int, name: str) -> None:
        progress_calls.append((cur, tot, name))

    report1 = diagnostic.analyze_session(
        "Test Game",
        time_window=LogTimeWindow.ALL,
        progress_cb=_on_progress,
    )
    assert report1.total_sources == 2
    assert len(progress_calls) == 2

    # Cached call
    cached = diagnostic.get_cached_report("Test Game", LogTimeWindow.ALL)
    assert cached is report1

    report2 = diagnostic.analyze_session(
        "Test Game",
        time_window=LogTimeWindow.ALL,
    )
    assert report2 is report1

    # Invalidate / Trim
    diagnostic.trim_memory()
    assert diagnostic.get_cached_report("Test Game", LogTimeWindow.ALL) is None


@pytest.fixture
def unreadable_log(tmp_path, monkeypatch):
    log = tmp_path / "denied.log"
    log.write_text("[ERROR] unreadable entry\n")
    original_open = os.open

    def deny_log(path, *args, **kwargs):
        if path == log:
            raise PermissionError(errno.EACCES, "log unreadable", path)
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", deny_log)
    return log


def test_log_parser_handles_permission_failure(unreadable_log, caplog):
    parser = LogParserEngine()
    assert parser.parse_file(unreadable_log) == []
    assert "log unreadable" in caplog.text
    with pytest.raises(PermissionError) as failure:
        parser.parse_file(unreadable_log, strict=True)
    assert failure.value.errno == errno.EACCES


def test_log_parser_replaces_invalid_utf8_and_keeps_later_entries(tmp_path):
    log = tmp_path / "binary.log"
    log.write_bytes(b"[WARN] bad \xff\xfe bytes\n[INFO] still readable\n")

    entries = LogParserEngine().parse_file(log, strict=True)

    assert [(entry.severity, entry.message) for entry in entries] == [
        (LogLevel.WARNING, "bad \ufffd\ufffd bytes"),
        (LogLevel.INFO, "still readable"),
    ]


def test_log_parser_skips_corrupt_crash_json_in_best_effort_mode(tmp_path):
    log = tmp_path / "crash.json"
    log.write_bytes(b'{"CrashInfo":{"Reason":"Unhandled exception"')

    parser = LogParserEngine()
    assert parser.parse_file(log) == []
    with pytest.raises(json.JSONDecodeError):
        parser.parse_file(log, strict=True)


def test_log_parser_bounds_oversized_text_to_complete_tail_lines(tmp_path):
    log = tmp_path / "large.log"
    log.write_bytes(
        b"[ERROR] old entry\n" + b"x" * MAX_LOG_BYTES_PER_FILE + b"\n[WARN] current entry\n"
    )
    limits = {}
    entries = LogParserEngine().parse_file(log, strict=True, limits=limits)

    assert [(entry.message, entry.line_number) for entry in entries] == [("current entry", 1)]
    assert limits["byte_truncated"] is True
    assert limits["line_numbers_relative_to_tail"] is True


def test_log_parser_rejects_oversized_crash_json(tmp_path):
    log = tmp_path / "huge.json"
    log.write_text('{"CrashReason":"Unhandled exception"}' + " " * MAX_LOG_BYTES_PER_FILE)
    parser = LogParserEngine()
    limits = {}

    assert parser.parse_file(log, limits=limits) == []
    assert limits["byte_truncated"] is True
    with pytest.raises(ValueError, match="oversized JSON log"):
        parser.parse_file(log, strict=True)


def test_diagnostics_continues_when_a_discovered_log_cannot_be_read(
    tmp_path, unreadable_log, test_plugin, caplog
):
    readable = tmp_path / "survives.log"
    readable.write_bytes(b"[WARN] readable \xff\n")
    corrupt = tmp_path / "crash.json"
    corrupt.write_text('{"CrashInfo":')
    oversized = tmp_path / "large.log"
    oversized.write_bytes(b"x" * MAX_LOG_BYTES_PER_FILE + b"\n[INFO] retained tail\n")
    test_plugin.game_log_dirs = [str(p) for p in (unreadable_log, readable, corrupt, oversized)]
    progress = MagicMock()

    report = LogDiagnosticService().analyze_session(
        test_plugin.game_id, time_window=LogTimeWindow.ALL, progress_cb=progress
    )

    assert report.total_sources == 4
    assert report.total_entries == 2
    assert {entry.message for entry in report.entries} == {"readable \ufffd", "retained tail"}
    assert report.warning_count == report.info_count == 1
    assert report.crash_signature is None
    assert "log unreadable" in caplog.text
    assert {args[2] for args, _ in progress.call_args_list} == {
        unreadable_log.name,
        readable.name,
        corrupt.name,
        oversized.name,
    }
