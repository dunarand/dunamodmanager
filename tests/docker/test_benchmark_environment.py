"""Benchmark lifecycle outcomes in the same disposable environment as the drivers."""

import errno
import json
import sqlite3
import zipfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from docker.scenarios.scenario_lib.benchmark_environment import (
    benchmark_environment,
    benchmark_plugin,
    require_complete,
)
from dunamodmanager.core.config import config
from dunamodmanager.core.dev.catalog import (
    ModRequirement,
    ModRevision,
    ScenarioCatalog,
    ScenarioFile,
    ScenarioMod,
)
from dunamodmanager.core.events import ModStatusChanged, event_bus
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.registry import plugin_registry

pytestmark = pytest.mark.usefixtures("allow_host_dev_scripts")


def small_catalog(game_id):
    mods = []
    for index in range(2):
        file = ScenarioFile(
            file_id=index + 1,
            version="1.0",
            file_name=f"Fixture-{index + 1}-1-0.zip",
            layout={
                f"assets/item_{index}.bin": "<bytes:128>",
                f"assets/large_{index}.bin": "<sparse_bytes:4000000000>",
            },
        )
        requirements = [ModRequirement(mod_id=1, mod_name="Fixture 0")] if index else []
        mods.append(
            ScenarioMod(
                mod_id=index + 1,
                name=f"Fixture {index}",
                install=[file.file_id],
                revisions={
                    "installed": ModRevision("1.0", files=[file], requirements=requirements)
                },
            )
        )
    return ScenarioCatalog("test_workload", game_id, mods)


def assert_states(env, expected):
    assert [env.db.get_local_file_status(env.game_id, name) for _, _, name in env.items] == [
        expected,
        expected,
    ]
    states = env.db.profiles.get_profile_states(env.game_id, env.profile_id)
    assert len(states) == 2
    assert {state["status"] for state in states} == {expected}
    assert {state["mod_uid"] for state in states} == set(env.identities.values())


@pytest.mark.parametrize("mode", ["real", "mock"])
def test_real_batch_lifecycle_is_isolated_and_repeatable(mode):
    state = config.state
    config.state.set_active_game_id("other_game", auto_save=False)
    previous_plugins = plugin_registry._plugins.copy()
    staging_root, download_root = config.staging_root, config.downloaded_mods_root
    events = []
    unsubscribe = event_bus.subscribe(ModStatusChanged, events.append)
    try:
        for _ in range(2):
            with benchmark_environment("test_game") as env:
                root = env.root
                assert env.manager.get_local_mods(env.game_id) == []
                assert config.get_active_game_id() == env.game_id
                assert (
                    env.db.profiles.get_active_profile(env.game_id)["profile_id"] == env.profile_id
                )
                catalog, archives, _, _ = env.prepare(
                    extract_mode=mode, catalog=small_catalog(env.game_id)
                )
                assert len(archives) == len(env.identities) == len(env.items) == 2
                assert (
                    env.db.get_mod_requirements(env.game_id, env.identities[2])[0]["req_mod_uid"]
                    == env.identities[1]
                )
                for archive in archives.values():
                    with zipfile.ZipFile(archive) as source:
                        assert sum(info.file_size for info in source.infolist()) < 1000
                assert len(env.stage().successful) == 2
                assert_states(env, ModStatus.DISABLED)
                for mod in catalog.mods:
                    directory = env.staged_dirs[mod.mod_id]
                    assert (directory / ".dmm_staged").is_file()
                    assert (directory / f"assets/item_{mod.mod_id - 1}.bin").stat().st_size == (
                        128 if mode == "real" else 0
                    )
                assert len(env.enable().successful) == 2
                assert_states(env, ModStatus.ENABLED)
                for directory in env.staged_dirs.values():
                    assert json.loads((directory / ".dmm_manifest.json").read_text())
                for index in range(2):
                    link = env.plugin.deployment_root / f"assets/item_{index}.bin"
                    assert link.is_symlink() and link.is_file()
                assert len(env.disable().successful) == 2
                assert_states(env, ModStatus.DISABLED)
                assert not [p for p in env.plugin.deployment_root.rglob("*") if p.is_symlink()]
                assert len(env.delete().successful) == 2
                assert env.manager.get_local_mods(env.game_id) == []
                assert env.db.profiles.get_profile_states(env.game_id, env.profile_id) == []
                assert all(not p.exists() for p in archives.values())
                assert all(not p.exists() for p in env.staged_dirs.values())
                assert all(
                    env.db.get_mod_metadata(env.game_id, uid) is None
                    for uid in env.identities.values()
                )
            assert not root.exists()
            assert config.state is state
            assert config.get_active_game_id() == "other_game"
            assert config.staging_root == staging_root
            assert config.downloaded_mods_root == download_root
            assert plugin_registry._plugins == previous_plugins
        statuses = {event.new_status for event in events if event.game_id == "test_game"}
        assert {ModStatus.ENABLED, ModStatus.DISABLED, ModStatus.DELETED} <= statuses
    finally:
        unsubscribe()


