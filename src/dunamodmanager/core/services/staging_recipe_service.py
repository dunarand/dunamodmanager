from __future__ import annotations

import fnmatch
import logging
import os
import shutil
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Any
from uuid import UUID

from dunamodmanager.core import archive
from dunamodmanager.core.constants.archive import ARCHIVE_EXTENSIONS
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.deployment_lock import hold_deployment_lock
from dunamodmanager.core.fomod import (
    FOMODConfig,
    FOMODFileInstall,
    apply_fomod_installation,
    copy_staging_metadata,
    find_module_config,
    get_fomod_recipe_installs,
    is_step_visible,
    parse_fomod,
    read_fomod_file_states,
    staging_game_id,
)
from dunamodmanager.core.game_domain import get_game_domain
from dunamodmanager.core.metadata_limits import MetadataLimitError
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.models.recipe import (
    RecipeDriftResult,
    RecipeType,
    StagingRecipe,
)
from dunamodmanager.core.plugins.base import IgnoreStrategy
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.recipe_plan import (
    FolderMappingCollisionError,
    InvalidFolderMappingError,
    RecipeValidationError,
    build_transformation_plan,
    validate_folder_mappings,
)
from dunamodmanager.core.staging import deployment_transaction
from dunamodmanager.core.utils.fs import (
    compute_file_sha256,
    contained_file_cloner,
    is_manager_metadata_path,
    safe_rmtree,
)
from dunamodmanager.core.utils.timing import timed

if TYPE_CHECKING:
    from dunamodmanager.core.services.mod_service import ModService

logger = logging.getLogger(__name__)

# Common game mod payload file extensions across supported games
COMMON_MOD_EXTENSIONS: tuple[str, ...] = (
    ".archive",
    ".pak",
    ".ba2",
    ".bsa",
    ".esp",
    ".esm",
    ".esl",
    ".mod",
    ".pk4",
    ".vpk",
    ".bundle",
    ".reds",
    ".lua",
    ".asi",
    ".dll",
)


@dataclass(frozen=True, slots=True)
class StagedModPreviewCandidate:
    """Metadata for a staged mod selectable in the archive transform dry-run tester."""

    mod_uid: str
    title: str
    file_name: str
    staging_dir: Path
    archive_path: Path | None
    current_auto_transform_id: str | None = None


@dataclass(frozen=True, slots=True)
class ArchiveTransformReevaluationSummary:
    """Observable counts from re-evaluating staged mods against current archive transforms."""

    evaluated: int = 0
    updated: int = 0
    unchanged: int = 0
    skipped_manual: int = 0
    skipped_missing_archive: int = 0
    failed: int = 0


@dataclass(frozen=True, slots=True)
class RecipeChangeResult:
    """Committed staging and deployment state for a recipe change."""

    staged_files: list[Path]
    replaced_files: list[str]
    status: str


