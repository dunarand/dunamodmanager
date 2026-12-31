"""Contract tests for scenario provisioning, runtime lifetime, and lifecycle."""

from __future__ import annotations

import argparse
import os
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
import requests

from docker.scenarios.scenario_lib.provisioning import (
    provision_scenario_deployment_root,
)
from docker.scenarios.seed_modlist import cmd_list, cmd_phase, cmd_reset, cmd_seed
from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.dev import dev_harness
from dunamodmanager.core.dev.catalog import (
    get_scenario_state,
    get_scenario_state_details,
    set_scenario_state,
)
from dunamodmanager.core.downloader import downloader
from dunamodmanager.core.image_cache import fetch_cover_image_async, is_valid_image
from dunamodmanager.core.image_normalizer import normalize_image_from_file
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.plugins import plugin_registry
from dunamodmanager.core.services.mod_metadata_sync import parse_and_fetch_mods
from dunamodmanager.gui.utils.image_helpers import pixbuf_to_texture


@pytest.fixture(autouse=True)
def _use_ephemeral_archive_port(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DMM_DEV_ARCHIVE_PORT", "0")


# ── 1. Deployment-Root Provisioning Tests ──────────────────────────────────────


def test_provision_deployment_root_matches_detected_steam(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When Steam app matching game is present, bind it as deployment root and persist overlay."""
    fake_home = tmp_path / "home"
    fake_steam_game = tmp_path / "SteamLibrary" / "steamapps" / "common" / "test_game"
    fake_steam_game.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    config.config_dir = fake_home / ".config" / "dunamodmanager"
    config.config_dir.mkdir(parents=True, exist_ok=True)
    plugin_registry.reload_all()

    # Mock Steam detection to return our fake game install
    fake_apps = [
        {
            "name": "test_game",
            "appid": "123456",
            "installdir": "test_game",
            "path": fake_steam_game,
        }
    ]
    monkeypatch.setattr("dunamodmanager.core.steam.find_all_steam_apps", lambda: fake_apps)

    root = provision_scenario_deployment_root("test_game")
    assert root == fake_steam_game.resolve()

    # Verify plugin overlay was saved and reloaded with configured deployment_root
    plugin = plugin_registry.find_plugin("test_game")
    assert plugin is not None
    assert plugin.deployment_root == fake_steam_game.resolve()
    assert config.active_game_id == plugin.domain_name


def test_provision_deployment_root_synthetic_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When no Steam app is found, provision synthetic directory and register generic plugin."""
    fake_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_home))
    config.config_dir = fake_home / ".config" / "dunamodmanager"
    config.config_dir.mkdir(parents=True, exist_ok=True)
    plugin_registry.reload_all()
    monkeypatch.setattr("dunamodmanager.core.steam.find_all_steam_apps", lambda: [])

    custom_synth_dir = tmp_path / "synthetic_games"
    root = provision_scenario_deployment_root(
        "custom_synthetic_game", base_synthetic_dir=custom_synth_dir
    )
    assert root == (custom_synth_dir / "custom_synthetic_game").resolve()
    assert root.is_dir()

    plugin = plugin_registry.find_plugin("custom_synthetic_game")
    assert plugin is not None
    assert plugin.deployment_root == root
    assert config.active_game_id == "custom_synthetic_game"


def test_provision_deployment_root_unwritable_fails_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When target dir is not writable, provisioning raises error before state mutation."""
    fake_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr("dunamodmanager.core.steam.find_all_steam_apps", lambda: [])

    # Mock os.access to simulate non-writable target
    def mock_access(path: Any, mode: int) -> bool:
        if mode == os.W_OK:
            return False
        return True

    monkeypatch.setattr(os, "access", mock_access)

    with pytest.raises(PermissionError, match="not writable"):
        provision_scenario_deployment_root("unwritable_game")


# ── 2. Phase Precedence & Scenario State Tests ─────────────────────────────────


def test_scenario_state_precedence_state_file_wins_over_inherited_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """State file phase changes must never be shadowed by an inherited environment phase."""
    state_dir = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state_dir))
    cat_file = tmp_path / "catalog.yaml"
    cat_file.write_text(
        "scenario: test_phase_prec\ngame_domain: test_game\nmods: []\n", encoding="utf-8"
    )

    # Set state file to 'published'
    set_scenario_state(cat_file, phase="published")

    # Inherit 'installed' in environment (e.g. from container or earlier shell session)
    monkeypatch.setenv("DMM_DEV_SCENARIO", str(cat_file))
    monkeypatch.setenv("DMM_DEV_SCENARIO_PHASE", "installed")

    # State file must win: live phase change across invocations is respected
    path, phase = get_scenario_state()
    assert path == cat_file
    assert phase == "published"


def test_scenario_state_env_fallback_when_no_state_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When no state file exists, fall back to environment variables for unit testing."""
    state_dir = tmp_path / "empty_state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state_dir))
    cat_file = tmp_path / "catalog_env.yaml"
    cat_file.write_text("scenario: test_env\ngame_domain: test_game\nmods: []\n", encoding="utf-8")

    monkeypatch.setenv("DMM_DEV_SCENARIO", str(cat_file))
    monkeypatch.setenv("DMM_DEV_SCENARIO_PHASE", "published")

    path, phase = get_scenario_state()
    assert path == cat_file
    assert phase == "published"


# ── 3. Hot Flag & Opt-Out Tests ────────────────────────────────────────────────


def test_fake_api_explicit_opt_out_wins_over_active_scenario(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicit DMM_DEV_FAKE_API=0 must win even if a scenario is actively seeded."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    cat_file = tmp_path / "cat.yaml"
    cat_file.write_text("scenario: opt_out\ngame_domain: test_game\nmods: []\n", encoding="utf-8")
    set_scenario_state(cat_file, "installed")

    # Enable in-memory scenario
    dev_harness.stop_scenario_runtime()
    dev_harness.setup_scenario_runtime(cat_file)
    assert dev_harness.fake_api is True

    # Explicit opt-out
    monkeypatch.setenv("DMM_DEV_FAKE_API", "0")
    assert dev_harness.fake_api is False

    monkeypatch.setenv("DMM_DEV_FAKE_API", "false")
    assert dev_harness.fake_api is False

    # Cleanup
    dev_harness.stop_scenario_runtime()


def test_inactive_production_startup_remains_inert_without_dev_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With all dev flags unset, setup_scenario_runtime remains inert even if state exists."""
    fake_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_home))
    state_dir = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state_dir))

    # Strip any DMM_DEV_* variables
    for var in list(os.environ):
        if var.startswith("DMM_DEV_"):
            monkeypatch.delenv(var, raising=False)

    cat_file = tmp_path / "stale_scenario.yaml"
    cat_file.write_text(
        "scenario: stale\ngame_domain: test_game\nmods:\n"
        "  - mod_id: 99\n"
        "    name: Stale Mod\n"
        "    revisions:\n"
        "      installed:\n"
        "        version: '1.0.0'\n"
        "        files: []\n",
        encoding="utf-8",
    )
    set_scenario_state(cat_file, "installed")

    dev_harness.stop_scenario_runtime()
    # Call without explicit catalog path, exactly as desktop GUI does
    server = dev_harness.setup_scenario_runtime()

    assert server is None
    assert dev_harness.fake_api is False
    assert dev_harness.is_active is False
    cache_base = fake_home / ".cache" / "dmm-dev"
    assert not cache_base.exists()


def test_explicit_opt_out_stops_running_server_and_deactivates_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicit DMM_DEV_FAKE_API=0 stops running server and clears active scenario runtime."""
    fake_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("DMM_DEV_CONTAINER", "1")
    cat_file = tmp_path / "cat_opt.yaml"
    cat_file.write_text(
        "scenario: opt_test\ngame_domain: test_game\nmods:\n"
        "  - mod_id: 101\n"
        "    name: Mod\n"
        "    revisions:\n"
        "      installed:\n"
        "        version: '1.0.0'\n"
        "        files: []\n",
        encoding="utf-8",
    )

    dev_harness.stop_scenario_runtime()
    server = dev_harness.setup_scenario_runtime(cat_file)
    assert server is not None
    assert server.is_running
    assert dev_harness.fake_api is True

    # Now opt out explicitly
    monkeypatch.setenv("DMM_DEV_FAKE_API", "0")
    dev_harness.sync_scenario_runtime()

    assert dev_harness.fake_api is False
    assert not server.is_running
    assert dev_harness._archive_server is None
    dev_harness.stop_scenario_runtime()


def test_fake_api_hot_flag_no_disk_io(monkeypatch: pytest.MonkeyPatch) -> None:
    """dev_harness.fake_api must not perform disk reads during property evaluation."""
    dev_harness.stop_scenario_runtime()
    dev_harness._scenario_active = True

    # Monkeypatch Path.read_text and json.loads to ensure they are NOT called
    def failing_read(*args, **kwargs):
        raise AssertionError("Disk read detected in hot flag property!")

    monkeypatch.setattr(Path, "read_text", failing_read)
    monkeypatch.setattr(Path, "exists", failing_read)

    assert dev_harness.fake_api is True
    dev_harness.stop_scenario_runtime()


# ── 4. Server Lifetime & Cover Image Delivery Tests ────────────────────────────


def test_scenario_runtime_starts_and_stops_archive_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """setup_scenario_runtime owns archive server lifetime; stop_scenario_runtime stops it."""
    fake_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_home))
    cat_file = tmp_path / "cat_server.yaml"
    cat_file.write_text(
        "scenario: server_test\ngame_domain: test_game\nmods:\n"
        "  - mod_id: 101\n"
        "    name: Mod One\n"
        "    revisions:\n"
        "      installed:\n"
        "        version: '1.0.0'\n"
        "        picture_url: 'http://127.0.0.1:8765/images/test_cover.png'\n"
        "        files: []\n",
        encoding="utf-8",
    )

    dev_harness.stop_scenario_runtime()
    server = dev_harness.setup_scenario_runtime(cat_file)
    assert server is not None
    assert server.is_running
    assert dev_harness.fake_api is True
    assert dev_harness.archive_server_port > 0

    # Ensure synthetic image was generated in images_dir
    cache_base = fake_home / ".cache" / "dmm-dev" / "scenarios" / "server_test" / "archives"
    img_file = cache_base / "images" / "test_cover.png"
    assert img_file.is_file()

    # Stop runtime
    dev_harness.stop_scenario_runtime()
    assert not server.is_running
    assert dev_harness.fake_api is False


