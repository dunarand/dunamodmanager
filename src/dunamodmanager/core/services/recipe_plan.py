"""Core planning, validation, and simulation for staging recipe transformations."""

from __future__ import annotations

import fnmatch
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from dunamodmanager.core.fomod import (
    FOMODFileInstall,
    get_fomod_recipe_installs,
    parse_fomod,
    read_fomod_file_states,
)
from dunamodmanager.core.models.recipe import RecipeType, StagingRecipe
from dunamodmanager.core.utils.fs import is_manager_metadata_path

logger = logging.getLogger(__name__)

LITERAL_EXCLUSION_PREFIX = "literal:"


def encode_literal_exclusion(rel_path: str) -> str:
    """Encode an exact relative file path so it never behaves as a glob or basename rule."""
    if rel_path.startswith(LITERAL_EXCLUSION_PREFIX):
        inner = rel_path[len(LITERAL_EXCLUSION_PREFIX) :].replace("\\", "/").strip("/")
        return f"{LITERAL_EXCLUSION_PREFIX}{inner}"
    norm = rel_path.replace("\\", "/").strip("/")
    return f"{LITERAL_EXCLUSION_PREFIX}{norm}"


def decode_literal_exclusion(pattern: str) -> str | None:
    """Return the normalized literal relative path if pattern is literal-encoded, else None."""
    if not pattern.startswith(LITERAL_EXCLUSION_PREFIX):
        return None
    return pattern[len(LITERAL_EXCLUSION_PREFIX) :].replace("\\", "/").strip("/")


def matches_exclusion_pattern(rel_posix: str, pattern: str) -> bool:
    """Return True if a normalized relative POSIX path matches a literal or glob exclusion."""
    rel_norm = rel_posix.replace("\\", "/").strip("/")
    rel_lower = rel_norm.lower()
    literal_path = decode_literal_exclusion(pattern)
    if literal_path is not None:
        return rel_lower == literal_path.lower()
    pat_lower = pattern.replace("\\", "/").strip("/").lower()
    if not pat_lower:
        return False
    f_name = PurePosixPath(rel_norm).name.lower()
    return (
        fnmatch.fnmatch(rel_lower, pat_lower)
        or fnmatch.fnmatch(f_name, pat_lower)
        or rel_lower.startswith(f"{pat_lower}/")
    )


def matches_any_exclusion_pattern(rel_posix: str, patterns: Iterable[str]) -> bool:
    """Return True if rel_posix matches any exclusion entry."""
    return any(matches_exclusion_pattern(rel_posix, pattern) for pattern in patterns)


class RecipeValidationError(ValueError):
    """Base exception for recipe plan validation failures."""


class InvalidFolderMappingError(RecipeValidationError):
    """Raised when a folder mapping destination is invalid or nested within its source."""


class FolderMappingOverlapError(RecipeValidationError):
    """Raised when folder mappings contain overlapping sources or directed cycles."""


class FolderMappingCollisionError(RecipeValidationError):
    """Raised when multiple source paths collide onto the same output destination."""


@dataclass(frozen=True)
class PlannedTransformation:
    """Immutable result of recipe transformation planning."""

    resulting_files: list[str]
    source_to_dest: dict[str, str] = field(default_factory=dict)
    dropped_files: list[str] = field(default_factory=list)


def normalize_rel_path(path: str, strict: bool = True) -> str:
    """Normalize a relative path to POSIX style, rejecting traversal and absolute paths."""
    raw = path.replace("\\", "/").strip()
    if not raw:
        return ""
    if raw.startswith("/"):
        if strict:
            raise InvalidFolderMappingError(
                f"Absolute paths not permitted in recipe mappings: '{path}'"
            )
        return ""
    cleaned = raw.strip("/")
    if ".." in cleaned:
        for part in cleaned.split("/"):
            if part == "..":
                if strict:
                    raise InvalidFolderMappingError(
                        f"Path traversal not permitted in recipe mappings: '{path}'"
                    )
                return ""
    return cleaned


