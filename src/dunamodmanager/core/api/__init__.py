"""Nexus Mods, GitHub, and Thunderstore API integration package."""

import logging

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
