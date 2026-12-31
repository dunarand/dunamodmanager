"""Explicit registry arrangements shared by database-backed tests."""

from uuid import uuid4

from dunamodmanager.core.models.enums import ModSourceType
from dunamodmanager.core.models.mod_identity import ModIdentity
from tests.test_doubles import mod_identity

__all__ = ["arrange_mod_identity", "local_mod_identity", "mod_identity"]


def arrange_mod_identity(database, mod_uid: str, game_domain: str, provider_id: str) -> None:
    """Persist an explicit UUID fixture before constructing its dependent state.

    Scenarios can prepare archive names and component folders before opening the
    DB; their chosen UUID and upstream fixture ID remain independent fields.
    """
    _store_identity(database, ModIdentity(mod_uid, game_domain, ModSourceType.NEXUS, provider_id))


def local_mod_identity(database, game_domain: str) -> ModIdentity:
    """Seed an existing offsite identity without adding an external reference binding."""
    identity = ModIdentity(str(uuid4()), game_domain, ModSourceType.OFFSITE)
    _store_identity(database, identity)
    return identity


def _store_identity(database, identity: ModIdentity) -> None:
    with database.get_connection() as conn:
        conn.execute(
            "INSERT INTO mod_identities (mod_uid, game_domain, source, provider_mod_id) "
            "VALUES (?, ?, ?, ?)",
            (identity.mod_uid, identity.game_domain, identity.source, identity.provider_mod_id),
        )
