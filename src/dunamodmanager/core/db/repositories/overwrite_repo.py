"""Profile overwrite rules with independent parent UUIDs and component selectors."""

from __future__ import annotations

import sqlite3
import time
from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Sequence

from dunamodmanager.core.db.repositories.profiles_repo import ensure_order_profile
from dunamodmanager.core.models.mod_component import ModComponent

if TYPE_CHECKING:
    from dunamodmanager.core.db.connection import ConnectionSource


class OverwriteCycleError(ValueError):
    """Raised when an overwrite rule would introduce a cyclic dependency."""


@dataclass(frozen=True)
class OverwriteAncestry:
    """Immutable ancestry for one component in one profile at a single rule read."""

    game_id: str
    profile_id: str
    component: ModComponent
    dominants: frozenset[str]

    def for_component(
        self, game_id: str, profile_id: str, mod_uid: str, source_folder: str
    ) -> frozenset[str]:
        if (game_id, profile_id, ModComponent(mod_uid, source_folder)) != (
            self.game_id,
            self.profile_id,
            self.component,
        ):
            raise ValueError("Overwrite ancestry belongs to a different component or profile")
        return self.dominants


class OverwriteGraph:
    """An operation-scoped rule snapshot with memoized transitive reachability."""

    def __init__(self, adjacency: dict[str, set[str]]) -> None:
        self._adjacency = adjacency
        self._reachable: dict[str, set[str]] = {}

    def resolve_winner(self, candidates: Sequence[str]) -> str | None:
        candidates = list(dict.fromkeys(candidates))
        winners = []
        for candidate in candidates:
            if candidate not in self._reachable:
                visited: set[str] = set()
                stack = [candidate]
                while stack:
                    node = stack.pop()
                    if node not in visited:
                        visited.add(node)
                        stack.extend(self._adjacency.get(node, ()))
                self._reachable[candidate] = visited
            if all(other in self._reachable[candidate] for other in candidates):
                winners.append(candidate)
        return winners[0] if len(winners) == 1 else None


