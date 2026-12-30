from __future__ import annotations

import logging
import re
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Any

from dunamodmanager.core import archive
from dunamodmanager.core.fomod import find_module_config
from dunamodmanager.core.models import ModSourceType
from dunamodmanager.core.models.recipe import RecipeType, StagingRecipe
from dunamodmanager.core.plugins.models import (
    ArchiveTransformCondition,
    ArchiveTransformRule,
    match_glob_pattern,
)
from dunamodmanager.core.utils.strings import parse_thunderstore_package_url

if TYPE_CHECKING:
    from dunamodmanager.core.db.manager import DatabaseManager
    from dunamodmanager.core.plugins.base import BaseGamePlugin

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _TransformMatch:
    rule_id: str
    rule_name: str | None
    recipe_type: RecipeType
    unwrapped_wrapper: str | None
    folder_mappings: dict[str, str]


DOC_EXTENSIONS = (".txt", ".md", ".pdf", ".url", ".htm", ".html")
METADATA_DIR_PREFIXES = (".dmm_", "__macosx", ".ds_store")

KNOWN_PROTECTED_ROOT_BINARIES = {
    "winhttp.dll",
    "doorstop_config.ini",
    "version.dll",
    "winmm.dll",
    "dinput8.dll",
    "dxgi.dll",
    "dwmapi.dll",
    "d3d9.dll",
    "d3d11.dll",
    "d3d12.dll",
    "opengl32.dll",
    "bink2w64.dll",
    "xinput1_3.dll",
}


def sanitize_path_token(raw: str, fallback: str = "mod") -> str:
    """Sanitize dynamic route tokens ({mod_uid}, {mod_title}) to safe path segments.

    Strips path separators, traversal sequences ('..'), illegal Windows/Linux characters,
    control characters, and trims whitespace and leading/trailing dots/spaces.
    """
    if not raw:
        return fallback
    # Remove directory traversal sequences first
    sanitized = re.sub(r"\.{2,}", "", raw)
    # Replace slashes and backslashes with underscores
    sanitized = sanitized.replace("/", "_").replace("\\", "_")
    # Remove control characters and illegal characters: <>:"|?* and 0x00-0x1F
    sanitized = re.sub(r'[\x00-\x1f<>:"|?*]', "", sanitized)
    # Collapse multiple underscores
    sanitized = re.sub(r"_+", "_", sanitized)
    # Collapse multiple whitespace
    sanitized = re.sub(r"\s+", " ", sanitized).strip()
    # Strip leading/trailing underscores, dots, or spaces
    sanitized = sanitized.strip("._ ")
    return sanitized if sanitized else fallback


@dataclass(frozen=True, slots=True)
class ArchiveTransformPreviewResult:
    """Read-only dry-run evaluation outcome for archive transforms."""

    matched_rule_id: str | None = None
    matched_rule_name: str | None = None
    unwrapped_wrapper: str | None = None
    folder_mappings: dict[str, str] = field(default_factory=dict)
    skipped_reason: str | None = None
    evaluated_files: int = 0

    @property
    def matched(self) -> bool:
        return self.matched_rule_id is not None


