"""Recovery-sidecar preservation and baseline foreign-key validation tests."""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from dunamodmanager.core.constants.database import CURRENT_SCHEMA_VERSION
from dunamodmanager.core.db.connection import ConnectionManager
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.db.read_only import open_database
from dunamodmanager.core.db.schema import create_tables
from dunamodmanager.core.observation import ObservationError

GAME = "test_game"
MOD_UID = "m1"

_SEED_WAL_SCRIPT = """
import os
import sys
from pathlib import Path

from dunamodmanager.core.db.manager import DatabaseManager

db_path = Path(sys.argv[1])
game = sys.argv[2]
mod_uid = sys.argv[3]
name = sys.argv[4]

db = DatabaseManager(db_path)
with db.get_connection() as conn:
    conn.execute(
        "INSERT INTO mod_identities (mod_uid, game_domain, source, provider_mod_id) "
        "VALUES (?, ?, 'offsite', NULL)",
        (mod_uid, game),
    )
    conn.execute(
        "INSERT INTO mod_metadata (game_id, mod_uid, name) VALUES (?, ?, ?)",
        (game, mod_uid, name),
    )
os._exit(0)
"""

_OPEN_MANAGER_SCRIPT = """
import json
import sys
from pathlib import Path

from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.observation import ObservationError

db_path = Path(sys.argv[1])
game = sys.argv[2]
mod_uid = sys.argv[3]

try:
    db = DatabaseManager(db_path)
except ObservationError as exc:
    print(json.dumps({"error_code": exc.code, "message": str(exc), "details": exc.details}))
    raise SystemExit(2)

try:
    row = db.get_mod_metadata(game, mod_uid)
    print(json.dumps({"ok": True, "name": row["name"] if row is not None else None}))
finally:
    db.close()
"""


