import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest

from dunamodmanager.core.config import AppConfig
from dunamodmanager.core.observation import ObservationError
from dunamodmanager.core.state import StateManager
from dunamodmanager.core.utils.atomic_io import atomic_write_json


def test_nexus_fetch_preferences_default_and_sparse_round_trip(tmp_path):
    state = StateManager(tmp_path / "runtime")
    cfg = AppConfig(config_dir=tmp_path / "preferences", state_manager=state)
    assert cfg.nexus_download_fetch_queue_enabled is False
    assert cfg.nexus_download_fetch_window_seconds == 120
    assert cfg.nexus_download_fetch_start_paused is False
    cfg.nexus_download_fetch_queue_enabled = True
    cfg.nexus_download_fetch_window_seconds = 60
    cfg.nexus_download_fetch_start_paused = True
    cfg.save_settings()
    data = json.loads(cfg.settings_path.read_text())
    assert data["nexus_download_fetch_queue_enabled"] is True
    assert data["nexus_download_fetch_window_seconds"] == 60
    reloaded = AppConfig(config_dir=cfg.config_dir, state_manager=state)
    assert reloaded.nexus_download_fetch_queue_enabled is True
    assert reloaded.nexus_download_fetch_start_paused is True
    assert reloaded.nexus_download_fetch_window_seconds == 60
    reloaded.nexus_download_fetch_queue_enabled = False
    reloaded.nexus_download_fetch_window_seconds = 120
    reloaded.nexus_download_fetch_start_paused = False
    reloaded.save_settings()
    data = json.loads(cfg.settings_path.read_text())
    assert "nexus_download_fetch_queue_enabled" not in data
    assert "nexus_download_fetch_window_seconds" not in data
    assert "nexus_download_fetch_start_paused" not in data


@pytest.mark.parametrize("invalid", [0, 59, 3601, True, [], "bad"])
def test_invalid_nexus_fetch_window_preserves_settings(tmp_path, invalid):
    directory = tmp_path / "preferences"
    directory.mkdir()
    path = directory / "settings.json"
    original = json.dumps({"nexus_download_fetch_window_seconds": invalid})
    path.write_text(original)
    cfg = AppConfig(config_dir=directory, state_manager=StateManager(tmp_path / "runtime"))
    cfg.save_settings()
    assert path.read_text() == original
    assert cfg.nexus_download_fetch_window_seconds == 120


@pytest.mark.parametrize("saved", [None, True, False])
def test_application_update_preference_load_and_persist(tmp_path: Path, saved) -> None:
    settings = tmp_path / "preferences"
    settings.mkdir()
    path = settings / "settings.json"
    path.write_text(json.dumps({} if saved is None else {"auto_check_app_updates": saved}))
    state = StateManager(tmp_path / "runtime")
    cfg = AppConfig(config_dir=settings, state_manager=state)
    assert cfg.auto_check_app_updates is (True if saved is None else saved)
    try:
        for enabled in (False, True):
            cfg.enable_background_persistence()
            cfg.auto_check_app_updates = enabled
            cfg.save_settings()
            cfg.flush_background_persistence()
            reloaded = AppConfig(config_dir=settings, state_manager=state)
            assert reloaded.auto_check_app_updates is enabled
    finally:
        cfg.flush_background_persistence()


@pytest.mark.parametrize("error_number", [13, 28])
def test_application_update_preference_failed_save_preserves_file(tmp_path, error_number):
    cfg = AppConfig(
        config_dir=tmp_path / "preferences", state_manager=StateManager(tmp_path / "state")
    )
    cfg.auto_check_app_updates = False
    cfg.save_settings()
    previous = cfg.settings_path.read_bytes()
    cfg.auto_check_app_updates = True
    with patch(
        "dunamodmanager.core.config.atomic_write_json",
        side_effect=OSError(error_number, "write failed"),
    ):
        cfg.save_settings()
    assert cfg.settings_path.read_bytes() == previous
    cfg.load_settings()
    assert cfg.auto_check_app_updates is False


@pytest.mark.parametrize("read_only", [False, True])
def test_game_directories_reject_paths_outside_root(tmp_path, test_plugin, read_only):
    cfg = AppConfig(
        config_dir=tmp_path / "preferences",
        state_manager=StateManager(tmp_path / "state", read_only=read_only),
        read_only=read_only,
    )
    cfg.staging_root = tmp_path / "staging"
    cfg.downloaded_mods_root = tmp_path / "downloads"
    external = tmp_path / "external"
    external.mkdir()
    cfg.staging_root.mkdir()
    (cfg.staging_root / test_plugin.game_id).symlink_to(external, target_is_directory=True)

    error_type = ObservationError if read_only else ValueError
    with pytest.raises(error_type):
        cfg.get_game_staging_dir(test_plugin.game_id)
    for invalid in ("../external/new", str(external / "new")):
        with pytest.raises(error_type):
            cfg.get_game_download_dir(invalid)

    assert not list(external.iterdir())
    assert not cfg.downloaded_mods_root.exists()


@pytest.mark.parametrize("read_only", [False, True])
def test_game_directories_recheck_symlink_containment_after_real_directory(
    tmp_path, test_plugin, read_only
):
    """Real directories resolve cleanly while symlink escapes are always rejected."""
    cfg = AppConfig(
        config_dir=tmp_path / "preferences",
        state_manager=StateManager(tmp_path / "state", read_only=read_only),
        read_only=read_only,
    )
    cfg.staging_root = tmp_path / "staging"
    cfg.staging_root.mkdir()
    real_dir = cfg.staging_root / test_plugin.game_id
    real_dir.mkdir()

    assert cfg.get_game_staging_dir(test_plugin.game_id) == real_dir

    # A symlink staying inside staging_root remains valid.
    internal_target = cfg.staging_root / "_internal_target"
    internal_target.mkdir()
    real_dir.rmdir()
    real_dir.symlink_to(internal_target, target_is_directory=True)
    assert cfg.get_game_staging_dir(test_plugin.game_id) == real_dir

    # Replacing it with a symlink escaping staging_root must be rejected immediately.
    external = tmp_path / "external"
    external.mkdir()
    real_dir.unlink()
    real_dir.symlink_to(external, target_is_directory=True)

    error_type = ObservationError if read_only else ValueError
    with pytest.raises(error_type):
        cfg.get_game_staging_dir(test_plugin.game_id)


