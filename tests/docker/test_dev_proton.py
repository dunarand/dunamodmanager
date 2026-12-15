"""Unit tests for Proton & Steam simulation harness (`dev_harness.mock_proton`).

Ensures synthetic Steam library creation, Proton prefix hierarchy,
and Protontricks availability emulation for modding tools testing.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.dev import dev_harness
from dunamodmanager.core.dev.fixtures import create_synthetic_steam_library
from dunamodmanager.core.plugins.paths import find_proton_prefix
from dunamodmanager.core.services.tool_runner_service import ToolRunnerService
from dunamodmanager.core.steam import parse_acf_manifest


@pytest.fixture(autouse=True)
def isolate_proton_tempdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate synthetic Proton mock directories under per-test tmp_path."""
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))


def test_dev_harness_mock_proton_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flag evaluation via environment variable and runtime overrides."""
    assert not dev_harness.mock_proton
    assert not dev_harness.is_active

    monkeypatch.setenv("DMM_DEV_MOCK_PROTON", "1")
    assert dev_harness.mock_proton
    assert dev_harness.is_active

    dev_harness.set_override("mock_proton", False)
    assert not dev_harness.mock_proton

    dev_harness.set_override("mock_proton", True)
    assert dev_harness.mock_proton


def test_create_synthetic_steam_library(tmp_path: Path) -> None:
    """Synthetic Steam library fixture must create valid VDF, ACF, and Proton hierarchy."""
    app_id = "999999"
    lib_path = create_synthetic_steam_library(
        tmp_path, app_id=app_id, game_name="Test Cyber Game", installdir="TestCyberGame"
    )

    steamapps = lib_path / "steamapps"
    assert (steamapps / "libraryfolders.vdf").is_file()
    acf_path = steamapps / f"appmanifest_{app_id}.acf"
    assert acf_path.is_file()

    # ACF manifest must parse cleanly
    manifest = parse_acf_manifest(acf_path)
    assert manifest is not None
    assert manifest["appid"] == app_id
    assert manifest["name"] == "Test Cyber Game"
    assert manifest["installdir"] == "TestCyberGame"

    # Common folder
    game_dir = steamapps / "common" / "TestCyberGame"
    assert (game_dir / "game_executable.exe").is_file()

    # Proton prefix
    pfx_dir = steamapps / "compatdata" / app_id / "pfx"
    assert (pfx_dir / "drive_c" / "windows" / "system32").is_dir()
    assert (pfx_dir / "drive_c" / "users" / "steamuser" / "AppData" / "Local").is_dir()
    assert (pfx_dir / "version").read_text(encoding="utf-8").strip() == "Proton Experimental"


def test_find_proton_prefix_mocked() -> None:
    """find_proton_prefix must return synthetic prefix when mock_proton is active."""
    mock_plugin = MagicMock()
    mock_plugin.steam_app_id = "999999"
    mock_plugin.deployment_root = Path("/tmp/nonexistent_game_root")

    # Disabled: None
    dev_harness.set_override("mock_proton", False)
    assert find_proton_prefix(mock_plugin) is None

    # Enabled: returns valid directory with Proton hierarchy
    dev_harness.set_override("mock_proton", True)
    pfx = find_proton_prefix(mock_plugin)
    assert pfx is not None
    assert pfx.is_dir()
    assert (pfx / "drive_c" / "windows" / "system32").is_dir()
    assert (pfx / "drive_c" / "users" / "steamuser").is_dir()


def test_protontricks_mocked_availability(monkeypatch: pytest.MonkeyPatch) -> None:
    """ToolRunnerService must report Protontricks available and found when mock_proton is active."""
    # Force which() to return None to simulate system without Protontricks
    monkeypatch.setattr("shutil.which", lambda _cmd: None)

    dev_harness.set_override("mock_proton", False)
    assert not ToolRunnerService.is_protontricks_available()
    assert ToolRunnerService.get_protontricks_path() is None

    dev_harness.set_override("mock_proton", True)
    assert ToolRunnerService.is_protontricks_available()
    path = ToolRunnerService.get_protontricks_path()
    assert path is not None
    assert path.as_posix() == "/usr/bin/protontricks"
