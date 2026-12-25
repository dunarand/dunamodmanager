"""Multi-provider mod metadata scanning and update synchronization service."""

from __future__ import annotations

import concurrent.futures
import logging
import threading
import time
from collections.abc import Callable, Generator
from contextlib import ExitStack, closing
from enum import StrEnum
from pathlib import Path
from typing import Any

import requests

from dunamodmanager.core.api import NexusAPIClient
from dunamodmanager.core.api.endpoints.mods import MOD_METADATA_BATCH_SIZE
from dunamodmanager.core.api.transport import RateLimitError
from dunamodmanager.core.api.validation import validate_mod_files, validate_mod_metadata
from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.game_domain import get_game_domain, is_version_strictly_newer
from dunamodmanager.core.models import ModIdentity, ModSourceType, ModStatus, ProviderModReference
from dunamodmanager.core.parser import extract_mod_info, is_unavailable_mod_description
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services import thunderstore_service
from dunamodmanager.core.services.activity_service import ActivityService
from dunamodmanager.core.services.github_service import GitHubModService
from dunamodmanager.core.services.nexus_service import NexusService
from dunamodmanager.core.services.provider_identity_service import ProviderIdentityService
from dunamodmanager.core.utils.strings import clean_title_for_grouping

logger = logging.getLogger(__name__)

type _MetadataCandidate = tuple[str, bool, bool, dict[str, Any] | None, list[dict[str, Any]] | None]
type _MetadataResult = tuple[
    str,
    dict[str, Any] | None,
    list[dict[str, Any]] | None,
    list[dict[str, Any]] | None,
    dict[str, Any] | None,
    Exception | None,
]


class ModCheckStatus(StrEnum):
    CHECKED = "checked"
    SKIPPED = "skipped"
    FAILED = "failed"
    UNAVAILABLE = "unavailable"


__all__ = [
    "ModCheckStatus",
    "parse_and_fetch_mods",
]


def _scan_and_sync_local_downloads(
    download_dir: Path,
    game_domain: str,
    db: Any,
) -> tuple[set[str], dict[str, list[dict[str, Any]]]]:
    """Resolve known archives first; allocate a Nexus UUID only for unregistered filenames."""
    files_by_mod_uid: dict[str, list[dict[str, Any]]] = {}
    with db.get_connection() as conn:
        registrations = conn.execute(
            "SELECT file_name, mod_uid FROM downloaded_archives WHERE game_id = ? "
            "AND COALESCE(status, 'Completed') = 'Completed' "
            "UNION SELECT file_name, mod_uid FROM local_files WHERE game_id = ?",
            (game_domain, game_domain),
        ).fetchall()
    registered: dict[str, str] = {}
    for row in registrations:
        filename, uid = row["file_name"], row["mod_uid"]
        if filename in registered and registered[filename] != uid:
            raise ValueError("Archive filename has multiple mod owners")
        registered[filename] = uid
    files_to_save = []
    for path in download_dir.iterdir():
        if not path.is_file() or path.name.startswith("."):
            continue
        raw_info = extract_mod_info(path.name)
        if path.name in registered:
            uid = registered[path.name]
            identity = ProviderIdentityService(db).require(game_domain, uid)
            metadata = db.get_mod_metadata(game_domain, uid)
            info = {
                "name": metadata["name"] if metadata and metadata["name"] else path.stem,
                "raw_version": metadata["version"] if metadata and metadata["version"] else "1.0",
                "timestamp": metadata["updated_timestamp"] if metadata else 0,
            }
            if raw_info and identity.source == ModSourceType.NEXUS:
                info.update(raw_version=raw_info["raw_version"], timestamp=raw_info["timestamp"])
        elif raw_info:
            identity = db.identities.get_or_create(
                ProviderModReference(
                    game_domain, ModSourceType.NEXUS, str(raw_info["provider_mod_id"])
                )
            )
            uid, info = identity.mod_uid, dict(raw_info)
        else:
            continue
        info["mod_uid"] = uid
        if not info.get("timestamp"):
            info["timestamp"] = int(path.stat().st_mtime)
        files_by_mod_uid.setdefault(uid, []).append(info)
        files_to_save.append((game_domain, uid, path.name, ModStatus.DOWNLOADED))
    db.save_local_files_batch(files_to_save)
    # Keep metadata sync strictly observational for missing archives so temporarily
    # absent archives never drop active, staged, or registered library entries.
    return set(files_by_mod_uid), files_by_mod_uid


def _calculate_smart_update_cutoff() -> float | None:
    """Calculate the timestamp cutoff for smart updates if enabled."""
    if not config.smart_update_enabled:
        return None
    multipliers = {
        "days": 86400,
        "weeks": 7 * 86400,
        "months": 30 * 86400,
        "years": 365 * 86400,
    }
    val = max(1, config.smart_update_value)
    unit = config.smart_update_unit.lower()
    delta = val * multipliers.get(unit, 365 * 86400)
    return time.time() - delta


def _is_mod_older_than_cutoff(
    existing_files: list[Any] | None,
    files_by_mod_uid: dict[str, list[dict[str, Any]]],
    mod_uid_str: str,
    cutoff_ts: float | None,
    existing_meta: dict[str, Any] | None = None,
) -> bool:
    """Check if mod was uploaded earlier than the smart update cutoff timestamp."""
    if cutoff_ts is None or not existing_files:
        return False
    mod_ts = 0
    if existing_meta:
        try:
            up_ts = existing_meta["updated_timestamp"]
            if up_ts:
                mod_ts = up_ts
        except (IndexError, KeyError) as e:
            logger.debug("Could not read updated_timestamp from metadata: %s", e)
    for f in existing_files:
        up_ts = f["uploaded_timestamp"] or 0
        if up_ts > mod_ts:
            mod_ts = up_ts

    if mod_ts == 0:
        for item_info in files_by_mod_uid.get(mod_uid_str, []):
            f_ts = item_info.get("timestamp") or 0
            if f_ts > mod_ts:
                mod_ts = f_ts

    return 0 < mod_ts < cutoff_ts


