"""Observation contracts use synthetic data and fresh display-free interpreters."""

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.unit.core.cli_helpers import (
    GUARD_PROLOGUE,
    UID_A,
    UID_B,
    baseline_database,
    configured_game,
    environment,
    invoke,
    invoke_batch,
    invoke_fresh,
    snapshot,
)


@pytest.fixture
def observation_home(tmp_path):
    home = tmp_path / "observation_home"
    home.mkdir()
    return home


@pytest.mark.parametrize(
    "operation",
    [
        "import socket; socket.create_connection(('127.0.0.1', 9))",
        "import urllib.request; urllib.request.urlopen('https://example.invalid/')",
    ],
)
def test_observation_guard_rejects_network_operations(observation_home, operation):
    probe = (
        GUARD_PROLOGUE
        + "\ntry:\n    "
        + operation
        + "\nexcept AssertionError as error:\n    print(error)\nelse:\n    raise SystemExit(1)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        env=environment(observation_home),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "Forbidden observation network operation" in result.stdout


def test_fresh_profile_never_initializes(observation_home):
    before = snapshot(observation_home)
    s_fresh, r_fresh = invoke_fresh(observation_home, "game", "list")
    assert s_fresh == 0 and r_fresh["data"]["games"] == []
    outcomes = invoke_batch(
        observation_home,
        [
            ("game", "list"),
            ("game", "list", "--available"),
            ("mod", "list"),
            ("game", "info", "unknown_game"),
        ],
    )
    (s_list, r_list), (s_avail, r_avail), (s_mod, r_mod), (s_info, r_info) = outcomes
    assert s_list == 0 and r_list["data"]["games"] == []
    assert s_avail == 0, r_avail
    assert s_mod == 3 and r_mod["error"]["code"] == "game_required"
    assert s_info == 3 and r_info["error"]["code"] == "unknown_game"
    assert snapshot(observation_home) == before
    assert list(observation_home.iterdir()) == []


def test_repeated_inspection_does_not_reconcile_or_rewrite(observation_home):
    configured_game(observation_home)
    baseline_database(observation_home)
    downloads = observation_home / "downloads/test_installation"
    downloads.mkdir(parents=True)
    (downloads / "test.zip").write_bytes(b"registered")
    (downloads / "unregistered.zip").write_bytes(b"unregistered")
    staging = observation_home / f"staging/test_installation/Test_Mod_{UID_A}"
    staging.mkdir(parents=True)
    (staging / ".dmm_staged").write_text("test.zip")
    before = snapshot(observation_home)
    commands = [
        ("game", "list"),
        ("game", "info", "test_game"),
        ("mod", "list"),
        ("mod", "info", UID_A),
    ] * 2 + [
        ("mod", "list", "--state", "staged"),
        ("mod", "list", "--state", "needs-repair"),
    ]
    results = invoke_batch(observation_home, commands)
    for status, result in results[:8]:
        assert status == 0, result
        assert result["data"]["consistency"] == "best_effort"
    status, result = results[8]
    assert status == 0, result
    assert [mod["mod_uid"] for mod in result["data"]["mods"]] == [UID_A]
    archive = result["data"]["mods"][0]["archives"][0]
    assert archive["status"] == "Disabled"
    assert archive["archive_present"] and archive["staged"] and not archive["deployed"]
    assert result["data"]["profile_id"] == "test_profile"
    assert result["data"]["findings"] == [
        {"code": "unregistered_archive", "file_name": "unregistered.zip"}
    ]
    status, repair = results[9]
    assert status == 0 and repair["data"]["mods"][0]["mod_uid"] == UID_B
    assert snapshot(observation_home) == before
    assert not (observation_home / "cache").exists()
    assert not (staging / ".dmm_manifest.json").exists()


def test_offline_installation_retains_configured_game(observation_home):
    game = configured_game(observation_home)
    game.rmdir()
    before = snapshot(observation_home)
    status, result = invoke(observation_home, "game", "info", "test_game")
    assert status == 0, result
    assert result["data"]["configured"] and not result["data"]["available"]
    assert result["data"]["active"]
    assert result["data"]["profile_id"] is None
    assert result["data"]["downloads_dir"] == str(observation_home / "downloads/test_installation")
    assert result["data"]["target_roots"]["external"] == str(observation_home / "data/other_target")
    assert snapshot(observation_home) == before


def test_empty_library_does_not_create_database_or_profile(observation_home):
    configured_game(observation_home)
    before = snapshot(observation_home)
    status, result = invoke(observation_home, "mod", "list")
    assert status == 0, result
    assert result["data"]["mods"] == [] and result["data"]["profile_id"] is None
    assert snapshot(observation_home) == before
    assert not (observation_home / "data").exists()


@pytest.mark.parametrize(
    "path,body,code",
    [
        ("config/dunamodmanager/settings.json", "{", "invalid_configuration"),
        ("config/dunamodmanager/settings.json", "[]", "invalid_configuration"),
        ("state/dunamodmanager/state.json", '{"active_game_id":123}', "invalid_configuration"),
        (
            "state/dunamodmanager/state.json",
            '{"last_update_check_timestamp":"bad"}',
            "invalid_configuration",
        ),
        ("config/dunamodmanager/plugins/test_game.yaml", "{", "invalid_configuration"),
    ],
)
def test_invalid_inputs_are_preserved(observation_home, path, body, code):
    target = observation_home / path
    target.parent.mkdir(parents=True)
    target.write_text(body)
    before = snapshot(observation_home)
    status, result = invoke(observation_home, "game", "list")
    assert status in (1, 3), result
    assert result["error"]["code"] == code
    assert snapshot(observation_home) == before


def test_duplicate_titles_require_uid_not_provider_id(observation_home):
    configured_game(observation_home)
    baseline_database(observation_home)
    (s1, r1), (s2, r2), (s3, r3) = invoke_batch(
        observation_home,
        [
            ("mod", "info", "Test Mod"),
            ("mod", "info", "101"),
            ("mod", "info", UID_A),
        ],
    )
    assert s1 == 3 and r1["error"]["code"] == "ambiguous_mod"
    assert r1["error"]["details"]["candidates"] == [UID_A, UID_B]
    assert s2 == 3 and r2["error"]["code"] == "mod_not_found"
    assert s3 == 0 and r3["data"]["mod"]["provider_mod_id"] == "101"


def test_missing_marker_reports_unknown_without_healing(observation_home):
    configured_game(observation_home)
    baseline_database(observation_home)
    staging = observation_home / f"staging/test_installation/Test_Mod_{UID_A}"
    staging.mkdir(parents=True)
    before = snapshot(observation_home)
    status, result = invoke(observation_home, "mod", "info", UID_A)
    assert status == 0, result
    archive = result["data"]["mod"]["archives"][0]
    assert archive["staged"] is None
    assert archive["deployed"] is None
    assert "staging_marker_missing" in archive["findings"]
    assert snapshot(observation_home) == before and not (staging / ".dmm_staged").exists()


def test_invalid_inspection_arguments_fail_before_loading(observation_home):
    outcomes = invoke_batch(
        observation_home,
        [
            ("mod", "list", "--state", "unknown"),
            ("game", "set-active"),
        ],
    )
    for status, result in outcomes:
        assert status == 2 and result["error"]["code"] == "invalid_arguments"
    assert list(observation_home.iterdir()) == []


def test_readonly_loaders_refuse_persistence_and_preserve_unknown_keys(
    observation_home, monkeypatch
):
    from dunamodmanager.core.config import AppConfig
    from dunamodmanager.core.plugins.overlay import PluginOverlayLoader

    configured_game(observation_home)
    for key, value in environment(observation_home).items():
        monkeypatch.setenv(key, value)
    before = snapshot(observation_home)
    config = AppConfig(read_only=True)
    loader = PluginOverlayLoader(read_only=True)
    assert loader.load_user_overlay_raw("test_game")["domain_name"] == "test_game"
    for action in (
        config.save_settings,
        config.state.save_state,
        lambda: loader.save_plugin_overlay("test_game", {}),
        lambda: loader.reset_plugin_to_default("test_game"),
    ):
        with pytest.raises(PermissionError):
            action()
    assert snapshot(observation_home) == before


def test_permission_failure_is_explicit_and_does_not_rewrite(observation_home, monkeypatch, capsys):
    from dunamodmanager.cli import run

    configured_game(observation_home)
    for key, value in environment(observation_home).items():
        monkeypatch.setenv(key, value)
    before = snapshot(observation_home)
    original_open = Path.open
    original_os_open = os.open

    def denied(path, *args, **kwargs):
        if (
            path.name == "settings.json"
            and path.parent == observation_home / "config/dunamodmanager"
        ):
            raise PermissionError(13, "denied")
        return original_open(path, *args, **kwargs)

    def os_denied(path, *args, **kwargs):
        p = Path(path)
        if p.name == "settings.json" and p.parent == observation_home / "config/dunamodmanager":
            raise PermissionError(13, "denied")
        return original_os_open(path, *args, **kwargs)

    with patch.object(Path, "open", denied), patch("os.open", os_denied):
        assert run(["game", "list", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == {
        "code": "filesystem_error",
        "message": "A required file or directory could not be accessed.",
        "details": {"errno": 13},
    }
    assert snapshot(observation_home) == before


def test_multiple_archive_versions_and_tool_role_are_observed(observation_home):
    configured_game(observation_home)
    path = baseline_database(observation_home)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "INSERT INTO downloaded_archives (game_id,mod_uid,file_id,file_name) "
            "VALUES ('test_game',?,'2','test_v2.zip')",
            (UID_A,),
        )
        conn.execute(
            "INSERT INTO mod_files (game_id,mod_uid,file_id,version) "
            "VALUES ('test_game',?,'1','1.0'), ('test_game',?,'2','2.0')",
            (UID_A, UID_A),
        )
        conn.execute(
            "INSERT INTO registered_tools "
            "(tool_id,game_id,mod_uid,name,executable_path,created_timestamp,updated_timestamp) "
            "VALUES ('test_tool','test_game',?,'Test Tool','test.exe',0,0)",
            (UID_A,),
        )
    before = snapshot(observation_home)
    status, result = invoke(observation_home, "mod", "info", UID_A)
    assert status == 0, result
    mod = result["data"]["mod"]
    assert {a["file_name"]: a["version"] for a in mod["archives"]} == {
        "test.zip": "1.0",
        "test_v2.zip": "2.0",
    }
    assert mod["tools"][0]["tool_id"] == "test_tool"
    assert snapshot(observation_home) == before


def test_unsafe_registered_archive_is_refused(observation_home):
    configured_game(observation_home)
    path = baseline_database(observation_home)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE local_files SET file_name='../outside.zip' WHERE mod_uid=?", (UID_B,))
    before = snapshot(observation_home)
    status, result = invoke(observation_home, "mod", "list")
    assert status == 3 and result["error"]["code"] == "unsafe_path"
    assert snapshot(observation_home) == before


def test_staging_symlink_escape_is_refused(observation_home):
    configured_game(observation_home)
    baseline_database(observation_home)
    external = observation_home / "external_staging"
    external.mkdir()
    (external / ".dmm_staged").write_text("test.zip")
    staging = observation_home / "staging/test_installation"
    staging.mkdir(parents=True)
    (staging / f"Test_Mod_{UID_A}").symlink_to(external, target_is_directory=True)
    before = snapshot(observation_home)
    status, result = invoke(observation_home, "mod", "list")
    assert status == 3 and result["error"]["code"] == "unsafe_path"
    assert snapshot(observation_home) == before


def test_ambiguous_active_game_requires_explicit_domain(observation_home):
    configured_game(observation_home)
    plugins = observation_home / "config/dunamodmanager/plugins"
    other = json.loads((plugins / "test_game.yaml").read_text())
    other.update({"game_id": "other_installation", "domain_name": "other_game"})
    (plugins / "other_game.yaml").write_text(json.dumps(other))
    (s1, r1), (s2, r2) = invoke_batch(
        observation_home,
        [
            ("mod", "list"),
            ("mod", "list", "--game", "test_game"),
        ],
    )
    assert s1 == 3 and r1["error"]["code"] == "ambiguous_game"
    assert s2 == 0 and r2["data"]["game_domain"] == "test_game"


def test_unknown_domain_never_uses_generic_fallback(observation_home):
    configured_game(observation_home)
    status, result = invoke(observation_home, "mod", "list", "--game", "unknown_game")
    assert status == 3 and result["error"]["code"] == "unknown_game"


def test_observation_never_creates_developer_prefix(observation_home, monkeypatch):
    from dunamodmanager.cli import run
    from dunamodmanager.core.dev import dev_harness

    configured_game(observation_home)
    for key, value in environment(observation_home).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("DMM_DEV_MOCK_PROTON", "1")
    monkeypatch.setattr(dev_harness, "_overrides", {})
    before = snapshot(observation_home)
    with patch.object(
        dev_harness, "get_mock_proton_prefix", side_effect=AssertionError("unexpected simulation")
    ):
        assert run(["game", "info", "test_game", "--json"]) == 0
    assert snapshot(observation_home) == before


def test_protocol_like_mod_title_is_not_desktop_routed(observation_home):
    configured_game(observation_home)
    path = baseline_database(observation_home)
    title = "nxm://test_game/test_title"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE mod_metadata SET name=? WHERE mod_uid=?", (title, UID_A))
    status, result = invoke(observation_home, "mod", "info", title)
    assert status == 0 and result["data"]["mod"]["mod_uid"] == UID_A


@pytest.mark.parametrize("body", [b"\xff\xfe", b"x" * 4097])
def test_corrupt_staging_marker_is_preserved(observation_home, body):
    configured_game(observation_home)
    baseline_database(observation_home)
    staging = observation_home / f"staging/test_installation/Test_Mod_{UID_A}"
    staging.mkdir(parents=True)
    (staging / ".dmm_staged").write_bytes(body)
    before = snapshot(observation_home)
    status, result = invoke(observation_home, "mod", "list")
    assert status == 1 and result["error"]["code"] == "invalid_staging_marker"
    assert snapshot(observation_home) == before


@pytest.mark.parametrize("failure", [False, True])
def test_readonly_connection_is_closed_on_completion_and_failure(observation_home, failure):
    from dunamodmanager.core.db.read_only import open_database

    path = baseline_database(observation_home)
    connection = None
    if failure:
        with pytest.raises(RuntimeError):
            with open_database(path) as conn:
                connection = conn
                raise RuntimeError("failure")
    else:
        with open_database(path) as conn:
            connection = conn
            assert conn.execute("SELECT 1").fetchone()[0] == 1
    assert connection is not None
    with pytest.raises(sqlite3.ProgrammingError):
        connection.execute("SELECT 1")


def test_registered_mods_honors_active_profile_override(observation_home):
    configured_game(observation_home)
    path = baseline_database(observation_home)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE local_files SET status='Disabled' WHERE mod_uid=?", (UID_A,))
        conn.execute(
            "INSERT INTO mod_profile_states (game_id, profile_id, mod_uid, file_name, status) "
            "VALUES ('test_game', 'test_profile', ?, 'test.zip', 'Enabled')",
            (UID_A,),
        )
    status, result = invoke(observation_home, "mod", "list")
    assert status == 0
    mod_entry = next(m for m in result["data"]["mods"] if m["mod_uid"] == UID_A)
    assert mod_entry["archives"][0]["status"] == "Enabled"


def test_game_inspection_exposes_artwork_paths_without_mutating_cache(observation_home):
    game = configured_game(observation_home)
    icon_file = game / "game_icon.png"
    icon_file.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        b"\x00\x00\x00\rIHDR"
        b"\x00\x00\x00 \x00\x00\x00 \x08\x02\x00\x00\x00"
        b"\x00\x00\x00\x00"
    )
    plugins_file = observation_home / "config/dunamodmanager/plugins/test_game.yaml"
    plugin_data = json.loads(plugins_file.read_text())
    plugin_data["custom_icon_path"] = icon_file.name
    plugins_file.write_text(json.dumps(plugin_data))

    gen = "a" * 32
    cover_root = observation_home / "cache/dunamodmanager/images/games/originals/test_game"
    (cover_root / gen).mkdir(parents=True)
    original = cover_root / gen / "original"
    thumbnail = cover_root / gen / "thumbnail.png"
    png = icon_file.read_bytes()
    original.write_bytes(png)
    thumbnail.write_bytes(png)
    (cover_root / "current.json").write_text(
        json.dumps(
            {
                "generation": gen,
                "source": "default:None:None",
                "mtime_ns": None,
                "original_size": len(png),
                "thumbnail_size": len(png),
            }
        )
    )

    before = snapshot(observation_home)
    (s_list, r_list), (s_info, r_info) = invoke_batch(
        observation_home,
        [("game", "list"), ("game", "info", "test_game")],
    )
    assert s_list == 0 and s_info == 0
    listed = r_list["data"]["games"][0]
    assert listed["display_name"] == "Test Game"
    assert listed["cover_image_path"] == str(thumbnail)
    assert listed["icon_path"] == str(icon_file)
    assert r_info["data"]["cover_image_path"] == str(thumbnail)
    assert r_info["data"]["icon_path"] == str(icon_file)
    assert snapshot(observation_home) == before