def test_scenario_runtime_stop_interleaving_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pending monitor sync blocked on lock cannot reactivate stopped runtime.

    Also verifies live thread reference is preserved and not discarded.
    """
    monkeypatch.setenv("DMM_DEV_CONTAINER", "1")
    cat_file = tmp_path / "cat_interleaving.yaml"
    cat_file.write_text(
        "scenario: interleaving_test\ngame_domain: test_game\nmods: []\n",
        encoding="utf-8",
    )

    dev_harness.stop_scenario_runtime()
    set_scenario_state(cat_file)

    entered = threading.Event()
    finished = threading.Event()
    original_sync = dev_harness.sync_scenario_runtime

    def controlled_sync():
        entered.set()
        try:
            return original_sync()
        finally:
            finished.set()

    monkeypatch.setattr(dev_harness, "sync_scenario_runtime", controlled_sync)

    with dev_harness._scenario_lock:
        server = dev_harness.setup_scenario_runtime(cat_file)
        assert server is not None
        assert entered.wait(timeout=3), "Monitor thread did not enter sync"

        t0 = time.perf_counter()
        dev_harness.stop_scenario_runtime()
        _duration = time.perf_counter() - t0

        # At stop return while caller lock is still held:
        # Runtime is deactivated, server is stopped, fake_api is False
        assert dev_harness._archive_server is None
        assert dev_harness.fake_api is False
        # The live thread reference was NOT abandoned or discarded as None while alive
        assert dev_harness._scenario_monitor_thread is not None
        assert dev_harness._scenario_monitor_thread.is_alive()

    # Once lock is released, pending synchronization completes
    assert finished.wait(timeout=3), "Pending synchronization did not finish"

    # Pending sync must NOT have reactivated the stopped runtime
    assert dev_harness._archive_server is None
    assert dev_harness.fake_api is False
    assert not dev_harness._scenario_active

    # Subsequent or final stop cleanly reaps monitor reference
    dev_harness.stop_scenario_runtime()
    assert dev_harness._scenario_monitor_thread is None


def test_scenario_runtime_repeated_stop_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Calling stop_scenario_runtime repeatedly is safe, idempotent, and leaves runtime clean."""
    monkeypatch.setenv("DMM_DEV_CONTAINER", "1")
    cat_file = tmp_path / "cat_repeated.yaml"
    cat_file.write_text(
        "scenario: repeated_test\ngame_domain: test_game\nmods: []\n",
        encoding="utf-8",
    )

    dev_harness.stop_scenario_runtime()
    server = dev_harness.setup_scenario_runtime(cat_file)
    assert server is not None
    assert server.is_running
    assert dev_harness.fake_api is True
    assert dev_harness._scenario_monitor_thread is not None

    # First stop
    dev_harness.stop_scenario_runtime()
    assert dev_harness._archive_server is None
    assert dev_harness.fake_api is False
    assert dev_harness._scenario_monitor_thread is None
    assert not dev_harness._scenario_active

    # Second stop (idempotent no-op)
    dev_harness.stop_scenario_runtime()
    assert dev_harness._archive_server is None
    assert dev_harness.fake_api is False
    assert dev_harness._scenario_monitor_thread is None

    # Third stop
    dev_harness.stop_scenario_runtime()
    assert dev_harness._archive_server is None
    assert dev_harness.fake_api is False


def test_scenario_runtime_intentional_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stopping runtime and calling setup_scenario_runtime again cleanly restarts all resources."""
    monkeypatch.setenv("DMM_DEV_CONTAINER", "1")
    cat_a = tmp_path / "cat_restart_a.yaml"
    cat_a.write_text(
        "scenario: restart_a\ngame_domain: test_game\nmods: []\n",
        encoding="utf-8",
    )
    cat_b = tmp_path / "cat_restart_b.yaml"
    cat_b.write_text(
        "scenario: restart_b\ngame_domain: test_game\nmods: []\n",
        encoding="utf-8",
    )

    dev_harness.stop_scenario_runtime()
    set_scenario_state(cat_a)

    # Initial setup
    server_a = dev_harness.setup_scenario_runtime(cat_a)
    assert server_a is not None
    assert server_a.is_running
    assert dev_harness.fake_api is True
    assert dev_harness._active_scenario_name == "restart_a"
    thread_a = dev_harness._scenario_monitor_thread
    assert thread_a is not None and thread_a.is_alive()

    # Stop runtime
    dev_harness.stop_scenario_runtime()
    assert not server_a.is_running
    assert dev_harness._archive_server is None
    assert dev_harness.fake_api is False
    assert not thread_a.is_alive()
    assert dev_harness._scenario_monitor_thread is None

    # Intentional restart with scenario B
    set_scenario_state(cat_b)
    server_b = dev_harness.setup_scenario_runtime(cat_b)
    assert server_b is not None
    assert server_b.is_running
    assert dev_harness.fake_api is True
    assert dev_harness._active_scenario_name == "restart_b"
    thread_b = dev_harness._scenario_monitor_thread
    assert thread_b is not None and thread_b.is_alive()
    assert thread_b is not thread_a

    # Synchronization works normally on restarted runtime
    assert dev_harness.sync_scenario_runtime() is True

    # Final teardown
    dev_harness.stop_scenario_runtime()
    set_scenario_state(None)
    assert not server_b.is_running
    assert dev_harness._archive_server is None
    assert dev_harness.fake_api is False
    assert dev_harness._scenario_monitor_thread is None


def test_scenario_runtime_normal_stop_joins_outside_lock_promptly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Normal stop joins the monitor outside scenario lock promptly without timeout delay."""
    monkeypatch.setenv("DMM_DEV_CONTAINER", "1")
    cat_file = tmp_path / "cat_normal.yaml"
    cat_file.write_text(
        "scenario: normal_test\ngame_domain: test_game\nmods: []\n",
        encoding="utf-8",
    )

    dev_harness.stop_scenario_runtime()
    server = dev_harness.setup_scenario_runtime(cat_file)
    assert server is not None
    assert server.is_running

    t0 = time.perf_counter()
    dev_harness.stop_scenario_runtime()
    duration = time.perf_counter() - t0

    assert duration < 0.5, f"stop_scenario_runtime took too long: {duration:.3f}s"
    assert dev_harness._archive_server is None
    assert dev_harness._scenario_monitor_thread is None
    assert dev_harness.fake_api is False


