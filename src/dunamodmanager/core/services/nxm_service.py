"""NXM URL handling and download dispatch service."""

import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import parse_qs, urlparse

from dunamodmanager.core.api import nexus_client
from dunamodmanager.core.api.validation import validate_mod_files, validate_mod_metadata
from dunamodmanager.core.archive_publication import find_existing_archive
from dunamodmanager.core.config import config
from dunamodmanager.core.db import DatabaseManager
from dunamodmanager.core.downloader import GameDownloadInProgressError, downloader
from dunamodmanager.core.models import ModSourceType, ProviderModReference
from dunamodmanager.core.services.logging.sanitizing import sanitize_text
from dunamodmanager.core.services.nexus_service import NexusService
from dunamodmanager.core.services.provider_identity_service import ProviderIdentityService

logger = logging.getLogger(__name__)


class NxmService:
    """Handles nxm:// protocol URLs and dispatches downloads."""

    def __init__(
        self,
        db: DatabaseManager,
        api: Any = None,
        manager: Any = None,
        downloader: Any = None,
        fetch_requirements_fn: Any = None,
    ) -> None:
        self.db = db
        self.api = api
        self.manager = manager
        self.downloader = downloader
        self.fetch_requirements_fn = fetch_requirements_fn
        self._requirements_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="DMM-NXM"
        )
        self._requirements_lock = threading.Lock()
        self._closed = False

    def close(self) -> None:
        """Stop accepting requirement lookups and drain submitted work."""
        with self._requirements_lock:
            self._closed = True
        self._requirements_executor.shutdown(wait=True, cancel_futures=True)

    def _fetch_requirements(self, game_domain: str, mod_uid: str) -> None:
        try:
            if self.fetch_requirements_fn:
                self.fetch_requirements_fn(game_domain, mod_uid)
            elif self.manager and hasattr(self.manager, "fetch_and_store_mod_requirements"):
                self.manager.fetch_and_store_mod_requirements(game_domain, mod_uid)
        except Exception:
            logger.debug("Auto-fetch requirements failed for %s", mod_uid, exc_info=True)

    def _resolve_services(self) -> tuple[Any, Any, Any]:
        from dunamodmanager.core import api
        from dunamodmanager.core import downloader as dl_mod

        client = (
            getattr(self.manager, "nexus_client", None)
            or getattr(self.manager, "api", None)
            or self.api
            or getattr(api, "nexus_client", nexus_client)
        )
        cfg = getattr(self.manager, "config", None) or config
        dl = (
            self.downloader
            or getattr(self.manager, "downloader", None)
            or getattr(dl_mod, "downloader", downloader)
        )
        return client, cfg, dl

    def _resolve_file_id(
        self, client: Any, game_domain: str, mod_uid: str, file_id_or_uid: str
    ) -> tuple[str, str | None]:
        logger.debug("Resolving file ID for %s...", file_id_or_uid)
        identity = ProviderIdentityService(self.db).require(
            game_domain, mod_uid, ModSourceType.NEXUS
        )
        mod_files = validate_mod_files(
            client.get_mod_files(game_domain, str(identity.provider_mod_id))
        )
        if hasattr(client, "log_api_limits"):
            client.log_api_limits()

        files = mod_files.get("files")
        if not isinstance(files, list) or not files:
            raise ValueError(f"Could not find a file matching {file_id_or_uid} in the mod files.")
        self.db.save_mod_files(game_domain, mod_uid, files, mod_files.get("file_updates", []))

        resolved_file_id = None
        expected_filename = None
        for f in files:
            uid_match = str(f.get("uid")) == file_id_or_uid
            fid_match = str(f.get("file_id")) == file_id_or_uid
            if uid_match or fid_match:
                resolved_file_id = str(f.get("file_id"))
                expected_filename = f.get("file_name")
                break

        if not resolved_file_id:
            raise ValueError(f"Could not find a file matching {file_id_or_uid} in the mod files.")

        return resolved_file_id, expected_filename

    def _check_existing_download(
        self,
        game_domain: str,
        mod_uid: str,
        resolved_file_id: str,
        cfg: Any,
    ) -> str | None:
        dl_dir = cfg.get_game_download_dir(game_domain)
        return find_existing_archive(self.db, dl_dir, game_domain, mod_uid, resolved_file_id)

    def _ensure_mod_metadata(
        self, client: Any, cfg: Any, game_domain: str, mod_uid: str
    ) -> dict[str, Any] | None:
        mod_meta = self.db.get_mod_metadata(game_domain, mod_uid)
        is_incomplete = (
            not mod_meta
            or not mod_meta["name"]
            or mod_meta["name"] == f"Mod {mod_uid}"
            or mod_meta["category_id"] is None
            or mod_meta["version"] is None
        )
        if is_incomplete:
            logger.debug("Fetching metadata for mod %s...", mod_uid)
            identity = ProviderIdentityService(self.db).require(
                game_domain, mod_uid, ModSourceType.NEXUS
            )
            meta_data = validate_mod_metadata(
                client.get_mod(game_domain, str(identity.provider_mod_id)),
                game_domain=game_domain,
                mod_id=str(identity.provider_mod_id),
            )
            placeholder, adult_override = self.db.mods.metadata.get_metadata_provenance(
                game_domain, mod_uid
            )
            if mod_meta is not None and (adult_override or not placeholder):
                meta_data = dict(meta_data)
                meta_data["contains_adult_content"] = mod_meta["contains_adult_content"]
            self.db.save_mod_metadata(
                game_domain, mod_uid, dict(meta_data, metadata_placeholder=False)
            )
            if (
                (mod_meta is None or placeholder)
                and not adult_override
                and getattr(cfg, "auto_tag_adult_content", False)
                and meta_data.get("contains_adult_content")
            ):
                try:
                    self.db.ensure_system_tag(
                        game_domain,
                        "system_adult",
                        "Adult",
                        "#e01b24",
                        "Nexus Mods adult content",
                    )
                    self.db.add_mod_tag(game_domain, mod_uid, "system_adult")
                except Exception as te:
                    logger.debug("Failed to auto-tag adult mod %s: %s", mod_uid, te)
            if hasattr(client, "log_api_limits"):
                client.log_api_limits()
            metadata = dict(meta_data) if meta_data else None
        else:
            metadata = dict(mod_meta) if mod_meta else None
        NexusService(self.db, lambda: client).ensure_game_categories(
            game_domain, metadata.get("category_id") if metadata else None
        )
        return metadata

    def _fetch_download_url(
        self,
        client: Any,
        game_domain: str,
        mod_uid: str,
        resolved_file_id: str,
        key: str | None,
        expires: str | None,
    ) -> tuple[str, bool]:
        logger.debug("Requesting download link for file %s...", resolved_file_id)
        identity = ProviderIdentityService(self.db).require(
            game_domain, mod_uid, ModSourceType.NEXUS
        )
        links_data = client.get_download_link(
            game_domain, str(identity.provider_mod_id), resolved_file_id, key=key, expires=expires
        )
        if hasattr(client, "log_api_limits"):
            client.log_api_limits()
        if not links_data:
            raise ValueError("No download links returned by the API.")

        chosen_link = links_data[0]
        for link_item in links_data:
            if link_item.get("is_premium") or "premium" in str(link_item.get("name", "")).lower():
                chosen_link = link_item
                break

        download_url = chosen_link.get("URI")
        if not download_url:
            raise ValueError("Download link response missing URI field.")
        is_premium_download = bool(chosen_link.get("is_premium", False))
        return download_url, is_premium_download

    def _queue_download_job(
        self,
        dl: Any,
        cfg: Any,
        game_domain: str,
        mod_uid: str,
        resolved_file_id: str,
        expected_filename: str | None,
        title: str,
        download_url: str,
        is_premium_download: bool,
        on_progress: Any,
        on_complete: Any,
        on_error: Any,
        on_queued: Any,
        fetch_queue: Any = None,
    ) -> None:
        from dunamodmanager.core.services.provider_download import queue_provider_download

        def _after_publish(job: Any) -> None:
            logger.info("Download completed: %s", job.file_path.name)
            current_cfg = getattr(self.manager, "config", None) or cfg
            if not getattr(job, "deferred_information", False) and getattr(
                current_cfg, "auto_fetch_requirements_on_download", True
            ):
                with self._requirements_lock:
                    if not self._closed:
                        self._requirements_executor.submit(
                            self._fetch_requirements, game_domain, mod_uid
                        )

        logger.info("Queued download: %s (%s)", title, expected_filename or resolved_file_id)

        request_id: str | None = None

        def _live_fetch_queue() -> Any:
            current_cfg = getattr(self.manager, "config", None) or cfg
            if getattr(current_cfg, "nexus_download_fetch_queue_enabled", False) is not True:
                return None
            return getattr(self.manager, "nexus_fetch_queue", None)

        def _accepted(_job: Any) -> None:
            nonlocal request_id
            request_id = _job.request_id
            _job.deferred_information = False
            live_queue = _live_fetch_queue()
            if live_queue is None:
                return
            current_cfg = getattr(self.manager, "config", None) or cfg
            cached = self.db.get_mod_metadata(game_domain, mod_uid)
            needs_metadata = (
                cached is None
                or not cached["name"]
                or cached["category_id"] is None
                or cached["version"] is None
                or cached["name"] == f"Mod {mod_uid}"
            )
            deferred = live_queue.begin(
                game_domain,
                mod_uid,
                resolved_file_id,
                metadata=needs_metadata,
                requirements=bool(
                    getattr(current_cfg, "auto_fetch_requirements_on_download", True)
                    or getattr(current_cfg, "refetch_requirements_on_update", False)
                ),
                interest_id=request_id,
            )
            _job.deferred_information = bool(deferred)

        def _progress(job: Any) -> None:
            if getattr(job, "cancelled", False) is True or str(job.status) in (
                "Error",
                "Cancelled",
            ):
                if live_queue := getattr(self.manager, "nexus_fetch_queue", None):
                    live_queue.remove_interest(
                        game_domain, mod_uid, resolved_file_id, interest_id=job.request_id
                    )
            if on_progress:
                on_progress(job)

        def _error(message: str) -> None:
            if live_queue := getattr(self.manager, "nexus_fetch_queue", None):
                live_queue.remove_interest(
                    game_domain, mod_uid, resolved_file_id, interest_id=request_id
                )
            if on_error:
                on_error(message)

        admission = {"on_accepted": _accepted} if fetch_queue is not None else {}
        queue_provider_download(
            dl,
            db=self.db,
            download_dir=cfg.get_game_download_dir(game_domain),
            game_domain=game_domain,
            mod_uid=mod_uid,
            file_id=resolved_file_id,
            download_url=download_url,
            title=title,
            expected_filename=expected_filename,
            reference=ProviderModReference(
                game_domain,
                ModSourceType.NEXUS,
                str(
                    ProviderIdentityService(self.db)
                    .require(game_domain, mod_uid, ModSourceType.NEXUS)
                    .provider_mod_id
                ),
            ),
            is_premium=is_premium_download,
            on_progress=_progress if fetch_queue is not None else on_progress,
            on_complete=on_complete,
            on_error=_error if fetch_queue is not None else on_error,
            on_queued=on_queued,
            on_after_publish=_after_publish,
            **admission,
        )

    def handle_nxm_url(
        self,
        nxm_url: str,
        on_progress: Any = None,
        on_complete: Any = None,
        on_error: Any = None,
        on_queued: Any = None,
    ) -> None:
        """
        Parses an nxm:// URL, validates if the file needs downloading,
        fetches metadata/links, and starts the download.
        """
        match = re.match(r"nxm://([^/]+)/mods/([^/]+)/files/([^/?]+)", nxm_url)
        if not match:
            logger.error("Invalid NXM URL format")
            if on_error:
                on_error("Invalid NXM URL format")
            return

        game_domain, provider_mod_id, file_id_or_uid = match.groups()
        parsed_url = urlparse(nxm_url)
        query_params = parse_qs(parsed_url.query)
        key = query_params.get("key", [None])[0]
        expires = query_params.get("expires", [None])[0]

        client, cfg, dl = self._resolve_services()
        if dl.is_game_blocked(game_domain) is True:
            raise GameDownloadInProgressError(game_domain)

        # Prevent parallel downloads if rate limits are exhausted
        if (
            getattr(client, "hourly_remaining", 1) == 0
            and getattr(client, "daily_remaining", 1) == 0
        ):
            logger.error("API rate limit exceeded. Cannot start new downloads until limits reset.")
            if on_error:
                on_error("API rate limit exceeded.")
            return

        try:
            identity = ProviderIdentityService(self.db).for_provider(
                ProviderModReference(game_domain, ModSourceType.NEXUS, provider_mod_id)
            )
            game_domain, mod_uid = identity.game_domain, identity.mod_uid
        except (ValueError, KeyError) as err:
            if on_error:
                on_error(sanitize_text(str(err)))
            return
        if dl.is_game_blocked(game_domain) is True:
            raise GameDownloadInProgressError(game_domain)

        try:
            # A known provider file ID can identify an existing archive without a remote read.
            cached_files = self.db.get_mod_files_all(game_domain, mod_uid)
            if any(str(row["file_id"]) == file_id_or_uid for row in cached_files):
                existing_file = self._check_existing_download(
                    game_domain, mod_uid, file_id_or_uid, cfg
                )
                if existing_file:
                    if on_error:
                        on_error(f"File already downloaded: {existing_file}")
                    return

            resolved_file_id, expected_filename = self._resolve_file_id(
                client, game_domain, mod_uid, file_id_or_uid
            )
        except Exception as e:
            logger.error("Failed to resolve file ID: %s", e)
            if on_error:
                on_error(sanitize_text(f"Failed to resolve file ID: {e}"))
            return

        # Check if file is already downloaded
        existing_file = self._check_existing_download(game_domain, mod_uid, resolved_file_id, cfg)
        if existing_file:
            logger.info(
                "File %s for mod %s ('%s') is already downloaded.",
                resolved_file_id,
                mod_uid,
                existing_file,
            )
            if on_error:
                on_error(f"File already downloaded: {existing_file}")
            return

        fetch_queue = getattr(self.manager, "nexus_fetch_queue", None)
        if getattr(cfg, "nexus_download_fetch_queue_enabled", False) is not True:
            fetch_queue = None
        # Check metadata cache (if not, fetch)
        try:
            if fetch_queue is None:
                mod_meta = self._ensure_mod_metadata(client, cfg, game_domain, mod_uid)
            else:
                mod_meta = self.db.get_mod_metadata(game_domain, mod_uid)
        except Exception as e:
            logger.error("Failed to fetch mod metadata: %s", e)
            if on_error:
                on_error(sanitize_text(f"Failed to fetch mod metadata: {e}"))
            return

        # Fetch download URL
        try:
            download_url, is_premium_download = self._fetch_download_url(
                client, game_domain, mod_uid, resolved_file_id, key, expires
            )
        except Exception as e:
            logger.error("Failed to get download link: %s", e)
            if on_error:
                on_error(sanitize_text(f"Failed to get download link: {e}"))
            return

        if fetch_queue is not None:
            title = (
                str(mod_meta["name"] or expected_filename or mod_uid)
                if mod_meta
                else str(expected_filename or mod_uid)
            )
        else:
            title = dict(mod_meta).get("name", "Unknown Mod") if mod_meta else "Unknown Mod"

        # Delegate to downloader
        self._queue_download_job(
            dl,
            cfg,
            game_domain,
            mod_uid,
            resolved_file_id,
            expected_filename,
            title,
            download_url,
            is_premium_download,
            on_progress,
            on_complete,
            on_error,
            on_queued,
            fetch_queue=fetch_queue,
        )
