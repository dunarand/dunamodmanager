"""Unit tests for shared logging components and upgraded LogsPane."""

from pathlib import Path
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
from dunamodmanager.gui.components.logging.export_util import LogExportUtil
from dunamodmanager.gui.components.logging.level_filter_bar import LogLevelFilterBar
from dunamodmanager.gui.components.logging.search_bar import LogSearchBar
from dunamodmanager.gui.logs_pane import LogsPane
from tests.async_helpers import wait_until
from tests.logging_helpers import level_button, select_log_levels


def test_log_level_filter_bar() -> None:
    """A severity toggle emits the updated selection and keeps the live counts."""
    changed_records: list[set[LogLevel]] = []

    bar = LogLevelFilterBar(
        default_levels={LogLevel.CRITICAL, LogLevel.ERROR},
        on_filter_changed=lambda levels: changed_records.append(levels),
    )

    active = bar.get_active_levels()
    assert active == {LogLevel.CRITICAL, LogLevel.ERROR}

    level_button(bar, LogLevel.WARNING).set_active(True)
    assert bar.get_active_levels() == {LogLevel.CRITICAL, LogLevel.ERROR, LogLevel.WARNING}
    assert changed_records == [{LogLevel.CRITICAL, LogLevel.ERROR, LogLevel.WARNING}]

    # Count updates
    bar.set_counts({LogLevel.CRITICAL: 5, LogLevel.ERROR: 0, "WARNING": 12})
    assert bar._count_labels[LogLevel.CRITICAL].get_text() == "5"
    assert bar._count_labels[LogLevel.CRITICAL].get_visible() is True
    assert bar._count_labels[LogLevel.ERROR].get_visible() is False
    assert bar._count_labels[LogLevel.WARNING].get_text() == "12"


def test_log_search_bar() -> None:
    """Test LogSearchBar text getting/setting and match counter label."""
    search_bar = LogSearchBar(placeholder="Test placeholder")
    assert search_bar.get_text() == ""
    assert search_bar.match_label.get_visible() is False

    search_bar.set_text("test query")
    assert search_bar.get_text() == "test query"

    search_bar.set_match_count(42)
    assert search_bar.match_label.get_text() == "42 matches"
    assert search_bar.match_label.get_visible() is True

    search_bar.set_match_count(1)
    assert search_bar.match_label.get_text() == "1 match"

    search_bar.set_match_count(None)
    assert search_bar.match_label.get_visible() is False

    search_bar.cleanup()


def test_log_export_util_anonymize_text(monkeypatch) -> None:
    """Test LogExportUtil path and username sanitization."""
    monkeypatch.setattr(Path, "home", lambda: Path("/home/testuser"))
    monkeypatch.setenv("USER", "testuser")

    raw_text = (
        "Error in /home/testuser/.local/share/game/file.log\n"
        "Crash at C:\\Users\\testuser\\AppData\\Local\\game\n"
    )
    sanitized = LogExportUtil.anonymize_text(raw_text)

    assert "/home/testuser" not in sanitized
    assert "~/.local/share" in sanitized
    assert "C:/users/<user>" in sanitized
    assert "testuser" not in sanitized


def test_log_exports_and_clipboard_redact_untrusted_messages(monkeypatch) -> None:
    jwt_token = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyXzEifQ.sig_JWT_GUI_MARKER"
    raw = (
        "GET /callback?code=CALLBACK_MARKER HTTP 400 "
        "https://assets.example/file?sig=EXPORT_MARKER "
        'github_token="ghp_GUI_MARKER_1" oauth_access_token=OAT_GUI_MARKER '
        "oauth_refresh_token: ORT_GUI_MARKER nexus_api_key=NAK_GUI_MARKER "
        f"github_pat_GUI_MARKER {jwt_token} Bearer BEARER_GUI_MARKER "
        "status_code=400"
    )
    report = LogExportUtil.format_app_logs_report([raw])
    clipboard = MagicMock()
    display = MagicMock()
    display.get_clipboard.return_value = clipboard
    monkeypatch.setattr(
        "dunamodmanager.gui.components.logging.export_util.Gdk.Display.get_default", lambda: display
    )
    assert LogExportUtil.copy_to_clipboard(raw)
    for output in (report, clipboard.set.call_args.args[0]):
        for marker in (
            "CALLBACK_MARKER",
            "EXPORT_MARKER",
            "ghp_GUI_MARKER_1",
            "OAT_GUI_MARKER",
            "ORT_GUI_MARKER",
            "NAK_GUI_MARKER",
            "github_pat_GUI_MARKER",
            "sig_JWT_GUI_MARKER",
            "BEARER_GUI_MARKER",
        ):
            assert marker not in output
        assert "assets.example" in output and "400" in output
        assert "status_code=400" in output


