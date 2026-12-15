"""Deterministic synthetic archive builder for scenario testing."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import uuid
import zipfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from dunamodmanager.core.dev.catalog import ScenarioCatalog, ScenarioFile
from dunamodmanager.core.utils.atomic_io import atomic_write_text
from dunamodmanager.core.utils.timing import timed

logger = logging.getLogger(__name__)

# Fixed timestamp (2026-01-01 00:00:00) for deterministic zip generation
DETERMINISTIC_ZIP_TIME = (2026, 1, 1, 0, 0, 0)


def generate_deterministic_bytes(seed: str, size: int) -> bytes:
    """Generate reproducible byte sequence of requested size seeded by input string."""
    if size <= 0:
        return b""
    hasher = hashlib.sha256(seed.encode("utf-8"))
    block = hasher.digest()
    repeats = (size // len(block)) + 1
    return (block * repeats)[:size]


def build_file_payload(
    mod_id: int,
    file_id: int,
    layout: dict[str, str],
    mod_name: str = "",
    version: str = "",
    category: str = "MAIN",
) -> dict[str, bytes]:
    """Resolve a catalog file layout mapping to concrete relative path -> bytes payload."""
    payload: dict[str, bytes] = {}

    # Standard scenario marker file
    marker = (
        f"mod_id: {mod_id}\n"
        f"mod_name: {mod_name}\n"
        f"file_id: {file_id}\n"
        f"version: {version}\n"
        f"category: {category}\n"
    )
    payload["DMM_SCENARIO.txt"] = marker.encode("utf-8")

    for rel_path, spec in layout.items():
        clean_path = rel_path.lstrip("/\\")
        if spec.startswith("<bytes:") and spec.endswith(">"):
            try:
                byte_count = int(spec[7:-1].strip())
            except ValueError as e:
                logger.debug("Invalid byte_count in spec %r, falling back to 1024: %s", spec, e)
                byte_count = 1024
            seed = f"{mod_id}:{file_id}:{clean_path}:{version}"
            payload[clean_path] = generate_deterministic_bytes(seed, byte_count)
        elif (
            spec.startswith("<sparse_bytes:") or spec.startswith("<mock_bytes:")
        ) and spec.endswith(">"):
            prefix_len = 14 if spec.startswith("<sparse_bytes:") else 12
            try:
                byte_count = int(spec[prefix_len:-1].strip())
            except ValueError as e:
                logger.debug("Invalid byte_count in spec %r, falling back to 1024: %s", spec, e)
                byte_count = 1024
            # Keep payload tiny in the zip archive while embedding metadata
            mock_marker = (
                f"/* DMM_MOCK_SPARSE_FILE: logical_size={byte_count} "
                f"seed={mod_id}:{file_id}:{clean_path}:{version} */\n"
            )
            payload[clean_path] = mock_marker.encode("utf-8")
        else:
            payload[clean_path] = spec.encode("utf-8")

    return payload


def compute_archive_fingerprint(
    mod_id: int,
    file: ScenarioFile,
    mod_name: str = "",
    fomod_spec: dict[str, Any] | None = None,
    extra_files: dict[str, bytes] | None = None,
) -> str:
    """Compute deterministic SHA-256 fingerprint for archive specification."""
    payload: dict[str, Any] = {
        "mod_id": mod_id,
        "file_id": file.file_id,
        "file_name": file.file_name,
        "version": file.version,
        "category": file.category,
        "mod_name": mod_name,
        "layout": dict(sorted(file.layout.items())),
        "fomod_spec": fomod_spec,
    }
    if extra_files and fomod_spec is None:
        payload["extra_files"] = {
            k: hashlib.sha256(v).hexdigest() for k, v in sorted(extra_files.items())
        }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def get_fingerprint_path(archive_path: Path) -> Path:
    """Return path to sidecar fingerprint file for given archive path."""
    return archive_path.parent / f".{archive_path.name}.fingerprint"


def write_archive_fingerprint(archive_path: Path, fingerprint: str) -> None:
    """Atomically write archive fingerprint sidecar."""
    fp_path = get_fingerprint_path(archive_path)
    atomic_write_text(fp_path, fingerprint.strip() + "\n", encoding="utf-8")


def read_archive_fingerprint(archive_path: Path) -> str | None:
    """Read stored fingerprint from sidecar file if present."""
    fp_path = get_fingerprint_path(archive_path)
    if not fp_path.is_file():
        return None
    try:
        return fp_path.read_text(encoding="utf-8").strip()
    except OSError as e:
        logger.debug("Failed reading archive fingerprint from %s: %s", fp_path, e)
        return None


def is_archive_cache_valid(
    archive_path: Path,
    expected_fingerprint: str,
) -> bool:
    """Check if cached archive file exists, matches expected fingerprint, and is valid zip."""
    if not archive_path.is_file():
        return False
    try:
        if archive_path.stat().st_size == 0:
            return False
    except OSError:
        return False

    stored_fp = read_archive_fingerprint(archive_path)
    if stored_fp is None or stored_fp != expected_fingerprint:
        return False

    if not zipfile.is_zipfile(archive_path):
        return False

    return True


@timed("fs")
def build_scenario_archive(
    target_path: Path,
    mod_id: int,
    file: ScenarioFile,
    mod_name: str = "",
    extra_files: dict[str, bytes] | None = None,
    fomod_spec: dict[str, Any] | None = None,
) -> Path:
    """Build a deterministic zip archive for a scenario mod file atomically."""
    target_path = Path(target_path)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    payload = build_file_payload(
        mod_id=mod_id,
        file_id=file.file_id,
        layout=file.layout,
        mod_name=mod_name,
        version=file.version,
        category=file.category,
    )
    if extra_files:
        payload.update(extra_files)

    tmp_target = target_path.parent / f".{target_path.name}.tmp_{uuid.uuid4().hex}"
    try:
        with zipfile.ZipFile(tmp_target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for rel_path in sorted(payload.keys()):
                data = payload[rel_path]
                zinfo = zipfile.ZipInfo(rel_path, date_time=DETERMINISTIC_ZIP_TIME)
                zinfo.compress_type = zipfile.ZIP_DEFLATED
                zf.writestr(zinfo, data)

        os.replace(tmp_target, target_path)

        fingerprint = compute_archive_fingerprint(
            mod_id=mod_id,
            file=file,
            mod_name=mod_name,
            fomod_spec=fomod_spec,
            extra_files=extra_files,
        )
        write_archive_fingerprint(target_path, fingerprint)
    finally:
        if tmp_target.exists():
            try:
                tmp_target.unlink()
            except OSError as e:
                logger.debug("Failed unlinking temporary archive file %s: %s", tmp_target, e)

    return target_path


def build_fomod_xml(module_name: str, steps: list[dict[str, Any]]) -> str:
    """Generate XML content for fomod/ModuleConfig.xml."""
    xml_lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<config xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">',
        f"    <moduleName>{module_name}</moduleName>",
        '    <installSteps order="Explicit">',
    ]

    for step in steps:
        step_name = step.get("name", "Step")
        xml_lines.append(f'        <installStep name="{step_name}">')
        group_name = step.get("group", "Options")
        group_type = step.get("type", "SelectExactlyOne")
        xml_lines.append(f'            <group name="{group_name}" type="{group_type}">')
        xml_lines.append('                <plugins order="Explicit">')

        for plugin in step.get("plugins", []):
            p_name = plugin.get("name", "Option")
            desc = plugin.get("description", "")
            source = plugin.get("source", "")
            dest = plugin.get("destination", "")
            xml_lines.append(f'                    <plugin name="{p_name}">')
            if desc:
                xml_lines.append(f"                        <description>{desc}</description>")
            xml_lines.append("                        <files>")
            folder_tag = f'<folder source="{source}" destination="{dest}" priority="0"/>'
            xml_lines.append(f"                            {folder_tag}")
            xml_lines.append("                        </files>")
            xml_lines.append(
                '                        <typeDescriptor><type name="Optional"/></typeDescriptor>'
            )
            xml_lines.append("                    </plugin>")

        xml_lines.append("                </plugins>")
        xml_lines.append("            </group>")
        xml_lines.append("        </installStep>")

    xml_lines.append("    </installSteps>")
    xml_lines.append("</config>")
    return "\n".join(xml_lines)


def build_scenario_fomod_archive(
    target_path: Path,
    mod_id: int,
    file: ScenarioFile,
    fomod_spec: dict[str, Any],
    mod_name: str = "",
) -> Path:
    """Build a deterministic FOMOD installer archive conforming to a declarative spec."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    module_name = str(fomod_spec.get("module_name", mod_name or f"Mod {mod_id}"))
    steps = list(fomod_spec.get("steps", []))

    xml_content = build_fomod_xml(module_name, steps)
    info_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f"<fomod><Name>{module_name}</Name><Version>{file.version}</Version></fomod>\n"
    )

    extra_files: dict[str, bytes] = {
        "fomod/ModuleConfig.xml": xml_content.encode("utf-8"),
        "fomod/info.xml": info_xml.encode("utf-8"),
    }

    # Generate source folders and payload files defined in steps
    for step in steps:
        for plugin in step.get("plugins", []):
            source_folder = str(plugin.get("source", "")).strip("/\\")
            files_dict = plugin.get("files", {})
            if isinstance(files_dict, dict):
                for p_file, p_spec in files_dict.items():
                    clean_p_file = str(p_file).strip("/\\")
                    rel_f = f"{source_folder}/{clean_p_file}"
                    spec_str = str(p_spec)
                    if spec_str.startswith("<bytes:") and spec_str.endswith(">"):
                        try:
                            byte_count = int(spec_str[7:-1].strip())
                        except ValueError as e:
                            logger.debug(
                                "Invalid byte_count in spec %r, falling back to 1024: %s",
                                spec_str,
                                e,
                            )
                            byte_count = 1024
                        seed = f"{mod_id}:{file.file_id}:{rel_f}"
                        extra_files[rel_f] = generate_deterministic_bytes(seed, byte_count)
                    else:
                        extra_files[rel_f] = spec_str.encode("utf-8")
            else:
                # Default placeholder payload file
                dummy_file = f"{source_folder}/data.bin"
                plugin_name = plugin.get("name")
                extra_files[dummy_file] = f"Payload for {plugin_name}\n".encode("utf-8")

    return build_scenario_archive(
        target_path=target_path,
        mod_id=mod_id,
        file=file,
        mod_name=mod_name,
        extra_files=extra_files,
        fomod_spec=fomod_spec,
    )


