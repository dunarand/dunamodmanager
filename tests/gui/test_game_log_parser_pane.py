"""Tests for GameLogParserPane and sidebar ToolsSection integration."""

from datetime import datetime
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.models.game_logs import (
    CrashSignature,
    DiagnosticSessionReport,
    LogEntry,
    LogLevel,
    LogTimeWindow,
    SuspectMod,
)
from dunamodmanager.gui.library_pane.tools_section import ToolsSection
from dunamodmanager.gui.views.game_log_parser_pane import GameLogParserPane
from tests.logging_helpers import select_log_levels


@pytest.fixture
def sample_entry() -> LogEntry:
    """Fixture providing a sample critical LogEntry with folded traceback."""
    return LogEntry(
        timestamp=datetime(2026, 9, 14, 14, 22, 4),
        raw_timestamp="14:22:04",
        severity=LogLevel.CRITICAL,
        source_file="test_extender.log",
        tag="Crash",
        message="EXCEPTION_ACCESS_VIOLATION at 0x1234",
        traceback_lines=[
            "at Test Engine Extender.dll+0x1000",
            "at TestExtender.dll+0x2000",
        ],
        line_number=42,
    )


def test_game_log_parser_pane_insert_buffer(sample_entry: LogEntry) -> None:
    """Test inserting a LogEntry into the TextBuffer with formatted tags."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    pane = GameLogParserPane(mock_win, mock_mgr)

    pane._insert_entry_into_buffer(sample_entry)
    buf = pane.text_view.get_buffer()
    text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)

    assert "14:22:04" in text
    assert "[CRITICAL]" in text
    assert "[test_extender.log]" in text
    assert "[Crash]" in text
    assert "EXCEPTION_ACCESS_VIOLATION" in text
    assert "at Test Engine Extender.dll+0x1000" in text

    pane.cleanup()


def test_game_log_parser_pane_initialization() -> None:
    """Test GameLogParserPane initial stack states and toolbar widgets."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()

    pane = GameLogParserPane(mock_win, mock_mgr)

    assert pane.stack.get_child_by_name("loading") is not None
    assert pane.stack.get_child_by_name("clean") is not None
    assert pane.stack.get_child_by_name("feed") is not None

    assert pane.filter_bar is not None
    assert pane.time_dropdown is not None
    assert pane.source_dropdown is not None
    assert pane.search_bar is not None

    pane.cleanup()


def test_game_log_parser_pane_render_report_clean() -> None:
    """Test GameLogParserPane transitions to clean status page when no errors exist."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    pane = GameLogParserPane(mock_win, mock_mgr)

    clean_report = DiagnosticSessionReport(
        game_id="Test Game",
        time_window=LogTimeWindow.LATEST_SESSION,
        total_sources=2,
        total_entries=10,
        critical_count=0,
        error_count=0,
        warning_count=0,
        info_count=10,
        debug_count=0,
        entries=[
            LogEntry(
                raw_timestamp="14:20:00",
                severity=LogLevel.INFO,
                message="Loaded clean",
            )
        ],
    )

    pane._render_report(clean_report)
    assert pane.stack.get_visible_child_name() == "clean"
    assert pane.alert_banner_box.get_visible() is False

    pane.cleanup()


def test_game_log_parser_pane_render_report_with_errors_and_alert(
    sample_entry: LogEntry,
) -> None:
    """Test GameLogParserPane renders alert banner and feed rows when errors occur."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    pane = GameLogParserPane(mock_win, mock_mgr)

    error_report = DiagnosticSessionReport(
        game_id="Test Game",
        time_window=LogTimeWindow.LATEST_SESSION,
        total_sources=1,
        total_entries=1,
        critical_count=1,
        error_count=0,
        warning_count=0,
        info_count=0,
        debug_count=0,
        crash_signature=CrashSignature(
            pattern_name="Access Violation (0xC0000005)",
            matched_text="EXCEPTION_ACCESS_VIOLATION",
            source_file="test_extender.log",
            faulting_module="Test Engine Extender.dll",
        ),
        suspect_mods=[
            SuspectMod(
                mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684",
                mod_name="Test Engine Extender",
                faulting_file="Test Engine Extender.dll",
            )
        ],
        entries=[sample_entry],
    )

    pane._render_report(error_report)
    assert pane.stack.get_visible_child_name() == "feed"
    assert pane.alert_banner_box.get_visible() is True

    # Verify banner content is properly rendered (not empty or broken markup)
    card = pane.alert_banner_box.get_first_child()
    assert card is not None
    rows = []
    child = card.get_first_child()
    while child is not None:
        rows.append(child)
        child = child.get_next_sibling()
    assert len(rows) == 2

    # Check crash row label
    crash_lbl = rows[0].get_last_child()
    assert crash_lbl is not None
    assert "Crash Detected" in crash_lbl.get_text()
    assert "Test Engine Extender.dll" in crash_lbl.get_text()

    # Check suspect mod row label
    suspect_lbl = rows[1].get_last_child()
    assert suspect_lbl is not None
    assert "Suspect Mod" in suspect_lbl.get_text()
    assert "Test Engine Extender" in suspect_lbl.get_text()

    pane.cleanup()


