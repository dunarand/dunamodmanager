"""Post-download task scheduler and automated action pipeline."""

import logging
import queue
import re
import tempfile
import threading
import weakref
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from dunamodmanager.core import metadata_limits
from dunamodmanager.core.archive import extract_archive, get_archive_file_list, read_archive_member
from dunamodmanager.core.config import config
from dunamodmanager.core.deployment_lock import hold_deployment_lock
from dunamodmanager.core.events import (
    DownloadCompleted,
    GamePluginsChanged,
    ModListUpdated,
    ModVersionSwitched,
    event_bus,
)
from dunamodmanager.core.fomod import parse_fomod
from dunamodmanager.core.models import ModStatus
from dunamodmanager.core.models.mod_identity import normalize_game_domain
from dunamodmanager.core.models.recipe import RecipeType, StagingRecipe
from dunamodmanager.core.parser import extract_mod_info, is_version_strictly_newer
from dunamodmanager.core.utils.strings import clean_title_for_grouping

logger = logging.getLogger(__name__)


class _SwitchRejectedError(ValueError):
    def __init__(self, reason: str, drift_reason: str = "") -> None:
        super().__init__(reason)
        self.drift_reason = drift_reason


def _extract_name_and_version(filename: str) -> tuple[str, str | None]:
    info = extract_mod_info(filename)
    if info:
        return info.get("name") or filename, info.get("raw_version")
    m = re.search(r"(?:v|ver|version)?\.?\s*(\d+(?:\.\d+)*[a-z]?)", filename, re.IGNORECASE)
    ver = m.group(1) if m else None
    base_name = re.sub(
        r"\.(zip|7z|rar|tar\.gz|tar\.xz|tar\.bz2|tar)$", "", filename, flags=re.IGNORECASE
    )
    base_name = re.sub(
        r"(?:[\s_\-]+|\b)(?:(?:v|ver|version)\.?\s*\d+(?:\.\d+)*[a-z]?|\d+\.\d+(?:\.\d+)*[a-z]?)\b",
        "",
        base_name,
        flags=re.IGNORECASE,
    )
    return base_name.strip(), ver


_scheduler_instance: "PostDownloadScheduler | None" = None
_scheduler_lock = threading.Lock()
_default_manager_factory: Callable[["PostDownloadScheduler"], Any] | None = None


def _create_fallback_manager(scheduler: "PostDownloadScheduler") -> Any:
    from dunamodmanager.core.manager import ModManager

    return ModManager(_post_download_scheduler=scheduler)


def register_default_manager_factory(
    factory: Callable[["PostDownloadScheduler"], Any],
) -> None:
    """Register the fallback manager factory used when no live manager is registered."""
    global _default_manager_factory
    with _scheduler_lock:
        _default_manager_factory = factory


def get_post_download_scheduler(
    manager: Any = None,
    *,
    manager_factory: Callable[["PostDownloadScheduler"], Any] | None = None,
) -> "PostDownloadScheduler":
    """Retrieve or create the process-wide PostDownloadScheduler singleton."""
    global _default_manager_factory, _scheduler_instance
    with _scheduler_lock:
        if manager_factory is not None:
            _default_manager_factory = manager_factory
        if _scheduler_instance is None or not _scheduler_instance._running:
            _scheduler_instance = PostDownloadScheduler(manager_factory=_default_manager_factory)
        elif manager_factory is not None:
            _scheduler_instance._manager_factory = manager_factory
        if manager is not None:
            _scheduler_instance.register_manager(manager)
        return _scheduler_instance


def reset_post_download_scheduler() -> None:
    """Reset the process-wide PostDownloadScheduler state without killing the thread."""
    with _scheduler_lock:
        if _scheduler_instance is not None and _scheduler_instance._running:
            _scheduler_instance.reset()


