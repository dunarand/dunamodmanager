"""Manages concurrent and throttled synchronization of upstream mod requirements."""

import concurrent.futures
import json
import logging
import threading
from typing import Any

import requests

from dunamodmanager.core.api.endpoints.requirements import REQUIREMENTS_BATCH_SIZE
from dunamodmanager.core.api.transport import RateLimitError
from dunamodmanager.core.constants.network import NEXUS_REQUIREMENTS_COOLDOWN_SECONDS
from dunamodmanager.core.models import ModSourceType
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.core.services.provider_identity_service import ProviderIdentityService
from dunamodmanager.core.utils.strings import parse_thunderstore_package_url

logger = logging.getLogger(__name__)

_UPSTREAM_REQUIREMENT_SOURCES = frozenset({ModSourceType.NEXUS, ModSourceType.THUNDERSTORE})


class RequirementsSyncService:
    """Manages concurrent and throttled synchronization of upstream mod requirements."""

    def __init__(
        self,
        db: Any = None,
        api: Any = None,
        manager: Any = None,
        get_local_mods_fn: Any = None,
    ) -> None:
        self.db = db
        self.api = api
        self.manager = manager
        self._get_local_mods_fn = get_local_mods_fn

    def _get_local_mods(self, game_name: str) -> list[dict[str, Any]]:
        from dunamodmanager.core.services.local_mods_resolver import resolve_local_mods

        return resolve_local_mods(
            self.manager,
            self._get_local_mods_fn,
            game_name,
            prefer_provider=True,
        )

    def _fetch_single_mod_requirements(self, game_name: str, mod_uid: str) -> dict[str, Any]:
        if self.manager is not None and hasattr(self.manager, "fetch_and_store_mod_requirements"):
            return self.manager.fetch_and_store_mod_requirements(game_name, mod_uid)
        return self.fetch_and_store_mod_requirements(game_name, str(mod_uid))

    def _fetch_thunderstore_requirements(
        self,
        game_domain: str,
        mod_uid: str,
        provider_mod_id: str,
        identities: ProviderIdentityService,
    ) -> list[dict[str, Any]]:
        """Fetch and resolve upstream requirements for a Thunderstore package."""
        ts_service = getattr(self.manager, "thunderstore_service", None) if self.manager else None
        owned_service = False
        if ts_service is None:
            from dunamodmanager.core.services.thunderstore_service import ThunderstoreModService

            ts_service = ThunderstoreModService(self.db, manager=self.manager)
            owned_service = True
        try:
            row = self.db.get_mod_metadata(game_domain, mod_uid) if self.db else None
            meta = dict(row) if row else None
            parsed = (
                parse_thunderstore_package_url(str(meta.get("custom_url") or "")) if meta else None
            )
            resolved_comm = parsed[0] if parsed else None
            summary = ts_service.fetch_package_summary(
                provider_mod_id,
                community=resolved_comm,
                include_readme=False,
            )
            return self._resolve_requirement_entries(
                identities, game_domain, mod_uid, summary.requirements
            )
        finally:
            if owned_service:
                ts_service.close()

    @staticmethod
    def _resolve_requirement_entries(
        identities: ProviderIdentityService,
        game_domain: str,
        mod_uid: str,
        raw_references: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Resolve upstream requirement entries individually so one bad entry cannot abort all."""
        resolved: list[dict[str, Any]] = []
        for entry in raw_references:
            try:
                resolved.extend(identities.resolve_requirements(game_domain, mod_uid, [entry]))
            except ValueError as err:
                logger.warning(
                    "Skipping invalid requirement entry for mod %s in %s (%r): %s",
                    mod_uid,
                    game_domain,
                    entry.get("url") or entry.get("req_mod_name") or entry.get("provider_mod_id"),
                    err,
                )
        return resolved

    def fetch_and_store_mod_requirements(
        self,
        game_name: str,
        mod_uid: str,
        overwrite_overrides: bool = False,
        bypass_cooldown: bool = False,
        allow_v3_fallback: bool = True,
        requirements_data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Fetch requirements from upstream providers and cache them in DB with throttling."""
        game_domain = get_game_domain(game_name)
        m_id_str = str(mod_uid)

        identities = ProviderIdentityService(self.db)
        identity = identities.require(game_domain, mod_uid)
        if identity.source not in _UPSTREAM_REQUIREMENT_SOURCES:
            if overwrite_overrides and self.db:
                self.db.clear_mod_requirement_overrides(game_domain, m_id_str)
            logger.debug(
                "Skipping upstream requirements fetch for mod %s (%s) in %s",
                m_id_str,
                identity.source,
                game_domain,
            )
            existing_reqs = self.db.get_mod_requirements(game_domain, m_id_str) if self.db else []
            return {
                "requirements": existing_reqs,
                "nexus_requirements": existing_reqs,
                "dlc_requirements": [],
                "from_cache": True,
            }
        cooldown_key = f"req_fetch:{game_domain}:{m_id_str}"
        cooldown_sec = NEXUS_REQUIREMENTS_COOLDOWN_SECONDS

        if not bypass_cooldown and hasattr(self.api, "is_action_allowed"):
            if not self.api.is_action_allowed(cooldown_key, cooldown_seconds=cooldown_sec):
                rem = (
                    self.api.get_cooldown_remaining(cooldown_key, cooldown_seconds=cooldown_sec)
                    if hasattr(self.api, "get_cooldown_remaining")
                    else 0.0
                )
                logger.info(
                    "Requirements for mod %s in %s were fetched recently "
                    "(%.1fs cooldown remaining). Reusing local data.",
                    m_id_str,
                    game_domain,
                    rem,
                )
                existing_reqs = (
                    self.db.get_mod_requirements(game_domain, m_id_str) if self.db else []
                )
                return {
                    "requirements": existing_reqs,
                    "nexus_requirements": existing_reqs,
                    "dlc_requirements": [],
                    "from_cache": True,
                }

        upstream_reqs: list[dict[str, Any]] = []
        dlc_reqs: list[dict[str, Any]] = []

        try:
            if identity.source == ModSourceType.THUNDERSTORE:
                upstream_reqs = self._fetch_thunderstore_requirements(
                    game_domain,
                    m_id_str,
                    str(identity.provider_mod_id),
                    identities,
                )
            else:
                req_data = requirements_data
                if req_data is None:
                    req_data = self.api.get_mod_requirements(
                        game_domain,
                        int(str(identity.provider_mod_id)),
                        allow_v3_fallback=allow_v3_fallback,
                    )
                raw_nexus = req_data.get("nexus_requirements", []) or req_data.get(
                    "requirements", []
                )
                raw_references = []
                for r in raw_nexus:
                    raw_id = str(r.get("mod_id") or "").strip()
                    item = {
                        "req_mod_name": str(r.get("mod_name") or ""),
                        "notes": str(r.get("notes") or ""),
                        "url": str(r.get("url") or ""),
                    }
                    if raw_id and raw_id != "0" and not r.get("is_external"):
                        target_game_id = str(r.get("game_id") or "")
                        parent_game_id = str(req_data.get("game_id") or "")
                        if target_game_id and not parent_game_id:
                            parent_game_id = str(self.api.resolve_numeric_game_id(game_domain))
                        if target_game_id and target_game_id != parent_game_id:
                            if identities.reference_from_url(game_domain, item["url"]) is not None:
                                raise ValueError("Foreign Nexus requirement has a current-game URL")
                            # A foreign numeric ID cannot identify a mod in this library game.
                            # Keep a stable unresolved reference even when its URL is absent.
                            target = self.db.identities.get_or_create_offsite_reference(
                                game_domain,
                                json.dumps(
                                    ["nexus", target_game_id, raw_id], separators=(",", ":")
                                ),
                            )
                            item["req_mod_uid"] = target.mod_uid
                        else:
                            item.update(source=ModSourceType.NEXUS, provider_mod_id=raw_id)
                    raw_references.append(item)
                upstream_reqs = self._resolve_requirement_entries(
                    identities, game_domain, mod_uid, raw_references
                )

                raw_dlc = req_data.get("dlc_requirements", [])
                for d in raw_dlc:
                    dlc_reqs.append(
                        {
                            "dlc_id": str(d.get("dlc_id") or ""),
                            "dlc_name": d.get("dlc_name", ""),
                            "notes": d.get("notes", ""),
                        }
                    )

            if self.db:
                self.db.save_mod_requirements(
                    game_domain,
                    mod_uid,
                    upstream_reqs,
                    dlc_reqs,
                    clear_overrides=overwrite_overrides,
                )
            if hasattr(self.api, "record_action"):
                self.api.record_action(cooldown_key)
        except Exception as e:
            logger.error("Failed to fetch requirements for mod %s in %s: %s", mod_uid, game_name, e)
            return {
                "requirements": upstream_reqs,
                "nexus_requirements": upstream_reqs,
                "dlc_requirements": dlc_reqs,
                "error": str(e),
            }

        return {
            "requirements": upstream_reqs,
            "nexus_requirements": upstream_reqs,
            "dlc_requirements": dlc_reqs,
        }

    def fetch_missing_requirements(
        self,
        game_name: str,
        progress_cb: Any = None,
        max_workers: int = 4,
        cancel_token: threading.Event | None = None,
    ) -> tuple[int, int, list[str]]:
        """
        Fetch requirements only for local mods that have not yet been synced.
        Respects upstream API rate limits and polite concurrency (default 4 workers).
        Returns (successful_count, failed_count, failed_mod_names).
        """
        game_domain = get_game_domain(game_name)
        local_mods = self._get_local_mods(game_name)
        seen_ids: set[str] = set()
        mods_to_sync: list[dict[str, Any]] = []

        for m in local_mods:
            m_id = m.get("mod_uid")
            if (
                m_id
                and str(m_id) not in seen_ids
                and ProviderIdentityService(self.db).require(game_domain, str(m_id)).source
                in _UPSTREAM_REQUIREMENT_SOURCES
            ):
                seen_ids.add(str(m_id))
                if self.db and not self.db.has_mod_requirements_synced(game_domain, str(m_id)):
                    mods_to_sync.append(m)

        total = len(mods_to_sync)
        if total == 0:
            logger.info(f"All mods in {game_name} already have synced requirements.")
            return 0, 0, []

        logger.info(
            f"Starting missing requirements sync for {total} mod(s) in "
            f"{game_name} with {max_workers} workers..."
        )
        return self._run_parallel_requirements_sync(
            game_name, mods_to_sync, progress_cb, max_workers, cancel_token=cancel_token
        )

    def fetch_all_requirements(
        self,
        game_name: str,
        progress_cb: Any = None,
        max_workers: int = 4,
        cancel_token: threading.Event | None = None,
    ) -> tuple[int, int, list[str]]:
        """
        Fetch / refresh requirements for all local mods concurrently.
        Respects upstream API rate limits and polite concurrency (default 4 workers).
        Returns (successful_count, failed_count, failed_mod_names).
        """
        game_domain = get_game_domain(game_name)
        local_mods = self._get_local_mods(game_name)
        seen_ids: set[str] = set()
        mods_with_id: list[dict[str, Any]] = []
        for m in local_mods:
            m_id = m.get("mod_uid")
            if (
                m_id
                and str(m_id) not in seen_ids
                and ProviderIdentityService(self.db).require(game_domain, str(m_id)).source
                in _UPSTREAM_REQUIREMENT_SOURCES
            ):
                seen_ids.add(str(m_id))
                mods_with_id.append(m)

        total = len(mods_with_id)
        if total == 0:
            return 0, 0, []

        logger.info(
            f"Starting parallel requirements sync for all {total} mod(s) in "
            f"{game_name} with {max_workers} workers..."
        )
        return self._run_parallel_requirements_sync(
            game_name, mods_with_id, progress_cb, max_workers, cancel_token=cancel_token
        )

    def _run_parallel_requirements_sync(
        self,
        game_name: str,
        mods_to_sync: list[dict[str, Any]],
        progress_cb: Any = None,
        max_workers: int = 4,
        cancel_token: threading.Event | None = None,
    ) -> tuple[int, int, list[str]]:
        total = len(mods_to_sync)
        successful = 0
        failed: list[str] = []
        completed_count = 0
        lock = threading.Lock()

        def _report(result: tuple[bool, str, str | None] | None) -> None:
            nonlocal successful, completed_count
            if result is None:
                return
            ok, title, err_msg = result
            with lock:
                completed_count += 1
                if ok:
                    successful += 1
                else:
                    failed.append(title)
                    logger.warning("Failed to fetch requirements for %s: %s", title, err_msg)
                if progress_cb:
                    try:
                        progress_cb(completed_count, total, title)
                    except Exception as error:
                        logger.debug("Progress callback error: %s", error)

        def _fetch_single(
            mod: dict[str, Any], requirements_data: dict[str, Any] | None = None
        ) -> tuple[bool, str, str | None] | None:
            if cancel_token and cancel_token.is_set():
                return None
            m_id = str(mod["mod_uid"])
            m_title = mod.get("title") or f"Mod {m_id}"
            try:
                if requirements_data is None:
                    res = self._fetch_single_mod_requirements(game_name, m_id)
                else:
                    res = self.fetch_and_store_mod_requirements(
                        game_name, m_id, requirements_data=requirements_data
                    )
                if isinstance(res, dict) and res.get("error"):
                    return False, m_title, str(res["error"])
                return True, m_title, None
            except Exception as e:
                logger.debug("Failed to fetch requirements for mod %s: %s", m_id, e)
                return False, m_title, str(e)

        def _fetch_group(
            group: list[dict[str, Any]],
        ) -> None:
            if cancel_token and cancel_token.is_set():
                return
            game_domain = get_game_domain(game_name)
            candidates: dict[str, str] = {}
            batch_fetch = getattr(self.api, "get_mod_requirements_batch", None)
            if callable(batch_fetch):
                cooldown = NEXUS_REQUIREMENTS_COOLDOWN_SECONDS
                identities = ProviderIdentityService(self.db)
                for mod in group:
                    mod_uid = str(mod["mod_uid"])
                    try:
                        identity = identities.require(game_domain, mod_uid)
                    except (KeyError, ValueError) as error:
                        logger.debug(
                            "Requirements identity for %s needs individual handling: %s",
                            mod_uid,
                            error,
                        )
                        continue
                    if identity.source != ModSourceType.NEXUS:
                        continue
                    key = f"req_fetch:{game_domain}:{mod_uid}"
                    if hasattr(self.api, "is_action_allowed") and not self.api.is_action_allowed(
                        key, cooldown_seconds=cooldown
                    ):
                        continue
                    candidates[mod_uid] = str(identity.provider_mod_id)
            batch: dict[str, Any] = {}
            if len(candidates) > 1 and callable(batch_fetch):
                try:
                    result = batch_fetch(
                        game_domain, list(candidates.values()), cancel_token=cancel_token
                    )
                    if isinstance(result, dict):
                        batch = result
                except (requests.RequestException, RateLimitError, ValueError) as error:
                    logger.debug(
                        "Requirements batch unavailable; using individual lookups: %s", error
                    )
            for mod in group:
                if cancel_token and cancel_token.is_set():
                    break
                data = batch.get(candidates.get(str(mod["mod_uid"]), ""))
                _report(_fetch_single(mod, data))

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [
                executor.submit(_fetch_group, mods_to_sync[start : start + REQUIREMENTS_BATCH_SIZE])
                for start in range(0, total, REQUIREMENTS_BATCH_SIZE)
            ]
            for future in concurrent.futures.as_completed(futures):
                future.result()

                if cancel_token and cancel_token.is_set():
                    logger.info("Parallel requirements sync cancelled by user")
                    for f in futures:
                        f.cancel()
                    break

        logger.info(
            "Parallel requirements sync completed for %s: %d succeeded, %d failed.",
            game_name,
            successful,
            len(failed),
        )
        return successful, len(failed), failed
