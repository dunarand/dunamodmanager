"""Factory for manifest serializers."""

from __future__ import annotations

from dunamodmanager.core.services.manifest.base import BaseManifestWriter
from dunamodmanager.core.services.manifest.lsx_writer import LsxManifestWriter
from dunamodmanager.core.services.manifest.txt_writer import TxtLinesManifestWriter
from dunamodmanager.core.services.manifest.xml_writer import XmlListManifestWriter


def get_manifest_writer(strategy: str) -> BaseManifestWriter | None:
    """Factory returning the appropriate manifest serializer for a strategy."""
    strat = (strategy or "").lower().strip()
    if strat in ("text_lines", "txt_lines", "plugins_txt"):
        return TxtLinesManifestWriter()
    if strat in ("xml_manifest", "xml_list"):
        return XmlListManifestWriter()
    if strat in ("lsx_manifest", "lsx"):
        return LsxManifestWriter()
    return None
