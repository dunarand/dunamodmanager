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
from dunamodmanager.core.plugins.models import has_active_deployments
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
        *,
        eager: bool | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._mutation_lock = threading.Lock()
        self._plugins_map: dict[str, BaseGamePlugin] = {}
        self._all_loaded: bool = False
        self._reload_generation: int = 0
        if plugins_dir is None and overlay_loader is None:
            from dunamodmanager.core.config import config

            plugins_dir = config.config_dir / "plugins"
        self.plugins_dir = plugins_dir or (overlay_loader.user_dir if overlay_loader else None)
        assert self.plugins_dir is not None
        self.overlay_loader = overlay_loader or PluginOverlayLoader(user_dir=self.plugins_dir)
        should_eager = self.overlay_loader.read_only if eager is None else eager
        if should_eager:
            self.reload_all()
        else:
            self._load_user_overlays()

    @property
    def _plugins(self) -> dict[str, BaseGamePlugin]:
        return self._plugins_map

    def _load_plugin_from_domain(self, domain: str) -> BaseGamePlugin | None:
        """Load and validate one resolved plugin from bundled defaults + user overlay."""
        data = self.overlay_loader.load_resolved_plugin_data(domain)
        if data is None:
            return None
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
        if "domain_name" not in data:
            game_id = data.get("game_id")
            if isinstance(game_id, str) and game_id.strip():
                bundled = self.overlay_loader.load_bundled_raw(game_id)
                if bundled is not None and isinstance(bundled.get("domain_name"), str):
                    resolved_domain = bundled["domain_name"]
                    if self.overlay_loader.find_user_overlay_path(resolved_domain) is not None:
                        resolved_data = self.overlay_loader.load_resolved_plugin_data(
                            resolved_domain
                        )
                        if resolved_data is not None:
                            data = resolved_data
                    else:
                        data = self.overlay_loader.merge_bundled_and_overlay(bundled, data)
        if "domain_name" not in data:
            return None
        plugin = BaseGamePlugin.from_dict(data)
        if self.overlay_loader.read_only:
            plugin.domain_name = normalize_game_domain(plugin.domain_name)
        logger.debug("Loaded plugin: %s (%s)", plugin.display_name, plugin.domain_name)
        return plugin

    def _load_user_overlays(self) -> None:
        """Load only user-overlaid plugins at startup, deferring unconfigured bundled presets."""
        with self._mutation_lock:
            plugins: dict[str, BaseGamePlugin] = {}
            user_domains = self.overlay_loader.discover_user_domain_names()
            for domain in user_domains:
                try:
                    plugin = self._load_plugin_from_domain(domain)
                    if plugin is None:
                        continue
                    # A non-canonical user overlay filename (e.g. legacy_alias.yaml with
                    # domain_name: samplegame) needs its canonical bundled base merged.
                    if (
                        plugin.domain_name.lower() != domain.lower()
                        and self.overlay_loader.load_bundled_raw(domain, canonical_only=True)
                        is None
                        and self.overlay_loader.find_user_overlay_path(plugin.domain_name)
                        is not None
                    ):
                        merged_plugin = self._load_plugin_from_domain(plugin.domain_name)
                        if merged_plugin is not None:
                            plugin = merged_plugin
                    self._index_plugin(plugins, plugin)
                except Exception as err:
                    logger.error("Failed to load plugin for %s: %s", domain, err, exc_info=True)

            bundled_domains = self.overlay_loader.discover_bundled_domain_names()
            loaded_keys = set(plugins)
            all_loaded = all(d.lower() in loaded_keys for d in bundled_domains)
            with self._lock:
                self._plugins_map = plugins
                self._all_loaded = all_loaded
                self._reload_generation += 1
            if not self.overlay_loader.read_only:
                self._clear_domain_cache()

    def _ensure_all_loaded(self) -> None:
        """Materialize all remaining bundled plugins when a full catalog view is needed."""
        with self._lock:
            if self._all_loaded:
                return
        with self._mutation_lock:
            with self._lock:
                if self._all_loaded:
                    return
                existing = dict(self._plugins_map)
                gen = self._reload_generation

            additions: dict[str, BaseGamePlugin] = {}
            loaded_domains = {p.domain_name.lower() for p in existing.values()}
            for domain in self.overlay_loader.discover_all_domain_names():
                if domain.lower() in loaded_domains:
                    continue
                try:
                    plugin = self._load_plugin_from_domain(domain)
                    if plugin is not None:
                        self._index_plugin(additions, plugin)
                        loaded_domains.add(plugin.domain_name.lower())
                except Exception as err:
                    if self.overlay_loader.read_only:
                        raise
                    logger.error("Failed to load plugin for %s: %s", domain, err, exc_info=True)

            with self._lock:
                if self._reload_generation != gen:
                    return
                for key, plugin in additions.items():
                    self._plugins_map.setdefault(key, plugin)
                self._all_loaded = True

    def reload_all(self) -> None:
        """Reload all game plugins from bundled defaults and user overlays."""
        with self._mutation_lock:
            plugins: dict[str, BaseGamePlugin] = {}
            for domain in self.overlay_loader.discover_all_domain_names():
                try:
                    plugin = self._load_plugin_from_domain(domain)
                    if plugin is not None:
                        self._index_plugin(plugins, plugin)
                except Exception as err:
                    if self.overlay_loader.read_only:
                        raise
                    logger.error("Failed to load plugin for %s: %s", domain, err, exc_info=True)

            with self._lock:
                self._plugins_map = plugins
                self._all_loaded = True
                self._reload_generation += 1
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

    @staticmethod
    def _match_loaded_primary(plugins: list[BaseGamePlugin], key: str) -> BaseGamePlugin | None:
        for p in plugins:
            if (
                p.display_name.lower() == key
                or p.game_id.lower() == key
                or p.domain_name.lower() == key
            ):
                return p
        return None

    @staticmethod
    def _match_loaded_storefront(plugins: list[BaseGamePlugin], key: str) -> BaseGamePlugin | None:
        for p in plugins:
            if any(slug and slug.lower() == key for slug in p.domains.values()):
                return p
        return None

    @classmethod
    def _match_loaded_plugins(
        cls, plugins: list[BaseGamePlugin], key: str
    ) -> BaseGamePlugin | None:
        return cls._match_loaded_primary(plugins, key) or cls._match_loaded_storefront(plugins, key)

    @classmethod
    def _plugin_matches_identifier(
        cls, plugin: BaseGamePlugin, key: str, *, bundled_dir: str | None = None
    ) -> bool:
        if bundled_dir is not None and bundled_dir.lower() == key:
            return True
        return cls._match_loaded_plugins([plugin], key) is not None

    def find_plugin(self, identifier: str) -> BaseGamePlugin | None:
        """Find a registered plugin by game_id, domain_name, or display_name without fallback."""
        key = identifier.lower().strip()
        if not key:
            return None
        with self._lock:
            plugin = self._plugins_map.get(key)
            if plugin is not None:
                return plugin
            plugins = self._unique_plugins()
            all_loaded = self._all_loaded
            gen = self._reload_generation

        primary_match = self._match_loaded_primary(plugins, key)
        if primary_match is not None:
            return primary_match

        storefront_match = self._match_loaded_storefront(plugins, key)
        if all_loaded:
            return storefront_match

        resolved, bundled_domain = self.overlay_loader.resolve_bundled_domain(identifier)
        if resolved:
            if bundled_domain is None:
                return storefront_match
            try:
                loaded = self._load_plugin_from_domain(bundled_domain)
            except Exception as err:
                logger.error("Failed to load plugin for %s: %s", bundled_domain, err, exc_info=True)
                return storefront_match
            if loaded is None:
                return storefront_match
            with self._lock:
                if self._reload_generation == gen:
                    existing = self._plugins_map.get(loaded.domain_name.lower())
                    if existing is None:
                        self._index_plugin(self._plugins_map, loaded)
                        candidate = loaded
                    else:
                        candidate = existing
                    if self._plugin_matches_identifier(candidate, key, bundled_dir=bundled_domain):
                        if (
                            storefront_match is None
                            or bundled_domain.lower() == key
                            or self._match_loaded_primary([candidate], key) is not None
                        ):
                            return candidate
                    return storefront_match
                fresh = self._plugins_map.get(key)
                if fresh is not None:
                    return fresh
                fresh_plugins = self._unique_plugins()
                matched = self._match_loaded_plugins(fresh_plugins, key)
                if matched is not None:
                    return matched
                if bundled_domain.lower() == key:
                    return self._plugins_map.get(loaded.domain_name.lower())
                return None

        self._ensure_all_loaded()
        with self._lock:
            plugin = self._plugins_map.get(key)
            if plugin is not None:
                return plugin
            plugins = self._unique_plugins()
        return self._match_loaded_plugins(plugins, key)

    def get_plugin(self, identifier: str) -> BaseGamePlugin:
        """Get a plugin by game_id, domain_name, or display_name.

        Returns a GenericGamePlugin fallback if not found.
        """
        found = self.find_plugin(identifier)
        if found is not None:
            return found
        with self._lock:
            generic = self._plugins_map.get("generic")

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
            return list({p.domain_name.lower(): p for p in self._plugins_map.values()}.values())

    def get_configured_plugins(self) -> list[BaseGamePlugin]:
        """Return unique loaded plugins with a deployment root without scanning presets."""
        plugins = [
            p
            for p in self._unique_plugins()
            if p.domain_name.lower() != "generic" and p.deployment_root is not None
        ]
        return sorted(plugins, key=lambda p: p.display_name)

    def get_all_plugins(self, include_templates: bool = False) -> list[BaseGamePlugin]:
        """Returns all unique registered plugins, excluding templates by default."""
        self._ensure_all_loaded()
        plugins = self._unique_plugins()
        if not include_templates:
            plugins = [p for p in plugins if p.domain_name.lower() != "generic"]
        return sorted(plugins, key=lambda p: p.display_name)

    def save_plugin(
        self,
        plugin: BaseGamePlugin,
        *,
        app_config: "AppConfig | None" = None,
        create_only: bool = False,
        force_replace: bool = False,
        validate_paths: bool = True,
        active_deployment_check: Callable[[BaseGamePlugin, BaseGamePlugin], bool] | None = None,
    ) -> Path:
        """Saves a plugin configuration as sparse user overlay YAML."""
        domain = plugin.domain_name.strip()
        if not domain or not re.match(r"^[a-zA-Z0-9_-]+$", domain):
            raise ValueError(f"Invalid plugin domain name: '{plugin.domain_name}'")
        domain_slug = domain.lower()
        if domain_slug == "generic":
            raise ValueError("Cannot save or overwrite the reserved 'generic' template plugin")

        snapshot = BaseGamePlugin.from_dict({**plugin.to_dict(), "domain_name": domain_slug})

        self._ensure_all_loaded()
        with self._mutation_lock:
            existing_plugins = self._unique_plugins()
            existing_same = next(
                (p for p in existing_plugins if p.domain_name.lower() == domain_slug),
                None,
            )
            if create_only and existing_same is not None:
                raise ValueError(f"A game with domain '{domain_slug}' already exists")
            if (
                existing_same is not None
                and not force_replace
                and existing_same.domain_name != domain
                and existing_same.game_id.lower() != snapshot.game_id.lower()
            ):
                raise ValueError(f"A game with domain '{domain_slug}' already exists")
            if create_only and (
                self.overlay_loader.load_bundled_raw(domain_slug, canonical_only=True) is not None
            ):
                raise ValueError(f"A bundled game with domain '{domain_slug}' already exists")

            for other in existing_plugins:
                if other.domain_name.lower() == domain_slug:
                    continue
                if (
                    other.game_id
                    and snapshot.game_id
                    and other.game_id.lower() == snapshot.game_id.lower()
                ):
                    raise ValueError(
                        f"A game with identifier '{snapshot.game_id}' already exists "
                        f"({other.domain_name})"
                    )
                if (
                    create_only
                    and other.display_name
                    and snapshot.display_name
                    and other.display_name.lower() == snapshot.display_name.lower()
                ):
                    raise ValueError(
                        f"A game named '{snapshot.display_name}' already exists "
                        f"({other.domain_name})"
                    )

            effective_config = app_config
            if effective_config is None and self is globals().get("plugin_registry"):
                from dunamodmanager.core.config import config as global_config

                effective_config = global_config

            if validate_paths:
                from dunamodmanager.core.config import validate_game_paths

                validate_game_paths(
                    snapshot,
                    app_config=effective_config,
                    other_plugins=existing_plugins,
                )

            if (
                existing_same is not None
                and existing_same.deployment_root is not None
                and not force_replace
            ):
                old_dep = Path(existing_same.deployment_root).resolve()
                new_dep = (
                    Path(snapshot.deployment_root).resolve()
                    if snapshot.deployment_root is not None
                    else None
                )
                old_staging = (
                    Path(existing_same.staging_root).resolve()
                    if existing_same.staging_root is not None
                    else None
                )
                new_staging = (
                    Path(snapshot.staging_root).resolve()
                    if snapshot.staging_root is not None
                    else None
                )
                dep_changed = new_dep != old_dep
                staging_changed = new_staging != old_staging
                if dep_changed or staging_changed:
                    has_active = False
                    if active_deployment_check is not None:
                        has_active = bool(active_deployment_check(existing_same, snapshot))
                    else:
                        game_staging: Path | None = None
                        if existing_same.staging_root is not None:
                            candidate = Path(existing_same.staging_root).resolve()
                            if (
                                effective_config is not None
                                and candidate == Path(effective_config.staging_root).resolve()
                            ):
                                game_staging = candidate / domain_slug
                            else:
                                game_staging = candidate
                        elif effective_config is not None:
                            game_staging = effective_config.get_game_staging_dir(
                                domain_slug, create=False
                            )
                        if game_staging is not None:
                            has_active = has_active_deployments(game_staging, old_dep)
                    if has_active:
                        changed_label = "deployment" if dep_changed else "staging"
                        raise ValueError(
                            f"Cannot change {changed_label} directory while mods are deployed; "
                            "disable deployed mods first"
                        )

            file_path = self.overlay_loader.save_plugin_overlay(
                domain_slug,
                snapshot.to_dict(),
                force_replace=force_replace,
            )
            with self._lock:
                if (
                    existing_same is not None
                    and existing_same.game_id
                    and existing_same.game_id.lower() != snapshot.game_id.lower()
                    and self._plugins.get(existing_same.game_id.lower()) is existing_same
                ):
                    self._plugins.pop(existing_same.game_id.lower(), None)
                self._index_plugin(self._plugins, snapshot)
                self._clear_domain_cache()

        logger.info("Saved game plugin overlay: %s -> %s", snapshot.display_name, file_path)

        try:
            from dunamodmanager.core.events import GamePluginsChanged, event_bus

            event_bus.publish(GamePluginsChanged(domain_name=domain_slug))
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
                configured = self.get_configured_plugins()
                remaining = [p for p in configured if p.is_configured] or configured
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
