from __future__ import annotations

import hashlib
import logging
import tempfile
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

from dunamodmanager.core.api import NexusAPIClient
from dunamodmanager.core.archive import is_archive_file_ready, validate_archive_integrity
from dunamodmanager.core.archive_publication import (
    import_archive_to_downloads,
    merge_ingested_metadata,
    package_directory_to_archive,
    parse_archive_name_heuristics,
    registered_archive_owners,
)
from dunamodmanager.core.config import config
from dunamodmanager.core.constants.archive import COMPOUND_ARCHIVE_EXTENSIONS
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.deployment_lock import hold_deployment_lock
from dunamodmanager.core.game_domain import get_game_domain
from dunamodmanager.core.image_cache import sanitize_remote_cover_url
from dunamodmanager.core.models import ModIdentity, ModSourceType, ProviderModReference
from dunamodmanager.core.services.nexus_service import NexusService
from dunamodmanager.core.services.provider_identity_service import ProviderIdentityService

logger = logging.getLogger(__name__)


class OffsiteModService:
    """Handles discovery, ingestion, packaging, and registration of offsite mods."""

    def __init__(self, db: DatabaseManager, manager: Any = None) -> None:
        self.db = db
        self.manager = manager

    @staticmethod
    def parse_archive_name_heuristics(
        filename: str, *, is_directory: bool = False
    ) -> tuple[str, str]:
        """Infers clean display title and version from non-Nexus filename stems."""
        return parse_archive_name_heuristics(filename, is_directory=is_directory)

    def package_directory_to_archive(
        self,
        source_dir: Path,
        target_archive_path: Path,
    ) -> Path:
        """Packages loose mod directory into a clean .zip archive with safe path checks."""
        return package_directory_to_archive(source_dir, target_archive_path)

    def import_archive(
        self,
        source: Path,
        download_dir: Path,
        game_domain: str,
        mod_uid: str,
        file_id: str | None = None,
        *,
        after_register: Callable[[Path], None] | None = None,
    ) -> Path:
        """Copy or adopt a local archive and register its final name."""
        return import_archive_to_downloads(
            self.db,
            source,
            download_dir,
            game_domain,
            mod_uid,
            file_id=file_id,
            after_register=after_register,
        )

    def add_version(
        self, game_id: str, mod_uid: str, source_path: Path | str, version: str | None = None
    ) -> tuple[str, bool]:
        """Return the registered filename and whether this created a new version."""
        from dunamodmanager.core.services.thunderstore_service import ThunderstoreModService

        domain = get_game_domain(game_id)
        identity = ProviderIdentityService(self.db).require(domain, mod_uid, ModSourceType.OFFSITE)
        source = Path(source_path).resolve(strict=True)
        if not source.is_dir() and not is_archive_file_ready(source):
            raise ValueError(f"Archive file is not ready or currently locked: {source.name}")
        if ThunderstoreModService.is_thunderstore_archive(source):
            raise ValueError("Import Thunderstore packages as provider mods")
        label = (version or "").strip() or self.parse_archive_name_heuristics(
            source.name, is_directory=source.is_dir()
        )[1]
        cfg = getattr(self.manager, "config", None) or config
        directory = cfg.get_game_download_dir(domain)
        if source.is_dir() and directory.resolve().is_relative_to(source):
            raise ValueError("The selected folder contains the downloads directory")
        added = False

        def register(dest: Path) -> None:
            nonlocal added
            self.db.mods.local_files.set_local_version(domain, identity.mod_uid, dest.name, label)
            self.db.mods.local_files.preserve_previous_selection(
                domain, identity.mod_uid, dest.name
            )
            added = True

        with hold_deployment_lock(game_id, manager=self.manager, db=self.db):
            dest = import_archive_to_downloads(
                self.db,
                source,
                directory,
                domain,
                identity.mod_uid,
                adding_version=True,
                after_register=register,
            )
        return dest.name, added

    def ingest_from_path(
        self,
        game_id: str,
        source_path: Path | str,
        custom_name: str | None = None,
        custom_version: str | None = None,
        author: str | None = None,
        description: str | None = None,
        mod_uid: str | None = None,
    ) -> str:
        """Register a local package, including first imports for metadata-only identities."""
        game_domain = get_game_domain(game_id)
        if mod_uid is not None and self.db.count_local_files_for_mod(game_domain, mod_uid):
            self.add_version(game_id, mod_uid, source_path, custom_version)
            return mod_uid
        source = Path(source_path).resolve()
        if not source.exists():
            raise FileNotFoundError(f"Source path does not exist: {source}")

        if not source.is_dir():
            if not is_archive_file_ready(source):
                raise ValueError(f"Archive file is not ready or currently locked: {source.name}")
            validate_archive_integrity(source, expected_filename=source.name, verify_checksums=True)

        cfg = getattr(self.manager, "config", None) or config
        download_dir = cfg.get_game_download_dir(game_domain)
        download_dir.mkdir(parents=True, exist_ok=True)

        # Inspect an archive before registration so provider packages keep their source.
        backing_archive = source
        # Route to ThunderstoreModService if archive is a valid Thunderstore package
        from dunamodmanager.core.services.thunderstore_service import ThunderstoreModService

        if ThunderstoreModService.is_thunderstore_archive(backing_archive):
            ts_svc = ThunderstoreModService(self.db, manager=self.manager)
            try:
                return ts_svc.ingest_from_path(
                    game_id=game_domain,
                    source_path=backing_archive,
                    custom_name=custom_name,
                    custom_version=custom_version,
                    author=author,
                    description=description,
                    mod_uid=mod_uid,
                )
            finally:
                ts_svc.close()

        identity_service = ProviderIdentityService(self.db)
        archive_name = f"{source.name}.zip" if source.is_dir() else source.name
        in_place_adoption = source == download_dir.resolve() / archive_name
        owners: set[str] = set()
        if in_place_adoption:
            with self.db.get_connection() as conn:
                owners = registered_archive_owners(conn, game_domain, archive_name)
        if len(owners) > 1:
            raise ValueError("Archive filename has multiple mod owners")
        if mod_uid is not None:
            identity = identity_service.require(game_domain, mod_uid, ModSourceType.OFFSITE)
        elif owners:
            identity = identity_service.require(game_domain, next(iter(owners)))
        else:
            identity = self.db.identities.allocate_offsite(game_domain)
        mod_uid = identity.mod_uid
        inferred_name, inferred_ver = self.parse_archive_name_heuristics(
            source.name, is_directory=source.is_dir()
        )
        mod_meta: dict[str, Any] = {}

        def _persist_ingested_metadata(_dest: Path) -> None:
            nonlocal mod_meta
            mod_meta = merge_ingested_metadata(
                self.db,
                game_domain,
                mod_uid,
                {
                    "name": inferred_name,
                    "version": inferred_ver,
                    "author": "Unknown",
                    "description": "",
                    "picture_url": None,
                    "category_id": 0,
                    "updated_timestamp": int(time.time()),
                    "contains_adult_content": 0,
                },
                name=custom_name,
                version=custom_version,
                author=author,
                description=description,
            )
            self.db.save_mod_metadata(game_domain, mod_uid, mod_meta)
            if not owners and identity.source == ModSourceType.OFFSITE:
                self.db.mods.local_files.set_local_version(
                    game_domain, mod_uid, _dest.name, mod_meta["version"]
                )
                self.db.set_active_file(game_domain, mod_uid, mod_meta["name"], _dest.name)

        needs_alternate_name = False
        if not in_place_adoption:
            with self.db.get_connection() as conn:
                existing_owners = registered_archive_owners(conn, game_domain, archive_name)
            if existing_owners - {mod_uid}:
                needs_alternate_name = True

        if needs_alternate_name:
            lower_name = archive_name.lower()
            suffix = next(
                (ext for ext in COMPOUND_ARCHIVE_EXTENSIONS if lower_name.endswith(ext)),
                Path(archive_name).suffix,
            )
            stem = archive_name[: -len(suffix)] if suffix else archive_name
            digest = hashlib.sha256(mod_uid.encode("utf-8")).hexdigest()[:12]
            alt_name = f"{stem}-{digest}{suffix}"
            with tempfile.TemporaryDirectory(prefix=".offsite_alias_") as tmp_dir:
                import_target = Path(tmp_dir) / alt_name
                if source.is_dir():
                    self.package_directory_to_archive(source, import_target)
                else:
                    import_target.symlink_to(source)
                self.import_archive(
                    import_target,
                    download_dir,
                    game_domain,
                    mod_uid,
                    after_register=_persist_ingested_metadata,
                )
        else:
            self.import_archive(
                source,
                download_dir,
                game_domain,
                mod_uid,
                after_register=_persist_ingested_metadata,
            )

        logger.info(
            "Successfully ingested offsite mod '%s' (id=%s) from '%s'",
            mod_meta.get("name", inferred_name),
            mod_uid,
            source,
        )
        return mod_uid

    def update_offsite_metadata(
        self,
        game_id: str,
        mod_uid: str,
        name: str,
        version: str,
        author: str,
        category_id: int = 0,
        description: str = "",
        custom_url: str | None = None,
        picture_url: str | None = None,
        file_name: str | None = None,
    ) -> tuple[ModIdentity, dict[str, Any]] | None:
        """Save editable metadata and return fetched metadata when linking a provider."""
        game_domain = get_game_domain(game_id)
        identity_service = ProviderIdentityService(self.db)
        identity = identity_service.require(game_domain, mod_uid)
        reference = (
            identity_service.reference_from_url(game_domain, custom_url) if custom_url else None
        )
        if reference is not None and (
            reference.source == identity.source
            and reference.provider_mod_id.casefold() == (identity.provider_mod_id or "").casefold()
        ):
            reference = None

        upstream: dict[str, Any] = {}
        if reference is not None:
            assert custom_url is not None
            reference, upstream = self._fetch_upstream_metadata(reference, custom_url)
            upstream["picture_url"] = sanitize_remote_cover_url(upstream.get("picture_url"))

        with self.db.get_connection() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            if identity_service.require(game_domain, mod_uid) != identity:
                raise ValueError("Mod provider changed during metadata lookup")
            current = self.db.get_mod_metadata(game_domain, mod_uid)
            current_dict = dict(current) if current else {}
            placeholder, adult_override = self.db.mods.metadata.get_metadata_provenance(
                game_domain, mod_uid
            )
            current_pic = current_dict.get("picture_url")
            chosen_pic = picture_url or current_pic
            if str(current_pic or "").startswith("file:") and not str(picture_url or "").startswith(
                "file:"
            ):
                chosen_pic = current_pic

            meta: dict[str, Any] = {
                "name": name.strip(),
                "version": version.strip(),
                "author": author.strip() or "Unknown",
                "category_id": int(category_id or 0),
                "description": description.strip(),
                "custom_url": custom_url.strip() if custom_url else None,
                "picture_url": chosen_pic,
                "updated_timestamp": int(time.time()),
                "contains_adult_content": current_dict.get("contains_adult_content", 0),
            }
            if file_name and (
                identity.source != ModSourceType.OFFSITE
                or registered_archive_owners(conn, game_domain, file_name) != {mod_uid}
            ):
                raise ValueError("Local file association changed")
            if reference is None:
                if identity.source == ModSourceType.OFFSITE:
                    old_title = current_dict.get("name")
                    selection = (
                        self.db.get_mod_user_options(game_domain, mod_uid)
                        .get(f"{mod_uid}_{old_title}", {})
                        .get("active_file_name")
                    )
                    target = file_name or selection
                    if target and version.strip():
                        self.db.mods.local_files.set_local_version(
                            game_domain, mod_uid, target, version
                        )
                    if self.db.count_local_files_for_mod(game_domain, mod_uid) > 1:
                        # Legacy files without a label still inherit the original value.
                        meta["version"] = current_dict.get("version")
                    if selection and old_title != meta["name"]:
                        self.db.set_active_file(game_domain, mod_uid, meta["name"], selection)
                self.db.save_mod_metadata(game_domain, mod_uid, meta)
                return None

            merged_upstream = dict(upstream)
            if str(meta.get("picture_url") or "").startswith("file:"):
                merged_upstream.pop("picture_url", None)
            if adult_override:
                merged_upstream.pop("contains_adult_content", None)
            has_real_local_meta = current is not None and not placeholder
            if has_real_local_meta and meta["name"]:
                merged_upstream.pop("name", None)
            for key in meta.keys() & merged_upstream.keys():
                if merged_upstream[key] not in (None, ""):
                    meta[key] = merged_upstream[key]
            if adult_override:
                meta["contains_adult_content"] = current_dict.get("contains_adult_content", 0)
            meta["metadata_placeholder"] = False
            meta["upstream_status"] = None

            linked_identity = identity_service.for_provider(reference, mod_uid)
            meta["custom_url"] = identity_service.browser_url_for_identity(
                linked_identity, meta["custom_url"] or ""
            )
            self.db.save_mod_metadata(game_domain, mod_uid, meta)
            cat_val = meta.get("category_id")
            meta["category_name"] = (
                self.db.get_category_name(game_domain, int(cat_val)) if cat_val else None
            )
        return linked_identity, meta

    def _fetch_upstream_metadata(
        self, reference: ProviderModReference, url: str
    ) -> tuple[ProviderModReference, dict[str, Any]]:
        """Fetch metadata without holding a database transaction or changing local files."""
        if reference.source == ModSourceType.NEXUS:
            with NexusAPIClient() as client:
                data = client.get_mod(reference.game_domain, reference.provider_mod_id)
                if not isinstance(data, dict) or not data.get("name"):
                    raise ValueError("Nexus Mods returned invalid mod metadata")
                NexusService(self.db, lambda: client).ensure_game_categories(
                    reference.game_domain, data.get("category_id")
                )
            return reference, data

        if reference.source == ModSourceType.GITHUB:
            from dunamodmanager.core.services.github_service import GitHubModService

            with closing(GitHubModService(self.db)) as github:
                summary = github.fetch_repo_summary(url, include_readme=True)
            canonical = ProviderModReference(
                reference.game_domain, reference.source, summary.provider_mod_id
            )
            return canonical, {
                "name": summary.name,
                "author": summary.author,
                "version": summary.latest_version,
                "description": summary.description,
                "picture_url": summary.picture_url,
                "updated_timestamp": summary.updated_timestamp,
                "custom_url": summary.html_url,
            }

        from dunamodmanager.core.services.thunderstore_service import ThunderstoreModService

        with closing(ThunderstoreModService(self.db)) as thunderstore:
            package = thunderstore.fetch_package_summary(url, include_readme=True)
        if package.provider_mod_id.casefold() != reference.provider_mod_id.casefold():
            raise ValueError("Package summary does not match the requested identity")
        return reference, {
            "name": package.display_name,
            "author": package.author,
            "version": package.latest_version,
            "description": package.description,
            "picture_url": package.picture_url,
            "updated_timestamp": package.updated_timestamp,
            "custom_url": package.package_url,
            "contains_adult_content": package.has_nsfw_content,
        }