def _is_mod_pinned_to_older_version(
    mod_uid_str: str,
    files_by_mod_uid: dict[str, list[dict[str, Any]]],
    user_options_by_mod: dict[str, list[dict[str, Any]]],
) -> bool:
    """Check if the user intentionally pinned this mod to an older version."""
    if getattr(config, "smart_update_skip_older_versions", False) is not True:
        return False

    mod_files_info = files_by_mod_uid.get(mod_uid_str, [])
    components: dict[str, list[dict[str, Any]]] = {}
    for item_info in mod_files_info:
        c_name = clean_title_for_grouping(item_info.get("name") or "")
        components.setdefault(c_name, []).append(item_info)

    mod_opts = user_options_by_mod.get(mod_uid_str, [])
    for c_name, c_files in components.items():
        if len(c_files) <= 1:
            continue
        max_v = c_files[0].get("raw_version")
        for item_info in c_files[1:]:
            cand_v = item_info.get("raw_version")
            if is_version_strictly_newer(cand_v, max_v):
                max_v = cand_v

        for opt_v in mod_opts:
            active_fn = opt_v.get("active_file_name")
            if active_fn:
                active_info = extract_mod_info(active_fn)
                if (
                    active_info
                    and clean_title_for_grouping(active_info.get("name") or "") == c_name
                ):
                    if is_version_strictly_newer(max_v, active_info.get("raw_version")):
                        return True
    return False


def _filter_candidates_for_update(
    game_domain: str,
    target_mod_uids: set[str],
    mod_uids: list[str] | None,
    force_fetch: bool,
    db: Any,
    files_by_mod_uid: dict[str, list[dict[str, Any]]],
) -> list[tuple[str, bool, bool, dict[str, Any] | None, list[dict[str, Any]] | None]]:
    """Determine which mod IDs need metadata/file updates from the API."""
    cutoff_ts = _calculate_smart_update_cutoff()

    staged_or_enabled_mod_uids: set[str] = set()
    if getattr(config, "smart_update_skip_unstaged", False) is True:
        for s in db.get_installed_mod_summaries(game_domain):
            if s.get("status") in (
                ModStatus.ENABLED,
                ModStatus.ACTIVE_TOOL,
                ModStatus.DISABLED,
                ModStatus.STAGED,
            ) and s.get("mod_uid"):
                staged_or_enabled_mod_uids.add(str(s["mod_uid"]))

    upstream_status_map: dict[str, str] = {}
    if hasattr(db, "mods") and hasattr(db.mods, "metadata"):
        upstream_status_map = db.mods.metadata.get_upstream_status_map(game_domain)

    user_options = db.get_mod_user_options(game_domain)
    user_options_by_mod: dict[str, list[dict[str, Any]]] = {}
    for opt_v in user_options.values():
        m_id = opt_v["mod_uid"]
        user_options_by_mod.setdefault(m_id, []).append(opt_v)

    to_fetch: list[tuple[str, bool, bool, dict[str, Any] | None, list[dict[str, Any]] | None]] = []
    for mod_uid in target_mod_uids:
        mod_uid_str = str(mod_uid)
        identity = ProviderIdentityService(db).require(game_domain, mod_uid_str)
        if identity.source == ModSourceType.OFFSITE:
            continue
        existing_row = db.get_mod_metadata(game_domain, mod_uid_str)
        existing = dict(existing_row) if existing_row else None
        existing_files_rows = db.get_mod_files_all(game_domain, mod_uid_str)
        existing_files = [dict(r) for r in existing_files_rows] if existing_files_rows else None

        is_explicitly_requested = bool(mod_uids and mod_uid in mod_uids)
        needs_meta_update = bool(
            existing
            and (
                (
                    identity.source == ModSourceType.NEXUS
                    and (
                        existing.get("category_id") is None
                        or (force_fetch and is_explicitly_requested and existing.get("custom_url"))
                    )
                )
                or existing.get("version") is None
                or not existing.get("name")
                or existing.get("name") == f"Mod {mod_uid_str}"
                or is_unavailable_mod_description(existing.get("description"))
                or bool(upstream_status_map.get(mod_uid_str))
            )
        )

        is_older_than_cutoff = not is_explicitly_requested and _is_mod_older_than_cutoff(
            existing_files, files_by_mod_uid, mod_uid_str, cutoff_ts, existing
        )
        is_pinned_older = not is_explicitly_requested and _is_mod_pinned_to_older_version(
            mod_uid_str, files_by_mod_uid, user_options_by_mod
        )
        is_unstaged = (
            not is_explicitly_requested
            and getattr(config, "smart_update_skip_unstaged", False) is True
            and existing
            and existing_files
            and (mod_uid_str not in staged_or_enabled_mod_uids)
        )

        if (
            existing
            and existing_files
            and not needs_meta_update
            and (not force_fetch or is_older_than_cutoff or is_pinned_older or is_unstaged)
        ):
            if is_unstaged and force_fetch:
                logger.debug(
                    "Smart update check: skipping mod %s (mod is not currently staged or enabled)",
                    mod_uid,
                )
            elif is_pinned_older and force_fetch:
                logger.debug(
                    "Smart update check: skipping mod %s "
                    "(user chose older version despite newer local version available)",
                    mod_uid,
                )
            elif is_older_than_cutoff and force_fetch:
                logger.debug(
                    "Smart update check: skipping mod %s (older than %s %s)",
                    mod_uid,
                    config.smart_update_value,
                    config.smart_update_unit,
                )
            continue

        to_fetch.append((mod_uid_str, needs_meta_update, force_fetch, existing, existing_files))

    return to_fetch


