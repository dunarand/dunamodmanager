"""Centralized core constants for dunamodmanager."""

from typing import TYPE_CHECKING, Any

from dunamodmanager.core.constants.app import (
    APP_DISPLAY_NAME,
    APP_ID,
    APP_NAME,
)

if TYPE_CHECKING:
    from dunamodmanager.core.constants.app import APP_VERSION, USER_AGENT
from dunamodmanager.core.constants.archive import (
    ARCHIVE_EXTENSIONS,
    MAGIC_7Z,
    MAGIC_BZIP2,
    MAGIC_GZIP,
    MAGIC_RAR,
    MAGIC_TAR_USTAR,
    MAGIC_XZ,
    MAGIC_ZIP,
    MAGIC_ZIP_EOCD,
    MAX_ARCHIVE_FILES,
    MAX_UNCOMPRESSED_SIZE_BYTES,
)
from dunamodmanager.core.constants.database import (
    CURRENT_SCHEMA_VERSION,
    SQLITE_BUSY_TIMEOUT_MS,
    SQLITE_CONNECTION_TIMEOUT_SEC,
)
from dunamodmanager.core.constants.network import (
    DEFAULT_CONNECT_TIMEOUT_SEC,
    DEFAULT_READ_TIMEOUT_SEC,
    DOWNLOAD_STREAM_TIMEOUT,
    GITHUB_API_BASE_URL,
    KEYRING_GITHUB_TOKEN,
    KEYRING_OAUTH_ACCESS_TOKEN,
    KEYRING_OAUTH_REFRESH_TOKEN,
    KEYRING_SERVICE,
    KEYRING_USERNAME,
    OAUTH_AUTHORIZE_URL,
    OAUTH_TOKEN_URL,
    PREMIUM_DOWNLOAD_CHUNK_SIZE,
    STANDARD_DOWNLOAD_CHUNK_SIZE,
    THUNDERSTORE_API_BASE_URL,
    V1_BASE_URL,
    V2_GRAPHQL_URL,
    V3_BASE_URL,
)
from dunamodmanager.core.constants.paths import (
    DATABASE_FILENAME,
    DOWNLOADS_DIR_NAME,
    IMAGES_DIR_NAME,
    LOGS_DIR_NAME,
    SETTINGS_FILENAME,
    STAGING_DIR_NAME,
    STATE_FILENAME,
)

__all__ = [
    "APP_DISPLAY_NAME",
    "APP_ID",
    "APP_NAME",
    "APP_VERSION",
    "ARCHIVE_EXTENSIONS",
    "CURRENT_SCHEMA_VERSION",
    "DATABASE_FILENAME",
    "DEFAULT_CONNECT_TIMEOUT_SEC",
    "DEFAULT_READ_TIMEOUT_SEC",
    "DOWNLOADS_DIR_NAME",
    "DOWNLOAD_STREAM_TIMEOUT",
    "GITHUB_API_BASE_URL",
    "IMAGES_DIR_NAME",
    "KEYRING_GITHUB_TOKEN",
    "KEYRING_OAUTH_ACCESS_TOKEN",
    "KEYRING_OAUTH_REFRESH_TOKEN",
    "KEYRING_SERVICE",
    "KEYRING_USERNAME",
    "LOGS_DIR_NAME",
    "MAGIC_7Z",
    "MAGIC_BZIP2",
    "MAGIC_GZIP",
    "MAGIC_RAR",
    "MAGIC_TAR_USTAR",
    "MAGIC_XZ",
    "MAGIC_ZIP",
    "MAGIC_ZIP_EOCD",
    "MAX_ARCHIVE_FILES",
    "MAX_UNCOMPRESSED_SIZE_BYTES",
    "OAUTH_AUTHORIZE_URL",
    "OAUTH_TOKEN_URL",
    "PREMIUM_DOWNLOAD_CHUNK_SIZE",
    "SETTINGS_FILENAME",
    "SQLITE_BUSY_TIMEOUT_MS",
    "SQLITE_CONNECTION_TIMEOUT_SEC",
    "STAGING_DIR_NAME",
    "STANDARD_DOWNLOAD_CHUNK_SIZE",
    "STATE_FILENAME",
    "THUNDERSTORE_API_BASE_URL",
    "USER_AGENT",
    "V1_BASE_URL",
    "V2_GRAPHQL_URL",
    "V3_BASE_URL",
]


def __getattr__(name: str) -> Any:
    if name in ("APP_VERSION", "USER_AGENT"):
        from dunamodmanager.core.constants import app as app_constants

        value = getattr(app_constants, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