class StagingRecipeService:
    """
    Core domain service managing declarative mod staging recipes.
    Handles recipe resolution with Option B profile overrides, safe atomic staging
    customizations (root elevating, loose file exclusions, FOMOD choices),
    and user custom file preservation across re-extractions.
    """

    def __init__(self, db: DatabaseManager, manager: Any | None = None) -> None:
        self.db = db
        self.manager = manager

    # -------------------------------------------------------------------------
    # Recipe Resolution & Persistence (Option B Profile Scoping)
    # -------------------------------------------------------------------------

    def get_recipe(
        self, game_id: str, mod_uid: str, profile_id: str = "", variant_key: str = ""
    ) -> StagingRecipe | None:
        """Fetch exact staging recipe matching (game_id, mod_uid, profile_id)."""
        return self.db.get_staging_recipe(
            game_id, str(mod_uid), profile_id=profile_id, variant_key=variant_key
        )

    def resolve_recipe(
        self,
        game_id: str,
        mod_uid: str,
        profile_id: str = "",
        title: str = "",
        file_name: str = "",
    ) -> StagingRecipe | None:
        """
        Resolve the effective recipe for a mod under a given profile.
        Checks for a profile-specific recipe override first. If absent or empty,
        falls back to the global default recipe (profile_id="").
        """
        return self.db.resolve_staging_recipe(
            game_id, str(mod_uid), profile_id=profile_id, title=title, file_name=file_name
        )

    def save_recipe(self, recipe: StagingRecipe) -> None:
        """Persist or update a staging recipe."""
        self.db.save_staging_recipe(recipe)

    def delete_recipe(
        self, game_id: str, mod_uid: str, profile_id: str = "", variant_key: str = ""
    ) -> bool:
        """Delete an exact recipe record."""
        return self.db.delete_staging_recipe(
            game_id, str(mod_uid), profile_id=profile_id, variant_key=variant_key
        )

    def delete_all_mod_recipes(self, game_id: str, mod_uid: str) -> int:
        """Delete all staging recipes (global + profile overrides) for a mod."""
        return self.db.delete_all_mod_staging_recipes(game_id, str(mod_uid))

    def apply_and_save_recipe(
        self,
        recipe: StagingRecipe,
        staging_dir: Path,
        archive_path: Path | None,
        *,
        title: str,
        file_name: str,
        deploy: bool = False,
        replace_profile_override: bool = False,
    ) -> RecipeChangeResult:
        """Rebuild staging and save a recipe, refreshing any existing deployment.

        Pass no archive to apply an editor recipe directly to an existing staging tree.
        Set deploy to enable a currently disabled mod. Set replace_profile_override
        when moving an active profile's recipe into the global scope.
        """
        game_id = recipe.game_id
        mod_uid = recipe.mod_uid
        mod_service = self._mod_service()
        with (
            hold_deployment_lock(game_id, manager=self.manager, db=self.db),
            mod_service.lifecycle_transaction(game_id, mod_uid),
        ):
            previous = self.resolve_recipe(
                game_id, mod_uid, self._active_profile_id(game_id), title, file_name
            )
            if archive_path is None:
                staged_files = self.apply_recipe_to_staging(staging_dir, recipe)
            else:
                staged_files = self._reextract_and_apply_recipe(
                    staging_dir, archive_path, recipe, previous
                )
            result = self._finish_recipe_deployment(
                mod_service, game_id, mod_uid, title, file_name, staged_files, deploy
            )
            if (
                replace_profile_override
                and not recipe.profile_id
                and previous
                and previous.profile_id
            ):
                self.delete_recipe(game_id, mod_uid, previous.profile_id, previous.variant_key)
            self.save_recipe(recipe)
            return result

    def reset_mod_configuration(
        self,
        game_name: str,
        mod_uid: str,
        staging_dir: Path,
        archive_path: Path,
        *,
        title: str,
        file_name: str,
    ) -> RecipeChangeResult:
        """Reset the active variant and restore or opt out of automatic transforms."""
        from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine

        game_id = get_game_domain(game_name)
        mod_service = self._mod_service()
        with (
            hold_deployment_lock(game_id, manager=self.manager, db=self.db),
            mod_service.lifecycle_transaction(game_id, mod_uid),
        ):
            profile_id = self._active_profile_id(game_id)
            previous = self.resolve_recipe(game_id, mod_uid, profile_id, title, file_name)
            staged_files = self._reextract_and_apply_recipe(
                staging_dir, archive_path, None, previous
            )

            replacement = None
            if previous and previous.is_auto_transformed:
                replacement = StagingRecipe(
                    game_id=game_id,
                    mod_uid=mod_uid,
                    variant_key=previous.variant_key,
                    profile_id=profile_id,
                    auto_transform_id=StagingRecipe.AUTO_TRANSFORM_DISABLED,
                    source_archive_name=file_name or None,
                )
            elif previous and previous.is_auto_transform_disabled:
                plugin = plugin_registry.find_plugin(game_id)
                if plugin:
                    transform_service = getattr(self.manager, "archive_transform_service", None)
                    if transform_service is None:
                        transform_service = ArchiveTransformEngine(self.db)
                    replacement = transform_service.evaluate_transforms(
                        staging_dir, plugin, mod_uid, title, file_name=file_name
                    )
                    if replacement:
                        staged_files = self.apply_recipe_to_staging(staging_dir, replacement)

            result = self._finish_recipe_deployment(
                mod_service, game_id, mod_uid, title, file_name, staged_files, False
            )
            if not (previous and previous.is_auto_transformed):
                self._delete_variant_recipes(game_id, mod_uid, title, file_name, profile_id)
            if replacement:
                self.save_recipe(replacement)
            return result

    def list_staged_mods_for_transform_preview(
        self, game_name: str
    ) -> list[StagedModPreviewCandidate]:
        """Return currently staged mods for a game for dry-run archive transform previews."""
        from dunamodmanager.core.staging import get_mod_staging_dir

        game_id = get_game_domain(game_name)
        profile_id = self._active_profile_id(game_id)
        download_dir = (
            self.manager.config.get_game_download_dir(game_id)
            if self.manager is not None and hasattr(self.manager, "config")
            else None
        )
        candidates: list[StagedModPreviewCandidate] = []
        seen_dirs: set[Path] = set()
        options_by_uid: dict[str, list[dict[str, Any]]] = {}
        for opt in self.db.get_mod_user_options(game_id).values():
            uid = str(opt.get("mod_uid") or "").strip()
            if uid:
                options_by_uid.setdefault(uid, []).append(opt)

        for summary in self.db.get_installed_mod_summaries(game_id):
            mod_uid = str(summary.get("mod_uid") or "").strip()
            if not mod_uid:
                continue
            default_title = str(summary.get("title") or "").strip() or mod_uid
            variants = options_by_uid.get(mod_uid) or [
                {"title": default_title, "active_file_name": ""}
            ]
            for variant in variants:
                title = str(variant.get("title") or "").strip() or default_title
                file_name = str(variant.get("active_file_name") or "").strip()
                staging_dir = get_mod_staging_dir(game_id, mod_uid, title, file_name=file_name)
                if not staging_dir.is_dir():
                    staging_dir = get_mod_staging_dir(game_id, mod_uid, title)
                if not staging_dir.is_dir() or staging_dir in seen_dirs:
                    continue
                seen_dirs.add(staging_dir)
                marker = staging_dir / ".dmm_staged"
                if not marker.is_symlink() and marker.is_file():
                    try:
                        marker_name = marker.read_text(encoding="utf-8").strip()
                        if marker_name:
                            file_name = marker_name
                    except (OSError, UnicodeDecodeError) as exc:
                        logger.debug("Could not read staged marker %s: %s", marker, exc)
                archive_path = self._resolve_contained_archive_path(download_dir, file_name)
                recipe = self.resolve_recipe(game_id, mod_uid, profile_id, title, file_name)
                candidates.append(
                    StagedModPreviewCandidate(
                        mod_uid=mod_uid,
                        title=title,
                        file_name=file_name,
                        staging_dir=staging_dir,
                        archive_path=archive_path,
                        current_auto_transform_id=recipe.auto_transform_id if recipe else None,
                    )
                )
        candidates.sort(key=lambda item: item.title.lower())
        return candidates

    def reevaluate_auto_transformed_mods(
        self, game_name: str
    ) -> ArchiveTransformReevaluationSummary:
        """Re-evaluate eligible staged mods against the game's current archive_transforms.

        Only touches mods with no saved recipe or an existing auto-transformed recipe.
        Manual user recipes and opted-out ('disabled') mods are never modified.
        """
        from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine

        game_id = get_game_domain(game_name)
        plugin = plugin_registry.find_plugin(game_id)
        if plugin is None:
            return ArchiveTransformReevaluationSummary()

        transform_service = getattr(self.manager, "archive_transform_service", None)
        if transform_service is None:
            transform_service = ArchiveTransformEngine(self.db)

        profile_id = self._active_profile_id(game_id)
        candidates = self.list_staged_mods_for_transform_preview(game_id)
        evaluated = 0
        updated = 0
        unchanged = 0
        skipped_manual = 0
        skipped_missing_archive = 0
        failed = 0

        mod_service = self._mod_service()
        for cand in candidates:
            try:
                with (
                    hold_deployment_lock(game_id, manager=self.manager, db=self.db),
                    mod_service.lifecycle_transaction(game_id, cand.mod_uid),
                ):
                    previous = self.resolve_recipe(
                        game_id, cand.mod_uid, profile_id, cand.title, cand.file_name
                    )
                    if previous is not None and not previous.is_auto_transformed:
                        skipped_manual += 1
                        continue
                    if self._is_tool_immune(
                        mod_service,
                        game_id,
                        cand.mod_uid,
                        cand.title,
                        cand.file_name,
                        cand.staging_dir,
                    ):
                        skipped_manual += 1
                        continue

                    evaluated += 1
                    if previous is None:
                        new_recipe = transform_service.evaluate_transforms(
                            cand.staging_dir,
                            plugin,
                            cand.mod_uid,
                            cand.title,
                            file_name=cand.file_name,
                        )
                        if new_recipe is None:
                            unchanged += 1
                            continue
                        if cand.archive_path is not None and cand.archive_path.is_file():
                            staged_files = self._reextract_and_apply_recipe(
                                cand.staging_dir, cand.archive_path, new_recipe, None
                            )
                        else:
                            staged_files = self.apply_recipe_to_staging(
                                cand.staging_dir, new_recipe
                            )
                        self.save_recipe(new_recipe)
                        self._finish_recipe_deployment(
                            mod_service,
                            game_id,
                            cand.mod_uid,
                            cand.title,
                            cand.file_name,
                            staged_files,
                            False,
                        )
                        updated += 1
                    else:
                        if cand.archive_path is None or not cand.archive_path.is_file():
                            skipped_missing_archive += 1
                            continue
                        with tempfile.TemporaryDirectory(
                            dir=cand.staging_dir.parent, prefix=".dmm-reeval-"
                        ) as tmp_dir_str:
                            tmp_dir = Path(tmp_dir_str)
                            archive.extract_archive(cand.archive_path, tmp_dir)
                            new_recipe = transform_service.evaluate_transforms(
                                tmp_dir,
                                plugin,
                                cand.mod_uid,
                                cand.title,
                                file_name=cand.file_name,
                            )
                        if new_recipe is not None and (
                            new_recipe.auto_transform_id == previous.auto_transform_id
                            and new_recipe.root_subfolder == previous.root_subfolder
                            and new_recipe.folder_mappings == previous.folder_mappings
                            and new_recipe.recipe_type == previous.recipe_type
                        ):
                            unchanged += 1
                            continue

                        if new_recipe is not None:
                            staged_files = self._reextract_and_apply_recipe(
                                cand.staging_dir, cand.archive_path, new_recipe, previous
                            )
                            if (
                                previous.profile_id
                                or previous.variant_key != new_recipe.variant_key
                            ):
                                self.delete_recipe(
                                    game_id,
                                    cand.mod_uid,
                                    previous.profile_id,
                                    previous.variant_key,
                                )
                            self.save_recipe(new_recipe)
                            self._finish_recipe_deployment(
                                mod_service,
                                game_id,
                                cand.mod_uid,
                                cand.title,
                                cand.file_name,
                                staged_files,
                                False,
                            )
                        else:
                            staged_files = self._reextract_and_apply_recipe(
                                cand.staging_dir, cand.archive_path, None, previous
                            )
                            self._delete_variant_recipes(
                                game_id,
                                cand.mod_uid,
                                cand.title,
                                cand.file_name,
                                profile_id,
                            )
                            self._finish_recipe_deployment(
                                mod_service,
                                game_id,
                                cand.mod_uid,
                                cand.title,
                                cand.file_name,
                                staged_files,
                                False,
                            )
                        updated += 1
            except Exception as exc:
                logger.warning(
                    "Failed re-evaluating archive transforms for mod %s (%s): %s",
                    cand.mod_uid,
                    cand.title,
                    exc,
                )
                failed += 1

        return ArchiveTransformReevaluationSummary(
            evaluated=evaluated,
            updated=updated,
            unchanged=unchanged,
            skipped_manual=skipped_manual,
            skipped_missing_archive=skipped_missing_archive,
            failed=failed,
        )

    @staticmethod
    def _resolve_contained_archive_path(download_dir: Path | None, file_name: str) -> Path | None:
        """Resolve an archive filename strictly inside download_dir."""
        if (
            download_dir is None
            or not file_name
            or PurePath(file_name).name != file_name
            or file_name in (".", "..")
        ):
            return None
        download_root = download_dir.resolve()
        candidate = (download_dir / file_name).resolve()
        if candidate.is_relative_to(download_root) and candidate.is_file():
            return candidate
        return None

    def _is_tool_immune(
        self,
        mod_service: ModService,
        game_id: str,
        mod_uid: str,
        title: str,
        file_name: str,
        staging_dir: Path,
    ) -> bool:
        """Return whether a mod is immune to auto-transforms as a tool."""
        if file_name and self.db.get_local_file_status(game_id, file_name) == ModStatus.ACTIVE_TOOL:
            return True
        if bool(self.db.tools.get_tools_for_mod(game_id, mod_uid)):
            return True
        if self.manager is not None and hasattr(self.manager, "discover_candidate_tools_for_mod"):
            try:
                return bool(
                    mod_service._discover_candidate_tools(
                        game_id, mod_uid, title, staging_dir=staging_dir
                    )
                )
            except Exception as exc:
                logger.debug("Failed checking candidate tools for mod %s: %s", mod_uid, exc)
        return False

    def _mod_service(self) -> ModService:
        from dunamodmanager.core.services.mod_service import ModService

        service = getattr(self.manager, "mod_service", None)
        if isinstance(service, ModService):
            return service
        return ModService(self.db, manager=self.manager)

    def _active_profile_id(self, game_id: str) -> str:
        profile = self.db.profiles.get_active_profile(game_id)
        return str(profile["profile_id"]) if profile else ""

    def _finish_recipe_deployment(
        self,
        mod_service: ModService,
        game_id: str,
        mod_uid: str,
        title: str,
        file_name: str,
        staged_files: list[Path],
        deploy: bool,
    ) -> RecipeChangeResult:
        status = self.db.get_local_file_status(game_id, file_name)
        replaced: list[str] = []
        if deploy or status in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL):
            replaced = mod_service.enable_mod(game_id, mod_uid, title, file_name)
            status = self.db.get_local_file_status(game_id, file_name)
        return RecipeChangeResult(staged_files, replaced, status)

    def _delete_variant_recipes(
        self, game_id: str, mod_uid: str, title: str, file_name: str, profile_id: str
    ) -> None:
        variant_key = StagingRecipe.make_variant_key(title, file_name)
        for scope in dict.fromkeys((profile_id, "")):
            resolved = self.resolve_recipe(game_id, mod_uid, scope, title, file_name)
            self.delete_recipe(game_id, mod_uid, scope, variant_key)
            if resolved and resolved.profile_id == scope and resolved.variant_key != variant_key:
                self.delete_recipe(game_id, mod_uid, scope, resolved.variant_key)

    # -------------------------------------------------------------------------
    # Custom / Unmanaged User File Preservation
    # -------------------------------------------------------------------------

    @staticmethod
    def _read_member_from_archive(archive_path: Path, member_name: str) -> bytes | None:
        """Read raw bytes of an archive member without extracting the full archive."""
        try:
            return archive.read_archive_member(
                archive_path, member_name, max_bytes=archive.MAX_INSPECTION_MEMBER_BYTES
            )
        except KeyError:
            return None

    def scan_unmanaged_files(
        self,
        staging_dir: Path,
        archive_members: list[str] | set[str],
        recipe: StagingRecipe | None = None,
        archive_path: Path | None = None,
        pristine_dir: Path | None = None,
    ) -> list[Path]:
        """
        Identify files currently in staging_dir that were created or edited by the user
        (not present in pristine archive payload and not internal DMM markers).
        Accounts for active or previous recipes (root subfolder elevation and folder mappings)
        and pristine file content/hashes to preserve modified configuration or scripts.
        """
        if not staging_dir.exists():
            return []

        # Map lower-cased normalized member path to original member string
        norm_archive_map: dict[str, str] = {}
        for m in archive_members:
            clean_m = m.replace("\\", "/").lstrip("/")
            norm_archive_map[clean_m.lower()] = clean_m

        # Build reverse mapping lookup if a recipe was active
        root_sub = (
            recipe.root_subfolder.strip().strip("/") if (recipe and recipe.root_subfolder) else ""
        )

        folder_maps = (recipe.folder_mappings or {}) if recipe else {}
        norm_mappings: list[tuple[str, str]] = []
        for src_k, tgt_v in folder_maps.items():
            src_clean = src_k.strip().strip("/")
            tgt_clean = tgt_v.strip().strip("/")
            norm_mappings.append((src_clean, tgt_clean))

        custom_managed = (
            {c.replace("\\", "/").strip().lstrip("/").lower() for c in recipe.custom_managed_files}
            if (recipe and recipe.custom_managed_files)
            else set()
        )

        unmanaged: list[Path] = []
        for root, _, files in os.walk(staging_dir):
            for file_name in files:
                file_path = Path(root) / file_name
                rel_posix = file_path.relative_to(staging_dir).as_posix()

                # Skip internal DMM markers
                if is_manager_metadata_path(rel_posix):
                    continue

                rel_lower = rel_posix.lower()

                # Explicit user override configured in recipe
                if rel_lower in custom_managed:
                    unmanaged.append(file_path)
                    continue

                # Locate corresponding pristine archive member via recipe-aware provenance
                candidate_member: str | None = None

                # Direct archive match
                if rel_lower in norm_archive_map:
                    candidate_member = norm_archive_map[rel_lower]

                # Root subfolder elevation match
                elif root_sub:
                    candidate_path = f"{root_sub}/{rel_posix}".lower()
                    if candidate_path in norm_archive_map:
                        candidate_member = norm_archive_map[candidate_path]

                # Folder mapping match
                if not candidate_member:
                    for src_clean, tgt_clean in norm_mappings:
                        src_lower = src_clean.lower()
                        tgt_lower = tgt_clean.lower()
                        src_candidates = [src_lower]
                        if root_sub:
                            src_candidates.append(f"{root_sub}/{src_clean}".lower())
                        if tgt_lower == "" or tgt_lower == ".":
                            for cand_path in (
                                f"{src_clean}/{rel_posix}".lower(),
                                *(
                                    [f"{root_sub}/{src_clean}/{rel_posix}".lower()]
                                    if root_sub
                                    else []
                                ),
                            ):
                                if cand_path in norm_archive_map:
                                    candidate_member = norm_archive_map[cand_path]
                                    break
                            if (
                                not candidate_member
                                and PurePath(src_clean).name.lower() == rel_lower
                            ):
                                for cand_path in src_candidates:
                                    if cand_path in norm_archive_map:
                                        candidate_member = norm_archive_map[cand_path]
                                        break
                            if candidate_member:
                                break
                        elif rel_lower == tgt_lower:
                            for cand_path in src_candidates:
                                if cand_path in norm_archive_map:
                                    candidate_member = norm_archive_map[cand_path]
                                    break
                            if candidate_member:
                                break
                        elif rel_lower.startswith(f"{tgt_lower}/"):
                            remainder = rel_posix[len(tgt_clean) + 1 :]
                            for cand_path in (
                                f"{src_clean}/{remainder}".lower(),
                                *(
                                    [f"{root_sub}/{src_clean}/{remainder}".lower()]
                                    if root_sub
                                    else []
                                ),
                            ):
                                if cand_path in norm_archive_map:
                                    candidate_member = norm_archive_map[cand_path]
                                    break
                            # Single-file-to-directory mapping (e.g. "mod.pak" -> "Paks/~mods")
                            if (
                                not candidate_member
                                and PurePath(src_clean).name.lower() == remainder.lower()
                            ):
                                for cand_path in src_candidates:
                                    if cand_path in norm_archive_map:
                                        candidate_member = norm_archive_map[cand_path]
                                        break
                            if candidate_member:
                                break

                # Tail match (e.g. elevated variant where root prefix was dropped)
                if not candidate_member:
                    for m_lower, orig_m in norm_archive_map.items():
                        if m_lower.endswith(f"/{rel_lower}"):
                            candidate_member = orig_m
                            break

                if candidate_member is None:
                    # Not derived from any archive member; user-created custom file
                    unmanaged.append(file_path)
                    continue

                # Candidate member found; check if user modified its content
                is_edited = False
                if pristine_dir and pristine_dir.exists():
                    pristine_file = pristine_dir / candidate_member
                    if pristine_file.exists() and pristine_file.is_file():
                        try:
                            if file_path.stat().st_size != pristine_file.stat().st_size:
                                is_edited = True
                            elif compute_file_sha256(file_path) != compute_file_sha256(
                                pristine_file
                            ):
                                is_edited = True
                        except OSError:
                            is_edited = False
                elif archive_path and archive_path.exists():
                    try:
                        pristine_data = self._read_member_from_archive(
                            archive_path, candidate_member
                        )
                        if pristine_data is not None:
                            with file_path.open("rb") as stream:
                                is_edited = stream.read(len(pristine_data) + 1) != pristine_data
                    except Exception as e:
                        logger.debug("Failed reading archive member %s: %s", candidate_member, e)

                if is_edited:
                    logger.debug("Preserving user-edited archive file: %s", rel_posix)
                    unmanaged.append(file_path)

        return unmanaged

    def backup_unmanaged_files(
        self,
        staging_dir: Path,
        unmanaged_files: list[Path],
        backup_dir: Path,
        *,
        allow_hardlink: bool = False,
    ) -> list[tuple[Path, Path]]:
        """
        Copy unmanaged files into backup_dir preserving their relative directory hierarchy.
        Returns a list of (original_path, backup_path) pairs.
        """
        backup_dir.mkdir(parents=True, exist_ok=True)
        backed_up: list[tuple[Path, Path]] = []
        backup_root = backup_dir.resolve()
        clone_file = contained_file_cloner(staging_dir, backup_dir) if allow_hardlink else None

        for src_file in unmanaged_files:
            if not src_file.exists() or src_file.is_dir():
                continue
            rel_path = src_file.relative_to(staging_dir)
            dest_file = (backup_dir / rel_path).resolve()

            # Zip Slip / Path Traversal Guard
            if not dest_file.is_relative_to(backup_root):
                logger.warning("Unsafe path traversal in unmanaged file backup: %s", rel_path)
                continue

            dest_file.parent.mkdir(parents=True, exist_ok=True)
            if clone_file is not None:
                clone_file(src_file, dest_file)
            else:
                shutil.copy2(src_file, dest_file)
            backed_up.append((src_file, dest_file))

        return backed_up

    def restore_unmanaged_files(
        self,
        backup_dir: Path,
        target_dir: Path,
        *,
        allow_hardlink: bool = False,
    ) -> list[Path]:
        """
        Restore backed-up unmanaged user files into target_dir.
        Returns a list of restored file paths.
        """
        restored: list[Path] = []
        if not backup_dir.exists():
            return restored

        target_root = target_dir.resolve()
        clone_file = contained_file_cloner(backup_dir, target_dir) if allow_hardlink else None

        for root, _, files in os.walk(backup_dir):
            for file_name in files:
                backup_file = Path(root) / file_name
                rel_path = backup_file.relative_to(backup_dir)
                dest_file = (target_dir / rel_path).resolve()

                if not dest_file.is_relative_to(target_root):
                    logger.warning("Unsafe path traversal in unmanaged file restore: %s", rel_path)
                    continue

                dest_file.parent.mkdir(parents=True, exist_ok=True)
                if clone_file is not None:
                    clone_file(backup_file, dest_file)
                else:
                    shutil.copy2(backup_file, dest_file)
                restored.append(dest_file)

        return restored

    @staticmethod
    def get_standard_roots(game_id: str) -> set[str]:
        """Return lowercase staging folder names used by the game's deployment rules."""
        plugin = plugin_registry.find_plugin(game_id)
        if plugin is None:
            return set()
        return {
            parts[0].lower()
            for target in plugin.get_suggested_deployment_targets()
            if (parts := PurePath(target).parts) and not parts[0].startswith((".", "/", "*", "?"))
        }

    def detect_variant_folders(
        self,
        staging_dir: Path,
        accepted_roots: set[str] | None = None,
        game_id: str | None = None,
    ) -> list[str]:
        """
        Detect top-level subfolders that represent alternative variants (e.g. body refits).
        Identifies non-standard directories whose contents mirror game root layouts or contain
        mod files.
        """
        if not staging_dir.exists():
            return []

        standard_roots = {root.lower() for root in accepted_roots or ()}
        if game_id:
            standard_roots.update(self.get_standard_roots(game_id))
        plugin = plugin_registry.find_plugin(game_id) if game_id else None

        # Directories to ignore
        ignored_names = {
            "fomod",
            "docs",
            "doc",
            "documentation",
            "screenshots",
            "__macosx",
        }

        variants: list[str] = []
        try:
            for item in staging_dir.iterdir():
                if not item.is_dir() or item.name.startswith(".dmm_"):
                    continue

                if item.name.lower() in ignored_names:
                    continue

                if item.name.lower() in standard_roots:
                    continue

                # Check if candidate directory contains inner roots, subdirectories,
                # or archive/mod files
                if standard_roots:
                    has_inner_root = any(
                        (child.is_dir() and child.name.lower() in standard_roots)
                        or (
                            child.is_file()
                            and (
                                child.suffix.lower() in ARCHIVE_EXTENSIONS
                                or child.suffix.lower() in COMMON_MOD_EXTENSIONS
                                or (
                                    plugin is not None
                                    and (rule := plugin.get_deployment_rule(Path(child.name)))
                                    is not None
                                    and rule.strategy != "ignore"
                                )
                            )
                        )
                        for child in item.iterdir()
                    )
                    if has_inner_root:
                        variants.append(item.name)
                else:
                    # Check if candidate directory contains any subdirectories or archive files
                    has_content = any(
                        child.is_dir()
                        or child.suffix.lower() in ARCHIVE_EXTENSIONS
                        or child.suffix.lower() in COMMON_MOD_EXTENSIONS
                        for child in item.iterdir()
                    )
                    if has_content:
                        variants.append(item.name)
        except OSError as e:
            logger.debug("Failed detecting variants in %s: %s", staging_dir, e)

        return sorted(variants)

    def reextract_and_apply_recipe(
        self,
        staging_dir: Path,
        archive_path: Path,
        recipe: StagingRecipe | None = None,
        existing_recipe: StagingRecipe | None = None,
    ) -> list[Path]:
        """Re-extract an archive, preserving user files and applying the requested recipe."""
        active_recipe = existing_recipe or recipe
        lock_recipe = recipe or existing_recipe
        game_id = lock_recipe.game_id if lock_recipe else staging_game_id(staging_dir)
        with hold_deployment_lock(game_id, manager=self.manager, db=self.db):
            return self._reextract_and_apply_recipe(
                staging_dir, archive_path, recipe, active_recipe
            )

    def _reextract_and_apply_recipe(
        self,
        staging_dir: Path,
        archive_path: Path,
        recipe: StagingRecipe | None,
        active_recipe: StagingRecipe | None,
    ) -> list[Path]:
        if not archive_path.exists():
            raise FileNotFoundError(f"Archive file does not exist: {archive_path}")

        try:
            archive_members = archive.get_archive_file_list(archive_path)
        except Exception as e:
            logger.warning("Could not read archive file list from %s: %s", archive_path, e)
            archive_members = []

        staging_dir.parent.mkdir(parents=True, exist_ok=True)
        operation_dir = Path(tempfile.mkdtemp(prefix=".dmm_reextract.", dir=staging_dir.parent))
        pristine_dir = operation_dir / "pristine"
        candidate = operation_dir / "candidate"
        try:
            archive.extract_archive(archive_path, pristine_dir)
            if not archive_members:
                archive_members = [path.as_posix() for path in self._staged_paths(pristine_dir)]

            if staging_dir.exists():
                copy_staging_metadata(staging_dir, pristine_dir, include_other_markers=True)
                unmanaged = self.scan_unmanaged_files(
                    staging_dir, archive_members, recipe=active_recipe, pristine_dir=pristine_dir
                )
            else:
                unmanaged = []
            # The source archive always takes precedence over the previous marker.
            (pristine_dir / ".dmm_staged").write_text(archive_path.name, encoding="utf-8")

            if recipe and self._build_recipe_candidate(pristine_dir, candidate, recipe):
                output = candidate
            else:
                output = pristine_dir

            if unmanaged:
                backup_dir = operation_dir / "unmanaged"
                self.backup_unmanaged_files(staging_dir, unmanaged, backup_dir, allow_hardlink=True)
                self.restore_unmanaged_files(backup_dir, output, allow_hardlink=True)

            remaining = self._staged_paths(output)
            self._publish_staging(output, staging_dir)
            return [staging_dir / path for path in remaining]
        finally:
            safe_rmtree(operation_dir, ignore_errors=True)

    @staticmethod
    def _staged_paths(staging_dir: Path) -> list[Path]:
        paths = []
        for root, _, files in os.walk(staging_dir):
            for name in files:
                path = (Path(root) / name).relative_to(staging_dir)
                if not is_manager_metadata_path(path):
                    paths.append(path)
        return paths

    @staticmethod
    def _publish_staging(candidate: Path, staging_dir: Path) -> None:
        """Publish a complete candidate and retain the old tree for deployment rollback."""
        if staging_dir.is_symlink() or (staging_dir.exists() and not staging_dir.is_dir()):
            raise ValueError(f"Expected a regular staging directory: {staging_dir}")
        with deployment_transaction() as transaction:
            moved = transaction.preserve_replace_dir(staging_dir, root=staging_dir.parent)
            if not moved and staging_dir.exists():
                # An enclosing operation already retained the original staging tree.
                safe_rmtree(staging_dir)
            candidate.rename(staging_dir)

    @timed("fs")
    def apply_recipe_to_staging(self, staging_dir: Path, recipe: StagingRecipe) -> list[Path]:
        """Build the recipe layout privately, then replace the live staging tree."""
        with hold_deployment_lock(recipe.game_id, manager=self.manager, db=self.db):
            if not staging_dir.is_dir():
                raise FileNotFoundError(f"Staging directory does not exist: {staging_dir}")
            candidate = Path(tempfile.mkdtemp(prefix=".dmm_recipe.", dir=staging_dir.parent))
            try:
                if self._build_recipe_candidate(staging_dir, candidate, recipe):
                    remaining = self._staged_paths(candidate)
                    self._publish_staging(candidate, staging_dir)
                else:
                    remaining = self._staged_paths(staging_dir)
                return [staging_dir / path for path in remaining]
            finally:
                safe_rmtree(candidate, ignore_errors=True)

    def _build_recipe_candidate(
        self, staging_dir: Path, candidate: Path, recipe: StagingRecipe
    ) -> bool:
        staged_files = [path.as_posix() for path in self._staged_paths(staging_dir)]
        build_transformation_plan(staged_files, recipe, staging_dir=staging_dir)

        source = staging_dir
        if recipe.root_subfolder:
            subfolder = (staging_dir / recipe.root_subfolder).resolve()
            if not subfolder.is_relative_to(staging_dir.resolve()):
                raise ValueError(
                    f"Path traversal detected in root_subfolder: {recipe.root_subfolder}"
                )
            if subfolder.is_dir():
                source = subfolder
            else:
                logger.warning(
                    "Root subfolder '%s' not found in %s; skipping elevation.",
                    recipe.root_subfolder,
                    staging_dir,
                )

        fomod_requested = (
            recipe.recipe_type in (RecipeType.FOMOD, RecipeType.HYBRID)
            and recipe.fomod_selections is not None
        )
        elevated = source != staging_dir
        if not (
            elevated
            or recipe.folder_mappings
            or recipe.excluded_patterns
            or (fomod_requested and find_module_config(staging_dir) is not None)
        ):
            return False

        clone_file = contained_file_cloner(staging_dir, candidate)
        if elevated:
            # Preserve root metadata even when the selected variant has its own markers.
            for root, dirs, files in os.walk(source):
                relative = Path(root).relative_to(source)
                destination = candidate / relative
                destination.mkdir(parents=True, exist_ok=True)
                if relative == Path(".") and (staging_dir / ".dmm_fomod").is_dir():
                    dirs[:] = [name for name in dirs if name != ".dmm_fomod"]
                for name in files:
                    if relative == Path(".") and name.startswith(".dmm_"):
                        continue
                    clone_file(Path(root) / name, destination / name)
            copy_staging_metadata(staging_dir, candidate)
            cache = staging_dir / ".dmm_fomod"
            if cache.is_dir():
                if cache.is_symlink():
                    raise ValueError(f"FOMOD cache must be a regular directory: {cache}")
                shutil.copytree(cache, candidate / cache.name, copy_function=clone_file)
        else:
            shutil.copytree(
                staging_dir, candidate, symlinks=True, dirs_exist_ok=True, copy_function=clone_file
            )

        if recipe.folder_mappings:
            self._apply_folder_mappings(candidate, recipe.folder_mappings)
        if fomod_requested and find_module_config(candidate) is not None:
            self._apply_fomod_preset(candidate, recipe)
        if recipe.excluded_patterns:
            self._apply_exclusion_patterns(candidate, recipe.excluded_patterns)
        return True

    def _apply_folder_mappings(self, staging_dir: Path, folder_mappings: dict[str, str]) -> None:
        """
        Move or merge staged subdirectories/files according to custom folder mappings.
        Maps source relative path to target relative path inside staging_dir.
        Guarded against path traversal attacks, descendant targets, and collisions.
        """
        # Validate mappings upfront
        validate_folder_mappings(folder_mappings)

        staging_root = staging_dir.resolve()
        for src_rel, tgt_rel in folder_mappings.items():
            if not src_rel or not src_rel.strip():
                continue
            src_clean = src_rel.strip().strip("/")
            src_path = (staging_dir / src_clean).resolve()
            if not src_path.is_relative_to(staging_root):
                logger.warning("Path traversal detected in folder_mappings source: %s", src_rel)
                continue
            if not src_path.exists():
                logger.debug("Source path '%s' not found in staging; skipping.", src_rel)
                continue

            tgt_clean = tgt_rel.strip().strip("/")
            tgt_path = (staging_dir / tgt_clean).resolve() if tgt_clean else staging_root
            if not tgt_path.is_relative_to(staging_root):
                logger.warning("Path traversal detected in folder_mappings target: %s", tgt_rel)
                continue

            if src_path == tgt_path:
                continue

            # Guard: verify target is not inside source
            if tgt_path == src_path or tgt_path.is_relative_to(src_path):
                raise InvalidFolderMappingError(
                    f"Invalid folder mapping: destination '{tgt_rel}' is inside source '{src_rel}'"
                )

            if src_path.is_dir():
                moves: list[tuple[Path, Path]] = []
                for root, _, files in os.walk(src_path):
                    rel = Path(root).relative_to(src_path)
                    dest_dir = tgt_path / rel
                    for file_name in files:
                        src_f = Path(root) / file_name
                        dst_f = dest_dir / file_name
                        if dst_f.exists() and not dst_f.is_relative_to(src_path):
                            coll_rel = dst_f.relative_to(staging_root).as_posix()
                            raise FolderMappingCollisionError(
                                f"Destination collision detected: '{coll_rel}' already exists"
                            )
                        moves.append((src_f, dst_f))

                for src_f, dst_f in moves:
                    dst_f.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(src_f), str(dst_f))
                safe_rmtree(src_path, ignore_errors=True)
            elif src_path.is_file():
                tgt_last_suffix = Path(tgt_clean).suffix if tgt_clean else ""
                if tgt_rel.strip().endswith("/") or tgt_path.is_dir() or not tgt_last_suffix:
                    tgt_path.mkdir(parents=True, exist_ok=True)
                    dst_f = tgt_path / src_path.name
                else:
                    tgt_path.parent.mkdir(parents=True, exist_ok=True)
                    dst_f = tgt_path
                if dst_f.exists() and dst_f != src_path:
                    coll_rel = dst_f.relative_to(staging_root).as_posix()
                    raise FolderMappingCollisionError(
                        f"Destination collision detected: '{coll_rel}' already exists"
                    )
                shutil.move(str(src_path), str(dst_f))

    def _apply_fomod_preset(self, staging_dir: Path, recipe: StagingRecipe) -> None:
        """Evaluate and apply stored FOMOD selections to staging_dir."""
        fomod_config = parse_fomod(staging_dir)
        if not fomod_config:
            logger.warning("Could not parse FOMOD config in %s", staging_dir)
            return

        selected_installs = get_fomod_recipe_installs(
            fomod_config,
            recipe.fomod_selections or {},
            recipe.fomod_flags,
            read_fomod_file_states(fomod_config, recipe.game_id),
        )
        apply_fomod_installation(
            staging_dir, selected_installs, game_id=recipe.game_id, manager=self.manager, db=self.db
        )
        self.normalize_fomod_output(
            staging_dir, recipe.game_id, recipe.mod_uid, file_name=recipe.source_archive_name or ""
        )

    def normalize_fomod_output(
        self,
        staging_dir: Path,
        game_id: str,
        mod_uid: str,
        title: str = "",
        file_name: str = "",
    ) -> None:
        """Route installed payloads using the game's declarative archive transforms."""
        from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine

        plugin = plugin_registry.find_plugin(game_id)
        if not plugin or not plugin.archive_transforms:
            return
        transform = ArchiveTransformEngine(self.db).evaluate_transforms(
            staging_dir, plugin, mod_uid, title, file_name=file_name, installed_fomod=True
        )
        if transform:
            self.apply_recipe_to_staging(staging_dir, transform)

    def _apply_exclusion_patterns(self, staging_dir: Path, patterns: list[str]) -> None:
        """Remove files matching any of the exclusion glob patterns."""
        norm_patterns = [p.replace("\\", "/").lower() for p in patterns]

        for root, _, files in os.walk(staging_dir, topdown=False):
            for file_name in files:
                file_path = Path(root) / file_name
                rel_path = file_path.relative_to(staging_dir)

                # Never exclude metadata markers
                if is_manager_metadata_path(rel_path):
                    continue

                rel_posix = rel_path.as_posix().lower()

                for pat in norm_patterns:
                    pat_dir = f"{pat}/"
                    if (
                        fnmatch.fnmatch(rel_posix, pat)
                        or fnmatch.fnmatch(file_name.lower(), pat)
                        or rel_posix.startswith(pat_dir)
                    ):
                        try:
                            file_path.unlink()
                            logger.debug("Excluded file: %s (matched pattern: %s)", rel_posix, pat)
                        except OSError as e:
                            logger.error("Failed unlinking excluded file %s: %s", file_path, e)
                            raise
                        break

            # Clean up empty parent directories
            try:
                if root != str(staging_dir) and not os.listdir(root):
                    os.rmdir(root)
            except OSError as e:
                logger.debug(
                    "Failed removing empty directory %s during staging recipe cleanup: %s", root, e
                )

    # -------------------------------------------------------------------------
    # Update Drift Evaluation
    # -------------------------------------------------------------------------

    def evaluate_update_drift(
        self,
        recipe: StagingRecipe,
        new_archive_files: list[str],
        new_fomod_config: FOMODConfig | None = None,
    ) -> RecipeDriftResult:
        """
        Evaluate an existing recipe against a newly downloaded mod version archive.
        Detects if chosen options, variants, folder mappings, or exclusions still map cleanly.
        Validates mapping sources and required FOMOD group constraints.
        """
        missing_files: list[str] = []
        notes: list[str] = []
        norm_new_files = [f.replace("\\", "/").lower() for f in new_archive_files]

        has_subfolder = True
        # Check root_subfolder presence
        if recipe.root_subfolder:
            norm_sub = recipe.root_subfolder.replace("\\", "/").lower().strip("/")
            has_subfolder = any(
                f.startswith(norm_sub + "/") or f == norm_sub for f in norm_new_files
            )
            if not has_subfolder:
                missing_files.append(recipe.root_subfolder)
                notes.append(
                    f"Root subfolder variant '{recipe.root_subfolder}' "
                    "is missing in the new version."
                )

        # Check folder mappings sources
        missing_mappings: list[str] = []
        if recipe.folder_mappings:
            for src_rel in recipe.folder_mappings.keys():
                if not src_rel or not src_rel.strip():
                    continue
                norm_src = src_rel.replace("\\", "/").lower().strip("/")
                src_exists = any(
                    f.startswith(norm_src + "/") or f == norm_src for f in norm_new_files
                )
                if not src_exists:
                    missing_mappings.append(src_rel)
                    missing_files.append(src_rel)
                    notes.append(
                        f"Folder mapping source '{src_rel}' is missing in the new version."
                    )

        # Check FOMOD options and required group constraints
        missing_fomod_options: list[str] = []
        if (
            recipe.recipe_type in (RecipeType.FOMOD, RecipeType.HYBRID)
            or recipe.fomod_selections is not None
        ):
            fomod_sels = recipe.fomod_selections or {}
            if not new_fomod_config:
                notes.append(
                    "Previous version had a FOMOD installer, but new version has no FOMOD config."
                )
                missing_fomod_options.extend(opt for opts in fomod_sels.values() for opt in opts)
                if not missing_fomod_options:
                    missing_fomod_options.append("FOMOD ModuleConfig")
            else:
                available_steps = {s.name: s for s in new_fomod_config.steps}
                for step_name, chosen_plugins in fomod_sels.items():
                    step = available_steps.get(step_name)
                    if not step:
                        missing_fomod_options.extend(chosen_plugins)
                        notes.append(f"FOMOD step '{step_name}' was removed or renamed.")
                        continue

                    available_plugins = {p.name for g in step.groups for p in g.plugins}
                    for plugin_name in chosen_plugins:
                        if plugin_name not in available_plugins:
                            missing_fomod_options.append(plugin_name)
                            notes.append(
                                f"FOMOD option '{plugin_name}' in step '{step_name}' was removed."
                            )

                # Validate required FOMOD group constraints (e.g. SelectExactlyOne)
                active_flags = dict(recipe.fomod_flags or {})
                file_states = read_fomod_file_states(new_fomod_config, recipe.game_id)
                for step in new_fomod_config.steps:
                    if not is_step_visible(step, active_flags, file_states):
                        continue
                    chosen_in_step = set(fomod_sels.get(step.name, []))
                    for group in step.groups:
                        selection = group.initial_selection(chosen_in_step)
                        for plugin in selection:
                            active_flags.update(plugin.condition_flags)
                        g_type = group.group_type
                        if g_type in ("SelectExactlyOne", "SelectAtLeastOne"):
                            if not selection:
                                violation_msg = (
                                    f"Required FOMOD group '{group.name}' in step '{step.name}' "
                                    f"({g_type}) has no option selected in recipe."
                                )
                                notes.append(violation_msg)
                                missing_fomod_options.append(f"{step.name}/{group.name}")

        is_applicable = not (
            bool(recipe.root_subfolder and not has_subfolder)
            or bool(missing_mappings)
            or bool(missing_fomod_options)
        )
        has_drift = bool(missing_files or missing_fomod_options or notes)
        return RecipeDriftResult(
            has_drift=has_drift,
            is_applicable=is_applicable,
            missing_files=missing_files,
            missing_fomod_options=missing_fomod_options,
            notes=notes,
        )

    def evaluate_recipe_drift(
        self,
        *args: Any,
        **kwargs: Any,
    ) -> RecipeDriftResult:
        """
        Unified drift evaluation method supporting both positional/keyword conventions:
        - (recipe, new_archive_files, new_fomod_config=None)
        - (candidate_archive_or_staging_path, recipe)
        """
        if (
            len(args) >= 2
            and isinstance(args[0], (Path, str))
            and isinstance(args[1], StagingRecipe)
        ):
            candidate_path = Path(args[0])
            recipe = args[1]
            if candidate_path.is_file():
                archive_files = archive.get_archive_file_list(candidate_path)
            elif candidate_path.is_dir():
                archive_files = [
                    p.relative_to(candidate_path).as_posix()
                    for p in candidate_path.rglob("*")
                    if p.is_file()
                ]
            else:
                archive_files = []
            fomod_config = parse_fomod(candidate_path) if candidate_path.is_dir() else None
            return self.evaluate_update_drift(recipe, archive_files, fomod_config)

        if len(args) >= 1 and isinstance(args[0], StagingRecipe):
            recipe = args[0]
            new_archive_files = args[1] if len(args) > 1 else kwargs.get("new_archive_files", [])
            new_fomod_config = args[2] if len(args) > 2 else kwargs.get("new_fomod_config", None)
            return self.evaluate_update_drift(recipe, new_archive_files, new_fomod_config)

        if "recipe" in kwargs:
            recipe = kwargs["recipe"]
            new_archive_files = kwargs.get("new_archive_files", [])
            new_fomod_config = kwargs.get("new_fomod_config", None)
            return self.evaluate_update_drift(recipe, new_archive_files, new_fomod_config)

        raise TypeError("Invalid arguments to evaluate_recipe_drift")

    @staticmethod
    def inspect_mod_for_recipe_editor(
        manager: Any,
        game_name: str,
        game_domain: str,
        mod_uid: str,
        title: str,
        active_file_name: str,
        staging_dir: Path,
        *,
        default_profile_specific: bool = False,
        default_profile_name: str = "Default",
    ) -> RecipeEditorScanResult:
        """Scan staging tree, archive members, variants, categories, and FOMOD preview state."""
        active_prof = (
            manager.get_active_profile(game_name)
            if hasattr(manager, "get_active_profile")
            else None
        )
        active_profile_id = (
            str(active_prof.get("profile_id") or active_prof.get("id"))
            if (active_prof and (active_prof.get("profile_id") or active_prof.get("id")))
            else ""
        )
        active_profile_name = (
            active_prof.get("name") if active_prof else None
        ) or default_profile_name

        existing_recipe: StagingRecipe | None = None
        if hasattr(manager, "resolve_staging_recipe"):
            existing_recipe = manager.resolve_staging_recipe(
                game_name,
                mod_uid,
                profile_id=active_profile_id,
                title=title,
                file_name=active_file_name,
            )

        folder_mappings: dict[str, str] = (
            dict(existing_recipe.folder_mappings) if existing_recipe else {}
        )
        is_profile_specific = (
            bool(existing_recipe.profile_id)
            if existing_recipe is not None
            else default_profile_specific
        )
        selected_root_variant = (
            existing_recipe.root_subfolder
            if (existing_recipe and existing_recipe.root_subfolder)
            else ""
        )

        suggested_targets: list[str] = []
        if hasattr(manager, "get_suggested_deployment_targets"):
            raw_targets = manager.get_suggested_deployment_targets(game_name)
            if isinstance(raw_targets, (list, tuple, set)):
                suggested_targets = [str(t).strip("/") for t in raw_targets if str(t).strip("/")]
        if not suggested_targets:
            suggested_targets = ["mods"]

        subfolder_preferred: set[str] = set()
        if hasattr(manager, "get_subfolder_preferred_targets"):
            raw_pref = manager.get_subfolder_preferred_targets(game_name)
            if isinstance(raw_pref, (set, frozenset, list, tuple)):
                subfolder_preferred = {str(t).strip("/") for t in raw_pref if isinstance(t, str)}
        if not subfolder_preferred:
            plugin = plugin_registry.find_plugin(game_name)
            if plugin is not None and hasattr(plugin, "get_subfolder_preferred_targets"):
                subfolder_preferred = set(plugin.get_subfolder_preferred_targets())

        download_dir = (
            manager.config.get_game_download_dir(game_domain)
            if hasattr(manager, "config")
            else None
        )
        archive_path = (
            (download_dir / active_file_name) if (download_dir and active_file_name) else None
        )
        archive_members: list[str] = []
        if archive_path and archive_path.exists():
            try:
                archive_members = archive.get_archive_file_list(archive_path)
            except archive.ArchiveLimitError:
                raise
            except Exception as e:
                logger.debug("Could not read archive file list for %s: %s", active_file_name, e)

        all_staged_dirs: list[str] = []
        all_staged_files: list[str] = []

        if staging_dir.exists():
            for root, dirs, files in os.walk(staging_dir):
                r_path = Path(root)
                for d in dirs:
                    if d.startswith(".dmm_"):
                        continue
                    try:
                        rel_d = (r_path / d).relative_to(staging_dir).as_posix()
                        all_staged_dirs.append(rel_d)
                    except ValueError as e:
                        logger.debug("Directory %s not relative to staging_dir: %s", r_path / d, e)
                        continue

                for f in files:
                    if f.startswith(".dmm_"):
                        continue
                    try:
                        rel_f = (r_path / f).relative_to(staging_dir).as_posix()
                        all_staged_files.append(rel_f)
                    except ValueError as e:
                        logger.debug("File %s not relative to staging_dir: %s", r_path / f, e)
                        continue

            all_staged_dirs.sort()
            all_staged_files.sort()

        standard_roots = StagingRecipeService.get_standard_roots(game_name)

        root_variants: list[str] = []
        if hasattr(manager, "detect_variant_folders") and staging_dir.exists():
            try:
                raw_vars = manager.detect_variant_folders(staging_dir, game_id=game_name)
                root_variants = [v for v in raw_vars if v.lower() not in standard_roots]
            except Exception as e:
                logger.debug("Failed detecting root variants for %s: %s", title, e)

        all_top_level_subdirs: set[str] = set()

        if archive_members:
            archive_top_dirs = {
                PurePath(m).parts[0]
                for m in archive_members
                if len(PurePath(m).parts) > 1
                and PurePath(m).parts[0].lower() not in standard_roots
                and not PurePath(m).parts[0].startswith((".", "__"))
            }
            for ad in sorted(archive_top_dirs):
                if ad not in root_variants:
                    root_variants.append(ad)

            archive_top_subdirs = {
                PurePath(m).parts[0]
                for m in archive_members
                if len(PurePath(m).parts) > 1
                and not any(
                    t == PurePath(m).parts[0] or t.startswith(f"{PurePath(m).parts[0]}/")
                    for t in suggested_targets
                )
                and not PurePath(m).parts[0].startswith((".", "__"))
            }
            all_top_level_subdirs.update(archive_top_subdirs)

            if selected_root_variant or (existing_recipe and existing_recipe.folder_mappings):
                all_staged_files = sorted(
                    [
                        Path(m).as_posix().lstrip("/")
                        for m in archive_members
                        if not any(Path(m).name.startswith(p) for p in (".dmm_", "."))
                    ]
                )
                dir_set: set[str] = set()
                for f in all_staged_files:
                    p = PurePath(f).parent
                    while p and p.as_posix() != ".":
                        dir_set.add(p.as_posix())
                        p = p.parent
                all_staged_dirs = sorted(dir_set)

        if selected_root_variant and selected_root_variant not in root_variants:
            root_variants.insert(0, selected_root_variant)

        discovered_categories: dict[str, list[str]] = {}
        category_selections: dict[str, str] = {}
        category_targets: dict[str, str] = {}

        if staging_dir.exists():
            try:
                archive_top_names = (
                    {PurePath(m).parts[0] for m in archive_members if PurePath(m).parts}
                    if archive_members
                    else None
                )
                for top_item in staging_dir.iterdir():
                    if not top_item.is_dir() or top_item.name.startswith("."):
                        continue
                    if archive_top_names is not None and top_item.name not in archive_top_names:
                        continue
                    sub_dirs = [
                        sd.name
                        for sd in top_item.iterdir()
                        if sd.is_dir() and not sd.name.startswith(".")
                    ]
                    if sub_dirs:
                        cat_name = top_item.name
                        is_game_path_root = any(
                            t == cat_name or t.startswith(f"{cat_name}/") for t in suggested_targets
                        )
                        if not is_game_path_root:
                            all_top_level_subdirs.add(cat_name)

                        has_game_prefix = False
                        prefix_search = f"{cat_name}/"
                        for f in all_staged_files:
                            if f.startswith(prefix_search):
                                rel_after_opt = f[len(prefix_search) :]
                                parts = rel_after_opt.split("/", 1)
                                if len(parts) > 1:
                                    opt_sub = parts[1]
                                    if any(
                                        opt_sub.startswith(target) for target in suggested_targets
                                    ):
                                        has_game_prefix = True
                                        break

                        if has_game_prefix:
                            discovered_categories[cat_name] = sorted(sub_dirs)
                            category_selections[cat_name] = "None"
                            category_targets[cat_name] = ""
            except OSError as e:
                logger.debug("Failed scanning category options for %s: %s", title, e)

        if existing_recipe and existing_recipe.folder_mappings:
            for src_path, tgt_path in existing_recipe.folder_mappings.items():
                parts = src_path.split("/", 1)
                if len(parts) == 2 and parts[0] in discovered_categories:
                    cat_name = parts[0]
                    opt_name = parts[1]
                    if opt_name in discovered_categories[cat_name]:
                        category_selections[cat_name] = opt_name
                        if tgt_path:
                            category_targets[cat_name] = tgt_path
                    folder_mappings.pop(src_path, None)

        has_cleanable_variants = bool(discovered_categories or all_top_level_subdirs)
        if not has_cleanable_variants:
            clean_unselected = False
        elif existing_recipe and (
            existing_recipe.folder_mappings or existing_recipe.excluded_patterns
        ):
            cleanable_names = set(discovered_categories.keys()) | all_top_level_subdirs
            clean_unselected = any(
                pat in cleanable_names
                or any(pat.startswith(f"{c}/") for c in discovered_categories)
                for pat in existing_recipe.excluded_patterns
            )
        else:
            clean_unselected = True

        fomod_installs = None
        if existing_recipe and existing_recipe.fomod_selections is not None:
            try:
                fomod_config = parse_fomod(staging_dir)
                if fomod_config:
                    fomod_installs = get_fomod_recipe_installs(
                        fomod_config,
                        existing_recipe.fomod_selections,
                        existing_recipe.fomod_flags,
                        read_fomod_file_states(fomod_config, game_domain),
                    )
            except MetadataLimitError:
                raise
            except (OSError, ValueError) as error:
                logger.debug("Could not preview FOMOD files for %s: %s", game_domain, error)

        return RecipeEditorScanResult(
            game_domain=game_domain,
            active_profile_id=active_profile_id,
            active_profile_name=active_profile_name,
            staging_dir=staging_dir,
            existing_recipe=existing_recipe,
            folder_mappings=folder_mappings,
            clean_unselected=clean_unselected,
            is_profile_specific=is_profile_specific,
            root_variants=root_variants,
            selected_root_variant=selected_root_variant,
            all_staged_files=all_staged_files,
            all_staged_dirs=all_staged_dirs,
            discovered_categories=discovered_categories,
            all_top_level_subdirs=tuple(sorted(all_top_level_subdirs)),
            category_selections=category_selections,
            category_targets=category_targets,
            suggested_targets=suggested_targets,
            subfolder_preferred_targets=frozenset(subfolder_preferred),
            fomod_installs=fomod_installs,
        )

    @staticmethod
    def simulate_recipe_preview(
        *,
        game_name: str,
        game_domain: str,
        raw_mod_uid: str,
        all_staged_files: Sequence[str],
        discovered_categories: Mapping[str, Sequence[str]],
        category_selections: Mapping[str, str],
        category_targets: Mapping[str, str],
        folder_mappings: Mapping[str, str],
        clean_unselected: bool,
        all_top_level_subdirs: Iterable[str],
        selected_root_variant: str,
        existing_recipe: StagingRecipe | None,
        fomod_installs: Sequence[FOMODFileInstall] | None,
    ) -> RecipePreviewSimulation:
        """Simulate resulting deployment files and validation status for recipe editor state."""
        active_mappings = build_effective_mappings(
            discovered_categories,
            category_selections,
            category_targets,
            folder_mappings,
        )

        top_level_subdirs = list(all_top_level_subdirs)
        excluded_prefixes: list[str] = []
        if clean_unselected:
            for cat_name, sub_dirs in discovered_categories.items():
                sel_opt = category_selections.get(cat_name)
                if sel_opt and sel_opt != "None":
                    excluded_prefixes.append(cat_name)
                else:
                    for other_opt in sub_dirs:
                        excluded_prefixes.append(f"{cat_name}/{other_opt}")

            for top_dir in top_level_subdirs:
                if top_dir not in active_mappings and top_dir not in excluded_prefixes:
                    excluded_prefixes.append(top_dir)

        if existing_recipe and existing_recipe.excluded_patterns:
            for pat in existing_recipe.excluded_patterns:
                if (
                    pat not in discovered_categories
                    and pat not in top_level_subdirs
                    and pat not in excluded_prefixes
                ):
                    excluded_prefixes.append(pat)

        root_subfolder = selected_root_variant if selected_root_variant else None
        game_id = game_domain or game_name
        try:
            mod_uid = str(UUID(raw_mod_uid))
        except ValueError, AttributeError, TypeError:
            mod_uid = "00000000-0000-0000-0000-000000000000"
        rec_type = existing_recipe.recipe_type if existing_recipe else RecipeType.FILE_FILTER

        candidate_recipe = StagingRecipe(
            game_id=game_id,
            mod_uid=mod_uid,
            recipe_type=rec_type,
            root_subfolder=root_subfolder,
            folder_mappings=active_mappings,
            excluded_patterns=excluded_prefixes,
            fomod_selections=(
                dict(existing_recipe.fomod_selections)
                if (existing_recipe and existing_recipe.fomod_selections is not None)
                else None
            ),
            fomod_flags=(
                dict(existing_recipe.fomod_flags)
                if (existing_recipe and existing_recipe.fomod_flags is not None)
                else {}
            ),
        )

        try:
            plan = build_transformation_plan(
                list(all_staged_files),
                candidate_recipe,
                fomod_installs=list(fomod_installs) if fomod_installs is not None else None,
            )
        except RecipeValidationError as err:
            return RecipePreviewSimulation(
                simulated_files=[],
                is_deployable=False,
                validation_error=str(err),
                source_to_dest={},
                dropped_files=[],
            )

        plugin = plugin_registry.find_plugin(game_name) if game_name else None
        simulated: list[tuple[str, str, bool]] = []
        deployable_count = 0

        for dest_path in plan.resulting_files:
            dest_pure = Path(dest_path)
            if plugin:
                strat = plugin.get_deployment_strategy(dest_pure)
                is_dep = not isinstance(strat, IgnoreStrategy)
            else:
                name_lower = dest_pure.name.lower()
                is_dep = not (
                    name_lower.endswith((".txt", ".md", ".pdf", ".url"))
                    or name_lower.startswith("readme")
                )

            if is_dep:
                deployable_count += 1

            simulated.append((dest_pure.name, dest_path, is_dep))

        return RecipePreviewSimulation(
            simulated_files=simulated,
            is_deployable=deployable_count > 0,
            validation_error=None,
            source_to_dest=dict(plan.source_to_dest),
            dropped_files=list(plan.dropped_files),
        )


