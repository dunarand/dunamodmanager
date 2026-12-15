"""XML list-based load order manifest serializer.

Used for games like RimWorld (ModsConfig.xml) and Bannerlord (LauncherData.xml).
"""

from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from typing import Any

from dunamodmanager.core.services.manifest.base import (
    BaseManifestWriter,
    ManifestEntry,
    ManifestSerializationError,
)

logger = logging.getLogger(__name__)


class XmlListManifestWriter(BaseManifestWriter):
    """Writes and parses XML list mod configurations."""

    def generate_content(
        self,
        entries: list[ManifestEntry],
        plugin: Any,
        existing_content: str | None = None,
    ) -> str:
        """Serializes entries into an XML structure, reconciling with existing content
        if present.
        """
        mapping: dict[str, Any] = getattr(plugin.deploy_order, "entry_mapping", {}) or {}
        root_tag = str(mapping.get("root_tag", "ModsConfigData"))
        container_tag = str(mapping.get("container_tag", "activeMods"))
        item_tag = str(mapping.get("item_tag", "li"))
        id_field = str(mapping.get("id_field", "package_id"))
        version_str = str(mapping.get("version", ""))
        hardcoded_masters = [
            h.strip()
            for h in (getattr(plugin.deploy_order, "hardcoded_masters", None) or [])
            if h.strip()
        ]
        required_entries = [
            str(r).strip() for r in (mapping.get("required_entries") or []) if str(r).strip()
        ]
        builtins: list[str] = []
        for b in hardcoded_masters + required_entries:
            if b not in builtins:
                builtins.append(b)

        # Validate active entries
        active_entries = [e for e in entries if e.enabled]
        for entry in active_entries:
            err_msg = entry.metadata_error or entry.metadata.get("metadata_error")
            if err_msg:
                raise ManifestSerializationError(
                    f"Cannot serialize manifest for '{getattr(plugin, 'game_id', 'unknown')}': "
                    f"metadata discovery failed for mod '{entry.name}': {err_msg}"
                )

            context = entry.to_template_context()
            val = context.get(id_field)
            if val is None or not str(val).strip():
                raise ManifestSerializationError(
                    f"Cannot serialize manifest for '{getattr(plugin, 'game_id', 'unknown')}': "
                    f"enabled entry '{entry.name}' is missing required identity field '{id_field}'"
                )

        if existing_content and existing_content.strip():
            try:
                root = ET.fromstring(existing_content)
            except Exception as e:
                raise ManifestSerializationError(
                    f"Cannot reconcile XML manifest for '{getattr(plugin, 'game_id', 'unknown')}': "
                    f"existing XML manifest is malformed: {e}"
                ) from e

            if root.tag != root_tag:
                raise ManifestSerializationError(
                    f"Cannot reconcile XML manifest for '{getattr(plugin, 'game_id', 'unknown')}': "
                    f"existing root tag '{root.tag}' does not match expected '{root_tag}'"
                )

            container = root.find(container_tag)
            if container is None:
                container = ET.SubElement(root, container_tag)

            # Reconcile container items
            existing_items = list(container)
            unmanaged_before: list[str] = []
            unmanaged_after: list[str] = []
            found_managed = False

            for elem in existing_items:
                text = (elem.text or "").strip()
                if not text:
                    continue
                is_builtin = any(text.lower() == b.lower() for b in builtins)
                matched_entry = next((e for e in entries if e.matches_identifier(text)), None)
                if matched_entry is None and not is_builtin:
                    if not found_managed:
                        unmanaged_before.append(text)
                    else:
                        unmanaged_after.append(text)
                else:
                    found_managed = True

            container.clear()
            placed_identities: set[str] = set()

            # 1. Builtins
            for b in builtins:
                if b.lower() not in placed_identities:
                    item = ET.SubElement(container, item_tag)
                    item.text = b
                    placed_identities.add(b.lower())

            # 2. Unmanaged items before managed items
            for u_text in unmanaged_before:
                if u_text.lower() not in placed_identities:
                    item = ET.SubElement(container, item_tag)
                    item.text = u_text
                    placed_identities.add(u_text.lower())

            # 3. Active DMM entries in active order
            for entry in active_entries:
                context = entry.to_template_context()
                val = str(context.get(id_field)).strip()
                if val.lower() not in placed_identities:
                    item = ET.SubElement(container, item_tag)
                    item.text = val
                    placed_identities.add(val.lower())

            # 4. Unmanaged items after managed items
            for u_text in unmanaged_after:
                if u_text.lower() not in placed_identities:
                    item = ET.SubElement(container, item_tag)
                    item.text = u_text
                    placed_identities.add(u_text.lower())
        else:
            root = ET.Element(root_tag)
            if version_str:
                ver_elem = ET.SubElement(root, "version")
                ver_elem.text = version_str

            container = ET.SubElement(root, container_tag)
            placed_identities = set()

            for b in builtins:
                if b.lower() not in placed_identities:
                    item = ET.SubElement(container, item_tag)
                    item.text = b
                    placed_identities.add(b.lower())

            for entry in active_entries:
                context = entry.to_template_context()
                val = str(context.get(id_field)).strip()
                if val.lower() not in placed_identities:
                    item = ET.SubElement(container, item_tag)
                    item.text = val
                    placed_identities.add(val.lower())

        self._indent_xml(root)
        xml_decl = '<?xml version="1.0" encoding="utf-8"?>\n'
        return xml_decl + ET.tostring(root, encoding="utf-8").decode("utf-8") + "\n"

    def parse_content(self, content: str) -> list[str]:
        """Parses active item strings from an XML document."""
        if not content.strip():
            return []

        try:
            root = ET.fromstring(content)
        except Exception as e:
            logger.debug("Failed parsing XML manifest content: %s", e)
            return []

        items: list[str] = []
        # Search for elements under activeMods or all 'li' items
        for elem in root.iter():
            if elem.tag in ("li", "Id", "ModId", "string") and elem.text and elem.text.strip():
                items.append(elem.text.strip())

        return items

    @staticmethod
    def _indent_xml(elem: ET.Element, level: int = 0) -> None:
        """Applies readable indentation formatting to XML elements."""
        indent = "  " * level
        if len(elem):
            if not elem.text or not elem.text.strip():
                elem.text = "\n" + indent + "  "
            if not elem.tail or not elem.tail.strip():
                elem.tail = "\n" + indent
            for child in elem:
                XmlListManifestWriter._indent_xml(child, level + 1)
            if not child.tail or not child.tail.strip():  # pyright: ignore[reportPossiblyUnboundVariable]
                child.tail = "\n" + indent  # pyright: ignore[reportPossiblyUnboundVariable]
        else:
            if level and (not elem.tail or not elem.tail.strip()):
                elem.tail = "\n" + indent
