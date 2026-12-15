"""Explicit UUID fixtures for GUI tests that own scratch SQLite libraries."""

from uuid import NAMESPACE_URL, UUID, uuid5


def uid(value):
    return str(uuid5(NAMESPACE_URL, f"dmm-test:{value}"))


def seed_parents(db, mod_uids, game="test_game"):
    """Seed explicitly named local parents; no provider identity inference."""
    with db.get_connection() as conn:
        for mod_uid in mod_uids:
            conn.execute(
                "INSERT INTO mod_identities (mod_uid, game_domain, source) "
                "VALUES (?, ?, 'offsite') "
                "ON CONFLICT(mod_uid) DO NOTHING",
                (str(UUID(mod_uid)), game),
            )