def _run_python(code: str, *args: str, env_root: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["HOME"] = str(env_root / "home")
    env["XDG_CONFIG_HOME"] = str(env_root / "xdg_config")
    env["XDG_DATA_HOME"] = str(env_root / "xdg_data")
    env["XDG_CACHE_HOME"] = str(env_root / "xdg_cache")
    for key in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
        Path(env[key]).mkdir(parents=True, exist_ok=True)
    return subprocess.run(
        [sys.executable, "-c", code, *args],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def _seed_uncheckpointed_wal_fixture(tmp_path: Path) -> tuple[bytes, bytes]:
    fixture_dir = tmp_path / "seed"
    fixture_dir.mkdir()
    db_path = fixture_dir / "library.sqlite"
    proc = _run_python(
        _SEED_WAL_SCRIPT, str(db_path), GAME, MOD_UID, "recent", env_root=fixture_dir
    )
    assert proc.returncode == 0, proc.stderr
    wal_path = Path(f"{db_path}-wal")
    assert db_path.is_file() and db_path.stat().st_size > 0
    assert wal_path.is_file() and wal_path.stat().st_size > 0
    return db_path.read_bytes(), wal_path.read_bytes()


def test_uncheckpointed_wal_pair_control_recovers_metadata(tmp_path: Path) -> None:
    main_bytes, wal_bytes = _seed_uncheckpointed_wal_fixture(tmp_path)
    control_dir = tmp_path / "control"
    control_dir.mkdir()
    db_path = control_dir / "library.sqlite"
    db_path.write_bytes(main_bytes)
    Path(f"{db_path}-wal").write_bytes(wal_bytes)

    proc = _run_python(_OPEN_MANAGER_SCRIPT, str(db_path), GAME, MOD_UID, env_root=control_dir)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload == {"ok": True, "name": "recent"}

    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("truncate_main", [False, True], ids=["missing_main", "empty_main"])
def test_startup_preserves_unpaired_wal_in_fresh_subprocess(
    tmp_path: Path, truncate_main: bool
) -> None:
    _, wal_bytes = _seed_uncheckpointed_wal_fixture(tmp_path)
    case_dir = tmp_path / ("empty" if truncate_main else "missing")
    case_dir.mkdir()
    db_path = case_dir / "library.sqlite"
    wal_path = Path(f"{db_path}-wal")
    wal_path.write_bytes(wal_bytes)
    if truncate_main:
        db_path.write_bytes(b"")

    proc = _run_python(_OPEN_MANAGER_SCRIPT, str(db_path), GAME, MOD_UID, env_root=case_dir)
    assert proc.returncode == 2, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    payload = json.loads(proc.stdout)
    assert payload["error_code"] == "database_recovery_required"
    assert wal_path.is_file()
    assert wal_path.read_bytes() == wal_bytes
    if truncate_main:
        assert db_path.is_file()
        assert db_path.read_bytes() == b""
    else:
        assert not db_path.exists()

    with pytest.raises(ObservationError) as ro_exc:
        with open_database(db_path):
            pytest.fail("open_database must refuse unpaired WAL sidecar")
    assert ro_exc.value.code == "database_recovery_required"
    assert wal_path.read_bytes() == wal_bytes
    if truncate_main:
        assert db_path.read_bytes() == b""
    else:
        assert not db_path.exists()


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
@pytest.mark.parametrize("truncate_main", [False, True], ids=["missing_main", "empty_main"])
def test_connection_and_manager_reject_any_recovery_sidecar_with_missing_or_empty_main(
    tmp_path: Path, suffix: str, truncate_main: bool
) -> None:
    db_path = tmp_path / "library.sqlite"
    sidecar_path = Path(f"{db_path}{suffix}")
    sentinel = b"recovery-artifact-bytes"
    sidecar_path.write_bytes(sentinel)
    if truncate_main:
        db_path.write_bytes(b"")

    with pytest.raises(ObservationError) as mgr_exc:
        DatabaseManager(db_path)
    assert mgr_exc.value.code == "database_recovery_required"
    assert sidecar_path.read_bytes() == sentinel
    assert (db_path.read_bytes() == b"") if truncate_main else (not db_path.exists())

    conn_mgr = ConnectionManager(db_path)
    with pytest.raises(ObservationError) as conn_exc:
        with conn_mgr.get_connection():
            pytest.fail("ConnectionManager must refuse opening alongside recovery sidecar")
    assert conn_exc.value.code == "database_recovery_required"
    assert sidecar_path.read_bytes() == sentinel
    assert (db_path.read_bytes() == b"") if truncate_main else (not db_path.exists())


def test_fresh_and_empty_paths_without_sidecars_initialize_normally(tmp_path: Path) -> None:
    fresh_path = tmp_path / "fresh.sqlite"
    empty_path = tmp_path / "empty.sqlite"
    empty_path.write_bytes(b"")

    for target in (fresh_path, empty_path):
        with closing(DatabaseManager(target)) as db:
            with db.get_connection() as conn:
                assert conn.execute("PRAGMA user_version").fetchone()[0] == CURRENT_SCHEMA_VERSION


def test_live_database_with_active_wal_reopens_cleanly(tmp_path: Path) -> None:
    db_path = tmp_path / "live.sqlite"
    with closing(DatabaseManager(db_path)) as writer:
        with writer.get_connection() as conn:
            conn.execute(
                "INSERT INTO mod_identities (mod_uid, game_domain, source, provider_mod_id) "
                "VALUES (?, ?, 'offsite', NULL)",
                (MOD_UID, GAME),
            )
            conn.execute(
                "INSERT INTO mod_metadata (game_id, mod_uid, name) VALUES (?, ?, ?)",
                (GAME, MOD_UID, "active"),
            )
        with closing(DatabaseManager(db_path)) as reader:
            row = reader.get_mod_metadata(GAME, MOD_UID)
            assert row is not None and row["name"] == "active"


def _seed_damaged_v0_database(db_path: Path, *, wal_mode: bool, orphan_count: int = 1) -> None:
    with closing(sqlite3.connect(db_path)) as conn:
        if wal_mode:
            conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=OFF;")
        create_tables(conn)
        for index in range(orphan_count):
            uid = MOD_UID if index == 0 else f"m{index + 1}"
            conn.execute(
                "INSERT INTO mod_metadata (game_id, mod_uid, name) VALUES (?, ?, ?)",
                (GAME, uid, "synthetic"),
            )
        conn.execute("PRAGMA user_version = 0;")
        conn.commit()

    with closing(sqlite3.connect(db_path)) as conn:
        assert len(conn.execute("PRAGMA foreign_key_check").fetchall()) == orphan_count


@pytest.mark.parametrize("wal_mode", [False, True], ids=["delete_mode", "wal_mode"])
def test_baseline_upgrade_rejects_broken_foreign_keys_without_mutating_database(
    tmp_path: Path, wal_mode: bool
) -> None:
    db_path = tmp_path / "damaged_v0.sqlite"
    _seed_damaged_v0_database(db_path, wal_mode=wal_mode)

    with pytest.raises(ObservationError) as exc_info:
        DatabaseManager(db_path)
    assert exc_info.value.code == "integrity_error"
    violations = exc_info.value.details["violations"]
    assert isinstance(violations, list)
    assert violations[0]["table"] == "mod_metadata"
    assert violations[0]["parent"] == "mod_identities"
    assert exc_info.value.details["truncated"] is False

    # Reopen separately and verify version, journal mode, optional tables, and orphan row.
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        expected_mode = "wal" if wal_mode else "delete"
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == expected_mode
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'").fetchall()
        }
        assert "game_removal_journal" not in tables
        assert "mod_metadata_provenance" not in tables
        rows = conn.execute("SELECT game_id, mod_uid, name FROM mod_metadata").fetchall()
        assert rows == [(GAME, MOD_UID, "synthetic")]

    # Read-only inspection also rejects the damaged unversioned baseline.
    with pytest.raises(ObservationError) as ro_exc:
        with open_database(db_path):
            pytest.fail("open_database must reject v0 database with foreign-key violations")
    assert ro_exc.value.code == "integrity_error"


def test_repaired_baseline_database_upgrades_and_returns_metadata(tmp_path: Path) -> None:
    damaged_path = tmp_path / "damaged_v0.sqlite"
    repaired_path = tmp_path / "repaired_v0.sqlite"
    _seed_damaged_v0_database(damaged_path, wal_mode=False)
    shutil.copy2(damaged_path, repaired_path)

    with closing(sqlite3.connect(repaired_path)) as conn:
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute(
            "INSERT INTO mod_identities (mod_uid, game_domain, source, provider_mod_id) "
            "VALUES (?, ?, 'offsite', NULL)",
            (MOD_UID, GAME),
        )
        conn.commit()

    # Valid v0 database passes read-only inspection without changing its version.
    with open_database(repaired_path) as ro_conn:
        assert ro_conn.execute("PRAGMA user_version").fetchone()[0] == 0

    with closing(DatabaseManager(repaired_path)) as db:
        row = db.get_mod_metadata(GAME, MOD_UID)
        assert row is not None
        assert row["name"] == "synthetic"
        with db.get_connection() as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == CURRENT_SCHEMA_VERSION
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_baseline_foreign_key_error_caps_reported_violation_sample(tmp_path: Path) -> None:
    db_path = tmp_path / "many_orphans.sqlite"
    _seed_damaged_v0_database(db_path, wal_mode=False, orphan_count=12)

    with pytest.raises(ObservationError) as exc_info:
        DatabaseManager(db_path)
    assert exc_info.value.code == "integrity_error"
    violations = exc_info.value.details["violations"]
    assert isinstance(violations, list)
    assert len(violations) == 10
    assert exc_info.value.details["truncated"] is True


def test_corrupted_sqlite_header_and_btree_fail_closed_and_preserve_bytes(
    tmp_path: Path,
) -> None:
    """Corrupt SQLite headers and damaged pages fail closed without altering on-disk bytes."""
    not_a_db = tmp_path / "not_a_db.sqlite"
    not_a_db_bytes = b"not a valid sqlite database header" * 16
    not_a_db.write_bytes(not_a_db_bytes)

    with pytest.raises(sqlite3.DatabaseError):
        DatabaseManager(not_a_db)
    assert not_a_db.read_bytes() == not_a_db_bytes
    with pytest.raises(ObservationError) as ro_exc:
        with open_database(not_a_db):
            pytest.fail("open_database must reject non-SQLite file")
    assert ro_exc.value.code == "database_error"
    assert not_a_db.read_bytes() == not_a_db_bytes

    corrupt_page = tmp_path / "corrupt_page.sqlite"
    with closing(DatabaseManager(corrupt_page)) as seeded:
        with seeded.get_connection() as conn:
            conn.execute(
                "INSERT INTO mod_identities (mod_uid, game_domain, source, provider_mod_id) "
                "VALUES (?, ?, 'offsite', NULL)",
                (MOD_UID, GAME),
            )
    raw = bytearray(corrupt_page.read_bytes())
    assert len(raw) >= 4096
    raw[100:256] = b"\xff" * 156
    corrupt_page.write_bytes(bytes(raw))
    damaged_snapshot = corrupt_page.read_bytes()

    with pytest.raises(sqlite3.DatabaseError):
        DatabaseManager(corrupt_page)
    assert corrupt_page.read_bytes() == damaged_snapshot
    with pytest.raises(ObservationError) as ro_corrupt:
        with open_database(corrupt_page):
            pytest.fail("open_database must reject corrupted SQLite page")
    assert ro_corrupt.value.code == "database_error"
    assert corrupt_page.read_bytes() == damaged_snapshot


def test_readonly_database_startup_fails_closed_and_closes_connections(
    tmp_path: Path,
) -> None:
    """Initializing DatabaseManager on a read-only database fails closed and cleans up handles."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("Root ignores POSIX read-only permission bits")

    ro_dir = tmp_path / "readonly_dir"
    ro_dir.mkdir()
    db_path = ro_dir / "ro.sqlite"
    db_path.write_bytes(b"")
    db_path.chmod(0o444)
    ro_dir.chmod(0o555)
    try:
        with pytest.raises(sqlite3.OperationalError):
            DatabaseManager(db_path)
        assert db_path.read_bytes() == b""
    finally:
        ro_dir.chmod(0o755)
        db_path.chmod(0o644)


def test_init_pragmas_retries_transient_busy_exhausts_deadline_and_propagates_other_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_init_pragmas retries transient SQLITE_BUSY, stops at deadline, and propagates errors."""
    from dunamodmanager.core.db import schema as db_schema

    class _FakeBusyError(sqlite3.OperationalError):
        def __init__(self, message: str, code: int) -> None:
            super().__init__(message)
            self.sqlite_errorcode = code

    class _FakeConn:
        def __init__(self, wal_outcomes: list[object]) -> None:
            self._wal_outcomes = list(wal_outcomes)
            self.statements: list[str] = []

        def execute(self, sql: str):
            self.statements.append(sql)
            if sql == "PRAGMA busy_timeout":
                return type("_Cursor", (), {"fetchone": lambda self: (50,)})()
            if sql == "PRAGMA journal_mode=WAL;":
                outcome = self._wal_outcomes.pop(0)
                if isinstance(outcome, Exception):
                    raise outcome
                return type("_Cursor", (), {"fetchone": lambda self: ("wal",)})()
            return type("_Cursor", (), {"fetchone": lambda self: None})()

    now = [0.0]

    def fake_sleep(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr(db_schema.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(db_schema.time, "sleep", fake_sleep)

    # 1. Transient SQLITE_BUSY succeeds on third attempt.
    conn_ok = _FakeConn(
        [
            _FakeBusyError("database is locked", sqlite3.SQLITE_BUSY),
            _FakeBusyError("database is locked", sqlite3.SQLITE_BUSY),
            "wal",
        ]
    )
    db_schema._init_pragmas(conn_ok)  # type: ignore[arg-type]
    assert conn_ok.statements.count("PRAGMA journal_mode=WAL;") == 3
    assert "PRAGMA foreign_keys=ON;" in conn_ok.statements

    # 2. Persistent SQLITE_BUSY exhausts deadline and raises.
    now[0] = 0.0
    conn_busy = _FakeConn([_FakeBusyError("locked", sqlite3.SQLITE_BUSY)] * 20)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        db_schema._init_pragmas(conn_busy)  # type: ignore[arg-type]
    assert now[0] >= 0.05

    # 3. Non-busy OperationalError raises immediately without retrying.
    now[0] = 0.0
    conn_ro = _FakeConn([_FakeBusyError("readonly database", sqlite3.SQLITE_READONLY)])
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        db_schema._init_pragmas(conn_ro)  # type: ignore[arg-type]
    assert conn_ro.statements.count("PRAGMA journal_mode=WAL;") == 1
    assert now[0] == 0.0