def test_log_export_util_format_game_diagnostic_report() -> None:
    """Test formatting DiagnosticSessionReport into sanitized Markdown."""
    entry = LogEntry(
        raw_timestamp="2026-09-14 14:22:04",
        severity=LogLevel.CRITICAL,
        tag="Crash",
        message="EXCEPTION_ACCESS_VIOLATION at 0x1234 https://assets.example/file?sig=GAME_MARKER",
        traceback_lines=["at Test Engine Extender.dll+0x1000", "GET /callback?code=TRACE_MARKER"],
        source_file="test_extender.log",
    )
    report = DiagnosticSessionReport(
        game_id="Test Game",
        time_window=LogTimeWindow.LATEST_SESSION,
        total_sources=3,
        total_entries=1,
        critical_count=1,
        error_count=0,
        warning_count=0,
        info_count=0,
        debug_count=0,
        crash_signature=CrashSignature(
            pattern_name="Access Violation",
            matched_text="0xC0000005",
            source_file="test_extender.log",
            faulting_module="Test Engine Extender.dll",
        ),
        suspect_mods=[
            SuspectMod(
                mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684",
                mod_name="Test Engine Extender",
                faulting_file="Test Engine Extender.dll",
                confidence="exact_filename",
                details="Referenced in crash stack",
            )
        ],
        entries=[entry],
    )

    markdown = LogExportUtil.format_game_diagnostic_report(report, app_version="1.2.0")
    assert "# Diagnostic Report — Test Game" in markdown
    assert "Test Engine Extender.dll" in markdown
    assert "Access Violation" in markdown
    assert "EXCEPTION_ACCESS_VIOLATION" in markdown
    assert "GAME_MARKER" not in markdown and "TRACE_MARKER" not in markdown
    assert "assets.example" in markdown and "/callback" in markdown


def test_logs_pane_filtering_and_export(monkeypatch) -> None:
    """Test LogsPane integrated filtering, search, and export capabilities."""
    pane = LogsPane()

    # Append mixed log messages
    pane._append_log("[INFO] System initialized successfully")
    pane._append_log("[WARNING] Deprecated API call in module X")
    pane._append_log("[ERROR] Connection to server failed (HTTP 500)")
    pane._append_log("[DEBUG] Cache hit for key 123")

    assert len(pane._raw_lines) == 4
    assert pane._counts[LogLevel.INFO] == 1
    assert pane._counts[LogLevel.WARNING] == 1
    assert pane._counts[LogLevel.ERROR] == 1
    assert pane._counts[LogLevel.DEBUG] == 1

    # Filter to only ERROR
    select_log_levels(pane.filter_bar, {LogLevel.ERROR})
    buf = pane.text_view.get_buffer()
    text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)
    assert text.split(maxsplit=1)[0] == "[ERROR]"
    assert "Connection to server failed" in text
    assert "System initialized" not in text

    # Filter by search
    select_log_levels(pane.filter_bar, {LogLevel.INFO, LogLevel.ERROR, LogLevel.WARNING})
    pane.search_bar.set_text("Deprecated")
    pane._on_search_changed("Deprecated")
    text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)
    assert "Deprecated API call" in text
    assert "Connection to server failed" not in text

    # Test export button
    monkeypatch.setattr(LogExportUtil, "copy_to_clipboard", lambda txt: True)

    pane.on_export_clicked(pane.btn_export)
    assert pane.btn_export.get_tooltip_text() == "Copied!"
    pane.cleanup()

    pane.cleanup()