def validate_folder_mappings(
    folder_mappings: dict[str, str],
    staged_files: list[str] | None = None,
    strict: bool = False,
) -> None:
    """
    Validate folder and file mappings before mutation:
    - Path traversal prevention (Zip Slip safety)
    - Descendant target check (preventing destructive source -> source/nested overlap)
    - Overlapping source check (preventing parent/child source collisions)
    - Cycle check (preventing directed dependency loops A -> B -> A)
    - Destination collisions (preventing multiple files writing to same destination)
    """
    if not folder_mappings:
        return

    normalized_mappings: dict[str, str] = {}
    for src_raw, tgt_raw in folder_mappings.items():
        try:
            src_clean = normalize_rel_path(src_raw, strict=True)
            tgt_clean = normalize_rel_path(tgt_raw, strict=True)
        except InvalidFolderMappingError as err:
            if strict:
                raise
            logger.warning(
                "Skipping invalid folder mapping (%s): '%s' -> '%s'", err, src_raw, tgt_raw
            )
            continue

        if not src_clean:
            if strict:
                raise InvalidFolderMappingError(f"Source mapping path cannot be empty: '{src_raw}'")
            continue

        # Identity mappings are redundant no-ops
        if src_clean == tgt_clean:
            continue

        # Descendant check: target must not be inside source
        if tgt_clean.startswith(f"{src_clean}/"):
            raise InvalidFolderMappingError(
                f"Invalid folder mapping: destination '{tgt_raw}' is inside source '{src_raw}'"
            )

        normalized_mappings[src_clean] = tgt_clean

    cleaned_sources = list(normalized_mappings.keys())

    # Overlapping sources check: one source must not be a parent directory of another
    for i, s1 in enumerate(cleaned_sources):
        for s2 in cleaned_sources[i + 1 :]:
            if s2.startswith(f"{s1}/"):
                raise FolderMappingOverlapError(
                    f"Overlapping folder mapping sources: '{s1}' contains '{s2}'"
                )
            if s1.startswith(f"{s2}/"):
                raise FolderMappingOverlapError(
                    f"Overlapping folder mapping sources: '{s2}' contains '{s1}'"
                )

    # Cycle detection: detect directed cycles S1 -> T1, S2 -> T2 where T1 reaches S1
    for start_src in cleaned_sources:
        visited: set[str] = set()
        curr = start_src
        while curr in normalized_mappings:
            if curr in visited:
                raise FolderMappingOverlapError(f"Mapping cycle detected involving '{start_src}'")
            visited.add(curr)
            curr = normalized_mappings[curr]
            if curr == start_src:
                raise FolderMappingOverlapError(f"Mapping cycle detected involving '{start_src}'")

    # Destination collision check against simulated/staged files
    if staged_files is not None:
        dest_owners: dict[str, str] = {}
        dir_prefixes = _compile_dir_prefixes(normalized_mappings)
        existing_dirs = _collect_parent_dirs(staged_files)
        dir_targets = _collect_explicit_dir_targets(
            folder_mappings, normalized_mappings, existing_dirs=existing_dirs
        )
        for f in staged_files:
            f_norm = normalize_rel_path(f)
            if not f_norm or is_manager_metadata_path(f_norm):
                continue

            dest_path = _resolve_mapped_file_dest(
                f_norm,
                normalized_mappings,
                dir_prefixes=dir_prefixes,
                existing_dirs=existing_dirs,
                dir_targets=dir_targets,
            )
            if dest_path in dest_owners:
                other_f = dest_owners[dest_path]
                if other_f != f_norm:
                    raise FolderMappingCollisionError(
                        f"Destination collision detected: '{dest_path}' is targeted by "
                        f"both '{other_f}' and '{f_norm}'"
                    )
            dest_owners[dest_path] = f_norm


_FILE_EXTENSION_RE = re.compile(r"^\.[A-Za-z0-9_+-]{1,16}$")


def _is_plausible_file_extension(suffix: str) -> bool:
    """Return True if suffix looks like a file extension rather than a version or title token."""
    return bool(
        suffix and _FILE_EXTENSION_RE.fullmatch(suffix) and any(ch.isalpha() for ch in suffix)
    )


def _is_file_rename_target(
    file_norm: str,
    tgt: str,
    *,
    existing_dirs: set[str] | None = None,
    dir_targets: set[str] | None = None,
) -> bool:
    """Return True only when tgt is an unambiguous file-rename target for file_norm."""
    tgt_lower = tgt.lower()
    if existing_dirs is not None and tgt_lower in existing_dirs:
        return False
    if dir_targets is not None and tgt_lower in dir_targets:
        return False
    src_suffix = PurePosixPath(file_norm).suffix.lower()
    tgt_suffix = PurePosixPath(tgt).suffix.lower()
    return (
        bool(src_suffix) and tgt_suffix == src_suffix and _is_plausible_file_extension(tgt_suffix)
    )


