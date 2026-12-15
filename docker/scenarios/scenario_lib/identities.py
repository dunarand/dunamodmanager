"""Resolve synthetic provider catalogs at the library boundary."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import NAMESPACE_URL, uuid4, uuid5

if TYPE_CHECKING:
    from dunamodmanager.core.db import DatabaseManager

from dunamodmanager.core.models import ModSourceType, ProviderModReference
from dunamodmanager.core.models.mod_identity import ModIdentity


def scenario_mod_uid(
    db: DatabaseManager,
    game_domain: str,
    provider_mod_id: str | int,
    *,
    deterministic: bool = False,
) -> str:
    """Allocate/reuse a library parent for an explicit fake Nexus reference."""
    reference = ProviderModReference(game_domain, ModSourceType.NEXUS, str(provider_mod_id))
    if deterministic:
        # Fixture seeding only: retain the real repository's uniqueness and lookup
        # behavior while making UUID-based candidate tie breaking reproducible.
        uid = str(uuid5(NAMESPACE_URL, f"dmm-benchmark:{game_domain}:nexus:{provider_mod_id}"))
        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO mod_identities (mod_uid, game_domain, source, provider_mod_id) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(game_domain, source, provider_mod_id) DO NOTHING",
                (uid, reference.game_domain, reference.source, reference.provider_mod_id),
            )
    return db.identities.get_or_create(reference).mod_uid


def scenario_local_mod_uid(db: DatabaseManager, game_domain: str) -> str:
    """Seed one independent synthetic recipe owner without a provider binding."""
    identity = ModIdentity(str(uuid4()), game_domain, ModSourceType.OFFSITE)
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO mod_identities (mod_uid, game_domain, source) VALUES (?, ?, ?)",
            (identity.mod_uid, identity.game_domain, identity.source),
        )
    return identity.mod_uid
