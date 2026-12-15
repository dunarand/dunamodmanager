"""Metadata extractor for staged mod assets (e.g. info.json, About/About.xml, SubModule.xml)."""

from __future__ import annotations

import json
import logging
from enum import Enum
from itertools import chain, islice
from pathlib import Path
from typing import Any
from uuid import UUID
from xml.etree.ElementTree import ParseError

from dunamodmanager.core.metadata_limits import (
    MetadataLimitError,
    check_json_structure,
    parse_bounded_xml,
    read_bounded_metadata,
)
from dunamodmanager.core.plugins.models import DeploymentManifest
from dunamodmanager.core.services.manifest.larian_pak import iter_pak_metadata

logger = logging.getLogger(__name__)

MAX_MANIFEST_DOCUMENT_BYTES = 8 * 1024 * 1024
MAX_DEPLOYMENT_MANIFEST_BYTES = 32 * 1024 * 1024
MAX_MANIFEST_TOTAL_BYTES = 128 * 1024 * 1024
MAX_MANIFEST_DOCUMENTS = 10_000
MAX_MANIFEST_RECORDS = 50_000
MAX_MANIFEST_JSON_TOKENS = 100_000
MAX_MANIFEST_TOTAL_JSON_TOKENS = 1_000_000
MAX_DEPLOYMENT_MANIFEST_JSON_TOKENS = 2_000_000


class ManifestMetadataBudget:
    """Share document and output limits across one manifest build."""

    def __init__(self) -> None:
        self.remaining_bytes = MAX_MANIFEST_TOTAL_BYTES
        self.remaining_documents = MAX_MANIFEST_DOCUMENTS
        self.remaining_records = MAX_MANIFEST_RECORDS
        self.remaining_json_tokens = MAX_MANIFEST_TOTAL_JSON_TOKENS

    def read(self, path: Path, max_bytes: int) -> bytes:
        self.add_document()
        data = read_bounded_metadata(path, min(max_bytes, self.remaining_bytes))
        self.charge_bytes(len(data))
        return data

    def add_document(self) -> None:
        if self.remaining_documents == 0:
            raise MetadataLimitError("Manifest metadata exceeds document count limit")
        self.remaining_documents -= 1

    def charge_bytes(self, size: int) -> None:
        if size > self.remaining_bytes:
            raise MetadataLimitError("Manifest metadata exceeds total size limit")
        self.remaining_bytes -= size

    def add_record(self) -> None:
        if self.remaining_records == 0:
            raise MetadataLimitError("Manifest metadata exceeds record count limit")
        self.remaining_records -= 1

    def read_package_json(self, path: Path) -> Any:
        content = self.read(path, MAX_MANIFEST_DOCUMENT_BYTES).decode("utf-8")
        tokens = check_json_structure(
            content, min(MAX_MANIFEST_JSON_TOKENS, self.remaining_json_tokens)
        )
        self.remaining_json_tokens -= tokens
        return json.loads(content)


class _ManifestInput(Enum):
    UNLOADED = 0


def load_deployment_manifest(
    staged_dir: Path, budget: ManifestMetadataBudget
) -> DeploymentManifest | None:
    """Load deployment manifest from staged directory if present."""
    manifest_path = staged_dir / ".dmm_manifest.json"
    if manifest_path.is_file():
        try:
            if manifest_path.is_symlink():
                raise ValueError(f"Deployment manifest must not be a symlink: {manifest_path}")
            content = budget.read(manifest_path, MAX_DEPLOYMENT_MANIFEST_BYTES).decode("utf-8")
            check_json_structure(content, MAX_DEPLOYMENT_MANIFEST_JSON_TOKENS)
            return DeploymentManifest.from_json(content)
        except MetadataLimitError:
            raise
        except Exception as e:
            logger.debug("Failed reading deployment manifest at %s: %s", manifest_path, e)
    return None