def test_gui_persistence_writes_on_worker_and_flushes_latest_state(tmp_path: Path) -> None:
    state = StateManager(tmp_path / "runtime")
    cfg = AppConfig(config_dir=tmp_path / "preferences", state_manager=state)
    main_thread = threading.get_ident()
    write_threads = []

    def write(path, data, **kwargs):
        write_threads.append(threading.get_ident())
        atomic_write_json(path, data, **kwargs)

    cfg.enable_background_persistence()
    try:
        with patch("dunamodmanager.core.utils.persistence_queue.atomic_write_json", write):
            cfg.set_ui_state("sort_column", "Title")
            cfg.smart_update_value = 3
            cfg.save_settings()
            cfg.set_ui_state("sort_column", "Author")
            cfg.flush_background_persistence()
    finally:
        cfg.flush_background_persistence()
    assert write_threads and main_thread not in write_threads
    assert json.loads(state.state_path.read_text())["ui_state"]["sort_column"] == "Author"
    assert json.loads(cfg.settings_path.read_text())["smart_update_value"] == 3


@pytest.mark.parametrize("reload_settings", [True, False])
def test_reload_waits_for_queued_snapshot(tmp_path: Path, reload_settings: bool) -> None:
    state = StateManager(tmp_path / "runtime")
    cfg = AppConfig(config_dir=tmp_path / "preferences", state_manager=state)
    cfg.save_settings()
    cfg.enable_background_persistence()
    queue = state.persistence_queue
    assert queue is not None
    started_write = threading.Event()
    finish_write = threading.Event()
    flushing = threading.Event()
    flush = queue.flush

    def hold_write(path, data, **kwargs):
        started_write.set()
        assert finish_write.wait(timeout=5)
        atomic_write_json(path, data, **kwargs)

    def mark_flush():
        flushing.set()
        flush()

    try:
        with (
            ThreadPoolExecutor() as pool,
            patch("dunamodmanager.core.utils.persistence_queue.atomic_write_json", hold_write),
            patch.object(queue, "flush", mark_flush),
        ):
            cfg.smart_update_value = 8
            cfg.set_ui_state("view", "latest")
            if reload_settings:
                cfg.save_settings()
                cfg.smart_update_value = 100
            cfg.set_ui_state("view", "unsaved", auto_save=False)
            reloaded = pool.submit(cfg.load_settings if reload_settings else state.load_state)
            try:
                assert started_write.wait(timeout=5)
                assert flushing.wait(timeout=5)
            finally:
                finish_write.set()
            reloaded.result(timeout=5)
        assert cfg.get_ui_state("view") == "latest"
        if reload_settings:
            assert cfg.smart_update_value == 8
    finally:
        cfg.flush_background_persistence()


def test_settings_save_waits_for_state_queue_teardown(tmp_path: Path) -> None:
    state = StateManager(tmp_path / "runtime")
    cfg = AppConfig(config_dir=tmp_path / "preferences", state_manager=state)
    cfg.enable_background_persistence()
    queue = state.persistence_queue
    assert queue is not None
    queue_closed = threading.Event()
    finish_close = threading.Event()
    save_waiting_for_state = threading.Event()
    save_thread = None
    close = queue.close
    state_lock = state._lock

    class ObservedLock:
        def __enter__(self):
            if threading.get_ident() == save_thread:
                save_waiting_for_state.set()
            return state_lock.__enter__()

        def __exit__(self, *args):
            return state_lock.__exit__(*args)

    def hold_queue_close():
        close()
        queue_closed.set()
        assert finish_close.wait(timeout=5)

    def save_settings():
        nonlocal save_thread
        save_thread = threading.get_ident()
        cfg.smart_update_value = 8
        cfg.save_settings()

    with (
        ThreadPoolExecutor() as pool,
        patch.object(queue, "close", hold_queue_close),
        patch.object(state, "_lock", ObservedLock()),
    ):
        closing = pool.submit(state.flush_background_persistence)
        try:
            assert queue_closed.wait(timeout=5)
            saving = pool.submit(save_settings)
            assert save_waiting_for_state.wait(timeout=5)
        finally:
            finish_close.set()
        closing.result(timeout=5)
        saving.result(timeout=5)
    assert json.loads(cfg.settings_path.read_text())["smart_update_value"] == 8


@pytest.mark.parametrize(
    ("key", "bad_value"),
    [
        ("cache_disk_limit_mb", None),
        ("staging_root", ["not a path"]),
        ("auto_check_app_updates", "false"),
        ("locale", {}),
        ("custom_steam_libraries", [42]),
        ("log_retention", "invalid"),
    ],
)
def test_invalid_setting_types_keep_defaults_and_preserve_source(
    tmp_path: Path, key: str, bad_value: object
) -> None:
    config_dir = tmp_path / "preferences"
    config_dir.mkdir()
    settings_path = config_dir / "settings.json"
    original = json.dumps({"startup_page": "other", key: bad_value})
    settings_path.write_text(original)

    cfg = AppConfig(config_dir=config_dir, state_manager=StateManager(tmp_path / "runtime"))
    assert cfg.startup_page == "last_game"
    assert cfg.cache_disk_limit_mb == 500
    cfg.smart_update_value = 7
    cfg.save_settings()
    assert settings_path.read_text() == original

    settings_path.write_text('{"log_retention": "0", "smart_update_value": "9"}')
    cfg.load_settings()
    assert cfg.log_retention == "all"
    assert cfg.smart_update_value == 9
    cfg.smart_update_value = 10
    cfg.save_settings()
    assert json.loads(settings_path.read_text())["smart_update_value"] == 10


