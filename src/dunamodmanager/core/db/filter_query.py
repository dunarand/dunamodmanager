"""Safe read-only SQL query validator and executor for library mod filtering."""

import logging
import re
import sqlite3
from pathlib import Path

from dunamodmanager.core.db.read_only import open_database
from dunamodmanager.core.observation import ObservationError

logger = logging.getLogger(__name__)

MAX_RESULT_ROWS = 100_000
MAX_RESULT_BYTES = 16 * 1024 * 1024

# Disallowed SQL keywords that modify state, structure, or attach external files.
FORBIDDEN_KEYWORDS = {
    "INSERT",
    "UPDATE",
    "DELETE",
    "DROP",
    "ALTER",
    "CREATE",
    "ATTACH",
    "DETACH",
    "PRAGMA",
    "REPLACE",
    "TRUNCATE",
    "GRANT",
    "REVOKE",
    "VACUUM",
    "UPSERT",
}

# Regex pattern matching any forbidden keyword as a whole word (case-insensitive).
_FORBIDDEN_PATTERN = re.compile(
    r"\b(" + "|".join(FORBIDDEN_KEYWORDS) + r")\b",
    re.IGNORECASE,
)


def execute_filter_query(
    db_path: Path, raw_query: str, *, timeout: float = 5.0
) -> tuple[set[str], str | None]:
    """Execute untrusted filter SQL on a separate, bounded read-only connection."""
    try:
        with open_database(db_path, timeout=timeout) as conn:
            return execute_safe_readonly_filter_query(conn, raw_query)
    except ObservationError as exc:
        return set(), str(exc)


def execute_safe_readonly_filter_query(
    conn: sqlite3.Connection,
    raw_query: str,
) -> tuple[set[str], str | None]:
    """Validates and executes a read-only SQL query returning mod IDs.

    Rules enforced:
    - Query must not be empty.
    - Query must begin with SELECT or WITH (ignoring whitespace).
    - Query must not contain forbidden mutation/administrative statements.
    - Query must not contain multiple chained statements (e.g. semicolon followed by commands).

    Args:
        conn: An active SQLite database connection.
        raw_query: The user-supplied SQL query string.

    Returns:
        tuple of (matched_ids, error_message).
        If successful, error_message is None and matched_ids is a set of string IDs.
        If validation or execution fails, matched_ids is empty and error_message is populated.
    """
    query = raw_query.strip()
    if not query:
        return set(), "Query cannot be empty."

    # Strip trailing semicolon if present
    if query.endswith(";"):
        query = query[:-1].strip()

    # Prevent multiple statements
    if ";" in query:
        return set(), "Multiple statements are not permitted."

    # Must start with SELECT or WITH
    first_token = query.split(maxsplit=1)[0].upper()
    if first_token not in ("SELECT", "WITH"):
        return set(), "Query must start with SELECT or WITH."

    # Check for forbidden keywords
    match = _FORBIDDEN_PATTERN.search(query)
    if match:
        return set(), f"Forbidden SQL keyword '{match.group(1).upper()}' is not allowed."

    cursor = None
    try:
        cursor = conn.cursor()
        cursor.execute(query)
        matched_ids: set[str] = set()
        result_bytes = 0
        for count, row in enumerate(cursor, 1):
            values = row if isinstance(row, (sqlite3.Row, tuple, list)) else (row,)
            result_bytes += sum(
                len(value.encode("utf-8"))
                if isinstance(value, str)
                else len(value)
                if isinstance(value, bytes)
                else 8
                for value in values
            )
            if count > MAX_RESULT_ROWS or result_bytes > MAX_RESULT_BYTES:
                return set(), "Query result exceeds the allowed limit."
            if isinstance(row, sqlite3.Row):
                keys = row.keys()
                if "mod_uid" in keys and row["mod_uid"] is not None:
                    matched_ids.add(str(row["mod_uid"]))
                elif "id" in keys and row["id"] is not None:
                    matched_ids.add(str(row["id"]))
                elif len(row) > 0 and row[0] is not None:
                    matched_ids.add(str(row[0]))
            elif isinstance(row, (tuple, list)):
                if len(row) > 0 and row[0] is not None:
                    matched_ids.add(str(row[0]))
            elif row is not None:
                matched_ids.add(str(row))

        return matched_ids, None
    except sqlite3.Error as e:
        logger.debug("Filter query failed: %s", e)
        return set(), f"SQL syntax or execution error: {e}"
    except Exception as e:
        logger.warning("Unexpected error during filter query: %s", e, exc_info=True)
        return set(), f"Unexpected error: {e}"
    finally:
        if cursor is not None:
            cursor.close()