def test_logs_pane_wrap_toggle_and_formatting() -> None:
    """Test LogsPane toolbar wrap button and formatted tags."""
    from gi.repository import Gtk  # type: ignore

    from dunamodmanager.core.config import config

    pane = LogsPane()
    assert hasattr(pane, "btn_wrap")

    # Wrap toggle button
    pane.btn_wrap.set_active(False)
    assert config.log_soft_wrap is False
    assert pane.text_view.get_wrap_mode() == Gtk.WrapMode.NONE

    pane.btn_wrap.set_active(True)
    assert config.log_soft_wrap is True
    assert pane.text_view.get_wrap_mode() == Gtk.WrapMode.WORD_CHAR

    # Formatting with timestamp tag and traceback
    buf = pane.text_view.get_buffer()
    tag_table = buf.get_tag_table()
    ts_tag = tag_table.lookup("timestamp")
    tb_tag = tag_table.lookup("traceback")
    assert ts_tag is not None
    assert tb_tag is not None

    pane._append_log("2026-09-14 04:20:00 [ERROR] core.db: Database locked")
    res_ts = buf.get_start_iter().forward_search(
        "2026-09-14 04:20:00", Gtk.TextSearchFlags(0), None
    )
    assert res_ts is not None
    ts_start, _ = res_ts
    assert ts_start.has_tag(ts_tag)

    pane._append_log("Traceback (most recent call last):")
    res_tb = buf.get_start_iter().forward_search("Traceback", Gtk.TextSearchFlags(0), None)
    assert res_tb is not None
    tb_start, _ = res_tb
    assert tb_start.has_tag(tb_tag)

    pane.cleanup()


def test_logs_pane_pagination() -> None:
    """Test LogsPane pagination controls and page slicing."""
    pane = LogsPane()
    pane.PAGE_SIZE = 10

    for i in range(25):
        pane._append_log(f"[INFO] Message entry {i}")

    assert len(pane._raw_lines) == 25
    assert len(pane._filtered_lines) == 25
    # Should be on page 3 (latest page)
    assert pane._current_page == 3
    assert pane.pager.entry_page.get_text() == "3"
    assert "Message entry 24" in pane.text_view.get_buffer().get_text(
        pane.text_view.get_buffer().get_start_iter(),
        pane.text_view.get_buffer().get_end_iter(),
        True,
    )

    # Navigate to page 1
    pane.pager._set_page(1)
    assert pane._current_page == 1
    buf_text = pane.text_view.get_buffer().get_text(
        pane.text_view.get_buffer().get_start_iter(),
        pane.text_view.get_buffer().get_end_iter(),
        True,
    )
    assert "Message entry 0" in buf_text
    assert "Message entry 24" not in buf_text

    pane.cleanup()


@pytest.mark.parametrize("page", [1, 2])
def test_logs_pane_keeps_scroll_position_when_reopened_with_new_messages(page):
    from gi.repository import Gtk

    pane = LogsPane()
    pane.PAGE_SIZE = 80
    stack = Gtk.Stack()
    stack.add_named(Gtk.Box(), "other")
    stack.add_named(pane, "logs")
    window = Gtk.Window(child=stack, default_width=850, default_height=400)
    try:
        for i in range(140):
            pane.on_log_message(f"[INFO] Message entry {i}")
        Gtk.Widget.set_visible(window, True)
        stack.set_visible_child_name("logs")
        if page == 2:
            pane.pager.btn_next.emit("clicked")

        adjustment = pane.scroll.get_vadjustment()
        wait_until(lambda: adjustment.get_upper() - adjustment.get_page_size() > 300)
        adjustment.set_value(250)
        wait_until(lambda: adjustment.get_value() == 250)

        stack.set_visible_child_name("other")
        wait_until(lambda: not pane.get_mapped())
        pane.on_log_message("[INFO] Message while away")

        painted = []
        clock = window.get_frame_clock()
        handler = clock.connect_after("after-paint", lambda *_: painted.append(True))
        try:
            stack.set_visible_child_name("logs")
            wait_until(
                lambda: (
                    pane.get_mapped()
                    and painted
                    and adjustment.get_upper() - adjustment.get_page_size() > 300
                )
            )
        finally:
            clock.disconnect(handler)

        assert pane.pager.entry_page.get_text() == str(page)
        assert adjustment.get_value() == pytest.approx(250, abs=1)
        buffer = pane.text_view.get_buffer()
        text = buffer.get_text(*buffer.get_bounds(), False)
        assert ("Message while away" in text) == (page == 2)

        if page == 2:
            adjustment.set_value(adjustment.get_upper() - adjustment.get_page_size())
            before_upper = adjustment.get_upper()
            pane.on_log_message("[INFO] Live message")
            wait_until(
                lambda: (
                    "Live message" in buffer.get_text(*buffer.get_bounds(), False)
                    and adjustment.get_upper() > before_upper
                    and adjustment.get_value()
                    == adjustment.get_upper() - adjustment.get_page_size()
                )
            )
    finally:
        pane.cleanup()
        window.destroy()


