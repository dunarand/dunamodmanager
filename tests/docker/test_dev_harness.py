"""Unit tests for the development and simulation harness subsystem (`dunamodmanager.core.dev`).

Ensures zero production footprint by default, typed flag evaluations,
mock fixture structures, and simulation lifecycle behavior.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.dev import dev_harness
from dunamodmanager.core.dev.fixtures import (
    TEST_UNMANAGED_NXM_URI,
    create_fake_activity_feed,
    create_fake_download_jobs,
    get_test_nxm_uri,
)
from tests.integration.identity_helpers import local_mod_identity


def test_dev_harness_default_inactive() -> None:
    """Harness must be completely inert with all flags False by default."""
    assert not dev_harness.is_active
    assert not dev_harness.fake_downloads
    assert not dev_harness.unmanaged_nxm
    assert not dev_harness.fake_activity
    assert not dev_harness.fake_update_active
    assert not dev_harness.fake_update
    assert not dev_harness.fake_api
    assert not dev_harness.fake_archives
    assert dev_harness.stress_mods == 0
    assert not dev_harness.fake_conflicts
    assert not dev_harness.mock_proton
    assert not dev_harness.fake_troubleshoot
    assert dev_harness.slow_io_threshold_ms == 0


def test_dev_harness_env_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    """Harness flags must accurately parse truthy and falsy environment variables."""
    # Test individual truthy values
    monkeypatch.setenv("DMM_DEV_FAKE_DOWNLOADS", "1")
    assert dev_harness.fake_downloads
    assert dev_harness.is_active
    monkeypatch.delenv("DMM_DEV_FAKE_DOWNLOADS", raising=False)

    monkeypatch.setenv("DMM_DEV_TEST_NXM", "true")
    assert dev_harness.unmanaged_nxm
    assert dev_harness.is_active
    monkeypatch.delenv("DMM_DEV_TEST_NXM", raising=False)

    monkeypatch.setenv("DMM_DEV_FAKE_ACTIVITY", "yes")
    assert dev_harness.fake_activity
    assert dev_harness.is_active
    monkeypatch.delenv("DMM_DEV_FAKE_ACTIVITY", raising=False)

    # Legacy and new fake update flags
    monkeypatch.setenv("DMM_DEV_FAKE_UPDATE", "on")
    assert dev_harness.fake_update_active
    assert dev_harness.fake_update
    assert dev_harness.is_active
    monkeypatch.delenv("DMM_DEV_FAKE_UPDATE", raising=False)

    monkeypatch.setenv("DMM_FAKE_UPDATE", "1")
    assert dev_harness.fake_update_active
    assert dev_harness.fake_update
    assert dev_harness.is_active
    monkeypatch.delenv("DMM_FAKE_UPDATE", raising=False)

    monkeypatch.setenv("DMM_DEV_FAKE_API", "1")
    assert dev_harness.fake_api
    assert dev_harness.is_active
    monkeypatch.delenv("DMM_DEV_FAKE_API", raising=False)

    monkeypatch.setenv("DMM_DEV_FAKE_ARCHIVES", "1")
    assert dev_harness.fake_archives
    assert dev_harness.is_active


def test_dev_harness_falsy_env_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsy environment variable values must keep flags disabled."""
    for falsy in ("0", "false", "no", "off", "", "random_value"):
        monkeypatch.setenv("DMM_DEV_FAKE_DOWNLOADS", falsy)
        monkeypatch.setenv("DMM_DEV_TEST_NXM", falsy)
        monkeypatch.setenv("DMM_DEV_FAKE_ACTIVITY", falsy)
        monkeypatch.setenv("DMM_DEV_FAKE_UPDATE", falsy)
        monkeypatch.setenv("DMM_FAKE_UPDATE", falsy)
        monkeypatch.setenv("DMM_DEV_FAKE_API", falsy)
        monkeypatch.setenv("DMM_DEV_FAKE_ARCHIVES", falsy)

        assert not dev_harness.fake_downloads
        assert not dev_harness.unmanaged_nxm
        assert not dev_harness.fake_activity
        assert not dev_harness.fake_update_active
        assert not dev_harness.fake_api
        assert not dev_harness.fake_archives
        assert not dev_harness.is_active


