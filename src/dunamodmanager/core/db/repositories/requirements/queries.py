"""Service for complex dependency graph joins, dependents resolution, and zombie record cleanup."""

import logging
import threading
from functools import partial
from typing import Any
from weakref import WeakSet

from dunamodmanager.core.cache.memory_cache import MemoryCache
from dunamodmanager.core.db.connection import (
    ConnectionSource,
    after_commit,
    connection_cache_scope,
)
from dunamodmanager.core.events import DependenciesUpdated, event_bus
from dunamodmanager.core.models.mod_identity import normalize_game_domain

logger = logging.getLogger(__name__)


def invalidate_requirements_cache(
    connection_mgr: ConnectionSource,
    game_id: str | None = None,
    mod_uid: str | None = None,
    *,
    publish_event: bool = True,
) -> None:
    """Invalidate scoped requirements caches and publish dependency updates after commit."""
    RequirementsQueryService.invalidate_for_connection(
        connection_mgr, game_id, mod_uid, publish_event=publish_event
    )


class RequirementsQueryService:
    """Handles dependency graph joins, reverse dependent queries, and cleanup routines."""

    _instances: WeakSet["RequirementsQueryService"] = WeakSet()
    _instances_lock = threading.Lock()

    def __init__(
        self,
        connection_mgr: ConnectionSource,
        memory_cache: MemoryCache | None = None,
    ) -> None:
        self.conn_mgr = connection_mgr
        self._cache = (
            memory_cache
            if memory_cache is not None
            else MemoryCache(max_items=500, default_ttl_sec=60.0)
        )
        with self._instances_lock:
            self._instances.add(self)

    def clear_cache(self) -> None:
        """Clear this query service's scoped requirements cache."""
        self._cache.clear()

    @classmethod
    def _clear_scope_cache(
        cls, connection_mgr: ConnectionSource, game_id: str | None = None
    ) -> None:
        scope = connection_cache_scope(connection_mgr)
        with cls._instances_lock:
            caches = [
                service._cache
                for service in cls._instances
                if connection_cache_scope(service.conn_mgr) == scope
            ]
        if game_id is None:
            for cache in caches:
                cache.clear()
            return
        keys = {k for k in (game_id, normalize_game_domain(game_id)) if k}
        for cache in caches:
            for key in keys:
                cache.invalidate_prefix(f"reqs:{key}:")

    @classmethod
    def invalidate_for_connection(
        cls,
        connection_mgr: ConnectionSource,
        game_id: str | None = None,
        mod_uid: str | None = None,
        *,
        publish_event: bool = True,
    ) -> None:
        """Invalidate scoped requirements caches and publish dependency updates after commit."""
        after_commit(connection_mgr, partial(cls._clear_scope_cache, connection_mgr, game_id))
        if publish_event and game_id is not None:
            after_commit(
                connection_mgr,
                partial(event_bus.publish, DependenciesUpdated(game_id=game_id, mod_uid=mod_uid)),
            )

    def get_dependents_for_mod(self, game_id: str, req_mod_uid: str) -> list[dict[str, Any]]:
        """Get all mods in a game that declare a dependency on req_mod_uid (Nexus + Custom)."""
        target_req_id = str(req_mod_uid)
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                """
                SELECT
                    r.game_id,
                    r.mod_uid,
                    r.req_mod_uid,
                    r.req_mod_name,
                    r.notes,
                    r.url,
                    r.is_external,
                    COALESCE(o.is_ignored, 0) as is_ignored,
                    o.is_optional_override as is_optional_override,
                    o.replacement_mod_uid,
                    o.replacement_mod_name,
                    0 as is_custom,
                    i.provider_mod_id as provider_mod_id,
                    pi.provider_mod_id as parent_provider_mod_id
                FROM mod_requirements r
                LEFT JOIN mod_requirement_overrides o
                    ON r.game_id = o.game_id
                    AND r.mod_uid = o.mod_uid
                    AND r.req_mod_uid = o.req_mod_uid
                LEFT JOIN mod_identities i
                    ON r.game_id = i.game_domain
                    AND r.req_mod_uid = i.mod_uid
                LEFT JOIN mod_identities pi
                    ON r.game_id = pi.game_domain
                    AND r.mod_uid = pi.mod_uid
                WHERE r.game_id = ? AND r.req_mod_uid = ? AND COALESCE(o.is_deleted, 0) = 0
                UNION ALL
                SELECT
                    c.game_id,
                    c.mod_uid,
                    c.req_mod_uid,
                    c.req_mod_name,
                    c.notes,
                    c.url,
                    0 as is_external,
                    COALESCE(o.is_ignored, 0) as is_ignored,
                    COALESCE(o.is_optional_override, c.is_optional) as is_optional_override,
                    o.replacement_mod_uid,
                    o.replacement_mod_name,
                    1 as is_custom,
                    ci.provider_mod_id as provider_mod_id,
                    cpi.provider_mod_id as parent_provider_mod_id
                FROM custom_mod_requirements c
                LEFT JOIN mod_requirement_overrides o
                    ON c.game_id = o.game_id
                    AND c.mod_uid = o.mod_uid
                    AND c.req_mod_uid = o.req_mod_uid
                LEFT JOIN mod_identities ci
                    ON c.game_id = ci.game_domain
                    AND c.req_mod_uid = ci.mod_uid
                LEFT JOIN mod_identities cpi
                    ON c.game_id = cpi.game_domain
                    AND c.mod_uid = cpi.mod_uid
                WHERE c.game_id = ? AND c.req_mod_uid = ? AND COALESCE(o.is_deleted, 0) = 0
                """,
                (game_id, target_req_id, game_id, target_req_id),
            )
            return [
                {
                    "game_id": row["game_id"],
                    "mod_uid": row["mod_uid"],
                    "parent_provider_mod_id": row["parent_provider_mod_id"],
                    "req_mod_uid": row["req_mod_uid"],
                    "provider_mod_id": row["provider_mod_id"],
                    "req_mod_name": row["req_mod_name"] or "",
                    "notes": row["notes"] or "",
                    "url": row["url"] or "",
                    "is_external": bool(row["is_external"]),
                    "is_ignored": bool(row["is_ignored"]),
                    "is_optional": (
                        bool(row["is_optional_override"])
                        if row["is_optional_override"] is not None
                        else False
                    ),
                    "is_optional_override": (
                        bool(row["is_optional_override"])
                        if row["is_optional_override"] is not None
                        else None
                    ),
                    "replacement_mod_uid": row["replacement_mod_uid"],
                    "replacement_mod_name": row["replacement_mod_name"] or "",
                    "is_custom": bool(row["is_custom"]),
                }
                for row in cur.fetchall()
            ]

    def get_dependents_for_mods_batch(
        self, game_id: str, req_mod_uids: list[str]
    ) -> dict[str, list[dict[str, Any]]]:
        """Get mapping of req_mod_uid -> list of dependent mod dicts in a single query."""
        target_ids = {str(mid) for mid in req_mod_uids if mid}
        if not target_ids:
            return {}

        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                """
                SELECT
                    r.game_id,
                    r.mod_uid,
                    r.req_mod_uid,
                    r.req_mod_name,
                    r.notes,
                    r.url,
                    r.is_external,
                    COALESCE(o.is_ignored, 0) as is_ignored,
                    o.is_optional_override as is_optional_override,
                    o.replacement_mod_uid,
                    o.replacement_mod_name,
                    0 as is_custom,
                    i.provider_mod_id as provider_mod_id,
                    pi.provider_mod_id as parent_provider_mod_id
                FROM mod_requirements r
                LEFT JOIN mod_requirement_overrides o
                    ON r.game_id = o.game_id
                    AND r.mod_uid = o.mod_uid
                    AND r.req_mod_uid = o.req_mod_uid
                LEFT JOIN mod_identities i
                    ON r.game_id = i.game_domain
                    AND r.req_mod_uid = i.mod_uid
                LEFT JOIN mod_identities pi
                    ON r.game_id = pi.game_domain
                    AND r.mod_uid = pi.mod_uid
                WHERE r.game_id = ? AND COALESCE(o.is_deleted, 0) = 0
                UNION ALL
                SELECT
                    c.game_id,
                    c.mod_uid,
                    c.req_mod_uid,
                    c.req_mod_name,
                    c.notes,
                    c.url,
                    0 as is_external,
                    COALESCE(o.is_ignored, 0) as is_ignored,
                    COALESCE(o.is_optional_override, c.is_optional) as is_optional_override,
                    o.replacement_mod_uid,
                    o.replacement_mod_name,
                    1 as is_custom,
                    ci.provider_mod_id as provider_mod_id,
                    cpi.provider_mod_id as parent_provider_mod_id
                FROM custom_mod_requirements c
                LEFT JOIN mod_requirement_overrides o
                    ON c.game_id = o.game_id
                    AND c.mod_uid = o.mod_uid
                    AND c.req_mod_uid = o.req_mod_uid
                LEFT JOIN mod_identities ci
                    ON c.game_id = ci.game_domain
                    AND c.req_mod_uid = ci.mod_uid
                LEFT JOIN mod_identities cpi
                    ON c.game_id = cpi.game_domain
                    AND c.mod_uid = cpi.mod_uid
                WHERE c.game_id = ? AND COALESCE(o.is_deleted, 0) = 0
                """,
                (game_id, game_id),
            )
            result: dict[str, list[dict[str, Any]]] = {mid: [] for mid in target_ids}
            for row in cur.fetchall():
                r_id = str(row["req_mod_uid"])
                if r_id in target_ids:
                    result[r_id].append(
                        {
                            "game_id": row["game_id"],
                            "mod_uid": row["mod_uid"],
                            "parent_provider_mod_id": row["parent_provider_mod_id"],
                            "req_mod_uid": row["req_mod_uid"],
                            "provider_mod_id": row["provider_mod_id"],
                            "req_mod_name": row["req_mod_name"] or "",
                            "notes": row["notes"] or "",
                            "url": row["url"] or "",
                            "is_external": bool(row["is_external"]),
                            "is_ignored": bool(row["is_ignored"]),
                            "is_optional": (
                                bool(row["is_optional_override"])
                                if row["is_optional_override"] is not None
                                else False
                            ),
                            "is_optional_override": (
                                bool(row["is_optional_override"])
                                if row["is_optional_override"] is not None
                                else None
                            ),
                            "replacement_mod_uid": row["replacement_mod_uid"],
                            "replacement_mod_name": row["replacement_mod_name"] or "",
                            "is_custom": bool(row["is_custom"]),
                        }
                    )
            return result

    def get_all_requirements_for_game(self, game_id: str) -> list[dict[str, Any]]:
        """Get all requirements (Nexus + Custom) stored for a game."""
        cache_key = f"reqs:{game_id}:all"
        with self.conn_mgr.get_connection() as conn:
            if not conn.in_transaction:
                cached = self._cache.get(cache_key)
                if cached is not None:
                    return cached

            cur = conn.execute(
                """
                SELECT
                    r.game_id,
                    r.mod_uid,
                    r.req_mod_uid,
                    r.req_mod_name,
                    r.notes,
                    r.url,
                    r.is_external,
                    COALESCE(o.is_ignored, 0) as is_ignored,
                    o.is_optional_override as is_optional_override,
                    o.replacement_mod_uid,
                    o.replacement_mod_name,
                    0 as is_custom,
                    i.provider_mod_id as provider_mod_id,
                    pi.provider_mod_id as parent_provider_mod_id
                FROM mod_requirements r
                LEFT JOIN mod_requirement_overrides o
                    ON r.game_id = o.game_id
                    AND r.mod_uid = o.mod_uid
                    AND r.req_mod_uid = o.req_mod_uid
                LEFT JOIN mod_identities i
                    ON r.game_id = i.game_domain
                    AND r.req_mod_uid = i.mod_uid
                LEFT JOIN mod_identities pi
                    ON r.game_id = pi.game_domain
                    AND r.mod_uid = pi.mod_uid
                WHERE r.game_id = ? AND COALESCE(o.is_deleted, 0) = 0
                UNION ALL
                SELECT
                    c.game_id,
                    c.mod_uid,
                    c.req_mod_uid,
                    c.req_mod_name,
                    c.notes,
                    c.url,
                    0 as is_external,
                    COALESCE(o.is_ignored, 0) as is_ignored,
                    COALESCE(o.is_optional_override, c.is_optional)
                        as is_optional_override,
                    o.replacement_mod_uid,
                    o.replacement_mod_name,
                    1 as is_custom,
                    ci.provider_mod_id as provider_mod_id,
                    cpi.provider_mod_id as parent_provider_mod_id
                FROM custom_mod_requirements c
                LEFT JOIN mod_requirement_overrides o
                    ON c.game_id = o.game_id
                    AND c.mod_uid = o.mod_uid
                    AND c.req_mod_uid = o.req_mod_uid
                LEFT JOIN mod_identities ci
                    ON c.game_id = ci.game_domain
                    AND c.req_mod_uid = ci.mod_uid
                LEFT JOIN mod_identities cpi
                    ON c.game_id = cpi.game_domain
                    AND c.mod_uid = cpi.mod_uid
                WHERE c.game_id = ? AND COALESCE(o.is_deleted, 0) = 0
                """,
                (game_id, game_id),
            )
            result = []
            for row in cur.fetchall():
                url = row["url"] or ""
                req_mod_uid = row["req_mod_uid"]
                is_external = bool(row["is_external"])
                result.append(
                    {
                        "game_id": row["game_id"],
                        "mod_uid": row["mod_uid"],
                        "parent_provider_mod_id": row["parent_provider_mod_id"],
                        "req_mod_uid": req_mod_uid,
                        "provider_mod_id": row["provider_mod_id"],
                        "req_mod_name": row["req_mod_name"] or "",
                        "notes": row["notes"] or "",
                        "url": url,
                        "is_external": is_external,
                        "is_ignored": bool(row["is_ignored"]),
                        "is_optional": (
                            bool(row["is_optional_override"])
                            if row["is_optional_override"] is not None
                            else False
                        ),
                        "is_optional_override": (
                            bool(row["is_optional_override"])
                            if row["is_optional_override"] is not None
                            else None
                        ),
                        "replacement_mod_uid": row["replacement_mod_uid"],
                        "replacement_mod_name": row["replacement_mod_name"] or "",
                        "is_custom": bool(row["is_custom"]),
                    }
                )
            if not conn.in_transaction:
                self._cache.set(cache_key, result, ttl_sec=60.0)
            return result

    def cleanup_zombie_records(self, game_id: str) -> dict[str, int]:
        """Clean up orphaned / zombie dependency, alias, and override records for a game."""
        deleted_counts: dict[str, int] = {}
        with self.conn_mgr.get_connection() as conn:
            # 1. Clean overrides where the requirement link was deleted from both Nexus and Custom
            cur = conn.execute(
                """
                DELETE FROM mod_requirement_overrides
                WHERE game_id = ?
                  AND (game_id, mod_uid, req_mod_uid) NOT IN (
                      SELECT game_id, mod_uid, req_mod_uid
                      FROM mod_requirements WHERE game_id = ?
                      UNION
                      SELECT game_id, mod_uid, req_mod_uid
                      FROM custom_mod_requirements WHERE game_id = ?
                  )
                  AND replacement_mod_uid IS NULL
                """,
                (game_id, game_id, game_id),
            )
            deleted_counts["orphaned_overrides"] = cur.rowcount

            # 2. Clean custom requirements referencing non-existent parent mods
            cur = conn.execute(
                """
                DELETE FROM custom_mod_requirements
                WHERE game_id = ?
                  AND mod_uid NOT IN (
                      SELECT mod_uid FROM mod_identities WHERE game_domain = ?
                      UNION
                      SELECT mod_uid FROM downloaded_archives WHERE game_id = ?
                  )
                """,
                (game_id, game_id, game_id),
            )
            deleted_counts["orphaned_custom_reqs"] = cur.rowcount

            # 3. Clean invalid aliases and aliases with missing identity references.
            cur = conn.execute(
                """
                DELETE FROM mod_dependency_aliases AS alias
                WHERE alias.game_id = ?
                  AND (
                      alias.source_mod_uid = '' OR alias.target_mod_uid = ''
                      OR alias.source_mod_uid = alias.target_mod_uid
                      OR NOT EXISTS (
                          SELECT 1 FROM mod_identities AS source
                          WHERE source.game_domain = alias.game_id
                            AND source.mod_uid = alias.source_mod_uid
                      )
                      OR NOT EXISTS (
                          SELECT 1 FROM mod_identities AS target
                          WHERE target.game_domain = alias.game_id
                            AND target.mod_uid = alias.target_mod_uid
                      )
                      OR (
                          alias.scoped_mod_uid IS NOT NULL
                          AND NOT EXISTS (
                              SELECT 1 FROM mod_identities AS scope
                              WHERE scope.game_domain = alias.game_id
                                AND scope.mod_uid = alias.scoped_mod_uid
                          )
                      )
                  )
                """,
                (game_id,),
            )
            deleted_counts["invalid_aliases"] = cur.rowcount

        total = sum(deleted_counts.values())
        if total > 0:
            logger.info(
                f"Cleaned up {total} zombie requirement records for '{game_id}': {deleted_counts}"
            )
            invalidate_requirements_cache(self.conn_mgr, game_id)
        return deleted_counts
