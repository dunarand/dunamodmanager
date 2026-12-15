"""Allocate and resolve permanent mod identities independently of metadata."""

import sqlite3
from uuid import uuid4

from dunamodmanager.core.db.connection import ConnectionManager
from dunamodmanager.core.models.enums import ModSourceType
from dunamodmanager.core.models.mod_identity import (
    ModIdentity,
    ProviderModReference,
    normalize_game_domain,
    normalize_mod_uid,
)


class ModIdentityConflictError(ValueError):
    """The requested upstream association already belongs to a different mod."""


class ModIdentitiesRepository:
    """Own identity allocation, lookup, and explicit provider reassociation.

    All methods perform blocking database work and belong on backend workers.
    Database uniqueness serializes competing imports, including separate
    repository instances/processes; allocation never depends on fetched metadata.
    """

    def __init__(self, connection_mgr: ConnectionManager) -> None:
        self.conn_mgr = connection_mgr

    @staticmethod
    def _from_row(row: sqlite3.Row) -> ModIdentity:
        return ModIdentity(
            mod_uid=row["mod_uid"],
            game_domain=row["game_domain"],
            source=ModSourceType(row["source"]),
            provider_mod_id=row["provider_mod_id"],
        )

    def get(self, mod_uid: str) -> ModIdentity | None:
        """Resolve a UUID; return None for a valid UUID absent from the library."""
        mod_uid = normalize_mod_uid(mod_uid)
        with self.conn_mgr.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM mod_identities WHERE mod_uid = ?", (mod_uid,)
            ).fetchone()
        return self._from_row(row) if row is not None else None

    def list_for_game(self, game_domain: str) -> list[ModIdentity]:
        """Read a game's associations together on the calling worker's connection."""
        game_domain = normalize_game_domain(game_domain)
        with self.conn_mgr.get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM mod_identities WHERE game_domain = ?", (game_domain,)
            ).fetchall()
        return [self._from_row(row) for row in rows]

    def get_by_provider(self, reference: ProviderModReference) -> ModIdentity | None:
        """Resolve an upstream tuple without creating a library identity."""
        with self.conn_mgr.get_connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM mod_identities
                WHERE game_domain = ? AND source = ? AND provider_mod_id = ?
                """,
                (reference.game_domain, reference.source, reference.provider_mod_id),
            ).fetchone()
        return self._from_row(row) if row is not None else None

    def get_by_provider_id(self, game_domain: str, provider_mod_id: str) -> ModIdentity | None:
        """Resolve an identity by its provider mod ID in the given game domain."""
        game_domain = normalize_game_domain(game_domain)
        with self.conn_mgr.get_connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM mod_identities
                WHERE game_domain = ? AND provider_mod_id = ?
                """,
                (game_domain, str(provider_mod_id).strip()),
            ).fetchone()
        return self._from_row(row) if row is not None else None

    def get_or_create(self, reference: ProviderModReference) -> ModIdentity:
        """Atomically reuse or allocate an identity for the complete upstream tuple.

        A repeated import/refresh retains the stored identifier and provider
        spelling. Only a collision on the upstream tuple is ignored; unrelated
        integrity, storage, and locking errors propagate to the caller.
        """
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO mod_identities (mod_uid, game_domain, source, provider_mod_id)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(game_domain, source, provider_mod_id) DO NOTHING
                """,
                (
                    str(uuid4()),
                    reference.game_domain,
                    reference.source,
                    reference.provider_mod_id,
                ),
            )
            row = conn.execute(
                """
                SELECT * FROM mod_identities
                WHERE game_domain = ? AND source = ? AND provider_mod_id = ?
                """,
                (reference.game_domain, reference.source, reference.provider_mod_id),
            ).fetchone()
            if row is None:
                raise RuntimeError("Allocated mod identity could not be resolved")
            identity = self._from_row(row)
        return identity

    def set_provider(self, mod_uid: str, reference: ProviderModReference) -> ModIdentity:
        """Change an association without changing the UUID or silently merging mods.

        Raise KeyError if the UUID does not exist and ModIdentityConflictError
        if another mod owns the upstream tuple. Failed updates leave both
        identities unchanged. Dependent game-scoped state must be coordinated
        by the service when correcting the game domain.
        """
        mod_uid = normalize_mod_uid(mod_uid)
        try:
            with self.conn_mgr.get_connection() as conn:
                cursor = conn.execute(
                    """
                    UPDATE mod_identities SET game_domain = ?, source = ?, provider_mod_id = ?
                    WHERE mod_uid = ?
                    """,
                    (reference.game_domain, reference.source, reference.provider_mod_id, mod_uid),
                )
                if cursor.rowcount == 0:
                    raise KeyError(mod_uid)
                row = conn.execute(
                    "SELECT * FROM mod_identities WHERE mod_uid = ?", (mod_uid,)
                ).fetchone()
                if row is None:
                    raise RuntimeError("Updated mod identity could not be resolved")
                identity = self._from_row(row)
        except sqlite3.IntegrityError as exc:
            if exc.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                raise ModIdentityConflictError(
                    "The upstream mod is already associated with another library identity"
                ) from exc
            raise
        return identity

    def get_or_create_offsite_reference(self, game_domain: str, reference_key: str) -> ModIdentity:
        """Reuse an offsite prerequisite identity by its stable external reference.

        The reference identifies a URL or an owner-scoped label, not a mod ID.
        Allocate the binding and identity together, serializing competing refreshes.
        """
        game_domain = normalize_game_domain(game_domain)
        if not reference_key:
            raise ValueError("An external prerequisite requires a stable reference")
        with self.conn_mgr.get_connection() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT i.* FROM mod_reference_bindings r "
                "JOIN mod_identities i ON i.mod_uid = r.mod_uid "
                "WHERE r.game_domain = ? AND r.reference_key = ?",
                (game_domain, reference_key),
            ).fetchone()
            if row is not None:
                return self._from_row(row)
            identity = ModIdentity(str(uuid4()), game_domain, ModSourceType.OFFSITE)
            conn.execute(
                "INSERT INTO mod_identities (mod_uid, game_domain, source) VALUES (?, ?, ?)",
                (identity.mod_uid, identity.game_domain, identity.source),
            )
            conn.execute(
                "INSERT INTO mod_reference_bindings (game_domain, reference_key, mod_uid) "
                "VALUES (?, ?, ?)",
                (game_domain, reference_key, identity.mod_uid),
            )
        return identity