def _should_mark_unavailable_placeholder(
    db: Any,
    game_domain: str,
    mod_uid: str,
    existing: Any,
) -> bool:
    """Only mark unavailable stubs provisional when no real metadata row already exists."""
    if existing is None:
        return True
    return bool(db.mods.metadata.get_metadata_provenance(game_domain, mod_uid)[0])


def _batch_verify_unavailable_mods(
    game_domain: str,
    candidate_ids: list[str],
    client: NexusAPIClient,
    db: Any,
    progress_callback: Callable[[int, int, str], None] | None = None,
) -> set[str]:
    """Pre-check mods with batch API to find removed/hidden mods and cache stubs."""
    unavailable_mod_uids: set[str] = set()
    if not candidate_ids:
        return unavailable_mod_uids

    if progress_callback:
        try:
            progress_callback(
                0,
                len(candidate_ids),
                f"Verifying status for {len(candidate_ids)} mods...",
            )
        except Exception as pe:
            logger.debug("Progress callback error: %s", pe)

    identity_service = ProviderIdentityService(db)
    raw_to_uid = {
        str(identity_service.require(game_domain, uid, ModSourceType.NEXUS).provider_mod_id): uid
        for uid in candidate_ids
    }
    try:
        batch_mods = client.get_mods_batch(game_domain, list(raw_to_uid))
    except (requests.RequestException, RateLimitError, ValueError) as be:
        logger.debug("Batch status pre-check unavailable: %s", be)
        return unavailable_mod_uids

    for b_mod in batch_mods:
        provider_mod_id = str(b_mod.get("mod_id"))
        b_status = b_mod.get("status")
        if provider_mod_id not in raw_to_uid or b_status not in (
            "not_found",
            "hidden",
            "removed",
            "wastebinned",
        ):
            continue
        b_id = raw_to_uid[provider_mod_id]
        mod_title = ""
        with db.get_connection() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            existing = db.get_mod_metadata(game_domain, b_id)
            existing_dict = dict(existing) if existing else None
            is_placeholder = _should_mark_unavailable_placeholder(db, game_domain, b_id, existing)
            mod_title = (
                (existing_dict.get("name") if existing_dict and existing_dict.get("name") else None)
                or b_mod.get("name")
                or f"Mod {provider_mod_id}"
            )
            author = (
                (
                    existing_dict.get("author")
                    if existing_dict and existing_dict.get("author")
                    else None
                )
                or b_mod.get("author")
                or "Unknown"
            )
            version = (
                existing_dict.get("version")
                if existing_dict and existing_dict.get("version")
                else None
            ) or "1.0"
            pic_url = (
                (
                    existing_dict.get("picture_url")
                    if existing_dict and existing_dict.get("picture_url")
                    else None
                )
                or b_mod.get("thumbnail_url")
                or ""
            )
            existing_desc = str(existing_dict.get("description") or "") if existing_dict else ""
            if (
                existing_dict
                and not is_placeholder
                and existing_desc
                and not is_unavailable_mod_description(existing_desc)
            ):
                description = existing_desc
            else:
                description = f"Unavailable on Nexus Mods ({b_status})"
            cat_id = existing_dict.get("category_id") if existing_dict else None
            updated_ts = existing_dict.get("updated_timestamp") if existing_dict else None

            stub_meta: dict[str, Any] = {
                "name": mod_title,
                "author": author,
                "version": version,
                "description": description,
                "picture_url": pic_url,
                "category_id": cat_id,
                "updated_timestamp": updated_ts,
                "contains_adult_content": existing_dict.get("contains_adult_content", 0)
                if existing_dict
                else 0,
                "upstream_status": str(b_status),
            }
            if is_placeholder:
                stub_meta["metadata_placeholder"] = True
            db.save_mod_metadata(game_domain, b_id, stub_meta)
        unavailable_mod_uids.add(b_id)

        try:
            ActivityService(db).record_mod_unavailable(game_domain, b_id, mod_title, b_status)
        except Exception as ae:
            logger.debug("Failed recording mod unavailable activity: %s", ae)

    return unavailable_mod_uids


def _fetch_metadata_refresh(
    client: NexusAPIClient, game_domain: str, provider_id: str
) -> dict[str, Any]:
    """Reject partial REST refreshes before they can clear cached provider fields."""
    return validate_mod_metadata(
        client.get_mod(game_domain, provider_id), game_domain=game_domain, mod_id=provider_id
    )