class ArchiveTransformEngine:
    """Evaluates extracted mod staging directories against declarative game.yaml transform rules."""

    def __init__(self, db: DatabaseManager | None = None) -> None:
        self.db = db

    def preview_transforms(
        self,
        staging_dir: Path,
        plugin: BaseGamePlugin,
        *,
        rules_override: Sequence[ArchiveTransformRule] | None = None,
        archive_path: Path | None = None,
        mod_uid: str = "",
        mod_title: str = "",
        file_name: str = "",
    ) -> ArchiveTransformPreviewResult:
        """Perform a read-only dry run of archive transforms on a directory or pristine archive."""
        if archive_path is not None and archive_path.is_file():
            with tempfile.TemporaryDirectory(prefix="dmm-transform-preview-") as tmp_str:
                tmp_dir = Path(tmp_str)
                archive.extract_archive(archive_path, tmp_dir)
                return self._preview_directory(
                    tmp_dir,
                    plugin,
                    rules_override=rules_override,
                    mod_uid=mod_uid,
                    mod_title=mod_title or staging_dir.name,
                    file_name=file_name or archive_path.name,
                )

        return self._preview_directory(
            staging_dir,
            plugin,
            rules_override=rules_override,
            mod_uid=mod_uid,
            mod_title=mod_title,
            file_name=file_name,
        )

    def _preview_directory(
        self,
        staging_dir: Path,
        plugin: BaseGamePlugin,
        *,
        rules_override: Sequence[ArchiveTransformRule] | None = None,
        mod_uid: str = "",
        mod_title: str = "",
        file_name: str = "",
    ) -> ArchiveTransformPreviewResult:
        if not staging_dir.exists() or not staging_dir.is_dir():
            return ArchiveTransformPreviewResult(skipped_reason="missing_dir")

        evaluated_files = 0
        for _root, dirs, files in staging_dir.walk():
            dirs[:] = [
                d for d in dirs if not any(d.lower().startswith(p) for p in METADATA_DIR_PREFIXES)
            ]
            for fname in files:
                if not any(fname.lower().startswith(p) for p in METADATA_DIR_PREFIXES):
                    evaluated_files += 1

        if self._is_fomod(staging_dir):
            return ArchiveTransformPreviewResult(
                skipped_reason="fomod",
                evaluated_files=evaluated_files,
            )

        raw_rules = (
            list(rules_override)
            if rules_override is not None
            else list(getattr(plugin, "archive_transforms", []))
        )
        active_rules = [r for r in raw_rules if getattr(r, "enabled", True)]

        match = self._match_transform(
            staging_dir,
            plugin,
            active_rules,
            mod_uid=mod_uid or "preview",
            mod_title=mod_title or staging_dir.name,
            file_name=file_name,
        )
        if match is None:
            return ArchiveTransformPreviewResult(
                skipped_reason="no_match",
                evaluated_files=evaluated_files,
            )

        return ArchiveTransformPreviewResult(
            matched_rule_id=match.rule_id,
            matched_rule_name=match.rule_name,
            unwrapped_wrapper=match.unwrapped_wrapper,
            folder_mappings=match.folder_mappings,
            evaluated_files=evaluated_files,
        )

    def _match_transform(
        self,
        staging_dir: Path,
        plugin: BaseGamePlugin,
        rules: list[Any],
        *,
        mod_uid: str,
        mod_title: str,
        file_name: str,
    ) -> _TransformMatch | None:
        """Evaluate the 3-stage transform-matching cascade shared by preview and execution."""
        wrapper = self._detect_single_wrapper_folder(staging_dir, plugin)

        # Stage 1: Single wrapper folder enclosing canonical game roots
        if wrapper:
            inner_dir = staging_dir / wrapper
            if self._wraps_canonical_roots(inner_dir, plugin):
                inner_rule_matched = any(
                    self._matches_condition(inner_dir, rule.when) for rule in rules
                )
                if not inner_rule_matched:
                    # A named mod folder may itself contain a canonical directory
                    # (for example bin/). Its explicit route takes precedence over
                    # treating it as a disposable archive wrapper.
                    for rule in rules:
                        if not self._matches_condition(staging_dir, rule.when):
                            continue
                        mappings = self._compile_folder_mappings(
                            staging_dir,
                            staging_dir,
                            rule,
                            plugin,
                            mod_uid,
                            mod_title,
                            file_name,
                        )
                        if wrapper in mappings:
                            return _TransformMatch(
                                rule_id=rule.id,
                                rule_name=rule.name or rule.id,
                                recipe_type=RecipeType.FOLDER_MAP,
                                unwrapped_wrapper=None,
                                folder_mappings=mappings,
                            )
                    canonical_root_map = self._get_canonical_root_map(plugin)
                    case_mappings: dict[str, str] = {}
                    for item in sorted(inner_dir.iterdir()):
                        if not item.is_dir():
                            continue
                        canonical_name = canonical_root_map.get(item.name.lower())
                        if (
                            canonical_name
                            and item.name != canonical_name
                            and not (inner_dir / canonical_name).exists()
                        ):
                            case_mappings[item.name] = canonical_name
                    if case_mappings:
                        return _TransformMatch(
                            rule_id="unwrap_single_folder",
                            rule_name=None,
                            recipe_type=RecipeType.HYBRID,
                            unwrapped_wrapper=wrapper,
                            folder_mappings=case_mappings,
                        )
                    return _TransformMatch(
                        rule_id="unwrap_single_folder",
                        rule_name=None,
                        recipe_type=RecipeType.FILE_FILTER,
                        unwrapped_wrapper=wrapper,
                        folder_mappings={},
                    )

        # Stage 2: Root-level transform rules
        for rule in rules:
            if self._matches_condition(staging_dir, rule.when):
                mappings = self._compile_folder_mappings(
                    eval_root=staging_dir,
                    staging_dir=staging_dir,
                    rule=rule,
                    plugin=plugin,
                    mod_uid=mod_uid,
                    mod_title=mod_title,
                    file_name=file_name,
                )
                if mappings:
                    return _TransformMatch(
                        rule_id=rule.id,
                        rule_name=rule.name or rule.id,
                        recipe_type=RecipeType.FOLDER_MAP,
                        unwrapped_wrapper=None,
                        folder_mappings=mappings,
                    )

        # Stage 3: Transform rules inside a candidate single-wrapper folder
        if wrapper:
            inner_dir = staging_dir / wrapper
            for rule in rules:
                if not rule.unwrap_single_folder:
                    continue
                if self._matches_condition(inner_dir, rule.when):
                    mappings = self._compile_folder_mappings(
                        eval_root=inner_dir,
                        staging_dir=staging_dir,
                        rule=rule,
                        plugin=plugin,
                        mod_uid=mod_uid,
                        mod_title=mod_title,
                        file_name=file_name,
                    )
                    if mappings:
                        return _TransformMatch(
                            rule_id=rule.id,
                            rule_name=rule.name or rule.id,
                            recipe_type=RecipeType.HYBRID,
                            unwrapped_wrapper=wrapper,
                            folder_mappings=mappings,
                        )

        return None

    def evaluate_transforms(
        self,
        staging_dir: Path,
        plugin: BaseGamePlugin,
        mod_uid: str,
        mod_title: str,
        file_name: str = "",
        *,
        installed_fomod: bool = False,
    ) -> StagingRecipe | None:
        """Inspects staging_dir against plugin.archive_transforms and single-wrapper heuristics.

        Returns a concrete StagingRecipe with auto_transform_id populated, or None if the archive
        is already canonical, is a FOMOD installer, or matches no rules.
        """
        if not staging_dir.exists():
            return None

        # Pre-evaluation immunity guard 1: FOMOD installer archives
        if self._is_fomod(staging_dir, include_cached=not installed_fomod):
            logger.debug(
                "Skipping archive transforms for mod %s: FOMOD installer detected", mod_uid
            )
            return None

        raw_rules = getattr(plugin, "archive_transforms", [])
        rules = [r for r in raw_rules if getattr(r, "enabled", True)]
        variant_key = StagingRecipe.make_variant_key(mod_title, file_name)

        match = self._match_transform(
            staging_dir,
            plugin,
            rules,
            mod_uid=mod_uid,
            mod_title=mod_title,
            file_name=file_name,
        )
        if match is None:
            return None

        if match.recipe_type == RecipeType.FILE_FILTER:
            logger.debug(
                "Mod %s has wrapper '%s' over canonical roots; unwrapping",
                mod_uid,
                match.unwrapped_wrapper,
            )
            return StagingRecipe(
                game_id=plugin.domain_name,
                mod_uid=mod_uid,
                variant_key=variant_key,
                recipe_type=RecipeType.FILE_FILTER,
                root_subfolder=match.unwrapped_wrapper,
                auto_transform_id=match.rule_id,
                source_archive_name=file_name or None,
            )

        if match.recipe_type == RecipeType.FOLDER_MAP:
            logger.info(
                "Matched archive transform rule '%s' for mod %s (%d mappings compiled)",
                match.rule_id,
                mod_uid,
                len(match.folder_mappings),
            )
            return StagingRecipe(
                game_id=plugin.domain_name,
                mod_uid=mod_uid,
                variant_key=variant_key,
                recipe_type=RecipeType.FOLDER_MAP,
                folder_mappings=match.folder_mappings,
                auto_transform_id=match.rule_id,
                source_archive_name=file_name or None,
            )

        logger.info(
            "Matched rule '%s' in wrapper '%s' for mod %s (%d mappings)",
            match.rule_id,
            match.unwrapped_wrapper,
            mod_uid,
            len(match.folder_mappings),
        )
        return StagingRecipe(
            game_id=plugin.domain_name,
            mod_uid=mod_uid,
            variant_key=variant_key,
            recipe_type=RecipeType.HYBRID,
            root_subfolder=match.unwrapped_wrapper,
            folder_mappings=match.folder_mappings,
            auto_transform_id=match.rule_id,
            source_archive_name=file_name or None,
        )

    def _is_fomod(self, staging_dir: Path, *, include_cached: bool = True) -> bool:
        """Check if staging directory contains a FOMOD installer."""
        try:
            config_path = find_module_config(staging_dir)
            if config_path is not None and (
                include_cached or config_path.parent.name.casefold() != ".dmm_fomod"
            ):
                return True
        except Exception as err:
            logger.debug(
                "Failed searching for module config in %s, falling back to directory check: %s",
                staging_dir,
                err,
            )
        for item in staging_dir.iterdir():
            if item.is_dir() and item.name.lower() == "fomod":
                return True
        return False

    def _get_explicitly_ignored_root_files(self, plugin: BaseGamePlugin) -> set[str]:
        """Return exact root filenames explicitly ignored by plugin deployment rules."""
        ignored: set[str] = set()
        for rule in getattr(plugin, "deployment_rules", []):
            if getattr(rule, "strategy", None) != "ignore":
                continue
            pattern = str(getattr(rule, "pattern", "")).strip()
            if not pattern or "/" in pattern or "\\" in pattern:
                continue
            if any(ch in pattern for ch in "*?[]"):
                continue
            ignored.add(pattern.lower())
        return ignored

    def _detect_single_wrapper_folder(
        self, staging_dir: Path, plugin: BaseGamePlugin
    ) -> str | None:
        """Detect if staging_dir contains one directory and only doc/ignored metadata files."""
        dirs: list[Path] = []
        non_doc_files: list[Path] = []
        ignored_root_files = self._get_explicitly_ignored_root_files(plugin)

        for item in staging_dir.iterdir():
            name_lower = item.name.lower()
            if any(name_lower.startswith(p) for p in METADATA_DIR_PREFIXES):
                continue
            if item.is_dir():
                dirs.append(item)
            elif item.is_file():
                if not name_lower.endswith(DOC_EXTENSIONS) and name_lower not in ignored_root_files:
                    non_doc_files.append(item)

        if len(dirs) != 1 or len(non_doc_files) > 0:
            return None

        wrapper_dir = dirs[0]
        wrapper_name = wrapper_dir.name

        # Verify W is not a canonical root already recognized by the plugin
        canonical_roots = self._get_canonical_roots(plugin)
        if wrapper_name.lower() in canonical_roots:
            return None

        return wrapper_name

    def _get_canonical_root_map(self, plugin: BaseGamePlugin) -> dict[str, str]:
        """Map lowercased top-level canonical folder names to their declared casing."""
        roots: dict[str, str] = {}
        for r in getattr(plugin, "deployment_rules", []):
            if r.strategy == "ignore":
                continue
            parts = PurePath(r.pattern).parts
            if parts and not parts[0].startswith(("*", ".")):
                roots.setdefault(parts[0].lower(), parts[0])
        for custom_folder in getattr(plugin, "allowed_custom_folders", []):
            roots.setdefault(custom_folder.lower(), custom_folder)
        return roots

    def _get_canonical_roots(self, plugin: BaseGamePlugin) -> set[str]:
        """Extract set of top-level canonical folder names for the game plugin."""
        roots = set(self._get_canonical_root_map(plugin))
        for r in getattr(plugin, "deployment_rules", []):
            if r.pattern == "**" and r.strategy == "ignore":
                continue
            parts = PurePath(r.pattern).parts
            if parts and not parts[0].startswith(("*", ".")):
                roots.add(parts[0].lower())
        return roots

    def _is_canonical_root_file(
        self, filename: str, wrapper_name: str, plugin: BaseGamePlugin
    ) -> bool:
        """Check if a file directly inside a wrapper matches a root-only canonical rule."""
        if any(filename.lower().startswith(p) for p in METADATA_DIR_PREFIXES):
            return False
        inner_rule = plugin.get_deployment_rule(Path(filename))
        if inner_rule is None or inner_rule.strategy == "ignore":
            return False
        pattern = inner_rule.pattern.strip()
        if "/" in pattern or "\\" in pattern or pattern in ("*", "**", "*.*"):
            return False
        # Preserve wrapper folders when the wrapped path already matches a non-ignore rule.
        outer_rule = plugin.get_deployment_rule(Path(wrapper_name) / filename)
        return outer_rule is None or outer_rule.strategy == "ignore"

    def _wraps_canonical_roots(self, inner_dir: Path, plugin: BaseGamePlugin) -> bool:
        """Check if inner_dir directly contains canonical game folders or root files."""
        if not inner_dir.exists() or not inner_dir.is_dir():
            return False
        canonical_roots = self._get_canonical_roots(plugin)
        wrapper_name = inner_dir.name
        for item in inner_dir.iterdir():
            if item.is_dir() and item.name.lower() in canonical_roots:
                return True
            if item.is_file() and self._is_canonical_root_file(item.name, wrapper_name, plugin):
                return True
        return False

    def _matches_condition(self, eval_root: Path, when: ArchiveTransformCondition) -> bool:
        """Evaluate when.has_any and when.missing_all against relative paths in eval_root."""
        if not when.has_any and not when.missing_all:
            return False

        all_rel_paths: list[str] = []
        for root, dirs, files in eval_root.walk():
            rel_root = root.relative_to(eval_root)
            dirs[:] = [
                d for d in dirs if not any(d.lower().startswith(p) for p in METADATA_DIR_PREFIXES)
            ]
            for d in dirs:
                all_rel_paths.append((rel_root / d).as_posix())
            for f in files:
                if any(f.lower().startswith(p) for p in METADATA_DIR_PREFIXES):
                    continue
                all_rel_paths.append((rel_root / f).as_posix())

        # missing_all guard: if any pattern matches any file/dir, condition fails
        for pattern in when.missing_all:
            for p in all_rel_paths:
                if match_glob_pattern(p, pattern):
                    return False

        # has_any trigger: at least one pattern must match
        if when.has_any:
            matched_any = False
            for pattern in when.has_any:
                if any(match_glob_pattern(p, pattern) for p in all_rel_paths):
                    matched_any = True
                    break
            if not matched_any:
                return False

        return True

    def _get_protected_binaries(self, plugin: BaseGamePlugin) -> set[str]:
        """Aggregate set of protected root binaries and proxy DLLs."""
        protected = set(KNOWN_PROTECTED_ROOT_BINARIES)
        for rule in getattr(plugin, "proxy_overrides", []):
            target = getattr(rule, "target_dll", "")
            if target:
                clean_target = target.lower().removesuffix(".dll")
                protected.add(f"{clean_target}.dll")
        for exe in getattr(plugin, "exe_names", []):
            protected.add(PurePath(exe).name.lower())
        return protected

    def _thunderstore_package_name(self, game_domain: str, mod_uid: str, file_name: str) -> str:
        """Resolve the case-sensitive Namespace-Name required by some loaders."""
        if self.db is not None:
            identity = self.db.identities.get(mod_uid)
            if (
                identity is not None
                and identity.game_domain == game_domain
                and identity.source == ModSourceType.THUNDERSTORE
            ):
                parsed = parse_thunderstore_package_url(identity.provider_mod_id)
                return f"{parsed[1]}-{parsed[2]}" if parsed else ""

        if not file_name.lower().endswith(".zip") or PurePath(file_name).name != file_name:
            return ""
        parsed = parse_thunderstore_package_url(file_name[:-4])
        return f"{parsed[1]}-{parsed[2]}" if parsed and parsed[3] else ""

    def _compile_folder_mappings(
        self,
        eval_root: Path,
        staging_dir: Path,
        rule: ArchiveTransformRule,
        plugin: BaseGamePlugin,
        mod_uid: str,
        mod_title: str,
        file_name: str,
    ) -> dict[str, str]:
        """Compile concrete relative path mappings inside eval_root according to rule routes."""
        clean_id = sanitize_path_token(str(mod_uid), fallback="1")
        clean_title = sanitize_path_token(mod_title, fallback=f"mod_{clean_id}")
        thunderstore_package = ""
        if any("{thunderstore_package}" in entry.to for entry in rule.route):
            thunderstore_package = self._thunderstore_package_name(
                plugin.domain_name, mod_uid, file_name
            )
        staging_root = staging_dir.resolve()
        protected = self._get_protected_binaries(plugin)

        claimed_paths: set[str] = set()
        folder_mappings: dict[str, str] = {}

        # Scan relative items in eval_root
        all_dirs: list[str] = []
        all_files: list[str] = []
        for root, dirs, files in eval_root.walk():
            rel_root = root.relative_to(eval_root)
            dirs[:] = [
                d
                for d in sorted(dirs)
                if not any(d.lower().startswith(p) for p in METADATA_DIR_PREFIXES)
            ]
            for d in dirs:
                all_dirs.append((rel_root / d).as_posix())
            for f in sorted(files):
                if any(f.lower().startswith(p) for p in METADATA_DIR_PREFIXES):
                    continue
                all_files.append((rel_root / f).as_posix())

        for route_entry in rule.route:
            if "{thunderstore_package}" in route_entry.to and not thunderstore_package:
                continue
            try:
                target_dir = (
                    route_entry.to.format(
                        mod_uid=clean_id,
                        mod_title=clean_title,
                        game_domain=plugin.domain_name,
                        thunderstore_package=thunderstore_package,
                    )
                    .strip()
                    .strip("/")
                )
            except (KeyError, ValueError, IndexError) as err:
                logger.debug(
                    "Failed to format route target template '%s', falling back to raw path: %s",
                    route_entry.to,
                    err,
                )
                target_dir = route_entry.to.strip().strip("/")

            # Path traversal guard
            target_path = (eval_root / target_dir).resolve()
            if not target_path.is_relative_to(staging_root):
                logger.warning("Path traversal detected in transform route target: %s", target_dir)
                continue

            # Case A: Prefix Replacement Route (e.g. "Content/Paks/~mods/**", "~mods/**")
            if route_entry.match.endswith("/**"):
                dir_pattern = route_entry.match[:-3].strip("/")
                for d_rel in list(all_dirs):
                    if d_rel in claimed_paths:
                        continue
                    if match_glob_pattern(d_rel, dir_pattern):
                        if any(match_glob_pattern(d_rel, exc) for exc in route_entry.exclude):
                            continue
                        folder_mappings[d_rel] = target_dir
                        claimed_paths.add(d_rel)
                        # Claim all subpaths
                        d_path = eval_root / d_rel
                        if d_path.exists():
                            for sub in d_path.rglob("*"):
                                claimed_paths.add(sub.relative_to(eval_root).as_posix())

            # Case B: Wildcard Top-Level Route ("*")
            elif route_entry.match == "*":
                for item in sorted(eval_root.iterdir()):
                    name = item.name
                    name_lower = name.lower()
                    if any(name_lower.startswith(p) for p in METADATA_DIR_PREFIXES):
                        continue
                    if name_lower == "fomod":
                        continue
                    if name_lower in protected or name_lower.endswith(".exe"):
                        continue
                    if any(match_glob_pattern(name, exc) for exc in route_entry.exclude):
                        continue
                    if name in claimed_paths:
                        continue

                    if item.is_file():
                        folder_mappings[name] = target_dir
                        claimed_paths.add(name)
                    elif item.is_dir():
                        folder_mappings[name] = (
                            name if target_dir in ("", ".") else f"{target_dir}/{name}"
                        )
                        claimed_paths.add(name)
                        for sub in item.rglob("*"):
                            claimed_paths.add(sub.relative_to(eval_root).as_posix())

            # Case C: Specific File/Directory Pattern (e.g. "*.pak", "*.archive", "meshes")
            else:
                pat = route_entry.match
                # Check matching files
                for f_rel in list(all_files):
                    if f_rel in claimed_paths:
                        continue
                    if match_glob_pattern(f_rel, pat):
                        if any(match_glob_pattern(f_rel, exc) for exc in route_entry.exclude):
                            continue
                        folder_mappings[f_rel] = target_dir
                        claimed_paths.add(f_rel)

                # Check matching directories
                for d_rel in list(all_dirs):
                    if d_rel in claimed_paths:
                        continue
                    if match_glob_pattern(d_rel, pat):
                        if any(match_glob_pattern(d_rel, exc) for exc in route_entry.exclude):
                            continue
                        dir_name = PurePath(d_rel).name
                        folder_mappings[d_rel] = (
                            dir_name if target_dir in ("", ".") else f"{target_dir}/{dir_name}"
                        )
                        claimed_paths.add(d_rel)
                        d_path = eval_root / d_rel
                        if d_path.exists():
                            for sub in d_path.rglob("*"):
                                claimed_paths.add(sub.relative_to(eval_root).as_posix())

        return folder_mappings
