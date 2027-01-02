"""Remove a game configuration with optional cleanup of its owned data."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import stat
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from dunamodmanager.core.config import AppConfig
    from dunamodmanager.core.db.manager import DatabaseManager
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.registry import GamePluginRegistry
    from dunamodmanager.core.services.game_removal_journal import GameRemovalJournal

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class GameRemovalOptions:
    staging: bool = False
    downloads: bool = False
    deployed: bool = False
    prune_database: bool = False


@dataclass(frozen=True, slots=True)
class _LibraryOwnership:
    other_retained_games: frozenset[str]
    owned_mod_uids: frozenset[str]
    other_mod_uids: frozenset[str]
    owned_archive_names: frozenset[str]
    has_active_db_mods: bool


def _is_safe_name(name: str | None) -> bool:
    return bool(
        name
        and Path(name).name == name
        and name not in (".", "..")
        and "/" not in name
        and "\\" not in name
    )


def _is_regular_file(path: Path) -> bool:
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except OSError:
        return False


def _canonical_game_dirs(root: Path, plugin: BaseGamePlugin) -> set[Path]:
    """Return canonical per-game directories for the plugin's domain and game ID."""
    return {root / name for name in (plugin.domain_name, plugin.game_id) if _is_safe_name(name)}


def _all_known_game_dirs(root: Path, plugin: BaseGamePlugin) -> set[Path]:
    """Include domain, game ID, and display-name directories for protecting other games."""
    return {
        root / name
        for name in (plugin.game_id, plugin.domain_name, plugin.display_name)
        if _is_safe_name(name)
    }


def _existing_storage_dirs(paths: set[Path]) -> list[Path]:
    result = []
    for path in sorted(paths):
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(mode):
            raise NotADirectoryError(path)
        result.append(path.resolve())
    return result


def _load_library_ownership(db: DatabaseManager, plugin: BaseGamePlugin) -> _LibraryOwnership:
    """Snapshot retained game ownership records across DB tables before removal planning."""
    from dunamodmanager.core.models.enums import ModStatus
    from dunamodmanager.core.models.mod_identity import normalize_game_domain

    normalized_domain = normalize_game_domain(plugin.domain_name)
    self_keys = {
        key.casefold() for key in (normalized_domain, plugin.domain_name, plugin.game_id) if key
    }
    other_games: set[str] = set()
    owned_uids: set[str] = set()
    other_uids: set[str] = set()
    owned_archives: set[str] = set()
    active_statuses = (str(ModStatus.ENABLED), str(ModStatus.ACTIVE_TOOL))
    has_active = False

    with db.get_connection() as conn:
        for query in (
            "SELECT DISTINCT game_domain FROM mod_identities",
            "SELECT DISTINCT game_id FROM local_files",
            "SELECT DISTINCT game_id FROM downloaded_archives",
            "SELECT DISTINCT game_id FROM mod_metadata",
            "SELECT DISTINCT game_id FROM mod_profiles",
            "SELECT DISTINCT game_id FROM mod_user_options",
        ):
            for row in conn.execute(query).fetchall():
                value = row[0]
                if isinstance(value, str) and value and value.casefold() not in self_keys:
                    other_games.add(value)

        for row in conn.execute("SELECT mod_uid, game_domain FROM mod_identities").fetchall():
            uid = str(row["mod_uid"]).strip().lower()
            if str(row["game_domain"]).casefold() == normalized_domain.casefold():
                owned_uids.add(uid)
            else:
                other_uids.add(uid)

        for query in (
            "SELECT DISTINCT file_name FROM local_files WHERE game_id = ?",
            "SELECT DISTINCT file_name FROM downloaded_archives WHERE game_id = ?",
        ):
            for row in conn.execute(query, (normalized_domain,)).fetchall():
                name = row[0]
                if isinstance(name, str) and _is_safe_name(name):
                    owned_archives.add(name)

        has_active = (
            conn.execute(
                "SELECT 1 FROM local_files WHERE game_id = ? AND status IN (?, ?) LIMIT 1",
                (normalized_domain, *active_statuses),
            ).fetchone()
            is not None
        )

    return _LibraryOwnership(
        other_retained_games=frozenset(other_games),
        owned_mod_uids=frozenset(owned_uids),
        other_mod_uids=frozenset(other_uids),
        owned_archive_names=frozenset(owned_archives),
        has_active_db_mods=has_active,
    )