def _collect_parent_dirs(files: Iterable[str]) -> set[str]:
    """Collect normalized lower-cased ancestor directory paths implied by a file list."""
    dirs: set[str] = set()
    for f in files:
        f_norm = normalize_rel_path(f, strict=False)
        if not f_norm or is_manager_metadata_path(f_norm):
            continue
        parent = PurePosixPath(f_norm).parent
        while str(parent) not in ("", "."):
            dirs.add(parent.as_posix().lower())
            parent = parent.parent
    return dirs


def _collect_explicit_dir_targets(
    raw_mappings: dict[str, str],
    normalized_mappings: dict[str, str],
    *,
    existing_dirs: set[str] | None = None,
) -> set[str]:
    """Identify normalized mapping targets that must be treated as directories.

    A target is treated as a directory when:
    - Its raw mapping value ends with a path separator ('/' or '\\').
    - It is an ancestor directory of another mapping's target.
    - Another mapping routes a source into it as a directory rather than a file rename.
    """
    dir_targets: set[str] = set()

    for src_raw, tgt_raw in raw_mappings.items():
        if tgt_raw.strip().endswith(("/", "\\")):
            try:
                src_clean = normalize_rel_path(src_raw, strict=True)
                tgt_clean = normalize_rel_path(tgt_raw, strict=True)
            except InvalidFolderMappingError:
                continue
            if src_clean in normalized_mappings and tgt_clean:
                dir_targets.add(tgt_clean.lower())

    all_targets_lower = [t.lower() for t in normalized_mappings.values() if t not in ("", ".")]
    for tgt_lower in all_targets_lower:
        prefix = f"{tgt_lower}/"
        if any(other.startswith(prefix) for other in all_targets_lower):
            dir_targets.add(tgt_lower)

    for src_clean, tgt_clean in normalized_mappings.items():
        if tgt_clean in ("", "."):
            continue
        tgt_lower = tgt_clean.lower()
        if tgt_lower in dir_targets:
            continue
        if not _is_file_rename_target(
            src_clean, tgt_clean, existing_dirs=existing_dirs, dir_targets=dir_targets
        ):
            dir_targets.add(tgt_lower)

    return dir_targets


def _compile_dir_prefixes(mappings: dict[str, str]) -> list[tuple[str, int, str]]:
    """Precompile directory prefix tuples for linear-time mapping lookups."""
    return [(f"{src_dir}/", len(src_dir) + 1, tgt_dir) for src_dir, tgt_dir in mappings.items()]


def _resolve_mapped_file_dest(
    file_norm: str,
    mappings: dict[str, str],
    *,
    dir_prefixes: list[tuple[str, int, str]] | None = None,
    existing_dirs: set[str] | None = None,
    dir_targets: set[str] | None = None,
) -> str:
    """Resolve destination relative POSIX path for a single file according to mappings."""
    # 1. Exact file match
    if file_norm in mappings:
        tgt = mappings[file_norm]
        if tgt in ("", "."):
            return PurePosixPath(file_norm).name
        if _is_file_rename_target(
            file_norm, tgt, existing_dirs=existing_dirs, dir_targets=dir_targets
        ):
            return tgt
        return f"{tgt}/{PurePosixPath(file_norm).name}"

    # 2. Directory prefix match
    prefixes = dir_prefixes if dir_prefixes is not None else _compile_dir_prefixes(mappings)
    for prefix, prefix_len, tgt_dir in prefixes:
        if file_norm.startswith(prefix):
            sub_rel = file_norm[prefix_len:]
            if tgt_dir not in ("", "."):
                return f"{tgt_dir}/{sub_rel}"
            return sub_rel

    return file_norm