def test_logs_pane_scroll_restore_tracks_incremental_height(monkeypatch) -> None:
    """Restoring scroll survives incremental TextView validation and cleans up once reached."""
    from gi.repository import GLib, Gtk

    pane = LogsPane()
    pane.PAGE_SIZE = 80
    window = Gtk.Window(child=pane, default_width=850, default_height=400)
    try:
        for i in range(60):
            pane.on_log_message(f"[INFO] Message entry {i}")
        Gtk.Widget.set_visible(window, True)
        adjustment = pane.scroll.get_vadjustment()
        wait_until(lambda: adjustment.get_upper() - adjustment.get_page_size() > 300)
        adjustment.set_value(250)
        wait_until(lambda: adjustment.get_value() == 250)

        # Simulate incremental TextView layout: upper starts just 19px above page_size.
        fake_adj = Gtk.Adjustment(value=250, lower=0, upper=900, page_size=300)
        monkeypatch.setattr(pane.scroll, "get_vadjustment", lambda: fake_adj)
        pane._populate_current_page(preserve_scroll=True)

        fake_adj.set_upper(319)
        assert fake_adj.get_value() == pytest.approx(19.0)

        # Pump idle callbacks during the inter-frame gap; restore must stay armed.
        ctx = GLib.MainContext.default()
        for _ in range(10):
            if not ctx.iteration(False):
                break
        assert fake_adj.get_value() == pytest.approx(19.0)

        # Once full height is validated, scroll position is restored and stops overriding.
        fake_adj.set_upper(900)
        assert fake_adj.get_value() == pytest.approx(250.0)

        fake_adj.set_value(40.0)
        fake_adj.set_upper(950)
        assert fake_adj.get_value() == pytest.approx(40.0)
    finally:
        pane.cleanup()
        window.destroy()


def test_logs_pane_counter_decrement_on_eviction() -> None:
    """Test that level counters decrement when old lines are evicted from the sliding window."""
    pane = LogsPane()
    pane.MAX_LINES = 10

    # Append 3 warnings
    for i in range(3):
        pane._append_log(f"[WARNING] Old warning {i}")

    assert pane._counts[LogLevel.WARNING] == 3

    # Append 11 INFO messages to exceed 10 sliding window limit
    for i in range(11):
        pane._append_log(f"[INFO] Info event {i}")

    # The 3 warnings should have been evicted and their counters decremented to 0
    assert pane._counts[LogLevel.WARNING] == 0

    # Filtering by WARNING should produce an empty buffer without drifting counts
    select_log_levels(pane.filter_bar, {LogLevel.WARNING})
    assert len(pane._filtered_lines) == 0
    buf = pane.text_view.get_buffer()
    assert buf.get_char_count() == 0

    pane.cleanup()


pytestmark = pytest.mark.usefixtures("test_plugin")


def test_export_feedback_resets_after_repeated_click_and_cancels_on_cleanup(monkeypatch):
    from dunamodmanager.core.i18n import translate

    callbacks = {}
    removed = []

    def schedule(_delay, callback):
        source = len(callbacks) + 1
        callbacks[source] = callback
        return source

    monkeypatch.setattr("dunamodmanager.gui.logs_pane.GLib.timeout_add", schedule)
    monkeypatch.setattr("dunamodmanager.gui.logs_pane.GLib.source_remove", removed.append)
    monkeypatch.setattr(LogExportUtil, "copy_to_clipboard", lambda _: True)
    pane = LogsPane()
    pane.on_export_clicked(pane.btn_export)
    pane.on_export_clicked(pane.btn_export)
    assert 1 in removed
    callbacks[2]()
    assert pane.btn_export.get_tooltip_text() == translate("ui.logs.export_tooltip")
    pane.on_export_clicked(pane.btn_export)
    pane.cleanup()
    assert 3 in removed