class OverwriteRepository:
    def __init__(self, connection_mgr: ConnectionSource) -> None:
        self.conn_mgr = connection_mgr

    @staticmethod
    def _has_path(adj: dict[str, set[str]], start: str, target: str) -> bool:
        visited: set[str] = set()
        stack = [start]
        while stack:
            current = stack.pop()
            if current == target:
                return True
            if current not in visited:
                visited.add(current)
                stack.extend(adj.get(current, ()))
        return False

    @staticmethod
    def build_graph(
        rules: Sequence[sqlite3.Row | dict[str, str]], candidates: Sequence[ModComponent] = ()
    ) -> dict[str, set[str]]:
        """Expand parent-wide rules onto the concrete component nodes under consideration."""
        edges = [
            (
                ModComponent(r["dominant_mod_uid"], r["dominant_component"]),
                ModComponent(r["subordinate_mod_uid"], r["subordinate_component"]),
            )
            for r in rules
        ]
        nodes = set(candidates) | {node for edge in edges for node in edge}
        adj: dict[str, set[str]] = defaultdict(set)
        for dominant, subordinate in edges:
            doms = [
                n
                for n in nodes
                if n.mod_uid == dominant.mod_uid
                and (not dominant.source_folder or n.source_folder == dominant.source_folder)
            ]
            subs = [
                n
                for n in nodes
                if n.mod_uid == subordinate.mod_uid
                and (not subordinate.source_folder or n.source_folder == subordinate.source_folder)
            ]
            for dom in doms:
                adj[dom.key].update(sub.key for sub in subs)
        return adj

    def set_mod_overwrite(
        self,
        game_id: str,
        profile_id: str,
        dominant_mod_uid: str,
        subordinate_mod_uid: str,
        *,
        dominant_component: str = "",
        subordinate_component: str = "",
    ) -> None:
        dominant = ModComponent(dominant_mod_uid, dominant_component)
        subordinate = ModComponent(subordinate_mod_uid, subordinate_component)
        if dominant == subordinate:
            raise OverwriteCycleError("A selector cannot overwrite itself")
        now = int(time.time())
        with self.conn_mgr.get_connection() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            rules = conn.execute(
                "SELECT * FROM mod_overwrites WHERE game_id = ? AND profile_id = ?",
                (game_id, profile_id),
            ).fetchall()
            # Include the proposed edge when expanding wildcards to detect mixed-scope cycles.
            proposed = {
                "dominant_mod_uid": dominant.mod_uid,
                "subordinate_mod_uid": subordinate.mod_uid,
                "dominant_component": dominant.source_folder,
                "subordinate_component": subordinate.source_folder,
            }
            adj = self.build_graph([*rules, proposed])
            if any(
                self._has_path(adj, child, node)
                for node, children in adj.items()
                for child in children
            ):
                raise OverwriteCycleError("Rule introduces a cyclic overwrite dependency")
            ensure_order_profile(conn, game_id, profile_id, now)
            conn.execute(
                """INSERT INTO mod_overwrites
                (game_id, profile_id, dominant_mod_uid, subordinate_mod_uid,
                 dominant_component, subordinate_component, created_timestamp)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(game_id, profile_id, dominant_mod_uid, subordinate_mod_uid,
                            dominant_component, subordinate_component)
                DO UPDATE SET created_timestamp = excluded.created_timestamp""",
                (
                    game_id,
                    profile_id,
                    dominant.mod_uid,
                    subordinate.mod_uid,
                    dominant.source_folder,
                    subordinate.source_folder,
                    now,
                ),
            )

    def would_create_cycle(
        self,
        game_id: str,
        profile_id: str,
        dominant_mod_uid: str,
        subordinate_mod_uid: str,
        *,
        dominant_component: str = "",
        subordinate_component: str = "",
    ) -> bool:
        dominant = ModComponent(dominant_mod_uid, dominant_component)
        subordinate = ModComponent(subordinate_mod_uid, subordinate_component)
        rules = self.get_mod_overwrites(game_id, profile_id)
        proposed = {
            "dominant_mod_uid": dominant.mod_uid,
            "subordinate_mod_uid": subordinate.mod_uid,
            "dominant_component": dominant.source_folder,
            "subordinate_component": subordinate.source_folder,
        }
        adj = self.build_graph([*rules, proposed])
        return any(
            self._has_path(adj, child, node) for node, children in adj.items() for child in children
        )

    def remove_mod_overwrite(
        self,
        game_id: str,
        profile_id: str,
        dominant_mod_uid: str,
        subordinate_mod_uid: str,
        *,
        dominant_component: str = "",
        subordinate_component: str = "",
    ) -> bool:
        dominant = ModComponent(dominant_mod_uid, dominant_component)
        subordinate = ModComponent(subordinate_mod_uid, subordinate_component)
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                """DELETE FROM mod_overwrites WHERE game_id = ? AND profile_id = ?
                AND dominant_mod_uid = ? AND subordinate_mod_uid = ?
                AND dominant_component = ? AND subordinate_component = ?""",
                (
                    game_id,
                    profile_id,
                    dominant.mod_uid,
                    subordinate.mod_uid,
                    dominant.source_folder,
                    subordinate.source_folder,
                ),
            )
            return cur.rowcount > 0

    def get_mod_overwrites(self, game_id: str, profile_id: str) -> list[sqlite3.Row]:
        with self.conn_mgr.get_connection() as conn:
            return conn.execute(
                "SELECT * FROM mod_overwrites WHERE game_id = ? AND profile_id = ? "
                "ORDER BY created_timestamp",
                (game_id, profile_id),
            ).fetchall()

    def snapshot(
        self, game_id: str, profile_id: str, candidates: Sequence[ModComponent]
    ) -> OverwriteGraph:
        """Compile rules once for every parent/component involved in an operation."""
        return OverwriteGraph(
            self.build_graph(self.get_mod_overwrites(game_id, profile_id), candidates)
        )

    def get_dominant_mod(
        self,
        game_id: str,
        profile_id: str,
        mod_a: str | Sequence[str],
        mod_b: str | None = None,
    ) -> str | None:
        candidates = (
            [mod_a, mod_b]
            if isinstance(mod_a, str) and mod_b is not None
            else ([mod_a] if isinstance(mod_a, str) else list(mod_a))
        )
        candidates = list(dict.fromkeys(candidates))
        nodes = [ModComponent.from_key(key) for key in candidates]
        adj = self.build_graph(self.get_mod_overwrites(game_id, profile_id), nodes)
        winners = [c for c in candidates if all(self._has_path(adj, c, o) for o in candidates)]
        return winners[0] if len(winners) == 1 else None

    @classmethod
    def _find_dominants(
        cls,
        rules: Sequence[sqlite3.Row | dict[str, str]],
        node: ModComponent,
    ) -> set[str]:
        adj = cls.build_graph(rules, [node])
        parents: dict[str, set[str]] = defaultdict(set)
        for dominant, subordinates in adj.items():
            for subordinate in subordinates:
                parents[subordinate].add(dominant)
        found = set(parents.get(node.key, ()))
        stack = list(found)
        while stack:
            for parent in parents.get(stack.pop(), ()):
                if parent not in found:
                    found.add(parent)
                    stack.append(parent)
        return found

    def snapshot_ancestry(
        self, game_id: str, profile_id: str, mod_uid: str, *, source_folder: str = ""
    ) -> OverwriteAncestry:
        """Read rules atomically, expanding the parent and concrete component separately.

        Repository writers need not acquire a deployment lock. One SELECT provides
        a consistent SQLite statement snapshot even if another connection commits
        rules while the caller is staging files. No database transaction is held
        open during deployment, and the next operation reads fresh rules.
        """
        rules = self.get_mod_overwrites(game_id, profile_id)
        component = ModComponent(mod_uid, source_folder)
        dominants = self._find_dominants(rules, ModComponent(mod_uid))
        if component.source_folder:
            dominants |= self._find_dominants(rules, component)
        return OverwriteAncestry(game_id, profile_id, component, frozenset(dominants))

    def get_all_dominants(
        self, game_id: str, profile_id: str, mod_uid: str, *, source_folder: str = ""
    ) -> set[str]:
        return self._find_dominants(
            self.get_mod_overwrites(game_id, profile_id), ModComponent(mod_uid, source_folder)
        )

    def snapshot_profile_overwrites(self, game_id: str, profile_id: str) -> list[list[str]]:
        """Capture exact mod_overwrites rows for a profile for rollback or journal replay."""
        with self.conn_mgr.get_connection() as conn:
            rows = conn.execute(
                """
                SELECT dominant_mod_uid, subordinate_mod_uid,
                       dominant_component, subordinate_component
                FROM mod_overwrites
                WHERE game_id = ? AND profile_id = ?
                ORDER BY dominant_mod_uid ASC, subordinate_mod_uid ASC,
                         dominant_component ASC, subordinate_component ASC
                """,
                (game_id, profile_id),
            ).fetchall()
        return [
            [
                str(r["dominant_mod_uid"]),
                str(r["subordinate_mod_uid"]),
                str(r["dominant_component"] or ""),
                str(r["subordinate_component"] or ""),
            ]
            for r in rows
        ]

    def restore_profile_overwrites(
        self,
        game_id: str,
        profile_id: str,
        rows: list[list[str]] | tuple[tuple[str, ...], ...],
    ) -> None:
        """Atomically replace mod_overwrites rows for a profile from a prior snapshot."""
        now = int(time.time())
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                "DELETE FROM mod_overwrites WHERE game_id = ? AND profile_id = ?",
                (game_id, profile_id),
            )
            if rows:
                ensure_order_profile(conn, game_id, profile_id, now)
                conn.executemany(
                    """
                    INSERT INTO mod_overwrites (
                        game_id, profile_id, dominant_mod_uid, subordinate_mod_uid,
                        dominant_component, subordinate_component, created_timestamp
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            game_id,
                            profile_id,
                            str(entry[0]),
                            str(entry[1]),
                            str(entry[2] or ""),
                            str(entry[3] or ""),
                            now,
                        )
                        for entry in rows
                    ],
                )
