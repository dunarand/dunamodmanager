"""Remove a game configuration with optional cleanup of its owned data."""

from __future__ import annotations

import logging
import stat
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from dunamodmanager.core.config import AppConfig
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.registry import GamePluginRegistry
from dunamodmanager.core.services.game_removal_journal import (
    GameRemovalJournal,
    lock_game_removal,
)
from dunamodmanager.core.staging import retire_mod_deployment
from dunamodmanager.core.utils.strings import extract_mod_uid_from_staging_dir_name

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class GameRemovalOptions:
    staging: bool = False
    downloads: bool = False
    deployed: bool = False
    prune_database: bool = False


def _game_dirs(root: Path, plugin: BaseGamePlugin) -> set[Path]:
    """Include current and legacy per-game directories without following leaf links."""
    return {
        root / name
        for name in (plugin.game_id, plugin.domain_name, plugin.display_name)
        if name and Path(name).name == name and name not in (".", "..")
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


def _staged_mod_dirs(staging_dirs: list[Path]) -> list[Path]:
    return sorted(
        {
            child
            for directory in staging_dirs
            for child in directory.iterdir()
            if not child.is_symlink()
            and child.is_dir()
            and (
                extract_mod_uid_from_staging_dir_name(child.name)
                or (child / ".dmm_staged").is_file()
                or (child / ".dmm_manifest.json").is_file()
            )
        }
    )


def _overlaps(path: Path, roots: set[Path]) -> bool:
    return any(path.is_relative_to(root) or root.is_relative_to(path) for root in roots)


def _recover(journal: GameRemovalJournal, registry: GamePluginRegistry, config: AppConfig) -> bool:
    pending = journal.pending()
    if pending is None:
        return True
    committed, aliases = pending
    if committed:
        registry.reload_all()
        registry.select_active_game_after_removal(aliases, config=config)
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
    with lock_game_removal(db, wait=False) as acquired:
        if acquired:
            _recover(GameRemovalJournal(db), registry, config)


def recover_game_removal_on_startup() -> None:
    """Open the existing library for recovery before the GTK main loop starts."""
    from dunamodmanager.core.config import config

    if config.db_path.is_file():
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
    with lock_game_removal(db), db.get_deployment_lock(domain):
        journal = GameRemovalJournal(db)
        if not _recover(journal, registry, config):
            raise RuntimeError("Previous game removal backups remain. See the application log.")
        plugin = registry.find_plugin(domain)
        if plugin is None or plugin.domain_name.casefold() != domain.casefold():
            raise ValueError(f"No game configuration for {domain!r}")

        staging_base = config.staging_root.resolve()
        downloads_base = config.downloaded_mods_root.resolve()
        managed_staging = _game_dirs(staging_base, plugin)
        custom_staging = Path(plugin.staging_root) if plugin.staging_root else None
        staging_candidates = managed_staging | ({custom_staging} if custom_staging else set())
        download_candidates = _game_dirs(downloads_base, plugin)
        staging_dirs = (
            _existing_storage_dirs(staging_candidates)
            if options.staging or options.deployed
            else []
        )
        download_dirs = _existing_storage_dirs(download_candidates) if options.downloads else []
        if any(_overlaps(path, download_candidates) for path in staging_dirs) or any(
            _overlaps(path, {candidate.resolve() for candidate in staging_candidates})
            for path in download_dirs
        ):
            raise ValueError("Staging and download storage overlap")

        protected = {
            staging_base,
            downloads_base,
            config.config_dir.resolve(),
            config.data_dir.resolve(),
            config.cache_dir.resolve(),
            db.db_path.resolve(),
        }
        other_storage: set[Path] = set()
        if staging_dirs or download_dirs:
            for installed in registry.get_all_plugins():
                if installed.deployment_root is not None:
                    protected.add(installed.deployment_root.resolve())
                if installed.domain_name != plugin.domain_name:
                    other_storage.update(_game_dirs(staging_base, installed))
                    other_storage.update(_game_dirs(downloads_base, installed))
                    if installed.staging_root:
                        other_storage.add(installed.staging_root.resolve())
            other_storage = {root.resolve() for root in other_storage}

        for storage in staging_dirs + download_dirs:
            if any(root.is_relative_to(storage) for root in protected) or _overlaps(
                storage, other_storage
            ):
                raise ValueError(f"Game storage overlaps another managed location: {storage}")

        mod_dirs = _staged_mod_dirs(staging_dirs)
        targets = (
            {
                key: path.resolve()
                for key, path in plugin.resolve_target_roots(read_only=True).items()
            }
            if mod_dirs
            else {}
        )
        if plugin.deployment_root is None:
            targets.pop("game_root", None)
        known_target_roots = set(plugin.target_roots.keys()) | {"game_root"}
        staging_removals = [path for path in staging_dirs if path in managed_staging]
        staging_removals.extend(path for path in mod_dirs if path.parent not in managed_staging)
        candidates = set(staging_removals if options.staging else []) | set(download_dirs)
        removals = sorted(path for path in candidates if candidates.isdisjoint(path.parents))
        if any(target.is_relative_to(path) for target in targets.values() for path in removals):
            raise ValueError("Game storage contains a deployment target")

        def retire_path(path: Path, root: Path, copy_source: Path | None) -> None:
            # The storage rename already preserves these paths with their tree.
            if not any(path.is_relative_to(storage) for storage in removals):
                journal.move(path, root, copy_source)

        def move_overlay(path: Path) -> None:
            if _overlaps(path.parent.resolve() / path.name, candidates):
                raise ValueError(f"Game storage overlaps the user configuration: {path}")
            journal.move(path, registry.overlay_loader.user_dir.resolve())

        aliases = (plugin.domain_name, plugin.game_id, plugin.display_name)
        journal.begin(aliases)
        finished = False
        try:
            with registry.deleting_plugin(
                domain, config=config, publish_event=publish_event, move_overlay=move_overlay
            ) as deletion_state:
                if not deletion_state:
                    raise FileNotFoundError(f"No user configuration to remove for {domain!r}")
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
                    elif options.deployed and not options.staging:
                        db.mark_deployed_mods_disabled(domain)
                    journal.mark_committed(aliases)
            if (queue := config.state.persistence_queue) is not None:
                queue.flush()
            finished = True
        finally:
            if not finished:
                _recover(journal, registry, config)
        return journal.finish(committed=True)