def test_corrupt_archive_reports_failure_and_next_run_is_clean():
    state = config.state
    plugins = plugin_registry._plugins.copy()
    with pytest.raises(RuntimeError, match="1/2 succeeded"):
        with benchmark_environment("test_game") as env:
            root = env.root
            env.prepare(catalog=small_catalog(env.game_id))
            broken = env.archives[1, 1]
            broken.write_bytes(b"not a zip archive")
            result = env.manager.stage_mods_batch(env.game_id, env.items)
            assert len(result.failed) == len(result.successful) == 1
            assert (
                env.db.get_local_file_status(env.game_id, env.items[0][2]) == ModStatus.DOWNLOADED
            )
            assert not (env.staged_dirs[1] / ".dmm_staged").exists()
            require_complete(result, 2)
    assert not root.exists()
    assert config.state is state
    assert plugin_registry._plugins == plugins
    with benchmark_environment("test_game") as env:
        env.prepare(catalog=small_catalog(env.game_id))
        assert len(env.stage().successful) == 2


def test_configured_plugin_supports_dataclass_cloning(tmp_path):
    plugin = benchmark_plugin(tmp_path, "test_game")
    clone = replace(plugin, deployment_root=tmp_path / "clone")
    assert type(plugin) is type(clone) is BaseGamePlugin
    assert clone.domain_name == plugin.domain_name
    assert clone.deployment_root != plugin.deployment_root
    assert clone.deployment_rules == plugin.deployment_rules
    source = tmp_path / "asset.bin"
    source.write_bytes(b"fixture")
    clone.deployment_root.mkdir()
    destination = clone.deployment_root / source.name
    clone.get_deployment_strategy(source).deploy(source, destination, clone.deployment_root)
    assert destination.is_symlink() and destination.read_bytes() == b"fixture"


def test_fixture_input_failure_restores_environment(monkeypatch):
    state = config.state
    plugins = plugin_registry._plugins.copy()

    def disk_full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "fixture disk full")

    monkeypatch.setattr(
        "docker.scenarios.scenario_lib.benchmark_environment.build_scenario_archive", disk_full
    )
    with pytest.raises(OSError) as error:
        with benchmark_environment("test_game") as env:
            root = env.root
            env.prepare(catalog=small_catalog(env.game_id))
    assert error.value.errno == errno.ENOSPC
    assert config.state is state
    assert plugin_registry._plugins == plugins
    assert not root.exists()


