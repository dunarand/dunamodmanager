"""Standard filesystem filenames and directory constants."""

# Standard configuration and state filenames
SETTINGS_FILENAME: str = "settings.json"
STATE_FILENAME: str = "state.json"
DATABASE_FILENAME: str = "dmm.sqlite"

# Standard directory names under XDG base paths
LOGS_DIR_NAME: str = "logs"
IMAGES_DIR_NAME: str = "images"
DOWNLOADS_DIR_NAME: str = "downloads"
STAGING_DIR_NAME: str = "staging"

__all__ = [
    "DATABASE_FILENAME",
    "DOWNLOADS_DIR_NAME",
    "IMAGES_DIR_NAME",
    "LOGS_DIR_NAME",
    "SETTINGS_FILENAME",
    "STAGING_DIR_NAME",
    "STATE_FILENAME",
]