def test_dev_harness_runtime_overrides() -> None:
    """Runtime overrides should allow programmatic control without modifying os.environ."""
    dev_harness.set_override("fake_downloads", True)
    assert dev_harness.fake_downloads
    assert dev_harness.is_active

    dev_harness.set_override("fake_downloads", False)
    assert not dev_harness.fake_downloads

    dev_harness.set_override("fake_update_active", True)
    assert dev_harness.fake_update_active
    assert dev_harness.fake_update

    dev_harness.reset()
    assert not dev_harness.is_active
    assert not dev_harness.fake_downloads
    assert not dev_harness.fake_update_active


@pytest.mark.parametrize(
    (
        "env_var",
        "env_value",
        "attr_name",
        "default_value",
        "env_expected",
        "override_value",
        "override_restored",
        "expected_restored",
    ),
    [
        ("DMM_DEV_FAKE_CONFLICTS", "1", "fake_conflicts", False, True, False, True, True),
        ("DMM_DEV_MOCK_PROTON", "1", "mock_proton", False, True, False, True, True),
        ("DMM_DEV_FAKE_TROUBLESHOOT", "1", "fake_troubleshoot", False, True, False, True, True),
        ("DMM_DEV_SLOW_IO_MS", "40", "slow_io_threshold_ms", 0, 40, 100, None, 40),
    ],
)
def test_dev_harness_feature_flag_env_and_override(
    monkeypatch: pytest.MonkeyPatch,
    env_var: str,
    env_value: str,
    attr_name: str,
    default_value: bool | int,
    env_expected: bool | int,
    override_value: bool | int,
    override_restored: bool | int | None,
    expected_restored: bool | int,
) -> None:
    """Feature flags evaluate from environment variables and support runtime overrides."""
    assert getattr(dev_harness, attr_name) == default_value
    assert not dev_harness.is_active

    monkeypatch.setenv(env_var, env_value)
    assert getattr(dev_harness, attr_name) == env_expected
    assert dev_harness.is_active

    dev_harness.set_override(attr_name, override_value)
    assert getattr(dev_harness, attr_name) == override_value

    dev_harness.set_override(attr_name, override_restored)
    assert getattr(dev_harness, attr_name) == expected_restored


def test_fixtures_test_nxm_uri() -> None:
    """Verify synthetic NXM link format and constant."""
    assert TEST_UNMANAGED_NXM_URI == "nxm://unmanaged_game/mods/999/files/1001"
    assert dev_harness.test_nxm_uri == TEST_UNMANAGED_NXM_URI
    assert (
        dev_harness.get_test_nxm_uri("custom_game", "123", "456")
        == "nxm://custom_game/mods/123/files/456"
    )
    assert get_test_nxm_uri() == TEST_UNMANAGED_NXM_URI


def test_fixtures_fake_download_jobs() -> None:
    """Verify synthetic multi-gigabyte downloads meet size and queue requirements."""
    jobs = create_fake_download_jobs()
    assert len(jobs) == 2

    job_5gb = jobs[0]
    job_25gb = jobs[1]

    # Enforce game-agnostic synthetic game domain
    assert job_5gb.game_domain == "test_game"
    assert job_25gb.game_domain == "test_game"

    # Multi-gigabyte exact sizes
    assert job_5gb.total_bytes == 5 * 1024 * 1024 * 1024
    assert job_25gb.total_bytes == 25 * 1024 * 1024 * 1024

    # Status and initial speed
    assert job_5gb.status == "Downloading"
    assert job_5gb.speed_bytes_per_sec > 0
    assert job_5gb.downloaded_bytes > 0

    assert job_25gb.status == "Queued"
    assert job_25gb.speed_bytes_per_sec == 0.0
    assert job_25gb.downloaded_bytes == 0


def test_fixtures_fake_activity_feed() -> None:
    """Verify synthetic activity feed contains required categories and timestamped records."""
    feed = create_fake_activity_feed("test_game")
    assert len(feed) >= 5

    categories = {act["category_name"] for act in feed}
    assert "UPDATE" in categories
    assert "MAIN" in categories
    assert "NEW_MAIN_BRANCH" in categories
    assert "FILE_DEMOTED" in categories
    assert "FILE_ARCHIVED" in categories

    for act in feed:
        assert act["game_id"] == "test_game"
        assert act["file_id"].startswith("dev_act_")
        assert act["uploaded_timestamp"] > 0
        assert act["file_size"] > 0
        assert act["is_dismissed"] == 0


