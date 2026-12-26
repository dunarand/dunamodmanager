"""Troubleshooting execution context and diagnostic service facades."""

from __future__ import annotations

import logging
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from dunamodmanager.core.i18n.owners import MessageSource
from dunamodmanager.core.models.enums import is_mod_dict_enabled
from dunamodmanager.core.services.dependency.facade import DependencyService
from dunamodmanager.core.services.logging.diagnostic import LogDiagnosticService
from dunamodmanager.core.troubleshooting.reporter import DiagnosticReporter

logger = logging.getLogger(__name__)


class ModQueryService:
    """Helper facade for querying local mods during troubleshooting."""

    def __init__(self, context: TroubleshootingContext) -> None:
        self._ctx = context

    def get_all_mods(self) -> list[dict[str, Any]]:
        """Retrieve all local mods for the active game."""
        mgr = self._ctx.manager
        if not mgr:
            return []
        try:
            return mgr.get_local_mods(self._ctx.game_id)
        except Exception as e:
            logger.warning("Failed to query local mods: %s", e)
            return []

    def get_active_mods(self) -> list[dict[str, Any]]:
        """Retrieve enabled/deployed mods for the active game."""
        return [m for m in self.get_all_mods() if is_mod_dict_enabled(m)]

    def get_disabled_mods(self) -> list[dict[str, Any]]:
        """Retrieve disabled or un-deployed mods for the active game."""
        return [m for m in self.get_all_mods() if not is_mod_dict_enabled(m)]

    def get_mod(self, mod_uid: str) -> dict[str, Any] | None:
        """Find a single mod by ID."""
        for m in self.get_all_mods():
            if str(m.get("mod_uid")) == str(mod_uid):
                return m
        return None

    def is_mod_enabled(self, mod_uid: str) -> bool:
        """Check if a mod is enabled."""
        m = self.get_mod(mod_uid)
        return is_mod_dict_enabled(m)


class LinuxEnvironmentService:
    """Helper facade for querying Proton, Wine prefixes, and runtime overrides."""

    def __init__(self, context: TroubleshootingContext) -> None:
        from dunamodmanager.core.services.proton import (
            ProtonEnvironmentService,
            ProtonPrefixRegService,
        )

        self._ctx = context
        self._reg_service = ProtonPrefixRegService()
        self._env_service = ProtonEnvironmentService(reg_service=self._reg_service)

    def get_proton_version(self) -> str | None:
        """Inspect Proton prefix or game directory for Proton version info."""
        prefix = self._ctx.prefix_path
        if not prefix:
            return None
        version_file = prefix / "version"
        if version_file.is_file():
            try:
                return version_file.read_text(encoding="utf-8").strip()
            except Exception as e:
                logger.debug("Failed to read proton version file: %s", e)
        return None

    def get_dll_overrides(self) -> dict[str, str]:
        """Parse user.reg in prefix for WINEDLLOVERRIDES configuration."""
        return self._reg_service.get_dll_overrides(self._ctx.prefix_path)

    def evaluate_game_overrides(self) -> list[Any]:
        """Evaluate active proxy DLL overrides for the game in this troubleshooting context."""
        from dataclasses import replace

        from dunamodmanager.core.plugins import plugin_registry

        plugin = plugin_registry.get_plugin(self._ctx.game_id)
        dep_root = self._ctx.deployment_root or self._ctx.game_path or plugin.deployment_root
        if dep_root and plugin.deployment_root != Path(dep_root):
            plugin = replace(plugin, deployment_root=Path(dep_root))
        return self._env_service.evaluate_game_overrides(
            plugin,
            prefix_dir=self._ctx.prefix_path,
        )


hook_messages: ContextVar[MessageSource | None] = ContextVar("hook_messages", default=None)


