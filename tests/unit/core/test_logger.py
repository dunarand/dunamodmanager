import logging
import os
import re
import sys
import tracemalloc
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.core import logger as log_module
from dunamodmanager.core.api import NexusAPIClient
from dunamodmanager.core.logger import (
    delete_logs_if_requested,
    get_current_log_file,
    setup_logging,
)


@pytest.fixture
def isolated_logging(monkeypatch):
    root = logging.getLogger()
    old_handlers, old_level = root.handlers[:], root.level
    old_filters = root.filters[:]
    gui_handler = log_module.gui_handler
    old_gui_level, old_gui_filters = gui_handler.level, gui_handler.filters[:]
    old_gui_formatter = gui_handler.formatter
    monkeypatch.setattr(log_module, "current_log_file", None)
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    was_tracing = tracemalloc.is_tracing()
    try:
        yield
    finally:
        if not was_tracing and tracemalloc.is_tracing():
            tracemalloc.stop()
        for handler in root.handlers:
            if handler not in old_handlers and handler is not gui_handler:
                handler.close()
        root.handlers = old_handlers
        root.filters = old_filters
        root.setLevel(old_level)
        gui_handler.filters = old_gui_filters
        gui_handler.setLevel(old_gui_level)
        gui_handler.setFormatter(old_gui_formatter)