def build_catalog_archives(
    catalog: ScenarioCatalog,
    base_cache_dir: Path | None = None,
    mock: bool = False,
    force: bool = False,
    selected_mod_ids: Sequence[int] | set[int] | None = None,
) -> dict[tuple[int, int], Path]:
    """
    Generate all unique archives defined across all revisions in a scenario catalog.
    Returns mapping of (mod_id, file_id) -> archive_path.
    If mock is True, returns virtual archive paths without executing zip file compression.
    If force is True, forces rebuilding of archives (restricted to selected_mod_ids if provided).
    If selected_mod_ids is provided, selective rebuilding/force is applied.
    """
    if base_cache_dir is None:
        base_cache_dir = (
            Path.home() / ".cache" / "dmm-dev" / "scenarios" / catalog.scenario / "archives"
        )
    if not mock:
        base_cache_dir.mkdir(parents=True, exist_ok=True)

    built_archives: dict[tuple[int, int], Path] = {}
    target_mod_filter = set(selected_mod_ids) if selected_mod_ids is not None else None

    for mod in catalog.mods:
        # Collect unique files by file_id across all revisions.
        # Active file definitions take precedence over OLD_VERSION listings.
        files_by_id: dict[int, tuple[ScenarioFile, dict[str, Any] | None]] = {}
        for rev in mod.revisions.values():
            for f in rev.files:
                fomod_spec = rev.fomod or mod.fomod
                if f.file_id not in files_by_id or f.category != "OLD_VERSION":
                    files_by_id[f.file_id] = (f, fomod_spec)

        for fid, (f_obj, fomod_spec) in files_by_id.items():
            archive_path = base_cache_dir / str(mod.mod_id) / str(fid) / f_obj.file_name
            if not mock:
                mod_in_selection = target_mod_filter is None or mod.mod_id in target_mod_filter
                force_this_mod = force and mod_in_selection

                expected_fp = compute_archive_fingerprint(
                    mod_id=mod.mod_id,
                    file=f_obj,
                    mod_name=mod.name,
                    fomod_spec=fomod_spec,
                )

                needs_rebuild = force_this_mod or not is_archive_cache_valid(
                    archive_path, expected_fp
                )

                if needs_rebuild:
                    if fomod_spec:
                        build_scenario_fomod_archive(
                            target_path=archive_path,
                            mod_id=mod.mod_id,
                            file=f_obj,
                            fomod_spec=fomod_spec,
                            mod_name=mod.name,
                        )
                    else:
                        build_scenario_archive(
                            target_path=archive_path,
                            mod_id=mod.mod_id,
                            file=f_obj,
                            mod_name=mod.name,
                        )
            built_archives[(mod.mod_id, fid)] = archive_path

    return built_archives


