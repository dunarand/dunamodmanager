"""Load-order manifest and text-file serialization package."""

from __future__ import annotations

from dunamodmanager.core.services.manifest.base import (
    BaseManifestWriter,
    ManifestEntry,
    ManifestRevision,
    ManifestSerializationError,
    ManifestStaleOperationError,
    ManifestSyncError,
    ManifestWriteReceipt,
    allocate_manifest_generation,
    get_committed_manifest_generation,
    lock_manifest_target,
)
from dunamodmanager.core.services.manifest.factory import get_manifest_writer
from dunamodmanager.core.services.manifest.lsx_writer import LsxManifestWriter
from dunamodmanager.core.services.manifest.metadata import (
    extract_all_mod_manifest_metadata,
    extract_mod_manifest_metadata,
)
from dunamodmanager.core.services.manifest.sync_service import (
    ManifestImportResult,
    ManifestImportStatus,
    ManifestStateReport,
    ManifestSyncResult,
    ManifestSyncService,
    ManifestSyncStatus,
)
from dunamodmanager.core.services.manifest.txt_writer import TxtLinesManifestWriter
from dunamodmanager.core.services.manifest.xml_writer import XmlListManifestWriter

__all__ = [
    "BaseManifestWriter",
    "ManifestEntry",
    "ManifestImportResult",
    "ManifestImportStatus",
    "ManifestRevision",
    "ManifestSerializationError",
    "ManifestStaleOperationError",
    "ManifestStateReport",
    "ManifestSyncError",
    "ManifestSyncResult",
    "ManifestSyncStatus",
    "ManifestWriteReceipt",
    "TxtLinesManifestWriter",
    "XmlListManifestWriter",
    "LsxManifestWriter",
    "ManifestSyncService",
    "get_manifest_writer",
    "extract_all_mod_manifest_metadata",
    "extract_mod_manifest_metadata",
    "allocate_manifest_generation",
    "get_committed_manifest_generation",
    "lock_manifest_target",
]
