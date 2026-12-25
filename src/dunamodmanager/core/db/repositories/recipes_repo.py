from __future__ import annotations

import logging
import re
import sqlite3
import time
from collections.abc import Sequence
from typing import TYPE_CHECKING

from dunamodmanager.core.models.recipe import StagingRecipe

if TYPE_CHECKING:
    from dunamodmanager.core.db.connection import ConnectionManager

logger = logging.getLogger(__name__)


class StagingRecipeRepository:
    """
    Handles CRUD operations and fallback resolution for mod staging customization recipes.
    Implements Option B profile isolation: queries profile-specific recipes first,
    falling back to global recipes (profile_id="") if no override exists.
    """

    def __init__(self, connection_mgr: ConnectionManager) -> None:
        self.connection_mgr = connection_mgr

    def get_recipe(
        self, game_id: str, mod_uid: str, profile_id: str = "", variant_key: str = ""
    ) -> StagingRecipe | None:
        """Fetch exact staging recipe record matching (game_id, mod_uid, profile_id)."""
        mod_uid_str = str(mod_uid)
        query = """
            SELECT *
            FROM mod_staging_recipes
            WHERE game_id = ? AND mod_uid = ? AND profile_id = ? AND variant_key = ?
        """
        with self.connection_mgr.get_connection() as conn:
            cursor = conn.execute(query, (game_id, mod_uid_str, profile_id, variant_key))
            row = cursor.fetchone()
            if not row:
                return None
            return self._row_to_recipe(row)

    def resolve_active_recipe(
        self,
        game_id: str,
        mod_uid: str,
        profile_id: str = "",
        title: str = "",
        file_name: str = "",
    ) -> StagingRecipe | None:
        """Resolve profile/global recipes for an exact parent UUID and variant context.

        Scope precedence:
        1. If profile_id is specified:
           a. Exact variant candidates in profile scope.
           b. Compatible lineage fallback in profile scope (provider lineage or stem match).
        2. Fallback to global scope (profile_id=""):
           a. Exact variant candidates in global scope.
           b. Compatible lineage fallback in global scope.
        Incompatible recipes in profile scope are rejected, falling back to global scope.
        """
        return self.resolve_from_candidates(
            self.get_all_recipes_for_mod(game_id, str(mod_uid)),
            profile_id=profile_id,
            title=title,
            file_name=file_name,
        )

    def resolve_from_candidates(
        self,
        recipes: Sequence[StagingRecipe],
        *,
        profile_id: str = "",
        title: str = "",
        file_name: str = "",
    ) -> StagingRecipe | None:
        """Resolve a preloaded mod's recipes with the same scope and lineage rules."""
        if not recipes:
            return None
        recipes = sorted(recipes, key=lambda recipe: recipe.updated_at, reverse=True)
        game_id = recipes[0].game_id
        mod_uid_str = recipes[0].mod_uid
        by_scope = {(recipe.profile_id, recipe.variant_key): recipe for recipe in recipes}
        candidates = []
        if title and file_name:
            candidates.append(StagingRecipe.make_variant_key(title, file_name))
        if file_name:
            candidates.append(StagingRecipe.make_variant_key(file_name=file_name))
        if title:
            candidates.append(StagingRecipe.make_variant_key(title=title))
        candidates.append("")

        exact_file_keys = (
            {
                StagingRecipe.make_variant_key(title, file_name),
                StagingRecipe.make_variant_key(file_name=file_name),
            }
            if file_name
            else set()
        )

        # 1. Profile Scope: Prioritize compatible profile overrides
        if profile_id:
            # 1a. Exact candidate variant keys in profile_id
            for variant_key in candidates:
                rec = by_scope.get((profile_id, variant_key))
                if rec is not None:
                    exact_file = variant_key in exact_file_keys
                    if exact_file or self._is_recipe_compatible_with_file(
                        rec, file_name, game_id, mod_uid_str
                    ):
                        return rec

            # 1b. Compatible lineage fallback in profile_id (across version updates)
            if file_name:
                target_stem = self._clean_archive_stem(file_name)
                for rec in recipes:
                    if rec.profile_id == profile_id and rec.source_archive_name:
                        # Check explicit update lineage first
                        if self._has_explicit_update_lineage(
                            game_id, mod_uid_str, rec.source_archive_name, file_name
                        ):
                            return rec
                        # Check clean archive stem (isolating numeric variants)
                        if (
                            target_stem
                            and self._clean_archive_stem(rec.source_archive_name) == target_stem
                        ):
                            return rec

        # 2. Global Scope Fallback (profile_id="")
        # 2a. Exact candidate variant keys in global scope
        for variant_key in candidates:
            rec = by_scope.get(("", variant_key))
            if rec is not None:
                exact_file = variant_key in exact_file_keys
                if exact_file or self._is_recipe_compatible_with_file(
                    rec, file_name, game_id, mod_uid_str
                ):
                    return rec

        # 2b. Compatible lineage fallback in global scope
        if file_name:
            target_stem = self._clean_archive_stem(file_name)
            for rec in recipes:
                if not rec.profile_id and rec.source_archive_name:
                    if self._has_explicit_update_lineage(
                        game_id, mod_uid_str, rec.source_archive_name, file_name
                    ):
                        return rec
                    if (
                        target_stem
                        and self._clean_archive_stem(rec.source_archive_name) == target_stem
                    ):
                        return rec

        return None

    def _has_explicit_update_lineage(
        self, game_id: str, mod_uid: str, old_file_name: str, new_file_name: str
    ) -> bool:
        """
        Check if old_file_name and new_file_name are connected in explicit provider
        update lineage recorded in mod_file_updates (by file_id via downloaded_archives
        as well as by recorded filenames).
        """
        if not old_file_name or not new_file_name or old_file_name == new_file_name:
            return False
        try:
            with self.connection_mgr.get_connection() as conn:
                rows = conn.execute(
                    "SELECT old_file_id, new_file_id, old_file_name, new_file_name "
                    "FROM mod_file_updates WHERE game_id = ? AND mod_uid = ?",
                    (game_id, str(mod_uid)),
                ).fetchall()
                if not rows:
                    return False

                archive_rows = conn.execute(
                    "SELECT file_name, file_id FROM downloaded_archives "
                    "WHERE game_id = ? AND mod_uid = ? AND file_name IN (?, ?)",
                    (game_id, str(mod_uid), old_file_name, new_file_name),
                ).fetchall()

                id_adj: dict[str, set[str]] = {}
                name_adj: dict[str, set[str]] = {}
                for row in rows:
                    oid = str(row["old_file_id"] or "")
                    nid = str(row["new_file_id"] or "")
                    if oid and nid:
                        id_adj.setdefault(oid, set()).add(nid)
                        id_adj.setdefault(nid, set()).add(oid)
                    oname = row["old_file_name"]
                    nname = row["new_file_name"]
                    if oname and nname:
                        name_adj.setdefault(oname, set()).add(nname)
                        name_adj.setdefault(nname, set()).add(oname)

                old_ids = {
                    str(r["file_id"])
                    for r in archive_rows
                    if r["file_name"] == old_file_name and r["file_id"]
                }
                new_ids = {
                    str(r["file_id"])
                    for r in archive_rows
                    if r["file_name"] == new_file_name and r["file_id"]
                }
                if old_ids and new_ids:
                    visited_ids = set(old_ids)
                    queue_ids = list(old_ids)
                    while queue_ids:
                        curr_id = queue_ids.pop(0)
                        if curr_id in new_ids:
                            return True
                        for neighbor_id in id_adj.get(curr_id, set()):
                            if neighbor_id not in visited_ids:
                                visited_ids.add(neighbor_id)
                                queue_ids.append(neighbor_id)

                if old_file_name in name_adj and new_file_name in name_adj:
                    visited = {old_file_name}
                    queue = [old_file_name]
                    while queue:
                        curr = queue.pop(0)
                        if curr == new_file_name:
                            return True
                        for neighbor in name_adj.get(curr, set()):
                            if neighbor not in visited:
                                visited.add(neighbor)
                                queue.append(neighbor)
        except Exception:
            logger.debug(
                "Failed checking update lineage for %s: %s -> %s",
                mod_uid,
                old_file_name,
                new_file_name,
                exc_info=True,
            )
        return False

    @staticmethod
    def _clean_archive_stem(filename: str) -> str:
        """
        Normalize archive filename to a comparable base stem.
        Strips extensions (.zip, .7z, .rar, .tar, .gz), version patterns (-1-0-0, _v1.2, etc.),
        and non-alphanumeric characters.
        Isolates numeric filename variants (e.g. body_1.zip vs body_2.zip) by only stripping
        version strings that have an explicit version prefix (v/ver/version) or multi-segment
        numeric version structures (e.g. 1.0, 1.2.3, 1-0-0).
        """
        if not filename:
            return ""
        stem = re.sub(
            r"\.(zip|7z|rar|tar\.gz|tar\.xz|tar\.bz2|tar)$",
            "",
            filename,
            flags=re.IGNORECASE,
        )
        stem = re.sub(
            r"[-_](?:(?:v|ver|version)\.?\d+(?:[-._]\d+)*[a-z]?|\d+[-._]\d+(?:[-._]\d+)*[a-z]?)$",
            "",
            stem,
            flags=re.IGNORECASE,
        )
        return re.sub(r"[^a-z0-9]", "", stem.lower())

    def _is_recipe_compatible_with_file(
        self,
        recipe: StagingRecipe,
        file_name: str,
        game_id: str = "",
        mod_uid: str = "",
    ) -> bool:
        """
        Check if a recipe is safe to apply to a specific file.
        If file_name is not provided or recipe has no source_archive_name recorded,
        allow application.
        If both are present:
        1. Exact match.
        2. Explicit provider update lineage.
        3. Comparable clean archive stem (isolated from numeric variants).
        """
        if not file_name or not recipe.source_archive_name:
            return True
        if recipe.source_archive_name == file_name:
            return True
        if (
            game_id
            and mod_uid
            and self._has_explicit_update_lineage(
                game_id, mod_uid, recipe.source_archive_name, file_name
            )
        ):
            return True
        stem_a = self._clean_archive_stem(recipe.source_archive_name)
        stem_b = self._clean_archive_stem(file_name)
        if not stem_a or not stem_b:
            return True
        return stem_a == stem_b

    def save_recipe(self, recipe: StagingRecipe) -> None:
        """
        Persist or update a staging recipe idempotently using UPSERT.
        Automatically stamps updated_at timestamp.
        """
        now = int(time.time())
        recipe.mod_uid = str(recipe.mod_uid)
        recipe.updated_at = now
        if not recipe.created_at:
            recipe.created_at = now

        query = """
            INSERT INTO mod_staging_recipes (
                game_id, mod_uid, profile_id, variant_key, recipe_type, recipe_data,
                archive_hash, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(game_id, mod_uid, profile_id, variant_key) DO UPDATE SET
                recipe_type = excluded.recipe_type,
                recipe_data = excluded.recipe_data,
                archive_hash = excluded.archive_hash,
                updated_at = excluded.updated_at
        """
        with self.connection_mgr.get_connection() as conn:
            conn.execute(
                query,
                (
                    recipe.game_id,
                    recipe.mod_uid,
                    recipe.profile_id,
                    recipe.variant_key,
                    recipe.recipe_type.value,
                    recipe.to_json(),
                    recipe.archive_hash,
                    recipe.created_at,
                    recipe.updated_at,
                ),
            )
        logger.debug(
            "Saved staging recipe for game=%s, mod=%s, profile=%s (type=%s)",
            recipe.game_id,
            recipe.mod_uid,
            recipe.profile_id or "<global>",
            recipe.recipe_type.value,
        )

    def delete_recipe(
        self, game_id: str, mod_uid: str, profile_id: str = "", variant_key: str = ""
    ) -> bool:
        """Delete an exact recipe record. Returns True if a record was removed."""
        mod_uid_str = str(mod_uid)
        query = """
            DELETE FROM mod_staging_recipes
            WHERE game_id = ? AND mod_uid = ? AND profile_id = ? AND variant_key = ?
        """
        with self.connection_mgr.get_connection() as conn:
            cursor = conn.execute(query, (game_id, mod_uid_str, profile_id, variant_key))
            deleted = cursor.rowcount > 0

        if deleted:
            logger.debug(
                "Deleted staging recipe for game=%s, mod=%s, profile=%s",
                game_id,
                mod_uid_str,
                profile_id or "<global>",
            )
        return deleted

    def promote_recipe_to_global(
        self,
        recipe: StagingRecipe,
        *,
        delete_profile_id: str,
        delete_variant_key: str,
    ) -> None:
        """Atomically replace a profile override with a global recipe in one transaction."""
        with self.connection_mgr.get_connection():
            if delete_profile_id:
                self.delete_recipe(
                    recipe.game_id,
                    recipe.mod_uid,
                    profile_id=delete_profile_id,
                    variant_key=delete_variant_key,
                )
            self.save_recipe(recipe)

    def delete_all_mod_recipes(self, game_id: str, mod_uid: str) -> int:
        """Delete all staging recipes (global and profile overrides) for a mod and its variants."""
        mod_uid_str = str(mod_uid)
        query = """
            DELETE FROM mod_staging_recipes
            WHERE game_id = ? AND mod_uid = ?
        """
        with self.connection_mgr.get_connection() as conn:
            cursor = conn.execute(query, (game_id, mod_uid_str))
            return cursor.rowcount

    def get_all_recipes_for_mod(self, game_id: str, mod_uid: str) -> list[StagingRecipe]:
        """Fetch all staging recipe records for a mod and its variants."""
        mod_uid_str = str(mod_uid)
        query = """
            SELECT *
            FROM mod_staging_recipes
            WHERE game_id = ? AND mod_uid = ?
            ORDER BY updated_at DESC
        """
        recipes: list[StagingRecipe] = []
        with self.connection_mgr.get_connection() as conn:
            cursor = conn.execute(query, (game_id, mod_uid_str))
            for row in cursor.fetchall():
                recipe = self._row_to_recipe(row)
                if recipe:
                    recipes.append(recipe)
        return recipes

    def list_recipes_for_game(self, game_id: str) -> list[StagingRecipe]:
        """Fetch all staging recipes for a game."""
        query = """
            SELECT *
            FROM mod_staging_recipes
            WHERE game_id = ?
            ORDER BY mod_uid ASC, profile_id ASC
        """
        recipes: list[StagingRecipe] = []
        with self.connection_mgr.get_connection() as conn:
            cursor = conn.execute(query, (game_id,))
            for row in cursor.fetchall():
                recipe = self._row_to_recipe(row)
                if recipe:
                    recipes.append(recipe)
        return recipes

    def _row_to_recipe(self, row: sqlite3.Row) -> StagingRecipe | None:
        """Construct StagingRecipe domain object from a database row."""
        try:
            recipe_data_raw = row["recipe_data"]
            recipe = StagingRecipe.from_json(recipe_data_raw)
            # Ensure DB primary key fields match row values
            recipe.game_id = row["game_id"]
            recipe.mod_uid = row["mod_uid"]
            recipe.profile_id = row["profile_id"]
            recipe.variant_key = row["variant_key"]
            recipe.archive_hash = row["archive_hash"]
            recipe.created_at = row["created_at"]
            recipe.updated_at = row["updated_at"]
            return recipe
        except Exception as e:
            logger.error("Failed to parse staging recipe row: %s", e, exc_info=True)
            return None
