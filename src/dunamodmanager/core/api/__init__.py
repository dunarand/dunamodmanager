"""Nexus Mods, GitHub, and Thunderstore API integration package with lazy exports."""

from __future__ import annotations

import logging
from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from dunamodmanager.core.api.auth import (
        clear_oauth_tokens,
        delete_api_key,
        delete_github_token,
        get_api_key,
        get_github_token,
        get_oauth_tokens,
        has_valid_credentials,
        set_api_key,
        set_github_token,
        set_oauth_tokens,
    )
    from dunamodmanager.core.api.client import NexusAPIClient, nexus_client
    from dunamodmanager.core.api.constants import (
        APP_VERSION,
        GITHUB_API_BASE_URL,
        KEYRING_GITHUB_TOKEN,
        KEYRING_OAUTH_ACCESS_TOKEN,
        KEYRING_OAUTH_REFRESH_TOKEN,
        KEYRING_SERVICE,
        KEYRING_USERNAME,
        THUNDERSTORE_API_BASE_URL,
        USER_AGENT,
        V1_BASE_URL,
        V2_GRAPHQL_URL,
        V3_BASE_URL,
    )
    from dunamodmanager.core.api.oauth import (
        NexusOAuthService,
        OAuthAuthenticationError,
        OAuthNotConfiguredError,
    )
    from dunamodmanager.core.api.transport import (
        AntiAbuseCooldownTracker,
        RateLimitError,
        TransportHandler,
        _InFlightRequest,
    )

logger = logging.getLogger("dunamodmanager.core.api")

_EXPORTS: dict[str, tuple[str, str]] = {
    "clear_oauth_tokens": ("dunamodmanager.core.api.auth", "clear_oauth_tokens"),
    "delete_api_key": ("dunamodmanager.core.api.auth", "delete_api_key"),
    "delete_github_token": ("dunamodmanager.core.api.auth", "delete_github_token"),
    "get_api_key": ("dunamodmanager.core.api.auth", "get_api_key"),
    "get_github_token": ("dunamodmanager.core.api.auth", "get_github_token"),
    "get_oauth_tokens": ("dunamodmanager.core.api.auth", "get_oauth_tokens"),
    "has_valid_credentials": ("dunamodmanager.core.api.auth", "has_valid_credentials"),
    "set_api_key": ("dunamodmanager.core.api.auth", "set_api_key"),
    "set_github_token": ("dunamodmanager.core.api.auth", "set_github_token"),
    "set_oauth_tokens": ("dunamodmanager.core.api.auth", "set_oauth_tokens"),
    "NexusAPIClient": ("dunamodmanager.core.api.client", "NexusAPIClient"),
    "nexus_client": ("dunamodmanager.core.api.client", "nexus_client"),
    "APP_VERSION": ("dunamodmanager.core.api.constants", "APP_VERSION"),
    "GITHUB_API_BASE_URL": ("dunamodmanager.core.api.constants", "GITHUB_API_BASE_URL"),
    "KEYRING_GITHUB_TOKEN": ("dunamodmanager.core.api.constants", "KEYRING_GITHUB_TOKEN"),
    "KEYRING_OAUTH_ACCESS_TOKEN": (
        "dunamodmanager.core.api.constants",
        "KEYRING_OAUTH_ACCESS_TOKEN",
    ),
    "KEYRING_OAUTH_REFRESH_TOKEN": (
        "dunamodmanager.core.api.constants",
        "KEYRING_OAUTH_REFRESH_TOKEN",
    ),
    "KEYRING_SERVICE": ("dunamodmanager.core.api.constants", "KEYRING_SERVICE"),
    "KEYRING_USERNAME": ("dunamodmanager.core.api.constants", "KEYRING_USERNAME"),
    "THUNDERSTORE_API_BASE_URL": ("dunamodmanager.core.api.constants", "THUNDERSTORE_API_BASE_URL"),
    "USER_AGENT": ("dunamodmanager.core.api.constants", "USER_AGENT"),
    "V1_BASE_URL": ("dunamodmanager.core.api.constants", "V1_BASE_URL"),
    "V2_GRAPHQL_URL": ("dunamodmanager.core.api.constants", "V2_GRAPHQL_URL"),
    "V3_BASE_URL": ("dunamodmanager.core.api.constants", "V3_BASE_URL"),
    "NexusOAuthService": ("dunamodmanager.core.api.oauth", "NexusOAuthService"),
    "OAuthAuthenticationError": ("dunamodmanager.core.api.oauth", "OAuthAuthenticationError"),
    "OAuthNotConfiguredError": ("dunamodmanager.core.api.oauth", "OAuthNotConfiguredError"),
    "AntiAbuseCooldownTracker": ("dunamodmanager.core.api.transport", "AntiAbuseCooldownTracker"),
    "RateLimitError": ("dunamodmanager.core.api.transport", "RateLimitError"),
    "TransportHandler": ("dunamodmanager.core.api.transport", "TransportHandler"),
    "_InFlightRequest": ("dunamodmanager.core.api.transport", "_InFlightRequest"),
}

__all__ = [
    "AntiAbuseCooldownTracker",
    "APP_VERSION",
    "GITHUB_API_BASE_URL",
    "KEYRING_GITHUB_TOKEN",
    "KEYRING_OAUTH_ACCESS_TOKEN",
    "KEYRING_OAUTH_REFRESH_TOKEN",
    "KEYRING_SERVICE",
    "KEYRING_USERNAME",
    "NexusAPIClient",
    "NexusOAuthService",
    "OAuthAuthenticationError",
    "OAuthNotConfiguredError",
    "RateLimitError",
    "THUNDERSTORE_API_BASE_URL",
    "TransportHandler",
    "USER_AGENT",
    "V1_BASE_URL",
    "V2_GRAPHQL_URL",
    "V3_BASE_URL",
    "_InFlightRequest",
    "clear_oauth_tokens",
    "delete_api_key",
    "delete_github_token",
    "get_api_key",
    "get_github_token",
    "get_oauth_tokens",
    "has_valid_credentials",
    "logger",
    "nexus_client",
    "set_api_key",
    "set_github_token",
    "set_oauth_tokens",
]


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(import_module(module_name), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})
