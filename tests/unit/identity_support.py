"""Explicit permanent identity rows for isolated unit-test fixture construction."""

import sqlite3
from contextlib import nullcontext
from uuid import UUID


def seed_identity(owner, mod_uid: str, game: str, *, source="nexus", raw=None) -> None:
    """Seed an already allocated fixture UUID without interpreting legacy IDs."""
    mod_uid = str(UUID(mod_uid))
    connection_manager = getattr(owner, "conn_mgr", owner)
    if raw is None and source != "offsite":
        raw = str(UUID(mod_uid).int)
    connection = (
        nullcontext(connection_manager)
        if isinstance(connection_manager, sqlite3.Connection)
        else connection_manager.get_connection()
    )
    with connection as conn:
        conn.execute(
            "INSERT OR IGNORE INTO mod_identities "
            "(mod_uid, game_domain, source, provider_mod_id) VALUES (?, ?, ?, ?)",
            (mod_uid, game, source, raw),
        )