def _is_verified_staged_dir(
    child: Path,
    ownership: _LibraryOwnership,
    *,
    canonical_parent: bool,
) -> bool:
    """Verify whether a child directory belongs to this game's staging inventory."""
    from dunamodmanager.core.utils.strings import extract_mod_uid_from_staging_dir_name

    name_uid = extract_mod_uid_from_staging_dir_name(child.name).lower()
    if canonical_parent:
        return (
            os.path.lexists(child / ".dmm_manifest.json")
            or os.path.lexists(child / ".dmm_staged")
            or bool(name_uid and name_uid in ownership.owned_mod_uids)
        )

    # Custom or legacy directories require both identity agreement and staging evidence.
    if name_uid and (
        name_uid in ownership.other_mod_uids or name_uid not in ownership.owned_mod_uids
    ):
        return False

    manifest_path = child / ".dmm_manifest.json"
    marker_path = child / ".dmm_staged"
    has_manifest = _is_regular_file(manifest_path)
    has_marker = _is_regular_file(marker_path)
    if not has_manifest and not has_marker:
        return False

    if has_manifest:
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        except OSError, ValueError, TypeError:
            return False
        if not isinstance(raw, dict):
            return False
        raw_uid = str(raw.get("mod_uid") or "").strip().lower()
        if raw_uid and raw_uid in ownership.other_mod_uids:
            return False
        archive_name = str(raw.get("file_name") or "").strip()
        if raw_uid in ownership.owned_mod_uids:
            return True
        return bool(archive_name and archive_name in ownership.owned_archive_names)

    try:
        marker_name = marker_path.read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return bool(marker_name and marker_name in ownership.owned_archive_names)


def _staged_mod_dirs(
    staging_dirs: list[Path],
    canonical_staging_resolved: set[Path],
    ownership: _LibraryOwnership,
) -> list[Path]:
    result: set[Path] = set()
    for directory in staging_dirs:
        is_canonical = directory in canonical_staging_resolved
        for child in directory.iterdir():
            if child.is_symlink() or not child.is_dir():
                continue
            if _is_verified_staged_dir(child, ownership, canonical_parent=is_canonical):
                result.add(child)
    return sorted(result)


def _legacy_download_has_ownership(directory: Path, ownership: _LibraryOwnership) -> bool:
    """Require at least one DB-owned regular archive file before selecting a legacy folder."""
    if not ownership.owned_archive_names:
        return False
    for child in directory.iterdir():
        if child.name in ownership.owned_archive_names and _is_regular_file(child):
            return True
    return False


def _legacy_staging_has_ownership(directory: Path, ownership: _LibraryOwnership) -> bool:
    """Require at least one verified staged mod belonging to this game in a legacy folder."""
    for child in directory.iterdir():
        if child.is_symlink() or not child.is_dir():
            continue
        if _is_verified_staged_dir(child, ownership, canonical_parent=False):
            return True
    return False


def _settle_pending_relink_recovery(db: DatabaseManager, staging_dirs: list[Path]) -> None:
    """Replay pending relink journals for this game's staging directories before removal."""
    from dunamodmanager.core.services.relink_transaction import (
        RELINK_RECOVERY_PREFIX,
        RELINK_TXN_PREFIX,
        replay_interrupted_relink_journals,
    )

    txn_dirs: list[Path] = []
    scan_dirs: list[Path] = []
    for sdir in staging_dirs:
        scan_dirs.append(sdir)
        for child in sorted(sdir.iterdir()):
            if child.is_symlink() or not child.is_dir():
                continue
            scan_dirs.append(child)
            if any(child.glob(f"{RELINK_TXN_PREFIX}*.json")):
                txn_dirs.append(child)

    if txn_dirs:
        replay_interrupted_relink_journals(txn_dirs, db=db)

    for directory in scan_dirs:
        if any(directory.glob(f"{RELINK_TXN_PREFIX}*.json")) or any(
            directory.glob(f"{RELINK_RECOVERY_PREFIX}*.json")
        ):
            raise RuntimeError(
                f"Incomplete relink recovery remains in {directory}. "
                "Resolve it before removing the game."
            )


