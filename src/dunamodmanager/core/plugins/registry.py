"""Registry managing game plugins with YAML overlay architecture.

Integrates PluginOverlayLoader to provide deep-merging of bundled YAML defaults
with sparse user overrides, eliminating redundant preset copies and preserving
user customizations safely.
"""

import logging
import re
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from dunamodmanager.core.models.mod_identity import normalize_game_domain
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.overlay import OverlayRemovalState, PluginOverlayLoader

if TYPE_CHECKING:
    from dunamodmanager.core.config import AppConfig

logger = logging.getLogger(__name__)


class GamePluginRegistry:
    """Registry managing YAML-based game plugins with overlay support."""

    def __init__(
        self,
        plugins_dir: Path | None = None,
        overlay_loader: PluginOverlayLoader | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._mutation_lock = threading.Lock()
        self._plugins: dict[str, BaseGamePlugin] = {}
        if plugins_dir is None and overlay_loader is None:
            from dunamodmanager.core.config import config

            plugins_dir = config.config_dir / "plugins"
        self.plugins_dir = plugins_dir or (overlay_loader.user_dir if overlay_loader else None)
        assert self.plugins_dir is not None
        self.overlay_loader = overlay_loader or PluginOverlayLoader(user_dir=self.plugins_dir)
        self.reload_all()

    def reload_all(self) -> None:
        """Reload all game plugins from bundled defaults and user overlays."""
        with self._mutation_lock:
            plugins: dict[str, BaseGamePlugin] = {}
            for domain in self.overlay_loader.discover_all_domain_names():
                try:
                    data = self.overlay_loader.load_resolved_plugin_data(domain)
                    if data is None:
                        continue
                    if self.overlay_loader.read_only and any(
                        not isinstance(data.get(key), str) or not data[key].strip()
                        for key in ("domain_name", "game_id", "display_name")
                    ):
                        from dunamodmanager.core.i18n import translate
                        from dunamodmanager.core.observation import ObservationError

                        raise ObservationError(
                            "invalid_configuration",
                            translate("cli.inspect.invalid_configuration"),
                            {"plugin": domain},
                        )
                    if "domain_name" in data:
                        plugin = BaseGamePlugin.from_dict(data)
                        if self.overlay_loader.read_only:
                            plugin.domain_name = normalize_game_domain(plugin.domain_name)
                        self._index_plugin(plugins, plugin)
                        logger.debug(
                            "Loaded plugin: %s (%s)", plugin.display_name, plugin.domain_name
                        )
                except Exception as err:
                    if self.overlay_loader.read_only:
                        raise
                    logger.error("Failed to load plugin for %s: %s", domain, err, exc_info=True)

            with self._lock:
                self._plugins = plugins
            if not self.overlay_loader.read_only:
                self._clear_domain_cache()

    @staticmethod
    def _index_plugin(plugins: dict[str, BaseGamePlugin], plugin: BaseGamePlugin) -> None:
        plugins[plugin.domain_name.lower()] = plugin
        if plugin.game_id:
            plugins[plugin.game_id.lower()] = plugin

    @staticmethod
    def _clear_domain_cache() -> None:
        try:
            from dunamodmanager.core.parser import clear_game_domain_cache

            clear_game_domain_cache()
        except Exception as err:
            logger.debug("Failed clearing game domain cache: %s", err)

    def register(self, plugin: BaseGamePlugin) -> None:
        """Register or update a game plugin in memory."""
        with self._mutation_lock, self._lock:
            self._index_plugin(self._plugins, plugin)
            self._clear_domain_cache()

    def find_plugin(self, identifier: str) -> BaseGamePlugin | None:
        """Find a registered plugin by game_id, domain_name, or display_name without fallback."""
        key = identifier.lower().strip()
        with self._lock:
            plugin = self._plugins.get(key)
            if plugin is not None:
                return plugin
            plugins = self._unique_plugins()

        for p in plugins:
            if (
                p.display_name.lower() == key
                or p.game_id.lower() == key
                or p.domain_name.lower() == key
            ):
                return p
        for p in plugins:
            if any(slug and slug.lower() == key for slug in p.domains.values()):
                return p
        return None

    def get_plugin(self, identifier: str) -> BaseGamePlugin:
        """Get a plugin by game_id, domain_name, or display_name.

        Returns a GenericGamePlugin fallback if not found.
        """
        with self._lock:
            found = self.find_plugin(identifier)
            if found is not None:
                return found
            generic = self._plugins.get("generic")

        # Fallback to generic template
        logger.warning("No specific plugin found for '%s', using generic", identifier)
        key = identifier.lower().strip()
        if generic is not None:
            gen_data = generic.to_dict()
            gen_data["game_id"] = identifier
            gen_data["domain_name"] = key
            gen_data["display_name"] = identifier
            return BaseGamePlugin.from_dict(gen_data)

        # Fallback to bundled generic template
        generic_data = self.overlay_loader.load_bundled_raw("generic")
        if generic_data:
            generic_data["game_id"] = identifier
            generic_data["domain_name"] = key
            generic_data["display_name"] = identifier
            return BaseGamePlugin.from_dict(generic_data)

        return BaseGamePlugin.generic(game_id=identifier, domain_name=key)

    def get_template(self, template_name: str = "generic") -> BaseGamePlugin:
        """Returns a template plugin from presets or fallback."""
        key = template_name.lower()
        with self._lock:
            plugin = self._plugins.get(key)
        if plugin is not None:
            return plugin

        data = self.overlay_loader.load_bundled_raw(template_name)
        if data:
            return BaseGamePlugin.from_dict(data)

        return BaseGamePlugin.generic()

    def create_from_template(
        self,
        game_id: str,
        domain_name: str,
        display_name: str,
        template_name: str = "generic",
    ) -> BaseGamePlugin:
        """Creates and returns a new game plugin populated from a template."""
        template = self.get_template(template_name)
        data = template.to_dict()
        data["game_id"] = game_id
        data["domain_name"] = domain_name
        data["display_name"] = display_name
        data["deployment_root"] = None
        data["steam_app_id"] = None
        data["cover_url"] = None
        data["custom_icon_path"] = None
        data["domains"] = {"nexus": None, "thunderstore": None}
        return BaseGamePlugin.from_dict(data)

    def _unique_plugins(self) -> list[BaseGamePlugin]:
        """Returns list of unique plugins by domain_name."""
        with self._lock:
            return list({p.domain_name.lower(): p for p in self._plugins.values()}.values())

    def get_all_plugins(self, include_templates: bool = False) -> list[BaseGamePlugin]:
        """Returns all unique registered plugins, excluding templates by default."""
        plugins = self._unique_plugins()
        if not include_templates:
            plugins = [p for p in plugins if p.domain_name.lower() != "generic"]
        return sorted(plugins, key=lambda p: p.display_name)

    def save_plugin(self, plugin: BaseGamePlugin) -> Path:
        """Saves a plugin configuration as sparse user overlay YAML."""
        domain = plugin.domain_name.strip()
        if not domain or not re.match(r"^[a-zA-Z0-9_-]+$", domain):
            raise ValueError(f"Invalid plugin domain name: '{plugin.domain_name}'")

        file_path = self.overlay_loader.save_plugin_overlay(domain, plugin.to_dict())
        self.register(plugin)
        logger.info("Saved game plugin overlay: %s -> %s", plugin.display_name, file_path)

        try:
            from dunamodmanager.core.events import GamePluginsChanged, event_bus

            event_bus.publish(GamePluginsChanged(domain_name=domain))
        except Exception as e:
            logger.debug("Failed to publish GamePluginsChanged on save: %s", e)

        return file_path

    def delete_plugin(self, identifier: str) -> bool:
        """Deletes user override for a plugin (or custom plugin) and reloads registry."""
        with self.deleting_plugin(identifier) as deleted:
            return bool(deleted)

    @contextmanager
    def deleting_plugin(
        self,
        identifier: str,
        *,
        config: "AppConfig | None" = None,
        publish_event: bool = True,
        move_overlay: Callable[[Path], None] | None = None,
    ) -> Iterator[OverlayRemovalState]:
        """Remove a game configuration and publish the change after cleanup succeeds."""
        plugin = self.get_plugin(identifier)
        with self.overlay_loader.removing_plugin_overlay(
            (plugin.domain_name, plugin.game_id), move_overlay=move_overlay
        ) as deleted:
            yield deleted
        if deleted:
            logger.info("Reset user plugin override for: %s", plugin.domain_name)

        self.reload_all()
        self.select_active_game_after_removal(
            (plugin.domain_name, plugin.game_id, plugin.display_name), config=config
        )

        if publish_event:
            try:
                from dunamodmanager.core.events import GamePluginsChanged, event_bus

                event_bus.publish(
                    GamePluginsChanged(domain_name=plugin.domain_name, removed=bool(deleted))
                )
            except Exception as e:
                logger.debug("Failed to publish GamePluginsChanged on delete: %s", e)

    def select_active_game_after_removal(
        self, aliases: tuple[str, ...], *, config: "AppConfig | None" = None
    ) -> None:
        """Choose a remaining game if a removed game was active."""
        try:
            if config is None:
                from dunamodmanager.core.config import config as active_config
            else:
                active_config = config

            active_gid = active_config.get_active_game_id() or active_config.active_game_id
            if active_gid and active_gid.lower() in {alias.lower() for alias in aliases}:
                all_plugins = self.get_all_plugins()
                remaining = [p for p in all_plugins if p.is_configured] or [
                    p for p in all_plugins if p.deployment_root is not None
                ]
                active_config.active_game_id = (
                    (remaining[0].display_name or remaining[0].game_id) if remaining else ""
                )
        except Exception as e:
            logger.debug("Failed checking/updating active game on plugin deletion: %s", e)


if TYPE_CHECKING:
    plugin_registry: GamePluginRegistry

_registry_lock = threading.RLock()


def __getattr__(name: str) -> GamePluginRegistry:
    if name != "plugin_registry":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    with _registry_lock:
        value = globals().get(name)
        if value is None:
            value = GamePluginRegistry()
            globals()[name] = value
        return value
