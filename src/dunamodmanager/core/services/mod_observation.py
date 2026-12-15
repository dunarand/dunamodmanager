"""Observe registered archive/staging presence without scanner reconciliation."""

import os
import stat
from dataclasses import asdict
from pathlib import Path

from dunamodmanager.core.constants.archive import MOD_PACKAGE_EXTENSIONS
from dunamodmanager.core.db.repositories.inspection_repo import ModRecord
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.observation import ObservationError
from dunamodmanager.core.utils.strings import extract_mod_uid_from_staging_dir_name

STATE_FILTERS = {status.name.lower().replace("_", "-"): status for status in ModStatus}


def owned_child(root: Path, name: str) -> Path:
    candidate = root / name
    if Path(name).name != name or not candidate.resolve().is_relative_to(root.resolve()):
        raise ObservationError("unsafe_path", translate("cli.inspect.unsafe_path"), {"name": name})
    return candidate


def observe_mods(
    records: list[ModRecord], download_dir: Path, staging_roots: list[Path]
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """Markers describe presence only; manifest contents are not verified here."""
    staged: dict[str, list[tuple[Path, str | None]]] = {}
    seen_roots: set[Path] = set()
    for root in staging_roots:
        resolved_root = root.resolve()
        if resolved_root in seen_roots:
            continue
        seen_roots.add(resolved_root)
        if not root.is_dir():
            continue
        for directory in sorted(root.iterdir()):
            uid = extract_mod_uid_from_staging_dir_name(directory.name)
            if not uid or not directory.is_dir():
                continue
            directory = owned_child(root, directory.name)
            marker = owned_child(directory, ".dmm_staged")
            try:
                descriptor = os.open(marker, os.O_RDONLY | os.O_NONBLOCK)
                with os.fdopen(descriptor, "rb") as stream:
                    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                        raise ValueError("staging marker is not a regular file")
                    raw_marker = stream.read(4097)
                if len(raw_marker) > 4096:
                    raise ValueError("oversized staging marker")
                archive = raw_marker.decode("utf-8").strip()
            except FileNotFoundError:
                archive = None
            except (ValueError, UnicodeError) as exc:
                raise ObservationError(
                    "invalid_staging_marker",
                    translate("cli.inspect.invalid_staging_marker"),
                    {"path": str(marker)},
                ) from exc
            staged.setdefault(uid, []).append((directory, archive))
    observations: list[dict[str, object]] = []
    known_archives: set[str] = set()
    for record in records:
        versions = []
        for archive in record.archives:
            known_archives.add(archive.file_name)
            present = owned_child(download_dir, archive.file_name).is_file()
            candidates = staged.get(record.mod_uid, [])
            matches = [path for path, name in candidates if name == archive.file_name]
            unknown = any(name is None for _, name in candidates)
            deployed = (
                any(owned_child(path, ".dmm_manifest.json").is_file() for path in matches)
                if matches
                else None
                if unknown
                else False
            )
            findings = []
            if not present:
                findings.append("archive_missing")
            if unknown:
                findings.append("staging_marker_missing")
            if len(matches) > 1:
                findings.append("ambiguous_staging")
            if archive.status == ModStatus.ENABLED and deployed is False:
                findings.append("deployment_manifest_missing")
            if archive.status == ModStatus.ENABLED and deployed is None:
                findings.append("deployment_association_unknown")
            if archive.status == ModStatus.DISABLED and not matches and not unknown:
                findings.append("staging_missing")
            versions.append(
                {
                    **asdict(archive),
                    "archive_present": present,
                    "staged": True if matches else None if unknown else False,
                    "deployed": deployed,
                    "staging_paths": [str(path) for path in matches],
                    "findings": findings,
                }
            )
        observations.append(
            {
                "mod_uid": record.mod_uid,
                "source": record.source,
                "provider_mod_id": record.provider_mod_id,
                "name": record.name,
                "version": record.version,
                "author": record.author,
                "tools": record.tools,
                "archives": versions,
            }
        )
    unregistered = []
    if download_dir.is_dir():
        for path in sorted(download_dir.iterdir()):
            if (
                path.name not in known_archives
                and path.name.lower().endswith(MOD_PACKAGE_EXTENSIONS)
                and path.is_file()
            ):
                unregistered.append({"code": "unregistered_archive", "file_name": path.name})
    return observations, unregistered


def matches_state(mod: dict[str, object], state: str) -> bool:
    # State predicates use raw canonical statuses except for observed staging presence.
    archives = mod.get("archives")
    if state == "staged":
        return isinstance(archives, list) and any(
            isinstance(a, dict) and a.get("staged") is True for a in archives
        )
    return isinstance(archives, list) and any(
        isinstance(a, dict) and a.get("status") == STATE_FILTERS[state] for a in archives
    )
