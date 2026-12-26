"""Publish archives and register their final names under the same ownership check."""

import errno
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from dunamodmanager.core.archive import is_archive_file_ready, validate_archive_integrity
from dunamodmanager.core.constants.archive import COMPOUND_ARCHIVE_EXTENSIONS
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.models.enums import ModSourceType, ModStatus
from dunamodmanager.core.utils.fs import compute_file_md5, rename_without_replacing

logger = logging.getLogger(__name__)


def validate_archive_filename(filename: str) -> None:
    if not filename or Path(filename).name != filename or filename in (".", ".."):
        raise ValueError("Archive filename must be a single path component")
    if "\\" in filename or "\x00" in filename:
        raise ValueError("Archive filename must be a single path component")
    if filename.lower().endswith((".part", ".part.json")) or filename.startswith(
        (".dmm-download-", ".import_")
    ):
        raise ValueError("Archive filename collides with reserved download files")


def registered_archive_owners(
    conn: sqlite3.Connection, game_domain: str, filename: str
) -> set[str]:
    return {
        row["mod_uid"]
        for row in conn.execute(
            "SELECT mod_uid FROM downloaded_archives WHERE game_id = ? AND file_name = ? "
            "AND COALESCE(status, 'Completed') = 'Completed' "
            "UNION SELECT mod_uid FROM local_files WHERE game_id = ? AND file_name = ?",
            (game_domain, filename, game_domain, filename),
        )
    }


def find_existing_archive(
    db: DatabaseManager, directory: Path, game_domain: str, mod_uid: str, file_id: str
) -> str | None:
    """Resolve an exact completed download without mutating registrations or installation state."""
    with db.get_connection() as conn:
        filename = db.get_downloaded_archive_filename(game_domain, mod_uid, file_id)
        if filename is None:
            return None
        validate_archive_filename(filename)
        if registered_archive_owners(conn, game_domain, filename) != {mod_uid}:
            return None
    target = directory / filename
    try:
        target_stat = target.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(target_stat.st_mode) or target_stat.st_size <= 0:
        return None
    return filename


def _same_contents(source: Path, target: Path) -> bool:
    if source == target:
        return True
    with source.open("rb") as left, target.open("rb") as right:
        if os.fstat(left.fileno()).st_size != os.fstat(right.fileno()).st_size:
            return False
        while chunk := left.read(1024 * 1024):
            if chunk != right.read(len(chunk)):
                return False
        return not right.read(1)


def _alternate_name(target: Path, game_domain: str, mod_uid: str, file_id: str) -> str:
    extension = next(
        (
            ext
            for ext in (".tar.gz", ".tar.xz", ".tar.bz2", ".tar.zst")
            if target.name.lower().endswith(ext)
        ),
        target.suffix,
    )
    stem = target.name[: -len(extension)] if extension else target.name
    identity = json.dumps([game_domain, mod_uid, file_id], separators=(",", ":"))
    suffix = f"-{hashlib.sha256(identity.encode()).hexdigest()[:20]}{extension}"
    max_stem_bytes = os.pathconf(target.parent, "PC_NAME_MAX") - len(os.fsencode(suffix))
    stem = os.fsencode(stem)[:max_stem_bytes].decode(errors="ignore")
    return stem + suffix


def _publish_new_file(source: Path, target: Path) -> bool:
    """Publish without overwriting and return whether the source was moved."""
    try:
        os.link(source, target)
    except OSError as error:
        if error.errno not in (errno.EOPNOTSUPP, errno.ENOSYS, errno.EPERM):
            raise
        rename_without_replacing(source, target)
        return True
    return False