def test_cover_image_delivery_never_404s_and_serves_valid_png(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SafeArchiveHandler synthesizes and serves valid PNG bytes for cover requests without 404."""
    import requests

    cache_dir = tmp_path / "archives"
    cache_dir.mkdir(parents=True, exist_ok=True)
    from dunamodmanager.core.dev.archive_server import ArchiveServer

    with ArchiveServer(root_dir=cache_dir, host="127.0.0.1", port=0) as srv:
        port = srv.port
        # Request an image that was NOT pre-existing
        url = f"http://127.0.0.1:{port}/images/dynamic_cover.png"
        resp = requests.get(url, timeout=5)
        assert resp.status_code == 200
        assert resp.headers.get("Content-Type") == "image/png"
        assert resp.content.startswith(b"\x89PNG\r\n\x1a\n")

        # Verify cover decodes cleanly with GdkPixbuf without CRC/IHDR errors
        import gi

        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import GdkPixbuf

        loader = GdkPixbuf.PixbufLoader.new_with_type("png")
        loader.write(resp.content)
        loader.close()
        pix = loader.get_pixbuf()
        assert pix is not None
        assert pix.get_width() == 1
        assert pix.get_height() == 1


def test_scenario_separate_process_catalog_switch_and_archive_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Changing scenario from A to B dynamically updates server root and delivers archives."""
    import requests
    import yaml

    from dunamodmanager.core.dev.archive_builder import build_catalog_archives
    from dunamodmanager.core.dev.catalog import load_scenario_catalog
    from dunamodmanager.core.dev.fake_api import FakeNexusClient
    from dunamodmanager.core.download_destination import validate_download_destination
    from dunamodmanager.core.models import ModSourceType

    fake_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("DMM_DEV_CONTAINER", "1")

    # Build catalogs A and B
    cats: list[Path] = []
    for name in ("cat_a", "cat_b"):
        p = tmp_path / f"{name}.yaml"
        p.write_text(
            yaml.safe_dump(
                {
                    "scenario": name,
                    "game_domain": "test_game",
                    "mods": [
                        {
                            "mod_id": 101,
                            "name": f"Mod {name}",
                            "install": [201],
                            "revisions": {
                                "installed": {
                                    "version": "1.0",
                                    "files": [
                                        {
                                            "file_id": 201,
                                            "file_name": f"{name}_payload.zip",
                                            "version": "1.0",
                                            "layout": {"readme.txt": name},
                                        }
                                    ],
                                }
                            },
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        cat = load_scenario_catalog(p)
        build_catalog_archives(
            cat, base_cache_dir=fake_home / ".cache" / "dmm-dev" / "scenarios" / name / "archives"
        )
        cats.append(p)

    dev_harness.stop_scenario_runtime()
    set_scenario_state(cats[0], "installed")
    server = dev_harness.setup_scenario_runtime()
    assert server is not None
    initial_port = dev_harness.archive_server_port

    client = FakeNexusClient()
    url_a = client.get_download_link("test_game", "101", "201")[0]["URI"]
    source = ModSourceType.NEXUS
    fixture = validate_download_destination(url_a, source)
    production = validate_download_destination("https://files.nexus-cdn.com/archive.zip", source)
    with pytest.raises(ValueError, match="destination is invalid or unauthorized"):
        validate_download_destination(url_a, source, initial=production)
    with pytest.raises(ValueError, match="destination is invalid or unauthorized"):
        validate_download_destination(
            f"http://127.0.0.1:{initial_port}/images/cover.png", source, initial=fixture
        )
    resp_a = requests.get(url_a, timeout=3)
    assert resp_a.status_code == 200
    assert "cat_a" in str(server.root_dir)

    # Simulate separate process switching scenario to catalog B
    set_scenario_state(cats[1], "installed")

    # Fetch download link for catalog B
    with ThreadPoolExecutor(max_workers=1) as pool:
        links_b = pool.submit(client.get_download_link, "test_game", "101", "201").result(3)
    url_b = links_b[0]["URI"]
    assert f":{initial_port}/" in url_b
    assert dev_harness.archive_server_port == initial_port
    assert "cat_b" in str(server.root_dir)

    # Deliver catalog B archive without 404
    resp_b = requests.get(url_b, timeout=3)
    assert resp_b.status_code == 200
    assert len(resp_b.content) > 0

    dev_harness.stop_scenario_runtime()
    with pytest.raises(ValueError, match="destination is invalid or unauthorized"):
        validate_download_destination(url_a, source)


def test_scenario_separate_process_reset_and_reactivation_while_alive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resetting in separate process stops server; subsequent reactivation restarts runtime."""
    import time

    import requests
    import yaml

    from dunamodmanager.core.dev.archive_builder import build_catalog_archives
    from dunamodmanager.core.dev.catalog import load_scenario_catalog
    from dunamodmanager.core.dev.fake_api import FakeNexusClient

    fake_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("DMM_DEV_CONTAINER", "1")

    p = tmp_path / "scenario_reactivate.yaml"
    p.write_text(
        yaml.safe_dump(
            {
                "scenario": "reactivate_test",
                "game_domain": "test_game",
                "mods": [
                    {
                        "mod_id": 303,
                        "name": "Reactivate Mod",
                        "install": [404],
                        "revisions": {
                            "installed": {
                                "version": "1.0",
                                "files": [
                                    {
                                        "file_id": 404,
                                        "file_name": "reactivate.zip",
                                        "version": "1.0",
                                        "layout": {"test.txt": "reactivate"},
                                    }
                                ],
                            }
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    cat = load_scenario_catalog(p)
    build_catalog_archives(
        cat,
        base_cache_dir=fake_home
        / ".cache"
        / "dmm-dev"
        / "scenarios"
        / "reactivate_test"
        / "archives",
    )

    dev_harness.stop_scenario_runtime()
    set_scenario_state(p, "installed")
    server = dev_harness.setup_scenario_runtime()
    assert server is not None
    assert server.is_running
    assert dev_harness.fake_api is True

    client = FakeNexusClient()
    url_init = client.get_download_link("test_game", "303", "404")[0]["URI"]
    assert requests.get(url_init, timeout=3).status_code == 200

    def wait_until(predicate: Any, timeout: float = 2.0) -> bool:
        event = threading.Event()
        start = time.monotonic()
        while time.monotonic() - start < timeout:
            if predicate():
                return True
            event.wait(0.01)
        return bool(predicate())

    # 1. Reset in separate process (clear scenario state file)
    set_scenario_state(None)
    assert wait_until(lambda: not dev_harness.fake_api and not server.is_running)

    assert dev_harness.fake_api is False
    assert not server.is_running
    assert dev_harness._archive_server is None
    # HTTP requests to old URL must fail
    with pytest.raises(requests.RequestException):
        requests.get(url_init, timeout=1)

    # 2. Reactivation while application process remains alive
    set_scenario_state(p, "installed")
    assert wait_until(lambda: dev_harness.fake_api and dev_harness.archive_server_port > 0)

    assert dev_harness.fake_api is True
    assert dev_harness.archive_server_port > 0
    new_url = client.get_download_link("test_game", "303", "404")[0]["URI"]
    resp_new = requests.get(new_url, timeout=3)
    assert resp_new.status_code == 200

    dev_harness.stop_scenario_runtime()


# ── 5. Full Multi-Invocation Scenario Lifecycle Test ──────────────────────────


def test_scenario_full_lifecycle_across_invocations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prove seed -> GUI/runtime -> published -> update/download -> reset across invocations."""
    fake_home = tmp_path / "home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("DMM_DEV_CONTAINER", "1")
    config.config_dir = fake_home / ".config" / "dunamodmanager"
    config.data_dir = fake_home / ".local" / "share" / "dunamodmanager"
    config.config_dir.mkdir(parents=True, exist_ok=True)
    config.data_dir.mkdir(parents=True, exist_ok=True)
    db_path = config.data_dir / "duna.db"
    config.db_path = db_path
    plugin_registry.reload_all()

    # Mock Steam apps to return our synthetic game install
    fake_game = fake_home / "Steam" / "test_game"
    fake_game.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        "dunamodmanager.core.steam.find_all_steam_apps",
        lambda: [
            {
                "name": "test_game",
                "appid": "123456",
                "installdir": "test_game",
                "path": fake_game,
            }
        ],
    )

    import yaml

    source = Path("docker/scenarios/catalogs/update_chains.yaml")
    catalog = yaml.safe_load(source.read_text(encoding="utf-8"))
    catalog["game_domain"] = "test_game"
    cat_path = tmp_path / "update_chains.yaml"
    cat_path.write_text(yaml.safe_dump(catalog), encoding="utf-8")

    # ── Invocation 1: Seeder Invocaton (seed_modlist.py seed) ─────────────────
    seed_args = argparse.Namespace(
        scenario=str(cat_path),
        count=100,
        force=True,
        mod_ids=None,
        phase="installed",
    )
    seed_rc = cmd_seed(seed_args)
    assert seed_rc == 0

    # Verify state was persisted
    active_cat, active_phase = get_scenario_state()
    assert active_cat == cat_path
    assert active_phase == "installed"

    # Verify deployment root was configured
    plugin = plugin_registry.find_plugin("test_game")
    assert plugin is not None
    assert plugin.deployment_root == fake_game.resolve()

    db = DatabaseManager(db_path)
    mgr = ModManager(db=db)
    local_mods = mgr.get_local_mods("test_game")
    assert len(local_mods) >= 4

    # ── Invocation 2: GUI / Runtime Startup ───────────────────────────────────
    dev_harness.stop_scenario_runtime()
    # GUI startup runs setup_scenario_runtime()
    server = dev_harness.setup_scenario_runtime()
    assert server is not None
    assert server.is_running
    assert dev_harness.fake_api is True
    assert dev_harness.archive_server_port == server.port

    # Verify cover image fetch succeeds via the owned archive/media server and decodes natively
    u01_mod = next(m for m in local_mods if "U01" in m.get("title", ""))
    cover_event = threading.Event()
    resolved_cover_path: list[Path | None] = []

    def _cover_cb(p: Path | None) -> None:
        resolved_cover_path.append(p)
        cover_event.set()

    # picture_url from catalog is http://127.0.0.1:8765/images/u01_v1.png
    fetch_cover_image_async(
        u01_mod["mod_uid"], u01_mod.get("picture_url"), _cover_cb, dispatcher=lambda f, arg: f(arg)
    )
    assert cover_event.wait(timeout=5)
    assert resolved_cover_path and resolved_cover_path[0] is not None
    cover_file = resolved_cover_path[0]
    assert cover_file.is_file()
    assert is_valid_image(cover_file) is True
    import gi

    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf

    pix = GdkPixbuf.Pixbuf.new_from_file(str(cover_file))
    assert pix is not None and pix.get_width() > 0 and pix.get_height() > 0
    norm_pix = normalize_image_from_file(cover_file)
    assert norm_pix is not None
    tex = pixbuf_to_texture(norm_pix)
    assert tex is not None and tex.get_width() > 0 and tex.get_height() > 0

    # ── Invocation 2b: Port Fallback Verification ─────────────────────────────
    # Stop active runtime and occupy default archive port 8765 to trigger automatic port fallback
    dev_harness.stop_scenario_runtime()
    monkeypatch.delenv("DMM_DEV_ARCHIVE_PORT", raising=False)
    dummy_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    dummy_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        try:
            dummy_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except OSError:
            pass
    for _ in range(50):
        try:
            dummy_sock.bind(("127.0.0.1", 8765))
            break
        except OSError:
            threading.Event().wait(0.02)
    dummy_sock.listen(1)
    try:
        server_fb = dev_harness.setup_scenario_runtime()
        assert server_fb is not None
        fallback_port = dev_harness.archive_server_port
        assert fallback_port != 8765
        assert fallback_port > 0

        from dunamodmanager.core.api import nexus_client

        fb_links = nexus_client.get_download_link("test_game", "900101", "1001")
        assert len(fb_links) >= 1
        assert f":{fallback_port}/" in fb_links[0]["URI"]
        resp_fb = requests.get(fb_links[0]["URI"], timeout=5)
        assert resp_fb.status_code == 200
    finally:
        dummy_sock.close()
        dev_harness.stop_scenario_runtime()
        server = dev_harness.setup_scenario_runtime()
        assert server is not None
        assert server.is_running
        assert dev_harness.archive_server_port > 0

    # ── Invocation 3: Phase Shift (seed_modlist.py phase --set published) ─────
    # Run in separate invocation: updates scenario state to published
    phase_args = argparse.Namespace(set="published")
    phase_rc = cmd_phase(phase_args)
    assert phase_rc == 0

    # Check that live GUI runtime immediately sees published phase without restart
    _, live_phase = get_scenario_state()
    assert live_phase == "published"

    # ── Invocation 4: Update Check and Download in GUI/Runtime ────────────────
    # Scan/check for updates against FakeNexusClient
    parse_and_fetch_mods("test_game", force_fetch=True)
    updated_mods = mgr.get_local_mods("test_game")
    u01_updated = next(m for m in updated_mods if "U01" in m.get("title", ""))
    assert bool(u01_updated.get("is_outdated")) is True
    assert u01_updated.get("update_file_id") == "1002"

    # Download the update through the normal application NXM / downloader service
    mgr.handle_nxm_url("nxm://test_game/mods/900101/files/1002")
    deadline = time.time() + 10.0
    job = None
    poll_event = threading.Event()
    while time.time() < deadline:
        job = next((j for j in downloader.jobs if str(j.file_id) == "1002"), None)
        if job and job.status == "Completed":
            break
        poll_event.wait(0.05)
    assert job is not None
    assert job.status == "Completed"

    # Verify real archive exists in download directory
    dl_dir = config.get_game_download_dir("test_game")
    target_archive = dl_dir / "U01_Streets_v1.1.0.zip"
    assert target_archive.is_file()
    assert target_archive.stat().st_size > 0

    # Stage and enable through normal application services
    mgr.stage_mod(
        "test_game",
        u01_updated["mod_uid"],
        u01_updated["title"],
        file_name="U01_Streets_v1.1.0.zip",
    )
    mgr.enable_mod(
        "test_game",
        u01_updated["mod_uid"],
        u01_updated["title"],
        file_name="U01_Streets_v1.1.0.zip",
    )

    # Verify updated mod is now enabled in database and deployed to deployment root
    status = db.get_local_file_status("test_game", "U01_Streets_v1.1.0.zip")
    assert status == "Enabled"
    deployed_file = fake_game / "archive" / "pc" / "mod" / "u01_streets.archive"
    assert deployed_file.is_file()

    # ── Invocation 5: Scenario Switch to deploy_order ─────────────────────────
    switch_args = argparse.Namespace(
        scenario="deploy_order",
        count=100,
        force=True,
        mod_ids=None,
        phase="installed",
    )
    assert cmd_seed(switch_args) == 0

    # Live runtime syncs and serves new scenario root without restart
    dev_harness.sync_scenario_runtime()
    assert dev_harness._active_scenario_name == "deploy_order"
    from dunamodmanager.core.api import nexus_client

    do_links = nexus_client.get_download_link("test_game", "900401", "4001")
    assert len(do_links) >= 1
    resp_do = requests.get(do_links[0]["URI"], timeout=5)
    assert resp_do.status_code == 200  # HTTP 200 from new scenario root, NOT 404!
    assert len(resp_do.content) > 0

    # ── Invocation 6: Scenario Reset (seed_modlist.py reset) ──────────────────
    reset_args = argparse.Namespace(scenario=None)
    reset_rc = cmd_reset(reset_args)
    assert reset_rc == 0

    # Live runtime detects reset: state unlinked, server stopped, fake_api deactivated
    dev_harness.sync_scenario_runtime()
    active_after_reset, _ = get_scenario_state()
    assert active_after_reset is None
    assert dev_harness._archive_server is None
    assert dev_harness.fake_api is False

    # Teardown through normal application services
    downloader.stop()
    dev_harness.stop_scenario_runtime()


# ── 6. Seeding Failure Boundaries & Recovery Tests ────────────────────────────


def test_seeding_failure_after_provisioning_preserves_previous_usable_scenario(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Failure after provisioning (e.g. archive building error) preserves previous usable scenario.

    1. Scenario A is seeded and fully active on domain 'game_a'.
    2. Scenario B attempts to seed on domain 'game_b', but fails after provisioning.
    3. Failure returns code 1, preserves scenario.json, and restores active_game_id.
    4. Scenario A remains 100% active, installed, and usable.
    """
    import yaml

    fake_home = tmp_path / "home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("DMM_DEV_CONTAINER", "1")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))

    config.config_dir = fake_home / ".config" / "dunamodmanager"
    config.data_dir = fake_home / ".local" / "share" / "dunamodmanager"
    config.config_dir.mkdir(parents=True, exist_ok=True)
    config.data_dir.mkdir(parents=True, exist_ok=True)
    config.db_path = config.data_dir / "duna.db"
    plugin_registry.reload_all()

    # Create Scenario A catalog
    cat_a_path = tmp_path / "scenario_a.yaml"
    cat_a_path.write_text(
        yaml.safe_dump(
            {
                "scenario": "scenario_a",
                "game_domain": "game_a",
                "mods": [
                    {
                        "mod_id": 1001,
                        "name": "Mod Alpha",
                        "install": [1],
                        "revisions": {
                            "installed": {
                                "version": "1.0",
                                "files": [
                                    {
                                        "file_id": 1,
                                        "file_name": "mod_alpha.zip",
                                        "version": "1.0",
                                        "layout": {"alpha.txt": "alpha"},
                                    }
                                ],
                            }
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # Seed Scenario A
    rc_a = cmd_seed(
        argparse.Namespace(
            scenario=str(cat_a_path),
            count=100,
            force=False,
            mod_ids=None,
            phase="installed",
        )
    )
    assert rc_a == 0

    # Verify Scenario A is active and usable
    active_path, active_phase = get_scenario_state()
    assert active_path == cat_a_path
    assert active_phase == "installed"
    assert config.active_game_id == "game_a"
    details_a = get_scenario_state_details()
    assert details_a.get("status") == "ready"

    # Create Scenario B catalog targeting a different domain 'game_b'
    cat_b_path = tmp_path / "scenario_b.yaml"
    cat_b_path.write_text(
        yaml.safe_dump(
            {
                "scenario": "scenario_b",
                "game_domain": "game_b",
                "mods": [
                    {
                        "mod_id": 2001,
                        "name": "Mod Beta",
                        "install": [2],
                        "revisions": {
                            "installed": {
                                "version": "1.0",
                                "files": [
                                    {
                                        "file_id": 2,
                                        "file_name": "mod_beta.zip",
                                        "version": "1.0",
                                        "layout": {"beta.txt": "beta"},
                                    }
                                ],
                            }
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # Injected failure AFTER provisioning (during archive building)
    def failing_build(*args: Any, **kwargs: Any) -> Any:
        raise OSError("Injected disk I/O error during archive generation")

    monkeypatch.setattr(
        "dunamodmanager.core.dev.archive_builder.build_catalog_archives", failing_build
    )

    # Attempt to seed Scenario B
    rc_b = cmd_seed(
        argparse.Namespace(
            scenario=str(cat_b_path),
            count=100,
            force=False,
            mod_ids=None,
            phase="installed",
        )
    )
    assert rc_b == 1

    # Scenario A must be preserved byte-for-byte in state and config
    active_after, phase_after = get_scenario_state()
    assert active_after == cat_a_path
    assert phase_after == "installed"
    assert config.active_game_id == "game_a"
    details_after = get_scenario_state_details()
    assert details_after.get("status") == "ready"

    # cmd_list must confirm Scenario A is still the active, healthy scenario
    capsys.readouterr()
    list_rc = cmd_list(argparse.Namespace())
    assert list_rc == 0
    list_out = capsys.readouterr().out
    assert "Active Scenario: scenario_a.yaml" in list_out
    assert "Active Status:   ready" in list_out
    assert "PARTIAL" not in list_out

    # Clean up Scenario A
    assert cmd_reset(argparse.Namespace(scenario=None)) == 0


def test_seeding_failure_after_provisioning_without_prior_scenario_leaves_clean_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """When no previous scenario was active, failure after provisioning leaves a clean state."""
    import yaml

    fake_home = tmp_path / "home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("DMM_DEV_CONTAINER", "1")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))

    config.config_dir = fake_home / ".config" / "dunamodmanager"
    config.data_dir = fake_home / ".local" / "share" / "dunamodmanager"
    config.config_dir.mkdir(parents=True, exist_ok=True)
    config.data_dir.mkdir(parents=True, exist_ok=True)
    config.db_path = config.data_dir / "duna.db"
    config.active_game_id = "initial_game"
    plugin_registry.reload_all()

    cat_path = tmp_path / "scenario_clean.yaml"
    cat_path.write_text(
        yaml.safe_dump(
            {
                "scenario": "scenario_clean",
                "game_domain": "synth_game",
                "mods": [
                    {
                        "mod_id": 3001,
                        "name": "Mod Clean",
                        "install": [3],
                        "revisions": {
                            "installed": {
                                "version": "1.0",
                                "files": [
                                    {
                                        "file_id": 3,
                                        "file_name": "clean.zip",
                                        "version": "1.0",
                                        "layout": {"clean.txt": "clean"},
                                    }
                                ],
                            }
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "dunamodmanager.core.dev.archive_builder.build_catalog_archives",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("Archive build failure")),
    )

    rc = cmd_seed(
        argparse.Namespace(
            scenario=str(cat_path),
            count=100,
            force=False,
            mod_ids=None,
            phase="installed",
        )
    )
    assert rc == 1

    # State file must remain unlinked and active game restored
    active, _ = get_scenario_state()
    assert active is None
    assert config.active_game_id == "initial_game"

    capsys.readouterr()
    assert cmd_list(argparse.Namespace()) == 0
    assert "Active Scenario: None" in capsys.readouterr().out


def test_seeding_failure_after_installation_begun_leaves_partial_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Mid-seed failure leaves a clearly identified partial state with recovery."""
    import yaml

    from dunamodmanager.core.dev.archive_builder import (
        build_catalog_archives as real_builder,
    )

    fake_home = tmp_path / "home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("DMM_DEV_CONTAINER", "1")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))

    config.config_dir = fake_home / ".config" / "dunamodmanager"
    config.data_dir = fake_home / ".local" / "share" / "dunamodmanager"
    config.config_dir.mkdir(parents=True, exist_ok=True)
    config.data_dir.mkdir(parents=True, exist_ok=True)
    db_path = config.data_dir / "duna.db"
    config.db_path = db_path
    plugin_registry.reload_all()

    cat_path = tmp_path / "scenario_partial.yaml"
    cat_path.write_text(
        yaml.safe_dump(
            {
                "scenario": "scenario_partial",
                "game_domain": "test_domain",
                "mods": [
                    {
                        "mod_id": 4001,
                        "name": "Mod Installed",
                        "install": [10],
                        "revisions": {
                            "installed": {
                                "version": "1.0",
                                "files": [
                                    {
                                        "file_id": 10,
                                        "file_name": "mod_10.zip",
                                        "version": "1.0",
                                        "layout": {"file1.txt": "content1"},
                                    }
                                ],
                            }
                        },
                    },
                    {
                        "mod_id": 4002,
                        "name": "Mod Failing",
                        "install": [20],
                        "revisions": {
                            "installed": {
                                "version": "1.0",
                                "files": [
                                    {
                                        "file_id": 20,
                                        "file_name": "mod_20.zip",
                                        "version": "1.0",
                                        "layout": {"file2.txt": "content2"},
                                    }
                                ],
                            }
                        },
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    def partial_builder(catalog: Any, **kwargs: Any) -> dict[Any, Path]:
        res = real_builder(catalog, **kwargs)
        # Remove mod 4002 from built archives to trigger missing-archive failure during install
        res.pop((4002, 20), None)
        return res

    monkeypatch.setattr(
        "dunamodmanager.core.dev.archive_builder.build_catalog_archives", partial_builder
    )

    # 1. Execute seed - must fail with code 1, NOT 0
    capsys.readouterr()
    rc = cmd_seed(
        argparse.Namespace(
            scenario=str(cat_path),
            count=100,
            force=False,
            mod_ids=None,
            phase="installed",
        )
    )
    assert rc == 1
    seed_out = capsys.readouterr().out
    assert "seeding failed after installation began" in seed_out

    # 2. Verify clearly identified partial state
    active, phase = get_scenario_state()
    assert active == cat_path
    assert phase == "installed"

    details = get_scenario_state_details()
    assert details.get("status") == "partial"
    assert "missing" in str(details.get("error", ""))
    installed = details.get("installed_mods", [])
    failed = details.get("failed_mods", [])
    assert len(installed) == 1
    assert installed[0]["mod_id"] == 4001
    assert len(failed) == 1
    assert failed[0]["mod_id"] == 4002

    # Verify database / filesystem state: mod 4001 was installed, mod 4002 was not
    db = DatabaseManager(db_path)
    mgr = ModManager(db=db)
    local_mods = mgr.get_local_mods("test_domain")
    assert any("Mod Installed" in m.get("title", "") for m in local_mods)
    assert not any("Mod Failing" in m.get("title", "") for m in local_mods)

    # 3. Verify cmd_list clearly reflects partial state
    capsys.readouterr()
    assert cmd_list(argparse.Namespace()) == 0
    list_out = capsys.readouterr().out
    assert "[PARTIAL - SEEDING INCOMPLETE]" in list_out
    assert "Active Status:   partial" in list_out
    assert "[4001] Mod Installed" in list_out
    assert "[4002] Mod Failing" in list_out

    # 4. Verify cmd_phase preserves partial status and warns
    capsys.readouterr()
    assert cmd_phase(argparse.Namespace(set="published")) == 0
    phase_out = capsys.readouterr().out
    assert "remains in a PARTIAL state" in phase_out
    assert get_scenario_state_details().get("status") == "partial"

    # 5. Recovery via seed_modlist.py reset
    capsys.readouterr()
    assert cmd_reset(argparse.Namespace(scenario=None)) == 0
    reset_out = capsys.readouterr().out
    assert "reset complete" in reset_out

    # Everything is clean after reset
    active_reset, _ = get_scenario_state()
    assert active_reset is None
    assert get_scenario_state_details() == {}
    assert len(mgr.get_local_mods("test_domain")) == 0

    capsys.readouterr()
    assert cmd_list(argparse.Namespace()) == 0
    assert "Active Scenario: None" in capsys.readouterr().out

    # 6. Recovery via re-seeding (cmd_seed after repair)
    # First re-seed partially again
    monkeypatch.setattr(
        "dunamodmanager.core.dev.archive_builder.build_catalog_archives", partial_builder
    )
    assert (
        cmd_seed(
            argparse.Namespace(
                scenario=str(cat_path),
                count=100,
                force=False,
                mod_ids=None,
                phase="installed",
            )
        )
        == 1
    )
    assert get_scenario_state_details().get("status") == "partial"

    # Now repair the issue and re-run cmd_seed directly on the partial scenario
    monkeypatch.setattr(
        "dunamodmanager.core.dev.archive_builder.build_catalog_archives", real_builder
    )
    assert (
        cmd_seed(
            argparse.Namespace(
                scenario=str(cat_path),
                count=100,
                force=True,
                mod_ids=None,
                phase="installed",
            )
        )
        == 0
    )

    # Verify scenario is now fully healthy and ready
    reseed_details = get_scenario_state_details()
    assert reseed_details.get("status") == "ready"
    assert reseed_details.get("failed_mods") == []
    assert len(reseed_details.get("installed_mods", [])) == 2

    local_mods_reseeded = mgr.get_local_mods("test_domain")
    assert len(local_mods_reseeded) == 2

    capsys.readouterr()
    assert cmd_list(argparse.Namespace()) == 0
    reseed_list = capsys.readouterr().out
    assert "Active Status:   ready" in reseed_list
    assert "PARTIAL" not in reseed_list

    # Final cleanup
    assert cmd_reset(argparse.Namespace(scenario=None)) == 0


def test_scenario_async_initialization_does_not_block_gtk_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Asynchronous scenario initialization leaves the GTK main loop responsive.

    A slow initialization task running in the background does not stall GLib/GTK dispatch.
    """
    from gi.repository import GLib

    fake_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("DMM_DEV_CONTAINER", "1")

    cat_file = tmp_path / "cat_dispatch.yaml"
    cat_file.write_text(
        "scenario: dispatch_test\ngame_domain: test_domain\nmods:\n"
        "  - mod_id: 201\n"
        "    name: Mod 201\n"
        "    revisions:\n"
        "      installed:\n"
        "        version: '1.0.0'\n"
        "        files: []\n",
        encoding="utf-8",
    )
    set_scenario_state(cat_file)

    dev_harness.stop_scenario_runtime()

    init_started = threading.Event()
    allow_finish = threading.Event()
    real_apply = dev_harness._apply_scenario_catalog

    def controlled_apply(path: Path, cancel: threading.Event | None = None) -> bool:
        init_started.set()
        assert allow_finish.wait(timeout=5.0)
        return real_apply(path, cancel)

    monkeypatch.setattr(dev_harness, "_apply_scenario_catalog", controlled_apply)

    dev_harness.setup_scenario_runtime_async()
    assert init_started.wait(timeout=3.0)

    # While initialization is suspended waiting on allow_finish, dispatch GLib main context
    context = GLib.MainContext.default()
    dispatched = []
    GLib.idle_add(lambda: dispatched.append(True))
    context.iteration(False)

    assert dispatched == [True], "GLib idle callback must dispatch immediately without blocking"

    allow_finish.set()
    assert dev_harness.wait_for_scenario_runtime(timeout=5.0) is True
    assert dev_harness.fake_api is True
    assert dev_harness._archive_server is not None
    dev_harness.stop_scenario_runtime()


def test_scenario_async_initialization_eliminates_duplicate_initialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Multiple startup paths do not duplicate async scenario initialization."""
    fake_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("DMM_DEV_CONTAINER", "1")

    cat_file = tmp_path / "cat_dedup.yaml"
    cat_file.write_text(
        "scenario: dedup_test\ngame_domain: test_domain\nmods: []\n",
        encoding="utf-8",
    )
    set_scenario_state(cat_file)

    dev_harness.stop_scenario_runtime()

    apply_count = 0
    init_started = threading.Event()
    allow_finish = threading.Event()
    real_apply = dev_harness._apply_scenario_catalog

    def counting_apply(path: Path, cancel: threading.Event | None = None) -> bool:
        nonlocal apply_count
        apply_count += 1
        init_started.set()
        assert allow_finish.wait(timeout=5.0)
        return real_apply(path, cancel)

    monkeypatch.setattr(dev_harness, "_apply_scenario_catalog", counting_apply)

    thread1 = dev_harness.setup_scenario_runtime_async()
    assert thread1 is not None
    assert init_started.wait(timeout=3.0)

    thread2 = dev_harness.setup_scenario_runtime_async()
    assert thread2 is thread1, "Must return the existing in-flight initialization thread"
    assert apply_count == 1, "Must not trigger a duplicate apply while in-flight"

    allow_finish.set()
    thread1.join(timeout=3.0)
    assert apply_count == 1

    thread3 = dev_harness.setup_scenario_runtime_async()
    assert thread3 is None
    assert apply_count == 1
    dev_harness.stop_scenario_runtime()


def test_initial_metadata_request_routes_to_fake_api_during_async_init(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Worker thread metadata requests during initialization wait and route to FakeNexusClient."""
    from dunamodmanager.core.api import nexus_client

    fake_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("DMM_DEV_CONTAINER", "1")

    cat_file = tmp_path / "cat_routing.yaml"
    cat_file.write_text(
        "scenario: routing_test\ngame_domain: test_domain\nmods:\n"
        "  - mod_id: 301\n"
        "    name: Scenario Mod 301\n"
        "    revisions:\n"
        "      installed:\n"
        "        version: '1.2.3'\n"
        "        summary: 'Scenario summary'\n"
        "        files: []\n",
        encoding="utf-8",
    )
    set_scenario_state(cat_file)

    dev_harness.stop_scenario_runtime()

    init_started = threading.Event()
    allow_finish = threading.Event()
    real_apply = dev_harness._apply_scenario_catalog

    def delayed_apply(path: Path, cancel: threading.Event | None = None) -> bool:
        init_started.set()
        assert allow_finish.wait(timeout=5.0)
        return real_apply(path, cancel)

    monkeypatch.setattr(dev_harness, "_apply_scenario_catalog", delayed_apply)

    dev_harness.setup_scenario_runtime_async()
    assert init_started.wait(timeout=3.0)

    metadata_result: list[dict] = []
    request_finished = threading.Event()

    def _worker():
        data = nexus_client.get_mod("test_domain", "301")
        metadata_result.append(data)
        request_finished.set()

    worker_thread = threading.Thread(target=_worker)
    worker_thread.start()
    try:
        assert not request_finished.is_set()

        allow_finish.set()
        assert request_finished.wait(timeout=5.0)
    finally:
        allow_finish.set()
        worker_thread.join(timeout=5.0)
        dev_harness.stop_scenario_runtime()

    assert not worker_thread.is_alive(), "Worker thread did not terminate before cleanup finished"
    assert metadata_result, "Worker must have received metadata"
    mod_data = metadata_result[0]
    assert mod_data["name"] == "Scenario Mod 301"
    assert mod_data["version"] == "1.2.3"
    assert mod_data["summary"] == "Scenario summary"


def test_closing_app_during_async_initialization_cannot_leave_or_recreate_resources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closing the application during async initialization cleanly stops and leaves no resources."""
    fake_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("DMM_DEV_CONTAINER", "1")

    cat_file = tmp_path / "cat_close.yaml"
    cat_file.write_text(
        "scenario: close_test\ngame_domain: test_domain\nmods: []\n",
        encoding="utf-8",
    )
    set_scenario_state(cat_file)

    dev_harness.stop_scenario_runtime()

    init_started = threading.Event()
    real_apply = dev_harness._apply_scenario_catalog

    def blocking_apply(path: Path, cancel: threading.Event | None = None) -> bool:
        init_started.set()
        # Simulated slow step responds to init stop event or finish blocker
        dev_harness._scenario_init_stop.wait(timeout=5.0)
        return real_apply(path, cancel)

    monkeypatch.setattr(dev_harness, "_apply_scenario_catalog", blocking_apply)

    thread = dev_harness.setup_scenario_runtime_async()
    assert thread is not None
    assert init_started.wait(timeout=3.0)

    dev_harness.stop_scenario_runtime()

    assert not thread.is_alive()
    assert dev_harness._archive_server is None
    assert dev_harness._scenario_monitor_thread is None
    assert dev_harness.fake_api is False
    assert dev_harness._scenario_runtime_enabled is False


def test_scenario_async_initialization_errors_remain_observable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scenario initialization errors are captured on harness and delivered to error callback."""
    fake_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("DMM_DEV_CONTAINER", "1")

    cat_file = tmp_path / "corrupted_cat.yaml"
    cat_file.write_text("invalid: yaml: [unclosed", encoding="utf-8")
    set_scenario_state(cat_file)

    dev_harness.stop_scenario_runtime()

    captured_errors: list[Exception] = []
    error_event = threading.Event()

    def _on_error(exc: Exception) -> None:
        captured_errors.append(exc)
        error_event.set()

    dev_harness.setup_scenario_runtime_async(on_error=_on_error)
    assert error_event.wait(timeout=3.0)

    assert len(captured_errors) == 1
    assert dev_harness.scenario_init_error is not None
    assert dev_harness.fake_api is False
    assert dev_harness._archive_server is None

    dev_harness.stop_scenario_runtime()


def test_only_primary_app_startup_owns_async_initialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The launcher forwards; only primary application startup dispatches runtime."""
    from dunamodmanager.cli.desktop import _launch_gui
    from dunamodmanager.gui.app import DunaModManagerApp

    fake_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("DMM_DEV_CONTAINER", "1")

    cat_file = tmp_path / "cat_startup.yaml"
    cat_file.write_text(
        "scenario: startup_test\ngame_domain: test_domain\nmods: []\n",
        encoding="utf-8",
    )
    set_scenario_state(cat_file)
    dev_harness.stop_scenario_runtime()

    async_calls = 0
    real_setup_async = dev_harness.setup_scenario_runtime_async

    def tracking_setup_async(*args, **kwargs):
        nonlocal async_calls
        async_calls += 1
        return real_setup_async(*args, **kwargs)

    monkeypatch.setattr(dev_harness, "setup_scenario_runtime_async", tracking_setup_async)

    monkeypatch.setattr("dunamodmanager.gui.app.main", lambda *args, **kwargs: 0)
    _launch_gui()
    assert async_calls == 0

    app = DunaModManagerApp()
    monkeypatch.setattr("gi.repository.Adw.Application.do_startup", lambda self: None)
    monkeypatch.setattr("dunamodmanager.gui.app.apply_app_css", lambda: None)
    async_calls_before_startup = async_calls
    try:
        app.do_startup()
        assert async_calls > async_calls_before_startup
    finally:
        app._teardown_runtime()


def test_desktop_launch_boundary_successful_startup_exits_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_launch_gui executes full desktop startup and exits with 0 on normal close."""
    fake_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_home))
    for name in tuple(os.environ):
        if name.startswith("DMM_DEV_"):
            monkeypatch.delenv(name)
    dev_harness.stop_scenario_runtime()

    from gi.repository import GLib

    from dunamodmanager.cli.desktop import _launch_gui
    from dunamodmanager.gui.app import DunaModManagerApp

    real_init = DunaModManagerApp.__init__

    def _auto_closing_init(self: DunaModManagerApp, *args: Any, **kwargs: Any) -> None:
        real_init(self, *args, **kwargs)
        self.connect_after("activate", lambda app: GLib.idle_add(app.quit))

    monkeypatch.setattr(DunaModManagerApp, "__init__", _auto_closing_init)
    monkeypatch.setattr(
        "dunamodmanager.core.manager.ModManager.check_for_dmm_updates",
        lambda *args, **kwargs: None,
    )

    exit_status = _launch_gui()

    assert exit_status == 0
    assert dev_harness.is_scenario_initializing is False


def test_desktop_launch_boundary_injected_window_construction_failure_produces_nonzero_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Failed MainWindow construction produces a nonzero desktop launch status and cleanup."""
    fake_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_home))
    for name in tuple(os.environ):
        if name.startswith("DMM_DEV_"):
            monkeypatch.delenv(name)
    dev_harness.stop_scenario_runtime()

    import dunamodmanager.gui.main_window as mw_mod
    from dunamodmanager.cli.desktop import _launch_gui

    def _failing_main_window(**kwargs: Any) -> Any:
        raise PermissionError("REVIEW_INJECTED_EACCES")

    monkeypatch.setattr(mw_mod, "MainWindow", _failing_main_window)

    exit_status = _launch_gui()

    captured = capsys.readouterr()
    assert exit_status == 1
    assert "Failed to create main window: REVIEW_INJECTED_EACCES" in captured.err
    assert dev_harness.is_scenario_initializing is False


def test_desktop_launch_boundary_async_initialization_failure_produces_nonzero_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Asynchronous scenario initialization error aborts desktop launch with nonzero status."""
    fake_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("DMM_DEV_CONTAINER", "1")

    cat_file = tmp_path / "corrupted_catalog.yaml"
    cat_file.write_text("scenario: [corrupted yaml syntax", encoding="utf-8")
    set_scenario_state(cat_file)
    dev_harness.stop_scenario_runtime()

    try:
        from dunamodmanager.cli.desktop import _launch_gui
        from dunamodmanager.core.logger import get_current_log_file

        exit_status = _launch_gui()

        assert exit_status == 1
        log_file = get_current_log_file()
        assert log_file is not None
        assert "Scenario runtime initialization" in log_file.read_text()
        assert dev_harness.is_scenario_initializing is False
        assert dev_harness._archive_server is None
    finally:
        set_scenario_state(None)
        dev_harness.stop_scenario_runtime()


def test_desktop_launch_boundary_database_initialization_failure_produces_nonzero_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Startup database initialization failure aborts desktop launch with nonzero status."""
    fake_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_home))
    for name in tuple(os.environ):
        if name.startswith("DMM_DEV_"):
            monkeypatch.delenv(name)
    dev_harness.stop_scenario_runtime()

    import sqlite3

    import dunamodmanager.core.db as db_mod
    from dunamodmanager.cli.desktop import _launch_gui

    def _failing_db(*args: Any, **kwargs: Any) -> Any:
        raise sqlite3.OperationalError("SIMULATED_DB_LOCKED")

    monkeypatch.setattr(db_mod, "DatabaseManager", _failing_db)

    from dunamodmanager.core.logger import get_current_log_file

    exit_status = _launch_gui()

    assert exit_status == 1
    log_file = get_current_log_file()
    assert log_file is not None
    assert "Startup database initialization failed: SIMULATED_DB_LOCKED" in log_file.read_text()


def test_startup_smoke_readiness_fails_when_window_not_initialized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Startup readiness assertions fail when application activates without a window."""
    fake_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_home))
    for name in tuple(os.environ):
        if name.startswith("DMM_DEV_"):
            monkeypatch.delenv(name)
    set_scenario_state(None)
    dev_harness.stop_scenario_runtime()

    from gi.repository import GLib

    import dunamodmanager.gui.main_window as mw_mod
    from dunamodmanager.gui.app import DunaModManagerApp

    def _failing_main_window(**kwargs: Any) -> Any:
        raise PermissionError("REVIEW_INJECTED_EACCES")

    monkeypatch.setattr(mw_mod, "MainWindow", _failing_main_window)

    activation_errors: list[Exception] = []

    app = DunaModManagerApp()

    def _on_activate(application: DunaModManagerApp) -> None:
        try:
            assert application.win is not None, (
                "Application activated without an initialized main window"
            )
            assert application.win.is_visible(), "Application main window is not visible"
        except Exception as exc:
            activation_errors.append(exc)
        finally:
            GLib.idle_add(application.quit)

    app.connect_after("activate", _on_activate)
    exit_code = app.run([])

    assert exit_code == 1
    assert len(activation_errors) == 1
    assert isinstance(activation_errors[0], AssertionError)
    assert "Application activated without an initialized main window" in str(activation_errors[0])


@pytest.mark.parametrize("late_error", [False, True])
@pytest.mark.parametrize("restart", ["catalog", "empty", "none"])
@pytest.mark.usefixtures("allow_host_dev_scripts")
def test_cancelled_init_cannot_publish_into_later_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, late_error: bool, restart: str
) -> None:
    """An init worker surviving the stop deadline retains permanent cancellation."""
    import dunamodmanager.core.dev.catalog as catalog_module
    from dunamodmanager.core.dev.harness import DevHarness

    harness = DevHarness()
    old = tmp_path / "old.yaml"
    new = tmp_path / "new.yaml"
    old.write_text("scenario: old_run\ngame_domain: test_game\nmods: []\n")
    new.write_text("scenario: new_run\ngame_domain: test_game\nmods: []\n")
    entered, release = threading.Event(), threading.Event()
    load = catalog_module.load_scenario_catalog
    callbacks: list[object] = []

    def blocked_load(path):
        if path == old:
            entered.set()
            assert release.wait(10)
            if late_error:
                raise ValueError("late failure")
        return load(path)

    monkeypatch.setattr(catalog_module, "load_scenario_catalog", blocked_load)
    first = harness.setup_scenario_runtime_async(
        old, on_ready=lambda: callbacks.append("old ready"), on_error=callbacks.append
    )
    assert first is not None
    try:
        assert entered.wait(3)
        harness.stop_scenario_runtime()
        assert first.is_alive(), "Exercise a worker surviving the bounded join"
        if restart != "none":
            set_scenario_state(new if restart == "catalog" else None)
            second = harness.setup_scenario_runtime_async()
            assert second is not None
            second.join(3)
            assert not second.is_alive()
        server = harness._archive_server
        release.set()
        first.join(3)
        assert not first.is_alive()
        assert callbacks == []
        assert harness.scenario_init_error is None
        assert harness._scenario_init_thread is None
        assert harness._archive_server is server
        assert harness.fake_api is (restart == "catalog")
        assert harness._active_scenario_name == ("new_run" if restart == "catalog" else None)
    finally:
        release.set()
        first.join(3)
        harness.stop_scenario_runtime()


@pytest.mark.parametrize("failure", ["state", "catalog", "covers"])
@pytest.mark.usefixtures("allow_host_dev_scripts")
def test_failed_scenario_initialization_can_be_repaired_and_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    import dunamodmanager.core.dev.harness as harness_module
    from dunamodmanager.core.dev.catalog import get_scenario_state_path
    from dunamodmanager.core.dev.harness import DevHarness

    harness = DevHarness()
    catalog = tmp_path / "repair.yaml"
    valid = "scenario: repaired_run\ngame_domain: test_game\nmods: []\n"
    catalog.write_text(valid)
    set_scenario_state(catalog)
    if failure == "state":
        get_scenario_state_path().write_text("{truncated")
    elif failure == "catalog":
        catalog.write_text("scenario: [broken")
    errors: list[Exception] = []
    ready: list[bool] = []
    try:
        with monkeypatch.context() as patch:
            if failure == "covers":

                def fail_covers(*args, **kwargs):
                    raise OSError(28, "No space left on device")

                patch.setattr(harness_module, "_ensure_catalog_cover_images", fail_covers)
            first = harness.setup_scenario_runtime_async(
                on_ready=lambda: ready.append(True), on_error=errors.append
            )
            assert first is not None
            first.join(3)
            assert not first.is_alive()
        assert len(errors) == 1
        assert harness.scenario_init_error is errors[0]
        assert ready == []
        assert harness._scenario_init_thread is None
        catalog.write_text(valid)
        set_scenario_state(catalog)
        second = harness.setup_scenario_runtime_async(on_ready=lambda: ready.append(True))
        assert second is not None
        second.join(3)
        assert not second.is_alive()
        assert ready == [True]
        assert harness.scenario_init_error is None
        assert harness.fake_api
    finally:
        harness.stop_scenario_runtime()


@pytest.mark.usefixtures("allow_host_dev_scripts")
def test_main_thread_routing_reads_do_not_wait_or_read_scenario_disk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dunamodmanager.core.dev.catalog as catalog_module
    from dunamodmanager.core.api.client import NexusAPIClient
    from dunamodmanager.core.dev.fake_api import FakeNexusClient

    dev_harness.stop_scenario_runtime()
    entered, release = threading.Event(), threading.Event()

    def blocked_state():
        entered.set()
        assert release.wait(10)
        return None, "installed"

    monkeypatch.setattr(catalog_module, "get_scenario_state", blocked_state)
    thread = dev_harness.setup_scenario_runtime_async()
    assert thread is not None
    try:
        assert entered.wait(3)

        def unexpected_wait(*args, **kwargs):
            pytest.fail("MainThread must not wait for scenario initialization")

        monkeypatch.setattr(dev_harness, "wait_for_scenario_runtime", unexpected_wait)
        assert not dev_harness.fake_api
        client = NexusAPIClient()
        assert client._get_dev_delegate() is None
        assert isinstance(client.daily_remaining, int)
        fake = FakeNexusClient()
        assert fake._sync_scenario_catalog() == (None, "installed")
    finally:
        release.set()
        thread.join(3)
        dev_harness.stop_scenario_runtime()


@pytest.mark.usefixtures("allow_host_dev_scripts")
def test_early_cover_waits_for_bound_port_without_environment_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dunamodmanager.core.dev.catalog as catalog_module
    from dunamodmanager.core.dev.archive_server import TINY_PNG

    dev_harness.stop_scenario_runtime()
    # Occupy an ephemeral requested port; runtime must bind a different port.
    with socket.socket() as blocker:
        blocker.bind(("127.0.0.1", 0))
        blocker.listen()
        requested = str(blocker.getsockname()[1])
        monkeypatch.setenv("DMM_DEV_ARCHIVE_PORT", requested)
        catalog = tmp_path / "cover.yaml"
        catalog.write_text(
            "scenario: early_cover\ngame_domain: test_game\nmods:\n"
            "  - mod_id: 777\n    name: Test cover\n"
            "    picture_url: http://127.0.0.1:8765/images/test.png\n"
            "    version: '1.0'\n    files: []\n"
        )
        entered, release, waiting = threading.Event(), threading.Event(), threading.Event()
        load = catalog_module.load_scenario_catalog
        wait = dev_harness.wait_for_scenario_runtime
        results: list[Path | None] = []

        def blocked_load(path):
            entered.set()
            assert release.wait(10)
            return load(path)

        def observed_wait(*args, **kwargs):
            assert threading.current_thread() is not threading.main_thread()
            waiting.set()
            return wait(*args, **kwargs)

        monkeypatch.setattr(catalog_module, "load_scenario_catalog", blocked_load)
        monkeypatch.setattr(dev_harness, "wait_for_scenario_runtime", observed_wait)
        set_scenario_state(catalog)
        init = dev_harness.setup_scenario_runtime_async()
        assert init is not None
        cover = None
        try:
            assert entered.wait(3)
            cover = fetch_cover_image_async(
                "00000000-0000-0000-0000-000000000777",
                "http://127.0.0.1:8765/images/test.png",
                results.append,
                dispatcher=lambda fn, arg: fn(arg),
            )
            assert waiting.wait(3)
            assert results == []
            release.set()
            init.join(3)
            cover.result(timeout=3.0)
            assert cover.done()
            assert not cover.running()
            assert dev_harness.archive_server_port != int(requested)
            assert len(results) == 1 and results[0] is not None
            assert results[0].read_bytes() == TINY_PNG
            assert os.environ["DMM_DEV_ARCHIVE_PORT"] == requested
        finally:
            release.set()
            init.join(3)
            if cover is not None and not cover.done():
                try:
                    cover.result(timeout=3.0)
                except Exception:
                    cover.cancel()
            dev_harness.stop_scenario_runtime()
        assert os.environ["DMM_DEV_ARCHIVE_PORT"] == requested


def test_cover_generation_failure_during_stop_does_not_fire_callbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dunamodmanager.core.dev.harness as harness_module
    from dunamodmanager.core.dev.harness import DevHarness

    harness = DevHarness()
    catalog = tmp_path / "stop_covers.yaml"
    catalog.write_text("scenario: stop_covers\ngame_domain: test_game\nmods: []\n")
    entered = threading.Event()
    callbacks: list[object] = []

    def fail_when_cancelled(*args, **kwargs):
        cancel = harness._scenario_init_stop
        entered.set()
        assert cancel.wait(5)
        raise PermissionError(13, "Cannot write scenario covers")

    monkeypatch.setattr(harness_module, "_ensure_catalog_cover_images", fail_when_cancelled)
    thread = harness.setup_scenario_runtime_async(
        catalog, on_ready=lambda: callbacks.append("ready"), on_error=callbacks.append
    )
    assert thread is not None
    try:
        assert entered.wait(3)
        harness.stop_scenario_runtime()
        thread.join(3)
        assert not thread.is_alive()
        assert callbacks == []
        assert harness.scenario_init_error is None
        assert harness._scenario_init_thread is None
        assert not harness.fake_api
        assert harness._archive_server is None
    finally:
        harness.stop_scenario_runtime()


def test_scenario_error_callback_can_repair_and_start_a_fresh_run(tmp_path: Path) -> None:
    """Retry requested by an error consumer cannot deduplicate to its failed worker."""
    from dunamodmanager.core.dev.harness import DevHarness

    harness = DevHarness()
    catalog = tmp_path / "retry_callback.yaml"
    catalog.write_text("scenario: [broken")
    retries: list[threading.Thread | None] = []
    ready: list[bool] = []

    def repair_and_retry(exc: Exception) -> None:
        catalog.write_text("scenario: callback_retry\ngame_domain: test_game\nmods: []\n")
        retries.append(
            harness.setup_scenario_runtime_async(catalog, on_ready=lambda: ready.append(True))
        )

    first = harness.setup_scenario_runtime_async(catalog, on_error=repair_and_retry)
    assert first is not None
    try:
        first.join(3)
        assert not first.is_alive()
        assert len(retries) == 1
        retry = retries[0]
        assert retry is not None and retry is not first
        retry.join(3)
        assert not retry.is_alive()
        assert ready == [True]
        assert harness.scenario_init_error is None
        assert harness.fake_api
        assert harness._scenario_init_thread is None
    finally:
        harness.stop_scenario_runtime()
