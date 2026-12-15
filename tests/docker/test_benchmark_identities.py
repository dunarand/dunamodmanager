"""Small isolated benchmark workloads exercise the real UUID persistence contracts."""

import pytest

from docker.scenarios.scenario_lib.suites.bisect_engine import run_bisect_benchmark
from docker.scenarios.scenario_lib.suites.game_switch_engine import run_game_switch_benchmark

pytestmark = pytest.mark.usefixtures("allow_host_dev_scripts")


def test_bisect_benchmark_with_registered_uuid_parents():
    metrics = run_bisect_benchmark(count=8, game_id="test_game")
    assert metrics["Bisection Scope Init"]["count"] == 8
    assert metrics["Culprit Isolation"]["count"] == 1


def test_game_switch_benchmark_keeps_colliding_provider_ids_game_scoped():
    metrics = run_game_switch_benchmark(count_per_game=6)
    assert metrics["Game Switch Forward (A->B)"]["count"] == 6
    assert metrics["Game Switch Reverse (B->A)"]["count"] == 6
    assert metrics["Game Switch Roundtrip"]["count"] == 12


def test_core_benchmark_writes_and_removes_uuid_owned_records(tmp_path):
    from docker.scenarios.benchmark_stress import run_benchmarks
    from dunamodmanager.core.db.connection import ConnectionManager
    from dunamodmanager.core.db.manager import DatabaseManager
    from dunamodmanager.core.db.schema import init_schema
    from dunamodmanager.core.models.enums import ModStatus

    # 1. Benchmark metrics validation across all core lifecycle phases
    metrics = run_benchmarks(count=6, suite="core")
    expected_phases = [
        "Catalog Generation",
        "Batch Staging",
        "Batch Symlink Enable",
        "Collision Health Audit",
        "Dependency DAG Resolution",
        "Dependency Overview Reanalysis",
        "Batch Symlink Disable",
        "Batch Tags CRUD",
        "Batch Deletion",
    ]
    for phase in expected_phases:
        assert phase in metrics, f"Missing core benchmark phase: {phase}"
        assert metrics[phase]["count"] == 6

    # 2. Behavioral verification of persisted and deleted UUID-owned records
    from docker.scenarios.scenario_lib.identities import scenario_mod_uid

    db_file = tmp_path / "bench_verification.sqlite"
    conn_mgr = ConnectionManager(db_file)
    init_schema(conn_mgr)
    db = DatabaseManager(db_file)

    game_id = "test_game"
    test_uid = scenario_mod_uid(db, game_id, 999901)
    test_file = "test_mod_v1.0.0.zip"

    db.save_mod_metadata_batch([(game_id, test_uid, {"name": "Test Mod", "version": "1.0.0"})])
    db.save_local_files_batch([(game_id, test_uid, test_file, str(ModStatus.STAGED))])

    # Assert persisted outcomes under UUID identity
    meta = db.get_mod_metadata(game_id, test_uid)
    assert meta is not None and meta["name"] == "Test Mod"
    assert db.get_local_file_status(game_id, test_file) == ModStatus.STAGED.value
    assert db.count_local_files_for_mod(game_id, test_uid) == 1

    # Assert deleted outcomes after batch deletion
    db.delete_mods_batch(game_id, [test_uid])
    db.delete_local_files_batch(game_id, [test_file])

    assert db.get_mod_metadata(game_id, test_uid) is None
    assert db.count_local_files_for_mod(game_id, test_uid) == 0
    assert db.get_local_file_status(game_id, test_file) == ModStatus.DOWNLOADED


def test_activity_seeding_resolves_all_uuids_beyond_visible_history(tmp_path, monkeypatch):
    from docker.scenarios.scenario_lib.stress_generator import seed_realistic_activity_events
    from dunamodmanager.core.config import config
    from dunamodmanager.core.db import DatabaseManager

    db = DatabaseManager(tmp_path / "activity.sqlite")
    monkeypatch.setattr(config, "activity_feed_history_limit", 2)
    events = seed_realistic_activity_events(db, count=6, game_domain="test_game")
    assert len(events) == 6 and len(db.get_activity_feed("test_game")) == 2
    hidden = next(
        row
        for row in events
        if row["activity_uid"]
        not in {item["activity_uid"] for item in db.get_activity_feed("test_game")}
    )
    assert db.dismiss_activity(hidden["activity_uid"])
    assert len(db.get_activity_feed("test_game", limit=0)) == 5
    assert all(
        row["activity_uid"] != hidden["activity_uid"]
        for row in db.get_activity_feed("test_game", limit=0)
    )
