"""Larian LSX load order manifest serializer (e.g. Baldur's Gate 3 modsettings.lsx)."""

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

GUSTAV_DEV_UUID = "28ac9ce2-2aba-8cda-b3b5-6e922f71b6b8"
GUSTAV_DEV_FOLDER = "GustavDev"
GUSTAV_DEV_NAME = "GustavDev"
GUSTAV_DEV_VERSION = "144115188075855872"
_LEGACY_DMM_CAMPAIGN_UUID = "28ac9ce2-2aba-8c35-1f06-aa79580e281e"
GUSTAV_X_UUID = "cb555efe-2d9e-131f-8195-a89329d218ea"
GUSTAV_X_FOLDER = "GustavX"
GUSTAV_X_VERSION = "36028797018963968"
LSX_CAMPAIGN_UUIDS = frozenset((GUSTAV_DEV_UUID, _LEGACY_DMM_CAMPAIGN_UUID, GUSTAV_X_UUID))


def _uses_mods_order(root: ET.Element) -> bool:
    version = root.find("version")
    if version is None:
        return False
    try:
        return (int(version.get("major", "")), int(version.get("minor", ""))) >= (4, 8)
    except ValueError:
        return False


def _child(parent: ET.Element, tag: str, node_id: str | None = None) -> ET.Element:
    attributes = {"id": node_id} if node_id is not None else {}
    child = parent.find(f"{tag}[@id='{node_id}']" if node_id is not None else tag)
    return child if child is not None else ET.SubElement(parent, tag, attributes)


def _module_uuid(node: ET.Element) -> str:
    attr = node.find("attribute[@id='UUID']")
    return attr.get("value", "").strip() if attr is not None else ""


def _module_order(node: ET.Element | None, entry_id: str) -> list[str]:
    if node is None:
        return []
    return list(
        dict.fromkeys(
            uuid
            for child in node.findall(f"node[@id='{entry_id}']")
            if (uuid := _module_uuid(child))
        )
    )