@pytest.mark.usefixtures("isolated_logging")
@pytest.mark.parametrize("value", [None, "0", "1", "invalid"])
def test_memory_logging_requires_explicit_environment_opt_in(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("DMM_DEBUG_MEMORY", raising=False)
    else:
        monkeypatch.setenv("DMM_DEBUG_MEMORY", value)
    setup_logging(verbose=False, file_logging=False)
    assert (log_module.memory_filter in log_module.gui_handler.filters) is (value == "1")


@pytest.mark.usefixtures("isolated_logging")
def test_logging_redacts_messages_and_tracebacks_in_all_handlers(tmp_path, capsys) -> None:
    gui_handler = log_module.gui_handler
    messages = []
    gui_handler.register_callback(messages.append)
    mock_config = MagicMock(logs_dir=tmp_path, log_retention=5)
    try:
        with patch("dunamodmanager.core.logger.config", mock_config):
            setup_logging(verbose=True)
            try:
                raise ValueError(
                    "GET /callback?code=TRACE_MARKER&state=STATE_MARKER "
                    "code_verifier=VERIFIER_MARKER HTTP 400"
                )
            except ValueError:
                logging.getLogger("third_party").exception(
                    "Download https://assets.example/file?sig=URL_MARKER status 403"
                )
            outputs = [capsys.readouterr().err, get_current_log_file().read_text(), *messages]
        for output in outputs:
            assert all(
                marker not in output
                for marker in ("TRACE_MARKER", "STATE_MARKER", "VERIFIER_MARKER", "URL_MARKER")
            )
            assert "assets.example" in output and "403" in output
            assert "/callback" in output and "400" in output and "ValueError" in output
    finally:
        gui_handler.unregister_callback(messages.append)


@pytest.mark.usefixtures("isolated_logging")
def test_setup_logging_session_filename(tmp_path: Path) -> None:
    """setup_logging creates a private PID-disambiguated session log file."""
    mock_config = MagicMock()
    mock_config.logs_dir = tmp_path / "logs"
    mock_config.ui_state = {}

    with patch("dunamodmanager.core.logger.config", mock_config):
        setup_logging(verbose=False, file_logging=True)
        log_file = get_current_log_file()

        assert log_file is not None
        assert log_file.exists()
        pattern = rf"^dmm_\d{{4}}-\d{{2}}-\d{{2}}_\d{{2}}-\d{{2}}-\d{{2}}_{os.getpid()}\.log$"
        assert re.match(pattern, log_file.name)
        assert (log_file.stat().st_mode & 0o777) == 0o600


@pytest.mark.usefixtures("isolated_logging")
def test_setup_logging_closes_previous_file_handlers_on_reinit(tmp_path: Path) -> None:
    """Re-initializing setup_logging closes prior file handlers to avoid leaking FDs."""
    mock_config = MagicMock(logs_dir=tmp_path / "logs", log_retention=5)
    root = logging.getLogger()

    with patch("dunamodmanager.core.logger.config", mock_config):
        setup_logging(verbose=False, file_logging=True)
        first_file_handlers = [h for h in root.handlers if isinstance(h, logging.FileHandler)]
        assert len(first_file_handlers) == 1
        first_stream = first_file_handlers[0].stream
        assert first_stream is not None and not first_stream.closed

        setup_logging(verbose=True, file_logging=True)
        assert first_stream.closed
        second_file_handlers = [h for h in root.handlers if isinstance(h, logging.FileHandler)]
        assert len(second_file_handlers) == 1
        assert second_file_handlers[0] is not first_file_handlers[0]
        assert second_file_handlers[0].stream is not None
        assert not second_file_handlers[0].stream.closed


def test_clear_and_prune_include_rotated_backups_and_skip_broken_symlinks(tmp_path: Path) -> None:
    """Prune and clear remove rotated backups safely without crashing on broken symlinks."""
    from dunamodmanager.core.logger import clear_all_logs, prune_old_logs

    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()

    # Create 4 session logs with rotated siblings and an orphan backup
    sessions: list[list[Path]] = []
    for i in range(4):
        base = logs_dir / f"dmm_2026-01-0{i + 1}_12-00-00_{100 + i}.log"
        rot1 = logs_dir / f"{base.name}.1"
        rot2 = logs_dir / f"{base.name}.2"
        for p, ts in ((base, 1000 + i * 100), (rot1, 990 + i * 100), (rot2, 980 + i * 100)):
            p.write_text(f"data {i}")
            os.utime(p, (ts, ts))
        sessions.append([base, rot1, rot2])

    orphan = logs_dir / "dmm_2026-01-00_00-00-00_99.log.1"
    orphan.write_text("orphan backup")
    os.utime(orphan, (500, 500))

    broken_symlink = logs_dir / "dmm_2026-12-23_00-00-00_42.log"
    broken_symlink.symlink_to(tmp_path / "does_not_exist.log")

    unrelated_dir = logs_dir / "keep_me.log"
    unrelated_dir.mkdir()

    mock_config = MagicMock(logs_dir=logs_dir, log_retention=2)
    with (
        patch("dunamodmanager.core.logger.config", mock_config),
        patch("dunamodmanager.core.logger.current_log_file", None),
    ):
        deleted = prune_old_logs(retention=2)

    # Sessions 0 and 1 (3 files each) plus orphan (1 file) = 7 deleted
    assert deleted == 7
    assert not orphan.exists()
    for p in sessions[0] + sessions[1]:
        assert not p.exists()
    for p in sessions[2] + sessions[3]:
        assert p.exists()
    assert broken_symlink.is_symlink()

    with patch("dunamodmanager.core.logger.config", mock_config):
        cleared = clear_all_logs()

    # Remaining 6 files plus broken symlink = 7 removed; directory skipped
    assert cleared == 7
    for p in sessions[2] + sessions[3]:
        assert not p.exists()
    assert not broken_symlink.is_symlink()
    assert unrelated_dir.is_dir()


@pytest.mark.usefixtures("isolated_logging")
def test_setup_logging_tolerates_broken_symlink_in_logs_dir(tmp_path: Path) -> None:
    """setup_logging succeeds even when logs_dir contains broken session log symlinks."""
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    for i in range(6):
        p = logs_dir / f"dmm_2026-01-0{i + 1}_12-00-00_{i}.log"
        p.write_text("old")
        os.utime(p, (100 + i * 10, 100 + i * 10))
    (logs_dir / "dmm_2026-12-23_00-00-00_999.log").symlink_to(tmp_path / "missing.log")

    mock_config = MagicMock(logs_dir=logs_dir, log_retention=2)
    with patch("dunamodmanager.core.logger.config", mock_config):
        setup_logging(verbose=False, file_logging=True)
        log_file = get_current_log_file()
        assert log_file is not None and log_file.exists()
        assert (log_file.stat().st_mode & 0o777) == 0o600


@pytest.mark.usefixtures("isolated_logging")
def test_logging_redacts_credential_fields_and_bare_tokens(tmp_path: Path) -> None:
    """DiagnosticLogFilter redacts compound credential names and standalone tokens."""
    mock_config = MagicMock(logs_dir=tmp_path, log_retention=5)
    jwt_token = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyXzEyMyJ9.sig_MARKER_JWT"
    with patch("dunamodmanager.core.logger.config", mock_config):
        setup_logging(verbose=True, file_logging=True)
        logging.getLogger("auth.test").warning(
            "github_token=ghp_FIELD_MARKER oauth_access_token=OAT_MARKER "
            "oauth_refresh_token: ORT_MARKER nexus_api_key=NAK_MARKER "
            "bare ghp_BARE_MARKER github_pat_PAT_MARKER %s Bearer BARE_BEARER_MARKER "
            "status_code=404 exit_code=1",
            jwt_token,
        )
        content = get_current_log_file().read_text()

    for secret in (
        "ghp_FIELD_MARKER",
        "OAT_MARKER",
        "ORT_MARKER",
        "NAK_MARKER",
        "ghp_BARE_MARKER",
        "github_pat_PAT_MARKER",
        "sig_MARKER_JWT",
        "BARE_BEARER_MARKER",
    ):
        assert secret not in content
    assert "status_code=404" in content
    assert "exit_code=1" in content


@pytest.mark.usefixtures("isolated_logging")
def test_setup_logging_file_logging_disabled(tmp_path: Path) -> None:
    """setup_logging does not create a log file when file_logging is False."""
    mock_config = MagicMock()
    mock_config.logs_dir = tmp_path / "logs"
    mock_config.ui_state = {}

    with patch("dunamodmanager.core.logger.config", mock_config):
        setup_logging(verbose=False, file_logging=False)
        assert not (tmp_path / "logs").exists()


def test_delete_logs_if_requested(tmp_path: Path) -> None:
    """delete_logs_if_requested cleans up log files if configured."""
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    dummy_log = logs_dir / "dmm_2026-01-01_12-00-00.log"
    dummy_log.write_text("test log")

    mock_config = MagicMock()
    mock_config.logs_dir = logs_dir
    mock_config.ui_state = {"delete_logs_on_exit": True}

    with patch("dunamodmanager.core.logger.config", mock_config):
        delete_logs_if_requested()

    assert not dummy_log.exists()


def test_prune_old_logs(tmp_path: Path) -> None:
    """prune_old_logs keeps the N newest log files and deletes older ones."""
    from dunamodmanager.core.logger import prune_old_logs

    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()

    files: list[Path] = []
    for i in range(7):
        p = logs_dir / f"dmm_2026-01-0{i + 1}_12-00-00.log"
        p.write_text(f"log {i}")
        os.utime(p, (1000 + i * 10, 1000 + i * 10))
        files.append(p)

    mock_config = MagicMock()
    mock_config.logs_dir = logs_dir
    mock_config.log_retention = 5

    with (
        patch("dunamodmanager.core.logger.config", mock_config),
        patch("dunamodmanager.core.logger.current_log_file", None),
    ):
        deleted = prune_old_logs()

    assert deleted == 2
    assert not files[0].exists()
    assert not files[1].exists()
    for f in files[2:]:
        assert f.exists()


def test_prune_old_logs_keep_all(tmp_path: Path) -> None:
    """prune_old_logs preserves all files when retention is 'all'."""
    from dunamodmanager.core.logger import prune_old_logs

    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    files: list[Path] = []
    for i in range(7):
        p = logs_dir / f"dmm_2026-01-0{i + 1}_12-00-00.log"
        p.write_text(f"log {i}")
        files.append(p)

    mock_config = MagicMock()
    mock_config.logs_dir = logs_dir
    mock_config.log_retention = "all"

    with patch("dunamodmanager.core.logger.config", mock_config):
        deleted = prune_old_logs()

    assert deleted == 0
    for f in files:
        assert f.exists()


def test_prune_old_logs_never_deletes_current_log(tmp_path: Path) -> None:
    """prune_old_logs never deletes the active session log file."""
    from dunamodmanager.core.logger import prune_old_logs

    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    old_log = logs_dir / "dmm_2026-01-01_12-00-00.log"
    old_log.write_text("old active log")
    os.utime(old_log, (100, 100))

    mid_log = logs_dir / "dmm_2026-01-02_12-00-00.log"
    mid_log.write_text("mid log")
    os.utime(mid_log, (200, 200))

    new_log = logs_dir / "dmm_2026-01-03_12-00-00.log"
    new_log.write_text("newest log")
    os.utime(new_log, (300, 300))

    mock_config = MagicMock()
    mock_config.logs_dir = logs_dir
    mock_config.log_retention = 1

    old_rot = logs_dir / f"{old_log.name}.1"
    old_rot.write_text("old active rotated")
    os.utime(old_rot, (99, 99))
    mid_rot = logs_dir / f"{mid_log.name}.1"
    mid_rot.write_text("mid rotated")
    os.utime(mid_rot, (199, 199))

    with (
        patch("dunamodmanager.core.logger.config", mock_config),
        patch("dunamodmanager.core.logger.current_log_file", old_log),
    ):
        deleted = prune_old_logs(retention=1)

    assert deleted == 2
    assert old_log.exists()
    assert old_rot.exists()
    assert not mid_log.exists()
    assert not mid_rot.exists()
    assert new_log.exists()


def test_log_api_limits_debug_and_warning() -> None:
    """log_api_limits logs DEBUG normally and WARNING when limits are low."""
    client = NexusAPIClient()
    client.daily_remaining = 1000
    client.hourly_remaining = 100

    with patch("dunamodmanager.core.api.logger") as mock_logger:
        client.log_api_limits()
        mock_logger.debug.assert_called()
        mock_logger.warning.assert_not_called()

    client.daily_remaining = 30
    client.hourly_remaining = 5

    with patch("dunamodmanager.core.api.logger") as mock_logger:
        client.log_api_limits()
        mock_logger.debug.assert_called()
        mock_logger.warning.assert_called()


@pytest.mark.gui
def test_logs_pane_buffer_trimming() -> None:
    """LogsPane trims old lines when buffer exceeds 2000 lines."""
    from dunamodmanager.gui.logs_pane import LogsPane

    pane = LogsPane()
    buf = pane.text_view.get_buffer()
    try:
        # Pre-populate buffer with 2005 lines
        initial_text = "\n".join(f"2026-08-21 11:00:00 [INFO] Line {i}" for i in range(2005)) + "\n"
        buf.set_text(initial_text)
        assert buf.get_line_count() > 2000

        # Appending a log should trim buffer without raising TypeError
        pane._append_log("2026-08-21 11:00:01 [INFO] New message")

        assert buf.get_line_count() <= 1600
        assert "New message" in buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
    finally:
        buf.set_text("")
        pane.cleanup()


def test_gui_log_handler_reentrant_unregister_does_not_skip_siblings() -> None:
    """Unregistering a callback during emit preserves delivery to sibling callbacks."""
    handler = log_module.GUILogHandler()
    delivered: list[tuple[str, str]] = []

    def first_cb(msg: str) -> None:
        delivered.append(("first", msg))
        handler.unregister_callback(first_cb)

    def second_cb(msg: str) -> None:
        delivered.append(("second", msg))

    handler.register_callback(first_cb)
    handler.register_callback(first_cb)  # Duplicate registration is ignored
    handler.register_callback(second_cb)

    record_1 = logging.LogRecord("test", logging.INFO, __file__, 1, "first message", (), None)
    record_2 = logging.LogRecord("test", logging.INFO, __file__, 2, "second message", (), None)

    handler.handle(record_1)
    handler.handle(record_2)

    assert delivered == [
        ("first", "first message"),
        ("second", "first message"),
        ("second", "second message"),
    ]

    # Repeated unregistration and clear are idempotent
    handler.unregister_callback(first_cb)
    handler.clear_callbacks()
    record_3 = logging.LogRecord("test", logging.INFO, __file__, 3, "third message", (), None)
    handler.handle(record_3)
    assert len(delivered) == 3


def test_gui_log_handler_concurrent_emit_and_callback_mutations() -> None:
    """Concurrent emits and callback registrations/unregistrations stay thread-safe."""
    import threading

    handler = log_module.GUILogHandler()
    persistent_seen: list[str] = []
    persistent_lock = threading.Lock()
    errors: list[BaseException] = []
    barrier = threading.Barrier(4)

    def persistent_cb(msg: str) -> None:
        with persistent_lock:
            persistent_seen.append(msg)

    handler.register_callback(persistent_cb)

    def emitter(worker_id: int) -> None:
        try:
            barrier.wait(timeout=5.0)
            for idx in range(150):
                record = logging.LogRecord(
                    "test",
                    logging.INFO,
                    __file__,
                    idx,
                    f"worker-{worker_id}-msg-{idx}",
                    (),
                    None,
                )
                handler.handle(record)
        except BaseException as exc:
            errors.append(exc)

    def mutator(worker_id: int) -> None:
        try:
            barrier.wait(timeout=5.0)
            for idx in range(150):

                def transient_cb(_msg: str, _tag: tuple[int, int] = (worker_id, idx)) -> None:
                    pass

                handler.register_callback(transient_cb)
                handler.unregister_callback(transient_cb)
        except BaseException as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=emitter, args=(0,)),
        threading.Thread(target=emitter, args=(1,)),
        threading.Thread(target=mutator, args=(2,)),
        threading.Thread(target=mutator, args=(3,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10.0)
        assert not thread.is_alive()

    assert errors == []
    assert len(persistent_seen) == 300
    assert handler.callbacks == [persistent_cb]
    handler.clear_callbacks()
    assert handler.callbacks == []


def test_gui_log_handler_handle_does_not_deadlock_with_callback_lock_inversion() -> None:
    """Unregistering a callback while holding a lock acquired by callbacks never deadlocks."""
    import threading

    handler = log_module.GUILogHandler()
    external_lock = threading.Lock()
    callback_entered = threading.Event()
    proceed_callback = threading.Event()
    unregistered = threading.Event()
    errors: list[BaseException] = []

    def blocking_cb(_msg: str) -> None:
        callback_entered.set()
        assert proceed_callback.wait(timeout=5.0)
        with external_lock:
            pass

    handler.register_callback(blocking_cb)

    def emitter() -> None:
        try:
            record = logging.LogRecord("test", logging.INFO, __file__, 1, "hello", (), None)
            handler.handle(record)
        except BaseException as exc:
            errors.append(exc)

    def unsubscriber() -> None:
        try:
            assert callback_entered.wait(timeout=5.0)
            with external_lock:
                proceed_callback.set()
                handler.unregister_callback(blocking_cb)
                unregistered.set()
        except BaseException as exc:
            errors.append(exc)

    t_emit = threading.Thread(target=emitter)
    t_unsub = threading.Thread(target=unsubscriber)
    t_emit.start()
    t_unsub.start()
    t_emit.join(timeout=5.0)
    t_unsub.join(timeout=5.0)

    assert not t_emit.is_alive()
    assert not t_unsub.is_alive()
    assert unregistered.is_set()
    assert errors == []
    assert handler.callbacks == []


def test_gui_log_handler_ring_buffer_replays_history_and_caps_size() -> None:
    """GUILogHandler retains bounded session logs and replays them atomically on attach."""
    handler = log_module.GUILogHandler(max_buffer_lines=3)
    handler.setFormatter(logging.Formatter("[%(levelname)s] %(message)s"))

    for idx in range(5):
        record = logging.LogRecord("test", logging.INFO, __file__, 1, f"msg-{idx}", (), None)
        handler.handle(record)

    live: list[str] = []
    history = handler.register_callback_with_history(live.append)
    assert history == ["[INFO] msg-2", "[INFO] msg-3", "[INFO] msg-4"]

    handler.handle(logging.LogRecord("test", logging.WARNING, __file__, 1, "msg-5", (), None))
    assert live == ["[WARNING] msg-5"]
    assert handler.get_buffered_messages() == [
        "[INFO] msg-3",
        "[INFO] msg-4",
        "[WARNING] msg-5",
    ]

    handler.clear_buffer()
    assert handler.get_buffered_messages() == []