def _fetch_single_mod_metadata(
    game_domain: str,
    client: NexusAPIClient,
    args: tuple[str, bool, bool, dict[str, Any] | None, list[dict[str, Any]] | None],
    identity: ModIdentity,
    cancel_token: threading.Event | None = None,
    metadata_requests: set[str] | None = None,
    existing_update_pairs: set[tuple[str, str]] | None = None,
) -> tuple[
    str,
    dict[str, Any] | None,
    list[dict[str, Any]] | None,
    list[dict[str, Any]] | None,
    dict[str, Any] | None,
    Exception | None,
]:
    """Fetch files and metadata, optionally grouping best-effort metadata refreshes."""
    (
        f_mod_uid,
        f_needs_meta,
        f_force,
        f_existing,
        f_existing_files,
    ) = args
    if cancel_token and cancel_token.is_set():
        return f_mod_uid, None, None, None, f_existing, InterruptedError("Cancelled")

    logger.debug("Fetching metadata for %s mod %s", game_domain, f_mod_uid)
    data = None
    files = None
    file_updates = None
    try:
        if not f_existing or f_needs_meta:
            data = _fetch_metadata_refresh(client, game_domain, str(identity.provider_mod_id))

        if cancel_token and cancel_token.is_set():
            return f_mod_uid, None, None, None, f_existing, InterruptedError("Cancelled")

        if not f_existing_files or f_force:
            files_data = validate_mod_files(
                client.get_mod_files(game_domain, str(identity.provider_mod_id))
            )
            files = files_data["files"]
            file_updates = files_data["file_updates"]

            # Preserve original categories
            existing_cat_map = {
                str(row["file_id"]): row["original_category"] or row["category_name"]
                for row in f_existing_files or []
            }
            for f in files:
                fid = str(f.get("file_id"))
                f["original_category"] = existing_cat_map.get(fid, f.get("category_name"))

            if f_existing and not data:
                existing_max_ts = f_existing.get("updated_timestamp") or 0
                has_newer_files = any(
                    (f.get("uploaded_timestamp") or 0) > existing_max_ts for f in files
                )
                new_files_found = any(str(f.get("file_id")) not in existing_cat_map for f in files)
                if existing_update_pairs is None:
                    has_new_file_updates = bool(file_updates)
                else:
                    has_new_file_updates = any(
                        (str(u.get("old_file_id")), str(u.get("new_file_id")))
                        not in existing_update_pairs
                        for u in (file_updates or [])
                        if u.get("old_file_id") is not None
                        and u.get("new_file_id") is not None
                        and str(u.get("old_file_id")) != str(u.get("new_file_id"))
                    )
                if new_files_found or has_new_file_updates or has_newer_files:
                    if metadata_requests is not None:
                        metadata_requests.add(f_mod_uid)
                    else:
                        try:
                            data = _fetch_metadata_refresh(
                                client, game_domain, str(identity.provider_mod_id)
                            )
                        except RateLimitError as me:
                            logger.warning(
                                "Metadata refresh rate limited for mod %s: %s", f_mod_uid, me
                            )
                        except Exception as me:
                            logger.debug(
                                "Could not refresh metadata for updated mod %s: %s", f_mod_uid, me
                            )

        return f_mod_uid, data, files, file_updates, f_existing, None
    except Exception as e:
        logger.debug("Fetch failed for mod %s: %s", f_mod_uid, e)
        return f_mod_uid, None, None, None, f_existing, e


def _iter_mod_metadata_results(
    game_domain: str,
    client: NexusAPIClient,
    candidates: list[_MetadataCandidate],
    identities: dict[str, ModIdentity],
    cancel_token: threading.Event | None = None,
    existing_file_updates: dict[str, set[tuple[str, str]]] | None = None,
) -> Generator[_MetadataResult]:
    """Pack eligible refreshes across the check while publishing ready file results."""
    fetch_batch = getattr(client, "get_mod_metadata_batch", None)

    def _fetch_candidate(candidate: _MetadataCandidate) -> tuple[_MetadataResult, bool]:
        requested: set[str] = set()
        existing_pairs = (
            existing_file_updates.get(candidate[0]) if existing_file_updates is not None else None
        )
        result = _fetch_single_mod_metadata(
            game_domain,
            client,
            candidate,
            identities[candidate[0]],
            cancel_token,
            requested if callable(fetch_batch) else None,
            existing_update_pairs=existing_pairs,
        )
        return result, result[-1] is None and result[0] in requested

    pending: list[_MetadataResult] = []
    # Retain eight concurrent file reads, independently of metadata batch occupancy.
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        for result, eligible in executor.map(_fetch_candidate, candidates):
            if cancel_token and cancel_token.is_set():
                yield (result[0], None, None, None, result[4], InterruptedError("Cancelled"))
                continue
            if eligible:
                pending.append(result)
                if len(pending) == MOD_METADATA_BATCH_SIZE:
                    yield from _refresh_mod_metadata_results(
                        game_domain, client, pending, identities, cancel_token
                    )
                    pending = []
            else:
                yield result
        if pending:
            yield from _refresh_mod_metadata_results(
                game_domain, client, pending, identities, cancel_token
            )


def _refresh_mod_metadata_results(
    game_domain: str,
    client: NexusAPIClient,
    fetched: list[_MetadataResult],
    identities: dict[str, ModIdentity],
    cancel_token: threading.Event | None,
) -> list[_MetadataResult]:
    """Refresh one bounded pack, preserving per-mod REST fallback and file snapshots."""
    fetch_batch = getattr(client, "get_mod_metadata_batch", None)
    eligible = [result[0] for result in fetched]
    batch: dict[str, dict[str, Any]] = {}
    if len(eligible) > 1 and callable(fetch_batch) and not (cancel_token and cancel_token.is_set()):
        try:
            result = fetch_batch(
                game_domain,
                [str(identities[uid].provider_mod_id) for uid in eligible],
                cancel_token=cancel_token,
            )
            if isinstance(result, dict):
                batch = result
        except RateLimitError as error:
            logger.warning(
                "Metadata batch rate limited; skipping individual REST fallbacks: %s", error
            )
            return list(fetched)
        except (requests.RequestException, ValueError) as error:
            logger.debug("Metadata batch unavailable; using individual REST lookups: %s", error)
    results = []
    rate_limited = False
    for uid, data, files, updates, existing, error in fetched:
        if cancel_token and cancel_token.is_set():
            results.append((uid, None, None, None, existing, InterruptedError("Cancelled")))
            continue
        if uid in eligible:
            provider_id = str(identities[uid].provider_mod_id)
            data = batch.get(provider_id)
            if data is None and not rate_limited:
                try:
                    data = _fetch_metadata_refresh(client, game_domain, provider_id)
                except RateLimitError as metadata_error:
                    logger.warning(
                        "Metadata refresh rate limited for mod %s; stopping fallback lookups: %s",
                        uid,
                        metadata_error,
                    )
                    rate_limited = True
                except Exception as metadata_error:
                    logger.debug(
                        "Could not refresh metadata for updated mod %s: %s", uid, metadata_error
                    )
        results.append((uid, data, files, updates, existing, error))
    return results


