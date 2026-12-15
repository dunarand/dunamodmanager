import errno
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from dunamodmanager.core.analytics.color_extractor import THEME_PRESETS
from dunamodmanager.core.appearance import BUILTIN_THEMES, InterfacePalette, builtin_palette
from dunamodmanager.core.config import AppConfig
from dunamodmanager.core.state import StateManager
from dunamodmanager.core.utils import persistence_queue


def test_bundled_appearance_palettes_are_readable_and_match_analytics() -> None:
    assert set(BUILTIN_THEMES.values()) == set(THEME_PRESETS)
    for name, chart in THEME_PRESETS.items():
        palette = builtin_palette(name)
        assert palette.accent == chart.primary_accent.to_hex()
        assert palette.has_readable_text, name
        assert InterfacePalette.from_config(palette.to_config(name)) == (name, palette)


@pytest.mark.parametrize("changes", [{"accent": "red;"}, {"dark": "false"}, {"name": " "}])
def test_malformed_custom_theme_is_ignored(changes) -> None:
    palette = builtin_palette("Adwaita Dark")
    assert InterfacePalette.from_config({**palette.to_config("Custom"), **changes}) is None


def test_low_contrast_custom_text_is_rejected() -> None:
    palette = builtin_palette("Adwaita Light")
    low_contrast = replace(palette, window="#ffffff", text="#909090")
    assert InterfacePalette.from_config(low_contrast.to_config("Custom")) is None


def test_palette_keeps_selection_visible_when_accent_matches_surface() -> None:
    palette = InterfacePalette(
        dark=False,
        window="#ffffff",
        surface="#ffffff",
        sidebar="#ffffff",
        text="#000000",
        accent="#ffffff",
    )
    # For neutral colors darkening from white, #949494 is the lightest 3:1 selection.
    assert int(palette.accent_background[1:3], 16) <= 0x94
    assert palette.accent_text == "#000000"


@pytest.mark.parametrize("error_code", [errno.ENOSPC, errno.EACCES])
def test_failed_appearance_save_preserves_settings_and_can_retry(tmp_path, monkeypatch, error_code):
    config = AppConfig(
        config_dir=tmp_path / "prefs", state_manager=StateManager(tmp_path / "state")
    )
    config.locale = "en-US"
    config.smart_update_value = 7
    config.save_settings()
    original = config.settings_path.read_bytes()
    theme_id = "custom:sample"
    library = {theme_id: builtin_palette("Adwaita Dark").to_config("Example")}
    config.enable_background_persistence()

    def fail(*_args, **_kwargs):
        raise OSError(error_code, "could not write settings")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(persistence_queue, "atomic_write_json", fail)
            with pytest.raises(OSError) as error:
                config.save_appearance(theme_id, library)
        assert error.value.errno == error_code
        assert config.appearance_theme == "system"
        assert config.custom_themes == {}
        assert config.settings_path.read_bytes() == original

        config.save_appearance(theme_id, library)
        config.load_settings()
        assert config.appearance_theme == theme_id
        assert config.custom_themes == library
        assert config.smart_update_value == 7

        config.save_appearance("system", {})
        assert json.loads(config.settings_path.read_bytes()) == {"smart_update_value": 7}
    finally:
        config.flush_background_persistence()


@pytest.mark.parametrize("write_fails", [False, True])
def test_ordinary_save_can_finish_while_appearance_write_is_blocked(
    tmp_path, monkeypatch, write_fails
):
    config = AppConfig(
        config_dir=tmp_path / "prefs", state_manager=StateManager(tmp_path / "state")
    )
    config.enable_background_persistence()
    theme_id = "custom:sample"
    library = {theme_id: builtin_palette("Nord").to_config("Example")}
    writing = threading.Event()
    finish_write = threading.Event()
    write_json = persistence_queue.atomic_write_json

    def controlled_write(path, data, **kwargs):
        if path == config.settings_path and not writing.is_set():
            writing.set()
            assert finish_write.wait(timeout=10)
            if write_fails:
                raise OSError(errno.ENOSPC, "could not write appearance")
        write_json(path, data, **kwargs)

    monkeypatch.setattr(persistence_queue, "atomic_write_json", controlled_write)
    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            appearance = workers.submit(config.save_appearance, theme_id, library)
            try:
                assert writing.wait(timeout=5)
                config.smart_update_value = 7
                workers.submit(config.save_settings).result(timeout=5)
                assert not appearance.done()
                assert config.appearance_theme == "system"
            finally:
                finish_write.set()

            if write_fails:
                with pytest.raises(OSError) as error:
                    appearance.result(timeout=5)
                assert error.value.errno == errno.ENOSPC
            else:
                appearance.result(timeout=5)

        config.load_settings()
        assert config.smart_update_value == 7
        assert config.appearance_theme == ("system" if write_fails else theme_id)
        assert config.custom_themes == ({} if write_fails else library)
    finally:
        config.flush_background_persistence()