def test_game_log_parser_pane_filter_entry(sample_entry: LogEntry) -> None:
    """Test entry filtering against active severity, source, and search terms."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    pane = GameLogParserPane(mock_win, mock_mgr)

    # 1. Active levels match
    select_log_levels(pane.filter_bar, {LogLevel.CRITICAL})
    assert pane._filter_entry(sample_entry) is True

    # Active levels exclude CRITICAL
    select_log_levels(pane.filter_bar, {LogLevel.ERROR})
    assert pane._filter_entry(sample_entry) is False

    # 2. Source matching
    select_log_levels(pane.filter_bar, {LogLevel.CRITICAL})
    pane._selected_source = "test_extender.log"
    assert pane._filter_entry(sample_entry) is True

    pane._selected_source = "framework.log"
    assert pane._filter_entry(sample_entry) is False
    pane._selected_source = ""

    # 3. Search query matching in message and traceback
    pane.search_bar.set_text("access_violation")
    assert pane._filter_entry(sample_entry) is True

    pane.search_bar.set_text("test engine extender")
    assert pane._filter_entry(sample_entry) is True

    pane.search_bar.set_text("nonexistent_term")
    assert pane._filter_entry(sample_entry) is False

    pane.cleanup()


def test_tools_section_log_parser_activation() -> None:
    """Test ToolsSection log parser row is selectable and triggers callback."""
    mock_win = MagicMock()
    mock_win.stack = MagicMock()
    mock_win.game_log_parser_pane = MagicMock()

    triggered = []
    tools = ToolsSection(
        window=mock_win,
        on_open_log_parser=lambda: triggered.append(True),
    )

    assert tools.log_parser_row.get_selectable() is True
    assert getattr(tools.log_parser_row, "target_id", None) == "game_logs"
    cb = getattr(tools.log_parser_row, "_action_cb", None)
    assert cb is not None
    cb()
    assert triggered == [True]


def test_game_log_parser_pagination() -> None:
    """Test that entries >100 display top pager with page navigation and entry selector."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    pane = GameLogParserPane(mock_win, mock_mgr)

    # Generate 250 dummy entries
    entries = [
        LogEntry(
            raw_timestamp="14:00:00",
            severity=LogLevel.INFO,
            message=f"Log record number {i}",
            source_file="test.log",
        )
        for i in range(250)
    ]

    report = DiagnosticSessionReport(
        game_id="Test Game",
        time_window=LogTimeWindow.ALL,
        total_sources=1,
        total_entries=250,
        critical_count=0,
        error_count=0,
        warning_count=0,
        info_count=250,
        debug_count=0,
        entries=entries,
    )

    select_log_levels(pane.filter_bar, {LogLevel.INFO})
    pane._render_report(report)

    # 250 entries with PAGE_SIZE=100 -> 3 pages
    assert pane.top_pager.get_visible() is True
    assert pane.current_page == 1
    assert pane.top_pager._total_pages == 3
    assert pane.top_pager.entry_page.get_text() == "1"

    # Check buffer contains first page entries
    buf = pane.text_view.get_buffer()
    text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)
    assert "Log record number 0" in text
    assert "Log record number 99" in text
    assert "Log record number 100" not in text

    # Navigate to page 2 via _set_page
    pane.top_pager._set_page(2)
    assert pane.current_page == 2
    assert pane.top_pager.entry_page.get_text() == "2"

    text2 = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)
    assert "Log record number 100" in text2
    assert "Log record number 199" in text2
    assert "Log record number 0" not in text2

    # Direct number input in entry_page
    pane.top_pager.entry_page.set_text("3")
    pane.top_pager._on_entry_activate(pane.top_pager.entry_page)
    assert pane.current_page == 3
    assert pane.top_pager.entry_page.get_text() == "3"

    # Invalid input resets
    pane.top_pager.entry_page.set_text("abc")
    pane.top_pager._on_entry_activate(pane.top_pager.entry_page)
    assert pane.top_pager.entry_page.get_text() == "3"

    # Test single page (<=100 entries) still displays top pager with navigation arrows disabled
    single_page_entries = [
        LogEntry(
            raw_timestamp="14:00:00",
            severity=LogLevel.INFO,
            message=f"Log record {i}",
            source_file="test.log",
        )
        for i in range(25)
    ]
    single_report = DiagnosticSessionReport(
        game_id="Test Game",
        time_window=LogTimeWindow.ALL,
        total_sources=1,
        total_entries=25,
        critical_count=0,
        error_count=0,
        warning_count=0,
        info_count=25,
        debug_count=0,
        entries=single_page_entries,
    )
    pane._render_report(single_report)
    assert pane.top_pager.get_visible() is True
    assert pane.top_pager._total_pages == 1
    assert pane.top_pager.btn_first.get_sensitive() is False
    assert pane.top_pager.btn_next.get_sensitive() is False
    assert "25" in pane.top_pager.lbl_summary.get_text()

    pane.cleanup()