def _persist_fetched_mod_result(
    game_domain: str,
    db: Any,
    mod_uid: str,
    data: dict[str, Any] | None,
    files: list[dict[str, Any]] | None,
    file_updates: list[dict[str, Any]] | None,
    was_existing: dict[str, Any] | None,
    err: Exception | str | None,
    existing_fids: set[str] | None = None,
) -> ModCheckStatus:
    """Persist fetched mod metadata and files or error placeholders to database."""
    identity = db.identities.get(mod_uid)
    if identity is None or identity.game_domain != game_domain:
        raise ValueError("Cannot persist metadata for an unknown or wrong-game UUID")
    provider_mod_id = identity.provider_mod_id or ""
    if err:
        http_error_cls = requests.HTTPError
        err_resp = getattr(err, "response", None) if isinstance(err, Exception) else None
        resp_status = getattr(err_resp, "status_code", None)
        # GitHub returns 404 for both deleted repos and private repos lacking access.
        is_ambiguous_github_not_found = (
            identity.source == ModSourceType.GITHUB
            and isinstance(err, http_error_cls)
            and err_resp is not None
            and resp_status == 404
        )
        is_not_found_err = not is_ambiguous_github_not_found and (
            err == "NOT_FOUND"
            or (
                isinstance(err, http_error_cls)
                and err_resp is not None
                and resp_status in (404, 410)
            )
        )
        if is_not_found_err:
            status_code: int | str = (
                resp_status
                if isinstance(err, http_error_cls) and resp_status is not None
                else "not_found"
            )
            source_label = (
                "Thunderstore"
                if identity.source == ModSourceType.THUNDERSTORE
                else ("GitHub" if identity.source == ModSourceType.GITHUB else "Nexus Mods")
            )
            logger.warning("Mod %s is unavailable on %s (%s).", mod_uid, source_label, status_code)
            with db.get_connection() as conn:
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                current_raw = db.get_mod_metadata(game_domain, mod_uid)
                existing_raw = current_raw if current_raw is not None else was_existing
                existing = dict(existing_raw) if existing_raw else None
                is_placeholder = _should_mark_unavailable_placeholder(
                    db, game_domain, mod_uid, current_raw
                )
                mod_title = str(
                    (existing.get("name") if existing and existing.get("name") else None)
                    or f"Mod {provider_mod_id}"
                )
                author = str(
                    (existing.get("author") if existing and existing.get("author") else None)
                    or "Unknown"
                )
                version = str(
                    (existing.get("version") if existing and existing.get("version") else None)
                    or "1.0"
                )
                pic_url = str(
                    (
                        existing.get("picture_url")
                        if existing and existing.get("picture_url")
                        else None
                    )
                    or ""
                )
                existing_desc = str(existing.get("description") or "") if existing else ""
                if (
                    existing
                    and not is_placeholder
                    and existing_desc
                    and not is_unavailable_mod_description(existing_desc)
                ):
                    description = existing_desc
                else:
                    description = f"Unavailable on {source_label} ({status_code})"
                cat_id = existing.get("category_id") if existing else None
                updated_ts = existing.get("updated_timestamp") if existing else None

                stub_meta: dict[str, Any] = {
                    "name": mod_title,
                    "author": author,
                    "version": version,
                    "description": description,
                    "picture_url": pic_url,
                    "category_id": cat_id,
                    "updated_timestamp": updated_ts,
                    "custom_url": existing.get("custom_url") if existing else None,
                    "contains_adult_content": existing.get("contains_adult_content", 0)
                    if existing
                    else 0,
                    "upstream_status": str(status_code),
                }
                if is_placeholder:
                    stub_meta["metadata_placeholder"] = True
                db.save_mod_metadata(game_domain, mod_uid, stub_meta)
            try:
                act_service = ActivityService(db)
                act_service.record_mod_unavailable(
                    game_domain,
                    mod_uid,
                    mod_title,
                    status_code,
                    reason="not_found" if str(status_code) in ("404", "not_found") else None,
                )
            except Exception as ae:
                logger.debug("Failed recording mod unavailable activity: %s", ae)
            return ModCheckStatus.UNAVAILABLE
        elif is_ambiguous_github_not_found:
            logger.warning(
                "Could not verify GitHub repository for mod %s "
                "(HTTP 404: repository may be removed or require access).",
                mod_uid,
            )
            return ModCheckStatus.FAILED
        else:
            logger.error("Failed to fetch metadata for mod %s: %s", mod_uid, err)
            return ModCheckStatus.FAILED
    else:
        sync_effects: dict[str, Any] | None = None
        if data:
            data = dict(data)
            sync_effects = data.pop("_sync_effects", None)
        should_save_files = files is not None and bool(
            files or identity.source == ModSourceType.NEXUS
        )
        should_auto_tag_adult = False
        saved_mod_title = str(
            (data.get("name") if data else None)
            or (was_existing.get("name") if was_existing else None)
            or f"Mod {provider_mod_id}"
        )
        is_deprecated = bool(data and data.get("is_deprecated"))
        deprecated_version = str(data.get("version") or "") if data else ""
        had_existing_for_activity = was_existing is not None

        with db.get_connection() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            live_identity = db.identities.get(mod_uid)
            if (
                live_identity is None
                or live_identity.game_domain != game_domain
                or live_identity.source != identity.source
            ):
                logger.warning(
                    "Skipping metadata persistence for %s: identity changed during fetch", mod_uid
                )
                return ModCheckStatus.SKIPPED
            if sync_effects:
                provider_ref = sync_effects.get("provider_reference")
                if provider_ref is not None:
                    ProviderIdentityService(db).for_provider(provider_ref, mod_uid)
                if "requirements" in sync_effects:
                    raw_reqs = sync_effects["requirements"]
                    resolved_reqs = ProviderIdentityService(db).resolve_requirements(
                        game_domain, mod_uid, raw_reqs
                    )
                    db.save_mod_requirements(game_domain, mod_uid, resolved_reqs)
                if sync_effects.get("categories"):
                    db.mods.save_categories(game_domain, sync_effects["categories"])
                if "is_deprecated" in sync_effects:
                    dep_tag_id = thunderstore_service.SYSTEM_TAG_DEPRECATED
                    if sync_effects["is_deprecated"]:
                        db.ensure_system_tag(
                            game_id=game_domain,
                            tag_id=dep_tag_id,
                            name="Deprecated",
                            color="#e66100",
                            description="Mod marked as deprecated upstream",
                        )
                        db.add_mod_tag(game_domain, mod_uid, dep_tag_id)
                    else:
                        db.remove_mod_tag(game_domain, mod_uid, dep_tag_id)

            current_raw = db.get_mod_metadata(game_domain, mod_uid)
            current = dict(current_raw) if current_raw is not None else None
            if current is not None:
                had_existing_for_activity = True
            is_placeholder, adult_override = (
                db.mods.metadata.get_metadata_provenance(game_domain, mod_uid)
                if hasattr(db, "mods") and hasattr(db.mods, "metadata")
                else (False, False)
            )
            if data:
                if current is not None:
                    if adult_override or not is_placeholder:
                        data["contains_adult_content"] = current.get("contains_adult_content", 0)
                    saved_cover = current.get("picture_url")
                    if str(saved_cover or "").startswith("file:"):
                        data["picture_url"] = saved_cover
                    if live_identity.source == ModSourceType.GITHUB and not is_placeholder:
                        if current.get("name"):
                            data["name"] = current["name"]
                        if current.get("author"):
                            data["author"] = current["author"]
                        current_desc = str(current.get("description") or "")
                        if current_desc and not is_unavailable_mod_description(current_desc):
                            data["description"] = current_desc
                data["metadata_placeholder"] = False
                data["upstream_status"] = None
                db.save_mod_metadata(game_domain, mod_uid, data)
                saved_mod_title = str(
                    data.get("name")
                    or (current.get("name") if current else None)
                    or f"Mod {provider_mod_id}"
                )
                should_auto_tag_adult = bool(
                    (current is None or is_placeholder)
                    and not adult_override
                    and config.auto_tag_adult_content
                    and data.get("contains_adult_content")
                )
            elif current is not None and current.get("name"):
                saved_mod_title = str(current["name"])

            if should_save_files and files is not None:
                db.save_mod_files(game_domain, mod_uid, files, file_updates)

        if should_auto_tag_adult:
            try:
                db.ensure_system_tag(
                    game_domain,
                    "system_adult",
                    "Adult",
                    "#e01b24",
                    "Nexus Mods adult content",
                )
                db.add_mod_tag(game_domain, mod_uid, "system_adult")
            except Exception as te:
                logger.debug("Failed to auto-tag adult mod %s: %s", mod_uid, te)
        if is_deprecated:
            try:
                act_service = ActivityService(db)
                act_service.record_mod_deprecated(
                    game_domain,
                    mod_uid,
                    saved_mod_title,
                    version=deprecated_version,
                )
            except Exception as de:
                logger.debug("Failed recording mod deprecated activity: %s", de)
        if should_save_files and files is not None and had_existing_for_activity:
            try:
                act_service = ActivityService(db)
                act_service.evaluate_mod_files_activity(
                    game_domain,
                    mod_uid,
                    saved_mod_title,
                    files,
                    existing_fids=existing_fids,
                    file_updates=file_updates,
                )
            except Exception as ae:
                logger.debug("Activity evaluation failed for mod %s: %s", mod_uid, ae)
        return ModCheckStatus.CHECKED


