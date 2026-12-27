"""Network, API, and authentication constants."""

# Timeouts
DEFAULT_CONNECT_TIMEOUT_SEC: float = 10.0
DEFAULT_READ_TIMEOUT_SEC: float = 30.0
DOWNLOAD_STREAM_TIMEOUT: tuple[float, float] = (15.0, 60.0)

# Chunk sizes (bytes)
STANDARD_DOWNLOAD_CHUNK_SIZE: int = 65536  # 64 KiB
PREMIUM_DOWNLOAD_CHUNK_SIZE: int = 524288  # 512 KiB

# Keyring service and username keys
KEYRING_SERVICE: str = "dunamodmanager"
KEYRING_USERNAME: str = "nexus_api_key"
KEYRING_OAUTH_ACCESS_TOKEN: str = "nexus_oauth_access_token"
KEYRING_OAUTH_REFRESH_TOKEN: str = "nexus_oauth_refresh_token"
KEYRING_GITHUB_TOKEN: str = "github_personal_access_token"

# GitHub & Thunderstore API endpoints
GITHUB_API_BASE_URL: str = "https://api.github.com"
THUNDERSTORE_API_BASE_URL: str = "https://thunderstore.io"

# Nexus Mods API endpoints
V1_BASE_URL: str = "https://api.nexusmods.com/v1"
V2_GRAPHQL_URL: str = "https://api.nexusmods.com/v2/graphql"
V3_BASE_URL: str = "https://api.nexusmods.com/v3"

# Shared cooldown for repeated Nexus requirement lookups.
NEXUS_REQUIREMENTS_COOLDOWN_SECONDS: int = 30

# Empty until DMM has a registered OAuth client.
NEXUS_OAUTH_CLIENT_ID: str = ""

# Nexus Mods OAuth endpoints
OAUTH_AUTHORIZE_URL: str = "https://users.nexusmods.com/oauth/authorize"
OAUTH_TOKEN_URL: str = "https://users.nexusmods.com/oauth/token"

__all__ = [
    "DEFAULT_CONNECT_TIMEOUT_SEC",
    "DEFAULT_READ_TIMEOUT_SEC",
    "DOWNLOAD_STREAM_TIMEOUT",
    "GITHUB_API_BASE_URL",
    "KEYRING_GITHUB_TOKEN",
    "KEYRING_OAUTH_ACCESS_TOKEN",
    "KEYRING_OAUTH_REFRESH_TOKEN",
    "KEYRING_SERVICE",
    "KEYRING_USERNAME",
    "NEXUS_OAUTH_CLIENT_ID",
    "NEXUS_REQUIREMENTS_COOLDOWN_SECONDS",
    "OAUTH_AUTHORIZE_URL",
    "OAUTH_TOKEN_URL",
    "PREMIUM_DOWNLOAD_CHUNK_SIZE",
    "STANDARD_DOWNLOAD_CHUNK_SIZE",
    "THUNDERSTORE_API_BASE_URL",
    "V1_BASE_URL",
    "V2_GRAPHQL_URL",
    "V3_BASE_URL",
]