def _packed_module_info(content: bytes) -> dict[str, str]:
    root = parse_bounded_xml(content)
    modules = root.findall("./region[@id='Config']/node/children/node[@id='ModuleInfo']")
    if root.tag != "save" or len(modules) != 1:
        raise ValueError("Expected exactly one ModuleInfo node in the Config region")

    fields = {
        attr.get("id", ""): attr.get("value", "").strip()
        for attr in modules[0].findall("attribute")
    }
    try:
        module_uuid = str(UUID(fields.get("UUID", "")))
    except ValueError as exc:
        raise ValueError("ModuleInfo has a missing or invalid UUID") from exc
    folder = fields.get("Folder", "")
    if not folder:
        raise ValueError("ModuleInfo is missing Folder")
    try:
        version = int(fields.get("Version64") or fields.get("Version") or "1")
    except ValueError as exc:
        raise ValueError("ModuleInfo has an invalid version number") from exc
    if not -(1 << 63) <= version < (1 << 63):
        raise ValueError("ModuleInfo version exceeds the signed 64-bit range")
    try:
        publish_handle = int(fields.get("PublishHandle") or "0")
    except ValueError as exc:
        raise ValueError("ModuleInfo has an invalid PublishHandle") from exc
    if not 0 <= publish_handle < (1 << 64):
        raise ValueError("ModuleInfo PublishHandle exceeds the unsigned 64-bit range")

    return {
        "uuid": module_uuid,
        "name": fields.get("Name") or folder,
        "folder": folder,
        "folder_name": folder,
        "version": str(version),
        "md5": fields.get("MD5", ""),
        "publish_handle": str(publish_handle),
    }


