"""Explicit registry arrangements shared by database-backed tests."""

from uuid import uuid4

from dunamodmanager.core.db.repositories.mod_identities_repo import ModIdentitiesRepository
from dunamodmanager.core.models.enums import ModSourceType
from dunamodmanager.core.models.mod_identity import ModIdentity, ProviderModReference


def mod_identity(database, game_domain: str, provider_id: str) -> str:
    """Allocate a fixture parent through the real registry before dependent state."""
    connection = getattr(database, "conn_mgr", database)
    return (
        ModIdentitiesRepository(connection)
        .get_or_create(ProviderModReference(game_domain, ModSourceType.NEXUS, provider_id))
        .mod_uid
    )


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
