"""Existing-baseline SQLite access with bounded, authorized read statements."""

import sqlite3
import time
from collections.abc import Generator
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

from dunamodmanager.core.constants.database import CURRENT_SCHEMA_VERSION
from dunamodmanager.core.db.connection import check_database_recovery_sidecars
from dunamodmanager.core.db.schema import create_tables
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.observation import ObservationError

# These PRAGMAs only observe the current connection/schema; all others are denied.
_INTROSPECTION = {
    "table_info",
    "table_xinfo",
    "index_list",
    "index_info",
    "index_xinfo",
    "foreign_key_list",
    "foreign_key_check",
}
_VALUE_PRAGMAS = {"user_version", "schema_version", "application_id", "compile_options"}
_READ_ACTIONS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_RECURSIVE}


def authorize(
    action: int, arg1: str | None, arg2: str | None, database: str | None, source: str | None
) -> int:
    if action in _READ_ACTIONS:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower() not in {
        "load_extension",
        "readfile",
        "writefile",
    }:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_PRAGMA:
        name = (arg1 or "").lower()
        if name in _INTROSPECTION or (name in _VALUE_PRAGMAS and arg2 is None):
            return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


@lru_cache(maxsize=1)
def baseline_layout() -> dict[str, tuple[tuple[object, ...], ...]]:
    """Derive the supported shape from the canonical schema, only in memory."""
    conn = sqlite3.connect(":memory:")
    try:
        create_tables(conn)
        return {
            row[0]: tuple(
                tuple(column)
                for column in conn.execute('PRAGMA table_info("' + row[0].replace('"', '""') + '")')
            )
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
    finally:
        conn.close()


def validate_foreign_keys(conn: sqlite3.Connection) -> None:
    """Reject a database when existing rows violate declared foreign-key constraints."""
    cursor = conn.execute("PRAGMA foreign_key_check")
    try:
        violations = cursor.fetchmany(11)
    finally:
        cursor.close()
    if not violations:
        return
    truncated = len(violations) > 10
    sample = [
        {
            "table": str(row[0]),
            "rowid": row[1],
            "parent": str(row[2]),
            "fkid": row[3],
        }
        for row in violations[:10]
    ]
    tables = ", ".join(sorted({entry["table"] for entry in sample}))
    raise ObservationError(
        "integrity_error",
        f"Database foreign-key integrity check failed for table(s): {tables}. "
        "No upgrade or deletion was performed.",
        {"violations": sample, "truncated": truncated},
    )


def validate_schema(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version not in (0, CURRENT_SCHEMA_VERSION):
        raise ObservationError(
            "unsupported_schema",
            translate("cli.inspect.unsupported_schema"),
            {"version": version, "supported_version": CURRENT_SCHEMA_VERSION},
        )
    for table, columns in baseline_layout().items():
        actual = tuple(
            tuple(row)
            for row in conn.execute('PRAGMA table_info("' + table.replace('"', '""') + '")')
        )
        # Additional columns are compatible; every baseline column must retain its definition.
        if any(column not in actual for column in columns):
            raise ObservationError(
                "unsupported_schema",
                translate("cli.inspect.unsupported_schema"),
                {"table": table, "version": version},
            )
    if version == 0:
        validate_foreign_keys(conn)


@contextmanager
def open_database(path: Path, *, timeout: float = 5.0) -> Generator[sqlite3.Connection, None, None]:
    """Never initialize, migrate, change journal mode, or reopen read-write."""
    resolved_path = path.resolve()
    check_database_recovery_sidecars(resolved_path)
    if not path.is_file():
        raise ObservationError(
            "database_missing", translate("cli.inspect.database_missing"), {"path": str(path)}
        )
    deadline = time.monotonic() + timeout
    try:
        conn = sqlite3.connect(resolved_path.as_uri() + "?mode=ro", uri=True, timeout=timeout)
    except sqlite3.Error as exc:
        raise ObservationError(
            "database_error",
            translate("cli.inspect.database_error"),
            {"sqlite_code": getattr(exc, "sqlite_errorname", None)},
        ) from exc
    denied = False

    def check_authorization(
        action: int, arg1: str | None, arg2: str | None, database: str | None, source: str | None
    ) -> int:
        nonlocal denied
        verdict = authorize(action, arg1, arg2, database, source)
        denied = denied or verdict == sqlite3.SQLITE_DENY
        return verdict

    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute(f"PRAGMA busy_timeout={max(1, int(timeout * 1000))}")
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 8 * 1024 * 1024)
        conn.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 1024 * 1024)
        # Extension loading stays disabled (SQLite's default); no custom SQL functions.
        conn.set_authorizer(check_authorization)
        conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        validate_schema(conn)
        if time.monotonic() >= deadline:
            raise ObservationError("query_timeout", translate("cli.inspect.query_timeout"))
        yield conn
    except sqlite3.Error as exc:
        if time.monotonic() >= deadline:
            raise ObservationError("query_timeout", translate("cli.inspect.query_timeout")) from exc
        code = (
            "query_rejected"
            if denied
            or getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_AUTH
            or isinstance(exc, sqlite3.ProgrammingError)
            else "database_error"
        )
        msg = (
            translate("cli.inspect.query_rejected")
            if code == "query_rejected"
            else translate("cli.inspect.database_error")
        )
        raise ObservationError(
            code,
            msg,
            {"sqlite_code": getattr(exc, "sqlite_errorname", None)},
        ) from exc
    finally:
        conn.close()
