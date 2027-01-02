"""Conflict analysis and deployment health service.

Detects physical file collisions, mutually exclusive variants, and load-orderable paths,
resolves dominance hierarchies via mod_overwrites DAG, and prevents false-positive repair loops.
"""

from __future__ import annotations

import logging
import os
import threading
import uuid
import weakref
from collections import defaultdict
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path, PurePosixPath
from types import TracebackType
from typing import Any, Self

from dunamodmanager.core.db.repositories.overwrite_repo import OverwriteAncestry
from dunamodmanager.core.deployment_lock import hold_deployment_lock
from dunamodmanager.core.events import DeployOrderUpdated, ProfileActivated, event_bus
from dunamodmanager.core.models.enums import DeployOrderTier, ModStatus
from dunamodmanager.core.models.mod_component import ModComponent
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentManifest
from dunamodmanager.core.services import relink_transaction
from dunamodmanager.core.utils.fs import compute_file_sha256

logger = logging.getLogger(__name__)


class CollisionType(StrEnum):
    PHYSICAL = "physical"  # Exclusive file path collision (.reds, .lua, .yaml, etc.)
    LOAD_ORDER = "load_order"  # Orderable archive path (.archive) coexisting via prefixes
    VARIANT = "variant"  # Mutually exclusive options of the SAME mod enabled simultaneously

    # Strategy / Domain aliases
    PATH_OVERWRITE = "physical"
    DEPLOY_ORDER = "load_order"


@dataclass(slots=True)
class FileCollision:
    rel_path: str
    collision_type: CollisionType
    competing_selectors: list[str]  # Parent UUIDs or explicit component selection keys
    competing_titles: dict[str, str]  # selection key -> title
    winning_selector: str | None
    is_resolved: bool
    source_folders: list[str] = field(default_factory=list)  # For variant collisions
    target_root: str = "game_root"


@dataclass(slots=True)
class DeploymentHealthReport:
    game_id: str
    profile_id: str
    physical_collisions: list[FileCollision]
    variant_collisions: list[FileCollision]
    order_collisions: list[FileCollision]
    checksum_mismatches: list[dict[str, Any]]
    missing_links: list[dict[str, Any]]
    is_healthy: bool

    @property
    def unresolved_physical_count(self) -> int:
        """Count of physical collisions without an overwrite winner."""
        return sum(1 for c in self.physical_collisions if not c.is_resolved)

    @property
    def unresolved_variant_count(self) -> int:
        """Count of variant collisions without an overwrite winner."""
        return sum(1 for c in self.variant_collisions if not c.is_resolved)

    @property
    def unresolved_order_count(self) -> int:
        """Count of order collisions without distinct order resolution."""
        return sum(1 for c in self.order_collisions if not c.is_resolved)

    @property
    def unresolved_conflicts_count(self) -> int:
        """Total count of unresolved collisions across physical, variant, and load order."""
        return (
            self.unresolved_physical_count
            + self.unresolved_variant_count
            + self.unresolved_order_count
        )

    @property
    def unresolved_collisions(self) -> list[FileCollision]:
        """All unresolved collisions across physical, variant, and load order."""
        return (
            [c for c in self.physical_collisions if not c.is_resolved]
            + [c for c in self.variant_collisions if not c.is_resolved]
            + [c for c in self.order_collisions if not c.is_resolved]
        )

    @property
    def unresolved_mods_map(self) -> dict[str, list[str]]:
        """Map mod_uid (as string) to its list of unresolved colliding relative paths."""
        mapping: dict[str, list[str]] = defaultdict(list)
        for col in self.unresolved_collisions:
            for mid in col.competing_selectors:
                mapping[str(mid)].append(col.rel_path)
        return dict(mapping)

    def get_unresolved_findings(self) -> list[str]:
        """Generate standardized finding messages for all unresolved collisions."""
        findings: list[str] = []
        for col in self.physical_collisions:
            if not col.is_resolved:
                titles = [col.competing_titles.get(mid, mid) for mid in col.competing_selectors]
                vs_text = " vs. ".join(f"'{t}'" for t in titles)
                findings.append(f"File collision at '{col.rel_path}' between {vs_text}.")

        for var in self.variant_collisions:
            if not var.is_resolved:
                mid = var.competing_selectors[0] if var.competing_selectors else ""
                title = var.competing_titles.get(mid, mid)
                findings.append(
                    f"Multiple variants enabled for '{title}' (colliding at '{var.rel_path}')."
                )

        for col in self.order_collisions:
            if not col.is_resolved:
                titles = [col.competing_titles.get(mid, mid) for mid in col.competing_selectors]
                vs_text = " vs. ".join(f"'{t}'" for t in titles)
                findings.append(f"Load order collision at '{col.rel_path}' between {vs_text}.")

        return findings


def make_component_key(mod_uid: str, source_folder: str | None = None) -> str:
    """Encode a transient selection key, keeping its parent UUID independently available."""
    return ModComponent(mod_uid, source_folder or "").key


def parse_component_key(comp_key: str) -> tuple[str, str | None]:
    selector = ModComponent.from_key(comp_key)
    return selector.mod_uid, selector.source_folder or None


@dataclass(slots=True)
class _ProviderIndex:
    paths: dict[str, list[dict[str, Any]]]
    path_versions: dict[Path, tuple[int, int, int, int, int] | None]
    dir_paths: dict[Path, set[str]] = field(default_factory=dict)
    dir_version_paths: dict[Path, list[Path]] = field(default_factory=dict)


@dataclass(slots=True)
class _SiblingManifestIndex:
    staging_parent: Path
    parent_version: tuple[int, int, int, int, int] | None
    by_rel: dict[str, list[tuple[Path, Path, Path | None, Any]]]
    dir_rels: dict[Path, set[str]] = field(default_factory=dict)
    dirty_dirs: dict[Path, Path] = field(default_factory=dict)


@dataclass(slots=True)
class _ProviderRecord:
    mod_uid: str
    title: str
    staging_dir: Path
    file_path: Path
    sha256: str | None = None
    source_folder: str = ""
    source_rel_path: str | None = None

    @property
    def component_key(self) -> str:
        return make_component_key(self.mod_uid, self.source_folder)


