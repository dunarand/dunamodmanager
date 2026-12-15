"""Mods repository domain package.

Exports the composite ModsRepository facade and its modular domain repositories.
"""

from dunamodmanager.core.db.repositories.mods.download_history_repo import DownloadHistoryRepo
from dunamodmanager.core.db.repositories.mods.facade import ModsRepository
from dunamodmanager.core.db.repositories.mods.local_files_repo import LocalFilesRepo
from dunamodmanager.core.db.repositories.mods.maintenance_repo import ModMaintenanceRepo
from dunamodmanager.core.db.repositories.mods.metadata_repo import ModMetadataRepo

__all__ = [
    "ModsRepository",
    "ModMetadataRepo",
    "LocalFilesRepo",
    "DownloadHistoryRepo",
    "ModMaintenanceRepo",
]
