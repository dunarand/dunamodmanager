"""Registered data observations; no cache, reconciliation, or profile creation."""

import sqlite3
from dataclasses import dataclass, field


@dataclass
class ArchiveRecord:
    file_name: str
    file_id: str | None
    status: str | None
    version: str | None = None


@dataclass
class ModRecord:
    mod_uid: str
    source: str
    provider_mod_id: str | None
    name: str | None
    version: str | None
    author: str | None
    archives: list[ArchiveRecord] = field(default_factory=list)
    tools: list[dict[str, object]] = field(default_factory=list)


class InspectionRepository:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def active_profile(self, domain: str) -> str | None:
        rows = self.connection.execute(
            "SELECT profile_id FROM mod_profiles "
            "WHERE game_id=? AND is_active=1 ORDER BY profile_id",
            (domain,),
        ).fetchall()
        if len(rows) > 1:
            from dunamodmanager.core.i18n import translate
            from dunamodmanager.core.observation import ObservationError

            raise ObservationError(
                "ambiguous_profile",
                translate("cli.inspect.ambiguous_profile"),
                {"profiles": [row[0] for row in rows]},
            )
        return str(rows[0][0]) if rows else None

    def registered_mods(self, domain: str) -> list[ModRecord]:
        active_prof = self.active_profile(domain)
        records = self.connection.execute(
            """
            SELECT i.mod_uid, i.source, i.provider_mod_id, m.name, m.version, m.author
            FROM mod_identities i LEFT JOIN mod_metadata m
            ON m.mod_uid=i.mod_uid AND m.game_id=i.game_domain
            WHERE i.game_domain=? ORDER BY i.mod_uid
        """,
            (domain,),
        ).fetchall()
        archives: dict[str, list[ArchiveRecord]] = {}
        for row in self.connection.execute(
            """
            SELECT a.mod_uid AS mod_uid, a.file_name AS file_name, a.file_id AS file_id,
                   COALESCE(ps.status, l.status) AS status, f.version AS version
            FROM downloaded_archives a LEFT JOIN local_files l
            ON l.game_id=a.game_id AND l.mod_uid=a.mod_uid AND l.file_name=a.file_name
            LEFT JOIN mod_profile_states ps
            ON ps.game_id=a.game_id AND ps.mod_uid=a.mod_uid
               AND ps.file_name=a.file_name AND ps.profile_id=?
            LEFT JOIN mod_files f
            ON f.game_id=a.game_id AND f.mod_uid=a.mod_uid AND f.file_id=a.file_id
            WHERE a.game_id=?
            UNION ALL
            SELECT l.mod_uid, l.file_name, NULL,
                   COALESCE(ps2.status, l.status) AS status, NULL FROM local_files l
            LEFT JOIN mod_profile_states ps2
            ON ps2.game_id=l.game_id AND ps2.mod_uid=l.mod_uid
               AND ps2.file_name=l.file_name AND ps2.profile_id=?
            WHERE l.game_id=? AND NOT EXISTS
            (SELECT 1 FROM downloaded_archives a
                 WHERE a.game_id=l.game_id AND a.file_name=l.file_name AND a.mod_uid=l.mod_uid)
            ORDER BY mod_uid, file_name, file_id
        """,
            (active_prof, domain, active_prof, domain),
        ):
            archives.setdefault(row["mod_uid"], []).append(
                ArchiveRecord(row["file_name"], row["file_id"], row["status"], row["version"])
            )
        tools: dict[str, list[dict[str, object]]] = {}
        for row in self.connection.execute(
            "SELECT mod_uid, tool_id, name, deployment_strategy FROM registered_tools "
            "WHERE game_id=? ORDER BY tool_id",
            (domain,),
        ):
            tools.setdefault(row["mod_uid"], []).append(dict(row))
        return [
            ModRecord(
                *tuple(row),
                archives=archives.get(row["mod_uid"], []),
                tools=tools.get(row["mod_uid"], []),
            )
            for row in records
        ]
