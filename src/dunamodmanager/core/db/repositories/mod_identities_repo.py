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

_PROVIDER_CACHE_TABLES = (
    "mod_files",
    "mod_file_updates",
    "mod_requirements",
    "mod_dlc_requirements",
    "mod_requirements_sync",
    "mod_ignored_updates",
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

    def list_by_provider_id(
        self,
        game_domain: str,
        provider_mod_id: str,
        source: ModSourceType | str | None = None,
    ) -> list[ModIdentity]:
        """Return all identities matching a provider mod ID in the given game domain."""
        game_domain = normalize_game_domain(game_domain)
        pid = str(provider_mod_id).strip()
        with self.conn_mgr.get_connection() as conn:
            if source is not None:
                source_val = source.value if isinstance(source, ModSourceType) else str(source)
                rows = conn.execute(
                    """
                    SELECT * FROM mod_identities
                    WHERE game_domain = ? AND source = ? AND provider_mod_id = ?
                    ORDER BY source ASC, mod_uid ASC
                    """,
                    (game_domain, source_val, pid),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM mod_identities
                    WHERE game_domain = ? AND provider_mod_id = ?
                    ORDER BY source ASC, mod_uid ASC
                    """,
                    (game_domain, pid),
                ).fetchall()
        return [self._from_row(row) for row in rows]

    def get_by_provider_id(
        self,
        game_domain: str,
        provider_mod_id: str,
        source: ModSourceType | str | None = None,
    ) -> ModIdentity | None:
        """Resolve an identity by its provider mod ID, optionally filtered by source.

        When source is omitted and multiple providers share the same slug/ID,
        raise ModIdentityConflictError so callers disambiguate explicitly.
        """
        matches = self.list_by_provider_id(game_domain, provider_mod_id, source=source)
        if not matches:
            return None
        if len(matches) > 1:
            sources = ", ".join(m.source.value for m in matches)
            raise ModIdentityConflictError(
                f"Provider mod ID '{provider_mod_id}' matches multiple sources ({sources})"
            )
        return matches[0]

    def allocate_offsite(self, game_domain: str) -> ModIdentity:
        """Allocate a fresh offsite identity without binding it to any archive filename."""
        game_domain = normalize_game_domain(game_domain)
        identity = ModIdentity(str(uuid4()), game_domain, ModSourceType.OFFSITE)
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                "INSERT INTO mod_identities (mod_uid, game_domain, source) VALUES (?, ?, ?)",
                (identity.mod_uid, identity.game_domain, identity.source),
            )
        return identity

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
        identities unchanged. Changing the upstream source or provider ID clears
        provider-scoped cache tables and obsolete local-archive bindings while
        preserving local archives and custom user requirements.
        """
        mod_uid = normalize_mod_uid(mod_uid)
        provider_changed = False
        old_domain = ""
        try:
            with self.conn_mgr.get_connection() as conn:
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT * FROM mod_identities WHERE mod_uid = ?", (mod_uid,)
                ).fetchone()
                if existing is None:
                    raise KeyError(mod_uid)
                old_domain = str(existing["game_domain"])
                old_source = ModSourceType(existing["source"])
                old_provider_id = existing["provider_mod_id"]
                provider_changed = (
                    old_domain != reference.game_domain
                    or old_source != reference.source
                    or (old_provider_id or "").casefold() != reference.provider_mod_id.casefold()
                )
                conn.execute(
                    """
                    UPDATE mod_identities SET game_domain = ?, source = ?, provider_mod_id = ?
                    WHERE mod_uid = ?
                    """,
                    (reference.game_domain, reference.source, reference.provider_mod_id, mod_uid),
                )
                if provider_changed:
                    conn.execute(
                        "DELETE FROM mod_reference_bindings "
                        "WHERE game_domain = ? AND mod_uid = ? "
                        "AND reference_key LIKE '[\"local_archive\",%'",
                        (old_domain, mod_uid),
                    )
                    for table in _PROVIDER_CACHE_TABLES:
                        conn.execute(
                            f"DELETE FROM {table} WHERE game_id = ? AND mod_uid = ?",
                            (old_domain, mod_uid),
                        )
                    if (
                        old_source == ModSourceType.OFFSITE
                        and reference.source != ModSourceType.OFFSITE
                    ):
                        archive_rows = conn.execute(
                            "SELECT file_id, md5_hash FROM downloaded_archives "
                            "WHERE game_id = ? AND mod_uid = ?",
                            (reference.game_domain, mod_uid),
                        ).fetchall()
                        for archive_row in archive_rows:
                            fid = str(archive_row["file_id"] or "")
                            md5 = str(archive_row["md5_hash"] or "")
                            is_local_md5 = bool(
                                fid
                                and not fid.startswith("local:")
                                and (
                                    (md5 and fid.lower() == md5.lower())
                                    or (
                                        len(fid) == 32
                                        and all(c in "0123456789abcdef" for c in fid.lower())
                                    )
                                )
                            )
                            if is_local_md5:
                                retired_id = f"local:{fid}"
                                collision = conn.execute(
                                    "SELECT 1 FROM downloaded_archives "
                                    "WHERE game_id = ? AND mod_uid = ? AND file_id = ?",
                                    (reference.game_domain, mod_uid, retired_id),
                                ).fetchone()
                                if collision is None:
                                    conn.execute(
                                        "UPDATE downloaded_archives SET file_id = ? "
                                        "WHERE game_id = ? AND mod_uid = ? AND file_id = ?",
                                        (retired_id, reference.game_domain, mod_uid, fid),
                                    )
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
        if provider_changed:
            from dunamodmanager.core.db.repositories.requirements import RequirementsRepository

            RequirementsRepository.invalidate_cache(self.conn_mgr, old_domain, mod_uid)
        return identity

    def get_or_create_offsite_reference(self, game_domain: str, reference_key: str) -> ModIdentity:
        """Reuse an offsite prerequisite identity by its stable external reference.

        The reference identifies a URL or an owner-scoped label, not a mod ID.
        Allocate the binding and identity together, serializing competing refreshes.
        Only offsite identities are reused; stale bindings to linked provider
        mods are never returned or overwritten.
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
                "WHERE r.game_domain = ? AND r.reference_key = ? AND i.source = 'offsite'",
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
                "INSERT OR REPLACE INTO mod_reference_bindings "
                "(game_domain, reference_key, mod_uid) VALUES (?, ?, ?)",
                (game_domain, reference_key, identity.mod_uid),
            )
        return identity