def _existing_local_version(
    conn: sqlite3.Connection,
    game_domain: str,
    mod_uid: str,
    source: Path,
    target: Path,
    digest: str,
    previous: str | None,
) -> Path | None:
    """Recheck the target and compare potential duplicates under the publication lock."""
    rows = conn.execute(
        "SELECT l.file_name, a.md5_hash FROM local_files l "
        "JOIN mod_identities i ON i.mod_uid = l.mod_uid AND i.game_domain = l.game_id "
        "LEFT JOIN downloaded_archives a ON a.game_id = l.game_id AND a.mod_uid = l.mod_uid "
        "AND a.file_name = l.file_name "
        "WHERE l.game_id = ? AND l.mod_uid = ? AND i.source = ?",
        (game_domain, mod_uid, ModSourceType.OFFSITE),
    ).fetchall()
    if not rows:
        raise ValueError("The local mod is no longer available")
    for row in rows:
        name = row["file_name"]
        # History can be cleared independently of the library.
        if row["md5_hash"] and row["md5_hash"] != digest and name != previous:
            if source == target and name == target.name:
                raise ValueError("Registered archive contents changed")
            continue
        validate_archive_filename(name)
        candidate = target.with_name(name)
        if (
            candidate.is_file()
            and not candidate.is_symlink()
            and registered_archive_owners(conn, game_domain, name) == {mod_uid}
            and _same_contents(source, candidate)
        ):
            return candidate
    if previous or any(row["md5_hash"] == digest for row in rows):
        raise FileExistsError("Cannot replace an existing local version")
    return None


def publish_archive(
    db: DatabaseManager,
    game_domain: str,
    mod_uid: str,
    file_id: str,
    source: Path,
    target: Path,
    *,
    md5_hash: str = "",
    local_import: bool = False,
    adding_version: bool = False,
    before_publish: Callable[[], None] | None = None,
    after_register: Callable[[Path], None] | None = None,
) -> Path:
    """Register a complete archive without replacing an existing directory entry."""
    validate_archive_filename(target.name)
    file_size = source.stat().st_size
    if file_size <= 0:
        raise ValueError("Archive file is empty")
    if not is_archive_file_ready(source):
        raise ValueError(f"Archive file is not ready or currently locked: {source.name}")
    if local_import:
        validate_archive_integrity(
            source,
            expected_filename=target.name,
            verify_checksums=True,
            require_payload=adding_version,
        )
    with db.get_connection() as conn:
        # Keep database ownership stable through the link and commit, including
        # when another app instance publishes to the same download directory.
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        previous = db.get_downloaded_archive_filename(game_domain, mod_uid, file_id)
        if adding_version:
            existing = _existing_local_version(
                conn, game_domain, mod_uid, source, target, md5_hash, previous
            )
            if existing is not None:
                return existing
        candidates = [target]
        if source != target:
            if previous and Path(previous).name == previous and previous != target.name:
                validate_archive_filename(previous)
                candidates.insert(0, target.with_name(previous))
            candidates.append(
                target.with_name(_alternate_name(target, game_domain, mod_uid, file_id))
            )

        for candidate in dict.fromkeys(candidates):
            owners = registered_archive_owners(conn, game_domain, candidate.name)
            if owners - {mod_uid}:
                if local_import and candidate == target and not adding_version:
                    raise ValueError("Archive filename belongs to a different mod")
                continue

            if adding_version and owners:
                # Keep even missing/staged registrations reserved for their original file.
                continue
            exists = os.path.lexists(candidate)
            if exists:
                can_reuse = (
                    candidate.is_file()
                    and not candidate.is_symlink()
                    and (local_import or candidate.name == previous)
                    and _same_contents(source, candidate)
                )
                if not can_reuse:
                    if local_import and candidate == target and not owners:
                        raise FileExistsError(
                            f"Unregistered archive already exists: {candidate.name}"
                        )
                    continue
            elif candidate == source:
                raise FileNotFoundError(candidate)
            else:
                other_file = conn.execute(
                    "SELECT 1 FROM downloaded_archives WHERE game_id = ? AND file_name = ? "
                    "AND file_id != ? AND COALESCE(status, 'Completed') = 'Completed'",
                    (game_domain, candidate.name, file_id),
                ).fetchone()
                if other_file:
                    continue

            if before_publish is not None:
                before_publish()
            published_stat = None
            moved = False
            try:
                if not exists:
                    source_stat = source.lstat()
                    if not stat.S_ISREG(source_stat.st_mode):
                        raise ValueError("Archive source must be a regular file")
                    try:
                        moved = _publish_new_file(source, candidate)
                    except FileExistsError:
                        # A file appeared after the ownership check. Leave it in place.
                        continue
                    published_stat = source_stat
                db.save_downloaded_archive(
                    game_domain, mod_uid, file_id, candidate.name, file_size, md5_hash
                )
                db.save_local_file(game_domain, mod_uid, candidate.name, ModStatus.DOWNLOADED)
                if after_register is not None:
                    after_register(candidate)
                # On commit failure, undo publication before releasing the database lock.
                conn.commit()
            except Exception:
                if published_stat is not None:
                    try:
                        if os.path.samestat(published_stat, candidate.lstat()):
                            if moved:
                                rename_without_replacing(candidate, source)
                            else:
                                candidate.unlink()
                    except OSError:
                        logger.exception("Failed rolling back archive publication at %s", candidate)
                raise
            return candidate
    raise FileExistsError(f"No available archive name for {target.name}")