def parse_and_fetch_mods(
    game_name: str,
    force_fetch: bool = False,
    mod_uids: list[str] | None = None,
    progress_callback: Callable[[int, int, str], None] | None = None,
    cancel_token: threading.Event | None = None,
    nexus_client: NexusAPIClient | None = None,
) -> dict[str, ModCheckStatus]:
    """Sync local archives and return the provider check outcome for each targeted mod."""
    game_domain = get_game_domain(game_name)
    download_dir = config.get_game_download_dir(game_domain)

    if not download_dir.exists():
        logger.warning("Download directory does not exist: %s", download_dir)
        return dict.fromkeys(mod_uids or (), ModCheckStatus.SKIPPED)

    with ExitStack() as stack:
        db = DatabaseManager(config.db_path)
        stack.callback(db.close)
        if nexus_client is not None:
            client = nexus_client
        else:
            client = NexusAPIClient()
            stack.callback(client.close)
        stack.enter_context(ActivityService(db).batch_notifications())
        if progress_callback:
            try:
                progress_callback(0, 1, "Scanning local mods...")
            except Exception as pe:
                logger.debug("Progress callback error: %s", pe)

        # Repair missing catalogues even when mod metadata is already complete.
        NexusService(db, lambda: client).ensure_game_categories(game_domain, force=force_fetch)

        # 1. Parse directory for mod IDs and sync local files
        found_mod_uids, files_by_mod_uid = _scan_and_sync_local_downloads(
            download_dir, game_domain, db
        )

        # Filter targets if specific mod_uids were requested
        target_mod_uids = set(found_mod_uids)
        if mod_uids:
            requested_ids = set(mod_uids)
            target_mod_uids = (found_mod_uids & requested_ids) | requested_ids

        logger.info("Found %d mod IDs in %s", len(found_mod_uids), download_dir)

        # 2. Filter candidates needing API updates
        to_fetch = _filter_candidates_for_update(
            game_domain, target_mod_uids, mod_uids, force_fetch, db, files_by_mod_uid
        )
        identities = {
            item[0]: ProviderIdentityService(db).require(game_domain, item[0]) for item in to_fetch
        }
        outcomes = dict.fromkeys(target_mod_uids - identities.keys(), ModCheckStatus.SKIPPED)
        if not to_fetch:
            return outcomes

        nexus_to_fetch = [
            item for item in to_fetch if identities[item[0]].source == ModSourceType.NEXUS
        ]
        github_to_fetch = [
            item for item in to_fetch if identities[item[0]].source == ModSourceType.GITHUB
        ]
        thunderstore_to_fetch = [
            item for item in to_fetch if identities[item[0]].source == ModSourceType.THUNDERSTORE
        ]

        # 3. Batch verify unavailable Nexus mods
        active_nexus_to_fetch: list[
            tuple[str, bool, bool, dict[str, Any] | None, list[dict[str, Any]] | None]
        ] = []
        if nexus_to_fetch:
            nexus_candidate_ids = [item[0] for item in nexus_to_fetch]
            unavailable_mod_uids = _batch_verify_unavailable_mods(
                game_domain, nexus_candidate_ids, client, db, progress_callback
            )
            outcomes.update(dict.fromkeys(unavailable_mod_uids, ModCheckStatus.UNAVAILABLE))
            active_nexus_to_fetch = [
                item for item in nexus_to_fetch if item[0] not in unavailable_mod_uids
            ]

        total_fetch = len(active_nexus_to_fetch) + len(github_to_fetch) + len(thunderstore_to_fetch)
        logger.info("Fetching metadata for %d mods concurrently...", total_fetch)
        if progress_callback:
            try:
                progress_callback(0, total_fetch, f"Checking updates for {total_fetch} mods...")
            except Exception as pe:
                logger.debug("Progress callback error: %s", pe)

        # 4. Fetch Nexus metadata concurrently
        completed_fetch = 0

        if active_nexus_to_fetch:
            existing_file_updates = {
                item[0]: {
                    (str(row["old_file_id"]), str(row["new_file_id"]))
                    for row in db.get_mod_file_updates(game_domain, item[0])
                }
                for item in active_nexus_to_fetch
                if item[3] is not None
            }
            with closing(
                _iter_mod_metadata_results(
                    game_domain,
                    client,
                    active_nexus_to_fetch,
                    identities,
                    cancel_token,
                    existing_file_updates=existing_file_updates,
                )
            ) as results:
                for mod_uid, data, files, file_updates, was_existing, err in results:
                    if cancel_token and cancel_token.is_set():
                        logger.info("parse_and_fetch_mods cancelled by user")
                        break
                    completed_fetch += 1
                    outcomes[mod_uid] = _persist_fetched_mod_result(
                        game_domain,
                        db,
                        mod_uid,
                        data,
                        files,
                        file_updates,
                        was_existing,
                        err,
                    )

                    if progress_callback:
                        mod_name = (
                            data.get("name") if data else None
                        ) or f"Mod {identities[mod_uid].provider_mod_id}"
                        try:
                            progress_callback(completed_fetch, total_fetch, mod_name)
                        except Exception as pe:
                            logger.debug("Progress callback error: %s", pe)

        # 5. Sync GitHub mods
        if github_to_fetch and not (cancel_token and cancel_token.is_set()):
            github_svc = GitHubModService(db)
            stack.callback(github_svc.close)
            for mod_uid, _needs_meta, _force, was_existing, existing_files in github_to_fetch:
                if cancel_token and cancel_token.is_set():
                    logger.info("parse_and_fetch_mods cancelled by user")
                    break
                old_files = (
                    existing_files
                    if existing_files is not None
                    else [dict(r) for r in db.get_mod_files_all(game_domain, mod_uid)]
                )
                old_fids = {
                    str(r["file_id"])
                    for r in old_files
                    if r and "file_id" in r and r["file_id"] is not None
                }
                data, files, file_updates, err = github_svc.sync_mod(
                    game_domain, mod_uid, existing_meta=was_existing
                )
                completed_fetch += 1
                outcomes[mod_uid] = _persist_fetched_mod_result(
                    game_domain,
                    db,
                    mod_uid,
                    data,
                    files,
                    file_updates,
                    was_existing,
                    err,
                    existing_fids=old_fids,
                )
                if progress_callback:
                    mod_name = (
                        (data.get("name") if data else None)
                        or (was_existing.get("name") if was_existing else None)
                        or f"Mod {identities[mod_uid].provider_mod_id}"
                    )
                    try:
                        progress_callback(completed_fetch, total_fetch, mod_name)
                    except Exception as pe:
                        logger.debug("Progress callback error: %s", pe)

        # 6. Sync Thunderstore mods
        if thunderstore_to_fetch and not (cancel_token and cancel_token.is_set()):
            ts_svc = thunderstore_service.ThunderstoreModService(db)
            stack.callback(ts_svc.close)
            plugin = plugin_registry.find_plugin(game_domain)
            ts_community = getattr(plugin, "thunderstore_community", None)

            # Determine whether to use bulk package-listing-index or targeted per-package REST
            use_bulk = len(
                thunderstore_to_fetch
            ) >= thunderstore_service.THUNDERSTORE_BULK_SYNC_THRESHOLD and bool(ts_community)
            community_index: dict[str, dict[str, Any]] | None = None
            if use_bulk and ts_community:
                logger.info(
                    "Fetching Thunderstore community index for '%s' (%d mods)...",
                    ts_community,
                    len(thunderstore_to_fetch),
                )
                try:
                    community_index = ts_svc.fetch_community_package_index(ts_community)
                except (requests.RequestException, ValueError) as err:
                    logger.warning("Thunderstore community index check failed: %s", err)
                    outcomes.update(
                        (item[0], ModCheckStatus.FAILED) for item in thunderstore_to_fetch
                    )
                    return outcomes

            if community_index is not None:
                for (
                    mod_uid,
                    _needs_meta,
                    _force,
                    was_existing,
                    existing_files,
                ) in thunderstore_to_fetch:
                    if cancel_token and cancel_token.is_set():
                        logger.info("parse_and_fetch_mods cancelled by user")
                        break
                    old_files = (
                        existing_files
                        if existing_files is not None
                        else [dict(r) for r in db.get_mod_files_all(game_domain, mod_uid)]
                    )
                    old_fids = {
                        str(r["file_id"])
                        for r in old_files
                        if r and "file_id" in r and r["file_id"] is not None
                    }
                    package_key = str(identities[mod_uid].provider_mod_id).casefold()
                    if package_key in community_index:
                        listing = community_index[package_key]
                        data, files, file_updates, err = ts_svc.sync_mod_from_listing(
                            game_domain,
                            mod_uid,
                            listing,
                            existing_meta=was_existing,
                            community=ts_community,
                            persist_side_effects=False,
                        )
                    else:
                        data, files, file_updates, err = ts_svc.sync_mod(
                            game_domain,
                            mod_uid,
                            existing_meta=was_existing,
                            community=ts_community,
                            persist_side_effects=False,
                        )
                    completed_fetch += 1
                    outcomes[mod_uid] = _persist_fetched_mod_result(
                        game_domain,
                        db,
                        mod_uid,
                        data,
                        files,
                        file_updates,
                        was_existing,
                        err,
                        existing_fids=old_fids,
                    )
                    if progress_callback:
                        mod_name = (
                            (data.get("name") if data else None)
                            or (was_existing.get("name") if was_existing else None)
                            or f"Mod {identities[mod_uid].provider_mod_id}"
                        )
                        try:
                            progress_callback(completed_fetch, total_fetch, mod_name)
                        except Exception as pe:
                            logger.debug("Progress callback error: %s", pe)
            else:

                def _ts_worker(
                    item: tuple[
                        str, bool, bool, dict[str, Any] | None, list[dict[str, Any]] | None
                    ],
                ) -> (
                    tuple[
                        str,
                        dict[str, Any] | None,
                        list[dict[str, Any]] | None,
                        list[dict[str, Any]] | None,
                        dict[str, Any] | None,
                        set[str],
                        Exception | str | None,
                    ]
                    | None
                ):
                    if cancel_token and cancel_token.is_set():
                        return None
                    m_id, _n, _f, w_exist, ex_files = item
                    o_files = (
                        ex_files
                        if ex_files is not None
                        else [dict(r) for r in db.get_mod_files_all(game_domain, m_id)]
                    )
                    o_fids = {
                        str(r["file_id"])
                        for r in o_files
                        if r and "file_id" in r and r["file_id"] is not None
                    }
                    d, f, fu, e = ts_svc.sync_mod(
                        game_domain,
                        m_id,
                        existing_meta=w_exist,
                        community=ts_community,
                        persist_side_effects=False,
                    )
                    return m_id, d, f, fu, w_exist, o_fids, e

                with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
                    futures = [executor.submit(_ts_worker, item) for item in thunderstore_to_fetch]
                    for future in concurrent.futures.as_completed(futures):
                        if cancel_token and cancel_token.is_set():
                            logger.info("parse_and_fetch_mods cancelled by user")
                            for pending_future in futures:
                                pending_future.cancel()
                            break
                        worker_res = future.result()
                        if worker_res is None:
                            continue
                        (
                            mod_uid,
                            data,
                            files,
                            file_updates,
                            was_existing,
                            old_fids,
                            err,
                        ) = worker_res
                        completed_fetch += 1
                        outcomes[mod_uid] = _persist_fetched_mod_result(
                            game_domain,
                            db,
                            mod_uid,
                            data,
                            files,
                            file_updates,
                            was_existing,
                            err,
                            existing_fids=old_fids,
                        )
                        if progress_callback:
                            mod_name = (
                                (data.get("name") if data else None)
                                or (was_existing.get("name") if was_existing else None)
                                or f"Mod {identities[mod_uid].provider_mod_id}"
                            )
                            try:
                                progress_callback(completed_fetch, total_fetch, mod_name)
                            except Exception as pe:
                                logger.debug("Progress callback error: %s", pe)
        return outcomes