def _verify_required_target_roots(
    mod_dirs: list[Path],
    targets: dict[str, Path],
    plugin: BaseGamePlugin,
    *,
    has_active_db_mods: bool,
) -> None:
    """Fail before mutating anything if a required deployment target root is offline."""
    from dunamodmanager.core.plugins.models import DeploymentManifest

    required_roots: set[Path] = set()
    for mod_dir in mod_dirs:
        manifest_path = mod_dir / ".dmm_manifest.json"
        try:
            manifest_mode = manifest_path.lstat().st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(manifest_mode):
            continue
        manifest = DeploymentManifest.from_json(manifest_path.read_text(encoding="utf-8"))
        for record in manifest.deployed_files:
            if record.strategy == "superseded":
                continue
            root = targets.get(record.target_root)
            if root is not None:
                required_roots.add(root)
            elif record.target_root == "game_root" and plugin.deployment_root is None:
                recorded_root = record.physical_root or manifest.deployment_root
                if recorded_root:
                    raise OSError(
                        f"Deployment target root 'game_root' is unconfigured while manifest "
                        f"in {mod_dir} still references {recorded_root}"
                    )
    if not mod_dirs and has_active_db_mods and plugin.deployment_root is not None:
        required_roots.add(plugin.deployment_root.resolve())

    for root in sorted(required_roots):
        try:
            mode = root.stat().st_mode
        except OSError as exc:
            raise OSError(f"Deployment target root is unavailable: {root}") from exc
        if not stat.S_ISDIR(mode):
            raise NotADirectoryError(f"Deployment target root is not a directory: {root}")


def _overlaps(path: Path, roots: set[Path]) -> bool:
    return any(path.is_relative_to(root) or root.is_relative_to(path) for root in roots)


def _recover(journal: GameRemovalJournal, registry: GamePluginRegistry, config: AppConfig) -> bool:
    pending = journal.pending()
    if pending is None:
        return True
    committed, aliases, selection_done = pending
    if committed:
        registry.reload_all()
        if not selection_done:
            primary_domain = aliases[0] if aliases else ""
            existing = registry.find_plugin(primary_domain) if primary_domain else None
            reinstalled = (
                existing is not None
                and existing.domain_name.casefold() == primary_domain.casefold()
            )
            if not reinstalled:
                registry.select_active_game_after_removal(aliases, config=config)
                if (queue := config.state.persistence_queue) is not None:
                    queue.flush()
            journal.mark_selection_done(aliases)
    complete = journal.finish(committed=committed)
    if not committed:
        if not complete:
            raise RuntimeError("Game removal rollback incomplete. Backups retained for recovery.")
        registry.reload_all()
    return complete


def recover_game_removal(
    registry: GamePluginRegistry, config: AppConfig, db: DatabaseManager
) -> None:
    """Recover before loading the desktop library. A running removal owns its journal."""
    from dunamodmanager.core.services.game_removal_journal import (
        GameRemovalJournal,
        lock_game_removal,
    )

    with lock_game_removal(db, wait=False) as acquired:
        if acquired:
            _recover(GameRemovalJournal(db), registry, config)


def _has_pending_game_removal_journal(db_path: Path) -> bool:
    """Cheap read-only SQLite probe to avoid initializing DB/plugins when no journal exists."""
    try:
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.5)) as conn:
            row = conn.execute(
                "SELECT 1 FROM game_removal_journal WHERE position = 0 LIMIT 1"
            ).fetchone()
            return row is not None
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return False
        return True
    except sqlite3.Error, OSError:
        return True


