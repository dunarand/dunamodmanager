"""Log discovery service for scanning and filtering game and framework logs."""

import fnmatch
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from dunamodmanager.core.models.game_logs import LogTimeWindow
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.paths import get_resolved_game_logs

logger = logging.getLogger(__name__)

# File patterns to match when discovering logs in directories
_LOG_FILE_PATTERNS = (
    "*.log",
    "*.log.old",
    "*log*.txt",
    "CrashInfo*.json",
    "*crash*.json",
    "*report*.json",
)
_TEMP_LOG_FILE_PATTERNS = ("*crash*.json", "*report*.json", "CrashInfo*.xml")

# Common game settings/metadata JSON files to strictly ignore
_EXCLUDED_JSON_NAMES = {
    "config.json",
    "persistent.json",
    "bindings.json",
    "usersettings.json",
    "settings.json",
    "metadata.json",
}


class LogDiscoveryService:
    """Discovers and filters game engine and mod framework log files."""

    def __init__(
        self, registry: Any = None, *, read_only: bool = False, logs_dir: Path | None = None
    ) -> None:
        if registry is None:
            from dunamodmanager.core.plugins.registry import plugin_registry

            registry = plugin_registry
        self._registry = registry
        self._read_only = read_only
        self._logs_dir = logs_dir

    def get_plugin(self, game_name: str) -> BaseGamePlugin:
        """Dynamically resolves game plugin by game name or identifier."""
        return self._registry.get_plugin(game_name)

    def scan_candidate_files(
        self, plugin: BaseGamePlugin, *, limit: int | None = None, selected_category: str = "all"
    ) -> list[tuple[Path, str]]:
        """
        Scans all resolved engine and mod log directories and files.
        Returns list of (resolved_path, category) where category is 'engine' or 'mod'.
        """
        resolved_logs = get_resolved_game_logs(
            plugin, read_only=self._read_only, include_patterns=True
        )
        candidates: list[tuple[Path, str]] = []
        seen_paths: set[Path] = set()

        allowed_roots: list[Path] = []
        if self._read_only:
            if plugin.deployment_root:
                allowed_roots.append(plugin.deployment_root.resolve())
            from dunamodmanager.core.plugins.paths import find_proton_prefix, get_xdg_directory

            prefix = find_proton_prefix(plugin, allow_simulation=False)
            if prefix:
                allowed_roots.append(prefix.resolve())
            for var in (
                "XDG_DATA_HOME",
                "XDG_CONFIG_HOME",
                "XDG_STATE_HOME",
                "XDG_CACHE_HOME",
                "HOME",
            ):
                allowed_roots.append(get_xdg_directory(var).resolve())

        def _check_containment(path: Path) -> None:
            if not self._read_only:
                return
            res = path.resolve()
            if not any(res.is_relative_to(root) for root in allowed_roots):
                from dunamodmanager.core.i18n import translate
                from dunamodmanager.core.observation import ObservationError

                raise ObservationError("unsafe_path", translate("cli.inspect.unsafe_path"))

        for category in ("engine", "mod"):
            if selected_category not in ("all", category):
                continue
            for entry in resolved_logs.get(category, []):
                p: Path | None = entry.get("path")
                if p is None:
                    continue
                try:
                    if not p.exists():
                        continue
                except OSError:
                    continue

                if p.is_symlink():
                    _check_containment(p)
                    continue

                _check_containment(p)

                pattern: str | None = entry.get("pattern")
                if not pattern and p.is_file() and not p.is_symlink():
                    if p not in seen_paths:
                        if p.name.lower() in _EXCLUDED_JSON_NAMES:
                            continue
                        seen_paths.add(p)
                        candidates.append((p, category))
                        if limit is not None and len(candidates) >= limit:
                            return candidates
                elif p.is_dir():
                    try:
                        is_temp_dir = p.name.lower() in ("temp", "tmp")
                        patterns = (
                            (pattern,)
                            if pattern
                            else (_TEMP_LOG_FILE_PATTERNS if is_temp_dir else _LOG_FILE_PATTERNS)
                        )
                        if self._read_only:
                            matches = (
                                f
                                for f in p.iterdir()
                                if any(fnmatch.fnmatch(f.name, pat) for pat in patterns)
                            )
                        else:
                            matches = (f for pattern in patterns for f in p.glob(pattern))
                        for file_path in matches:
                            try:
                                if file_path.is_symlink():
                                    _check_containment(file_path)
                                    continue
                                _check_containment(file_path)
                                if (
                                    file_path.is_file()
                                    and not file_path.is_symlink()
                                    and file_path not in seen_paths
                                ):
                                    if file_path.name.lower() in _EXCLUDED_JSON_NAMES:
                                        continue
                                    seen_paths.add(file_path)
                                    candidates.append((file_path, category))
                                    if limit is not None and len(candidates) >= limit:
                                        return candidates
                            except OSError:
                                continue
                    except (OSError, PermissionError) as err:
                        if self._read_only:
                            raise
                        logger.warning("Error scanning log directory %s: %s", p, err)

        if plugin.domain_name and selected_category in ("all", "mod"):
            logs_dir = self._logs_dir
            if logs_dir is None:
                from dunamodmanager.core.config import config

                logs_dir = config.logs_dir
            for log_file in (
                logs_dir / "launch" / f"{plugin.domain_name}.log",
                logs_dir / "launch" / f"{plugin.domain_name}.log.old",
            ):
                try:
                    if (
                        log_file.is_file()
                        and not log_file.is_symlink()
                        and log_file not in seen_paths
                    ):
                        seen_paths.add(log_file)
                        candidates.append((log_file, "mod"))
                        if limit is not None and len(candidates) >= limit:
                            return candidates
                except OSError:
                    continue

        return candidates

    def calculate_cutoff(
        self,
        time_window: LogTimeWindow,
        candidate_files: list[Path],
        last_launch_time: datetime | None = None,
        now: datetime | None = None,
    ) -> datetime | None:
        """
        Calculates the mtime cutoff timestamp based on the selected time window mode.
        """
        if time_window == LogTimeWindow.ALL:
            return None

        current_time = now if now is not None else datetime.now()

        if time_window == LogTimeWindow.LAST_15M:
            return current_time - timedelta(minutes=15)
        if time_window == LogTimeWindow.LAST_1H:
            return current_time - timedelta(hours=1)
        if time_window == LogTimeWindow.LAST_24H:
            return current_time - timedelta(hours=24)

        # LogTimeWindow.LATEST_SESSION: Smart hybrid auto-detection
        if last_launch_time is not None:
            return last_launch_time

        # Fallback clustering: find newest mtime and cluster files within 2 hours
        newest_mtime: float | None = None
        for file_path in candidate_files:
            try:
                mtime = file_path.stat().st_mtime
                if newest_mtime is None or mtime > newest_mtime:
                    newest_mtime = mtime
            except OSError as e:
                logger.debug("Failed reading mtime for %s during log discovery: %s", file_path, e)
                continue

        if newest_mtime is not None:
            latest_dt = datetime.fromtimestamp(newest_mtime)
            return latest_dt - timedelta(hours=2)

        return None

    def discover_logs(
        self,
        game_name: str,
        time_window: LogTimeWindow = LogTimeWindow.LATEST_SESSION,
        last_launch_time: datetime | None = None,
    ) -> tuple[list[Path], datetime | None, list[dict[str, Any]]]:
        """
        Discovers all log files for game_name satisfying the time_window cutoff.
        Returns:
            - list of valid log Paths meeting the cutoff
            - the cutoff datetime applied (or None if ALL)
            - metadata list for all discovered sources
        """
        plugin = self.get_plugin(game_name)
        candidates_with_cat = self.scan_candidate_files(plugin)
        all_candidate_paths = [p for p, _ in candidates_with_cat]

        cutoff = self.calculate_cutoff(
            time_window,
            all_candidate_paths,
            last_launch_time=last_launch_time,
        )

        sources_metadata: list[dict[str, Any]] = []
        filtered_paths: list[Path] = []

        for p, category in candidates_with_cat:
            try:
                st = p.stat()
                mtime_dt = datetime.fromtimestamp(st.st_mtime)
                size_bytes = st.st_size

                meets_cutoff = (cutoff is None or mtime_dt >= cutoff) and size_bytes > 0
                if meets_cutoff:
                    filtered_paths.append(p)

                sources_metadata.append(
                    {
                        "path": p,
                        "name": p.name,
                        "category": category,
                        "mtime": mtime_dt,
                        "size": size_bytes,
                        "included": meets_cutoff,
                    }
                )
            except OSError as err:
                logger.debug("Failed to inspect candidate log %s: %s", p, err)

        return filtered_paths, cutoff, sources_metadata