def invalidate_catalog_archives(
    catalog: ScenarioCatalog,
    base_cache_dir: Path | None = None,
    selected_mod_ids: Sequence[int] | set[int] | None = None,
) -> list[Path]:
    """
    Selectively invalidate cached archives and fingerprints for a scenario catalog.

    If selected_mod_ids is provided, only invalidate archives for those mods.
    Returns list of removed archive paths.
    Preserves unrelated scenario caches and sibling files.
    """
    if base_cache_dir is None:
        base_cache_dir = (
            Path.home() / ".cache" / "dmm-dev" / "scenarios" / catalog.scenario / "archives"
        )
    if not base_cache_dir.is_dir():
        return []

    target_mods = set(selected_mod_ids) if selected_mod_ids is not None else None
    removed: list[Path] = []

    for mod in catalog.mods:
        if target_mods is not None and mod.mod_id not in target_mods:
            continue
        mod_dir = base_cache_dir / str(mod.mod_id)
        if not mod_dir.is_dir():
            continue
        for file_dir in mod_dir.iterdir():
            if not file_dir.is_dir():
                continue
            for item in file_dir.iterdir():
                if item.is_file():
                    try:
                        item.unlink(missing_ok=True)
                        if not item.name.startswith("."):
                            removed.append(item)
                    except OSError as e:
                        logger.warning("Failed removing cached fixture %s: %s", item, e)

    return removed
