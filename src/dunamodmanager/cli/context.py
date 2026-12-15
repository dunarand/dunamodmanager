"""Invocation-owned observation runtime; never constructs ModManager."""

import sqlite3
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from types import TracebackType
from typing import Literal

import yaml

from dunamodmanager.core.config import AppConfig
from dunamodmanager.core.db.read_only import open_database
from dunamodmanager.core.db.repositories.inspection_repo import InspectionRepository
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.observation import ObservationError
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.overlay import PluginOverlayLoader
from dunamodmanager.core.plugins.registry import GamePluginRegistry


class ObservationContext:
    def __init__(self, *, timeout: float = 5.0) -> None:
        self._resources = ExitStack()
        self.timeout = timeout
        self._connection: sqlite3.Connection | None = None
        self._registry: GamePluginRegistry | None = None
        self.collected_at = datetime.now(timezone.utc).isoformat()
        try:
            self.loader = PluginOverlayLoader(read_only=True)
            self.config = AppConfig(read_only=True)
        except (ValueError, TypeError, KeyError, OverflowError, yaml.YAMLError) as exc:
            raise ObservationError(
                "invalid_configuration", translate("cli.inspect.invalid_configuration")
            ) from exc

    @property
    def registry(self) -> GamePluginRegistry:
        if self._registry is None:
            try:
                reg = GamePluginRegistry(overlay_loader=self.loader)
            except (ValueError, TypeError, KeyError, OverflowError, yaml.YAMLError) as exc:
                raise ObservationError(
                    "invalid_configuration", translate("cli.inspect.invalid_configuration")
                ) from exc
            self._registry = reg
            self.config._registry = reg
        return self._registry

    def __enter__(self) -> "ObservationContext":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> Literal[False]:
        self._resources.__exit__(exc_type, exc, traceback)
        return False

    def connection(self) -> sqlite3.Connection:
        if self._connection is None:
            self._connection = self._resources.enter_context(
                open_database(self.config.db_path, timeout=self.timeout)
            )
        return self._connection

    def repository(self) -> InspectionRepository | None:
        if not self.config.db_path.exists():
            return None
        return InspectionRepository(self.connection())

    def metadata(self) -> dict[str, object]:
        return {"collected_at": self.collected_at, "consistency": "best_effort"}

    def configured(self, plugin: BaseGamePlugin) -> bool:
        # A disconnected installation remains configured if its overlay retains a root.
        return bool(
            plugin.deployment_root
            and self.loader.load_user_overlay_raw(plugin.domain_name) is not None
        )

    def active_plugin(self) -> BaseGamePlugin | None:
        active = self.config.get_active_game_id().strip().lower()
        if not active:
            return None
        plugins = self.registry.get_all_plugins()
        matches = [p for p in plugins if active in (p.domain_name.lower(), p.game_id.lower())]
        if not matches:
            matches = [p for p in plugins if p.display_name.lower() == active]
        if len(matches) > 1:
            raise ObservationError(
                "ambiguous_game",
                translate("cli.inspect.ambiguous_game"),
                {"candidates": sorted(p.domain_name for p in matches)},
            )
        return matches[0] if matches else None

    def target(self, domain: str | None) -> BaseGamePlugin:
        if domain is not None:
            plugin = next(
                (p for p in self.registry.get_all_plugins() if p.domain_name == domain), None
            )
        else:
            plugin = self.active_plugin()
        if plugin is None:
            code = "unknown_game" if domain is not None else "game_required"
            message = (
                translate("cli.inspect.unknown_game")
                if domain is not None
                else translate("cli.inspect.game_required")
            )
            raise ObservationError(code, message, {"game_domain": domain})
        if not self.configured(plugin):
            raise ObservationError(
                "game_not_configured",
                translate("cli.inspect.game_not_configured"),
                {"game_domain": plugin.domain_name},
            )
        return plugin

    def game_directories(self, plugin: BaseGamePlugin) -> tuple[Path, list[Path]]:
        download = self.config.get_game_download_dir(plugin.domain_name)
        staging = self.config.get_game_staging_dir(plugin.domain_name)
        roots = [staging]
        for name in (plugin.domain_name, plugin.game_id, plugin.display_name):
            alias = self.config.staging_root / name
            if not alias.resolve().is_relative_to(self.config.staging_root.resolve()):
                raise ObservationError("unsafe_path", translate("cli.inspect.unsafe_path"))
            if alias.is_dir() and alias not in roots:
                roots.append(alias)
        return download, roots