def extract_all_mod_manifest_metadata(
    staged_dir: Path,
    entry_mapping: dict[str, Any] | None = None,
    *,
    budget: ManifestMetadataBudget | None = None,
    manifest: DeploymentManifest | None | _ManifestInput = _ManifestInput.UNLOADED,
    read_larian_paks: bool = False,
) -> list[dict[str, Any]]:
    """Inspects a staged mod directory to extract all package IDs, UUIDs, and folder names."""
    base_meta: dict[str, Any] = {
        "package_id": "",
        "name": staged_dir.name,
        "folder": staged_dir.name,
        "folder_name": staged_dir.name,
        "uuid": "",
        "version": "1",
    }

    budget = budget if budget is not None else ManifestMetadataBudget()
    if not staged_dir.is_dir():
        budget.add_record()
        return [base_meta]

    # 0. Check deployed manifest or directory structure to detect base folder
    detected_folder: str | None = None
    if isinstance(manifest, _ManifestInput):
        manifest = load_deployment_manifest(staged_dir, budget)
    if manifest and manifest.deployed_files:
        for rec in manifest.deployed_files:
            candidates = [rec.rel_path, rec.source_rel_path]
            for c_path in candidates:
                if not c_path:
                    continue
                parts = Path(c_path).parts
                if len(parts) >= 2 and parts[0].lower() in ("mods", "mod"):
                    detected_folder = parts[1]
                    break
                for i, part in enumerate(parts):
                    if part.lower() == "content" and i > 0:
                        detected_folder = parts[i - 1]
                        break
                if detected_folder:
                    break
            if detected_folder:
                break

    if not detected_folder:
        for sub_name in ("Mods", "mods"):
            sub_mods = staged_dir / sub_name
            if sub_mods.is_dir():
                first_child = next(
                    (p for p in sub_mods.iterdir() if p.is_dir() and not p.name.startswith(".")),
                    None,
                )
                if first_child is not None:
                    detected_folder = first_child.name
                    break

    if not detected_folder:
        top_dirs = list(
            islice(
                (p for p in staged_dir.iterdir() if p.is_dir() and not p.name.startswith(".")), 2
            )
        )
        if len(top_dirs) == 1:
            detected_folder = top_dirs[0].name

    if detected_folder:
        base_meta["folder"] = detected_folder
        base_meta["folder_name"] = detected_folder
        base_meta["name"] = detected_folder

    extracted_modules: list[dict[str, Any]] = []

    def add_module(meta: dict[str, Any]) -> None:
        budget.add_record()
        extracted_modules.append(meta)

    # 1. Check for info.json (BG3 / Larian mods)
    for info_path in staged_dir.rglob("info.json"):
        if info_path.is_file():
            try:
                data = budget.read_package_json(info_path)
                if isinstance(data, dict):
                    mods_list = data.get("mods")
                    if isinstance(mods_list, list) and mods_list:
                        for mod_item in mods_list:
                            if not isinstance(mod_item, dict):
                                continue
                            item_meta = dict(base_meta)
                            if mod_item.get("UUID"):
                                item_meta["uuid"] = str(mod_item["UUID"])
                            if mod_item.get("Folder"):
                                item_meta["folder"] = str(mod_item["Folder"])
                                item_meta["folder_name"] = str(mod_item["Folder"])
                            if mod_item.get("Name"):
                                item_meta["name"] = str(mod_item["Name"])
                            elif mod_item.get("Folder"):
                                item_meta["name"] = str(mod_item["Folder"])
                            if mod_item.get("Version64"):
                                item_meta["version"] = str(mod_item["Version64"])
                            elif mod_item.get("Version"):
                                item_meta["version"] = str(mod_item["Version"])
                            if mod_item.get("MD5"):
                                item_meta["md5"] = str(mod_item["MD5"])
                            item_meta.update(mod_item)
                            add_module(item_meta)
                    else:
                        item_meta = dict(base_meta)
                        if data.get("UUID"):
                            item_meta["uuid"] = str(data["UUID"])
                        if data.get("Folder"):
                            item_meta["folder"] = str(data["Folder"])
                            item_meta["folder_name"] = str(data["Folder"])
                        if data.get("Name"):
                            item_meta["name"] = str(data["Name"])
                        elif data.get("Folder"):
                            item_meta["name"] = str(data["Folder"])
                        if data.get("Version64"):
                            item_meta["version"] = str(data["Version64"])
                        elif data.get("Version"):
                            item_meta["version"] = str(data["Version"])
                        if data.get("MD5"):
                            item_meta["md5"] = str(data["MD5"])
                        item_meta.update(data)
                        add_module(item_meta)
            except MetadataLimitError:
                raise
            except Exception as e:
                logger.debug("Failed reading info.json at %s: %s", info_path, e)
                error_item = dict(base_meta)
                error_item["metadata_error"] = f"Failed reading info.json at {info_path.name}: {e}"
                add_module(error_item)

    # 2. Check for Larian meta.lsx if not found in info.json
    if not extracted_modules:
        for lsx_path in staged_dir.rglob("meta.lsx"):
            if lsx_path.is_file():
                try:
                    root = parse_bounded_xml(budget.read(lsx_path, MAX_MANIFEST_DOCUMENT_BYTES))
                    item_meta = dict(base_meta)
                    found_any = False
                    for node in root.iter("attribute"):
                        attr_id = node.get("id")
                        attr_val = node.get("value")
                        if attr_id == "Folder" and attr_val:
                            item_meta["folder"] = attr_val
                            item_meta["folder_name"] = attr_val
                            if not item_meta.get("name") or item_meta["name"] == staged_dir.name:
                                item_meta["name"] = attr_val
                            found_any = True
                        elif attr_id == "UUID" and attr_val:
                            item_meta["uuid"] = attr_val
                            found_any = True
                        elif attr_id == "Name" and attr_val:
                            item_meta["name"] = attr_val
                            found_any = True
                        elif attr_id == "Version64" and attr_val:
                            item_meta["version"] = attr_val
                            found_any = True
                    if found_any:
                        add_module(item_meta)
                except MetadataLimitError:
                    raise
                except Exception as e:
                    logger.debug("Failed parsing meta.lsx at %s: %s", lsx_path, e)
                    error_item = dict(base_meta)
                    error_item["metadata_error"] = (
                        f"Failed parsing meta.lsx at {lsx_path.name}: {e}"
                    )
                    add_module(error_item)

    # 3. Check for RimWorld About/About.xml
    if not extracted_modules:
        for about_path in chain(
            (staged_dir / "About" / "About.xml",),
            staged_dir.glob("*/About/About.xml"),
            (staged_dir / "Mods").glob("*/About/About.xml"),
        ):
            if not about_path.is_file():
                continue
            try:
                root = parse_bounded_xml(budget.read(about_path, MAX_MANIFEST_DOCUMENT_BYTES))
                item_meta = dict(base_meta)
                pkg_id_elem = root.find("packageId")
                if pkg_id_elem is not None and pkg_id_elem.text:
                    pkg_id = pkg_id_elem.text.strip()
                    item_meta["package_id"] = pkg_id
                    item_meta["uuid"] = pkg_id
                    item_meta["folder"] = pkg_id
                    item_meta["folder_name"] = pkg_id
                name_elem = root.find("name")
                if name_elem is not None and name_elem.text:
                    item_meta["name"] = name_elem.text.strip()
                add_module(item_meta)
            except MetadataLimitError:
                raise
            except Exception as e:
                logger.debug("Failed parsing About.xml at %s: %s", about_path, e)
                error_item = dict(base_meta)
                error_item["metadata_error"] = f"Failed parsing About.xml at {about_path.name}: {e}"
                add_module(error_item)

    # 4. Check for Bannerlord SubModule.xml
    if not extracted_modules:
        for submod_path in chain(
            (staged_dir / "SubModule.xml",), staged_dir.glob("*/SubModule.xml")
        ):
            if not submod_path.is_file():
                continue
            try:
                root = parse_bounded_xml(budget.read(submod_path, MAX_MANIFEST_DOCUMENT_BYTES))
                item_meta = dict(base_meta)
                id_elem = root.find("Id")
                if id_elem is not None and id_elem.get("value"):
                    id_val = id_elem.get("value", "").strip()
                    item_meta["uuid"] = id_val
                    item_meta["folder"] = id_val
                    item_meta["folder_name"] = id_val
                name_elem = root.find("Name")
                if name_elem is not None and name_elem.get("value"):
                    item_meta["name"] = name_elem.get("value", "").strip()
                add_module(item_meta)
            except MetadataLimitError:
                raise
            except Exception as e:
                logger.debug("Failed parsing SubModule.xml at %s: %s", submod_path, e)
                error_item = dict(base_meta)
                error_item["metadata_error"] = (
                    f"Failed parsing SubModule.xml at {submod_path.name}: {e}"
                )
                add_module(error_item)

    # 5. Check for package metadata when loose metadata is absent.
    if not extracted_modules:
        pak_files = []
        pattern = "*.[pP][aA][kK]" if read_larian_paks else "*.pak"
        for pak_file in staged_dir.rglob(pattern):
            if pak_file.is_file():
                if read_larian_paks:
                    budget.add_document()
                else:
                    budget.add_record()
                pak_files.append(pak_file)
        for pak_file in sorted(pak_files):
            pak_stem = pak_file.stem
            item_meta = dict(base_meta, name=pak_stem, folder=pak_stem, folder_name=pak_stem)
            if read_larian_paks:
                try:
                    for member, data in iter_pak_metadata(
                        pak_file, MAX_MANIFEST_DOCUMENT_BYTES, budget.charge_bytes
                    ):
                        budget.add_document()
                        try:
                            module = _packed_module_info(data)
                        except (ParseError, ValueError) as e:
                            raise ValueError(f"{member}: {e}") from e
                        add_module({**item_meta, **module})
                except MetadataLimitError:
                    raise
                except (OSError, ValueError) as e:
                    item_meta["metadata_error"] = f"Reading {pak_file.name}: {e}"
                    add_module(item_meta)
                continue
            item_meta["unresolved_packed_metadata"] = True
            item_meta["unresolved_packed_file"] = pak_file.name
            extracted_modules.append(item_meta)

    # 6. Fallback if still empty
    if not extracted_modules:
        add_module(dict(base_meta))

    # 7. Apply entry_mapping if provided
    if entry_mapping and isinstance(entry_mapping, dict):
        for meta_item in extracted_modules:
            for target_key, source_expr in entry_mapping.items():
                if isinstance(source_expr, str):
                    if source_expr in meta_item:
                        meta_item[target_key] = meta_item[source_expr]
                    elif "{" in source_expr:
                        try:
                            meta_item[target_key] = source_expr.format(**meta_item)
                        except (KeyError, ValueError) as e:
                            logger.debug(
                                "Failed formatting entry mapping for %s: %s", target_key, e
                            )
                            meta_item["metadata_error"] = (
                                f"Failed formatting entry_mapping for '{target_key}' "
                                f"with template '{source_expr}': {e}"
                            )

    return extracted_modules


def extract_mod_manifest_metadata(
    staged_dir: Path, entry_mapping: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Inspects a staged mod directory to extract package IDs, UUIDs, and folder names."""
    all_mods = extract_all_mod_manifest_metadata(staged_dir, entry_mapping)
    if all_mods:
        return all_mods[0]
    return {
        "package_id": "",
        "name": staged_dir.name,
        "folder": staged_dir.name,
        "folder_name": staged_dir.name,
        "uuid": "",
        "version": "1",
    }