class TroubleshootingContext:
    """Safe public context API passed into troubleshooting steps and community hooks."""

    def translate(self, key: str, **kwargs: Any) -> str:
        """Resolve a message in the currently executing hook's packaged source."""
        source = hook_messages.get()
        if source is None:
            raise RuntimeError("No active troubleshooting hook")
        return source.resolve(key, **kwargs)

    def __init__(
        self,
        game_id: str,
        game_path: Path | str | None = None,
        deployment_root: Path | str | None = None,
        prefix_path: Path | str | None = None,
        manager: Any | None = None,
        logs: LogDiagnosticService | None = None,
        dependencies: DependencyService | None = None,
        session: Any | None = None,
        state: dict[str, Any] | None = None,
        reporter: DiagnosticReporter | None = None,
    ) -> None:
        self.game_id = game_id
        self.game_path = Path(game_path) if game_path else None
        self.deployment_root = Path(deployment_root) if deployment_root else self.game_path
        self.prefix_path = Path(prefix_path) if prefix_path else None

        if not self.game_path or not self.deployment_root:
            try:
                from dunamodmanager.core.plugins.registry import plugin_registry

                plugin = plugin_registry.find_plugin(game_id)
                if plugin and plugin.deployment_root:
                    dep = Path(plugin.deployment_root)
                    if not self.deployment_root:
                        self.deployment_root = dep
                    if not self.game_path:
                        self.game_path = dep
            except Exception as e:
                logger.debug("Failed querying plugin registry for game_path: %s", e)

        self.manager = manager
        self.logs = logs or LogDiagnosticService()
        if dependencies is not None:
            self.dependencies: DependencyService | None = dependencies
        elif manager and hasattr(manager, "dependency_service") and manager.dependency_service:
            self.dependencies = manager.dependency_service
        else:
            self.dependencies = None
        self.session = session
        self.state: dict[str, Any] = state if state is not None else {}
        self.reporter = reporter or DiagnosticReporter()
        self.mods = ModQueryService(self)
        self.system = LinuxEnvironmentService(self)

    def report_status(
        self, title: str, description: str = "", icon_name: str | None = None
    ) -> None:
        """Report a user-facing status update from a running troubleshooting hook."""
        self.reporter.report_status(title=title, description=description, icon_name=icon_name)

    def report_log(self, line: str, level: str = "info") -> None:
        """Report a diagnostic log line or activity detail from a running hook."""
        self.reporter.report_log(line=line, level=level)

    def report_finding(
        self,
        severity: str,
        title: str,
        message: str = "",
        raw_data: dict[str, Any] | None = None,
    ) -> None:
        """Report a structured diagnostic finding from a running hook."""
        self.reporter.report_finding(
            severity=severity, title=title, message=message, raw_data=raw_data
        )

    @property
    def env(self) -> LinuxEnvironmentService:
        """Alias for system (LinuxEnvironmentService)."""
        return self.system

    def get_state(self, key: str, default: Any = None) -> Any:
        """Retrieve a session state variable."""
        return self.state.get(key, default)

    def set_state(self, key: str, value: Any) -> None:
        """Set a session state variable."""
        self.state[key] = value

    def read_game_log(self, relative_log_path: str, max_bytes: int = 5_000_000) -> str | None:
        """
        Safely read a game log relative to game_path, deployment_root, or prefix_path.
        Guards against directory traversal using resolve().is_relative_to.
        """
        candidate_roots: list[Path] = []
        if self.game_path and self.game_path.is_dir():
            candidate_roots.append(self.game_path)
        if self.deployment_root and self.deployment_root.is_dir():
            candidate_roots.append(self.deployment_root)
        if self.prefix_path and self.prefix_path.is_dir():
            candidate_roots.append(self.prefix_path)

        if not candidate_roots and self.game_id:
            try:
                from dunamodmanager.core.plugins.registry import plugin_registry

                plugin = plugin_registry.find_plugin(self.game_id)
                if plugin and plugin.deployment_root and Path(plugin.deployment_root).is_dir():
                    candidate_roots.append(Path(plugin.deployment_root))
            except Exception as e:
                logger.debug("Failed querying plugin registry for log roots: %s", e)

        seen_roots: set[Path] = set()
        for root in candidate_roots:
            try:
                resolved_root = root.resolve()
                if resolved_root in seen_roots:
                    continue
                seen_roots.add(resolved_root)

                target_path = (root / relative_log_path).resolve()
                if not target_path.is_relative_to(resolved_root):
                    logger.warning("Path traversal attempt in read_game_log: %s", relative_log_path)
                    continue
                if target_path.is_file():
                    size = target_path.stat().st_size
                    with open(target_path, "r", encoding="utf-8", errors="replace") as f:
                        if size > max_bytes:
                            # Seek to the end chunk
                            f.seek(max(0, size - max_bytes))
                        return f.read()
            except Exception as e:
                logger.debug("Could not read log at root %s: %s", root, e)

        return None

    def ensure_snapshot(self) -> None:
        """Mandatory capture of the baseline mod loadout snapshot if not already active."""
        if self.session and self.manager and getattr(self.session, "snapshot", None) is None:
            if hasattr(self.session, "capture_session_snapshot"):
                self.session.capture_session_snapshot(self.manager)
            else:
                snap = self.session.capture_snapshot(self.game_id, self.manager)
                if snap is not None:
                    self.session.snapshot = snap