def test_game_log_parser_on_game_selected_visibility() -> None:
    """Test that _on_game_selected only starts load_logs if game_logs is currently visible."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    mock_win.stack.get_visible_child_name.return_value = "list"
    pane = GameLogParserPane(mock_win, mock_mgr)

    pane.load_logs = MagicMock()
    pane._on_game_selected()
    pane.load_logs.assert_not_called()

    mock_win.stack.get_visible_child_name.return_value = "game_logs"
    pane._on_game_selected()
    pane.load_logs.assert_called_once()

    pane.cleanup()


def test_game_log_parser_pane_unsupported_game() -> None:
    """Test GameLogParserPane shows unsupported page when game has no log directories configured."""
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.registry import plugin_registry

    mock_win = MagicMock()
    mock_mgr = MagicMock()

    unsupported_plugin = BaseGamePlugin(
        game_id="no_logs_game",
        domain_name="no_logs_game",
        display_name="No Logs Game",
        game_log_dirs=[],
        mod_log_dirs=[],
    )
    plugin_registry.register(unsupported_plugin)

    pane = GameLogParserPane(mock_win, mock_mgr)
    pane._get_active_game_id = MagicMock(return_value="no_logs_game")
    pane.load_logs()

    assert pane.stack.get_visible_child_name() == "unsupported"
    assert pane.btn_refresh.get_sensitive() is False

    pane.cleanup()


def test_reset_releases_entries_without_mutating_report(sample_entry):
    report = DiagnosticSessionReport(game_id="test_game", entries=[sample_entry])
    pane = GameLogParserPane(MagicMock(), MagicMock())
    try:
        pane._render_report(report)
        pane.reset_view_state()
        assert report.entries == [sample_entry]
        assert pane.current_report is None
        assert pane._all_entries == []
        buf = pane.text_view.get_buffer()
        assert buf.get_char_count() == 0
    finally:
        pane.cleanup()


@pytest.mark.parametrize("boundary", ["switch", "unsupported", "cleanup"])
def test_late_log_results_cannot_replace_newer_context(monkeypatch, sample_entry, boundary):
    from types import SimpleNamespace

    from dunamodmanager.core.plugins.registry import plugin_registry
    from dunamodmanager.gui.views import game_log_parser_pane as module

    jobs = []
    monkeypatch.setattr(
        module,
        "run_in_background",
        lambda task, on_success=None, on_error=None: jobs.append((task, on_success, on_error)),
    )
    monkeypatch.setattr(
        plugin_registry,
        "find_plugin",
        lambda _: SimpleNamespace(game_log_dirs=["logs"], mod_log_dirs=[]),
    )
    manager = MagicMock()
    pane = GameLogParserPane(MagicMock(), manager)
    report = DiagnosticSessionReport(game_id="test_game", entries=[sample_entry], critical_count=1)
    try:
        pane.load_logs(force_refresh=True)
        assert len(jobs) == 1
        if boundary == "cleanup":
            pane.cleanup()
        elif boundary == "switch":
            pane.reset_view_state()
        else:
            monkeypatch.setattr(plugin_registry, "find_plugin", lambda _: None)
            pane.load_logs()
        jobs[0][1](report)
        jobs[0][2](PermissionError("old request denied"))
        assert pane.current_report is None
        assert pane.text_view.get_buffer().get_char_count() == 0
        if boundary == "unsupported":
            assert pane.stack.get_visible_child_name() == "unsupported"
    finally:
        pane.cleanup()


def test_game_log_parser_pane_error_state_and_retry(monkeypatch) -> None:
    """Worker errors switch to the error status page instead of clean and allow retrying."""
    from types import SimpleNamespace

    from gi.repository import Gtk, Pango

    from dunamodmanager.core.plugins.registry import plugin_registry
    from dunamodmanager.gui.views import game_log_parser_pane as module
    from tests.async_helpers import find_widgets

    jobs = []
    monkeypatch.setattr(
        module,
        "run_in_background",
        lambda task, on_success=None, on_error=None: jobs.append((task, on_success, on_error)),
    )
    monkeypatch.setattr(
        plugin_registry,
        "find_plugin",
        lambda _: SimpleNamespace(game_log_dirs=["logs"], mod_log_dirs=[]),
    )
    pane = GameLogParserPane(MagicMock(), MagicMock())
    try:
        pane.load_logs(force_refresh=True)
        assert len(jobs) == 1
        jobs[0][2](RuntimeError("Logs & Crash <parser> failure"))
        assert pane.stack.get_visible_child_name() == "error"
        assert pane.btn_refresh.get_sensitive() is True
        desc = pane.error_status.get_description() or ""
        assert Pango.parse_markup(desc, -1, "\x00")
        rendered_labels = [lbl.get_text() for lbl in find_widgets(pane.error_status, Gtk.Label)]
        assert any("Logs & Crash <parser> failure" in text for text in rendered_labels)

        retry_btn = pane.error_status.get_child()
        assert retry_btn is not None
        retry_btn.emit("clicked")
        assert len(jobs) == 2
        assert pane.stack.get_visible_child_name() == "loading"
    finally:
        pane.cleanup()


def test_game_log_parser_pane_warning_tag_adapts_to_style_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Warning and log tags meet WCAG AA contrast in Light, Dark, and High-Contrast schemes."""
    from gi.repository import Adw, Gdk

    from tests.gui.theme_helpers import hex_to_rgb as _hex_to_rgb
    from tests.gui.theme_helpers import wcag_contrast as _wcag_contrast

    Adw.init()
    sm = Adw.StyleManager.get_default()
    original_scheme = sm.get_color_scheme()
    fake_hc = {"value": False}
    monkeypatch.setattr(sm, "get_high_contrast", lambda: fake_hc["value"])

    pane = GameLogParserPane(MagicMock(), MagicMock())
    try:
        tag_table = pane.text_view.get_buffer().get_tag_table()
        warn_tag = tag_table.lookup("level_warning")
        assert warn_tag is not None

        sm.set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
        light_rgba: Gdk.RGBA = warn_tag.get_property("foreground-rgba")
        assert (
            _wcag_contrast(
                (light_rgba.red, light_rgba.green, light_rgba.blue),
                _hex_to_rgb("#ffffff"),
            )
            >= 4.5
        )

        sm.set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        dark_rgba: Gdk.RGBA = warn_tag.get_property("foreground-rgba")
        assert (
            _wcag_contrast(
                (dark_rgba.red, dark_rgba.green, dark_rgba.blue),
                _hex_to_rgb("#242424"),
            )
            >= 4.5
        )
        assert (light_rgba.red, light_rgba.green, light_rgba.blue) != (
            dark_rgba.red,
            dark_rgba.green,
            dark_rgba.blue,
        )

        fake_hc["value"] = True
        sm.notify("high-contrast")
        hc_rgba: Gdk.RGBA = warn_tag.get_property("foreground-rgba")
        assert (
            _wcag_contrast(
                (hc_rgba.red, hc_rgba.green, hc_rgba.blue),
                _hex_to_rgb("#242424"),
            )
            >= 7.0
        )
    finally:
        pane.cleanup()
        sm.set_color_scheme(original_scheme)


