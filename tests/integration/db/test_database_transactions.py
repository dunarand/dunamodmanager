"""Failure recovery and writer isolation for database initialization and repositories."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.db import schema
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.db.timing import TimedConnection
from dunamodmanager.core.observation import ObservationError
from tests.integration.identity_helpers import local_mod_identity, mod_identity

GAME = "test_game"


@pytest.fixture
def database(tmp_path):
    with closing(DatabaseManager(tmp_path / "test.sqlite")) as db:
        yield db


@pytest.mark.parametrize(
    "statement",
    ["CREATE TABLE IF NOT EXISTS mod_files", "CREATE INDEX IF NOT EXISTS idx_mod_req_game_req_id"],
    ids=["tables", "indexes"],
)
def test_interrupted_first_open_can_retry(tmp_path, monkeypatch, statement):
    path = tmp_path / "first.sqlite"
    execute = TimedConnection.execute

    def interrupted(conn, sql, parameters=()):
        if sql.strip().startswith(statement):
            raise sqlite3.OperationalError("database or disk is full")
        return execute(conn, sql, parameters)

    with monkeypatch.context() as patch:
        patch.setattr(TimedConnection, "execute", interrupted)
        with pytest.raises(sqlite3.OperationalError, match="disk is full"):
            DatabaseManager(path)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (0,)
        assert conn.execute("SELECT name FROM sqlite_schema").fetchall() == []
    with closing(DatabaseManager(path)) as db:
        assert db.profiles.ensure_default_profile(GAME)["is_active"] == 1


def test_simultaneous_managers_serialize_first_open(tmp_path, monkeypatch):
    path = tmp_path / "first.sqlite"
    start = Barrier(4)
    initialized = []
    original = DatabaseManager._init_db

    def initialize(manager):
        initialized.append(manager.db_path)
        original(manager)

    def open_database(_):
        start.wait(timeout=10)
        return DatabaseManager(path)

    monkeypatch.setattr(DatabaseManager, "_init_db", initialize)
    with ThreadPoolExecutor(4) as pool:
        managers = list(pool.map(open_database, range(4)))
    try:
        assert len(initialized) == 1
        assert all(db.profiles.ensure_default_profile(GAME)["is_active"] for db in managers)
    finally:
        for db in managers:
            db.close()


@pytest.mark.parametrize("replace", [True, False], ids=["file-replaced", "manager-closed"])
def test_reopen_checks_database_identity_and_version(tmp_path, replace):
    path = tmp_path / "store.sqlite"
    with closing(DatabaseManager(path)) as db:
        if replace:
            # Keep the original manager alive but checkpoint and release its SQLite handle.
            db.conn_mgr.close_all()
            replacement = tmp_path / "new.sqlite"
        else:
            db.close()
            replacement = path
        with closing(sqlite3.connect(replacement)) as conn:
            conn.execute("PRAGMA user_version = 999")
        if replace:
            replacement.replace(path)
        with pytest.raises(ObservationError) as error:
            DatabaseManager(path)
        assert error.value.code == "unsupported_schema"


def test_deployment_lock_serializes_managers_by_path_and_domain(tmp_path, database):
    alias = tmp_path / "alias.sqlite"
    alias.symlink_to(database.db_path)
    with (
        closing(DatabaseManager(alias)) as second,
        closing(DatabaseManager(tmp_path / "other.sqlite")) as other,
        ThreadPoolExecutor(1) as worker,
    ):

        def can_acquire(db, domain):
            lock = db.get_deployment_lock(domain)
            if not lock.acquire(blocking=False):
                return False
            lock.release()
            return True

        with database.get_deployment_lock("  TEST_GAME "):
            second.close()
            assert not worker.submit(can_acquire, second, GAME).result()
            assert worker.submit(can_acquire, second, "other_game").result()
            assert worker.submit(can_acquire, other, GAME).result()


def test_alias_cleanup_preserves_deleted_requirements(database):
    parent, dependency, source, target = [mod_identity(database, GAME, str(i)) for i in range(1, 5)]
    database.save_mod_requirements(GAME, parent, [{"req_mod_uid": dependency}])
    database.delete_requirement(GAME, parent, dependency)
    database.set_dependency_alias(GAME, source, target)
    database.set_requirement_override(GAME, parent, source, replacement_mod_uid=target)
    database.remove_dependency_alias(GAME, source)
    with database.get_connection() as conn:
        assert [
            tuple(row)
            for row in conn.execute("SELECT req_mod_uid, is_deleted FROM mod_requirement_overrides")
        ] == [(dependency, 1)]
    assert not database.get_dependency_aliases(GAME)

    # The provider can temporarily stop listing the requirement on refresh.
    with database.get_connection() as conn:
        conn.execute("DELETE FROM mod_requirements WHERE game_id = ?", (GAME,))
    database.delete_requirement(GAME, parent, dependency)
    with database.get_connection() as conn:
        assert conn.execute("SELECT is_deleted FROM mod_requirement_overrides").fetchone()[0] == 1


@pytest.mark.parametrize("already_active", [False, True])
def test_failed_snapshot_rolls_back_and_retries(database, already_active):
    uid = mod_identity(database, GAME, "1")
    if already_active:
        database.profiles.ensure_default_profile(GAME)
    for name in ("a.zip", "b.zip", "c.zip"):
        database.save_local_file(GAME, uid, name)

    with database.get_connection() as conn:

        def fail_write():
            raise OSError("disk I/O error")

        conn.create_function("fail_write", 0, fail_write)
        conn.execute(
            "CREATE TEMP TRIGGER interrupt_snapshot BEFORE INSERT ON mod_profile_states "
            "WHEN NEW.file_name = 'b.zip' BEGIN SELECT fail_write(); END"
        )
    with pytest.raises(sqlite3.OperationalError):
        database.profiles.ensure_default_profile(GAME)
    assert database.profiles.get_profile_states(GAME, "default") == []
    assert bool(database.profiles.get_profiles(GAME)) == already_active
    with database.get_connection() as conn:
        conn.execute("DROP TRIGGER interrupt_snapshot")
    assert database.profiles.ensure_default_profile(GAME)["is_active"] == 1
    assert {r["file_name"] for r in database.profiles.get_profile_states(GAME, "default")} == {
        "a.zip",
        "b.zip",
        "c.zip",
    }


@pytest.mark.parametrize("writer", ["orders", "overwrites"])
def test_writing_default_profile_data_keeps_active_custom_profile(database, writer):
    first, second = (mod_identity(database, GAME, str(i)) for i in (1, 2))
    database.profiles.create_profile(GAME, "custom", "Custom")
    database.profiles.set_active_profile(GAME, "custom")
    if writer == "orders":
        database.deploy_order.set_mod_order(GAME, "default", first, 1000)
        assert database.deploy_order.get_mod_order_index(GAME, "default", first) == 1000
    else:
        database.overwrites.set_mod_overwrite(GAME, "default", first, second)
        assert len(database.overwrites.get_mod_overwrites(GAME, "default")) == 1
    assert {r["profile_id"]: r["is_active"] for r in database.profiles.get_profiles(GAME)} == {
        "default": 0,
        "custom": 1,
    }
    with pytest.raises(sqlite3.IntegrityError), database.get_connection() as conn:
        conn.execute("UPDATE mod_profiles SET is_active = 1 WHERE game_id = ?", (GAME,))
    assert database.profiles.ensure_default_profile("other_game")["is_active"] == 1


def test_reopening_repairs_legacy_duplicate_active_profiles(database):
    uid = mod_identity(database, GAME, "1")
    database.profiles.ensure_default_profile(GAME)
    database.profiles.create_profile(GAME, "custom", "Custom")
    for profile in ("default", "custom"):
        database.profiles.update_single_profile_state(GAME, profile, uid, "a.zip", "Enabled")
    with database.get_connection() as conn:
        conn.execute("DROP INDEX idx_mod_profiles_single_active")
        conn.execute("UPDATE mod_profiles SET is_active = 1")
    database.close()
    with closing(DatabaseManager(database.db_path)) as reopened:
        profiles = reopened.profiles
        assert {r["profile_id"]: r["is_active"] for r in profiles.get_profiles(GAME)} == {
            "default": 0,
            "custom": 1,
        }
        for profile in ("default", "custom"):
            assert [r["file_name"] for r in profiles.get_profile_states(GAME, profile)] == ["a.zip"]


@pytest.mark.parametrize("operation", ["ensure", "rename", "delete", "tag"])
def test_checked_mutations_reserve_writer_before_read(database, operation):
    profiles = database.profiles
    profiles.create_profile(GAME, "custom", "Custom")
    tag = database.tags.create_tag(GAME, "Initial")
    attempts = []
    with closing(sqlite3.connect(database.db_path, timeout=0)) as competitor:

        def compete(sql):
            if attempts or not sql.lstrip().upper().startswith("SELECT"):
                return
            try:
                competitor.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as error:
                attempts.append(error.sqlite_errorcode)
            else:
                attempts.append(sqlite3.SQLITE_OK)
                competitor.rollback()

        with database.get_connection() as conn:
            conn.set_trace_callback(compete)
        try:
            if operation == "ensure":
                assert profiles.ensure_default_profile(GAME)["profile_id"] == "custom"
            elif operation == "rename":
                profiles.rename_profile(GAME, "custom", "Renamed")
                assert profiles.get_profiles(GAME)[0]["name"] == "Renamed"
            elif operation == "delete":
                profiles.delete_profile(GAME, "custom")
                assert not profiles.get_profiles(GAME)
            else:
                database.tags.update_tag(GAME, tag, name="Renamed")
                assert database.tags.get_tags(GAME)[0]["name"] == "Renamed"
        finally:
            with database.get_connection() as conn:
                conn.set_trace_callback(None)
    assert attempts == [sqlite3.SQLITE_BUSY]


@pytest.mark.parametrize("storage", ["missing", "empty", "unreadable", "wrong-volume"])
def test_cleanup_preserves_unavailable_game_and_prunes_available_game(
    database, tmp_path, monkeypatch, storage
):
    root = tmp_path / "archives"
    monkeypatch.setattr(config, "downloaded_mods_root", root)
    online = root / "online_game"
    online.mkdir(parents=True)
    (online / "keep.zip").touch()
    offline = root / GAME
    if storage != "missing":
        offline.mkdir()
    if storage in {"unreadable", "wrong-volume"}:
        (offline / "unrelated.txt").touch()
    if storage == "unreadable":
        original = type(offline).iterdir

        def iterdir(path):
            if path == offline:
                raise PermissionError(path)
            return original(path)

        monkeypatch.setattr(type(offline), "iterdir", iterdir)
    for game in (GAME, "online_game"):
        uid = mod_identity(database, game, "1")
        database.save_local_file(game, uid, "missing.zip")
        database.save_downloaded_archive(game, uid, "1", "missing.zip", 1, "")
        database.set_active_file(game, uid, "Variant", "missing.zip")
        database.record_activities(
            [
                {
                    "activity_uid": uid,
                    "game_id": game,
                    "mod_uid": uid,
                    "file_id": "1",
                    "category_id": 1,
                    "category_name": "MAIN",
                }
            ]
        )
        assert database.get_game_loadout_metrics(game)["total_files"] == 1
        assert database.get_installed_mod_summaries(game)
    survivor = mod_identity(database, "online_game", "2")
    database.save_local_file("online_game", survivor, "keep.zip")
    assert len(database.get_installed_mod_summaries("online_game")) == 2
    assert database.get_game_loadout_metrics("online_game")["total_files"] == 2
    with closing(DatabaseManager(database.db_path)) as peer:
        assert peer.get_game_loadout_metrics("online_game")["total_files"] == 2
        counts = database.mods.cleanup_orphaned_records()
        assert peer.get_game_loadout_metrics("online_game")["total_files"] == 1
    for table in ("local_files", "downloaded_archives", "mod_user_options", "mod_activity_feed"):
        assert counts[table] == 1
    assert database.get_game_loadout_metrics(GAME)["total_files"] == 1
    assert database.get_game_loadout_metrics("online_game")["total_files"] == 1
    assert [r["mod_uid"] for r in database.get_installed_mod_summaries("online_game")] == [survivor]
    assert len(database.get_activity_feed(GAME)) == 1
    assert offline.exists() == (storage != "missing")


@pytest.mark.parametrize(
    "operation", ["delete_files", "set_active", "delete_option", "maintenance"]
)
def test_failed_commit_keeps_committed_cache_and_rows(database, monkeypatch, tmp_path, operation):
    uid = mod_identity(database, GAME, "1")
    root = tmp_path / "archives"
    monkeypatch.setattr(config, "downloaded_mods_root", root)
    directory = root / GAME
    directory.mkdir(parents=True)
    (directory / "other.zip").touch()
    database.save_downloaded_archive(GAME, uid, "2", "other.zip", 0, "")
    database.save_local_file(GAME, uid, "a.zip")
    database.set_active_file(GAME, uid, "Original", "a.zip")
    cached = database.get_installed_mod_summaries(GAME)

    def mutate():
        if operation == "delete_files":
            database.delete_local_files_batch(GAME, ["a.zip"])
        elif operation == "set_active":
            database.set_active_file(GAME, uid, "New", "b.zip")
        elif operation == "delete_option":
            database.delete_mod_user_option(GAME, uid, "Original")
        else:
            database.cleanup_orphaned_records()

    commit = TimedConnection.commit

    def fail_commit(conn):
        if conn.in_transaction:
            raise sqlite3.OperationalError("disk I/O error")
        commit(conn)

    with monkeypatch.context() as patch:
        patch.setattr(TimedConnection, "commit", fail_commit)
        with pytest.raises(sqlite3.OperationalError):
            mutate()
    assert database.get_installed_mod_summaries(GAME) is cached
    assert database.count_local_files_for_mod(GAME, uid) == 1
    assert len(database.get_mod_user_options(GAME)) == 1
    mutate()
    assert database.get_installed_mod_summaries(GAME) is not cached


@pytest.mark.parametrize("roll_back", [False, True], ids=["commit", "rollback"])
def test_nested_file_changes_publish_cache_at_outer_commit(database, roll_back):
    uid = mod_identity(database, GAME, "1")
    database.save_local_file(GAME, uid, "a.zip")
    cached = database.get_installed_mod_summaries(GAME)
    assert [row["mod_uid"] for row in cached] == [uid]

    def change():
        with database.get_connection():
            database.delete_local_files_batch(GAME, ["a.zip"])
            assert database.get_installed_mod_summaries(GAME) == []
            with ThreadPoolExecutor(1) as reader:
                assert reader.submit(database.get_installed_mod_summaries, GAME).result() is cached
            if roll_back:
                raise sqlite3.OperationalError("disk I/O error")

    if roll_back:
        with pytest.raises(sqlite3.OperationalError):
            change()
        assert database.get_installed_mod_summaries(GAME) is cached
    else:
        change()
        assert database.get_installed_mod_summaries(GAME) == []


def test_independent_connections_recheck_schema_under_contention(tmp_path):
    from dunamodmanager.core.db.connection import ConnectionManager

    path = tmp_path / "shared.sqlite"
    start = Barrier(4)

    def initialize(_):
        manager = ConnectionManager(path)
        try:
            with manager.get_connection():
                start.wait(timeout=10)
            schema.init_schema(manager)
            with manager.get_connection() as conn:
                return conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            manager.close_all()

    with ThreadPoolExecutor(4) as pool:
        assert list(pool.map(initialize, range(4))) == [schema.CURRENT_SCHEMA_VERSION] * 4


def test_unsupported_database_keeps_its_journal_mode(tmp_path):
    path = tmp_path / "future.sqlite"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA user_version = 999")
        before = conn.execute("PRAGMA journal_mode").fetchone()
    with pytest.raises(ObservationError):
        DatabaseManager(path)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone() == before
        assert conn.execute("PRAGMA user_version").fetchone() == (999,)


def test_orphan_cleanup_survives_corrupt_user_plugin_overlay(tmp_path, monkeypatch):
    from dunamodmanager.core.config import config
    from dunamodmanager.core.models.enums import ModStatus

    plugins_dir = tmp_path / "config" / "plugins"
    plugins_dir.mkdir(parents=True)
    (plugins_dir / "broken_game.yaml").write_text(
        "deployment_root: [unterminated\n", encoding="utf-8"
    )
    downloads = tmp_path / "downloads"
    game_dir = downloads / GAME
    game_dir.mkdir(parents=True)
    (game_dir / "present.zip").write_bytes(b"ok")

    monkeypatch.setattr(config, "config_dir", tmp_path / "config")
    monkeypatch.setattr(config, "downloaded_mods_root", downloads)
    monkeypatch.setattr(config, "_registry", None)

    database = DatabaseManager(tmp_path / "cleanup_overlay.sqlite")
    try:
        uid = local_mod_identity(database, GAME).mod_uid
        database.save_local_file(GAME, uid, "present.zip", ModStatus.DOWNLOADED)
        database.save_local_file(GAME, uid, "missing.zip", ModStatus.DOWNLOADED)

        counts = database.cleanup_orphaned_records()
        assert counts["local_files"] == 1
        with database.get_connection() as conn:
            rows = conn.execute(
                "SELECT file_name FROM local_files WHERE game_id = ?", (GAME,)
            ).fetchall()
        assert [row["file_name"] for row in rows] == ["present.zip"]
    finally:
        database.close()


def test_reset_database_invalidates_cached_loadouts(tmp_path):
    from dunamodmanager.core.models.enums import ModStatus

    database = DatabaseManager(tmp_path / "reset_cache.sqlite")
    try:
        uid = local_mod_identity(database, GAME).mod_uid
        database.save_local_file(GAME, uid, "mod.zip", ModStatus.ENABLED)
        assert len(database.get_installed_mod_summaries(GAME)) == 1

        database.reset_entire_db(GAME)
        assert database.get_installed_mod_summaries(GAME) == []
    finally:
        database.close()


def test_rolled_back_outer_transaction_suppresses_profile_and_dependency_events(database):
    from dunamodmanager.core.events import DependenciesUpdated, ProfileActivated, event_bus

    parent = mod_identity(database, GAME, "10")
    dep_initial = mod_identity(database, GAME, "11")
    dep_new = mod_identity(database, GAME, "12")
    database.profiles.ensure_default_profile(GAME)
    database.profiles.create_profile(GAME, "custom", "Custom")
    database.save_mod_requirements(
        GAME, parent, [{"req_mod_uid": dep_initial, "req_mod_name": "Initial Dep"}], []
    )
    assert [r["req_mod_uid"] for r in database.get_all_requirements_for_game(GAME)] == [dep_initial]

    profile_events: list[ProfileActivated] = []
    dep_events: list[DependenciesUpdated] = []
    unsub_profile = event_bus.subscribe(ProfileActivated, profile_events.append)
    unsub_dep = event_bus.subscribe(DependenciesUpdated, dep_events.append)
    try:
        with pytest.raises(RuntimeError, match="abort outer"):
            with database.get_connection():
                database.profiles.set_active_profile(GAME, "custom")
                database.save_mod_requirements(
                    GAME, parent, [{"req_mod_uid": dep_new, "req_mod_name": "New Dep"}], []
                )
                raise RuntimeError("abort outer")

        assert profile_events == []
        assert dep_events == []
        active_after_rollback = database.profiles.get_active_profile(GAME)
        assert active_after_rollback is not None
        assert active_after_rollback["profile_id"] == "default"
        assert [r["req_mod_uid"] for r in database.get_all_requirements_for_game(GAME)] == [
            dep_initial
        ]

        with database.get_connection():
            database.profiles.set_active_profile(GAME, "custom")
            database.save_mod_requirements(
                GAME, parent, [{"req_mod_uid": dep_new, "req_mod_name": "New Dep"}], []
            )
            assert profile_events == []
            assert dep_events == []

        assert [(e.game_id, e.profile_id) for e in profile_events] == [(GAME, "custom")]
        assert [(e.game_id, e.mod_uid) for e in dep_events] == [(GAME, parent)]
        assert [r["req_mod_uid"] for r in database.get_all_requirements_for_game(GAME)] == [dep_new]
    finally:
        unsub_profile()
        unsub_dep()


def test_post_commit_callback_failure_does_not_prevent_later_callbacks(database):
    executed: list[str] = []

    def failing_callback() -> None:
        executed.append("failed")
        raise RuntimeError("boom in post-commit callback")

    with database.get_connection():
        database.conn_mgr.after_commit(lambda: executed.append("first"))
        database.conn_mgr.after_commit(failing_callback)
        database.conn_mgr.after_commit(lambda: executed.append("third"))

    assert executed == ["first", "failed", "third"]


def test_archive_publication_succeeds_inside_existing_transaction(database, tmp_path):
    from dunamodmanager.core.archive_publication import find_existing_archive, publish_archive

    uid = mod_identity(database, GAME, "77")
    source = tmp_path / "mod.zip.part"
    source.write_bytes(b"archive-bytes")
    target = tmp_path / "mod.zip"

    with database.get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        published = publish_archive(database, GAME, uid, "500", source, target)
        found = find_existing_archive(database, tmp_path, GAME, uid, "500")

    assert published == target
    assert found == "mod.zip"
    assert target.read_bytes() == b"archive-bytes"


def test_subsidiary_purge_refreshes_cached_loadouts_across_symlinked_peers_after_commit(
    database, tmp_path
):
    from dunamodmanager.core.models.enums import ModStatus

    uid = mod_identity(database, GAME, "88")
    dep = mod_identity(database, GAME, "89")
    database.save_mod_metadata(GAME, uid, {"name": "Purged Mod", "version": "1.0"})
    database.save_local_file(GAME, uid, "purged.zip", ModStatus.ENABLED)
    database.set_active_file(GAME, uid, "Purged Mod", "purged.zip")
    database.save_mod_requirements(GAME, uid, [{"req_mod_uid": dep, "req_mod_name": "Dep Mod"}], [])

    symlink_path = tmp_path / "peer_link.sqlite"
    symlink_path.symlink_to(database.db_path)

    with closing(DatabaseManager(symlink_path)) as peer:
        assert [row["mod_uid"] for row in database.get_installed_mod_summaries(GAME)] == [uid]
        assert [row["mod_uid"] for row in peer.get_installed_mod_summaries(GAME)] == [uid]
        assert database.get_game_loadout_metrics(GAME)["total_files"] == 1
        assert peer.get_game_loadout_metrics(GAME)["total_files"] == 1
        assert [r["req_mod_uid"] for r in peer.get_all_requirements_for_game(GAME)] == [dep]

        # Rolled-back enclosing transaction must not clear caches or persist deletion.
        with pytest.raises(RuntimeError, match="abort purge"):
            with database.get_connection():
                database.delete_all_mod_subsidiary_records(GAME, uid)
                raise RuntimeError("abort purge")

        assert [row["mod_uid"] for row in database.get_installed_mod_summaries(GAME)] == [uid]
        assert [row["mod_uid"] for row in peer.get_installed_mod_summaries(GAME)] == [uid]
        assert peer.get_game_loadout_metrics(GAME)["total_files"] == 1
        assert [r["req_mod_uid"] for r in peer.get_all_requirements_for_game(GAME)] == [dep]

        # Committed purge must refresh both primary and peer caches.
        counts = database.delete_all_mod_subsidiary_records(GAME, uid)
        assert counts["local_files"] == 1
        assert database.get_installed_mod_summaries(GAME) == []
        assert peer.get_installed_mod_summaries(GAME) == []
        assert database.get_game_loadout_metrics(GAME)["total_files"] == 0
        assert peer.get_game_loadout_metrics(GAME)["total_files"] == 0
        assert database.get_all_requirements_for_game(GAME) == []
        assert peer.get_all_requirements_for_game(GAME) == []


@pytest.mark.parametrize("through_manager", [True, False], ids=["manager", "repository"])
def test_game_record_deletion_and_mod_disable_defer_cache_refresh_until_commit(
    database, through_manager
):
    from dunamodmanager.core.models.enums import ModStatus

    uid = mod_identity(database, GAME, "90")
    dep = mod_identity(database, GAME, "91")
    database.save_local_file(GAME, uid, "active.zip", ModStatus.ENABLED)
    database.set_active_file(GAME, uid, "Active Mod", "active.zip")
    database.save_mod_requirements(GAME, uid, [{"req_mod_uid": dep, "req_mod_name": "Dep Mod"}], [])
    delete_records = (
        database.prune_game if through_manager else database.mods.maintenance.delete_game_records
    )

    with closing(DatabaseManager(database.db_path)) as peer:
        assert peer.get_game_loadout_metrics(GAME)["enabled_mods"] == 1
        assert [r["mod_uid"] for r in peer.get_installed_mod_summaries(GAME)] == [uid]
        assert [r["req_mod_uid"] for r in peer.get_all_requirements_for_game(GAME)] == [dep]

        # Rolled-back mark_deployed_mods_disabled preserves caches.
        with pytest.raises(RuntimeError, match="abort disable"):
            with database.get_connection():
                database.mark_deployed_mods_disabled(GAME)
                raise RuntimeError("abort disable")
        assert peer.get_game_loadout_metrics(GAME)["enabled_mods"] == 1

        # Committed mark_deployed_mods_disabled refreshes peer metrics.
        with database.get_connection():
            database.mark_deployed_mods_disabled(GAME)
        assert peer.get_game_loadout_metrics(GAME)["enabled_mods"] == 0
        assert peer.get_game_loadout_metrics(GAME)["disabled_mods"] == 1

        # Rolled-back deletion preserves caches.
        with pytest.raises(RuntimeError, match="abort prune"):
            with database.get_connection():
                delete_records(GAME)
                raise RuntimeError("abort prune")
        assert peer.get_game_loadout_metrics(GAME)["total_files"] == 1
        assert [r["req_mod_uid"] for r in peer.get_all_requirements_for_game(GAME)] == [dep]

        # Committed deletion refreshes both loadout and requirements caches.
        with database.get_connection():
            delete_records(GAME)
        assert peer.get_installed_mod_summaries(GAME) == []
        assert peer.get_game_loadout_metrics(GAME)["total_files"] == 0
        assert peer.get_all_requirements_for_game(GAME) == []


def test_orphan_cleanup_invalidates_cached_requirements(database):
    parent = mod_identity(database, GAME, "92")
    dep = mod_identity(database, GAME, "93")
    database.save_mod_requirements(
        GAME, parent, [{"req_mod_uid": dep, "req_mod_name": "Orphaned Dep"}], []
    )
    assert [r["req_mod_uid"] for r in database.get_all_requirements_for_game(GAME)] == [dep]

    # Remove the parent identity directly to create an orphaned requirement row.
    with database.get_connection() as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("DELETE FROM mod_identities WHERE mod_uid = ?", (parent,))
        conn.execute("PRAGMA foreign_keys = ON")

    counts = database.cleanup_orphaned_records()
    assert counts["mod_requirements"] == 1
    assert database.get_all_requirements_for_game(GAME) == []


def test_connection_cache_scope_normalizes_symlinks_and_isolates_memory_dbs(tmp_path):
    from pathlib import Path

    from dunamodmanager.core.db.connection import ConnectionManager, connection_cache_scope
    from dunamodmanager.core.db.repositories.mods.local_files_repo import LocalFilesRepo

    real_path = tmp_path / "real.sqlite"
    link_path = tmp_path / "link.sqlite"
    link_path.symlink_to(real_path)

    with closing(DatabaseManager(real_path)) as primary:
        uid = mod_identity(primary, GAME, "94")
        primary.save_local_file(GAME, uid, "mod.zip")
        assert len(primary.get_installed_mod_summaries(GAME)) == 1

        raw_mgr = ConnectionManager(link_path)
        try:
            assert connection_cache_scope(raw_mgr) == connection_cache_scope(primary.conn_mgr)
            peer_repo = LocalFilesRepo(raw_mgr)
            assert len(peer_repo.get_installed_mod_summaries(GAME)) == 1

            # Invalidation via the symlinked ConnectionManager evicts primary's cache too.
            peer_repo.delete_local_files_batch(GAME, ["mod.zip"])
            assert primary.get_installed_mod_summaries(GAME) == []
        finally:
            raw_mgr.close_all()

    mem_a = ConnectionManager(Path(":memory:"))
    mem_b = ConnectionManager(Path(":memory:"))
    try:
        assert connection_cache_scope(mem_a) != connection_cache_scope(mem_b)
    finally:
        mem_a.close_all()
        mem_b.close_all()


def test_standalone_connection_manager_suppresses_after_commit_on_rollback(tmp_path):
    from dunamodmanager.core.db.connection import ConnectionManager
    from dunamodmanager.core.db.repositories.mods.local_files_repo import LocalFilesRepo
    from dunamodmanager.core.db.repositories.requirements import RequirementsRepository
    from dunamodmanager.core.events import DependenciesUpdated, event_bus

    db_path = tmp_path / "standalone_after_commit.sqlite"
    with closing(DatabaseManager(db_path)) as primary:
        uid = mod_identity(primary, GAME, "95")
        dep = mod_identity(primary, GAME, "96")
        primary.save_local_file(GAME, uid, "standalone.zip")
        cached = primary.get_installed_mod_summaries(GAME)
        assert [row["mod_uid"] for row in cached] == [uid]

        raw_mgr = ConnectionManager(db_path)
        events: list[DependenciesUpdated] = []
        unsub = event_bus.subscribe(DependenciesUpdated, events.append)
        try:
            local_repo = LocalFilesRepo(raw_mgr)
            reqs_repo = RequirementsRepository(raw_mgr)

            with pytest.raises(RuntimeError, match="abort standalone"):
                with raw_mgr.get_connection():
                    local_repo.delete_local_files_batch(GAME, ["standalone.zip"])
                    reqs_repo.add_custom_mod_requirement(GAME, uid, dep, req_mod_name="Dep")
                    raise RuntimeError("abort standalone")

            assert events == []
            assert primary.get_installed_mod_summaries(GAME) is cached

            with raw_mgr.get_connection():
                local_repo.delete_local_files_batch(GAME, ["standalone.zip"])
                reqs_repo.add_custom_mod_requirement(GAME, uid, dep, req_mod_name="Dep")
                assert events == []

            assert [(e.game_id, e.mod_uid) for e in events] == [(GAME, uid)]
            assert primary.get_installed_mod_summaries(GAME) == []
        finally:
            unsub()
            raw_mgr.close_all()


def test_connection_cache_scope_handles_frozen_connection_source_and_memory_uris(tmp_path):
    from contextlib import nullcontext
    from dataclasses import dataclass
    from pathlib import Path

    from dunamodmanager.core.db.connection import ConnectionManager, connection_cache_scope

    @dataclass(frozen=True)
    class FrozenSource:
        db_path: Path

        def get_connection(self):
            return nullcontext(None)

        def vacuum(self) -> None:
            return None

    real_path = tmp_path / "frozen.sqlite"
    link_path = tmp_path / "frozen_link.sqlite"
    link_path.symlink_to(real_path)

    src_a = FrozenSource(real_path)
    src_b = FrozenSource(link_path)
    assert connection_cache_scope(src_a) == connection_cache_scope(src_b)

    uri_a = FrozenSource(Path("file:test_mem_a?mode=memory"))
    uri_b = FrozenSource(Path("file:test_mem_a?mode=memory"))
    assert connection_cache_scope(uri_a) != connection_cache_scope(uri_b)

    # Ensure standalone ConnectionManager also matches FrozenSource scope on same file.
    raw_mgr = ConnectionManager(real_path)
    try:
        assert connection_cache_scope(raw_mgr) == connection_cache_scope(src_a)
    finally:
        raw_mgr.close_all()