class LsxManifestWriter(BaseManifestWriter):
    """Writes and parses Larian engine modsettings.lsx manifests."""

    def generate_content(
        self,
        entries: list[ManifestEntry],
        plugin: Any,
        existing_content: str | None = None,
        *,
        preserve_external_order: bool = False,
    ) -> str:
        """Serializes entries into valid Larian LSX format, reconciling with existing
        content if present.
        """
        # Validate all active entries and ensure required module identities exist
        active_entries = [e for e in entries if e.enabled]
        for entry in active_entries:
            err_msg = entry.metadata_error or entry.metadata.get("metadata_error")
            if err_msg:
                raise ManifestSerializationError(
                    f"Cannot serialize manifest for '{getattr(plugin, 'game_id', 'unknown')}': "
                    f"metadata discovery failed for mod '{entry.name}': {err_msg}"
                )

            if entry.metadata.get("unresolved_packed_metadata"):
                pak_name = entry.metadata.get("unresolved_packed_file", "unknown")
                raise ManifestSerializationError(
                    f"Cannot serialize manifest for '{getattr(plugin, 'game_id', 'unknown')}': "
                    f"mod '{entry.name}' contains packed module '{pak_name}' "
                    "with unresolved metadata (missing required UUID)"
                )

            context = entry.to_template_context()
            uuid_val = str(context.get("uuid") or "").strip()
            if not uuid_val:
                raise ManifestSerializationError(
                    f"Cannot serialize manifest for '{getattr(plugin, 'game_id', 'unknown')}': "
                    f"enabled LSX entry '{entry.name}' (mod_uid={entry.mod_uid}) "
                    "is missing required UUID identity"
                )

        if existing_content and existing_content.strip():
            try:
                root = ET.fromstring(existing_content)
            except ET.ParseError as e:
                raise ManifestSerializationError(
                    f"Cannot reconcile manifest for '{getattr(plugin, 'game_id', 'unknown')}': "
                    f"existing LSX XML content is malformed: {e}"
                ) from e

            if root.tag != "save":
                raise ManifestSerializationError(
                    f"Cannot reconcile manifest for '{getattr(plugin, 'game_id', 'unknown')}': "
                    f"existing LSX root tag '{root.tag}' does not match expected 'save'"
                )

        else:
            root = ET.Element("save")
            ET.SubElement(root, "version", major="4", minor="8", revision="0", build="700")

        region = _child(root, "region", "ModuleSettings")
        children = _child(_child(region, "node", "root"), "children")
        mods_children = _child(_child(children, "node", "Mods"), "children")
        mods_only = _uses_mods_order(root)
        mod_order = children.find("node[@id='ModOrder']")
        order_children = None
        if mods_only:
            if mod_order is not None:
                children.remove(mod_order)
        else:
            order_children = _child(_child(children, "node", "ModOrder"), "children")

        existing_descs = {
            uuid.lower(): desc
            for desc in mods_children.findall("node[@id='ModuleShortDesc']")
            if (uuid := _module_uuid(desc))
        }
        existing_order = _module_order(order_children, "Module") or [
            _module_uuid(desc) for desc in existing_descs.values()
        ]

        before: list[str] = []
        after: list[str] = []
        seen_managed = False
        for uuid in existing_order:
            if uuid.lower() in LSX_CAMPAIGN_UUIDS:
                continue
            if any(entry.matches_identifier(uuid) for entry in entries):
                seen_managed = True
            elif seen_managed:
                after.append(uuid)
            else:
                before.append(uuid)

        listed = {uuid.lower() for uuid in existing_order}
        for uuid, desc in existing_descs.items():
            if uuid not in listed and uuid not in LSX_CAMPAIGN_UUIDS:
                if not any(entry.matches_identifier(uuid) for entry in entries):
                    after.append(_module_uuid(desc))

        if order_children is not None:
            order_children[:] = []
        mods_children[:] = []
        placed_uuids: set[str] = set()
        uuid_type = "guid" if mods_only else "FixedString"

        def add_module(
            uuid: str,
            folder: str,
            name: str,
            version: str = "1",
            md5: str = "",
            publish_handle: str = "0",
            existing_desc: ET.Element | None = None,
        ) -> None:
            if uuid.lower() in placed_uuids:
                return
            placed_uuids.add(uuid.lower())
            if order_children is not None:
                node = ET.SubElement(order_children, "node", id="Module")
                ET.SubElement(node, "attribute", id="UUID", value=uuid, type=uuid_type)
            if existing_desc is not None:
                mods_children.append(existing_desc)
                return

            desc = ET.SubElement(mods_children, "node", id="ModuleShortDesc")
            ET.SubElement(desc, "attribute", id="Folder", value=folder, type="LSString")
            ET.SubElement(desc, "attribute", id="MD5", value=md5, type="LSString")
            ET.SubElement(desc, "attribute", id="Name", value=name, type="LSString")
            if mods_only:
                ET.SubElement(
                    desc, "attribute", id="PublishHandle", value=publish_handle, type="uint64"
                )
            ET.SubElement(desc, "attribute", id="UUID", value=uuid, type=uuid_type)
            ET.SubElement(desc, "attribute", id="Version64", value=version, type="int64")

        if mods_only:
            campaign_uuid = GUSTAV_X_UUID
            campaign_folder = GUSTAV_X_FOLDER
            campaign_version = GUSTAV_X_VERSION
        else:
            campaign_uuid = (
                _LEGACY_DMM_CAMPAIGN_UUID
                if _LEGACY_DMM_CAMPAIGN_UUID in existing_descs
                and GUSTAV_DEV_UUID not in existing_descs
                else GUSTAV_DEV_UUID
            )
            campaign_folder = GUSTAV_DEV_FOLDER
            campaign_version = GUSTAV_DEV_VERSION
        add_module(
            campaign_uuid,
            campaign_folder,
            campaign_folder,
            campaign_version,
            existing_desc=existing_descs.get(campaign_uuid),
        )
        for uuid in before:
            add_module(uuid, uuid, uuid, existing_desc=existing_descs.get(uuid.lower()))
        if preserve_external_order and existing_order:
            ordered_active: list[ManifestEntry] = []
            used_indices: set[int] = set()
            for uuid in existing_order:
                if uuid.lower() in LSX_CAMPAIGN_UUIDS:
                    continue
                for idx, entry in enumerate(active_entries):
                    if idx in used_indices:
                        continue
                    if entry.matches_identifier(uuid):
                        ordered_active.append(entry)
                        used_indices.add(idx)
                        break
            for idx, entry in enumerate(active_entries):
                if idx not in used_indices:
                    ordered_active.append(entry)
        else:
            ordered_active = active_entries
        for entry in ordered_active:
            context = entry.to_template_context()
            uuid = str(context.get("uuid") or "").strip()
            if uuid.lower() in LSX_CAMPAIGN_UUIDS:
                continue
            name = str(context.get("name") or "")
            add_module(
                uuid,
                str(context.get("folder") or context.get("folder_name") or name),
                name,
                str(context.get("version") or context.get("Version64") or "1"),
                str(context.get("md5") or context.get("MD5") or ""),
                str(context.get("publish_handle") or context.get("PublishHandle") or "0"),
            )
        for uuid in after:
            add_module(uuid, uuid, uuid, existing_desc=existing_descs.get(uuid.lower()))

        self._indent_xml(root)
        xml_decl = '<?xml version="1.0" encoding="UTF-8"?>\n'
        return xml_decl + ET.tostring(root, encoding="utf-8").decode("utf-8") + "\n"

    def parse_content(self, content: str, plugin: Any = None) -> list[str]:
        """Parses UUIDs in load order from modsettings.lsx XML."""
        if not content.strip():
            return []
        try:
            root = ET.fromstring(content)
        except ET.ParseError as e:
            logger.debug("Failed parsing LSX XML content: %s", e)
            return []

        if not _uses_mods_order(root):
            order = _module_order(root.find(".//node[@id='ModOrder']/children"), "Module")
            if order:
                return order
        return _module_order(root.find(".//node[@id='Mods']/children"), "ModuleShortDesc")

    @staticmethod
    def _indent_xml(elem: ET.Element, level: int = 0) -> None:
        """Applies indentation formatting to XML elements."""
        indent = "    " * level
        if len(elem):
            if not elem.text or not elem.text.strip():
                elem.text = "\n" + indent + "    "
            if not elem.tail or not elem.tail.strip():
                elem.tail = "\n" + indent
            for child in elem:
                LsxManifestWriter._indent_xml(child, level + 1)
            if not child.tail or not child.tail.strip():  # pyright: ignore[reportPossiblyUnboundVariable]
                child.tail = "\n" + indent  # pyright: ignore[reportPossiblyUnboundVariable]
        else:
            if level and (not elem.tail or not elem.tail.strip()):
                elem.tail = "\n" + indent