def test_log_folder_resolution_runs_off_main_and_rejects_late_delivery(monkeypatch, tmp_path):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path

    from dunamodmanager.gui.views import game_log_parser_pane as module
    from tests.async_helpers import find_widgets

    jobs = []
    monkeypatch.setattr(
        module,
        "run_in_background",
        lambda task, on_success=None, on_error=None: jobs.append((task, on_success, on_error)),
    )
    pane = GameLogParserPane(MagicMock(), MagicMock())
    original = Path.is_dir
    main_thread = threading.get_ident()

    def off_main(path):
        assert threading.get_ident() != main_thread
        return original(path)

    monkeypatch.setattr(Path, "is_dir", off_main)
    try:
        pane._update_folder_popover([{"path": tmp_path, "category": "test"}])
        with ThreadPoolExecutor(max_workers=1) as pool:
            entries = pool.submit(jobs[0][0]).result(timeout=5)
        jobs[0][1](entries)
        buttons = find_widgets(pane._folder_popover.get_child(), module.Gtk.Button)
        assert len(buttons) == 1
        opened = []
        monkeypatch.setattr(module, "open_path", opened.append)
        buttons[0].emit("clicked")
        assert opened == [tmp_path]
        pane.reset_view_state()
        child = pane._folder_popover.get_child()
        jobs[0][1]([])
        assert pane._folder_popover.get_child() is child
    finally:
        pane.cleanup()


def test_switching_time_window_loads_matching_cached_report(monkeypatch) -> None:
    manager = MagicMock()
    pane = GameLogParserPane(MagicMock(), manager)
    plugin = MagicMock(game_log_dirs=["logs"], mod_log_dirs=[])
    monkeypatch.setattr(
        "dunamodmanager.core.plugins.registry.plugin_registry.find_plugin", lambda _: plugin
    )
    monkeypatch.setattr(pane, "_get_active_game_id", lambda: "test_game")
    rendered = []
    monkeypatch.setattr(
        pane, "_render_report", lambda report, retain_page=False: rendered.append(report)
    )
    first, second = MagicMock(), MagicMock()
    manager.get_cached_game_logs.side_effect = [first, second]
    try:
        pane.load_logs()
        pane.current_report = first
        pane.time_dropdown.set_selected(1)
        assert rendered == [first, second]
        assert (
            manager.get_cached_game_logs.call_args.kwargs["time_window"] == LogTimeWindow.LAST_15M
        )
    finally:
        pane.cleanup()
