import json
import logging
from pathlib import Path
from unittest.mock import patch

import pytest

from dunamodmanager.core.config import AppConfig
from dunamodmanager.core.logger import (
    MemoryLogFilter,
    MemoryLogFormatter,
    _format_delta,
    set_debug_memory_enabled,
)
from dunamodmanager.core.utils.formatting import format_bytes


def test_format_bytes_and_delta() -> None:
    assert format_bytes(500) == "500 B"
    assert format_bytes(2048) == "2 KB"
    assert format_bytes(1024 * 1024 * 5) == "5.0 MB"
    assert format_bytes(1024 * 1024 * 1024 * 2) == "2.0 GB"

    assert _format_delta(0) == "+0 B"
    assert _format_delta(1024) == "+1 KB"
    assert _format_delta(-2048) == "-2 KB"


def test_memory_log_filter() -> None:
    mem_filter = MemoryLogFilter()
    mem_filter.reset()

    record1 = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=10,
        msg="First message",
        args=(),
        exc_info=None,
    )
    assert mem_filter.filter(record1) is True
    assert hasattr(record1, "mem_info")
    mem_info1 = getattr(record1, "mem_info", "")
    assert "RSS:" in mem_info1
    assert "Heap:" in mem_info1

    record2 = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=15,
        msg="Second message",
        args=(),
        exc_info=None,
    )
    assert mem_filter.filter(record2) is True
    mem_info2 = getattr(record2, "mem_info", "")
    assert "Δ" in mem_info2


def test_memory_log_formatter_fallback() -> None:
    formatter = MemoryLogFormatter("%(asctime)s [%(levelname)s] %(mem_info)s %(name)s: %(message)s")
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=10,
        msg="Test message",
        args=(),
        exc_info=None,
    )
    # Should not raise even if record does not have mem_info
    formatted = formatter.format(record)
    assert "Test message" in formatted


def test_set_debug_memory_enabled() -> None:
    test_logger = logging.getLogger()
    handler = logging.StreamHandler()
    test_logger.addHandler(handler)

    try:
        set_debug_memory_enabled(True)
        record = logging.LogRecord(
            name="test_mem",
            level=logging.INFO,
            pathname=__file__,
            lineno=20,
            msg="Testing enabled",
            args=(),
            exc_info=None,
        )
        test_logger.filter(record)
        formatted = handler.format(record)
        assert "[RSS:" in formatted

        set_debug_memory_enabled(False)
        record_disabled = logging.LogRecord(
            name="test_mem",
            level=logging.INFO,
            pathname=__file__,
            lineno=25,
            msg="Testing disabled",
            args=(),
            exc_info=None,
        )
        formatted_disabled = handler.format(record_disabled)
        assert "[RSS:" not in formatted_disabled
    finally:
        test_logger.removeHandler(handler)
        set_debug_memory_enabled(False)


def test_child_logger_propagation_with_debug_memory() -> None:
    """Child loggers output memory metrics when debug memory is enabled."""
    captured: list[str] = []

    class CapturingHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured.append(self.format(record))

    cap_handler = CapturingHandler()
    root_logger = logging.getLogger()
    orig_level = root_logger.level
    root_logger.setLevel(logging.INFO)
    root_logger.addHandler(cap_handler)
    child_logger = logging.getLogger("dunamodmanager.core.manager")
    child_level = child_logger.level

    try:
        set_debug_memory_enabled(True)
        child_logger.setLevel(logging.INFO)
        child_logger.info("Batch enabled 1 mod(s) for Test Game")

        assert len(captured) == 1
        assert "[RSS:" in captured[0]
        assert "Heap:" in captured[0]
        assert "Batch enabled 1 mod(s)" in captured[0]
    finally:
        child_logger.setLevel(child_level)
        root_logger.removeHandler(cap_handler)
        root_logger.setLevel(orig_level)
        set_debug_memory_enabled(False)


def test_config_debug_memory_persistence(tmp_path: Path) -> None:
    settings_file = tmp_path / "settings.json"
    settings_file.write_text(json.dumps({"debug_memory": True}), encoding="utf-8")

    with (
        patch("dunamodmanager.core.config.XDG_DATA_HOME", tmp_path),
        patch("dunamodmanager.core.config.XDG_CONFIG_HOME", tmp_path),
    ):
        cfg = AppConfig()
        cfg.settings_path = settings_file
        cfg.load_settings()
        assert cfg.debug_memory is True

        cfg.debug_memory = False
        cfg.save_settings()

        loaded_data = json.loads(settings_file.read_text(encoding="utf-8"))
        assert loaded_data.get("debug_memory", False) is False


@pytest.mark.gui
def test_preferences_debug_memory_switch() -> None:
    from dunamodmanager.core.config import config
    from dunamodmanager.gui.preferences import PreferencesWindow
    from tests.preferences_helpers import select_preferences_tab

    config.debug_memory = False
    win = PreferencesWindow()
    try:
        select_preferences_tab(win, "logging")
        assert win.debug_memory_row.get_active() is False

        with patch("dunamodmanager.core.logger.set_debug_memory_enabled") as mock_set:
            win.debug_memory_row.set_active(True)
            assert config.debug_memory is True
            mock_set.assert_called_with(True)
    finally:
        win.destroy()


def _fixture_uid(label):
    from uuid import NAMESPACE_URL, uuid5

    return str(uuid5(NAMESPACE_URL, "dmm-test:" + label))


def _mod_identity(database, game_domain, provider_id):
    """Allocate fixture parents through the real identity registry."""
    from dunamodmanager.core.db.repositories.mod_identities_repo import ModIdentitiesRepository
    from dunamodmanager.core.models.enums import ModSourceType
    from dunamodmanager.core.models.mod_identity import ProviderModReference

    connection = getattr(database, "conn_mgr", database)
    return (
        ModIdentitiesRepository(connection)
        .get_or_create(ProviderModReference(game_domain, ModSourceType.NEXUS, provider_id))
        .mod_uid
    )