class PostDownloadScheduler:
    """
    Application-wide decoupled task scheduler for handling operations following
    download completion (e.g. automated version switching, integrity checks).
    Processes tasks sequentially in a background daemon thread.
    """

    def __init__(
        self,
        manager: Any = None,
        *,
        manager_factory: Callable[["PostDownloadScheduler"], Any] | None = None,
    ) -> None:
        self._manager = manager
        self._manager_factory = manager_factory
        self._registered_managers: weakref.WeakValueDictionary[int, Any] = (
            weakref.WeakValueDictionary()
        )
        self._manager_condition = threading.Condition()
        self._manager_users: dict[int, int] = {}
        self._processing_manager: ContextVar[Any] = ContextVar(
            "post_download_manager", default=None
        )
        self._queue: queue.Queue[tuple[DownloadCompleted, int, int] | None] = queue.Queue()
        self._game_generations: dict[str, int] = {}
        self._reset_generation: int = 0
        self._inflight_count: int = 0
        self._lock = threading.Lock()
        self._idle_event = threading.Event()
        self._idle_event.set()
        self._running = True

        # Subscribe to DownloadCompleted domain events
        self._unsub = event_bus.subscribe(DownloadCompleted, self.enqueue_download)
        self._plugins_unsub = event_bus.subscribe(GamePluginsChanged, self._on_game_plugins_changed)

        # Worker thread
        self._worker_thread = threading.Thread(
            target=self._worker_loop, name="PostDownloadScheduler", daemon=True
        )
        self._worker_thread.start()

    @property
    def manager(self) -> Any:
        manager = self._processing_manager.get()
        if manager is None:
            manager = self._manager
        if manager is None:
            raise RuntimeError("No manager bound to the post-download operation")
        return manager

    def register_manager(self, manager: Any) -> None:
        with self._manager_condition:
            self._registered_managers[id(manager)] = manager

    def release_manager(self, manager: Any) -> None:
        """Remove a closing manager and wait for operations already using it."""
        key = id(manager)
        with self._manager_condition:
            self._registered_managers.pop(key, None)
            self._manager_condition.wait_for(lambda: key not in self._manager_users)

    @contextmanager
    def _use_manager(self) -> Iterator[Any]:
        with self._manager_condition:
            manager = self._manager
            if manager is None:
                manager = next(iter(self._registered_managers.values()), None)
            key = id(manager)
            if manager is not None:
                self._manager_users[key] = self._manager_users.get(key, 0) + 1

        if manager is None:
            factory = self._manager_factory or _default_manager_factory or _create_fallback_manager
            with factory(self) as fallback:
                yield fallback
            return

        try:
            yield manager
        finally:
            with self._manager_condition:
                self._manager_users[key] -= 1
                if not self._manager_users[key]:
                    del self._manager_users[key]
                    self._manager_condition.notify_all()

    def cancel_game(self, game_domain: str) -> int:
        """Invalidate pending post-download work for a game and return its new generation."""
        normalized = normalize_game_domain(game_domain)
        with self._lock:
            next_gen = self._game_generations.get(normalized, 0) + 1
            self._game_generations[normalized] = next_gen
            return next_gen

    def _on_game_plugins_changed(self, event: GamePluginsChanged) -> None:
        if event.removed and event.domain_name:
            self.cancel_game(event.domain_name)

    def _is_game_stale(
        self,
        game_domain: str,
        expected_generation: int | None = None,
        *,
        expected_reset_generation: int | None = None,
    ) -> bool:
        from dunamodmanager.core.downloader import downloader
        from dunamodmanager.core.plugins.registry import plugin_registry

        normalized = normalize_game_domain(game_domain)
        if downloader.is_game_blocked(normalized) is True:
            return True
        plugin = plugin_registry.find_plugin(game_domain)
        if plugin is not None and not plugin.is_configured:
            return True
        with self._lock:
            if (
                expected_reset_generation is not None
                and self._reset_generation != expected_reset_generation
            ):
                return True
            current_gen = self._game_generations.get(normalized, 0)
        if expected_generation is not None and current_gen != expected_generation:
            return True
        if plugin is None and current_gen > 0:
            return True
        return False

    def enqueue_download(self, event: DownloadCompleted) -> None:
        """Enqueue a completed download event for post-processing."""
        with self._lock:
            if self._running:
                normalized = normalize_game_domain(event.game_domain)
                generation = self._game_generations.get(normalized, 0)
                self._inflight_count += 1
                self._idle_event.clear()
                self._queue.put((event, generation, self._reset_generation))

    def shutdown(self) -> None:
        """Gracefully stop the background worker thread."""
        global _scheduler_instance
        with self._lock:
            if not self._running:
                return
            self._running = False
            self._queue.put(None)
        for unsub in (self._unsub, self._plugins_unsub):
            try:
                unsub()
            except Exception as e:
                logger.debug("Failed to unsubscribe event bus handler: %s", e)
        with _scheduler_lock:
            if _scheduler_instance is self:
                _scheduler_instance = None

    def _worker_loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                self._queue.task_done()
                break
            event, expected_generation, expected_reset_gen = item

            try:
                self._process_event(
                    event,
                    expected_generation=expected_generation,
                    expected_reset_generation=expected_reset_gen,
                )
            except Exception as e:
                logger.error(
                    f"Error processing post-download event for mod {event.mod_uid}: {e}",
                    exc_info=True,
                )
            finally:
                with self._lock:
                    self._inflight_count = max(0, self._inflight_count - 1)
                    if self._inflight_count == 0:
                        self._idle_event.set()
                self._queue.task_done()

    def stop(self, timeout: float = 1.0) -> None:
        """Stop worker thread, unsubscribe from events, and wait for thread to join."""
        self.shutdown()
        if self._worker_thread is not threading.current_thread():
            self._worker_thread.join(timeout=timeout)

    def reset(self, timeout: float = 5.0) -> None:
        """Clear pending queue, cancelled-game state, and registered managers."""
        with self._lock:
            self._reset_generation += 1
            for domain in list(self._game_generations):
                self._game_generations[domain] += 1
            if self._running:
                while not self._queue.empty():
                    try:
                        drained = self._queue.get_nowait()
                    except queue.Empty:
                        break
                    if drained is not None:
                        self._inflight_count = max(0, self._inflight_count - 1)
                    self._queue.task_done()
                if self._inflight_count == 0:
                    self._idle_event.set()
        if self._worker_thread is not threading.current_thread():
            self._idle_event.wait(timeout=timeout)
        with self._lock:
            self._game_generations.clear()
        with self._manager_condition:
            self._manager = None
            self._registered_managers.clear()

    def _process_event(
        self,
        event: DownloadCompleted,
        *,
        expected_generation: int | None = None,
        expected_reset_generation: int | None = None,
    ) -> None:
        if self._is_game_stale(
            event.game_domain,
            expected_generation,
            expected_reset_generation=expected_reset_generation,
        ):
            logger.info(
                "Skipping post-download processing for %s in %s: game is blocked or removed.",
                event.mod_uid,
                event.game_domain,
            )
            return

        logger.debug(
            f"Processing post-download for mod {event.mod_uid} ({event.file_name}) "
            f"in {event.game_domain}"
        )

        # 1. Built-in: Automatic version switch on mod update
        self.handle_auto_version_switch(event, _expected_generation=expected_generation)

        if self._is_game_stale(event.game_domain, expected_generation):
            return

        # 2. Refetch requirements on update if configured
        if (
            not event.deferred_information
            and getattr(config, "refetch_requirements_on_update", False)
            and event.is_update
        ):
            try:
                with self._use_manager() as manager:
                    manager.fetch_and_store_mod_requirements(event.game_domain, event.mod_uid)
            except Exception as e:
                logger.debug(
                    "Failed to refetch requirements on update for %s: %s", event.mod_uid, e
                )

    def _find_candidate_mod_entry(
        self, game_domain: str, mod_uid: str, file_name: str
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]], str | None, str]:
        """Locate local mod entry, active file, and previous status for auto-switch."""
        local_mods = self.manager.get_local_mods(game_domain, mod_uids=[mod_uid])

        mod_entry = next(
            (
                m
                for m in local_mods
                if str(m.get("mod_uid")) == mod_uid
                and any(f.get("file_name") == file_name for f in m.get("files", []))
            ),
            None,
        )
        if not mod_entry:
            mod_entry = next((m for m in local_mods if str(m.get("mod_uid")) == mod_uid), None)

        if not mod_entry:
            logger.debug(
                "Auto-switch: Mod %s not found locally in %s, skipping.", mod_uid, game_domain
            )
            return None, local_mods, None, ""

        active_file = mod_entry.get("active_file_name") or mod_entry.get("active_file")

        # Fallback to files list if active_file wasn't set but multiple files exist
        if (not active_file or active_file == file_name) and mod_entry.get("files"):
            other_files = [
                f.get("file_name")
                for f in mod_entry.get("files", [])
                if f.get("file_name") and f.get("file_name") != file_name
            ]
            if other_files:
                active_file = other_files[0]

        if not active_file or active_file == file_name:
            title = mod_entry.get("title") or f"Mod {mod_uid}"
            logger.debug(
                "Auto-switch: Mod %s ('%s') has no differing previous file "
                "(active=%s, new=%s), skipping.",
                mod_uid,
                title,
                active_file,
                file_name,
            )
            return None, local_mods, None, ""

        active_file_info = next(
            (f for f in mod_entry.get("files", []) if f.get("file_name") == active_file),
            None,
        )
        prev_status = (
            (active_file_info.get("status") if active_file_info else None)
            or mod_entry.get("active_status")
            or mod_entry.get("status")
            or ModStatus.DOWNLOADED
        )

        title = mod_entry.get("title") or f"Mod {mod_uid}"
        from dunamodmanager.core.staging import get_mod_staging_dir

        staging_dir = get_mod_staging_dir(game_domain, mod_uid, title, file_name=active_file)
        if (staging_dir / ".dmm_manifest.json").exists() and prev_status != ModStatus.ACTIVE_TOOL:
            prev_status = ModStatus.ENABLED
        elif (staging_dir / ".dmm_staged").exists() and prev_status == ModStatus.DOWNLOADED:
            prev_status = ModStatus.DISABLED

        if ModStatus.ACTIVE_TOOL in str(prev_status):
            prev_status = ModStatus.ACTIVE_TOOL
        elif ModStatus.ENABLED in str(prev_status):
            prev_status = ModStatus.ENABLED
        elif ModStatus.DISABLED in str(prev_status) or ModStatus.STAGED in str(prev_status):
            prev_status = ModStatus.DISABLED
        else:
            prev_status = ModStatus.DOWNLOADED

        return mod_entry, local_mods, active_file, prev_status

    def _validate_version_update(
        self, game_domain: str, mod_uid: str, active_file: str, event: DownloadCompleted
    ) -> bool:
        """Validate whether event.file_name represents an update for active_file."""
        all_mod_files: list[dict[str, Any]] = []
        try:
            if hasattr(self.manager, "db") and hasattr(self.manager.db, "get_mod_files_all"):
                raw_files = self.manager.db.get_mod_files_all(game_domain, mod_uid)
                if raw_files and isinstance(raw_files, list):
                    all_mod_files = [dict(r) for r in raw_files if hasattr(r, "keys")]
        except Exception as e:
            logger.debug("Failed to fetch mod files metadata for mod %s: %s", mod_uid, e)

        new_fid = str(event.file_id) if event.file_id else None
        new_file_meta = None
        if new_fid and all_mod_files:
            new_file_meta = next(
                (f for f in all_mod_files if str(f.get("file_id")) == new_fid), None
            )

        # Category Check: Reject OPTIONAL (3) and MISCELLANEOUS (5) files
        if new_file_meta:
            cat_id = new_file_meta.get("category_id")
            cat_name = (new_file_meta.get("category_name") or "").upper()
            if cat_id in (3, 5) or cat_name in ("OPTIONAL", "MISCELLANEOUS"):
                logger.info(
                    "Auto-switch skipped for mod %s: '%s' is an %s file (category %s), "
                    "not a replacement for active main mod.",
                    mod_uid,
                    event.file_name,
                    cat_name or "optional/miscellaneous",
                    cat_id,
                )
                return False

        # Resolve active file's metadata and direct update chain
        active_fid = None
        try:
            if hasattr(self.manager, "db") and hasattr(self.manager.db, "get_connection"):
                with self.manager.db.get_connection() as conn:
                    cur = conn.execute(
                        "SELECT file_id FROM downloaded_archives "
                        "WHERE game_id = ? AND mod_uid = ? AND file_name = ? "
                        "AND COALESCE(status, 'Completed') = 'Completed'",
                        (game_domain, mod_uid, active_file),
                    )
                    row = cur.fetchone()
                    if row and row["file_id"]:
                        active_fid = str(row["file_id"])
        except Exception as e:
            logger.debug("Failed to lookup active archive file_id for %s: %s", active_file, e)

        active_file_meta = None
        if active_fid and all_mod_files:
            active_file_meta = next(
                (f for f in all_mod_files if str(f.get("file_id")) == active_fid), None
            )

        is_direct_update = False
        if active_fid and new_fid and hasattr(self.manager, "db"):
            try:
                latest_chain_fid = self.manager.db.get_latest_file_in_update_chain(
                    game_domain, mod_uid, active_fid
                )
                if latest_chain_fid and str(latest_chain_fid) == new_fid:
                    is_direct_update = True
            except Exception as e:
                logger.debug("Failed to query update chain: %s", e)

        # Resolve lineage names and versions
        act_name, act_ver = _extract_name_and_version(active_file)
        if active_file_meta:
            act_name = active_file_meta.get("name") or act_name
            act_ver = active_file_meta.get("version") or act_ver

        new_name, new_ver = _extract_name_and_version(event.file_name)
        if new_file_meta:
            new_name = new_file_meta.get("name") or new_name
            new_ver = new_file_meta.get("version") or new_ver

        # Safeguard against mods with multiple main files (variants)
        main_online_files = [
            f
            for f in all_mod_files
            if f.get("category_id") == 1 or (f.get("category_name") or "").upper() == "MAIN"
        ]

        if not is_direct_update and len(main_online_files) > 1:
            clean_act = clean_title_for_grouping(act_name)
            clean_new = clean_title_for_grouping(new_name)
            if clean_act != clean_new:
                logger.info(
                    "Auto-switch skipped for mod %s: multiple main files exist and "
                    "downloaded variant '%s' does not match active '%s'.",
                    mod_uid,
                    new_name,
                    act_name,
                )
                return False

        # General variant affinity check when both filenames have identifiable names
        if not is_direct_update and act_name and new_name:
            clean_act = clean_title_for_grouping(act_name)
            clean_new = clean_title_for_grouping(new_name)
            if clean_act != clean_new and clean_act not in clean_new and clean_new not in clean_act:
                # Sole main file mod with 0 options (sole lineage replacement)
                has_non_old_options = any(
                    f.get("category_id") in (2, 3, 5)
                    or (f.get("category_name") or "").upper()
                    in ("OPTIONAL", "UPDATE", "MISCELLANEOUS")
                    for f in all_mod_files
                    if f.get("category_id") not in (4, 6, 7)
                    and (f.get("category_name") or "").upper()
                    not in ("OLD_VERSION", "ARCHIVED", "DELETED")
                )
                act_cat = active_file_meta.get("category_id") if active_file_meta else None
                act_cat_name = (
                    (active_file_meta.get("category_name") or "").upper()
                    if active_file_meta
                    else ""
                )
                is_main_or_old = act_cat in (1, 4, 7) or act_cat_name in (
                    "MAIN",
                    "OLD_VERSION",
                    "ARCHIVED",
                )
                if not (len(main_online_files) == 1 and not has_non_old_options and is_main_or_old):
                    logger.info(
                        "Auto-switch skipped for mod %s: downloaded file '%s' "
                        "does not match lineage of active file '%s'.",
                        mod_uid,
                        new_name,
                        act_name,
                    )
                    return False
        # Version verification: candidate must be strictly newer than active
        if not is_direct_update and act_ver and new_ver:
            if not is_version_strictly_newer(new_ver, act_ver):
                logger.info(
                    "Auto-switch skipped for mod %s: new version '%s' "
                    "is not newer than active version '%s'.",
                    mod_uid,
                    new_ver,
                    act_ver,
                )
                return False

        return True

    def _prepare_candidate(
        self,
        game_domain: str,
        mod_uid: str,
        title: str,
        file_name: str,
        local_mods: list[dict[str, Any]],
        archive_path: Path | None,
    ) -> tuple[bool, str]:
        profile = self.manager.get_active_profile(game_domain)
        if isinstance(profile, dict):
            profile_id = profile.get("profile_id", "")
        elif isinstance(profile, str):
            profile_id = profile
        else:
            profile_id = getattr(profile, "profile_id", "") or ""

        recipe = self.manager.resolve_staging_recipe(
            game_domain, mod_uid, profile_id=profile_id, title=title, file_name=file_name
        )
        if not isinstance(recipe, StagingRecipe):
            recipe = None

        drift_note = ""
        has_drift = False
        if recipe:
            path = (
                archive_path or self.manager.config.get_game_download_dir(game_domain) / file_name
            )
            members = []
            fomod = None
            if isinstance(path, Path) and path.is_file():
                members = get_archive_file_list(path)
                with tempfile.TemporaryDirectory(prefix="dmm_candidate_") as tmp:
                    candidate = Path(tmp)
                    if not members:
                        extract_archive(path, candidate)
                        members = [
                            p.relative_to(candidate).as_posix()
                            for p in candidate.rglob("*")
                            if p.is_file()
                        ]
                        fomod = parse_fomod(candidate)
                    else:
                        xml = next(
                            (
                                f
                                for f in members
                                if ("/" + f.replace("\\", "/").lower()).endswith(
                                    "/fomod/moduleconfig.xml"
                                )
                            ),
                            None,
                        )
                        if xml:
                            config_path = candidate / "fomod" / "ModuleConfig.xml"
                            config_path.parent.mkdir()
                            config_path.write_bytes(
                                read_archive_member(
                                    path, xml, max_bytes=metadata_limits.MAX_FOMOD_CONFIG_BYTES
                                )
                            )
                            fomod = parse_fomod(candidate)
            try:
                drift = self.manager.staging_recipe_service.evaluate_recipe_drift(
                    recipe, members, fomod
                )
            except Exception as err:
                reason = f"Recipe drift evaluation failed: {err}"
                raise _SwitchRejectedError(reason, drift_reason=reason) from err
            has_drift, drift_note = drift.has_drift, drift.drift_reason
            if not drift.is_applicable:
                raise _SwitchRejectedError(
                    f"Recipe review required: {drift_note}", drift_reason=drift_note
                )

        dep_policy = config.dependency_check_on_deploy.lower()
        if dep_policy != "off":
            try:
                context = (
                    local_mods
                    if any(str(m.get("mod_uid")) != mod_uid for m in local_mods)
                    else None
                )
                statuses = self.manager.get_dependency_status(
                    game_domain, mod_uid, local_mods=context
                )
                missing = next((s for s in statuses if s.get("status") == "missing"), None)
            except Exception:
                if dep_policy == "strict":
                    raise
                logger.warning("Could not check dependencies for %s", title, exc_info=True)
            else:
                if missing:
                    name = missing.get("req_mod_name") or f"Mod {missing.get('req_mod_uid')}"
                    if dep_policy == "strict":
                        raise _SwitchRejectedError(f"Missing required dependency: {name}")
                    logger.warning("Auto-switch for %s has a missing dependency: %s", title, name)

        self.manager.stage_mod(game_domain, mod_uid, title, file_name)
        issues = self.manager.get_mod_issues(game_domain, mod_uid, title)
        if issues.get("is_fomod") and not (
            recipe and recipe.recipe_type in (RecipeType.FOMOD, RecipeType.HYBRID)
        ):
            raise _SwitchRejectedError("FOMOD installer choices required")
        if issues.get("nested_archives") and not (
            recipe and (recipe.root_subfolder or recipe.excluded_patterns)
        ):
            raise _SwitchRejectedError("Manual variant choices required")
        if not issues.get("has_deployable_files", True):
            raise _SwitchRejectedError("No deployable mod files found")
        return has_drift, drift_note

    def _execute_version_switch(
        self,
        game_domain: str,
        mod_uid: str,
        title: str,
        active_file: str,
        new_file: str,
        prev_status: str,
        local_mods: list[dict[str, Any]],
        archive_path: Path | None = None,
    ) -> bool:
        success = False
        status = ModStatus.DOWNLOADED
        has_drift = False
        drift_reason = ""
        try:
            with self.manager.mod_service.lifecycle_transaction(game_domain, mod_uid):
                if prev_status != ModStatus.DOWNLOADED:
                    has_drift, drift_reason = self._prepare_candidate(
                        game_domain, mod_uid, title, new_file, local_mods, archive_path
                    )
                result = self.manager.set_active_version(
                    game_domain,
                    mod_uid,
                    title,
                    new_file,
                    previous_status=prev_status,
                    previous_file=active_file,
                )
                new_status = result.get("status", ModStatus.DOWNLOADED)
                if (
                    prev_status in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL)
                    and new_status != prev_status
                ):
                    self.manager.enable_mod(game_domain, mod_uid, title, new_file)
                    new_status = prev_status
        except _SwitchRejectedError as err:
            reason = str(err)
            if err.drift_reason:
                has_drift, drift_reason = True, err.drift_reason
        except Exception as err:
            logger.exception("Failed to switch active version for %s", title)
            reason = f"Version switch error: {err}"
        else:
            status = new_status
            success = True
            reason = "Auto-switched to newly downloaded version"
        event_bus.publish(
            ModVersionSwitched(
                game_id=game_domain,
                mod_uid=mod_uid,
                title=title,
                new_file_name=new_file,
                previous_file_name=active_file,
                status=status,
                success=success,
                reason=reason,
                recipe_drift=has_drift,
                drift_reason=drift_reason,
            )
        )
        if success:
            event_bus.publish(ModListUpdated(game_id=game_domain))
        return success

    def handle_auto_version_switch(
        self, event: DownloadCompleted, *, _expected_generation: int | None = None
    ) -> bool:
        """
        Evaluates and executes an automatic version switch on update if enabled.
        Enforces directory structure verification and dependency analysis.
        Returns True if the version was successfully switched, False otherwise.
        """
        if not getattr(config, "auto_switch_version_on_update", False):
            logger.debug("Auto-switch skipped: feature disabled in config.")
            return False

        if _expected_generation is None:
            normalized = normalize_game_domain(event.game_domain)
            with self._lock:
                _expected_generation = self._game_generations.get(normalized, 0)

        if self._is_game_stale(event.game_domain, _expected_generation):
            logger.info(
                "Auto-switch skipped for %s in %s: game is blocked or removed.",
                event.mod_uid,
                event.game_domain,
            )
            return False

        with self._use_manager() as manager:
            token = self._processing_manager.set(manager)
            try:
                with hold_deployment_lock(event.game_domain, manager=manager, db=manager.db):
                    if self._is_game_stale(event.game_domain, _expected_generation):
                        logger.info(
                            "Auto-switch skipped for %s in %s: game is blocked or removed.",
                            event.mod_uid,
                            event.game_domain,
                        )
                        return False
                    return self._handle_update_locked(event)
            finally:
                self._processing_manager.reset(token)

    def _handle_update_locked(self, event: DownloadCompleted) -> bool:
        game_domain = event.game_domain
        mod_uid = str(event.mod_uid)

        mod_entry, local_mods, active_file, prev_status = self._find_candidate_mod_entry(
            game_domain, mod_uid, event.file_name
        )
        if not mod_entry or not active_file:
            return False

        title = mod_entry.get("title") or event.title or f"Mod {mod_uid}"

        # Path traversal guard for file name
        clean_file_name = Path(event.file_name).name
        if not clean_file_name or clean_file_name != event.file_name:
            logger.warning(
                "Auto-switch rejected unsafe file name '%s' for mod %s",
                event.file_name,
                mod_uid,
            )
            return False

        # Validate whether event.file_name is a legitimate version update
        if not self._validate_version_update(game_domain, mod_uid, active_file, event):
            return False

        logger.info(
            "Auto-switch evaluating update for '%s' (%s): %s (%s) -> %s",
            title,
            mod_uid,
            active_file,
            prev_status,
            event.file_name,
        )

        return self._execute_version_switch(
            game_domain,
            mod_uid,
            title,
            active_file,
            event.file_name,
            prev_status,
            local_mods,
            archive_path=event.file_path,
        )