def find_existing_provider_download(
    db: DatabaseManager,
    download_dir: Path,
    game_domain: str,
    mod_uid: str,
    *,
    file_id: str | None = None,
    expected_filename: str | None = None,
    version: str | None = None,
) -> str | None:
    """Return an existing downloaded archive filename matching file_id or filename+version."""
    from dunamodmanager.core.utils.formatting import format_version

    if file_id:
        saved_filename = find_existing_archive(db, download_dir, game_domain, mod_uid, str(file_id))
        if saved_filename is not None:
            return saved_filename

    if expected_filename:
        target = download_dir / expected_filename
        if target.exists():
            existing_file_id = db.get_file_id_by_filename(game_domain, mod_uid, expected_filename)
            if existing_file_id is not None:
                if version:
                    existing_files = db.get_mod_files_all(game_domain, mod_uid)
                    matching_file = next(
                        (f for f in existing_files if str(f["file_id"]) == str(existing_file_id)),
                        None,
                    )
                    existing_ver = (
                        matching_file["version"]
                        if matching_file and "version" in matching_file.keys()
                        else None
                    )
                    if existing_ver is not None:
                        if format_version(str(existing_ver)) == format_version(str(version)):
                            return expected_filename
                    else:
                        meta_row = db.get_mod_metadata(game_domain, mod_uid)
                        meta_dict = dict(meta_row) if meta_row else {}
                        if meta_dict.get("version") and format_version(
                            str(meta_dict["version"])
                        ) == format_version(str(version)):
                            return expected_filename
                else:
                    return expected_filename

    return None


def merge_ingested_metadata(
    db: DatabaseManager,
    game_domain: str,
    mod_uid: str,
    defaults: dict[str, Any],
    *,
    name: str | None,
    version: str | None,
    author: str | None,
    description: str | None,
) -> dict[str, Any]:
    """Prefer existing metadata to inferred values during local ingestion."""
    existing = db.get_mod_metadata(game_domain, mod_uid)
    if existing is not None:
        defaults.update(
            {
                key: value
                for key, value in dict(existing).items()
                if value is not None
                and (not isinstance(value, str) or value.strip() or not defaults.get(key))
            }
        )
    overrides = {"name": name, "version": version, "author": author, "description": description}
    defaults.update(
        {key: value.strip() for key, value in overrides.items() if value and value.strip()}
    )
    return defaults


def parse_archive_name_heuristics(filename: str, *, is_directory: bool = False) -> tuple[str, str]:
    """Infer clean display title and version from non-Nexus filename stems."""
    stem = filename
    lower_filename = filename.lower()
    for ext in COMPOUND_ARCHIVE_EXTENSIONS:
        if lower_filename.endswith(ext):
            stem = filename[: -len(ext)]
            break
    else:
        stem = filename if is_directory else Path(filename).stem

    version_pattern = re.compile(
        r"[-_\s]+(?:v|ver|version)?[-_\s]*(\d+(?:[._]\d+)*[a-zA-Z0-9]*)\s*$",
        re.IGNORECASE,
    )
    version = "1.0"
    title_stem = stem

    m = version_pattern.search(stem)
    if m:
        raw_ver = m.group(1).replace("_", ".")
        version = raw_ver
        title_stem = stem[: m.start()]

    clean_title = re.sub(r"[-_.]+", " ", title_stem).strip()
    clean_title = re.sub(r"\s+", " ", clean_title)

    if not clean_title:
        clean_title = re.sub(r"[-_.]+", " ", stem).strip() or "Custom Mod"

    return clean_title, version


