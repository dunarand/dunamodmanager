"""XML list-based load order manifest serializer.

Serializes ordered mod identifiers inside a configured XML root and container element
while preserving unrelated siblings, container attributes, and nested item subtrees.
"""

from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any

from dunamodmanager.core.services.manifest.base import (
    BaseManifestWriter,
    ManifestEntry,
    ManifestSerializationError,
)

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class _AnchoredXmlElement:
    elem: ET.Element
    text: str


class XmlListManifestWriter(BaseManifestWriter):
    """Writes and parses XML list mod configurations."""

    def __init__(self, entry_mapping: dict[str, Any] | None = None) -> None:
        self._entry_mapping: dict[str, Any] = dict(entry_mapping) if entry_mapping else {}

    def _resolve_schema(self, plugin: Any = None) -> tuple[str, str, str, str, str]:
        mapping = self._entry_mapping
        if plugin is not None:
            deploy_order = getattr(plugin, "deploy_order", None)
            plugin_mapping = getattr(deploy_order, "entry_mapping", None)
            if isinstance(plugin_mapping, dict):
                mapping = plugin_mapping
        root_tag = str(mapping.get("root_tag", "ModsConfigData"))
        container_tag = str(mapping.get("container_tag", "activeMods"))
        item_tag = str(mapping.get("item_tag", "li"))
        id_field = str(mapping.get("id_field", "package_id"))
        version_str = str(mapping.get("version", ""))
        return root_tag, container_tag, item_tag, id_field, version_str

    def generate_content(
        self,
        entries: list[ManifestEntry],
        plugin: Any,
        existing_content: str | None = None,
        *,
        preserve_external_order: bool = False,
    ) -> str:
        """Serializes entries into an XML structure, reconciling with existing content
        if present without discarding attributes, nested subtrees, or unrelated siblings.
        """
        root_tag, container_tag, item_tag, id_field, version_str = self._resolve_schema(plugin)
        mapping: dict[str, Any] = getattr(plugin.deploy_order, "entry_mapping", {}) or {}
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
        builtins_lower = {b.lower() for b in builtins}

        active_entries = [e for e in entries if e.enabled]
        formatted_active: list[tuple[ManifestEntry, str]] = []
        active_by_uid: dict[str, list[tuple[ManifestEntry, str]]] = {}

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
            ident = str(val).strip()
            pair = (entry, ident)
            formatted_active.append(pair)
            active_by_uid.setdefault(entry.mod_uid, []).append(pair)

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

            containers = root.findall(container_tag)
            if len(containers) > 1:
                raise ManifestSerializationError(
                    f"Cannot reconcile XML manifest for '{getattr(plugin, 'game_id', 'unknown')}': "
                    f"found multiple '{container_tag}' containers under '{root_tag}'"
                )
            container = containers[0] if containers else ET.SubElement(root, container_tag)

            existing_children = list(container)
            preserved_non_items: list[ET.Element] = []
            builtin_elems: dict[str, ET.Element] = {}
            managed_elems: dict[str, ET.Element] = {}
            unmanaged_before: list[_AnchoredXmlElement] = []
            unmanaged_by_anchor: dict[str, list[_AnchoredXmlElement]] = {}

            existing_managed_anchors: list[tuple[str, ManifestEntry]] = []
            last_surviving_active_by_anchor: dict[str, str | None] = {}
            last_active_anchor_key: str | None = None
            last_managed_anchor_key: str | None = None
            active_uid_set = set(active_by_uid)

            for elem in existing_children:
                if elem.tag != item_tag:
                    preserved_non_items.append(elem)
                    continue
                text = (elem.text or "").strip()
                if not text:
                    # Keep empty/metadata-only elements intact rather than dropping them.
                    if elem.attrib or len(elem):
                        preserved_non_items.append(elem)
                    continue

                text_lower = text.lower()
                if text_lower in builtins_lower:
                    builtin_elems.setdefault(text_lower, elem)
                    continue

                matched_entry = next((e for e in entries if e.matches_identifier(text)), None)
                if matched_entry is None:
                    anchored = _AnchoredXmlElement(elem=elem, text=text)
                    if last_managed_anchor_key is None:
                        unmanaged_before.append(anchored)
                    else:
                        unmanaged_by_anchor.setdefault(last_managed_anchor_key, []).append(anchored)
                    continue

                anchor_key = matched_entry.mod_uid
                existing_managed_anchors.append((anchor_key, matched_entry))
                managed_elems.setdefault(text_lower, elem)
                last_managed_anchor_key = anchor_key
                if anchor_key in active_uid_set:
                    last_active_anchor_key = anchor_key
                last_surviving_active_by_anchor[anchor_key] = last_active_anchor_key

            # Re-home unmanaged elements anchored to disabled/removed managed entries.
            for anchor_key, _ in existing_managed_anchors:
                if anchor_key in active_uid_set:
                    continue
                orphans = unmanaged_by_anchor.pop(anchor_key, [])
                if not orphans:
                    continue
                fallback = last_surviving_active_by_anchor.get(anchor_key)
                if fallback is not None and fallback in active_uid_set:
                    unmanaged_by_anchor.setdefault(fallback, []).extend(orphans)
                else:
                    unmanaged_before.extend(orphans)

            if preserve_external_order:
                ordered_output: list[tuple[ManifestEntry, str]] = []
                emitted_uids: set[str] = set()
                for anchor_key, _ in existing_managed_anchors:
                    if anchor_key in emitted_uids:
                        continue
                    if anchor_key in active_by_uid:
                        ordered_output.extend(active_by_uid[anchor_key])
                        emitted_uids.add(anchor_key)
                for pair in formatted_active:
                    if pair[0].mod_uid not in emitted_uids:
                        ordered_output.append(pair)
            else:
                ordered_output = formatted_active

            # Replace children in-place without clearing container.attrib.
            new_children: list[ET.Element] = []
            placed_identities: set[str] = set()

            for b in builtins:
                b_lower = b.lower()
                if b_lower not in placed_identities:
                    existing_b = builtin_elems.get(b_lower)
                    if existing_b is not None:
                        new_children.append(existing_b)
                    else:
                        item = ET.Element(item_tag)
                        item.text = b
                        new_children.append(item)
                    placed_identities.add(b_lower)

            def _emit_unmanaged(items: list[_AnchoredXmlElement]) -> None:
                for anchored in items:
                    u_lower = anchored.text.lower()
                    if u_lower not in placed_identities:
                        new_children.append(anchored.elem)
                        placed_identities.add(u_lower)

            _emit_unmanaged(unmanaged_before)

            emitted_anchor_unmanaged: set[str] = set()
            for idx, (entry, val) in enumerate(ordered_output):
                val_lower = val.lower()
                if val_lower not in placed_identities:
                    existing_m = managed_elems.get(val_lower)
                    if existing_m is not None:
                        new_children.append(existing_m)
                    else:
                        item = ET.Element(item_tag)
                        item.text = val
                        new_children.append(item)
                    placed_identities.add(val_lower)
                next_uid = (
                    ordered_output[idx + 1][0].mod_uid if idx + 1 < len(ordered_output) else None
                )
                if next_uid != entry.mod_uid and entry.mod_uid not in emitted_anchor_unmanaged:
                    _emit_unmanaged(unmanaged_by_anchor.pop(entry.mod_uid, []))
                    emitted_anchor_unmanaged.add(entry.mod_uid)

            for leftover in unmanaged_by_anchor.values():
                _emit_unmanaged(leftover)

            new_children.extend(preserved_non_items)
            container[:] = new_children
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

            for _entry, val in formatted_active:
                if val.lower() not in placed_identities:
                    item = ET.SubElement(container, item_tag)
                    item.text = val
                    placed_identities.add(val.lower())

        self._indent_xml(root)
        xml_decl = '<?xml version="1.0" encoding="utf-8"?>\n'
        return xml_decl + ET.tostring(root, encoding="utf-8").decode("utf-8") + "\n"

    def parse_content(self, content: str, plugin: Any = None) -> list[str]:
        """Parses direct item children from the configured active container element."""
        if not content.strip():
            return []

        root_tag, container_tag, item_tag, _id_field, _version = self._resolve_schema(plugin)
        try:
            root = ET.fromstring(content)
        except ET.ParseError as e:
            logger.debug("Failed parsing XML manifest content: %s", e)
            return []

        if root.tag != root_tag:
            logger.debug(
                "XML manifest root tag '%s' does not match configured '%s'",
                root.tag,
                root_tag,
            )
            return []

        containers = root.findall(container_tag)
        if len(containers) != 1:
            return []

        items: list[str] = []
        for elem in containers[0]:
            if elem.tag != item_tag:
                continue
            text = (elem.text or "").strip()
            if text:
                items.append(text)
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