def build_transformation_plan(
    files: list[str],
    recipe: StagingRecipe,
    staging_dir: Path | None = None,
    *,
    fomod_installs: list[FOMODFileInstall] | None = None,
) -> PlannedTransformation:
    """
    Compute unified transformation plan shared by GUI preview and backend execution:
    1. Root variant elevation: extracts descendants of root_subfolder, discarding outside files.
    2. Folder mappings: applies mappings, rejecting cycles, descendants, and collisions.
    3. FOMOD installation: applies selected options and conditional files if applicable.
    4. Exclusions: strips files matching excluded_patterns.
    """
    clean_files: list[str] = []
    for f in files:
        fn = normalize_rel_path(f)
        if not fn or is_manager_metadata_path(fn):
            continue
        clean_files.append(fn)

    clean_files.sort()

    source_to_dest: dict[str, str] = {}
    dropped_files: list[str] = []

    # Step 1: Root Elevation
    active_files: list[str] = []
    if recipe.root_subfolder:
        root_norm = normalize_rel_path(recipe.root_subfolder)
        root_prefix = f"{root_norm}/"
        for f in clean_files:
            if f.startswith(root_prefix):
                elevated = f[len(root_prefix) :]
                active_files.append(elevated)
                source_to_dest[f] = elevated
            else:
                dropped_files.append(f)
    else:
        active_files = list(clean_files)
        for f in clean_files:
            source_to_dest[f] = f

    # Step 2: Folder Mappings (Overlap & Collision Protection)
    if recipe.folder_mappings:
        validate_folder_mappings(recipe.folder_mappings, staged_files=None, strict=False)
        exact_mappings: dict[str, str] = {}
        for src_raw, tgt_raw in recipe.folder_mappings.items():
            try:
                src_clean = normalize_rel_path(src_raw, strict=True)
                tgt_clean = normalize_rel_path(tgt_raw, strict=True)
            except InvalidFolderMappingError:
                continue
            if src_clean and src_clean != tgt_clean:
                exact_mappings[src_clean] = tgt_clean

        dir_prefixes = _compile_dir_prefixes(exact_mappings)
        existing_dirs = _collect_parent_dirs(active_files)
        dir_targets = _collect_explicit_dir_targets(
            recipe.folder_mappings, exact_mappings, existing_dirs=existing_dirs
        )
        current_to_origs: dict[str, list[str]] = {}
        for orig, current in source_to_dest.items():
            current_to_origs.setdefault(current, []).append(orig)

        mapped_active: list[str] = []
        dest_tracker: dict[str, str] = {}
        for f in active_files:
            dest = _resolve_mapped_file_dest(
                f,
                exact_mappings,
                dir_prefixes=dir_prefixes,
                existing_dirs=existing_dirs,
                dir_targets=dir_targets,
            )
            if dest in dest_tracker:
                other_f = dest_tracker[dest]
                if other_f != f:
                    raise FolderMappingCollisionError(
                        f"Destination collision detected: '{dest}' is targeted by "
                        f"both '{other_f}' and '{f}'"
                    )
            dest_tracker[dest] = f
            mapped_active.append(dest)
            for orig in current_to_origs.get(f, ()):
                source_to_dest[orig] = dest

        active_files = mapped_active

    # Step 3: FOMOD Installation (if applicable)
    if recipe.recipe_type in (RecipeType.FOMOD, RecipeType.HYBRID) and (
        recipe.fomod_selections is not None or recipe.fomod_group_selections is not None
    ):
        try:
            if fomod_installs is None and staging_dir is not None:
                fomod_config = parse_fomod(staging_dir)
                if fomod_config:
                    fomod_installs = get_fomod_recipe_installs(
                        fomod_config,
                        recipe.fomod_selections or {},
                        recipe.fomod_flags,
                        read_fomod_file_states(fomod_config, recipe.game_id),
                        group_selections=recipe.fomod_group_selections,
                    )
            if fomod_installs is not None:
                fomod_output_files: list[str] = []
                for item in fomod_installs:
                    src_clean = normalize_rel_path(item.source).lower()
                    dest_clean = normalize_rel_path(item.destination)
                    for f in active_files:
                        if f.lower() == src_clean:
                            fomod_output_files.append(dest_clean)
                        elif f.lower().startswith(f"{src_clean}/"):
                            sub = f[len(src_clean) + 1 :]
                            fomod_dest = f"{dest_clean}/{sub}" if dest_clean else sub
                            fomod_output_files.append(fomod_dest)
                active_files = sorted(set(fomod_output_files))
        except Exception as e:
            logger.debug("FOMOD simulation skipped or encountered error: %s", e)

    # Step 4: Exclusions
    final_files: list[str] = []
    if recipe.excluded_patterns:
        for f in active_files:
            if matches_any_exclusion_pattern(f, recipe.excluded_patterns):
                dropped_files.append(f)
            else:
                final_files.append(f)
    else:
        final_files = active_files

    return PlannedTransformation(
        resulting_files=sorted(final_files),
        source_to_dest=source_to_dest,
        dropped_files=sorted(dropped_files),
    )
