"""Unit tests for execute_safe_readonly_filter_query."""

import sqlite3

import pytest

from dunamodmanager.core.db.filter_query import execute_safe_readonly_filter_query


@pytest.fixture
def sample_db_conn():
    conn = sqlite3.connect(":memory:")
    cursor = conn.cursor()
    cursor.execute(
        """
        CREATE TABLE mod_metadata (
            game_id TEXT,
            mod_uid TEXT,
            name TEXT,
            author TEXT
        )
        """
    )
    cursor.executemany(
        "INSERT INTO mod_metadata VALUES (?, ?, ?, ?)",
        [
            ("test_game", "8d5699c8-8534-5c29-9f9f-17eb2662aae8", "Cyber Vehicle", "ModderA"),
            ("test_game", "102", "Cyber Hair", "ModderB"),
            ("test_game", "103", "Radio Mod", "ModderA"),
            ("testgame", "201", "Swords Pack", "ModderC"),
        ],
    )
    conn.commit()
    yield conn
    conn.close()


def test_valid_select_query(sample_db_conn: sqlite3.Connection) -> None:
    matched_ids, err = execute_safe_readonly_filter_query(
        sample_db_conn,
        "SELECT mod_uid FROM mod_metadata WHERE author = 'ModderA'",
    )
    assert err is None
    assert matched_ids == {"8d5699c8-8534-5c29-9f9f-17eb2662aae8", "103"}


def test_valid_select_with_trailing_semicolon(sample_db_conn: sqlite3.Connection) -> None:
    matched_ids, err = execute_safe_readonly_filter_query(
        sample_db_conn,
        "SELECT mod_uid FROM mod_metadata WHERE name LIKE 'Cyber%';",
    )
    assert err is None
    assert matched_ids == {"8d5699c8-8534-5c29-9f9f-17eb2662aae8", "102"}


def test_valid_with_cte_query(sample_db_conn: sqlite3.Connection) -> None:
    cte_query = """
    WITH filtered AS (
        SELECT mod_uid FROM mod_metadata WHERE game_id = 'testgame'
    )
    SELECT mod_uid FROM filtered
    """
    matched_ids, err = execute_safe_readonly_filter_query(sample_db_conn, cte_query)
    assert err is None
    assert matched_ids == {"201"}


def test_empty_query_rejected(sample_db_conn: sqlite3.Connection) -> None:
    matched_ids, err = execute_safe_readonly_filter_query(sample_db_conn, "   ")
    assert err is not None
    assert "empty" in err.lower()
    assert len(matched_ids) == 0


@pytest.mark.parametrize(
    "disallowed_query",
    [
        "DELETE FROM mod_metadata WHERE mod_uid = '8d5699c8-8534-5c29-9f9f-17eb2662aae8'",
        "DROP TABLE mod_metadata",
        "INSERT INTO mod_metadata VALUES ('g', '1', 'n', 'a')",
        "UPDATE mod_metadata SET name = 'hacked'",
        "PRAGMA table_info(mod_metadata)",
        "ATTACH DATABASE 'foo.db' AS foo",
        "CREATE TABLE evil (x INT)",
        "SELECT mod_uid FROM mod_metadata; DROP TABLE mod_metadata",
        "SELECT mod_uid FROM mod_metadata WHERE mod_uid IN (PRAGMA compile_options)",
    ],
)
def test_disallowed_queries_blocked(
    sample_db_conn: sqlite3.Connection, disallowed_query: str
) -> None:
    matched_ids, err = execute_safe_readonly_filter_query(sample_db_conn, disallowed_query)
    assert err is not None
    assert len(matched_ids) == 0
    assert any(
        phrase in err.lower()
        for phrase in ("select or with", "multiple statements", "forbidden sql keyword")
    )


def test_sql_syntax_error_handled(sample_db_conn: sqlite3.Connection) -> None:
    matched_ids, err = execute_safe_readonly_filter_query(
        sample_db_conn,
        "SELECT FROM WHERE SYNTAX_ERROR",
    )
    assert err is not None
    assert "error" in err.lower()
    assert len(matched_ids) == 0


def test_result_budgets_reject_and_connection_remains_usable(sample_db_conn, monkeypatch):
    from dunamodmanager.core.db import filter_query
    from dunamodmanager.core.db.read_only import authorize

    sample_db_conn.set_authorizer(authorize)
    monkeypatch.setattr(filter_query, "MAX_RESULT_ROWS", 2)
    ids, error = execute_safe_readonly_filter_query(
        sample_db_conn, "SELECT mod_uid FROM mod_metadata"
    )
    assert ids == set() and error is not None
    monkeypatch.setattr(filter_query, "MAX_RESULT_ROWS", 100)
    monkeypatch.setattr(filter_query, "MAX_RESULT_BYTES", 10)
    ids, error = execute_safe_readonly_filter_query(
        sample_db_conn, "SELECT 'id', name FROM mod_metadata"
    )
    assert ids == set() and error is not None
    ids, error = execute_safe_readonly_filter_query(sample_db_conn, "SELECT 'ok'")
    assert ids == {"ok"} and error is None
    with pytest.raises(sqlite3.DatabaseError):
        sample_db_conn.execute("DELETE FROM mod_metadata")
