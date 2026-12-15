"""Dependency-light game domain/name resolution and version comparison helpers."""

from __future__ import annotations

import functools
import logging
import re

from dunamodmanager.core.utils.version import (
    is_version_newer as _utils_is_version_newer,
)
from dunamodmanager.core.utils.version import (
    parse_version as parse_version,
)

logger = logging.getLogger(__name__)

__all__ = [
    "clear_game_domain_cache",
    "get_game_domain",
    "get_game_name",
    "is_version_strictly_newer",
    "parse_version",
]


def is_version_strictly_newer(candidate_ver: str | None, current_ver: str | None) -> bool:
    """Return True only if candidate_ver is strictly greater than current_ver.

    If either version is None or empty, returns False.
    """
    if not candidate_ver or not current_ver:
        return False
    return _utils_is_version_newer(candidate_ver, current_ver, allow_missing_current=False)


@functools.lru_cache(maxsize=256)
def _cached_get_game_domain(game_name: str) -> str:
    try:
        from dunamodmanager.core.plugins.registry import plugin_registry

        plugin = plugin_registry.find_plugin(game_name)
        if plugin and getattr(plugin, "domain_name", None):
            return plugin.domain_name
    except Exception as e:
        logger.debug("Failed plugin registry lookup for game '%s': %s", game_name, e)

    if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", game_name.strip()):
        return game_name.strip().lower()
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "", game_name.lower())
    return cleaned or game_name.lower().replace(" ", "")


def get_game_domain(game_name: str) -> str:
    """Get the Nexus API domain string for a game name or fallback."""
    if not game_name:
        return ""

    if not isinstance(game_name, str):
        try:
            return game_name.lower().replace(" ", "")
        except Exception as e:
            logger.debug("Failed lower/replace on non-string game_name %r: %s", game_name, e)
            return str(game_name)

    return _cached_get_game_domain(game_name)


def clear_game_domain_cache() -> None:
    """Clear memoized game domain lookups."""
    _cached_get_game_domain.cache_clear()


def get_game_name(domain: str) -> str:
    """Get the display game name from Nexus domain or fallback."""
    if not domain:
        return ""

    if not isinstance(domain, str):
        return domain

    try:
        from dunamodmanager.core.plugins.registry import plugin_registry

        plugin = plugin_registry.find_plugin(domain)
        if plugin and getattr(plugin, "display_name", None):
            return plugin.display_name
    except Exception as e:
        logger.debug("Failed plugin registry lookup for domain '%s': %s", domain, e)

    return domain