def test_enabled_deletion_uses_only_owned_database_and_restores_settings(monkeypatch, tmp_path):
    sentinel = tmp_path / "persistent.sqlite"
    sentinel_bytes = b"persistent database must never be opened"
    sentinel.write_bytes(sentinel_bytes)
    settings = tmp_path / "persistent-settings.json"
    settings_bytes = b'{\n  "dependency_check_on_deploy": "strict"\n}\n'
    settings.write_bytes(settings_bytes)
    monkeypatch.setattr(config, "db_path", sentinel)
    monkeypatch.setattr(config, "settings_path", settings)
    monkeypatch.setattr(config, "dependency_check_on_deploy", "strict")
    saved = config.__dict__.copy()
    opened = []
    connect = sqlite3.connect

    def record(path, *args, **kwargs):
        target = Path(path).resolve()
        assert target != sentinel
        assert target == config.db_path.resolve()
        connection = connect(path, *args, **kwargs)
        opened.append((target, connection))
        return connection

    with patch.object(sqlite3, "connect", record):
        with benchmark_environment("test_game") as env:
            root = env.root
            owned_db_path = env.db.db_path.resolve()
            assert config.db_path == env.db.db_path
            assert owned_db_path.is_relative_to(root)
            assert config.dependency_check_on_deploy == "warn"
            for path in (
                config.data_dir,
                config.cache_dir,
                config.logs_dir,
                config.image_cache_dir,
                config.settings_path,
            ):
                assert path.is_relative_to(root)
            env.prepare(catalog=small_catalog(env.game_id))
            env.stage()
            env.enable()
            assert any(p.is_symlink() for p in env.plugin.deployment_root.rglob("*"))
            env.delete()
            assert env.manager.get_local_mods(env.game_id) == []
            assert not any(p.is_symlink() for p in env.plugin.deployment_root.rglob("*"))
    assert {path for path, _ in opened} == {owned_db_path}
    assert sentinel.read_bytes() == sentinel_bytes
    assert settings.read_bytes() == settings_bytes
    assert config.__dict__ == saved
    assert not root.exists()
    for _, connection in opened:
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            connection.execute("SELECT 1")


def test_database_initialization_failure_closes_connections_and_restores_config(monkeypatch):
    from dunamodmanager.core.db.manager import DatabaseManager

    saved = config.__dict__.copy()
    opened = []

    def denied(database):
        opened.append(database)
        with database.get_connection() as conn:
            conn.execute("SELECT 1").fetchone()
        raise PermissionError(errno.EACCES, "schema initialization denied")

    with monkeypatch.context() as scoped:
        scoped.setattr(DatabaseManager, "_init_db", denied)
        with pytest.raises(PermissionError):
            with benchmark_environment("test_game"):
                pytest.fail("Failed schema initialization must not yield an environment")
    assert opened and config.__dict__ == saved
    assert all(state.connection is None for db in opened for state in db.conn_mgr._connections)
    assert all(not db.db_path.parent.exists() for db in opened)
    with benchmark_environment("test_game") as env:
        assert env.manager.get_local_mods(env.game_id) == []


def _probe_ui_analytics_context(initial_game):
    from docker.scenarios.benchmark_ui_stress import _run_benchmarks
    from dunamodmanager.core.analytics.collector import AnalyticsCollector

    initial_state = config.state
    config.state.set_active_game_id(initial_game, auto_save=False)
    reports = []
    collect = AnalyticsCollector.collect_game_report

    def record_report(collector, game_id):
        report = collect(collector, game_id)
        reports.append((game_id, report))
        return report

    with patch.object(AnalyticsCollector, "collect_game_report", record_report):
        metrics = _run_benchmarks(count=2, suite="analytics")
    assert reports
    assert all(
        report.game_domain == game_id and game_id != "other_game" and report.total_mods == 2
        for game_id, report in reports
    )
    assert metrics["Analytics View Load & Ingestion"]["count"] == reports[0][1].total_mods
    assert config.state is initial_state
    assert config.active_game_id == initial_game
    return {"reports": len(reports), "mods": reports[0][1].total_mods}


@pytest.mark.gui
@pytest.mark.parametrize("initial_game", [None, "other_game"])
def test_ui_analytics_collects_benchmark_game_from_different_initial_context(initial_game):
    from docker.scenarios.scenario_lib.benchmark_process import run_isolated

    state = config.state
    active_game = config.active_game_id
    result = run_isolated(__name__, "_probe_ui_analytics_context", {"initial_game": initial_game})
    assert result["reports"] > 0 and result["mods"] == 2
    assert config.state is state and config.active_game_id == active_game