def test_logs_pane_open_dir_runs_in_background_and_respects_closed_state(
    tmp_path: Path, monkeypatch
) -> None:
    """Opening the logs folder probes disk in the background and skips when the pane closes."""
    from dunamodmanager.core.config import config
    from dunamodmanager.gui import logs_pane as logs_pane_module
    from dunamodmanager.gui.utils import desktop as desktop_module

    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    monkeypatch.setattr(config, "logs_dir", logs_dir)

    pending: list[tuple] = []
    opened: list[Path] = []
    monkeypatch.setattr(
        logs_pane_module,
        "run_in_background",
        lambda task, on_success=None, on_error=None: pending.append((task, on_success, on_error)),
    )
    monkeypatch.setattr(desktop_module, "open_path", lambda path: opened.append(path))

    pane = LogsPane()
    try:
        pane.on_open_dir_clicked(pane.btn_open_dir)
        assert len(pending) == 1
        assert opened == []

        task, on_success, _on_error = pending.pop()
        resolved = task()
        assert resolved == logs_dir
        on_success(resolved)
        assert opened == [logs_dir]

        # Missing directory does not call open_path
        missing_dir = tmp_path / "missing_logs"
        monkeypatch.setattr(config, "logs_dir", missing_dir)
        pane.on_open_dir_clicked(pane.btn_open_dir)
        task, on_success, _on_error = pending.pop()
        assert task() is None
        on_success(None)
        assert opened == [logs_dir]

        # Closing the pane before the worker finishes suppresses open_path
        monkeypatch.setattr(config, "logs_dir", logs_dir)
        pane.on_open_dir_clicked(pane.btn_open_dir)
        task, on_success, _on_error = pending.pop()
        resolved = task()
        pane.cleanup()
        on_success(resolved)
        assert opened == [logs_dir]
    finally:
        pane.cleanup()


def test_logs_pane_cleanup_idempotently_unregisters_gui_log_callback() -> None:
    """LogsPane registers its log callback on init and idempotently unregisters it on cleanup."""
    from dunamodmanager.core.logger import gui_handler

    pane = LogsPane()
    try:
        assert pane.on_log_message in gui_handler.callbacks
        pane.cleanup()
        assert pane.on_log_message not in gui_handler.callbacks
        # Second cleanup call must remain a safe no-op
        pane.cleanup()
        assert pane.on_log_message not in gui_handler.callbacks
    finally:
        pane.cleanup()


def test_logs_pane_replays_buffered_logs_across_lazy_init_and_recreation() -> None:
    """Logs emitted before LogsPane exists or after teardown appear when LogsPane opens."""
    import logging

    from dunamodmanager.core.logger import gui_handler

    gui_handler.clear_buffer()
    prev_formatter = gui_handler.formatter
    gui_handler.setFormatter(logging.Formatter("[%(levelname)s] %(message)s"))
    try:
        gui_handler.handle(
            logging.LogRecord("test", logging.INFO, __file__, 1, "startup-line", (), None)
        )
        pane1 = LogsPane()
        try:
            pane1._drain_logs(keep_position=True)
            buf1 = pane1.text_view.get_buffer()
            text1 = buf1.get_text(*buf1.get_bounds(), False)
            assert "startup-line" in text1
        finally:
            pane1.cleanup()
            buf1 = pane1.text_view.get_buffer()
            assert buf1.get_text(*buf1.get_bounds(), False) == ""
            # Repeated cleanup calls must remain idempotent and keep the buffer empty.
            pane1.cleanup()
            assert buf1.get_text(*buf1.get_bounds(), False) == ""

        gui_handler.handle(
            logging.LogRecord("test", logging.WARNING, __file__, 1, "while-torn-down", (), None)
        )

        pane2 = LogsPane()
        try:
            pane2._drain_logs(keep_position=True)
            buf2 = pane2.text_view.get_buffer()
            text2 = buf2.get_text(*buf2.get_bounds(), False)
            assert text2.index("startup-line") < text2.index("while-torn-down")
        finally:
            pane2.cleanup()
            buf2 = pane2.text_view.get_buffer()
            assert buf2.get_text(*buf2.get_bounds(), False) == ""
    finally:
        gui_handler.setFormatter(prev_formatter)
        gui_handler.clear_buffer()


def test_logs_pane_preserves_order_when_live_log_arrives_during_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live log emitted during callback registration appears once after buffered history."""
    from dunamodmanager.core.logger import gui_handler

    def _register_with_concurrent_live(callback):
        callback("[WARNING] concurrent-live-line")
        return ["[INFO] buffered-first", "[INFO] buffered-second"]

    monkeypatch.setattr(
        gui_handler, "register_callback_with_history", _register_with_concurrent_live
    )

    pane = LogsPane()
    try:
        pane._drain_logs(keep_position=True)
        buf = pane.text_view.get_buffer()
        text = buf.get_text(*buf.get_bounds(), False)
        first_idx = text.index("buffered-first")
        second_idx = text.index("buffered-second")
        live_idx = text.index("concurrent-live-line")
        assert first_idx < second_idx < live_idx
        assert text.count("buffered-first") == 1
        assert text.count("buffered-second") == 1
        assert text.count("concurrent-live-line") == 1
    finally:
        pane.cleanup()
