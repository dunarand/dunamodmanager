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
        ("debug_memory", "false"),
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


@pytest.mark.parametrize("enabled", [True, False])
def test_debug_memory_preference_uses_bundled_setting_key(tmp_path: Path, enabled: bool) -> None:
    cfg = AppConfig(config_dir=tmp_path / "config")
    cfg.debug_memory = enabled
    cfg.save_settings()
    saved = json.loads(cfg.settings_path.read_text())
    assert saved.get("debug_memory", False) is enabled
    assert "debug-memory" not in saved
    assert AppConfig(config_dir=cfg.config_dir).debug_memory is enabled


def test_app_config_smart_update_defaults(tmp_path: Path) -> None:
    """Test default values for smart update check settings."""
    with patch("dunamodmanager.core.config.XDG_CONFIG_HOME", tmp_path / "cfg"):
        cfg = AppConfig()
        assert cfg.smart_update_enabled is True
        assert cfg.smart_update_value == 2
        assert cfg.smart_update_unit == "years"
        assert cfg.smart_update_skip_unstaged is True
        assert cfg.last_update_check_timestamp == 0.0
        assert cfg.log_soft_wrap is True


def test_app_config_smart_update_save_and_load(tmp_path: Path) -> None:
    """Test saving and loading smart update settings with config vs state separation."""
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
        cfg.smart_update_enabled = True
        cfg.smart_update_value = 6
        cfg.smart_update_unit = "months"
        cfg.smart_update_skip_unstaged = False
        cfg.last_update_check_timestamp = 1700000000.0
        cfg.log_soft_wrap = False
        cfg.save_settings()

        # Verify settings JSON content (sparse preferences only, no dynamic timestamp)
        with open(cfg.settings_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        assert data["smart_update_value"] == 6
        assert data["smart_update_unit"] == "months"
        assert data["smart_update_skip_unstaged"] is False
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
        assert cfg2.last_update_check_timestamp == 1700000000.0
        assert cfg2.log_soft_wrap is False


def test_smart_update_config_serialization(tmp_path: Path) -> None:
    """Test serialization and loading of new smart update preferences."""
    cfg = AppConfig()
    cfg.config_dir = tmp_path / "cfg"
    cfg.settings_path = cfg.config_dir / "settings.json"

    cfg.smart_update_scheduled_enabled = True
    cfg.smart_update_schedule_interval_hours = 12
    cfg.smart_update_skip_older_versions = True
    cfg.smart_update_skip_unstaged = True
    cfg.last_update_check_timestamp = 1700000000.0
    cfg.save_settings()

    cfg2 = AppConfig()
    cfg2.config_dir = tmp_path / "cfg"
    cfg2.settings_path = cfg2.config_dir / "settings.json"
    cfg2.load_settings()

    assert cfg2.smart_update_scheduled_enabled is True
    assert cfg2.smart_update_schedule_interval_hours == 12
    assert cfg2.smart_update_skip_older_versions is True
    assert cfg2.smart_update_skip_unstaged is True
    assert cfg2.last_update_check_timestamp == 1700000000.0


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


def test_config_new_preferences_persistence(tmp_path):
    settings_file = tmp_path / "settings.json"
    cfg = AppConfig()
    cfg.settings_path = settings_file

    cfg.unstage_previous_version_on_change = False
    cfg.auto_fetch_requirements_on_download = False
    cfg.refetch_requirements_on_update = True
    cfg.save_settings()

    assert settings_file.exists()
    data = json.loads(settings_file.read_text())
    assert data["unstage_previous_version_on_change"] is False
    assert data["auto_fetch_requirements_on_download"] is False
    assert data["refetch_requirements_on_update"] is True

    # Load into new config
    cfg2 = AppConfig()
    cfg2.settings_path = settings_file
    cfg2.load_settings()
    assert cfg2.unstage_previous_version_on_change is False
    assert cfg2.auto_fetch_requirements_on_download is False
    assert cfg2.refetch_requirements_on_update is True


def test_app_config_clean_state_active_game_id_default(tmp_path: Path) -> None:
    """Test that active_game_id defaults to empty string on fresh install."""
    cfg_dir = tmp_path / "cfg"
    data_dir = tmp_path / "data"
    with (
        patch("dunamodmanager.core.config.XDG_CONFIG_HOME", cfg_dir),
        patch("dunamodmanager.core.config.XDG_DATA_HOME", data_dir),
    ):
        cfg = AppConfig()
        assert cfg.get_active_game_id() == ""
        assert not cfg.active_game_id


def test_app_config_activity_feed_history_limit(tmp_path: Path) -> None:
    """Test default, persistence, and loading of activity_feed_history_limit."""
    cfg_dir = tmp_path / "cfg"
    data_dir = tmp_path / "data"
    with (
        patch("dunamodmanager.core.config.XDG_CONFIG_HOME", cfg_dir),
        patch("dunamodmanager.core.config.XDG_DATA_HOME", data_dir),
    ):
        cfg = AppConfig()
        assert cfg.activity_feed_history_limit == 500
        cfg.activity_feed_history_limit = 250
        cfg.save_settings()

        cfg2 = AppConfig()
        assert cfg2.activity_feed_history_limit == 250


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
