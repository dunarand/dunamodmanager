"""Synthetic deployment-root provisioning and plugin persistence for scenario environments."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from dunamodmanager.core.dev.catalog import ScenarioCatalog

logger = logging.getLogger(__name__)


def provision_scenario_deployment_root(
    game_domain: str,
    base_synthetic_dir: Path | None = None,
) -> Path:
    """Validate or provision a synthetic deployment root for the given game domain.

    1. Checks if a registered plugin exists with a valid, writable deployment_root.
       If so, returns that deployment root path.
    2. Searches installed Steam library apps for a matching domain, title, installdir,
       or Steam App ID. If found, binds that folder as the deployment root.
    3. If no existing or Steam path matches, creates a synthetic game deployment directory
       under ~/.local/share/dmm-dev/games/<game_domain> (or base_synthetic_dir).
    4. Persists the resolved deployment root into the user's plugin overlay YAML via
       plugin_registry.save_plugin(plugin).
    5. Sets config.active_game_id to the configured plugin domain.
    6. Returns the resolved and validated deployment root Path.
    """
    from dunamodmanager.core.config import config
    from dunamodmanager.core.plugins import plugin_registry

    normalized_domain = game_domain.strip().lower()
    plugin = plugin_registry.find_plugin(normalized_domain)

    # 1. Check existing configured deployment root
    if plugin and plugin.deployment_root:
        candidate = Path(plugin.deployment_root).resolve()
        if candidate.is_dir():
            if not os.access(candidate, os.W_OK):
                raise PermissionError(
                    f"Configured deployment root for '{game_domain}' is not writable: {candidate}"
                )
            if config.active_game_id != plugin.domain_name:
                config.active_game_id = plugin.domain_name
                config.save_settings()
            return candidate

    resolved_root: Path | None = None

    # 2. Check detected Steam applications
    try:
        from dunamodmanager.core.plugins.detection import standardize_nexus_domain
        from dunamodmanager.core.steam import find_all_steam_apps

        steam_apps = find_all_steam_apps()
        for app in steam_apps:
            app_name = str(app.get("name", "")).strip()
            slug = standardize_nexus_domain(app_name)
            installdir = str(app.get("installdir", "")).strip()
            appid = str(app.get("appid", "")).strip()

            is_match = (
                slug == normalized_domain
                or app_name.lower() == normalized_domain
                or (plugin and plugin.steam_app_id and appid == str(plugin.steam_app_id).strip())
                or (
                    installdir
                    and installdir.lower().replace(" ", "") == normalized_domain.replace(" ", "")
                )
            )
            if is_match:
                steam_path = Path(app["path"]).resolve()
                if steam_path.is_dir() and os.access(steam_path, os.W_OK):
                    resolved_root = steam_path
                    logger.info(
                        "Matched Steam game directory for '%s': %s", game_domain, resolved_root
                    )
                    break
    except Exception as e:
        logger.debug("Failed querying Steam libraries for game '%s': %s", game_domain, e)

    # 3. Fallback: provision dedicated synthetic deployment directory
    if resolved_root is None:
        if base_synthetic_dir:
            base_dir = base_synthetic_dir
        else:
            base_dir = Path.home() / ".local" / "share" / "dmm-dev" / "games"

        resolved_root = (base_dir / normalized_domain).resolve()
        resolved_root.mkdir(parents=True, exist_ok=True)
        if not os.access(resolved_root, os.W_OK):
            raise PermissionError(
                f"Synthetic deployment root directory is not writable: {resolved_root}"
            )
        logger.info(
            "Provisioned synthetic deployment root for '%s': %s", game_domain, resolved_root
        )

    # 4. Update or create game plugin and persist user overlay YAML
    if plugin is None:
        display_name = game_domain.capitalize()
        plugin = plugin_registry.create_from_template(
            game_id=normalized_domain,
            domain_name=normalized_domain,
            display_name=display_name,
            template_name="generic",
        )

    plugin.deployment_root = resolved_root
    plugin_registry.save_plugin(plugin)

    # 5. Set active game in AppConfig
    config.active_game_id = plugin.domain_name
    config.save_settings()

    return resolved_root


def ensure_scenario_deployment_root(catalog: ScenarioCatalog) -> Path:
    """Convenience helper ensuring deployment root is provisioned for a ScenarioCatalog."""
    return provision_scenario_deployment_root(catalog.game_domain)