def recover_game_removal_on_startup() -> None:
    """Open the existing library for recovery before the GTK main loop starts."""
    from dunamodmanager.core.config import config

    if not config.db_path.is_file():
        return
    if not _has_pending_game_removal_journal(config.db_path):
        return
    from dunamodmanager.core.db.manager import DatabaseManager
    from dunamodmanager.core.plugins.registry import plugin_registry

    with closing(DatabaseManager(config.db_path)) as db:
        recover_game_removal(plugin_registry, config, db)


def remove_game(
    registry: GamePluginRegistry,
    config: AppConfig,
    db: DatabaseManager,
    domain: str,
    options: GameRemovalOptions,
    *,
    publish_event: bool = True,
) -> bool:
    """Remove the selected data and report whether all temporary backups were erased."""
    from dunamodmanager.core.services.game_removal_journal import (
        GameRemovalJournal,
        lock_game_removal,
    )

    with lock_game_removal(db), db.get_deployment_lock(domain):
        journal = GameRemovalJournal(db)
        if not _recover(journal, registry, config):
            raise RuntimeError("Previous game removal backups remain. See the application log.")
        plugin = registry.find_plugin(domain)
        if plugin is None or plugin.domain_name.casefold() != domain.casefold():
            raise ValueError(f"No game configuration for {domain!r}")

        ownership = _load_library_ownership(db, plugin)
        staging_base = config.staging_root.resolve()
        downloads_base = config.downloaded_mods_root.resolve()
        canonical_staging = _canonical_game_dirs(staging_base, plugin)
        canonical_downloads = _canonical_game_dirs(downloads_base, plugin)
        custom_staging = Path(plugin.staging_root) if plugin.staging_root else None
        canonical_names = {
            name for name in (plugin.domain_name, plugin.game_id) if _is_safe_name(name)
        }

        protected = {
            staging_base,
            downloads_base,
            config.config_dir.resolve(),
            config.data_dir.resolve(),
            config.cache_dir.resolve(),
            db.db_path.resolve(),
        }
        other_storage: set[Path] = set()
        other_game_names: set[str] = {name.casefold() for name in ownership.other_retained_games}
        for other_id in ownership.other_retained_games:
            if _is_safe_name(other_id):
                other_storage.add((staging_base / other_id).resolve())
                other_storage.add((downloads_base / other_id).resolve())
        for installed in registry.get_all_plugins():
            if installed.deployment_root is not None:
                protected.add(installed.deployment_root.resolve())
            if installed.domain_name != plugin.domain_name:
                other_storage.update(
                    root.resolve() for root in _all_known_game_dirs(staging_base, installed)
                )
                other_storage.update(
                    root.resolve() for root in _all_known_game_dirs(downloads_base, installed)
                )
                if installed.staging_root:
                    other_storage.add(installed.staging_root.resolve())
                for alias in (installed.domain_name, installed.game_id, installed.display_name):
                    if alias:
                        other_game_names.add(alias.casefold())

        legacy_allowed = (
            _is_safe_name(plugin.display_name)
            and plugin.display_name not in canonical_names
            and plugin.display_name.casefold() not in other_game_names
        )

        primary_staging_candidates = canonical_staging | (
            {custom_staging} if custom_staging is not None else set()
        )
        if custom_staging is not None and (options.staging or options.deployed):
            try:
                custom_mode = custom_staging.lstat().st_mode
            except OSError as exc:
                raise OSError(f"Staging root is unavailable: {custom_staging}") from exc
            if not stat.S_ISDIR(custom_mode):
                raise NotADirectoryError(custom_staging)

        staging_dirs = (
            _existing_storage_dirs(primary_staging_candidates)
            if options.staging or options.deployed
            else []
        )
        download_dirs = _existing_storage_dirs(canonical_downloads) if options.downloads else []

        # Include a legacy display-name directory only when it does not collide with
        # any active or retained game and contains verified ownership evidence.
        if legacy_allowed and (options.staging or options.deployed):
            legacy_stage_paths = _existing_storage_dirs({staging_base / plugin.display_name})
            for candidate in legacy_stage_paths:
                if (
                    not any(root.is_relative_to(candidate) for root in protected)
                    and not _overlaps(candidate, other_storage)
                    and _legacy_staging_has_ownership(candidate, ownership)
                ):
                    staging_dirs.append(candidate)

        if legacy_allowed and options.downloads:
            legacy_dl_paths = _existing_storage_dirs({downloads_base / plugin.display_name})
            for candidate in legacy_dl_paths:
                if (
                    not any(root.is_relative_to(candidate) for root in protected)
                    and not _overlaps(candidate, other_storage)
                    and _legacy_download_has_ownership(candidate, ownership)
                ):
                    download_dirs.append(candidate)

        all_staging_candidates = {p.resolve() for p in primary_staging_candidates}
        all_download_candidates = {p.resolve() for p in canonical_downloads}
        if any(_overlaps(path, all_download_candidates) for path in staging_dirs) or any(
            _overlaps(path, all_staging_candidates) for path in download_dirs
        ):
            raise ValueError("Staging and download storage overlap")

        for storage in staging_dirs + download_dirs:
            if any(root.is_relative_to(storage) for root in protected) or _overlaps(
                storage, other_storage
            ):
                raise ValueError(f"Game storage overlaps another managed location: {storage}")

        # Settle pending relink recovery under the game lock before planning removal.
        if staging_dirs:
            _settle_pending_relink_recovery(db, staging_dirs)

        canonical_staging_resolved = {p.resolve() for p in canonical_staging}
        mod_dirs = _staged_mod_dirs(staging_dirs, canonical_staging_resolved, ownership)

        targets = (
            {
                key: path.resolve()
                for key, path in plugin.resolve_target_roots(read_only=True).items()
            }
            if (options.staging or options.downloads or options.deployed)
            else {}
        )
        if plugin.deployment_root is None:
            targets.pop("game_root", None)
        known_target_roots = set(plugin.target_roots.keys()) | {"game_root"}

        if options.staging or options.deployed:
            _verify_required_target_roots(
                mod_dirs,
                targets,
                plugin,
                has_active_db_mods=ownership.has_active_db_mods,
            )
            if not staging_dirs and ownership.has_active_db_mods:
                for root in targets.values():
                    try:
                        if root.is_dir() and next(root.iterdir(), None) is not None:
                            raise OSError(
                                "Staging storage is unavailable while deployed files remain "
                                f"in {root}"
                            )
                    except OSError:
                        raise

        # Protect every resolved deployment target against all destructive options.
        for dl_dir in download_dirs:
            if any(
                target.is_relative_to(dl_dir) or dl_dir.is_relative_to(target)
                for target in targets.values()
            ):
                raise ValueError("Game storage contains a deployment target")

        download_file_removals: list[Path] = []
        removed_archive_names: set[str] = set()
        for dl_dir in download_dirs:
            for child in sorted(dl_dir.iterdir()):
                if child.name in ownership.owned_archive_names and _is_regular_file(child):
                    download_file_removals.append(child.parent.resolve() / child.name)
                    removed_archive_names.add(child.name)

        staging_removals = [path for path in staging_dirs if path in canonical_staging_resolved]
        staging_removals.extend(
            path for path in mod_dirs if path.parent not in canonical_staging_resolved
        )
        active_staging_removals = staging_removals if options.staging else []
        if any(
            target.is_relative_to(path) or path.is_relative_to(target)
            for target in targets.values()
            for path in active_staging_removals
        ):
            raise ValueError("Game storage contains a deployment target")

        candidates = set(active_staging_removals) | set(download_file_removals)
        removals = sorted(path for path in candidates if candidates.isdisjoint(path.parents))

        def retire_path(path: Path, root: Path, copy_source: Path | None) -> None:
            # The storage rename already preserves these paths with their tree.
            if not any(path.is_relative_to(storage) for storage in removals):
                journal.move(path, root, copy_source)

        def move_overlay(path: Path) -> None:
            if _overlaps(path.parent.resolve() / path.name, candidates):
                raise ValueError(f"Game storage overlaps the user configuration: {path}")
            journal.move(path, registry.overlay_loader.user_dir.resolve())

        tools_yaml_roots: list[Path] = []
        seen_roots: set[Path] = set()
        for raw_root in (registry.overlay_loader.user_dir, config.config_dir / "plugins"):
            try:
                resolved_root = raw_root.resolve(strict=True)
            except OSError:
                continue
            if resolved_root not in seen_roots and resolved_root.is_dir():
                seen_roots.add(resolved_root)
                tools_yaml_roots.append(resolved_root)

        from dunamodmanager.core.services.tool_config_loader import (
            ToolConfigLoader,
            find_user_tools_yamls,
        )
        from dunamodmanager.core.staging import retire_mod_deployment

        tools_yaml_targets: list[tuple[Path, Path]] = []
        seen_tools_yamls: set[Path] = set()
        id_keys = (plugin.domain_name, plugin.game_id)
        for tools_root in tools_yaml_roots:
            for tools_yaml in find_user_tools_yamls(tools_root, id_keys):
                if tools_yaml not in seen_tools_yamls:
                    seen_tools_yamls.add(tools_yaml)
                    tools_yaml_targets.append((tools_yaml, tools_root))

        aliases = (plugin.domain_name, plugin.game_id, plugin.display_name)
        journal.begin(aliases)
        finished = False
        try:
            with registry.deleting_plugin(
                domain, config=config, publish_event=publish_event, move_overlay=move_overlay
            ) as deletion_state:
                if not deletion_state:
                    raise FileNotFoundError(f"No user configuration to remove for {domain!r}")
                for tools_yaml, tools_root in tools_yaml_targets:
                    if _overlaps(tools_yaml, candidates):
                        raise ValueError(
                            f"Game storage overlaps the user tool configuration: {tools_yaml}"
                        )
                    journal.move(tools_yaml, tools_root)
                for mod_dir in mod_dirs:
                    retire_mod_deployment(
                        mod_dir,
                        targets,
                        remove_deployed=options.deployed,
                        retire_path=retire_path,
                        known_target_roots=known_target_roots,
                        plugin=plugin,
                    )
                for path in removals:
                    journal.move(path, path.parent)
                with db.get_connection():
                    if options.prune_database:
                        db.prune_game(domain)
                    elif options.deployed and options.staging:
                        db.mods.maintenance.reconcile_removed_game_statuses(
                            domain,
                            staging_removed=True,
                            deployed_removed=True,
                            removed_archives=removed_archive_names,
                        )
                    elif options.deployed and not options.staging:
                        db.mark_deployed_mods_disabled(domain)
                        if removed_archive_names:
                            db.mods.maintenance.reconcile_removed_game_statuses(
                                domain,
                                staging_removed=False,
                                deployed_removed=False,
                                removed_archives=removed_archive_names,
                            )
                    elif options.staging or removed_archive_names:
                        db.mods.maintenance.reconcile_removed_game_statuses(
                            domain,
                            staging_removed=options.staging,
                            deployed_removed=False,
                            removed_archives=removed_archive_names,
                        )
                    journal.mark_committed(aliases)
            if (queue := config.state.persistence_queue) is not None:
                queue.flush()
            journal.mark_selection_done(aliases)
            finished = True
        finally:
            if not finished:
                _recover(journal, registry, config)
        cleanup_ok = journal.finish(committed=True)
        for tools_yaml, tools_root in tools_yaml_targets:
            parent_dir = tools_yaml.parent
            if (
                parent_dir != tools_root
                and parent_dir.is_relative_to(tools_root)
                and not parent_dir.is_symlink()
            ):
                try:
                    parent_dir.rmdir()
                except OSError as exc:
                    logger.debug("User plugin directory retained at %s: %s", parent_dir, exc)
        if tools_yaml_targets:
            ToolConfigLoader.clear_all_caches()
        if options.staging or options.prune_database:
            from dunamodmanager.core.services.profile_service import prune_game_staging_snapshots

            prune_game_staging_snapshots(domain, data_dir=config.data_dir)
        return cleanup_ok
