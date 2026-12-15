"""SQLite API scopes, including lazy row stepping and transaction completion."""

import sqlite3
from collections.abc import Callable
from typing import Any, Literal

from dunamodmanager.core.utils.timing import timed, timing_enabled


class TimedCursor(sqlite3.Cursor):
    """Preserve sqlite cursor behavior while optionally recording SQLite calls."""

    @timed("db")
    def execute(self, sql: str, parameters: Any = (), /) -> "TimedCursor":
        super().execute(sql, parameters)
        return self

    @timed("db")
    def executemany(self, sql: str, seq_of_parameters: Any, /) -> "TimedCursor":
        super().executemany(sql, seq_of_parameters)
        return self

    @timed("db")
    def executescript(self, sql_script: str, /) -> "TimedCursor":
        super().executescript(sql_script)
        return self

    @timed("db")
    def fetchone(self) -> Any:
        return super().fetchone()

    @timed("db")
    def fetchmany(self, size: int | None = None) -> list[Any]:
        return super().fetchmany() if size is None else super().fetchmany(size)

    @timed("db")
    def fetchall(self) -> list[Any]:
        return super().fetchall()

    @timed("db")
    def __next__(self) -> Any:
        return super().__next__()


class TimedConnection(sqlite3.Connection):
    """Use the same SQLite handle, transactions and row factory as production."""

    @timed("db")
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)

    def cursor(
        self, factory: Callable[[sqlite3.Connection], sqlite3.Cursor] | None = None
    ) -> sqlite3.Cursor:
        return super().cursor(factory or (TimedCursor if timing_enabled() else sqlite3.Cursor))

    def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
        if not timing_enabled():
            return super().execute(sql, parameters)
        return self.cursor().execute(sql, parameters)

    def executemany(self, sql: str, parameters: Any, /) -> sqlite3.Cursor:
        if not timing_enabled():
            return super().executemany(sql, parameters)
        return self.cursor().executemany(sql, parameters)

    def executescript(self, sql_script: str, /) -> sqlite3.Cursor:
        if not timing_enabled():
            return super().executescript(sql_script)
        return self.cursor().executescript(sql_script)

    @timed("db")
    def commit(self) -> None:
        super().commit()

    @timed("db")
    def rollback(self) -> None:
        super().rollback()

    @timed("db")
    def close(self) -> None:
        super().close()

    @timed("db")
    def __exit__(self, *args: Any) -> Literal[False]:
        return super().__exit__(*args)
