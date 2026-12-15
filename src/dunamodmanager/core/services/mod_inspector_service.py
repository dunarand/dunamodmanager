"""Mod inspection service for size calculations, issue analysis, and structure validation."""

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from dunamodmanager.core.config import config as global_config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.staging import get_mod_staging_dir

logger = logging.getLogger(__name__)


class ModInspectorService:
    """Service handling mod size calculation, issue detection, and structural inspection."""

    def __init__(
        self,
        db: DatabaseManager | None = None,
        manager: Any | None = None,
        config_provider: Any | None = None,
        staging_dir_fn: Callable[[str, str, str], Path] | None = None,
    ) -> None:
        self.db = db
        self._manager = manager
        self._config_provider = config_provider
        self._staging_dir_fn = staging_dir_fn
        self._vanilla_dirs_cache: dict[str, set[str]] = {}

    @property
    def config(self) -> Any:
        if callable(self._config_provider):
            return self._config_provider()
        if self._config_provider is not None:
            return self._config_provider
        if self._manager and hasattr(self._manager, "config"):
            return self._manager.config
        return global_config

    def _get_staging_dir(self, game_name: str, mod_uid: str, title: str) -> Path:
        if self._staging_dir_fn:
            return self._staging_dir_fn(game_name, mod_uid, title)
        return get_mod_staging_dir(game_name, mod_uid, title)

    def calculate_mod_sizes(
        self,
        game_name: str,
        mod_uid: str,
        title: str,
        files: list[dict[str, Any]],
        active_status: str,
    ) -> tuple[int, int]:
        """Calculate total archive and staged directory sizes in bytes.

        Returns:
            (archive_size_bytes, staged_size_bytes)
        """
        # Archive size
        archive_size = 0
        game_domain = get_game_domain(game_name)
        download_dir = self.config.get_game_download_dir(game_domain)
        for f in files:
            f_name = f.get("file_name")
            if f_name:
                f_path = download_dir / f_name
                try:
                    archive_size += f_path.stat().st_size
                except FileNotFoundError:
                    continue
                except OSError as e:
                    logger.debug("Failed to calculate archive size for %s: %s", f_path, e)

        # Staged size
        staged_size = 0
        if active_status in (ModStatus.STAGED, ModStatus.ENABLED):
            mod_dir = self._get_staging_dir(game_name, str(mod_uid), title)
            if mod_dir.exists():
                try:
                    for p in mod_dir.rglob("*"):
                        if p.is_file():
                            staged_size += p.stat().st_size
                except Exception as e:
                    logger.debug("Failed to calculate staged size for %s: %s", mod_dir, e)

        return archive_size, staged_size

    def get_unrecognized_items(self, game_name: str, mod_uid: str, title: str) -> list[str]:
        """
        Returns a list of top-level folder and file names in the mod's staged
        directory that do not match recognized game directories, accepted
        plugin patterns, or allowed custom paths, or are archive files (.zip,
        .7z, .rar) requiring manual extraction.
        """
        mod_dir = self._get_staging_dir(game_name, mod_uid, title)
        if not mod_dir.exists():
            return []

        plugin = plugin_registry.get_plugin(game_name)
        game_domain = get_game_domain(game_name)
        custom_allowed = set(plugin.allowed_custom_folders)

        unrecognized = [
            item for item in plugin.validate_mod_structure(mod_dir) if item not in custom_allowed
        ]
        if not unrecognized:
            return []

        deployment_root = plugin.deployment_root
        if deployment_root and deployment_root.exists():
            if game_domain not in self._vanilla_dirs_cache:
                try:
                    dirs = {d.name for d in deployment_root.iterdir() if d.is_dir()}
                    self._vanilla_dirs_cache[game_domain] = dirs
                except OSError as e:
                    logger.debug("Failed to inspect vanilla dirs at %s: %s", deployment_root, e)
            vanilla_dirs = self._vanilla_dirs_cache.get(game_domain, set())
            unrecognized = [item for item in unrecognized if item not in vanilla_dirs]

        return sorted(unrecognized)

    def get_mod_issues(self, game_name: str, mod_uid: str, title: str) -> dict[str, Any]:
        """
        Analyzes a staged mod directory for packaging and structural issues:
        - is_fomod: bool
        - nested_archives: list[str]
        - unrecognized_items: list[str]
        - has_deployable_files: bool
        """
        plugin = plugin_registry.get_plugin(game_name)
        staging_dir = self._get_staging_dir(game_name, mod_uid, title)
        issues = plugin.check_mod_issues(staging_dir)

        custom_allowed = set(plugin.allowed_custom_folders)
        issues["unrecognized_items"] = [
            item for item in issues["unrecognized_items"] if item not in custom_allowed
        ]

        return issues

    def validate_mod_structure(self, game_name: str, mod_uid: str, title: str) -> bool:
        """
        Validates if the mod's top-level directories and files match the
        vanilla game's structure or user-allowed folders/files.
        """
        return len(self.get_unrecognized_items(game_name, mod_uid, title)) == 0

    def allow_custom_folders(self, game_name: str, folders: list[str]) -> None:
        """Records custom folders or files as allowed for a game in its plugin."""
        plugin = plugin_registry.get_plugin(game_name)
        for folder in folders:
            clean_name = folder.rstrip("/")
            if clean_name not in plugin.allowed_custom_folders:
                plugin.allowed_custom_folders.append(clean_name)
        plugin_registry.save_plugin(plugin)

    def scan_game(self, game_name: str, path: Path | str | None = None) -> int:
        """Scan and cache vanilla game directory entries. Returns count of cached items."""
        game_domain = get_game_domain(game_name)
        deployment_root = Path(path) if path else None
        if not deployment_root or not deployment_root.exists():
            plugin = plugin_registry.find_plugin(game_name)
            if plugin and plugin.deployment_root and plugin.deployment_root.exists():
                deployment_root = plugin.deployment_root

        if not deployment_root or not deployment_root.exists():
            return 0

        try:
            dirs = {d.name for d in deployment_root.iterdir() if d.is_dir()}
            self._vanilla_dirs_cache[game_domain] = dirs
            return len(dirs)
        except OSError as e:
            logger.debug("Failed to scan vanilla game directory at %s: %s", deployment_root, e)
            return 0