class ConflictService:
    """Core domain service for conflict analysis and deployment health checks."""

    def __init__(
        self,
        db: Any,
        manager: Any | None = None,
    ) -> None:
        self._db = db
        self._manager = manager
        self._cache_lock = threading.RLock()
        self._providers_index_cache: dict[tuple[str, str], _ProviderIndex] = {}
        self._manifest_cache: dict[
            Path, tuple[tuple[int, int, int, int, int], DeploymentManifest]
        ] = {}
        self._active_profile_cache: dict[str, str] = {}
        self._retired_scope_counts: dict[str, int] = {}
        self._active_retired_staging_dirs: dict[str, set[Path]] = {}
        self._manifest_index_scope_depth: int = 0
        self._sibling_manifest_indices: dict[Path, _SiblingManifestIndex] = {}
        self._unsub_profile: Callable[[], None] | None = None
        bus = event_bus

        def _handler(evt: ProfileActivated) -> None:
            inst = weak_self()
            if inst is None:
                bus.unsubscribe(ProfileActivated, _handler)
            elif inst._unsub_profile is not None:
                inst._on_profile_activated(evt)

        def unsubscribe_dead_owner(_ref: weakref.ReferenceType[Self]) -> None:
            bus.unsubscribe(ProfileActivated, _handler)

        weak_self = weakref.ref(self, unsubscribe_dead_owner)

        self._unsub_profile = bus.subscribe(ProfileActivated, _handler)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        unsubscribe = self._unsub_profile
        self._unsub_profile = None
        if unsubscribe is not None:
            unsubscribe()

    def _domain(self, name: str) -> str:
        from dunamodmanager.core.parser import get_game_domain

        return get_game_domain(name)

    def _plugin(self, name: str) -> Any:
        from dunamodmanager.core.plugins.registry import plugin_registry

        return plugin_registry.find_plugin(name)

    def _staging_index(self, name: str) -> Any:
        from dunamodmanager.core.staging import build_staging_index

        return build_staging_index(name)

    def _staging_dir(self, name: str, uid: str, title: str, **kwargs: Any) -> Path:
        from dunamodmanager.core.staging import get_mod_staging_dir

        return get_mod_staging_dir(name, uid, title, **kwargs)

    def _on_profile_activated(self, evt: ProfileActivated) -> None:
        """Invalidate cached active profile and provider indices when profile changes."""
        with self._cache_lock:
            self._active_profile_cache.pop(evt.game_id, None)
            to_remove = [k for k in self._providers_index_cache if k[0] == evt.game_id]
            for k in to_remove:
                self._providers_index_cache.pop(k, None)

    def get_manifest(self, manifest_path: Path) -> DeploymentManifest | None:
        """Reuse parsed manifests while the on-disk version is unchanged."""
        version = self._provider_path_version(manifest_path)
        if version is None:
            with self._cache_lock:
                self._manifest_cache.pop(manifest_path, None)
            return None

        with self._cache_lock:
            cached = self._manifest_cache.get(manifest_path)
            if cached is not None and cached[0] == version:
                return cached[1]

        try:
            content = manifest_path.read_text(encoding="utf-8")
            manifest = DeploymentManifest.from_json(content)
            with self._cache_lock:
                self._manifest_cache[manifest_path] = (version, manifest)
            return manifest
        except Exception as e:
            logger.debug("Failed reading manifest in %s: %s", manifest_path, e)
            return None

    def get_manifest_strict(self, manifest_path: Path) -> DeploymentManifest | None:
        """Load a manifest strictly while reusing valid parsed entries for identical lstat identity.

        Always calls os.lstat live on every invocation, rejects symlinks and non-regular
        files, and never caches error results.
        """
        import stat

        from dunamodmanager.core.plugins.models import DeploymentManifestError

        try:
            st = os.lstat(manifest_path)
        except FileNotFoundError:
            with self._cache_lock:
                self._manifest_cache.pop(manifest_path, None)
            return None
        except OSError as err:
            with self._cache_lock:
                self._manifest_cache.pop(manifest_path, None)
            raise DeploymentManifestError(
                f"Deployment manifest '{manifest_path}' is unreadable: {err}"
            ) from err
        if stat.S_ISLNK(st.st_mode):
            with self._cache_lock:
                self._manifest_cache.pop(manifest_path, None)
            raise DeploymentManifestError(
                f"Deployment manifest '{manifest_path}' must not be a symlink"
            )
        if not stat.S_ISREG(st.st_mode):
            with self._cache_lock:
                self._manifest_cache.pop(manifest_path, None)
            raise DeploymentManifestError(
                f"Deployment manifest '{manifest_path}' must be a regular file"
            )

        version = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        with self._cache_lock:
            cached = self._manifest_cache.get(manifest_path)
            if cached is not None and cached[0] == version:
                return cached[1]

        manifest = DeploymentManifest.load_strict(manifest_path)
        if manifest is None:
            with self._cache_lock:
                self._manifest_cache.pop(manifest_path, None)
            return None
        with self._cache_lock:
            self._manifest_cache[manifest_path] = (version, manifest)
        return manifest

    def _remove_sibling_from_manifest_index_locked(
        self, index: _SiblingManifestIndex, sibling_resolved: Path
    ) -> None:
        rels = index.dir_rels.pop(sibling_resolved, None)
        if not rels:
            return
        for rel_fold in rels:
            entries = index.by_rel.get(rel_fold)
            if not entries:
                continue
            filtered = [entry for entry in entries if entry[1] != sibling_resolved]
            if filtered:
                index.by_rel[rel_fold] = filtered
            else:
                index.by_rel.pop(rel_fold, None)

    def _insert_sibling_manifest_locked(
        self,
        index: _SiblingManifestIndex,
        sibling: Path,
        sibling_resolved: Path,
        manifest: DeploymentManifest,
        resolved_roots: dict[str, Path | None],
    ) -> None:
        rels: set[str] = set()
        for rec in manifest.deployed_files:
            rel_fold = PurePosixPath(rec.rel_path).as_posix().casefold()
            raw_root: str | None = None
            if rec.physical_root:
                raw_root = rec.physical_root
            elif (rec.target_root or "game_root") == "game_root" and manifest.deployment_root:
                raw_root = manifest.deployment_root
            rec_phys: Path | None = None
            if raw_root is not None:
                if raw_root in resolved_roots:
                    rec_phys = resolved_roots[raw_root]
                else:
                    try:
                        rec_phys = Path(raw_root).resolve()
                    except OSError:
                        rec_phys = None
                    resolved_roots[raw_root] = rec_phys
            index.by_rel.setdefault(rel_fold, []).append((sibling, sibling_resolved, rec_phys, rec))
            rels.add(rel_fold)
        if rels:
            index.dir_rels[sibling_resolved] = rels

    def _build_sibling_manifest_index_locked(self, staging_parent: Path) -> _SiblingManifestIndex:
        parent_version = self._provider_path_version(staging_parent)
        index = _SiblingManifestIndex(
            staging_parent=staging_parent,
            parent_version=parent_version,
            by_rel={},
        )
        try:
            siblings = list(staging_parent.iterdir())
        except OSError as err:
            logger.debug("Failed scanning sibling staging dirs in %s: %s", staging_parent, err)
            return index

        resolved_roots: dict[str, Path | None] = {}
        for sibling in siblings:
            if sibling.is_symlink() or not sibling.is_dir():
                continue
            try:
                sibling_resolved = sibling.resolve()
            except OSError:
                continue
            sib_manifest_path = sibling / ".dmm_manifest.json"
            if not os.path.lexists(sib_manifest_path):
                continue
            sib_manifest = self.get_manifest(sib_manifest_path)
            if sib_manifest is None:
                continue
            self._insert_sibling_manifest_locked(
                index, sibling, sibling_resolved, sib_manifest, resolved_roots
            )
        return index

    @contextmanager
    def manifest_provider_index_scope(self) -> Generator[None, None, None]:
        """Cache on-disk sibling manifest lookups for the duration of a locked operation."""
        with self._cache_lock:
            self._manifest_index_scope_depth += 1
        try:
            yield
        finally:
            with self._cache_lock:
                self._manifest_index_scope_depth = max(0, self._manifest_index_scope_depth - 1)
                if self._manifest_index_scope_depth == 0:
                    self._sibling_manifest_indices.clear()

    def get_manifest_providers_for_path(
        self, staging_parent: Path, rel_path: str
    ) -> list[tuple[Path, Path, Path | None, Any]]:
        """Return indexed on-disk manifest records matching rel_path under staging_parent."""
        rel_fold = PurePosixPath(rel_path).as_posix().casefold()
        try:
            parent_key = staging_parent.resolve()
        except OSError:
            parent_key = staging_parent

        with self._cache_lock:
            index = self._sibling_manifest_indices.get(parent_key)
            current_parent_version = self._provider_path_version(staging_parent)
            if index is None or index.parent_version != current_parent_version:
                index = self._build_sibling_manifest_index_locked(staging_parent)
                if self._manifest_index_scope_depth > 0:
                    self._sibling_manifest_indices[parent_key] = index
            elif index.dirty_dirs:
                dirty_items = list(index.dirty_dirs.items())
                index.dirty_dirs.clear()
                resolved_roots: dict[str, Path | None] = {}
                for sibling_resolved, sibling_dir in dirty_items:
                    self._remove_sibling_from_manifest_index_locked(index, sibling_resolved)
                    if sibling_dir.is_symlink() or not sibling_dir.is_dir():
                        continue
                    sib_manifest_path = sibling_dir / ".dmm_manifest.json"
                    if not os.path.lexists(sib_manifest_path):
                        continue
                    sib_manifest = self.get_manifest(sib_manifest_path)
                    if sib_manifest is None:
                        continue
                    self._insert_sibling_manifest_locked(
                        index, sibling_dir, sibling_resolved, sib_manifest, resolved_roots
                    )
            return list(index.by_rel.get(rel_fold, ()))

    def cache_manifest(self, manifest_path: Path, manifest: DeploymentManifest) -> None:
        """Explicitly register a manifest in the cache (e.g. immediately after staging)."""
        import stat

        try:
            st = os.lstat(manifest_path)
        except OSError as err:
            logger.debug("Failed lstat for manifest cache path %s: %s", manifest_path, err)
            return
        if not stat.S_ISREG(st.st_mode):
            return
        version = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        with self._cache_lock:
            self._manifest_cache[manifest_path] = (version, manifest)
            if self._sibling_manifest_indices:
                sibling = manifest_path.parent
                try:
                    parent_key = sibling.parent.resolve()
                except OSError:
                    parent_key = sibling.parent
                index = self._sibling_manifest_indices.get(parent_key)
                if index is not None:
                    try:
                        sibling_resolved = sibling.resolve()
                    except OSError:
                        sibling_resolved = sibling
                    self._remove_sibling_from_manifest_index_locked(index, sibling_resolved)
                    index.dirty_dirs.pop(sibling_resolved, None)
                    self._insert_sibling_manifest_locked(
                        index, sibling, sibling_resolved, manifest, {}
                    )

    def invalidate_manifest(self, manifest_path: Path) -> None:
        """Evict a manifest from the cache."""
        with self._cache_lock:
            self._manifest_cache.pop(manifest_path, None)
            if self._sibling_manifest_indices:
                sibling = manifest_path.parent
                try:
                    parent_key = sibling.parent.resolve()
                except OSError:
                    parent_key = sibling.parent
                index = self._sibling_manifest_indices.get(parent_key)
                if index is not None:
                    try:
                        sibling_resolved = sibling.resolve()
                    except OSError:
                        sibling_resolved = sibling
                    self._remove_sibling_from_manifest_index_locked(index, sibling_resolved)
                    index.dirty_dirs[sibling_resolved] = sibling

    def evict_game_cache(self, game_name: str, *, clear_manifests: bool = True) -> None:
        """Evict cached provider indexes, profile markers, and manifests for one game."""
        from dunamodmanager.core.config import config

        def _safe_resolve(path: Path) -> Path:
            try:
                return path.resolve()
            except OSError:
                return path

        game_domain = self._domain(game_name)
        staging_roots: list[Path] = []
        deployment_root: Path | None = None
        if clear_manifests:
            cfg = getattr(self._manager, "config", None) or config
            raw_global = getattr(cfg, "staging_root", None)
            global_staging = (
                _safe_resolve(Path(raw_global)) if isinstance(raw_global, (Path, str)) else None
            )
            seen_staging_roots: set[Path] = set()

            def _add_staging_root(candidate: Path | str | None) -> None:
                if not isinstance(candidate, (Path, str)):
                    return
                resolved = _safe_resolve(Path(candidate))
                if global_staging is not None and resolved == global_staging:
                    return
                if resolved not in seen_staging_roots:
                    seen_staging_roots.add(resolved)
                    staging_roots.append(resolved)

            def _add_alias_dir(alias: Any) -> None:
                if (
                    global_staging is None
                    or not isinstance(alias, str)
                    or not alias
                    or alias in (".", "..")
                    or "/" in alias
                    or "\\" in alias
                    or "\x00" in alias
                ):
                    return
                alias_path = global_staging / alias
                if _safe_resolve(alias_path).is_relative_to(global_staging):
                    _add_staging_root(alias_path)

            for candidate_name in (game_name, game_domain):
                if not candidate_name:
                    continue
                try:
                    _add_staging_root(cfg.get_game_staging_dir(candidate_name, create=False))
                except (OSError, ValueError, RuntimeError) as err:
                    logger.debug("Could not resolve staging dir for %s: %s", candidate_name, err)
                _add_alias_dir(candidate_name)

            plugin = self._plugin(game_name)
            if plugin is not None:
                _add_staging_root(getattr(plugin, "staging_root", None))
                for attr in ("game_id", "display_name", "domain_name"):
                    _add_alias_dir(getattr(plugin, attr, None))
                raw_deploy = getattr(plugin, "deployment_root", None)
                if isinstance(raw_deploy, (Path, str)):
                    deployment_root = _safe_resolve(Path(raw_deploy))

        def _matches_staging_roots(path: Path) -> bool:
            resolved = _safe_resolve(path)
            return any(resolved.is_relative_to(root) for root in staging_roots)

        with self._cache_lock:
            self._active_profile_cache.pop(game_domain, None)
            to_remove = [k for k in self._providers_index_cache if k[0] == game_domain]
            for key in to_remove:
                self._providers_index_cache.pop(key, None)
            if not clear_manifests:
                return
            if not staging_roots and deployment_root is None:
                if self._manifest_index_scope_depth == 0:
                    self._manifest_cache.clear()
                    self._sibling_manifest_indices.clear()
                return
            stale_manifests: list[Path] = []
            stale_parent_dirs: set[Path] = set()
            for manifest_path, (_version, manifest) in self._manifest_cache.items():
                matches = bool(staging_roots) and _matches_staging_roots(manifest_path)
                if not matches and deployment_root is not None and manifest.deployment_root:
                    matches = _safe_resolve(Path(manifest.deployment_root)) == deployment_root
                if matches:
                    stale_manifests.append(manifest_path)
                    parent_dir = manifest_path.parent.parent
                    stale_parent_dirs.add(parent_dir)
                    stale_parent_dirs.add(_safe_resolve(parent_dir))
            for manifest_path in stale_manifests:
                self._manifest_cache.pop(manifest_path, None)
            if self._manifest_index_scope_depth == 0:
                stale_indices = [
                    parent_key
                    for parent_key in self._sibling_manifest_indices
                    if parent_key in stale_parent_dirs
                    or (bool(staging_roots) and _matches_staging_roots(parent_key))
                ]
                for parent_key in stale_indices:
                    self._sibling_manifest_indices.pop(parent_key, None)

    def clear_cache(self, clear_manifests: bool = False) -> None:
        """Clear cached provider indexes, and optionally cached manifests."""
        with self._cache_lock:
            self._providers_index_cache.clear()
            self._active_profile_cache.clear()
            if clear_manifests:
                self._manifest_cache.clear()
                self._sibling_manifest_indices.clear()

    @contextmanager
    def provider_retirement_scope(self, game_name: str) -> Generator[None, None, None]:
        """Keep retired staging providers excluded across cache rebuilds within a batch.

        The caller holds the game deployment lock and commits batch DB status updates
        before exiting this scope. Any provider retired via retire_staging_provider()
        stays excluded even if another mod fails and clears the provider index cache.
        """
        game_domain = self._domain(game_name)
        with self._cache_lock:
            self._retired_scope_counts[game_domain] = (
                self._retired_scope_counts.get(game_domain, 0) + 1
            )
            self._active_retired_staging_dirs.setdefault(game_domain, set())
        try:
            yield
        finally:
            with self._cache_lock:
                remaining = self._retired_scope_counts.get(game_domain, 1) - 1
                if remaining <= 0:
                    self._retired_scope_counts.pop(game_domain, None)
                    self._active_retired_staging_dirs.pop(game_domain, None)
                else:
                    self._retired_scope_counts[game_domain] = remaining

    def retire_staging_provider(self, game_name: str, staging_dir: Path) -> None:
        """Remove one retired component from an operation-owned provider index.

        The caller holds the deployment lock and has successfully disabled or unstaged
        this directory. Other variants of its parent UUID remain eligible providers.
        """
        game_domain = self._domain(game_name)
        with self._cache_lock:
            if game_domain in self._retired_scope_counts:
                self._active_retired_staging_dirs.setdefault(game_domain, set()).add(staging_dir)
            for (domain, _profile), index in self._providers_index_cache.items():
                if domain != game_domain:
                    continue
                affected_paths = index.dir_paths.pop(staging_dir, None)
                if affected_paths is not None:
                    for path in affected_paths:
                        providers = index.paths.get(path)
                        if providers is None:
                            continue
                        filtered = [p for p in providers if p["staging_dir"] != staging_dir]
                        if filtered:
                            index.paths[path] = filtered
                        else:
                            index.paths.pop(path, None)
                elif not index.dir_paths and index.paths:
                    # Fallback for any externally constructed index without reverse maps
                    remaining = {
                        path: [p for p in providers if p["staging_dir"] != staging_dir]
                        for path, providers in index.paths.items()
                    }
                    index.paths = {
                        path: providers for path, providers in remaining.items() if providers
                    }
                ver_paths = index.dir_version_paths.pop(staging_dir, None)
                if ver_paths is not None:
                    for vp in ver_paths:
                        index.path_versions.pop(vp, None)
                elif index.path_versions:
                    index.path_versions = {
                        path: version
                        for path, version in index.path_versions.items()
                        if not path.is_relative_to(staging_dir)
                    }
            self._manifest_cache.pop(staging_dir / ".dmm_manifest.json", None)
            if self._sibling_manifest_indices:
                try:
                    parent_key = staging_dir.parent.resolve()
                except OSError:
                    parent_key = staging_dir.parent
                index = self._sibling_manifest_indices.get(parent_key)
                if index is not None:
                    try:
                        sibling_resolved = staging_dir.resolve()
                    except OSError:
                        sibling_resolved = staging_dir
                    self._remove_sibling_from_manifest_index_locked(index, sibling_resolved)
                    index.dirty_dirs[sibling_resolved] = staging_dir

    @staticmethod
    def _provider_path_version(path: Path) -> tuple[int, int, int, int, int] | None:
        try:
            info = path.stat()
            return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
        except FileNotFoundError:
            return None
        except OSError as err:
            logger.debug("Failed stat for provider index path %s: %s", path, err)
            return None

    @contextmanager
    def track_provider_changes(self, game_name: str, mod_uid: str) -> Generator[None, None, None]:
        """Invalidate reused providers if a locked scan reconciles this parent's state.

        Scans may enable surviving variants or change their selected archives.
        On failure the operation owner must clear the cache instead.
        """
        game_domain = self._domain(game_name)
        with self._cache_lock:
            has_index = any(domain == game_domain for domain, _ in self._providers_index_cache)
            versions = {
                path: version
                for (domain, _), index in self._providers_index_cache.items()
                if domain == game_domain
                for path, version in index.path_versions.items()
            }
        if not has_index:
            yield
            return

        def state() -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
            with self._db.get_connection() as conn:
                files = conn.execute(
                    "SELECT file_name, status FROM local_files "
                    "WHERE game_id = ? AND mod_uid = ? ORDER BY file_name",
                    (game_domain, mod_uid),
                ).fetchall()
                selections = conn.execute(
                    "SELECT title, active_file_name FROM mod_user_options "
                    "WHERE game_id = ? AND mod_uid = ? ORDER BY title",
                    (game_domain, mod_uid),
                ).fetchall()
            return [tuple(row) for row in files], [tuple(row) for row in selections]

        before = state()
        yield
        if state() != before or any(
            self._provider_path_version(path) != version for path, version in versions.items()
        ):
            self.clear_cache(clear_manifests=True)

    @property
    def db(self) -> Any:
        return self._db

    @db.setter
    def db(self, val: Any) -> None:
        self._db = val

    @property
    def manager(self) -> Any | None:
        return self._manager

    def get_active_profile_id(self, game_name: str) -> str:
        """Resolve currently active profile_id for a game."""
        game_domain = self._domain(game_name)
        with self._cache_lock:
            cached = self._active_profile_cache.get(game_domain)
            if cached is not None:
                return cached

        active = self._db.profiles.ensure_default_profile(game_domain)
        prof_id = str(active["profile_id"]) if active and active["profile_id"] else "default"
        with self._cache_lock:
            self._active_profile_cache[game_domain] = prof_id
        return prof_id

    def resolve_winner(
        self,
        competing_mods: Sequence[str | dict[str, Any]],
        game_id: str,
        profile_id: str,
    ) -> str | None:
        """
        Evaluate mod_overwrites DAG for the profile to resolve the winning dominant mod.

        Returns winning mod_uid / component_key if a candidate transitively dominates
        all other competitors, or None if collision is unresolved.
        """
        candidate_ids: list[str] = []
        for m in competing_mods:
            if isinstance(m, dict):
                mid = str(m.get("mod_uid") or m.get("id") or "")
                folder = m.get("source_folder")
                key = make_component_key(mid, folder) if folder else mid
                if key:
                    candidate_ids.append(key)
            else:
                candidate_ids.append(str(m))

        if not candidate_ids:
            return None
        if len(candidate_ids) == 1:
            return candidate_ids[0]

        return self._db.overwrites.get_dominant_mod(game_id, profile_id, candidate_ids)

    def resolve_order_winner(
        self,
        competing_mods: Sequence[str | dict[str, Any]],
        game_id: str,
        profile_id: str,
    ) -> str | None:
        """
        Evaluate assigned deploy order indices to resolve the winning dominant mod for a
        LOAD_ORDER collision.

        Returns winning mod_uid / component_key if all competitors have distinct order indices,
        or None if collision is unresolved.
        """
        game_domain = self._domain(game_id)
        plugin = self._plugin(game_domain)
        if (
            not plugin
            or not plugin.deploy_order.enabled
            or not plugin.deploy_order.renames_deployed_files
        ):
            return None

        candidate_ids: list[str] = []
        for m in competing_mods:
            if isinstance(m, dict):
                mid = str(m.get("mod_uid") or m.get("id") or "")
                folder = m.get("source_folder")
                key = make_component_key(mid, folder) if folder else mid
                if key:
                    candidate_ids.append(key)
            else:
                candidate_ids.append(str(m))

        if not candidate_ids:
            return None
        if len(candidate_ids) == 1:
            return candidate_ids[0]

        order_map: dict[str, int | None] = {}
        for mid in candidate_ids:
            base_mid = mid.split("::", 1)[0]
            idx = self._db.deploy_order.get_mod_order_index(game_domain, profile_id, base_mid)
            order_map[mid] = idx

        if not all(idx is not None for idx in order_map.values()):
            return None
        if len(set(order_map.values())) != len(order_map):
            return None

        rule = plugin.deploy_order.rule
        if rule == "first_wins":
            return min(order_map, key=lambda m: order_map[m] or 0)
        return max(order_map, key=lambda m: order_map[m] or 0)

    def would_create_cycle(
        self,
        game_id: str,
        profile_id: str,
        dominant_mod_uid: str,
        subordinate_mod_uid: str,
    ) -> bool:
        """Check whether a selector dominance rule creates an overwrite cycle."""
        if hasattr(self._db, "overwrites") and hasattr(self._db.overwrites, "would_create_cycle"):
            return bool(
                self._db.overwrites.would_create_cycle(
                    game_id,
                    profile_id,
                    parse_component_key(dominant_mod_uid)[0],
                    parse_component_key(subordinate_mod_uid)[0],
                    dominant_component=parse_component_key(dominant_mod_uid)[1] or "",
                    subordinate_component=parse_component_key(subordinate_mod_uid)[1] or "",
                )
            )
        return False

    def is_path_superseded(
        self,
        game_domain: str,
        profile_id: str,
        mod_uid: str,
        rel_path: str,
        actual_deployed_path: Path | None = None,
        source_folder: str | None = None,
    ) -> bool:
        """
        Check if an altered deployed file is covered by an active dominant mod or component.

        Returns True if:
        1. There is an active mod or component dominating mod_uid / source_folder
           in the profile's overwrite DAG.
        2. That dominant mod or component stages `rel_path`.
        3. If `actual_deployed_path` is given, it matches the dominant mod's staged file.
        """
        return (
            self.get_path_superseded_by(
                game_domain=game_domain,
                profile_id=profile_id,
                mod_uid=mod_uid,
                rel_path=rel_path,
                actual_deployed_path=actual_deployed_path,
                source_folder=source_folder,
            )
            is not None
        )

    @contextmanager
    def repair_scope(
        self, game_domain: str, profile_id: str, mod_uid: str, source_folder: str
    ) -> Generator[OverwriteAncestry, None, None]:
        """Hold the deployment lock and capture ancestry for one repair's staging call."""
        with hold_deployment_lock(game_domain, manager=self._manager, db=self._db):
            yield self._db.overwrites.snapshot_ancestry(
                game_domain, profile_id, mod_uid, source_folder=source_folder
            )

    def get_path_superseded_by(
        self,
        game_domain: str,
        profile_id: str,
        mod_uid: str,
        rel_path: str,
        actual_deployed_path: Path | None = None,
        source_folder: str | None = None,
        *,
        overwrite_ancestry: OverwriteAncestry | None = None,
    ) -> str | None:
        """
        Check if an altered deployed file is covered by an active dominant mod or component.

        Returns dominant mod_uid/component_key if covered, or None if not covered.
        """
        if overwrite_ancestry is not None:
            dominants = overwrite_ancestry.for_component(
                game_domain, profile_id, mod_uid, source_folder or ""
            )
        else:
            dominants = set(self._db.overwrites.get_all_dominants(game_domain, profile_id, mod_uid))
            comp_key = make_component_key(mod_uid, source_folder) if source_folder else None
            if comp_key and comp_key != mod_uid:
                dominants |= self._db.overwrites.get_all_dominants(
                    game_domain, profile_id, mod_uid, source_folder=source_folder or ""
                )

        if not dominants:
            return None

        # Only enabled components providing this path may supersede it.
        providers = self.get_active_providers_for_path(game_domain, rel_path, profile_id=profile_id)
        dominant_providers = []
        for dom_key in dominants:
            dom_uid, dom_folder = parse_component_key(dom_key)
            for provider in providers:
                if provider["mod_uid"] == dom_uid and (
                    not dom_folder or provider["source_folder"] == dom_folder
                ):
                    dominant_providers.append(
                        (dom_key, provider["staging_dir"] / provider["source_rel_path"])
                    )
        for dom_key, staged_candidate in dominant_providers:
            if not staged_candidate.is_file():
                continue

            # Dominant mod provides this relative path.
            # If actual deployed file is provided, check if it matches dominant mod's file.
            if actual_deployed_path is not None:
                if not actual_deployed_path.exists(follow_symlinks=False):
                    continue

                if actual_deployed_path.is_symlink():
                    try:
                        if actual_deployed_path.resolve() == staged_candidate.resolve():
                            return dom_key
                    except (OSError, ValueError) as err:
                        logger.debug(
                            "Failed resolving symlink %s vs %s: %s",
                            actual_deployed_path,
                            staged_candidate,
                            err,
                        )

                try:
                    if os.path.samefile(actual_deployed_path, staged_candidate):
                        return dom_key
                except (OSError, ValueError) as err:
                    logger.debug(
                        "samefile check failed for %s vs %s: %s",
                        actual_deployed_path,
                        staged_candidate,
                        err,
                    )

                try:
                    if compute_file_sha256(actual_deployed_path) == compute_file_sha256(
                        staged_candidate
                    ):
                        return dom_key
                except (OSError, ValueError) as err:
                    logger.debug(
                        "SHA256 comparison failed for %s vs %s: %s",
                        actual_deployed_path,
                        staged_candidate,
                        err,
                    )
            else:
                return dom_key

        return None

    def get_active_providers_for_path(
        self,
        game_name: str,
        rel_path: str,
        exclude_mod_uid: str | None = None,
        profile_id: str | None = None,
        staging_index: Any | None = None,
        exclude_source_folder: str | None = None,
        *,
        target_root: str | None = None,
    ) -> list[dict[str, Any]]:
        """
        Query other active mods providing the given relative path.

        Used for fallback relinking when a dominant mod is disabled or uninstalled.
        """
        game_domain = self._domain(game_name)
        prof_id = profile_id or self.get_active_profile_id(game_domain)
        cache_key = (game_domain, prof_id)

        with self._cache_lock:
            provider_index = self._providers_index_cache.get(cache_key)
            if provider_index is None:
                active_mods = self._get_active_mods(game_domain, prof_id)
                st_index = staging_index or self._staging_index(game_domain)
                plugin = self._plugin(game_domain)
                runtime_targets = (
                    plugin.get_runtime_target_ids() if isinstance(plugin, BaseGamePlugin) else {}
                )
                retired_dirs = self._active_retired_staging_dirs.get(game_domain, set())
                index: dict[str, list[dict[str, Any]]] = defaultdict(list)
                dir_paths: dict[Path, set[str]] = defaultdict(set)
                dir_version_paths: dict[Path, list[Path]] = defaultdict(list)
                versions: dict[Path, tuple[int, int, int, int, int] | None] = {}
                for mod in active_mods:
                    mid = str(mod.get("mod_uid"))
                    title = str(mod.get("title") or mod.get("name") or mid)
                    file_name = mod.get("active_file_name")
                    stage_dir = self._staging_dir(
                        game_domain, mid, title, staging_index=st_index, file_name=file_name
                    )
                    if stage_dir in retired_dirs:
                        continue
                    manifest_path = stage_dir / ".dmm_manifest.json" if stage_dir else None
                    if manifest_path is not None:
                        versions[manifest_path] = self._provider_path_version(manifest_path)
                        dir_version_paths[stage_dir].append(manifest_path)
                    if not stage_dir.exists() or not stage_dir.is_dir():
                        continue

                    manifest_path = stage_dir / ".dmm_manifest.json"
                    manifest = self.get_manifest(manifest_path)
                    if manifest is not None:
                        for record in manifest.deployed_files:
                            src_rel = record.source_rel_path or record.rel_path
                            paths = {record.rel_path.lower()}
                            if (
                                plugin
                                and plugin.deploy_order.renames_deployed_files
                                and Path(src_rel.lower()).parent
                                == Path(record.rel_path.lower()).parent
                                and (
                                    plugin.deploy_order.is_orderable_path(src_rel)
                                    or plugin.deploy_order.is_orderable_path(record.rel_path)
                                )
                            ):
                                paths.add(src_rel.lower())
                            provider = {
                                "id": make_component_key(mid, stage_dir.name),
                                "source_folder": stage_dir.name,
                                "mod_uid": mid,
                                "title": title,
                                "staging_dir": stage_dir,
                                "source_rel_path": src_rel,
                                "target_root": record.target_root or "game_root",
                                "file_name": file_name,
                            }
                            for path in paths:
                                index[path].append(provider)
                            dir_paths[stage_dir].update(paths)
                        continue

                    # Fallback: scan disk
                    versions[stage_dir] = self._provider_path_version(stage_dir)
                    dir_version_paths[stage_dir].append(stage_dir)
                    try:
                        for item in stage_dir.rglob("*"):
                            if item.is_dir():
                                versions[item] = self._provider_path_version(item)
                                dir_version_paths[stage_dir].append(item)
                            if item.is_file() and not item.name.startswith(".dmm_"):
                                r_path = item.relative_to(stage_dir).as_posix()
                                rule = plugin.get_deployment_rule(Path(r_path)) if plugin else None
                                root_id = rule.target_root if rule else "game_root"
                                index[r_path.lower()].append(
                                    {
                                        "id": make_component_key(mid, stage_dir.name),
                                        "source_folder": stage_dir.name,
                                        "mod_uid": mid,
                                        "title": title,
                                        "staging_dir": stage_dir,
                                        "source_rel_path": r_path,
                                        "target_root": runtime_targets.get(root_id, root_id),
                                        "file_name": file_name,
                                    }
                                )
                                dir_paths[stage_dir].add(r_path.lower())
                    except Exception as e:
                        logger.debug("Failed scanning stage dir %s: %s", stage_dir, e)

                provider_index = _ProviderIndex(
                    index, versions, dict(dir_paths), dict(dir_version_paths)
                )
                self._providers_index_cache[cache_key] = provider_index

            providers_snapshot = list(provider_index.paths.get(rel_path.lower(), ()))

        if target_root is not None:
            providers_snapshot = [p for p in providers_snapshot if p["target_root"] == target_root]
        if not exclude_mod_uid:
            return providers_snapshot

        return [
            provider
            for provider in providers_snapshot
            if provider["mod_uid"] != exclude_mod_uid
            or (
                exclude_source_folder is not None
                and provider["source_folder"] != exclude_source_folder
            )
        ]

    def scan_for_collisions(
        self,
        game_name: str,
        profile_id: str | None = None,
        local_mods: list[dict[str, Any]] | None = None,
        include_verifier: bool = False,
        staging_index: Any | None = None,
    ) -> DeploymentHealthReport:
        """
        Scan active mods and partition collisions into PHYSICAL, LOAD_ORDER, and VARIANT.
        """
        game_domain = self._domain(game_name)
        prof_id = profile_id or self.get_active_profile_id(game_domain)

        active_mods = (
            local_mods if local_mods is not None else self._get_active_mods(game_domain, prof_id)
        )

        plugin = self._plugin(game_domain)
        runtime_targets = (
            plugin.get_runtime_target_ids() if isinstance(plugin, BaseGamePlugin) else {}
        )
        st_index = staging_index or self._staging_index(game_domain)

        # 1. Map (target_root, norm_key) -> list[_ProviderRecord]
        path_providers: dict[tuple[str, str], list[_ProviderRecord]] = defaultdict(list)

        for mod in active_mods:
            mid = str(mod.get("mod_uid"))
            title = str(mod.get("title") or mod.get("name") or mid)
            file_name = mod.get("active_file_name") or mod.get("file_name")

            stage_dir = self._staging_dir(
                game_domain, mid, title, staging_index=st_index, file_name=file_name
            )
            if not stage_dir.exists() or not stage_dir.is_dir():
                continue

            manifest_path = stage_dir / ".dmm_manifest.json"
            manifest = self.get_manifest(manifest_path)
            if manifest is not None:
                for rec in manifest.deployed_files:
                    src_rel = rec.source_rel_path or rec.rel_path
                    src_file = stage_dir / src_rel
                    key_path = rec.rel_path
                    if (
                        plugin
                        and plugin.deploy_order.enabled
                        and plugin.deploy_order.renames_deployed_files
                        and (
                            plugin.deploy_order.is_orderable_path(src_rel)
                            or plugin.deploy_order.is_orderable_path(rec.rel_path)
                        )
                    ):
                        key_path = src_rel

                    rule = (
                        plugin.get_deployment_rule(Path(src_rel))
                        if (plugin and hasattr(plugin, "get_deployment_rule"))
                        else None
                    )
                    t_root = getattr(rec, "target_root", None) or (
                        rule.target_root
                        if rule and getattr(rule, "target_root", None)
                        else "default"
                    )
                    norm_key = key_path.lower()
                    path_providers[(t_root, norm_key)].append(
                        _ProviderRecord(
                            mod_uid=mid,
                            title=title,
                            staging_dir=stage_dir,
                            file_path=src_file,
                            sha256=rec.sha256,
                            source_folder=stage_dir.name,
                            source_rel_path=src_rel,
                        )
                    )
                continue

            # Fallback: scan filesystem in stage_dir
            for item in stage_dir.rglob("*"):
                if item.is_file() and not item.name.startswith(".dmm_"):
                    rel_p = item.relative_to(stage_dir).as_posix()
                    rule = (
                        plugin.get_deployment_rule(Path(rel_p))
                        if (plugin and hasattr(plugin, "get_deployment_rule"))
                        else None
                    )
                    if plugin:
                        strategy = plugin.get_deployment_strategy(Path(rel_p))
                        from dunamodmanager.core.plugins.strategies import IgnoreStrategy

                        if isinstance(strategy, IgnoreStrategy):
                            continue

                    key_p = rel_p
                    if (
                        plugin
                        and plugin.deploy_order.enabled
                        and plugin.deploy_order.renames_deployed_files
                        and plugin.deploy_order.is_orderable_path(rel_p)
                    ):
                        key_p = rel_p

                    t_root = (
                        rule.target_root
                        if rule and getattr(rule, "target_root", None)
                        else "default"
                    )
                    t_root = runtime_targets.get(t_root, t_root)
                    norm_key = key_p.lower()
                    path_providers[(t_root, norm_key)].append(
                        _ProviderRecord(
                            mod_uid=mid,
                            title=title,
                            staging_dir=stage_dir,
                            file_path=item,
                            sha256=None,
                            source_folder=stage_dir.name,
                            source_rel_path=rel_p,
                        )
                    )

        # 2. Partition collisions
        physical_collisions: list[FileCollision] = []
        variant_collisions: list[FileCollision] = []
        order_collisions: list[FileCollision] = []

        selectors = {
            selector
            for providers in path_providers.values()
            for provider in providers
            for selector in (
                ModComponent(provider.mod_uid),
                ModComponent.from_key(provider.component_key),
            )
        }
        overwrite_graph = self._db.overwrites.snapshot(game_domain, prof_id, list(selectors))
        tier_by_mod = {
            row["mod_uid"]: dict(row)
            for row in self._db.deploy_order.get_ordered_mods(game_domain, prof_id)
        }

        for (t_root, norm_key), providers in path_providers.items():
            if len(providers) <= 1:
                continue

            rel_path = providers[0].source_rel_path or norm_key

            unique_mod_uids = list(dict.fromkeys(p.mod_uid for p in providers))
            unique_comp_keys = list(dict.fromkeys(p.component_key for p in providers))

            # Helper to build friendly titles map
            titles_map: dict[str, str] = {}
            for p in providers:
                key = p.component_key
                folder_desc = p.source_folder
                if folder_desc.startswith(f"{p.mod_uid}_"):
                    clean_sub = folder_desc[len(p.mod_uid) + 1 :].replace("_", " ")
                else:
                    clean_sub = folder_desc.replace("_", " ")
                if p.title and p.title != p.mod_uid:
                    titles_map[key] = (
                        f"{p.title} ({clean_sub})"
                        if clean_sub and len(unique_comp_keys) > 1
                        else p.title
                    )
                else:
                    titles_map[key] = clean_sub or key
                if p.mod_uid not in titles_map:
                    titles_map[p.mod_uid] = p.title

            # Check 1: Intra-Mod Variant Collision (same mod_uid with differing content)
            if len(unique_mod_uids) == 1:
                is_different = False
                sizes = set()
                for p in providers:
                    try:
                        sizes.add(p.file_path.stat().st_size)
                    except OSError as err:
                        logger.debug("Failed reading file size for %s: %s", p.file_path, err)
                if len(sizes) > 1:
                    is_different = True
                else:
                    shas = set()
                    for p in providers:
                        s = p.sha256
                        if not s and p.file_path.is_file():
                            try:
                                s = compute_file_sha256(p.file_path)
                            except (OSError, ValueError) as err:
                                logger.debug("Failed hashing variant file %s: %s", p.file_path, err)
                                s = None
                        if s:
                            shas.add(s)
                    if len(shas) > 1:
                        is_different = True

                if is_different:
                    winning_key = overwrite_graph.resolve_winner(unique_comp_keys)
                    variant_collisions.append(
                        FileCollision(
                            rel_path=rel_path,
                            collision_type=CollisionType.VARIANT,
                            competing_selectors=unique_comp_keys
                            if len(unique_comp_keys) > 1
                            else unique_mod_uids,
                            competing_titles=titles_map,
                            winning_selector=winning_key,
                            is_resolved=winning_key is not None,
                            source_folders=[p.source_folder for p in providers],
                            target_root=t_root,
                        )
                    )
                continue

            # Check 2: Cross-mod collisions: check if an explicit overwrite rule exists first
            explicit_winner = overwrite_graph.resolve_winner(unique_mod_uids)
            if not explicit_winner and len(unique_comp_keys) > 1:
                explicit_winner = overwrite_graph.resolve_winner(unique_comp_keys)

            # Check 3: Orderable path (coexisting via deploy order prefixes if no overwrite rule)
            if (
                not explicit_winner
                and plugin
                and plugin.deploy_order.enabled
                and plugin.deploy_order.renames_deployed_files
                and plugin.deploy_order.is_orderable_path(rel_path)
            ):
                order_map: dict[str, int | None] = {}
                deploy_orders: dict[str, tuple[str, int | None]] = {}
                for mid in unique_mod_uids:
                    tier_info = tier_by_mod.get(mid)
                    t_val = (tier_info.get("tier") if tier_info else None) or "UNORDERED"
                    idx = (
                        int(tier_info["order_index"])
                        if (tier_info and tier_info.get("order_index") is not None)
                        else None
                    )
                    order_map[mid] = idx
                    deploy_orders[mid] = (t_val, idx)

                is_sequential = getattr(plugin.deploy_order, "is_sequential_strategy", False)
                if plugin.deploy_order.uses_prefix_rename and not is_sequential:
                    all_have_indices = all(idx is not None for idx in order_map.values())
                    eff_prefixes: list[str] = []
                    for m in unique_mod_uids:
                        t_name, o_idx = deploy_orders[m]
                        if o_idx is not None:
                            eff_prefixes.append(
                                plugin.deploy_order.format_tier_prefix(t_name, o_idx)
                            )
                        else:
                            eff_prefixes.append("")

                    if all_have_indices:
                        has_empty_prefix_conflict = eff_prefixes.count("") > 1
                        distinct_prefixes = not has_empty_prefix_conflict and len(
                            set(eff_prefixes)
                        ) == len(unique_mod_uids)
                        if distinct_prefixes:
                            rule = plugin.deploy_order.rule
                            winning_mid = (
                                min(order_map, key=lambda m: order_map[m] or 0)
                                if rule == "first_wins"
                                else max(order_map, key=lambda m: order_map[m] or 0)
                            )
                            order_collisions.append(
                                FileCollision(
                                    rel_path=rel_path,
                                    collision_type=CollisionType.LOAD_ORDER,
                                    competing_selectors=unique_mod_uids,
                                    competing_titles=titles_map,
                                    winning_selector=winning_mid,
                                    is_resolved=True,
                                    source_folders=[p.source_folder for p in providers],
                                    target_root=t_root,
                                )
                            )
                            continue
                        # If both have order indices but prefixes collide (e.g. both BODY with '')
                        # they physically clash on disk. Fall through to Check 4.
                    else:
                        # At least one mod is UNORDERED: unresolved LOAD_ORDER collision.
                        order_collisions.append(
                            FileCollision(
                                rel_path=rel_path,
                                collision_type=CollisionType.LOAD_ORDER,
                                competing_selectors=unique_mod_uids,
                                competing_titles=titles_map,
                                winning_selector=None,
                                is_resolved=False,
                                source_folders=[p.source_folder for p in providers],
                                target_root=t_root,
                            )
                        )
                        continue
                else:
                    all_have_indices = all(idx is not None for idx in order_map.values())
                    distinct_indices = all_have_indices and len(set(order_map.values())) == len(
                        order_map
                    )
                    winning_mid = None
                    if distinct_indices:
                        rule = plugin.deploy_order.rule
                        winning_mid = (
                            min(order_map, key=lambda m: order_map[m] or 0)
                            if rule == "first_wins"
                            else max(order_map, key=lambda m: order_map[m] or 0)
                        )
                    order_collisions.append(
                        FileCollision(
                            rel_path=rel_path,
                            collision_type=CollisionType.LOAD_ORDER,
                            competing_selectors=unique_mod_uids,
                            competing_titles=titles_map,
                            winning_selector=winning_mid if distinct_indices else None,
                            is_resolved=distinct_indices,
                            source_folders=[p.source_folder for p in providers],
                            target_root=t_root,
                        )
                    )
                    continue

            # Check 4: Physical exclusive collision (or explicit overwrite on orderable path)
            winning_selector = explicit_winner
            physical_collisions.append(
                FileCollision(
                    rel_path=rel_path,
                    collision_type=CollisionType.PHYSICAL,
                    competing_selectors=unique_mod_uids,
                    competing_titles=titles_map,
                    winning_selector=winning_selector,
                    is_resolved=winning_selector is not None,
                    source_folders=[p.source_folder for p in providers],
                    target_root=t_root,
                )
            )

        from dunamodmanager.core.dev import dev_harness

        if dev_harness.fake_conflicts:
            synth_report = dev_harness.get_synthetic_conflict_report(
                game_id=game_domain,
                profile_id=prof_id,
                conflict_service=self,
            )
            physical_collisions.extend(synth_report.physical_collisions)
            variant_collisions.extend(synth_report.variant_collisions)
            order_collisions.extend(synth_report.order_collisions)

        # 3. Optional verifier integration for checksum_mismatches and missing_links
        checksum_mismatches: list[dict[str, Any]] = []
        missing_links: list[dict[str, Any]] = []

        if include_verifier and self._manager:
            try:
                from dunamodmanager.core.verifier import verify_game_deployment

                report = verify_game_deployment(game_domain, skip_ignored=True)
                for _mod_key, issues in report.issues_by_mod.items():
                    for issue in issues:
                        issue_dict = {
                            "mod_uid": issue.mod_uid,
                            "title": issue.title,
                            "rel_path": issue.rel_path,
                            "issue_type": issue.issue_type,
                            "detail": issue.detail,
                        }
                        if issue.issue_type == "checksum_mismatch":
                            checksum_mismatches.append(issue_dict)
                        elif issue.issue_type in ("invalid_link", "missing_file"):
                            missing_links.append(issue_dict)
            except Exception as e:
                logger.debug("Failed running verifier in conflict scan: %s", e)

        has_unresolved_physical = any(not c.is_resolved for c in physical_collisions)
        has_unresolved_variant = any(not c.is_resolved for c in variant_collisions)
        has_unresolved_order = any(not c.is_resolved for c in order_collisions)
        is_healthy = (
            not has_unresolved_physical
            and not has_unresolved_variant
            and not has_unresolved_order
            and len(checksum_mismatches) == 0
            and len(missing_links) == 0
        )

        return DeploymentHealthReport(
            game_id=game_domain,
            profile_id=prof_id,
            physical_collisions=physical_collisions,
            variant_collisions=variant_collisions,
            order_collisions=order_collisions,
            checksum_mismatches=checksum_mismatches,
            missing_links=missing_links,
            is_healthy=is_healthy,
        )

    def _get_active_mods(self, game_domain: str, profile_id: str) -> list[dict[str, Any]]:
        """Retrieve all currently active (enabled) mods for game and profile."""
        # Fast-path: query SQLite database directly avoiding expensive disk scans
        if self._db and hasattr(self._db, "conn_mgr"):
            try:
                active: list[dict[str, Any]] = []
                with self._db.conn_mgr.get_connection() as conn:
                    cur = conn.execute(
                        """
                        SELECT
                            lf.mod_uid,
                            COALESCE(muo.title, mm.name, lf.file_name, lf.mod_uid) AS title,
                            COALESCE(muo.active_file_name, lf.file_name) AS active_file_name,
                            lf.file_name AS file_name,
                            lf.status AS file_status,
                            mps.status AS profile_status
                        FROM local_files lf
                        LEFT JOIN mod_metadata mm
                            ON lf.game_id = mm.game_id AND lf.mod_uid = mm.mod_uid
                        LEFT JOIN mod_user_options muo
                            ON lf.game_id = muo.game_id AND lf.mod_uid = muo.mod_uid
                            AND lf.file_name = muo.active_file_name
                        LEFT JOIN mod_profile_states mps
                            ON lf.game_id = mps.game_id
                            AND lf.file_name = mps.file_name
                            AND mps.profile_id = ?
                        WHERE lf.game_id = ? AND lf.mod_uid != ''
                        """,
                        (profile_id, game_domain),
                    )
                    seen_packages: set[tuple[str, str]] = set()
                    for r in cur.fetchall():
                        status = r["profile_status"] if r["profile_status"] else r["file_status"]
                        mid = str(r["mod_uid"])
                        fname = r["file_name"] or r["active_file_name"] or ""
                        pkg_key = (mid, fname)
                        if (
                            status in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL)
                            and pkg_key not in seen_packages
                        ):
                            seen_packages.add(pkg_key)
                            active.append(
                                {
                                    "mod_uid": mid,
                                    "title": r["title"] or mid,
                                    "name": r["title"] or mid,
                                    "active_file_name": fname,
                                    "file_name": fname,
                                    "active_status": status,
                                }
                            )
                if active:
                    return active
            except Exception as e:
                logger.debug("Failed querying active mods directly from DB: %s", e)

        local_mods: list[dict[str, Any]] = []
        if self._manager and hasattr(self._manager, "get_local_mods"):
            try:
                local_mods = self._manager.get_local_mods(game_domain)
            except Exception as e:
                logger.debug("Failed to get local mods: %s", e)

        if not local_mods:
            # Query from DB local_files / mod_metadata
            try:
                summaries = self._db.get_installed_mod_summaries(game_domain)
                local_mods = [
                    {
                        "mod_uid": s["mod_uid"],
                        "title": s.get("title") or s.get("name") or s["mod_uid"],
                        "active_status": s.get("status") or ModStatus.ENABLED,
                        "active_file_name": "",
                    }
                    for s in summaries
                ]
            except Exception as e:
                logger.debug("Failed to query DB summaries: %s", e)

        # Check profile states overrides if present
        raw_profile_rows = []
        if self._db and hasattr(self._db, "profiles"):
            try:
                raw_profile_rows = self._db.profiles.get_profile_states(game_domain, profile_id)
            except Exception as e:
                logger.debug(
                    "Failed to query profile states for game %s, profile %s: %s",
                    game_domain,
                    profile_id,
                    e,
                )
        profile_states: dict[str, str] = {
            r["file_name"]: r["status"]
            for r in raw_profile_rows
            if "file_name" in r.keys() and "status" in r.keys()
        }

        active_fallback: list[dict[str, Any]] = []
        for mod in local_mods:
            files = mod.get("files", [])
            if files:
                for f in files:
                    fn = f.get("file_name", "")
                    raw_st = f.get("status", "")
                    status = profile_states.get(fn, raw_st)
                    if status in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL):
                        pkg_mod = dict(mod)
                        pkg_mod["active_file_name"] = fn
                        pkg_mod["file_name"] = fn
                        pkg_mod["active_status"] = status
                        active_fallback.append(pkg_mod)
            else:
                file_name = mod.get("active_file_name", "")
                raw_status = mod.get("active_status", "")
                status = profile_states.get(file_name, raw_status) if file_name else raw_status
                if status in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL):
                    active_fallback.append(mod)

        return active_fallback

    def apply_conflict_resolution(
        self,
        game_id: str,
        profile_id: str,
        dominant_id: str,
        competing_selectors: Sequence[str],
        stage_dir_getter: Callable[[str], Path | None] | None = None,
        collision_type: CollisionType | str | None = None,
        affected_paths: Sequence[str] | None = None,
    ) -> None:
        """
        Atomically applies conflict resolution when a winner is declared:
        - For LOAD_ORDER collisions: assigns distinct deploy order tiers/indices and
          relinks orderable files in a single recoverable plan.
        - For PHYSICAL collisions: validates winning sources, updates overwrite DAG rules,
          restages mods, and verifies the resulting provider on disk with full rollback.
        """
        game_domain = self._domain(game_id)
        with hold_deployment_lock(game_domain, manager=self._manager, db=self._db):
            self._apply_conflict_resolution_locked(
                game_domain=game_domain,
                profile_id=profile_id,
                dominant_id=dominant_id,
                competing_selectors=competing_selectors,
                stage_dir_getter=stage_dir_getter,
                collision_type=collision_type,
                affected_paths=affected_paths,
            )

    def _apply_conflict_resolution_locked(
        self,
        *,
        game_domain: str,
        profile_id: str,
        dominant_id: str,
        competing_selectors: Sequence[str],
        stage_dir_getter: Callable[[str], Path | None] | None,
        collision_type: CollisionType | str | None,
        affected_paths: Sequence[str] | None = None,
    ) -> None:
        from dunamodmanager.core.services.deploy_order_service import DeployOrderService
        from dunamodmanager.core.utils.atomic_io import atomic_write_json

        deploy_order_service = (
            getattr(self._manager, "deploy_order_service", None) if self._manager else None
        )
        if deploy_order_service is None or "recover_interrupted_relinks" not in dir(
            type(deploy_order_service)
        ):
            recovery_svc = DeployOrderService(self._db, manager=self._manager)
        else:
            recovery_svc = deploy_order_service
        if deploy_order_service is None:
            deploy_order_service = recovery_svc

        recovery_svc.recover_game_interrupted_relinks(game_domain)
        if stage_dir_getter is not None:
            explicit_recovery_dirs: list[Path] = []
            for sel in competing_selectors:
                cand_dir = stage_dir_getter(sel.split("::", 1)[0])
                if cand_dir is not None and cand_dir.exists() and cand_dir.is_dir():
                    explicit_recovery_dirs.append(cand_dir)
            if explicit_recovery_dirs:
                recovery_svc.recover_interrupted_relinks(explicit_recovery_dirs)

        plugin = self._plugin(game_domain)
        overwrite_repo = getattr(self._db, "overwrites", None)
        order_repo = getattr(self._db, "deploy_order", None)

        prior_overwrites: list[list[str]] | None = None
        if overwrite_repo is not None and hasattr(overwrite_repo, "snapshot_profile_overwrites"):
            ow_snap = overwrite_repo.snapshot_profile_overwrites(game_domain, profile_id)
            if isinstance(ow_snap, list):
                prior_overwrites = ow_snap

        is_order_collision = collision_type in (
            CollisionType.LOAD_ORDER,
            "LOAD_ORDER",
            "load_order",
        )
        if is_order_collision and plugin and plugin.deploy_order.renames_deployed_files:
            last_wins = plugin.deploy_order.rule != "first_wins"
            dom_base = dominant_id.split("::", 1)[0]
            sub_bases = [
                m.split("::", 1)[0] for m in competing_selectors if m.split("::", 1)[0] != dom_base
            ]

            prior_orders: dict[str, Any] | None = None
            if order_repo is not None and hasattr(order_repo, "snapshot_profile_orders"):
                ord_snap = order_repo.snapshot_profile_orders(game_domain, profile_id)
                if isinstance(ord_snap, dict):
                    prior_orders = ord_snap

            preferred_dirs: list[Path] = []
            if stage_dir_getter is not None:
                for mid_cand in [dom_base, *sub_bases]:
                    s_cand = stage_dir_getter(mid_cand)
                    if s_cand is not None and s_cand.exists() and s_cand.is_dir():
                        preferred_dirs.append(s_cand)

            txn_ctx = None
            if (
                prior_orders is not None
                and prior_overwrites is not None
                and "relink_mods" in dir(type(deploy_order_service))
            ):
                txn_ctx = relink_transaction.create_compound_txn_context(
                    game_domain,
                    game_domain,
                    {
                        "game_id": game_domain,
                        "profile_id": profile_id,
                        "deploy_orders": prior_orders,
                        "overwrites": prior_overwrites,
                    },
                    preferred_dirs=preferred_dirs,
                )

            dom_target_tier = DeployOrderTier.TAIL if last_wins else DeployOrderTier.HEAD
            sub_target_tier = DeployOrderTier.HEAD if last_wins else DeployOrderTier.TAIL

            try:
                with relink_transaction.active_relink_txn_scope(
                    txn_ctx.txn_path if txn_ctx is not None else None
                ):
                    for sub_id in sub_bases:
                        self._db.overwrites.remove_mod_overwrite(
                            game_domain,
                            profile_id,
                            dominant_mod_uid=dom_base,
                            subordinate_mod_uid=sub_id,
                        )
                        self._db.overwrites.remove_mod_overwrite(
                            game_domain,
                            profile_id,
                            dominant_mod_uid=sub_id,
                            subordinate_mod_uid=dom_base,
                        )

                    def _set_tier_quiet(mid: str, tier: str) -> None:
                        deploy_order_service.set_mod_tier(
                            game_domain,
                            mid,
                            tier,
                            profile_id=profile_id,
                            auto_relink=False,
                            emit_event=False,
                        )

                    _set_tier_quiet(dom_base, dom_target_tier)
                    for sub_id in sub_bases:
                        tier_info = self._db.deploy_order.get_mod_tier_info(
                            game_domain, profile_id, sub_id
                        )
                        curr_tier = tier_info["tier"] if tier_info else None
                        if curr_tier is None or curr_tier in (
                            DeployOrderTier.UNORDERED,
                            "UNORDERED",
                            dom_target_tier,
                        ):
                            _set_tier_quiet(sub_id, sub_target_tier)

                    affected_mids = list(dict.fromkeys([dom_base, *sub_bases]))
                    if prior_orders and isinstance(prior_orders.get("rows"), list):
                        prior_map = {
                            str(entry[0]): (str(entry[1]), int(entry[3]))
                            for entry in prior_orders["rows"]
                        }
                        curr_rows = self._db.deploy_order.get_ordered_mods(game_domain, profile_id)
                        curr_map = {
                            str(r["mod_uid"]): (
                                str(r["tier"] or DeployOrderTier.BODY),
                                int(r["order_index"]),
                            )
                            for r in curr_rows
                            if r["order_index"] is not None
                        }
                        for uid_cand in list(dict.fromkeys([*prior_map.keys(), *curr_map.keys()])):
                            if prior_map.get(uid_cand) != curr_map.get(uid_cand):
                                if uid_cand not in affected_mids:
                                    affected_mids.append(uid_cand)

                    if "relink_mods" in dir(type(deploy_order_service)):
                        stage_map = (
                            {mid: stage_dir_getter(mid) for mid in affected_mids}
                            if stage_dir_getter is not None
                            else None
                        )
                        deploy_order_service.relink_mods(
                            game_domain,
                            affected_mids,
                            profile_id=profile_id,
                            stage_dir_map=stage_map,
                            _txn_ctx=txn_ctx,
                        )
                    else:
                        for mid in affected_mids:
                            s_dir = stage_dir_getter(mid) if stage_dir_getter else None
                            deploy_order_service.relink_mod(
                                game_domain, mid, profile_id=profile_id, staging_dir=s_dir
                            )
            except Exception as exc:
                db_restore_failed = False
                if (
                    prior_orders is not None
                    and order_repo is not None
                    and hasattr(order_repo, "restore_profile_orders")
                ):
                    try:
                        order_repo.restore_profile_orders(game_domain, profile_id, prior_orders)
                    except Exception as rb_err:
                        db_restore_failed = True
                        logger.error(
                            "Failed restoring mod_deploy_order after conflict resolution error: %s",
                            rb_err,
                        )
                        exc.add_note(f"Order rollback failed: {rb_err}")
                if (
                    prior_overwrites is not None
                    and overwrite_repo is not None
                    and hasattr(overwrite_repo, "restore_profile_overwrites")
                ):
                    try:
                        overwrite_repo.restore_profile_overwrites(
                            game_domain, profile_id, prior_overwrites
                        )
                    except Exception as rb_err:
                        db_restore_failed = True
                        logger.error(
                            "Failed restoring mod_overwrites after conflict resolution error: %s",
                            rb_err,
                        )
                        exc.add_note(f"Overwrite rollback failed: {rb_err}")
                if txn_ctx is not None and not txn_ctx.retain_txn_journal and not db_restore_failed:
                    try:
                        txn_ctx.remove_journal()
                    except (OSError, ValueError) as unlink_err:
                        logger.warning(
                            "Failed cleaning up rolled-back conflict txn journal %s: %s",
                            txn_ctx.txn_path,
                            unlink_err,
                        )
                self.clear_cache(clear_manifests=True)
                raise

            if txn_ctx is not None and not txn_ctx.entered_executor:
                try:
                    txn_ctx.finalize_committed_journal()
                except OSError as finalize_err:
                    logger.error(
                        "Failed finalizing conflict txn journal %s: %s; rolling back DB",
                        txn_ctx.txn_path,
                        finalize_err,
                    )
                    if (
                        prior_orders is not None
                        and order_repo is not None
                        and hasattr(order_repo, "restore_profile_orders")
                    ):
                        try:
                            order_repo.restore_profile_orders(game_domain, profile_id, prior_orders)
                        except Exception as rb_err:
                            logger.error("Order rollback failed after finalize error: %s", rb_err)
                    if (
                        prior_overwrites is not None
                        and overwrite_repo is not None
                        and hasattr(overwrite_repo, "restore_profile_overwrites")
                    ):
                        try:
                            overwrite_repo.restore_profile_overwrites(
                                game_domain, profile_id, prior_overwrites
                            )
                        except Exception as rb_err:
                            logger.error(
                                "Overwrite rollback failed after finalize error: %s", rb_err
                            )
                    self.clear_cache(clear_manifests=True)
                    raise

            self.clear_cache(clear_manifests=False)
            event_bus.publish(DeployOrderUpdated(game_id=game_domain, profile_id=profile_id))
            return

        # Physical collision path
        def _apply_overwrite_db_mutations() -> None:
            dom_part = ModComponent.from_key(dominant_id)
            for comp_id in competing_selectors:
                if comp_id != dominant_id:
                    comp_part = ModComponent.from_key(comp_id)
                    self._db.overwrites.remove_mod_overwrite(
                        game_domain,
                        profile_id,
                        dominant_mod_uid=comp_part.mod_uid,
                        subordinate_mod_uid=dom_part.mod_uid,
                        dominant_component=comp_part.source_folder,
                        subordinate_component=dom_part.source_folder,
                    )
                    self._db.overwrites.set_mod_overwrite(
                        game_domain,
                        profile_id,
                        dominant_mod_uid=dom_part.mod_uid,
                        subordinate_mod_uid=comp_part.mod_uid,
                        dominant_component=dom_part.source_folder,
                        subordinate_component=comp_part.source_folder,
                    )

        if not plugin or not plugin.deployment_root:
            try:
                _apply_overwrite_db_mutations()
            except Exception:
                if (
                    prior_overwrites is not None
                    and overwrite_repo is not None
                    and hasattr(overwrite_repo, "restore_profile_overwrites")
                ):
                    overwrite_repo.restore_profile_overwrites(
                        game_domain, profile_id, prior_overwrites
                    )
                raise
            self.clear_cache(clear_manifests=False)
            return

        from dunamodmanager.core.config import config
        from dunamodmanager.core.staging import (
            get_deployed_rel_path,
            get_sequential_stem_indices,
            stage_mod,
        )

        staging_root = config.get_game_staging_dir(game_domain)
        st_index = self._staging_index(game_domain)
        active_mods = self._get_active_mods(game_domain, profile_id)

        def _resolve_stage_dirs(mid_key: str) -> list[Path]:
            if "::" in mid_key:
                b_mid, folder = mid_key.split("::", 1)
                cand = staging_root / folder
                if cand.resolve().is_relative_to(staging_root.resolve()) and cand.is_dir():
                    return [cand]
                matching = [
                    m
                    for m in active_mods
                    if str(m.get("mod_uid")) == b_mid
                    and (folder == m.get("active_file_name") or folder in str(m.get("title") or ""))
                ]
                if matching:
                    resolved = []
                    for m in matching:
                        t = str(m.get("title") or m.get("name") or b_mid)
                        fn = m.get("active_file_name") or m.get("file_name")
                        s = self._staging_dir(
                            game_domain, b_mid, t, staging_index=st_index, file_name=fn
                        )
                        if s.exists() and s.is_dir() and s not in resolved:
                            resolved.append(s)
                    if resolved:
                        return resolved
                cand_fallback = self._staging_dir(game_domain, b_mid, b_mid, staging_index=st_index)
                return [cand_fallback] if cand_fallback.exists() else []

            if stage_dir_getter:
                res = stage_dir_getter(mid_key)
                if res and res.exists():
                    return [res]

            matching = [m for m in active_mods if str(m.get("mod_uid")) == mid_key]
            if matching:
                resolved = []
                for m in matching:
                    t = str(m.get("title") or m.get("name") or mid_key)
                    fn = m.get("active_file_name") or m.get("file_name")
                    s = self._staging_dir(
                        game_domain, mid_key, t, staging_index=st_index, file_name=fn
                    )
                    if s.exists() and s.is_dir() and s not in resolved:
                        resolved.append(s)
                if resolved:
                    return resolved

            cand = self._staging_dir(game_domain, mid_key, mid_key, staging_index=st_index)
            return [cand] if cand.exists() else []

        stage_orders: dict[Path, tuple[int | None, str | None]] = {}
        dom_stage_dirs = _resolve_stage_dirs(dominant_id)
        for selector in [*competing_selectors, dominant_id]:
            mid, _ = parse_component_key(selector)
            info = (
                order_repo.get_mod_tier_info(game_domain, profile_id, mid)
                if order_repo is not None and plugin.deploy_order.enabled
                else None
            )
            for directory in (
                dom_stage_dirs if selector == dominant_id else _resolve_stage_dirs(selector)
            ):
                stage_orders[directory] = (
                    info.get("order_index") if info else None,
                    info.get("tier") if info else None,
                )
        all_stage_dirs = list(
            dict.fromkeys([sd for sd in stage_orders if sd not in dom_stage_dirs] + dom_stage_dirs)
        )
        if not dom_stage_dirs:
            raise FileNotFoundError(
                f"Winning provider '{dominant_id}' staging directory is unavailable."
            )
        deployment_root = plugin.deployment_root

        resolved_roots_pre: dict[str, Path] = {"game_root": deployment_root}
        runtime_targets_pre: dict[str, str] = {}
        if isinstance(plugin, BaseGamePlugin) and hasattr(plugin, "resolve_target_roots"):
            try:
                runtime_targets_pre = plugin.get_runtime_target_ids(deployment_root)
                extra_roots_pre = plugin.resolve_target_roots(deployment_root=deployment_root)
                if isinstance(extra_roots_pre, dict):
                    resolved_roots_pre.update(
                        (root_id, root)
                        for root_id, root in extra_roots_pre.items()
                        if root_id != "game_root"
                    )
            except Exception as err:
                logger.debug("Failed resolving target roots for winner validation: %s", err)

        def _collect_dir_deployed_entries(
            s_dir: Path,
        ) -> tuple[
            dict[tuple[str, str], tuple[str, Path, Path]],
            dict[tuple[str, str], tuple[str, str]],
        ]:
            staged_map: dict[tuple[str, str], tuple[str, Path, Path]] = {}
            manifest_map: dict[tuple[str, str], tuple[str, str]] = {}
            s_dir_resolved = s_dir.resolve()
            order_index, tier = stage_orders[s_dir]
            stems = get_sequential_stem_indices(s_dir, plugin, order_index)
            s_dir_str = str(s_dir)
            prefix_len = len(s_dir_str) + 1
            for root_walk, _, walk_files in os.walk(s_dir_str):
                rel_dir = root_walk[prefix_len:]
                for wf in walk_files:
                    if wf.startswith(".dmm_"):
                        continue
                    rel_p = Path(rel_dir, wf) if rel_dir else Path(wf)
                    rule = (
                        plugin.get_deployment_rule(rel_p)
                        if isinstance(plugin, BaseGamePlugin)
                        and hasattr(plugin, "get_deployment_rule")
                        else None
                    )
                    if rule and rule.strategy.strip().lower() == "ignore":
                        continue
                    r_id = (
                        rule.target_root
                        if rule and isinstance(getattr(rule, "target_root", None), str)
                        else "game_root"
                    )
                    r_id = runtime_targets_pre.get(r_id, r_id)
                    if r_id not in resolved_roots_pre:
                        continue
                    dest_rel = get_deployed_rel_path(rel_p, plugin, order_index, tier, stems)
                    src_file = s_dir / rel_p
                    try:
                        if not src_file.is_file() or not src_file.resolve().is_relative_to(
                            s_dir_resolved
                        ):
                            continue
                    except OSError as err:
                        logger.debug("Skipping inaccessible staged source %s: %s", src_file, err)
                        continue
                    key = (r_id, dest_rel.as_posix().casefold())
                    staged_map[key] = (r_id, dest_rel, src_file)
            m_path = s_dir / ".dmm_manifest.json"
            if os.path.lexists(m_path):
                loaded_m = DeploymentManifest.load(m_path)
                if loaded_m:
                    for rec in loaded_m.deployed_files:
                        r_id = getattr(rec, "target_root", None) or "game_root"
                        if r_id in resolved_roots_pre:
                            manifest_map[
                                (r_id, PurePosixPath(rec.rel_path).as_posix().casefold())
                            ] = (
                                r_id,
                                rec.rel_path,
                            )
            return staged_map, manifest_map

        dom_staged_entries: dict[tuple[str, str], tuple[str, Path, Path]] = {}
        dom_manifest_entries: dict[tuple[str, str], tuple[str, str]] = {}
        for sd in dom_stage_dirs:
            s_map, m_map = _collect_dir_deployed_entries(sd)
            dom_staged_entries.update(s_map)
            dom_manifest_entries.update(m_map)

        sub_all_entries: dict[tuple[str, str], str] = {}
        for sd in all_stage_dirs:
            if sd in dom_stage_dirs:
                continue
            s_map, m_map = _collect_dir_deployed_entries(sd)
            for key, (_r_id, dest_rel, _src) in s_map.items():
                sub_all_entries.setdefault(key, dest_rel.as_posix())
            for key, (_r_id, rel_str) in m_map.items():
                sub_all_entries.setdefault(key, rel_str)

        contested_keys: dict[tuple[str, str], str] = {}
        if affected_paths is not None:
            for raw_rel in affected_paths:
                norm_rel = PurePosixPath(str(raw_rel)).as_posix()
                rel_fold = norm_rel.casefold()
                matched_keys = (
                    [key for key in sub_all_entries if key[1] == rel_fold]
                    + [key for key in dom_manifest_entries if key[1] == rel_fold]
                    + [key for key in dom_staged_entries if key[1] == rel_fold]
                )
                if matched_keys:
                    for key in matched_keys:
                        contested_keys.setdefault(key, norm_rel)
                else:
                    contested_keys.setdefault(("game_root", rel_fold), norm_rel)
        else:
            dom_known_keys = set(dom_staged_entries) | set(dom_manifest_entries)
            for key in sorted(dom_known_keys & set(sub_all_entries)):
                contested_keys[key] = sub_all_entries[key]

        missing_winner_paths: list[str] = []
        for key, rel_display in contested_keys.items():
            entry = dom_staged_entries.get(key)
            if entry is None:
                missing_winner_paths.append(rel_display)
                continue
            _r_id, _dest_rel, src_file = entry
            if not src_file.is_file():
                missing_winner_paths.append(rel_display)
        if missing_winner_paths:
            joined = ", ".join(sorted(missing_winner_paths))
            raise FileNotFoundError(
                f"Winning provider '{dominant_id}' is missing contested source file(s): {joined}"
            )

        op_id = uuid.uuid4().hex[:12]
        txn_path: Path | None = (
            all_stage_dirs[0] / f"{relink_transaction.RELINK_TXN_PREFIX}{op_id}.json"
            if all_stage_dirs
            else None
        )
        txn_written = False
        live_mutated = False
        backups_by_key: dict[Path, tuple[Path, Path]] = {}
        backup_evidence_by_key: dict[Path, tuple[dict[str, Any], dict[str, Any]]] = {}
        new_only_by_key: dict[Path, Path] = {}
        manifest_backups: dict[Path, tuple[Path, Path | None, bool]] = {}
        manifest_evidence_by_dir: dict[Path, tuple[dict[str, Any], dict[str, Any]]] = {}
        temp_counter = 0

        created_dirs: list[Path] = []
        target_roots: list[tuple[Path, Path]] = []
        staging_resolved = {
            sd: relink_transaction.validate_staging_dir(sd) for sd in all_stage_dirs
        }

        def _verify_stage(sd: Path) -> None:
            relink_transaction.verify_contained_parent_chain(
                sd, sd, staging_resolved[sd], kind="Staging", root_label="staging directory"
            )

        def _verify_target(path: Path, *, create_parents: bool = False) -> None:
            roots = relink_transaction.match_contained_root(path.parent, target_roots)
            if roots is None or ".." in path.parts:
                raise ValueError(f"Conflict deployment path escapes recorded roots: {path}")
            relink_transaction.verify_contained_parent_chain(
                path.parent,
                *roots,
                allow_missing=True,
                created_dirs=created_dirs if create_parents else None,
            )

        try:
            if all_stage_dirs:
                resolved_roots: dict[str, Path] = {"game_root": deployment_root}
                runtime_targets: dict[str, str] = {}
                if isinstance(plugin, BaseGamePlugin) and hasattr(plugin, "resolve_target_roots"):
                    try:
                        runtime_targets = plugin.get_runtime_target_ids(deployment_root)
                        extra_roots = plugin.resolve_target_roots(deployment_root=deployment_root)
                        if isinstance(extra_roots, dict):
                            resolved_roots.update(
                                (root_id, root)
                                for root_id, root in extra_roots.items()
                                if root_id != "game_root"
                            )
                    except Exception as err:
                        logger.debug("Failed resolving target roots in conflict backup: %s", err)

                target_roots = sorted(
                    {(root, root.resolve()) for root in resolved_roots.values()},
                    key=lambda roots: len(roots[0].parts),
                    reverse=True,
                )
                candidate_targets: list[Path] = []
                for s_dir in all_stage_dirs:
                    _verify_stage(s_dir)
                    m_path = s_dir / ".dmm_manifest.json"
                    prior_existed = os.path.lexists(m_path)
                    if prior_existed:
                        m_bak = s_dir / f".dmm_relink_{op_id}_manifest.dmm_bak"
                        with relink_transaction.independent_entry_backup_scope(True):
                            relink_transaction.create_entry_backup(m_path, m_bak)
                        manifest_backups[s_dir] = (m_path, m_bak, True)
                        manifest_evidence_by_dir[s_dir] = (
                            relink_transaction.capture_entry_evidence(m_path),
                            relink_transaction.capture_entry_evidence(m_bak),
                        )
                        loaded_m = DeploymentManifest.load(m_path)
                        if loaded_m:
                            for m_rec_item in loaded_m.deployed_files:
                                r_id = getattr(m_rec_item, "target_root", None) or "game_root"
                                if r_id in resolved_roots:
                                    candidate_targets.append(
                                        resolved_roots[r_id] / m_rec_item.rel_path
                                    )
                    else:
                        manifest_backups[s_dir] = (m_path, None, False)

                    order_index, tier = stage_orders[s_dir]
                    stems = get_sequential_stem_indices(s_dir, plugin, order_index)
                    s_dir_str = str(s_dir)
                    prefix_len = len(s_dir_str) + 1
                    for root_walk, _, walk_files in os.walk(s_dir_str):
                        rel_dir = root_walk[prefix_len:]
                        for wf in walk_files:
                            if wf.startswith(".dmm_"):
                                continue
                            rel_p = Path(rel_dir, wf) if rel_dir else Path(wf)
                            rule = (
                                plugin.get_deployment_rule(rel_p)
                                if isinstance(plugin, BaseGamePlugin)
                                and hasattr(plugin, "get_deployment_rule")
                                else None
                            )
                            if rule and rule.strategy.strip().lower() == "ignore":
                                continue
                            r_id = (
                                rule.target_root
                                if rule and isinstance(getattr(rule, "target_root", None), str)
                                else "game_root"
                            )
                            r_id = runtime_targets.get(r_id, r_id)
                            if r_id in resolved_roots:
                                dest_rel = get_deployed_rel_path(
                                    rel_p, plugin, order_index, tier, stems
                                )
                                candidate_targets.append(resolved_roots[r_id] / dest_rel)

                for cand_dest in candidate_targets:
                    _verify_target(cand_dest, create_parents=True)
                    key = relink_transaction.lexical_path_key(cand_dest)
                    if key in backups_by_key or key in new_only_by_key:
                        continue
                    if os.path.lexists(cand_dest):
                        bak_p = relink_transaction.relink_sibling_temp_path(
                            cand_dest, op_id, temp_counter, ".dmm_bak"
                        )
                        temp_counter += 1
                        with relink_transaction.independent_entry_backup_scope(True):
                            relink_transaction.create_entry_backup(cand_dest, bak_p)
                        backups_by_key[key] = (cand_dest, bak_p)
                        backup_evidence_by_key[key] = (
                            relink_transaction.capture_entry_evidence(cand_dest),
                            relink_transaction.capture_entry_evidence(bak_p),
                        )
                    else:
                        new_only_by_key[key] = cand_dest

                if txn_path is not None:
                    db_rollback_payload: dict[str, Any] | None = (
                        {
                            "game_id": game_domain,
                            "profile_id": profile_id,
                            "overwrites": prior_overwrites,
                        }
                        if prior_overwrites is not None
                        else None
                    )
                    entry_backup_records: list[dict[str, Any]] = []
                    for entry_key, (orig_p, bak_p) in backups_by_key.items():
                        rec: dict[str, Any] = {
                            "target_path": str(orig_p),
                            "backup_path": str(bak_p),
                        }
                        if entry_key in backup_evidence_by_key:
                            orig_ev, bak_ev = backup_evidence_by_key[entry_key]
                            rec["original_evidence"] = orig_ev
                            rec["backup_evidence"] = bak_ev
                        entry_backup_records.append(rec)
                    manifest_backup_records: list[dict[str, Any]] = []
                    for sd, (mp, mbak, p_ex) in manifest_backups.items():
                        m_rec: dict[str, Any] = {
                            "staging_dir": str(sd),
                            "staging_dir_resolved": str(staging_resolved[sd]),
                            "manifest_path": str(mp),
                            "backup_path": str(mbak) if mbak is not None else None,
                            "prior_existed": p_ex,
                        }
                        if sd in manifest_evidence_by_dir:
                            m_orig_ev, m_bak_ev = manifest_evidence_by_dir[sd]
                            m_rec["original_evidence"] = m_orig_ev
                            m_rec["backup_evidence"] = m_bak_ev
                        manifest_backup_records.append(m_rec)
                    txn_payload = relink_transaction.build_relink_journal_payload(
                        op_id=op_id,
                        staging_dirs=all_stage_dirs,
                        target_roots=target_roots,
                        entry_backups=entry_backup_records,
                        new_only_targets=list(new_only_by_key.values()),
                        manifest_backups=manifest_backup_records,
                        created_dirs=created_dirs,
                        db_rollback=db_rollback_payload,
                    )
                    _verify_stage(txn_path.parent)
                    atomic_write_json(txn_path, txn_payload, indent=2)
                    txn_written = True

            live_mutated = True
            _apply_overwrite_db_mutations()

            for directory in all_stage_dirs:
                _verify_stage(directory)
                for root, resolved in target_roots:
                    relink_transaction.verify_contained_parent_chain(root, root, resolved)
                order_index, tier = stage_orders[directory]
                stage_mod(
                    directory,
                    deployment_root,
                    plugin=plugin,
                    order_index=order_index,
                    tier=tier,
                    conflict_service=self,
                    game_id=game_domain,
                    profile_id=profile_id,
                    preserve_superseded=directory not in dom_stage_dirs,
                    clear_conflict_cache=False,
                )

            if contested_keys:
                dom_updated_records: dict[tuple[str, str], Any] = {}
                for sd in dom_stage_dirs:
                    m_path = sd / ".dmm_manifest.json"
                    if os.path.lexists(m_path):
                        loaded_dom = DeploymentManifest.load(m_path)
                        if loaded_dom:
                            for dom_rec in loaded_dom.deployed_files:
                                r_id = getattr(dom_rec, "target_root", None) or "game_root"
                                dom_updated_records[
                                    (r_id, PurePosixPath(dom_rec.rel_path).as_posix().casefold())
                                ] = dom_rec
                for key, rel_display in contested_keys.items():
                    r_id, dest_rel, src_file = dom_staged_entries[key]
                    dest_path = resolved_roots_pre[r_id] / dest_rel
                    if not os.path.lexists(dest_path):
                        raise RuntimeError(
                            f"Winning provider '{dominant_id}' failed to deploy '{rel_display}'."
                        )
                    updated_rec = dom_updated_records.get(key)
                    if (
                        updated_rec is None
                        or getattr(updated_rec, "overridden_by", None) is not None
                    ):
                        raise RuntimeError(
                            f"Winning provider '{dominant_id}' does not own deployed "
                            f"'{rel_display}' after conflict resolution."
                        )
                    if dest_path.is_symlink():
                        if dest_path.resolve() != src_file.resolve():
                            raise RuntimeError(
                                f"Deployed symlink '{rel_display}' does not target winning "
                                f"provider '{dominant_id}'."
                            )
                    elif dest_path.is_file():
                        if compute_file_sha256(dest_path) != compute_file_sha256(src_file):
                            raise RuntimeError(
                                f"Deployed copy '{rel_display}' does not match winning "
                                f"provider '{dominant_id}'."
                            )

            if txn_path is not None and txn_written:
                _verify_stage(txn_path.parent)
                txn_path.unlink(missing_ok=True)
                txn_written = False

        except Exception as exc:
            db_restore_failed = False
            db_errors: list[str] = []

            if (
                live_mutated
                and prior_overwrites is not None
                and overwrite_repo is not None
                and hasattr(overwrite_repo, "restore_profile_overwrites")
            ):
                try:
                    overwrite_repo.restore_profile_overwrites(
                        game_domain, profile_id, prior_overwrites
                    )
                except Exception as rb_err:
                    logger.error(
                        "Failed restoring mod_overwrites for %s/%s during rollback: %s",
                        game_domain,
                        profile_id,
                        rb_err,
                    )
                    db_restore_failed = True
                    db_errors.append(f"restore db overwrites: {rb_err}")

            def _match_root(path: Path) -> tuple[Path | None, Path | None]:
                matched = relink_transaction.match_contained_root(path.parent, target_roots)
                return matched if matched is not None else (None, None)

            primary_sdir = txn_path.parent if txn_path is not None else None
            primary_sdir_expected = (
                staging_resolved.get(primary_sdir) if primary_sdir is not None else None
            )
            outcome = relink_transaction.rollback_filesystem_transaction(
                op_id=op_id,
                original_error=exc,
                primary_staging_dir=primary_sdir,
                primary_staging_expected=primary_sdir_expected,
                txn_path=txn_path,
                txn_written=txn_written,
                new_only_entries=(
                    [
                        relink_transaction.RollbackTargetEntry(*_match_root(new_path), new_path)
                        for new_path in new_only_by_key.values()
                    ]
                    if live_mutated
                    else ()
                ),
                backup_entries=[
                    relink_transaction.RollbackBackupEntry(
                        *_match_root(orig_path),
                        orig_path,
                        bak_path,
                        was_mutated=live_mutated,
                        original_evidence=backup_evidence_by_key.get(entry_key, (None, None))[0],
                        backup_evidence=backup_evidence_by_key.get(entry_key, (None, None))[1],
                    )
                    for entry_key, (orig_path, bak_path) in backups_by_key.items()
                ],
                manifest_entries=[
                    relink_transaction.RollbackManifestEntry(
                        staging_dir=sd,
                        staging_dir_resolved=staging_resolved.get(sd),
                        manifest_path=m_path,
                        backup_path=m_bak,
                        prior_existed=prior_existed,
                        was_touched=live_mutated,
                    )
                    for sd, (m_path, m_bak, prior_existed) in manifest_backups.items()
                ],
                created_dirs=[
                    relink_transaction.RollbackTargetEntry(*_match_root(directory), directory)
                    for directory in created_dirs
                ],
                live_mutated=live_mutated,
                extra_errors=db_errors,
                db_rollback=(
                    {
                        "game_id": game_domain,
                        "profile_id": profile_id,
                        "overwrites": prior_overwrites,
                    }
                    if db_restore_failed
                    else None
                ),
            )
            if not outcome.primary_staging_safe and outcome.primary_staging_error is not None:
                exc.add_note(
                    "Conflict journal directory changed during rollback: "
                    f"{outcome.primary_staging_error}"
                )
                self.clear_cache(clear_manifests=True)
                raise exc from outcome.primary_staging_error
            if outcome.restoration_errors:
                exc.add_note(
                    f"Physical conflict rollback errors: {'; '.join(outcome.restoration_errors)}"
                )

            self.clear_cache(clear_manifests=True)
            raise

        committed_entry_backups: list[tuple[Path | None, Path | None, Path]] = []
        for _orig_path, bak_path in backups_by_key.values():
            matched_root = relink_transaction.match_contained_root(bak_path.parent, target_roots)
            if matched_root is not None:
                committed_entry_backups.append((matched_root[0], matched_root[1], bak_path))
            else:
                committed_entry_backups.append((None, None, bak_path))
        relink_transaction.cleanup_committed_backups(
            entry_backups=committed_entry_backups,
            manifest_backups=[
                (sd, staging_resolved.get(sd), m_bak)
                for sd, (_m_path, m_bak, _prior_existed) in manifest_backups.items()
            ],
            verify_containment=True,
        )

        self.clear_cache(clear_manifests=False)