def test_retired_settings_are_discarded_only_on_save(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    retained = {"future_option": {"value": 1}, "cache_disk_limit_mb": 42}
    original = json.dumps(
        {
            **retained,
            "debug_memory": True,
            "aggressive_cache_eviction": True,
            "api_request_cooldown_seconds": 0,
            "oauth_client_id": "legacy",
        }
    )
    path.write_text(original)
    cfg = AppConfig(config_dir=tmp_path, state_manager=StateManager(tmp_path / "runtime"))
    assert cfg.cache_disk_limit_mb == 42
    assert path.read_text() == original
    assert cfg.save_settings()
    assert json.loads(path.read_text()) == retained


def test_app_config_smart_update_save_and_load(tmp_path: Path) -> None:
    """Test saving and loading preferences with config vs state separation."""
    cfg_dir = tmp_path / "cfg"
    data_dir = tmp_path / "data"
    state_dir = tmp_path / "state"
    with (
        patch("dunamodmanager.core.config.XDG_CONFIG_HOME", cfg_dir),
        patch("dunamodmanager.core.config.XDG_DATA_HOME", data_dir),
        patch("dunamodmanager.core.state.XDG_STATE_HOME", state_dir),
        patch("dunamodmanager.core.config.XDG_STATE_HOME", state_dir),
    ):
        cfg = AppConfig()
        assert cfg.activity_feed_history_limit == 500
        cfg.smart_update_enabled = True
        cfg.smart_update_value = 6
        cfg.smart_update_unit = "months"
        cfg.smart_update_skip_unstaged = False
        cfg.smart_update_scheduled_enabled = True
        cfg.smart_update_schedule_interval_hours = 12
        cfg.smart_update_skip_older_versions = True
        cfg.unstage_previous_version_on_change = False
        cfg.auto_fetch_requirements_on_download = False
        cfg.refetch_requirements_on_update = True
        cfg.activity_feed_history_limit = 250
        cfg.last_update_check_timestamp = 1700000000.0
        cfg.log_soft_wrap = False
        cfg.save_settings()

        # Verify settings JSON content (sparse preferences only, no dynamic timestamp)
        with open(cfg.settings_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        assert data["smart_update_value"] == 6
        assert data["smart_update_unit"] == "months"
        assert data["smart_update_skip_unstaged"] is False
        assert data["smart_update_scheduled_enabled"] is True
        assert data["smart_update_schedule_interval_hours"] == 12
        assert data["smart_update_skip_older_versions"] is True
        assert data["unstage_previous_version_on_change"] is False
        assert data["auto_fetch_requirements_on_download"] is False
        assert data["refetch_requirements_on_update"] is True
        assert data["activity_feed_history_limit"] == 250
        assert data["log_soft_wrap"] is False
        assert "last_update_check_timestamp" not in data

        # Verify state JSON contains dynamic timestamp
        assert cfg.state.state_path.is_file()
        with open(cfg.state.state_path, "r", encoding="utf-8") as sf:
            state_data = json.load(sf)
        assert state_data["last_update_check_timestamp"] == 1700000000.0

        # Load fresh instance and verify public state matches
        cfg2 = AppConfig()
        assert cfg2.smart_update_enabled is True
        assert cfg2.smart_update_value == 6
        assert cfg2.smart_update_unit == "months"
        assert cfg2.smart_update_skip_unstaged is False
        assert cfg2.smart_update_scheduled_enabled is True
        assert cfg2.smart_update_schedule_interval_hours == 12
        assert cfg2.smart_update_skip_older_versions is True
        assert cfg2.unstage_previous_version_on_change is False
        assert cfg2.auto_fetch_requirements_on_download is False
        assert cfg2.refetch_requirements_on_update is True
        assert cfg2.activity_feed_history_limit == 250
        assert cfg2.last_update_check_timestamp == 1700000000.0
        assert cfg2.log_soft_wrap is False


def test_app_config_preserves_unknown_keys(tmp_path: Path) -> None:
    """Test that unknown/future settings in settings.json are preserved."""
    cfg_dir = tmp_path / "cfg"
    data_dir = tmp_path / "data"
    cfg_dir.mkdir(parents=True)
    settings_file = cfg_dir / "dunamodmanager" / "settings.json"
    settings_file.parent.mkdir(parents=True)

    # Write initial settings with extra custom key
    initial = {
        "custom_future_setting": {"nested": 123},
        "another_extra_key": "preserved",
    }
    with open(settings_file, "w", encoding="utf-8") as f:
        json.dump(initial, f)

    with (
        patch("dunamodmanager.core.config.XDG_CONFIG_HOME", cfg_dir),
        patch("dunamodmanager.core.config.XDG_DATA_HOME", data_dir),
    ):
        cfg = AppConfig()

        # Modify a known key and save
        cfg.focus_downloads_on_start = False
        cfg.save_settings()

        # Check that extra keys are still present in the file
        with open(settings_file, "r", encoding="utf-8") as f:
            saved = json.load(f)
        assert saved["custom_future_setting"] == {"nested": 123}
        assert saved["another_extra_key"] == "preserved"
        assert saved["focus_downloads_on_start"] is False


def test_app_config_corrupt_json_fallback(tmp_path: Path) -> None:
    """Test that malformed JSON in settings.json does not raise an exception."""
    cfg_dir = tmp_path / "cfg"
    data_dir = tmp_path / "data"
    cfg_dir.mkdir(parents=True)
    settings_file = cfg_dir / "dunamodmanager" / "settings.json"
    settings_file.parent.mkdir(parents=True)
    settings_file.write_text("{broken json...")

    with (
        patch("dunamodmanager.core.config.XDG_CONFIG_HOME", cfg_dir),
        patch("dunamodmanager.core.config.XDG_DATA_HOME", data_dir),
    ):
        cfg = AppConfig()
        assert cfg.smart_update_enabled is True
        assert cfg.focus_downloads_on_start is True


@pytest.mark.parametrize("source", [b'{"downloaded_mods_root":', b"[]", b"null", b"42", b"\xff"])
def test_invalid_settings_are_preserved_on_subsequent_saves(
    tmp_path: Path, source: bytes, caplog: pytest.LogCaptureFixture
) -> None:
    settings_file = tmp_path / "settings.json"
    settings_file.write_bytes(source)
    cfg = AppConfig(config_dir=tmp_path, state_manager=StateManager(tmp_path / "state"))

    cfg.focus_downloads_on_start = False
    cfg.save_settings()
    cfg.log_soft_wrap = False
    cfg.save_settings()

    assert settings_file.read_bytes() == source
    assert "Refusing to overwrite settings" in caplog.text


def test_unreadable_settings_require_successful_reload_before_saving(tmp_path: Path) -> None:
    import errno

    settings_file = tmp_path / "settings.json"
    original = {
        "downloaded_mods_root": str(tmp_path / "custom-downloads"),
        "custom_future_setting": {"nested": 123},
    }
    settings_file.write_text(json.dumps(original))
    original_bytes = settings_file.read_bytes()
    real_open = open

    def deny_settings(path, *args, **kwargs):
        if Path(path) == settings_file:
            raise PermissionError(errno.EACCES, "Access denied", str(path))
        return real_open(path, *args, **kwargs)

    with patch("dunamodmanager.core.config.open", side_effect=deny_settings):
        cfg = AppConfig(config_dir=tmp_path, state_manager=StateManager(tmp_path / "state"))

    # Even after permissions recover, saving defaults must not replace unread data.
    cfg.focus_downloads_on_start = False
    cfg.save_settings()
    assert settings_file.read_bytes() == original_bytes

    cfg.load_settings()
    assert cfg.downloaded_mods_root == Path(original["downloaded_mods_root"])
    cfg.focus_downloads_on_start = False
    cfg.save_settings()
    saved = json.loads(settings_file.read_text())
    assert saved["downloaded_mods_root"] == original["downloaded_mods_root"]
    assert saved["custom_future_setting"] == original["custom_future_setting"]
    assert saved["focus_downloads_on_start"] is False


def test_repaired_settings_can_be_reloaded_and_saved(tmp_path: Path) -> None:
    settings_file = tmp_path / "settings.json"
    settings_file.write_text("{broken")
    cfg = AppConfig(config_dir=tmp_path, state_manager=StateManager(tmp_path / "state"))

    repaired = {"custom_future_setting": {"nested": 123}, "smart_update_value": 7}
    settings_file.write_text(json.dumps(repaired))
    cfg.save_settings()
    assert json.loads(settings_file.read_text()) == repaired
    cfg.load_settings()
    cfg.focus_downloads_on_start = False
    cfg.save_settings()

    saved = json.loads(settings_file.read_text())
    assert saved["custom_future_setting"] == repaired["custom_future_setting"]
    assert saved["smart_update_value"] == 7
    assert saved["focus_downloads_on_start"] is False


def test_app_config_preserves_custom_roots_containing_pytest(tmp_path: Path) -> None:
    """Custom directory names must not change persistence behavior."""
    cfg_dir = tmp_path / "cfg"
    data_dir = tmp_path / "data"
    cfg_dir.mkdir(parents=True)
    settings_file = cfg_dir / "dunamodmanager" / "settings.json"
    settings_file.parent.mkdir(parents=True)

    custom_roots = {
        "downloaded_mods_root": str(tmp_path / "pytest-library" / "downloads"),
        "staging_root": str(tmp_path / "pytest-library" / "staging"),
    }
    with open(settings_file, "w", encoding="utf-8") as f:
        json.dump(custom_roots, f)

    with (
        patch("dunamodmanager.core.config.XDG_CONFIG_HOME", cfg_dir),
        patch("dunamodmanager.core.config.XDG_DATA_HOME", data_dir),
    ):
        cfg = AppConfig()
        assert cfg.staging_root == Path(custom_roots["staging_root"])
        assert cfg.downloaded_mods_root == Path(custom_roots["downloaded_mods_root"])
        cfg.save_settings()
        saved = json.loads(settings_file.read_text())
        assert saved["staging_root"] == custom_roots["staging_root"]
        assert saved["downloaded_mods_root"] == custom_roots["downloaded_mods_root"]
        reloaded = AppConfig()
        assert reloaded.staging_root == cfg.staging_root
        assert reloaded.downloaded_mods_root == cfg.downloaded_mods_root


def test_app_config_omits_default_staging_root_from_saved_settings(tmp_path: Path) -> None:
    """Ensure standard default staging and download roots are omitted from sparse delta JSON."""
    cfg_dir = tmp_path / "cfg"
    data_dir = tmp_path / "data"
    with (
        patch("dunamodmanager.core.config.XDG_CONFIG_HOME", cfg_dir),
        patch("dunamodmanager.core.config.XDG_DATA_HOME", data_dir),
    ):
        cfg = AppConfig()
        cfg.save_settings()

        with open(cfg.settings_path, "r", encoding="utf-8") as f:
            saved = json.load(f)

        assert "staging_root" not in saved
        assert "downloaded_mods_root" not in saved


def test_app_config_preserves_unknown_settings_and_separate_runtime_state(tmp_path: Path) -> None:
    """Loading preferences preserves extensions and reads runtime state separately."""
    cfg_dir = tmp_path / "cfg"
    data_dir = tmp_path / "data"
    state_dir = tmp_path / "state"
    cfg_dir.mkdir(parents=True)
    settings_file = cfg_dir / "dunamodmanager" / "settings.json"
    settings_file.parent.mkdir(parents=True)

    settings = {
        "extension_settings": {"enabled": True},
        "smart_update_value": 7,
    }
    with open(settings_file, "w", encoding="utf-8") as f:
        json.dump(settings, f)

    with (
        patch("dunamodmanager.core.config.XDG_CONFIG_HOME", cfg_dir),
        patch("dunamodmanager.core.config.XDG_DATA_HOME", data_dir),
        patch("dunamodmanager.core.config.XDG_STATE_HOME", state_dir),
        patch("dunamodmanager.core.state.XDG_STATE_HOME", state_dir),
    ):
        cfg = AppConfig(read_only=False)
        assert json.loads(settings_file.read_text()) == settings
        assert cfg.smart_update_value == 7
        assert cfg.smart_update_enabled
        assert cfg.state.active_game_id is None
        cfg.state.active_game_id = "test_game"
        cfg.save_settings()
        saved = json.loads(settings_file.read_text())
        assert saved["extension_settings"] == settings["extension_settings"]
        assert "active_game_id" not in saved
        cfg = AppConfig()
        assert cfg.state.active_game_id == "test_game"


def test_app_config_and_state_save_handle_oserror_gracefully(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Ensure AppConfig.save_settings() and StateManager.save_state() don't crash on OSError."""
    import errno
    import logging

    from dunamodmanager.core.state import StateManager

    cfg_dir = tmp_path / "cfg"
    data_dir = tmp_path / "data"
    state_dir = tmp_path / "state"

    with (
        patch("dunamodmanager.core.config.XDG_CONFIG_HOME", cfg_dir),
        patch("dunamodmanager.core.config.XDG_DATA_HOME", data_dir),
        patch("dunamodmanager.core.config.XDG_STATE_HOME", state_dir),
        patch("dunamodmanager.core.state.XDG_STATE_HOME", state_dir),
        caplog.at_level(logging.ERROR),
    ):
        cfg = AppConfig()
        state = StateManager()

        with patch(
            "dunamodmanager.core.config.atomic_write_json",
            side_effect=OSError(errno.ENOSPC, "No space"),
        ):
            cfg.save_settings()
        assert "Failed to save settings" in caplog.text

        caplog.clear()
        with patch(
            "dunamodmanager.core.state.atomic_write_json",
            side_effect=OSError(errno.ENOSPC, "No space"),
        ):
            state.save_state()
        assert "Failed to save state" in caplog.text


def test_relative_and_empty_xdg_env_vars_fall_back_to_home(tmp_path: Path) -> None:
    """Empty or relative XDG directory variables fall back to absolute paths under HOME."""
    import os
    import subprocess
    import sys

    home = tmp_path / "home"
    work = tmp_path / "cwd"
    home.mkdir()
    work.mkdir()
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(home),
            "XDG_CONFIG_HOME": "relative_config",
            "XDG_DATA_HOME": "relative_data",
            "XDG_CACHE_HOME": "relative_cache",
            "XDG_STATE_HOME": "",
        }
    )
    script = (
        "import json\n"
        "from dunamodmanager.core.config import AppConfig\n"
        "from dunamodmanager.core.state import StateManager\n"
        "st = StateManager()\n"
        "cfg = AppConfig(state_manager=st)\n"
        "ro = AppConfig(read_only=True)\n"
        "print(json.dumps({\n"
        "    'config_dir': str(cfg.config_dir),\n"
        "    'data_dir': str(cfg.data_dir),\n"
        "    'cache_dir': str(cfg.cache_dir),\n"
        "    'state_dir': str(st.state_dir),\n"
        "    'ro_config_dir': str(ro.config_dir),\n"
        "    'ro_data_dir': str(ro.data_dir),\n"
        "    'ro_cache_dir': str(ro.cache_dir),\n"
        "    'ro_state_dir': str(ro.state.state_dir),\n"
        "}))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=work,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    resolved = json.loads(result.stdout)
    assert resolved["config_dir"] == str(home / ".config" / "dunamodmanager")
    assert resolved["data_dir"] == str(home / ".local" / "share" / "dunamodmanager")
    assert resolved["cache_dir"] == str(home / ".cache" / "dunamodmanager")
    assert resolved["state_dir"] == str(home / ".local" / "state" / "dunamodmanager")
    assert resolved["ro_config_dir"] == resolved["config_dir"]
    assert resolved["ro_data_dir"] == resolved["data_dir"]
    assert resolved["ro_cache_dir"] == resolved["cache_dir"]
    assert resolved["ro_state_dir"] == resolved["state_dir"]


def test_per_file_persistence_errors_and_retry_recovery(tmp_path: Path) -> None:
    """Failed background and synchronous writes retain dirty state until retry succeeds."""
    import errno

    state = StateManager(tmp_path / "runtime")
    cfg = AppConfig(config_dir=tmp_path / "preferences", state_manager=state)
    cfg.auto_tag_adult_content = True
    cfg.set_ui_state("x", 1)
    assert cfg.save_settings() is True
    assert cfg.settings_dirty is False
    assert cfg.state_dirty is False
    assert cfg.get_persistence_errors() == {}

    old_settings = cfg.settings_path.read_bytes()
    old_state = state.state_path.read_bytes()

    # Background failure retains per-file dirty flags and errors.
    cfg.enable_background_persistence()
    cfg.auto_tag_adult_content = False
    cfg.set_ui_state("x", 2, auto_save=False)
    with patch(
        "dunamodmanager.core.utils.persistence_queue.atomic_write_json",
        side_effect=OSError(errno.ENOSPC, "No space left"),
    ):
        assert cfg.save_settings() is True
        with pytest.raises(OSError, match="No space left"):
            cfg.flush_background_persistence()

    assert cfg.settings_path.read_bytes() == old_settings
    assert state.state_path.read_bytes() == old_state
    assert cfg.settings_dirty is True
    assert cfg.state_dirty is True
    errors = cfg.get_persistence_errors()
    assert cfg.settings_path in errors
    assert state.state_path in errors

    # Synchronous failure reports False and keeps dirty state.
    with (
        patch(
            "dunamodmanager.core.config.atomic_write_json",
            side_effect=OSError(errno.ENOSPC, "Still full"),
        ),
        patch(
            "dunamodmanager.core.state.atomic_write_json",
            side_effect=OSError(errno.ENOSPC, "Still full"),
        ),
    ):
        assert cfg.save_settings() is False
    assert cfg.settings_dirty is True
    assert cfg.state_dirty is True

    # State-only failure still returns False and leaves settings clean.
    with patch(
        "dunamodmanager.core.state.atomic_write_json",
        side_effect=OSError(errno.ENOSPC, "State full"),
    ):
        assert cfg.save_settings() is False
    assert cfg.settings_dirty is False
    assert cfg.state_dirty is True
    assert cfg.settings_path not in cfg.get_persistence_errors()
    assert state.state_path in cfg.get_persistence_errors()

    # Successful retry clears all dirty/error state and survives reload.
    assert cfg.save_settings() is True
    assert cfg.settings_dirty is False
    assert cfg.state_dirty is False
    assert cfg.get_persistence_errors() == {}

    reloaded_state = StateManager(tmp_path / "runtime")
    reloaded = AppConfig(config_dir=tmp_path / "preferences", state_manager=reloaded_state)
    assert reloaded.auto_tag_adult_content is False
    assert reloaded.get_ui_state("x") == 2


def test_failed_load_guard_reports_false_and_preserves_bytes_for_both_files(
    tmp_path: Path,
) -> None:
    """Unreadable settings and state block saves, report errors, and recover after reload."""
    import errno

    cfg_dir = tmp_path / "preferences"
    state_dir = tmp_path / "runtime"
    cfg_dir.mkdir()
    state_dir.mkdir()
    settings_path = cfg_dir / "settings.json"
    state_path = state_dir / "state.json"
    custom_staging = tmp_path / "custom-staging"
    settings_path.write_text(json.dumps({"staging_root": str(custom_staging)}))
    state_path.write_text(json.dumps({"ui_state": {"saved": 9}}))
    original_settings = settings_path.read_bytes()
    original_state = state_path.read_bytes()
    real_open = open

    def deny_files(path, *args, **kwargs):
        if Path(path) in (settings_path, state_path):
            raise PermissionError(errno.EACCES, "denied", str(path))
        return real_open(path, *args, **kwargs)

    with (
        patch("dunamodmanager.core.config.open", side_effect=deny_files),
        patch("dunamodmanager.core.state.open", side_effect=deny_files),
    ):
        state = StateManager(state_dir)
        cfg = AppConfig(config_dir=cfg_dir, state_manager=state)

    assert cfg.settings_load_failed is True
    assert state.load_failed is True
    cfg.auto_tag_adult_content = False
    cfg.set_ui_state("saved", 10, auto_save=False)
    assert cfg.save_settings() is False
    assert cfg.settings_dirty is True
    assert cfg.state_dirty is True
    assert settings_path.read_bytes() == original_settings
    assert state_path.read_bytes() == original_state

    cfg.load_settings()
    assert cfg.settings_load_failed is False
    assert state.load_failed is False
    assert cfg.staging_root == custom_staging
    assert cfg.get_ui_state("saved") == 9
    assert cfg.save_settings() is True
    assert cfg.get_persistence_errors() == {}


def test_load_settings_succeeds_after_prior_background_write_error(tmp_path: Path) -> None:
    """A prior background write failure does not block reloading valid settings."""
    import errno

    state = StateManager(tmp_path / "runtime")
    cfg = AppConfig(config_dir=tmp_path / "preferences", state_manager=state)
    cfg.auto_tag_adult_content = True
    assert cfg.save_settings() is True
    cfg.enable_background_persistence()
    queue = state.persistence_queue
    assert queue is not None

    cfg.auto_tag_adult_content = False
    with patch(
        "dunamodmanager.core.utils.persistence_queue.atomic_write_json",
        side_effect=OSError(errno.ENOSPC, "No space"),
    ):
        cfg.save_settings()
        with pytest.raises(OSError, match="No space"):
            queue.flush()

    cfg.load_settings()
    assert cfg.auto_tag_adult_content is True
    assert cfg.settings_dirty is False
    assert cfg.last_settings_save_error is None
    cfg.flush_background_persistence()


def test_ui_state_setter_rejects_non_serializable_values_without_mutating(tmp_path: Path) -> None:
    """AppConfig.ui_state setter validates dicts and JSON serializability before mutating."""
    cfg = AppConfig(
        config_dir=tmp_path / "preferences",
        state_manager=StateManager(tmp_path / "runtime"),
    )
    cfg.ui_state = {"valid": 1}
    with pytest.raises(TypeError):
        cfg.ui_state = ["not", "a", "dict"]  # type: ignore[assignment]
    with pytest.raises(TypeError):
        cfg.ui_state = {"bad": Path("/tmp/example")}
    with pytest.raises(ValueError):
        cfg.ui_state = {"nan": float("nan")}
    assert cfg.ui_state == {"valid": 1}


def test_save_settings_with_closed_queue_falls_back_synchronously(tmp_path: Path) -> None:
    """Saving settings against an already-closed queue falls back to synchronous atomic write."""
    state = StateManager(tmp_path / "runtime")
    cfg = AppConfig(config_dir=tmp_path / "preferences", state_manager=state)
    cfg.enable_background_persistence()
    queue = state.persistence_queue
    assert queue is not None
    queue.close()

    cfg.auto_tag_adult_content = False
    assert cfg.save_settings() is True
    assert cfg.settings_dirty is False
    reloaded = AppConfig(
        config_dir=tmp_path / "preferences",
        state_manager=StateManager(state.state_dir),
    )
    assert reloaded.auto_tag_adult_content is False


def test_save_appearance_with_closed_queue_falls_back_synchronously(tmp_path: Path) -> None:
    """Saving appearance against a closed persistence queue falls back to atomic write."""
    state = StateManager(tmp_path / "runtime")
    cfg = AppConfig(config_dir=tmp_path / "preferences", state_manager=state)
    cfg.enable_background_persistence()
    queue = state.persistence_queue
    assert queue is not None
    queue.close()

    cfg.save_appearance("custom_dark", {"custom_dark": {"name": "Custom Dark"}})
    assert cfg.appearance_theme == "custom_dark"
    assert cfg.settings_dirty is False
    reloaded = AppConfig(
        config_dir=tmp_path / "preferences",
        state_manager=StateManager(state.state_dir),
    )
    assert reloaded.appearance_theme == "custom_dark"
    assert reloaded.custom_themes == {"custom_dark": {"name": "Custom Dark"}}


def test_library_and_game_path_validation_rejects_overlaps_and_relative_paths(
    tmp_path: Path,
) -> None:
    """Overlapping, shared, and relative storage/game paths are rejected before persistence."""
    from dunamodmanager.core.config import validate_game_paths, validate_library_roots
    from dunamodmanager.core.plugins.base import BaseGamePlugin

    cfg = AppConfig(
        config_dir=tmp_path / "config",
        state_manager=StateManager(tmp_path / "state"),
    )
    dl_dir = tmp_path / "downloads"
    st_dir = tmp_path / "staging"
    game_a_dir = tmp_path / "games" / "alpha"
    game_b_dir = tmp_path / "games" / "beta"
    game_a_stg = tmp_path / "alt_staging" / "alpha"

    # Equal and nested library roots
    with pytest.raises(ValueError, match="overlap"):
        validate_library_roots(dl_dir, dl_dir, config_dir=cfg.config_dir, data_dir=cfg.data_dir)
    with pytest.raises(ValueError, match="overlap"):
        validate_library_roots(
            dl_dir, dl_dir / "nested", config_dir=cfg.config_dir, data_dir=cfg.data_dir
        )
    with pytest.raises(ValueError, match="configuration"):
        validate_library_roots(
            cfg.config_dir, st_dir, config_dir=cfg.config_dir, data_dir=cfg.data_dir
        )
    with pytest.raises(ValueError, match="data directory"):
        validate_library_roots(
            cfg.data_dir, st_dir, config_dir=cfg.config_dir, data_dir=cfg.data_dir
        )
    with pytest.raises(ValueError, match="absolute"):
        validate_library_roots(Path("rel_downloads"), st_dir)

    # Disjoint library roots pass
    validate_library_roots(dl_dir, st_dir, config_dir=cfg.config_dir, data_dir=cfg.data_dir)

    cfg.downloaded_mods_root = dl_dir
    cfg.staging_root = st_dir
    game_a = BaseGamePlugin(
        game_id="alpha",
        domain_name="alpha",
        display_name="Alpha Game",
        deployment_root=game_a_dir,
        staging_root=game_a_stg,
    )
    game_b = BaseGamePlugin(
        game_id="beta",
        domain_name="beta",
        display_name="Beta Game",
        deployment_root=game_b_dir,
    )

    # Disjoint game paths pass
    validate_game_paths(game_a, app_config=cfg, other_plugins=[game_b])

    # Game staging overlapping own deployment root fails
    with pytest.raises(ValueError, match="must not overlap"):
        validate_game_paths(
            BaseGamePlugin(
                "alpha", "alpha", "Alpha", deployment_root=game_a_dir, staging_root=game_a_dir
            ),
            app_config=cfg,
        )

    # Shared deployment root across distinct games fails
    with pytest.raises(ValueError, match="overlaps game"):
        validate_game_paths(
            BaseGamePlugin("gamma", "gamma", "Gamma", deployment_root=game_a_dir),
            app_config=cfg,
            other_plugins=[game_a],
        )

    # Relative path in settings.json marks load failed and preserves bytes
    bad_settings = '{"staging_root": "relative_staging", "downloaded_mods_root": "relative_dl"}'
    cfg.settings_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.settings_path.write_text(bad_settings, encoding="utf-8")
    reloaded = AppConfig(
        config_dir=cfg.config_dir,
        state_manager=StateManager(tmp_path / "state_reload"),
    )
    assert reloaded.settings_load_failed is True
    assert reloaded.save_settings() is False
    assert cfg.settings_path.read_text(encoding="utf-8") == bad_settings


def test_game_staging_dir_namespaces_when_plugin_staging_equals_global_root(
    tmp_path: Path,
) -> None:
    """When plugin.staging_root equals global staging_root, per-game staging remains namespaced."""
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.overlay import PluginOverlayLoader
    from dunamodmanager.core.plugins.registry import GamePluginRegistry

    global_staging = tmp_path / "staging"
    global_staging.mkdir()
    loader = PluginOverlayLoader(bundled_dir=tmp_path / "bundled", user_dir=tmp_path / "user")
    registry = GamePluginRegistry(overlay_loader=loader)
    plugin = BaseGamePlugin(
        game_id="sample_game",
        domain_name="sample_game",
        display_name="Sample Game",
        staging_root=global_staging,
    )
    registry.register(plugin)
    cfg = AppConfig(
        config_dir=tmp_path / "config",
        state_manager=StateManager(tmp_path / "state"),
        registry=registry,
    )
    cfg.staging_root = global_staging

    resolved = cfg.get_game_staging_dir("sample_game", create=False)
    assert resolved != global_staging
    assert resolved.resolve().is_relative_to(global_staging.resolve())


def test_configure_native_allocator_applies_mallopt_and_respects_env_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """configure_native_allocator sets ctypes signatures once and respects env/tunable overrides."""
    import ctypes
    import sys
    from unittest.mock import MagicMock

    import dunamodmanager.core.config as cfg_mod

    calls: list[tuple[int, int]] = []

    class _FakeMallopt:
        argtypes: list[object] = []
        restype: object = None

        def __call__(self, param: int, value: int) -> int:
            calls.append((param, value))
            return 1

    fake_libc = MagicMock()
    fake_mallopt = _FakeMallopt()
    fake_libc.mallopt = fake_mallopt

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(cfg_mod, "_allocator_configured", False)
    monkeypatch.setattr(cfg_mod, "_allocator_configured_result", False)
    monkeypatch.delenv("MALLOC_ARENA_MAX", raising=False)
    monkeypatch.delenv("MALLOC_MMAP_THRESHOLD_", raising=False)
    monkeypatch.delenv("MALLOC_TRIM_THRESHOLD_", raising=False)
    monkeypatch.delenv("GLIBC_TUNABLES", raising=False)
    monkeypatch.setattr(ctypes, "CDLL", lambda _name: fake_libc)

    assert cfg_mod.configure_native_allocator() is True
    assert fake_mallopt.argtypes == [ctypes.c_int, ctypes.c_int]
    assert fake_mallopt.restype is ctypes.c_int
    assert calls == [
        (cfg_mod._M_ARENA_MAX, cfg_mod._DEFAULT_NATIVE_ARENA_MAX),
        (cfg_mod._M_MMAP_THRESHOLD, cfg_mod._DEFAULT_NATIVE_MMAP_THRESHOLD),
        (cfg_mod._M_TRIM_THRESHOLD, cfg_mod._DEFAULT_NATIVE_TRIM_THRESHOLD),
    ]

    # Repeated calls are no-ops once configured.
    calls.clear()
    assert cfg_mod.configure_native_allocator() is True
    assert calls == []

    # Empty legacy MALLOC_* variables are ignored by glibc, so mallopt defaults still apply.
    monkeypatch.setattr(cfg_mod, "_allocator_configured", False)
    monkeypatch.setenv("MALLOC_ARENA_MAX", "")
    monkeypatch.setenv("MALLOC_MMAP_THRESHOLD_", "")
    monkeypatch.setenv("MALLOC_TRIM_THRESHOLD_", "")
    assert cfg_mod.configure_native_allocator() is True
    assert calls == [
        (cfg_mod._M_ARENA_MAX, cfg_mod._DEFAULT_NATIVE_ARENA_MAX),
        (cfg_mod._M_MMAP_THRESHOLD, cfg_mod._DEFAULT_NATIVE_MMAP_THRESHOLD),
        (cfg_mod._M_TRIM_THRESHOLD, cfg_mod._DEFAULT_NATIVE_TRIM_THRESHOLD),
    ]

    # Explicit non-empty MALLOC_* overrides suppress the matching mallopt calls.
    calls.clear()
    monkeypatch.setattr(cfg_mod, "_allocator_configured", False)
    monkeypatch.setenv("MALLOC_ARENA_MAX", "4")
    monkeypatch.setenv("MALLOC_TRIM_THRESHOLD_", "262144")
    assert cfg_mod.configure_native_allocator() is True
    assert calls == [(cfg_mod._M_MMAP_THRESHOLD, cfg_mod._DEFAULT_NATIVE_MMAP_THRESHOLD)]

    # Modern GLIBC_TUNABLES entries suppress matching options while ignoring empty values.
    calls.clear()
    monkeypatch.setattr(cfg_mod, "_allocator_configured", False)
    monkeypatch.delenv("MALLOC_ARENA_MAX", raising=False)
    monkeypatch.delenv("MALLOC_MMAP_THRESHOLD_", raising=False)
    monkeypatch.delenv("MALLOC_TRIM_THRESHOLD_", raising=False)
    monkeypatch.setenv(
        "GLIBC_TUNABLES",
        "glibc.malloc.arena_max=4:glibc.malloc.mmap_threshold=:glibc.malloc.trim_threshold=65536",
    )
    assert cfg_mod.configure_native_allocator() is True
    assert calls == [(cfg_mod._M_MMAP_THRESHOLD, cfg_mod._DEFAULT_NATIVE_MMAP_THRESHOLD)]


@pytest.mark.parametrize("failure", ["oserror", "attribute_error", "non_linux"])
def test_configure_native_allocator_caches_false_result_on_failure(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Failures and non-Linux platforms return False on initial and repeated calls."""
    import ctypes
    import sys

    import dunamodmanager.core.config as cfg_mod

    cdll_calls = 0

    def fake_cdll(_name: str) -> object:
        nonlocal cdll_calls
        cdll_calls += 1
        if failure == "oserror":
            raise OSError("libc unavailable")
        return object()

    monkeypatch.setattr(cfg_mod, "_allocator_configured", False)
    monkeypatch.setattr(cfg_mod, "_allocator_configured_result", True)
    monkeypatch.setattr(sys, "platform", "darwin" if failure == "non_linux" else "linux")
    monkeypatch.setattr(ctypes, "CDLL", fake_cdll)

    assert cfg_mod.configure_native_allocator() is False
    assert cfg_mod.configure_native_allocator() is False
    assert cdll_calls == (0 if failure == "non_linux" else 1)