def build_effective_mappings(
    discovered_categories: Mapping[str, Sequence[str]],
    category_selections: Mapping[str, str],
    category_targets: Mapping[str, str],
    folder_mappings: Mapping[str, str],
) -> dict[str, str]:
    """Assemble combined category and custom folder mappings from editor state."""
    final_mappings: dict[str, str] = {}
    for cat_name in discovered_categories:
        sel_opt = category_selections.get(cat_name)
        if sel_opt and sel_opt != "None":
            src_key = f"{cat_name}/{sel_opt}"
            tgt_val = category_targets.get(cat_name, "").strip().strip("/")
            final_mappings[src_key] = tgt_val

    for src_key, tgt_val in folder_mappings.items():
        final_mappings[src_key.strip().strip("/")] = tgt_val.strip().strip("/")
    return final_mappings


@dataclass(frozen=True)
class RecipeEditorScanResult:
    """Immutable result of background staging and archive inspection."""

    game_domain: str
    active_profile_id: str
    active_profile_name: str
    staging_dir: Path
    existing_recipe: StagingRecipe | None
    folder_mappings: dict[str, str]
    clean_unselected: bool
    is_profile_specific: bool
    root_variants: list[str]
    selected_root_variant: str
    all_staged_files: list[str]
    all_staged_dirs: list[str]
    discovered_categories: dict[str, list[str]]
    all_top_level_subdirs: tuple[str, ...]
    category_selections: dict[str, str]
    category_targets: dict[str, str]
    suggested_targets: list[str]
    subfolder_preferred_targets: frozenset[str] = frozenset()
    fomod_installs: list[FOMODFileInstall] | None = None


@dataclass(frozen=True)
class RecipePreviewSimulation:
    """Simulated deployment preview result computed from recipe editor state."""

    simulated_files: list[tuple[str, str, bool]]
    is_deployable: bool
    validation_error: str | None
    source_to_dest: dict[str, str]
    dropped_files: list[str]