def test_dev_harness_download_simulation_lifecycle() -> None:
    """Verify simulation runner updates progress, respects pause, cancel, and completion."""
    import threading

    mock_downloader = MagicMock()
    mock_downloader.jobs = []
    mock_downloader._lock = threading.Lock()

    jobs = dev_harness.inject_fake_downloads(mock_downloader, tick_interval=10.0)
    dev_harness.stop_simulation()  # Stop background thread to test ticks deterministically
    assert len(jobs) == 2
    assert len(mock_downloader.jobs) == 2

    job_active = jobs[0]
    initial_bytes = job_active.downloaded_bytes

    # Deterministic tick: advances bytes
    dev_harness.tick_simulation(mock_downloader, tick_interval=0.5)
    assert job_active.downloaded_bytes > initial_bytes
    assert job_active.speed_bytes_per_sec > 0

    # Simulate pause
    job_active.paused = True
    dev_harness.tick_simulation(mock_downloader, tick_interval=0.5)
    assert job_active.status == "Paused"
    assert job_active.speed_bytes_per_sec == 0.0
    bytes_after_pause = job_active.downloaded_bytes

    # Ticking while paused must not increase downloaded bytes
    dev_harness.tick_simulation(mock_downloader, tick_interval=0.5)
    assert job_active.downloaded_bytes == bytes_after_pause

    # Simulate resume
    job_active.paused = False
    job_active.status = "Downloading"
    dev_harness.tick_simulation(mock_downloader, tick_interval=0.5)
    assert job_active.status == "Downloading"
    assert job_active.downloaded_bytes > bytes_after_pause
    assert job_active.speed_bytes_per_sec > 0

    # Simulate cancel on second job
    job_queued = jobs[1]
    job_queued.cancelled = True
    dev_harness.tick_simulation(mock_downloader, tick_interval=0.5)
    assert job_queued.status == "Cancelled"
    assert job_queued.speed_bytes_per_sec == 0.0

    # Test completion callback
    on_complete_mock = MagicMock()
    job_active.on_complete = on_complete_mock
    job_active.downloaded_bytes = job_active.total_bytes - 100
    dev_harness.tick_simulation(mock_downloader, tick_interval=0.5)
    assert job_active.status == "Completed"
    assert job_active.speed_bytes_per_sec == 0.0
    on_complete_mock.assert_called_once_with(job_active)


def test_dmm_update_service_integration() -> None:
    """Verify DmmUpdateService respects dev harness simulation flag."""
    from dunamodmanager.core.services.dmm_update_service import DmmUpdateService

    assert not DmmUpdateService.is_simulation_active()

    dev_harness.set_override("fake_update", True)
    assert DmmUpdateService.is_simulation_active()

    dev_harness.set_override("fake_update", False)
    assert not DmmUpdateService.is_simulation_active()


def test_activity_service_integration(tmp_path) -> None:
    """The dev preview replaces a real scratch feed without losing library identity."""
    from dunamodmanager.core.db import DatabaseManager
    from dunamodmanager.core.services.activity_service import ActivityService

    db = DatabaseManager(tmp_path / "activity.sqlite")
    uid = local_mod_identity(db, "test_game").mod_uid
    db.record_activities([{"game_id": "test_game", "mod_uid": uid, "file_id": "real_db_1"}])
    service = ActivityService(db)
    feed = service.get_feed("test_game")
    assert len(feed) == 1 and feed[0]["mod_uid"] == uid
    assert feed[0]["file_id"] == "real_db_1"
    assert service.get_unread_count("test_game") == 1

    dev_harness.set_override("fake_activity", True)
    fake_feed = service.get_feed("test_game")
    assert len(fake_feed) >= 5
    assert fake_feed[0]["file_id"].startswith("dev_act_")
    assert service.get_unread_count("test_game") == len(fake_feed)