def _raise_walk_error(error: OSError) -> None:
    raise error


def package_directory_to_archive(source_dir: Path, target_archive_path: Path) -> Path:
    """Package a loose mod directory into a clean .zip archive with containment checks."""
    source_dir = source_dir.resolve()
    if not source_dir.is_dir():
        raise NotADirectoryError(f"Source directory does not exist: {source_dir}")

    target_resolved = target_archive_path.resolve()
    files_to_pack: list[Path] = []
    for root, dirnames, filenames in os.walk(
        source_dir, onerror=_raise_walk_error, followlinks=False
    ):
        dirnames.sort()
        filenames.sort()
        root_path = Path(root)
        for name in filenames:
            file_path = root_path / name
            if file_path.is_symlink():
                resolved_file = file_path.resolve()
                if not resolved_file.is_relative_to(source_dir):
                    logger.warning(
                        "Skipping symlink traversing outside source directory: %s",
                        file_path,
                    )
                    continue
                if not resolved_file.is_file():
                    continue
            else:
                if not file_path.is_file():
                    continue
                resolved_file = file_path.resolve()
                if not resolved_file.is_relative_to(source_dir):
                    logger.warning(
                        "Skipping file traversing outside source directory: %s",
                        file_path,
                    )
                    continue
            if resolved_file == target_resolved:
                continue
            files_to_pack.append(file_path)

    target_archive_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(target_archive_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for file_path in files_to_pack:
                arcname = file_path.relative_to(source_dir)
                zf.write(file_path, arcname=str(arcname))
    except Exception:
        target_archive_path.unlink(missing_ok=True)
        raise

    logger.info("Packaged directory '%s' to archive '%s'", source_dir, target_archive_path)
    return target_archive_path


def import_archive_to_downloads(
    db: DatabaseManager,
    source: Path,
    download_dir: Path,
    game_domain: str,
    mod_uid: str,
    file_id: str | None = None,
    *,
    adding_version: bool = False,
    after_register: Callable[[Path], None] | None = None,
) -> Path:
    """Copy, package, or adopt a local archive into download_dir and register its final name."""
    archive_name = f"{source.name}.zip" if source.is_dir() else source.name
    validate_archive_filename(archive_name)
    download_dir = download_dir.resolve()
    target = download_dir / archive_name
    if source == target:
        md5_hash = compute_file_md5(source)
        if not adding_version:
            file_id = file_id or db.get_file_id_by_filename(game_domain, mod_uid, archive_name)
        return publish_archive(
            db,
            game_domain,
            mod_uid,
            file_id or md5_hash,
            source,
            target,
            md5_hash=md5_hash,
            local_import=True,
            adding_version=adding_version,
            after_register=after_register,
        )

    download_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=download_dir, prefix=".import_", delete=False) as temp:
        temp_path = Path(temp.name)
    try:
        if source.is_dir():
            package_directory_to_archive(source, temp_path)
            with temp_path.open("rb") as target_file:
                os.fsync(target_file.fileno())
        else:
            with source.open("rb") as source_file, temp_path.open("wb") as target_file:
                shutil.copyfileobj(source_file, target_file)
                target_file.flush()
                os.fsync(target_file.fileno())
        md5_hash = compute_file_md5(temp_path)
        return publish_archive(
            db,
            game_domain,
            mod_uid,
            file_id or md5_hash,
            temp_path,
            target,
            md5_hash=md5_hash,
            local_import=True,
            adding_version=adding_version,
            after_register=after_register,
        )
    finally:
        temp_path.unlink(missing_ok=True)
