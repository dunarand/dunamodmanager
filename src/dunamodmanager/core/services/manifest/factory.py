"""Factory for manifest serializers."""

from __future__ import annotations

from typing import Any

from dunamodmanager.core.services.manifest.base import BaseManifestWriter
from dunamodmanager.core.services.manifest.lsx_writer import LsxManifestWriter
from dunamodmanager.core.services.manifest.txt_writer import TxtLinesManifestWriter
from dunamodmanager.core.services.manifest.xml_writer import XmlListManifestWriter


def get_manifest_writer(strategy: str, plugin: Any = None) -> BaseManifestWriter | None:
    """Factory returning the appropriate manifest serializer for a strategy."""
    strat = (strategy or "").lower().strip()
    if strat in ("text_lines", "txt_lines", "plugins_txt"):
        return TxtLinesManifestWriter()
    if strat in ("xml_manifest", "xml_list"):
        mapping = None
        if plugin is not None:
            deploy_order = getattr(plugin, "deploy_order", None)
            if deploy_order is not None:
                mapping = getattr(deploy_order, "entry_mapping", None)
        return XmlListManifestWriter(entry_mapping=mapping)
    if strat in ("lsx_manifest", "lsx"):
        return LsxManifestWriter()
    return None
