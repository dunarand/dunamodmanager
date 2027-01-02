from __future__ import annotations

import logging
import re
import subprocess
import threading
from collections.abc import Callable, Sequence
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from dunamodmanager.core.api.auth import (
    clear_oauth_tokens,
    delete_api_key,
    delete_github_token,
    get_api_key,
    get_github_token,
    get_oauth_tokens,
    set_api_key,
    set_github_token,
    set_oauth_tokens,
)
from dunamodmanager.core.config import config
from dunamodmanager.core.db import DatabaseManager
from dunamodmanager.core.deployment_lock import hold_deployment_lock
from dunamodmanager.core.events import GamePluginsChanged, event_bus
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models import ModIdentity, ModSourceType, ProviderModReference
from dunamodmanager.core.models.enums import (
    ToolDeploymentStrategy,
    ToolRunnerType,
    is_mod_dict_enabled,
)
from dunamodmanager.core.models.game_logs import LogTimeWindow
from dunamodmanager.core.parser import (
    extract_mod_info,  # noqa: F401
    get_game_domain,
)
from dunamodmanager.core.plugins.registry import plugin_registry

if TYPE_CHECKING:
    from dunamodmanager.core.models.game_logs import DiagnosticSessionReport
    from dunamodmanager.core.models.recipe import RecipeDriftResult, StagingRecipe
    from dunamodmanager.core.models.tool import Tool
    from dunamodmanager.core.models.tool_config import PreconfiguredTool
    from dunamodmanager.core.plugins.models import LaunchResult
    from dunamodmanager.core.services import (
        ActivityService,
        BatchResult,
        ConflictService,
        DependencyService,
        DeployOrderService,
        DmmReleaseInfo,
        DmmUpdateResult,
        DmmUpdateService,
        GameLauncherService,
        GitHubModService,
        GitHubRepoSummary,
        LocalModScanner,
        LogDiagnosticService,
        ModService,
        NexusService,
        NxmService,
        OffsiteModService,
        ProfileService,
        RepairService,
        StagingRecipeService,
        ThunderstoreModService,
        ThunderstorePackageSummary,
        ToolDiscoveryService,
        ToolRunnerService,
        UpdateService,
    )
    from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine
    from dunamodmanager.core.services.bethesda.models import (
        BethesdaLoadOrderState,
        LoadOrderDependencyConfirmation,
    )
    from dunamodmanager.core.services.game_removal import GameRemovalOptions
    from dunamodmanager.core.services.post_download_service import PostDownloadScheduler
    from dunamodmanager.core.services.provider_identity_service import ProviderIdentityService
    from dunamodmanager.core.services.staging_recipe_service import RecipeChangeResult
    from dunamodmanager.core.verifier import GameScanReport

logger = logging.getLogger(__name__)


def __getattr__(name: str) -> Any:
    if name == "NexusAPIClient":
        from dunamodmanager.core.api.client import NexusAPIClient

        return NexusAPIClient
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class ModManager:
    """
    High-level manager handling DB queries, file operations, and API calls.
    Decouples backend logic from the GUI.
    """

    def __init__(
        self,
        db: DatabaseManager | None = None,
        *,
        own_nexus_client: bool = False,
        defer_nexus_download_info: bool = False,
        _post_download_scheduler: PostDownloadScheduler | None = None,
    ) -> None:
        """Create a manager, sharing the default Nexus client unless requested otherwise."""
        self._close_lock = threading.Lock()
        self._service_lock = threading.RLock()
        self._closed = False
        self._defer_nexus_download_info = defer_nexus_download_info
        self._owned_fetch_queue = None
        self._fetch_queue_stopping = False
        self._fetch_queue_lock = threading.Lock()
        self._vanilla_dirs_cache: dict[str, set[str]] = {}
        self._api = None
        if own_nexus_client:
            client_cls = globals().get("NexusAPIClient")
            if client_cls is None:
                from dunamodmanager.core.api.client import NexusAPIClient

                client_cls = NexusAPIClient

            self._owned_nexus_client = client_cls()
        else:
            self._owned_nexus_client = None
        self._config = None
        self._owns_db = db is None
        self._db = db if db is not None else DatabaseManager(self.config.db_path)
        self._tool_runner_service: ToolRunnerService | None = None
        self._launcher_service: GameLauncherService | None = None
        self._nexus_service: NexusService | None = None
        self._local_mod_scanner: LocalModScanner | None = None
        self._nxm_service: NxmService | None = None
        self._mod_service: ModService | None = None
        self._dependency_service: DependencyService | None = None
        self._profile_service: ProfileService | None = None
        self._update_service: UpdateService | None = None
        self._repair_service: RepairService | None = None
        self._activity_service: ActivityService | None = None
        self._log_diagnostic_service: LogDiagnosticService | None = None
        self._tool_discovery_service: ToolDiscoveryService | None = None
        self._offsite_service: OffsiteModService | None = None
        self._github_service: GitHubModService | None = None
        self._thunderstore_service: ThunderstoreModService | None = None
        self._deploy_order_service: DeployOrderService | None = None
        self._conflict_service: ConflictService | None = None
        self._staging_recipe_service: StagingRecipeService | None = None
        self._archive_transform_service: ArchiveTransformEngine | None = None
        self._dmm_update_service: DmmUpdateService | None = None
        self._post_download_scheduler: PostDownloadScheduler | None = _post_download_scheduler

    def _get_or_create_service(self, attr: str, factory: Callable[[], Any]) -> Any:
        existing = getattr(self, attr)
        if existing is not None:
            return existing
        with self._service_lock:
            existing = getattr(self, attr)
            if existing is None:
                existing = factory()
                setattr(self, attr, existing)
            return existing

    @property
    def tool_runner_service(self) -> ToolRunnerService:
        def _build() -> ToolRunnerService:
            from dunamodmanager.core.services.tool_runner_service import ToolRunnerService

            return ToolRunnerService()

        return self._get_or_create_service("_tool_runner_service", _build)

    @tool_runner_service.setter
    def tool_runner_service(self, value: ToolRunnerService) -> None:
        self._tool_runner_service = value

    @property
    def launcher_service(self) -> GameLauncherService:
        def _build() -> GameLauncherService:
            from dunamodmanager.core.services.game_launcher_service import GameLauncherService

            return GameLauncherService(db=self._db, tool_runner=self.tool_runner_service)

        return self._get_or_create_service("_launcher_service", _build)

    @launcher_service.setter
    def launcher_service(self, value: GameLauncherService) -> None:
        self._launcher_service = value

    @property
    def nexus_service(self) -> NexusService:
        def _build() -> NexusService:
            from dunamodmanager.core.services.nexus_service import NexusService

            return NexusService(self.db, lambda: self.nexus_client)

        return self._get_or_create_service("_nexus_service", _build)

    @nexus_service.setter
    def nexus_service(self, value: NexusService) -> None:
        self._nexus_service = value

    @property
    def local_mod_scanner(self) -> LocalModScanner:
        def _build() -> LocalModScanner:
            from dunamodmanager.core.services.local_mod_scanner import LocalModScanner

            return LocalModScanner(self._db, manager=self)

        return self._get_or_create_service("_local_mod_scanner", _build)

    @local_mod_scanner.setter
    def local_mod_scanner(self, value: LocalModScanner) -> None:
        self._local_mod_scanner = value

    @property
    def nxm_service(self) -> NxmService:
        def _build() -> NxmService:
            from dunamodmanager.core.services.nxm_service import NxmService

            return NxmService(
                self._db,
                manager=self,
                fetch_requirements_fn=self.fetch_and_store_mod_requirements,
            )

        return self._get_or_create_service("_nxm_service", _build)

    @nxm_service.setter
    def nxm_service(self, value: NxmService) -> None:
        self._nxm_service = value

    @property
    def mod_service(self) -> ModService:
        def _build() -> ModService:
            from dunamodmanager.core.services.mod_service import ModService

            return ModService(self._db, manager=self, get_local_mods_fn=self.get_local_mods)

        return self._get_or_create_service("_mod_service", _build)

    @mod_service.setter
    def mod_service(self, value: ModService) -> None:
        self._mod_service = value

    @property
    def dependency_service(self) -> DependencyService:
        def _build() -> DependencyService:
            from dunamodmanager.core.services.dependency import DependencyService

            return DependencyService(
                self._db,
                self.api,
                manager=self,
                get_local_mods_fn=self.get_local_mods,
            )

        return self._get_or_create_service("_dependency_service", _build)

    @dependency_service.setter
    def dependency_service(self, value: DependencyService) -> None:
        self._dependency_service = value

    @property
    def profile_service(self) -> ProfileService:
        def _build() -> ProfileService:
            from dunamodmanager.core.services.profile_service import ProfileService

            return ProfileService(self._db, manager=self)

        return self._get_or_create_service("_profile_service", _build)

    @profile_service.setter
    def profile_service(self, value: ProfileService) -> None:
        self._profile_service = value

    @property
    def update_service(self) -> UpdateService:
        def _build() -> UpdateService:
            from dunamodmanager.core.services.update_service import UpdateService

            return UpdateService(self._db, self.api)

        return self._get_or_create_service("_update_service", _build)

    @update_service.setter
    def update_service(self, value: UpdateService) -> None:
        self._update_service = value

    @property
    def repair_service(self) -> RepairService:
        def _build() -> RepairService:
            from dunamodmanager.core.services.repair_service import RepairService

            return RepairService(self._db, manager=self, get_local_mods_fn=self.get_local_mods)

        return self._get_or_create_service("_repair_service", _build)

    @repair_service.setter
    def repair_service(self, value: RepairService) -> None:
        self._repair_service = value

    @property
    def activity_service(self) -> ActivityService:
        def _build() -> ActivityService:
            from dunamodmanager.core.services.activity_service import ActivityService

            return ActivityService(self._db)

        return self._get_or_create_service("_activity_service", _build)

    @activity_service.setter
    def activity_service(self, value: ActivityService) -> None:
        self._activity_service = value

    @property
    def log_diagnostic_service(self) -> LogDiagnosticService:
        def _build() -> LogDiagnosticService:
            from dunamodmanager.core.services.logging import LogDiagnosticService

            return LogDiagnosticService()

        return self._get_or_create_service("_log_diagnostic_service", _build)

    @log_diagnostic_service.setter
    def log_diagnostic_service(self, value: LogDiagnosticService) -> None:
        self._log_diagnostic_service = value

    @property
    def tool_discovery_service(self) -> ToolDiscoveryService:
        def _build() -> ToolDiscoveryService:
            from dunamodmanager.core.services.tool_discovery_service import ToolDiscoveryService

            return ToolDiscoveryService(db=self._db)

        return self._get_or_create_service("_tool_discovery_service", _build)

    @tool_discovery_service.setter
    def tool_discovery_service(self, value: ToolDiscoveryService) -> None:
        self._tool_discovery_service = value

    @property
    def offsite_service(self) -> OffsiteModService:
        def _build() -> OffsiteModService:
            from dunamodmanager.core.services.offsite_service import OffsiteModService

            return OffsiteModService(self._db, manager=self)

        return self._get_or_create_service("_offsite_service", _build)

    @offsite_service.setter
    def offsite_service(self, value: OffsiteModService) -> None:
        self._offsite_service = value

    @property
    def github_service(self) -> GitHubModService:
        def _build() -> GitHubModService:
            from dunamodmanager.core.services.github_service import GitHubModService

            return GitHubModService(self._db, manager=self)

        return self._get_or_create_service("_github_service", _build)

    @github_service.setter
    def github_service(self, value: GitHubModService) -> None:
        self._github_service = value

    @property
    def thunderstore_service(self) -> ThunderstoreModService:
        def _build() -> ThunderstoreModService:
            from dunamodmanager.core.services.thunderstore_service import (
                ThunderstoreModService,
            )

            return ThunderstoreModService(self._db, manager=self)

        return self._get_or_create_service("_thunderstore_service", _build)

    @thunderstore_service.setter
    def thunderstore_service(self, value: ThunderstoreModService) -> None:
        self._thunderstore_service = value

    @property
    def deploy_order_service(self) -> DeployOrderService:
        def _build() -> DeployOrderService:
            from dunamodmanager.core.services.deploy_order_service import DeployOrderService

            return DeployOrderService(self._db, manager=self)

        return self._get_or_create_service("_deploy_order_service", _build)

    @deploy_order_service.setter
    def deploy_order_service(self, value: DeployOrderService) -> None:
        self._deploy_order_service = value

    @property
    def conflict_service(self) -> ConflictService:
        def _build() -> ConflictService:
            from dunamodmanager.core.services.conflict_service import ConflictService

            return ConflictService(self._db, manager=self)

        return self._get_or_create_service("_conflict_service", _build)

    @conflict_service.setter
    def conflict_service(self, value: ConflictService) -> None:
        self._conflict_service = value

    @property
    def staging_recipe_service(self) -> StagingRecipeService:
        def _build() -> StagingRecipeService:
            from dunamodmanager.core.services.staging_recipe_service import StagingRecipeService

            return StagingRecipeService(self._db, manager=self)

        return self._get_or_create_service("_staging_recipe_service", _build)

    @staging_recipe_service.setter
    def staging_recipe_service(self, value: StagingRecipeService) -> None:
        self._staging_recipe_service = value

    @property
    def archive_transform_service(self) -> ArchiveTransformEngine:
        def _build() -> ArchiveTransformEngine:
            from dunamodmanager.core.services.archive_transform_service import (
                ArchiveTransformEngine,
            )

            return ArchiveTransformEngine(self._db)

        return self._get_or_create_service("_archive_transform_service", _build)

    @archive_transform_service.setter
    def archive_transform_service(self, value: ArchiveTransformEngine) -> None:
        self._archive_transform_service = value

    @property
    def dmm_update_service(self) -> DmmUpdateService:
        def _build() -> DmmUpdateService:
            from dunamodmanager.core.services.dmm_update_service import DmmUpdateService

            return DmmUpdateService()

        return self._get_or_create_service("_dmm_update_service", _build)

    @dmm_update_service.setter
    def dmm_update_service(self, value: DmmUpdateService) -> None:
        self._dmm_update_service = value

    @property
    def active_post_download_scheduler(self) -> PostDownloadScheduler | None:
        """Return the post-download scheduler only if it has already been initialized."""
        return self._post_download_scheduler

    @property
    def post_download_scheduler(self) -> PostDownloadScheduler:
        def _build() -> PostDownloadScheduler:
            from dunamodmanager.core.services.post_download_service import (
                get_post_download_scheduler,
            )

            return get_post_download_scheduler(self)

        return self._get_or_create_service("_post_download_scheduler", _build)

    @post_download_scheduler.setter
    def post_download_scheduler(self, value: PostDownloadScheduler) -> None:
        self._post_download_scheduler = value

    def __enter__(self) -> ModManager:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def close(self) -> None:
        """Drain manager work and close the resources this instance created."""
        with self._close_lock:
            if self._closed:
                return
            with self._fetch_queue_lock:
                self._fetch_queue_stopping = True
                queue = self._owned_fetch_queue
            if queue is not None and not queue.close():
                raise RuntimeError("Nexus download fetch queue did not close safely")
            with self._fetch_queue_lock:
                self._closed = True

        with ExitStack() as cleanup:
            if self._owns_db:
                cleanup.callback(self._db.close)
            if self._owned_nexus_client is not None:
                cleanup.callback(self._owned_nexus_client.close)
            for service in (
                self._github_service,
                self._thunderstore_service,
                self._conflict_service,
                self._tool_runner_service,
                self._launcher_service,
                self._nxm_service,
            ):
                if service is not None:
                    cleanup.callback(service.close)
            if self._post_download_scheduler is not None:
                self._post_download_scheduler.release_manager(self)

    @property
    def api(self) -> Any:
        if hasattr(self, "_api") and self._api is not None:
            return self._api
        if owned_client := getattr(self, "_owned_nexus_client", None):
            return owned_client
        from dunamodmanager.core import api

        return api.nexus_client

    @property
    def nexus_fetch_queue(self) -> Any:
        """Memory-only lookup of the application's explicitly enabled queue."""
        from dunamodmanager.core.services.nexus_download_fetch import find_nexus_fetch_queue

        return find_nexus_fetch_queue(self)

    def _enable_nexus_fetch_queue_locked(self) -> Any:
        from dunamodmanager.core.services.nexus_download_fetch import enable_nexus_fetch_queue

        if self._fetch_queue_stopping or self._closed:
            raise RuntimeError("Nexus fetch owner is shutting down")
        return enable_nexus_fetch_queue(self)

    def enable_nexus_fetch_queue(self) -> Any:
        """Restore the deferred service from a background owner task."""
        with self._fetch_queue_lock:
            return self._enable_nexus_fetch_queue_locked()

    def configure_nexus_fetch_queue(self) -> None:
        """Apply preferences off-main, retaining any manually held work."""
        with self._fetch_queue_lock:
            if self._fetch_queue_stopping or self._closed:
                return
            queue = self.nexus_fetch_queue
            if queue is None:
                journal = self.config.state.get_runtime_section("nexus_download_fetch_queue")
                if self.config.nexus_download_fetch_queue_enabled or (
                    journal and (journal.get("intents") or journal.get("paused"))
                ):
                    queue = self._enable_nexus_fetch_queue_locked()
        if queue is not None:
            queue.configure()

    def stop_nexus_fetch_queue(self) -> bool:
        """Prevent replacement service creation during application teardown."""
        with self._fetch_queue_lock:
            self._fetch_queue_stopping = True
            queue = self._owned_fetch_queue
        return queue is None or queue.close()

    @api.setter
    def api(self, val: Any) -> None:
        from dunamodmanager.core.services.nexus_download_fetch import replace_nexus_fetch_client

        replace_nexus_fetch_client(self, val)
        client = self.api
        if self._dependency_service is not None:
            self._dependency_service.api = client
        if self._update_service is not None:
            self._update_service.api = client

    @property
    def nexus_client(self) -> Any:
        return self.api

    @nexus_client.setter
    def nexus_client(self, val: Any) -> None:
        self.api = val

    @property
    def db(self) -> DatabaseManager:
        return self._db

    @db.setter
    def db(self, val: DatabaseManager) -> None:
        previous = getattr(self, "_db", None)
        if previous is val:
            return
        if self.nexus_fetch_queue is not None:
            raise ValueError("Close the Nexus fetch owner before replacing its database")
        owned_previous = getattr(self, "_owns_db", False)
        self._owns_db = False
        self._db = val
        for attr in (
            "_launcher_service",
            "_nexus_service",
            "_local_mod_scanner",
            "_nxm_service",
            "_mod_service",
            "_dependency_service",
            "_profile_service",
            "_update_service",
            "_repair_service",
            "_activity_service",
            "_offsite_service",
            "_github_service",
            "_thunderstore_service",
            "_conflict_service",
            "_staging_recipe_service",
            "_tool_discovery_service",
        ):
            service = getattr(self, attr, None)
            if service is not None:
                service.db = val
        if self._deploy_order_service is not None:
            self._deploy_order_service._db = val
            self._deploy_order_service.clear_orderable_cache()
        if self._archive_transform_service is not None:
            self._archive_transform_service.db = val
        if owned_previous and previous is not None:
            previous.close()

    @property
    def config(self) -> Any:
        if hasattr(self, "_config") and self._config is not None:
            return self._config
        return config

    @config.setter
    def config(self, val: Any) -> None:
        if self.nexus_fetch_queue is not None and val is not self.config:
            raise ValueError("Close the Nexus fetch owner before replacing its configuration")
        self._config = val

    def extract_mod_info(self, *args: Any, **kwargs: Any) -> Any:
        return extract_mod_info(*args, **kwargs)

    def get_known_games(self) -> list[str]:
        """Returns sorted list of display names for all managed games."""
        display_names: set[str] = set()

        for p in plugin_registry.get_configured_plugins():
            if p.is_configured:
                if p.display_name:
                    display_names.add(p.display_name)
                elif p.game_id:
                    display_names.add(p.game_id)

        for raw_id in self.db.get_known_games():
            plugin = plugin_registry.find_plugin(raw_id)
            if plugin and plugin.deployment_root is not None:
                display_names.add(plugin.display_name or plugin.game_id or raw_id)

        return sorted(list(display_names))

    def remove_game(self, domain: str, options: GameRemovalOptions) -> bool:
        """Remove the game's configuration and selected mod data."""
        from dunamodmanager.core.downloader import downloader
        from dunamodmanager.core.services.game_removal import remove_game

        plugin = plugin_registry.find_plugin(domain)
        canonical_domain = plugin.domain_name if plugin else domain

        def _cleanup_after_removal() -> None:
            downloader.purge_game_jobs(canonical_domain)
            if self._post_download_scheduler is not None:
                self._post_download_scheduler.cancel_game(canonical_domain)
            if options.staging or options.deployed or options.prune_database:
                if self._conflict_service is not None:
                    self._conflict_service.clear_cache(clear_manifests=True)
                if self._deploy_order_service is not None:
                    self._deploy_order_service.clear_orderable_cache()
            if options.prune_database:
                from dunamodmanager.core.cache.memory_cache import memory_cache

                memory_cache.clear()
            cache_keys = {k for k in (canonical_domain, domain) if k}
            if plugin is not None:
                cache_keys.update(k for k in (plugin.game_id, plugin.display_name) if k)
            caches = [self._vanilla_dirs_cache]
            if self._mod_service is not None:
                caches.append(self._mod_service._vanilla_dirs_cache)
                caches.append(self._mod_service.inspector_service._vanilla_dirs_cache)
            for cache in caches:
                for key in cache_keys:
                    cache.pop(key, None)
            if self._log_diagnostic_service is not None:
                for key in cache_keys:
                    self._log_diagnostic_service.invalidate_cache(key)

        if options.downloads or options.staging or options.deployed or options.prune_database:
            with downloader.block_game_downloads(canonical_domain):
                cleanup_complete = remove_game(
                    plugin_registry,
                    self.config,
                    self.db,
                    domain,
                    options,
                    publish_event=False,
                )
                _cleanup_after_removal()
        else:
            cleanup_complete = remove_game(
                plugin_registry,
                self.config,
                self.db,
                domain,
                options,
                publish_event=False,
            )
            _cleanup_after_removal()

        event_bus.publish(GamePluginsChanged(domain_name=canonical_domain, removed=True))
        return cleanup_complete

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
        if self._defer_nexus_download_info:
            self.configure_nexus_fetch_queue()
        return self.nxm_service.handle_nxm_url(
            nxm_url,
            on_progress=on_progress,
            on_complete=on_complete,
            on_error=on_error,
            on_queued=on_queued,
        )

    def get_local_mods(
        self,
        game_name: str,
        mod_uids: list[str] | None = None,
        target_ids: list[str] | set[str] | None = None,
        profile_id: str | None = None,
        draft_states: dict[str, str] | None = None,
        *,
        staging_index: Any | None = None,
    ) -> list[dict[str, Any]]:
        """Parses the local download directory, matches with the database,

        and returns a list of dictionaries representing installed mods.
        If profile_id is specified and differs from the active profile,
        the mod statuses are projected from that profile's saved state.
        """
        if staging_index is not None:
            mods = self.local_mod_scanner.scan_local_mods(
                game_name,
                mod_uids=mod_uids,
                target_ids=target_ids,
                staging_index=staging_index,
            )
        else:
            mods = self.local_mod_scanner.scan_local_mods(
                game_name, mod_uids=mod_uids, target_ids=target_ids
            )
        from dunamodmanager.core.dev import dev_harness

        if dev_harness.stress_mods > 0:
            synthetic = dev_harness.get_synthetic_mod_library(
                dev_harness.stress_mods, game_id=game_name
            )
            if mod_uids is not None or target_ids is not None:
                filter_ids = set(mod_uids or []) | set(target_ids or [])
                matched_synthetic = [m for m in synthetic if str(m.get("mod_uid")) in filter_ids]
                mods = mods + matched_synthetic
            else:
                mods = mods + synthetic
        elif dev_harness.fake_conflicts:
            from dunamodmanager.core.dev.fixtures import create_synthetic_conflict_mods

            synthetic = create_synthetic_conflict_mods(game_id=game_name)
            if mod_uids is not None or target_ids is not None:
                filter_ids = set(mod_uids or []) | set(target_ids or [])
                matched_synthetic = [m for m in synthetic if str(m.get("mod_uid")) in filter_ids]
                mods = mods + matched_synthetic
            else:
                mods = mods + synthetic

        if profile_id:
            active_prof = self.get_active_profile(game_name)
            active_pid = str(active_prof["profile_id"]) if active_prof else "default"
            if profile_id != active_pid:
                mods = self.profile_service.project_profile_mods(
                    game_name, profile_id, mods, draft_states=draft_states
                )

        return mods

    def stage_mod(
        self,
        game_name: str,
        mod_uid: str,
        title: str,
        file_name: str,
        skip_db: bool = False,
        profile_id: str | None = None,
        staging_index: Any | None = None,
        sync_profile_states: bool = True,
    ) -> list[str]:
        """Stages a mod archive and disables/unstages previous version if needed."""
        kwargs: dict[str, Any] = {
            "skip_db": skip_db,
            "profile_id": profile_id,
            "staging_index": staging_index,
        }
        if not sync_profile_states:
            kwargs["sync_profile_states"] = False
        return self.mod_service.stage_mod(
            game_name,
            mod_uid,
            title,
            file_name,
            **kwargs,
        )

    def set_active_version(
        self,
        game_name: str,
        mod_uid: str,
        title: str,
        file_name: str,
        preserve_status: bool | None = None,
        previous_status: str | None = None,
        previous_file: str | None = None,
    ) -> dict[str, Any]:
        """Sets the active file version for a mod."""
        return self.mod_service.set_active_version(
            game_name,
            mod_uid,
            title,
            file_name,
            preserve_status,
            enable_fn=self.enable_mod,
            stage_fn=self.stage_mod,
            unstage_fn=self.unstage_mod,
            previous_status=previous_status,
            previous_file=previous_file,
        )

    def unstage_mod(
        self,
        game_name: str,
        mod_uid: str,
        title: str,
        file_name: str,
        skip_db: bool = False,
        staging_index: Any | None = None,
        profile_id: str | None = None,
        clear_conflict_cache: bool = True,
        is_disabled: bool | None = None,
    ) -> None:
        """Unstages a mod, safely disabling symlinks if active."""
        self.mod_service.unstage_mod(
            game_name,
            mod_uid,
            title,
            file_name,
            skip_db=skip_db,
            staging_index=staging_index,
            profile_id=profile_id,
            clear_conflict_cache=clear_conflict_cache,
            is_disabled=is_disabled,
        )

    def reinstall_mod(self, game_name: str, mod_uid: str) -> None:
        """Cleanly re-stages and (if previously enabled) re-enables a mod to repair its files."""
        game_domain = get_game_domain(game_name)
        with hold_deployment_lock(game_domain, manager=self, db=self.db):
            mods = self.get_local_mods(game_name)
            target_mod = next((m for m in mods if str(m.get("mod_uid")) == str(mod_uid)), None)
            if not target_mod:
                raise ValueError(f"Mod '{mod_uid}' not found in installed mods for '{game_name}'")
            title = target_mod.get("title", mod_uid)
            file_name = target_mod.get("active_file_name") or target_mod.get("file_name", "")
            if not file_name:
                raise ValueError(f"Mod '{title}' has no active file to reinstall")
            was_enabled = is_mod_dict_enabled(target_mod)
            with self.mod_service.lifecycle_transaction(game_domain, mod_uid):
                if was_enabled:
                    self.disable_mod(game_name, mod_uid, title, file_name)
                self.unstage_mod(game_name, mod_uid, title, file_name)
                self.stage_mod(game_name, mod_uid, title, file_name)
                if was_enabled:
                    self.enable_mod(game_name, mod_uid, title, file_name)

    def get_unrecognized_items(self, game_name: str, mod_uid: str, title: str) -> list[str]:
        """Returns unrecognized items or sub-archives in staging."""
        return self.mod_service.get_unrecognized_items(game_name, mod_uid, title)

    def get_mod_issues(self, game_name: str, mod_uid: str, title: str) -> dict[str, Any]:
        """Analyzes a staged mod directory for packaging and structural issues."""
        return self.mod_service.get_mod_issues(game_name, mod_uid, title)

    def validate_mod_structure(self, game_name: str, mod_uid: str, title: str) -> bool:
        """Validates if the mod's staged structure matches vanilla/allowed structure."""
        return self.mod_service.validate_mod_structure(game_name, mod_uid, title)

    def scan_game(self, game_name: str, path: Path | str | None = None) -> int:
        """Scan and cache vanilla game directory entries. Returns count of cached items."""
        count = self.mod_service.scan_game(game_name, path)
        game_domain = get_game_domain(game_name)
        cached = self.mod_service.inspector_service._vanilla_dirs_cache.get(game_domain)
        if cached is not None:
            self._vanilla_dirs_cache[game_domain] = cached
        return count

    def allow_custom_folders(self, game_name: str, folders: list[str]) -> None:
        """Records custom folders or files as allowed for a game in its plugin."""
        self.mod_service.allow_custom_folders(game_name, folders)

    def enable_mod(
        self,
        game_name: str,
        mod_uid: str,
        title: str,
        file_name: str,
        staging_index: Any | None = None,
        skip_db: bool = False,
        tools_map: dict[str, list[Any]] | None = None,
        deploy_order_map: dict[str, Any] | None = None,
        verified_dirs: set[Path] | None = None,
        profile_id: str | None = None,
        clear_conflict_cache: bool = True,
        emit_status_event: bool = True,
        sync_profile_states: bool = True,
        bethesda_state: BethesdaLoadOrderState | None = None,
    ) -> list[str]:
        """Enables a mod into the game deployment root."""
        kwargs: dict[str, Any] = {
            "staging_index": staging_index,
            "skip_db": skip_db,
            "tools_map": tools_map,
            "deploy_order_map": deploy_order_map,
            "verified_dirs": verified_dirs,
            "profile_id": profile_id,
            "clear_conflict_cache": clear_conflict_cache,
            "emit_status_event": emit_status_event,
        }
        if not sync_profile_states:
            kwargs["sync_profile_states"] = False
        if bethesda_state is not None:
            kwargs["bethesda_state"] = bethesda_state
        return self.mod_service.enable_mod(
            game_name,
            mod_uid,
            title,
            file_name,
            **kwargs,
        )

    def disable_mod(
        self,
        game_name: str,
        mod_uid: str,
        title: str,
        file_name: str,
        staging_index: Any | None = None,
        skip_db: bool = False,
        profile_id: str | None = None,
        clear_conflict_cache: bool = True,
        tools_map: dict[str, list[Any]] | None = None,
        emit_status_event: bool = True,
        retire_provider: bool = False,
        sync_profile_states: bool = True,
    ) -> None:
        """Disables a mod by removing symlinks from the deployment root."""
        kwargs: dict[str, Any] = {
            "staging_index": staging_index,
            "skip_db": skip_db,
            "profile_id": profile_id,
            "clear_conflict_cache": clear_conflict_cache,
            "tools_map": tools_map,
            "emit_status_event": emit_status_event,
            "retire_provider": retire_provider,
        }
        if not sync_profile_states:
            kwargs["sync_profile_states"] = False
        self.mod_service.disable_mod(
            game_name,
            mod_uid,
            title,
            file_name,
            **kwargs,
        )

    def get_deploy_order(
        self,
        game_name: str,
        profile_id: str | None = None,
        populate_missing: bool = True,
    ) -> list[dict[str, Any]]:
        """Fetch all ordered mods for a game and profile with priority metadata."""
        return self.deploy_order_service.get_ordered_mods(
            game_name, profile_id=profile_id, populate_missing=populate_missing
        )

    def set_mod_deploy_order(
        self,
        game_name: str,
        mod_uid: str,
        order_index: int,
        title: str = "",
        profile_id: str | None = None,
        auto_relink: bool = True,
    ) -> None:
        """Set deploy order priority for a mod and optionally update symlinks."""
        self.deploy_order_service.set_mod_order(
            game_name,
            mod_uid,
            order_index,
            title=title,
            profile_id=profile_id,
            auto_relink=auto_relink,
        )

    def reorder_mods(
        self,
        game_name: str,
        ordered_mod_uids: list[str],
        profile_id: str | None = None,
        auto_relink: bool = True,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> None:
        """Set priorities for an ordered list of mod IDs spaced by step_size."""
        self.deploy_order_service.reorder_mods(
            game_name,
            ordered_mod_uids,
            profile_id=profile_id,
            auto_relink=auto_relink,
            progress_callback=progress_callback,
        )

    def apply_deploy_orders(
        self,
        game_name: str,
        orders: Sequence[tuple[str, int] | tuple[str, str, int, int | None]],
        profile_id: str | None = None,
        auto_relink: bool = True,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> None:
        """Apply priorities transactionally; UNORDERED never selects an overwrite winner.

        Colliding requested destinations raise DeployOrderCollisionError through the
        service boundary, preserving the previous deployment and profile orders.
        """
        self.deploy_order_service.apply_deploy_orders(
            game_name,
            orders,
            profile_id=profile_id,
            auto_relink=auto_relink,
            progress_callback=progress_callback,
        )

    def relink_all_deploy_orders(
        self,
        game_name: str,
        profile_id: str | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, list[Path]]:
        """Relinks symlinks for all enabled mods for the game in priority order."""
        return self.deploy_order_service.relink_all_orders(
            game_name,
            profile_id=profile_id,
            progress_callback=progress_callback,
        )

    def export_deploy_order(
        self,
        game_name: str,
        file_path: str | Path,
        profile_id: str | None = None,
    ) -> bool:
        """Export current deploy order to a plain text file."""
        return self.deploy_order_service.export_deploy_order(
            game_name, file_path, profile_id=profile_id
        )

    def import_deploy_order(
        self,
        game_name: str,
        file_path: str | Path,
        profile_id: str | None = None,
    ) -> list[tuple[str, str, int, int | None]]:
        """Import load order from a plain text file."""
        return self.deploy_order_service.import_deploy_order(
            game_name, file_path, profile_id=profile_id
        )

    def stage_mods_batch(
        self,
        game_name: str,
        items: list[Any],
        max_workers: int | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
        cancel_token: threading.Event | None = None,
        sync_profile_id: str | None = None,
        sync_profile_states: bool = True,
    ) -> BatchResult:
        """Stage multiple mods concurrently using a thread pool."""
        return self.mod_service.stage_mods_batch(
            game_name,
            items,
            max_workers=max_workers,
            progress_callback=progress_callback,
            cancel_token=cancel_token,
            sync_profile_id=sync_profile_id,
            sync_profile_states=sync_profile_states,
        )

    def unstage_mods_batch(
        self,
        game_name: str,
        items: list[Any],
        max_workers: int | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
        cancel_token: threading.Event | None = None,
    ) -> BatchResult:
        """Unstage multiple mods concurrently using a thread pool."""
        return self.mod_service.unstage_mods_batch(
            game_name,
            items,
            max_workers=max_workers,
            progress_callback=progress_callback,
            cancel_token=cancel_token,
        )

    def enable_mods_batch(
        self,
        game_name: str,
        items: list[Any],
        max_workers: int | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
        cancel_token: threading.Event | None = None,
        staging_index: Any | None = None,
        batch_db_update: bool = True,
        profile_id: str | None = None,
        deploy_order_map: dict[str, Any] | None = None,
        sync_profile_states: bool = True,
        confirm_bethesda_dependencies: LoadOrderDependencyConfirmation | None = None,
    ) -> BatchResult:
        """Enable multiple mods concurrently using a thread pool."""
        return self.mod_service.enable_mods_batch(
            game_name,
            items,
            max_workers=max_workers,
            progress_callback=progress_callback,
            cancel_token=cancel_token,
            staging_index=staging_index,
            batch_db_update=batch_db_update,
            profile_id=profile_id,
            deploy_order_map=deploy_order_map,
            sync_profile_states=sync_profile_states,
            **(
                {"confirm_bethesda_dependencies": confirm_bethesda_dependencies}
                if confirm_bethesda_dependencies is not None
                else {}
            ),
        )

    def disable_mods_batch(
        self,
        game_name: str,
        items: list[Any],
        max_workers: int | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
        cancel_token: threading.Event | None = None,
        staging_index: Any | None = None,
        batch_db_update: bool = True,
        profile_id: str | None = None,
        sync_profile_states: bool = True,
    ) -> BatchResult:
        """Disable multiple mods concurrently using a thread pool."""
        return self.mod_service.disable_mods_batch(
            game_name,
            items,
            max_workers=max_workers,
            progress_callback=progress_callback,
            cancel_token=cancel_token,
            staging_index=staging_index,
            batch_db_update=batch_db_update,
            profile_id=profile_id,
            sync_profile_states=sync_profile_states,
        )

    def save_api_key(self, api_key: str) -> None:
        set_api_key(api_key)
        self._notify_nexus_credentials_changed()

    def get_api_key(self) -> str | None:
        return get_api_key()

    def set_api_key(self, api_key: str) -> None:
        set_api_key(api_key)
        self._notify_nexus_credentials_changed()

    @staticmethod
    def _notify_nexus_credentials_changed() -> None:
        from dunamodmanager.core.events import NexusCredentialsChanged, event_bus

        event_bus.publish(NexusCredentialsChanged())

    @property
    def provider_identity_service(self) -> ProviderIdentityService:
        from dunamodmanager.core.services.provider_identity_service import ProviderIdentityService

        return ProviderIdentityService(self.db)

    def get_mod_identity(self, game_name: str, mod_uid: str) -> ModIdentity:
        return self.provider_identity_service.require(get_game_domain(game_name), mod_uid)

    def get_mod_browser_url(self, game_name: str, mod_uid: str) -> str | None:
        return self.provider_identity_service.browser_url(get_game_domain(game_name), mod_uid)

    def get_mod_title(self, game_id: str, mod_uid: str) -> str:
        """Get mod title with fallback to mod_uid."""
        title = self.db.mods.get_mod_title(game_id, mod_uid)
        return title if title else mod_uid

    def delete_api_key(self) -> None:
        delete_api_key()
        self._notify_nexus_credentials_changed()

    def get_oauth_tokens(self) -> dict[str, Any] | None:
        return get_oauth_tokens()

    def set_oauth_tokens(self, access_token: str, refresh_token: str = "") -> None:
        set_oauth_tokens(access_token, refresh_token)
        self._notify_nexus_credentials_changed()

    def clear_oauth_tokens(self) -> None:
        clear_oauth_tokens()
        self._notify_nexus_credentials_changed()

    def check_api_limits(self) -> dict[str, Any]:
        """Check the remaining Nexus API rate limits."""
        return self.nexus_client.check_api_limits()

    def validate_user(self) -> dict[str, Any]:
        """Validate credentials and fetch user profile metadata."""
        return self.nexus_client.validate_user()

    def check_for_dmm_updates(
        self, force: bool = False, simulate: bool = False
    ) -> DmmReleaseInfo | None:
        """Check upstream GitHub for available Duna Mod Manager application updates."""
        return self.dmm_update_service.check_for_updates(force=force, simulate=simulate)

    def apply_dmm_update(
        self,
        release: DmmReleaseInfo,
        on_progress: Callable[[str, float], None] | None = None,
    ) -> DmmUpdateResult:
        """Apply an approved Duna Mod Manager application update."""
        return self.dmm_update_service.apply_update(release, on_progress=on_progress)

    def get_account_info(self) -> dict[str, Any]:
        """Fetch authenticated account info."""
        return self.nexus_client.get_account_info()

    def login_oauth(
        self,
        open_browser_fn: Callable[[str], None],
        client_id: str = "",
        timeout: float = 180.0,
    ) -> dict[str, Any]:
        """Execute OAuth login flow."""
        result = self.nexus_client.login_oauth(open_browser_fn, client_id, timeout)
        self._notify_nexus_credentials_changed()
        return result

    def logout_oauth(self) -> None:
        """Log out of OAuth session."""
        self.nexus_client.logout_oauth()
        self._notify_nexus_credentials_changed()

    def launch_game(
        self,
        game_name: str,
        target_id: str | None = None,
        *,
        ignore_validation_errors: bool = False,
        cancel_event: threading.Event | None = None,
        optional_tool_ids: frozenset[str] = frozenset(),
        hook_timeout: float = 120.0,
    ) -> LaunchResult:
        """Locates and launches the game executable for the selected game."""
        if cancel_event is not None or optional_tool_ids or hook_timeout != 120.0:
            return self.launcher_service.launch_game(
                game_name,
                target_id=target_id,
                ignore_validation_errors=ignore_validation_errors,
                cancel_event=cancel_event,
                optional_tool_ids=optional_tool_ids,
                hook_timeout=hook_timeout,
            )
        if target_id is not None:
            kwargs: dict[str, Any] = {
                "target_id": target_id,
                "db": self._db,
                "tool_runner": self.tool_runner_service,
            }
            if ignore_validation_errors:
                kwargs["ignore_validation_errors"] = True
            return self.launcher_service.launch_game(game_name, **kwargs)
        if ignore_validation_errors:
            return self.launcher_service.launch_game(game_name, ignore_validation_errors=True)
        return self.launcher_service.launch_game(game_name)

    def analyze_game_logs(
        self,
        game_name: str,
        time_window: LogTimeWindow = LogTimeWindow.LATEST_SESSION,
        custom_cutoff: Any | None = None,
        force_refresh: bool = False,
        progress_cb: Any | None = None,
    ) -> DiagnosticSessionReport:
        """Analyzes all game and framework logs for the specified game session."""
        last_launch = self.launcher_service.get_last_launch_time(game_name)
        return self.log_diagnostic_service.analyze_session(
            game_name=game_name,
            time_window=time_window,
            custom_cutoff=custom_cutoff,
            last_launch_time=last_launch,
            force_refresh=force_refresh,
            progress_cb=progress_cb,
        )

    def get_cached_game_logs(
        self,
        game_name: str,
        time_window: LogTimeWindow = LogTimeWindow.LATEST_SESSION,
    ) -> DiagnosticSessionReport | None:
        """Retrieves cached diagnostic session report if available."""
        return self.log_diagnostic_service.get_cached_report(game_name, time_window)

    def trim_logging_memory(self) -> None:
        """Release cached diagnostic reports."""
        self.log_diagnostic_service.trim_memory()

    def evict_game_memory(self, game_id: str | None = None) -> None:
        """Release cached conflict, deploy-order, log-diagnostic, vanilla-dir, and DB caches."""
        domain: str | None = None
        mod_service = getattr(self, "mod_service", None)
        inspector_service = getattr(mod_service, "inspector_service", None)
        vanilla_caches = [
            cache
            for cache in (
                self._vanilla_dirs_cache,
                getattr(mod_service, "_vanilla_dirs_cache", None),
                getattr(inspector_service, "_vanilla_dirs_cache", None),
            )
            if isinstance(cache, dict)
        ]
        if game_id:
            self.conflict_service.evict_game_cache(game_id, clear_manifests=True)
            domain = get_game_domain(game_id) or None
            for cache in vanilla_caches:
                cache.pop(game_id, None)
                if domain and domain != game_id:
                    cache.pop(domain, None)
            self.deploy_order_service.evict_game_cache(domain or game_id)
            self.log_diagnostic_service.invalidate_cache(game_id)
            if domain and domain != game_id:
                self.log_diagnostic_service.invalidate_cache(domain)
        else:
            self.conflict_service.clear_cache(clear_manifests=True)
            for cache in vanilla_caches:
                cache.clear()
            self.deploy_order_service.evict_game_cache(None)
            self.log_diagnostic_service.trim_memory()
        self.db.evict_game_caches(domain)

    def get_game_log_sources(self, game_name: str) -> list[dict[str, Any]]:
        """Returns metadata for all discovered log sources for game_name."""
        return self.log_diagnostic_service.get_available_sources(game_name)

    def batch_nexus_action(
        self,
        game_name: str,
        mod_uids: Sequence[str],
        action_type: str,
    ) -> tuple[int, int, str | None]:
        """Perform a batch action (endorse, abstain, track, untrack) on Nexus Mods."""
        return self.nexus_service.batch_mod_action(game_name, mod_uids, action_type)

    def ingest_offsite_mod(
        self,
        game_name: str,
        source_path: Path | str,
        custom_name: str | None = None,
        custom_version: str | None = None,
        author: str | None = None,
        description: str | None = None,
    ) -> str:
        """Ingest an external mod archive or directory into the game's downloads."""
        return self.offsite_service.ingest_from_path(
            game_id=game_name,
            source_path=source_path,
            custom_name=custom_name,
            custom_version=custom_version,
            author=author,
            description=description,
        )

    def add_offsite_version(
        self, game_name: str, mod_uid: str, source_path: Path | str, version: str | None = None
    ) -> tuple[str, bool]:
        """Add a local version without changing the selected archive."""
        return self.offsite_service.add_version(game_name, mod_uid, source_path, version)

    def update_offsite_metadata(
        self,
        game_name: str,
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
        return self.offsite_service.update_offsite_metadata(
            game_id=game_name,
            mod_uid=mod_uid,
            name=name,
            version=version,
            author=author,
            category_id=category_id,
            description=description,
            custom_url=custom_url,
            picture_url=picture_url,
            file_name=file_name,
        )

    def fetch_github_repo_summary(
        self, github_url: str, include_readme: bool = False
    ) -> GitHubRepoSummary:
        """Fetch repository metadata and release assets from GitHub."""
        return self.github_service.fetch_repo_summary(github_url, include_readme=include_readme)

    def ingest_github_mod_from_path(
        self,
        game_name: str,
        source_path: Path | str,
        github_url: str,
        custom_name: str | None = None,
        custom_version: str | None = None,
        author: str | None = None,
        description: str | None = None,
        summary: Any = None,
    ) -> str:
        """Ingest a local archive or directory and associate it with a GitHub repository."""
        return self.github_service.ingest_from_path(
            game_id=game_name,
            source_path=source_path,
            github_url=github_url,
            custom_name=custom_name,
            custom_version=custom_version,
            author=author,
            description=description,
            summary=summary,
        )

    def download_github_release_asset(
        self,
        game_name: str,
        github_url: str,
        asset_id: str | None = None,
        custom_name: str | None = None,
        custom_version: str | None = None,
        on_progress: Any = None,
        on_complete: Any = None,
        on_error: Any = None,
        on_queued: Any = None,
    ) -> str:
        """Download a release archive asset from GitHub and register the mod."""
        return self.github_service.download_release_asset(
            game_id=game_name,
            github_url=github_url,
            asset_id=asset_id,
            custom_name=custom_name,
            custom_version=custom_version,
            on_progress=on_progress,
            on_complete=on_complete,
            on_error=on_error,
            on_queued=on_queued,
        )

    def is_github_asset_downloaded(
        self,
        game_name: str,
        mod_uid: str,
        asset_id: str | None = None,
        file_name: str | None = None,
        version: str | None = None,
    ) -> str | None:
        """Check if a GitHub release asset is already downloaded for this mod."""
        return self.github_service.check_existing_download(
            game_id=game_name,
            mod_uid=mod_uid,
            asset_id=asset_id,
            expected_filename=file_name,
            version=version,
        )

    def fetch_thunderstore_package_summary(
        self,
        url_or_slug: str,
        community: str | None = None,
        include_readme: bool = True,
        include_changelog: bool = False,
    ) -> ThunderstorePackageSummary:
        """Fetch package metadata, readme, and dependencies from Thunderstore."""
        return self.thunderstore_service.fetch_package_summary(
            url_or_slug,
            community=community,
            include_readme=include_readme,
            include_changelog=include_changelog,
        )

    def ingest_thunderstore_mod_from_path(
        self,
        game_name: str,
        source_path: Path | str,
        thunderstore_url: str | None = None,
        community: str | None = None,
        custom_name: str | None = None,
        custom_version: str | None = None,
        author: str | None = None,
        description: str | None = None,
        summary: Any = None,
    ) -> str:
        """Ingest a local archive or directory and associate it with a Thunderstore package."""
        return self.thunderstore_service.ingest_from_path(
            game_id=game_name,
            source_path=source_path,
            thunderstore_url=thunderstore_url,
            community=community,
            custom_name=custom_name,
            custom_version=custom_version,
            author=author,
            description=description,
            summary=summary,
        )

    def download_thunderstore_package(
        self,
        game_name: str,
        url_or_slug: str,
        version: str | None = None,
        community: str | None = None,
        custom_name: str | None = None,
        custom_version: str | None = None,
        on_progress: Any = None,
        on_complete: Any = None,
        on_error: Any = None,
        on_queued: Any = None,
    ) -> str:
        """Download a package archive from Thunderstore and register the mod."""
        return self.thunderstore_service.download_package(
            game_id=game_name,
            url_or_slug=url_or_slug,
            version=version,
            community=community,
            custom_name=custom_name,
            custom_version=custom_version,
            on_progress=on_progress,
            on_complete=on_complete,
            on_error=on_error,
            on_queued=on_queued,
        )

    def handle_ror2mm_url(
        self,
        ror2mm_url: str,
        game_name: str | None = None,
        on_progress: Any = None,
        on_complete: Any = None,
        on_error: Any = None,
        on_queued: Any = None,
    ) -> str | None:
        """Parses a ror2mm:// URL, resolves package/community, and downloads the package."""
        return self.thunderstore_service.handle_ror2mm_url(
            ror2mm_url,
            game_name=game_name,
            on_progress=on_progress,
            on_complete=on_complete,
            on_error=on_error,
            on_queued=on_queued,
        )

    def is_thunderstore_package_downloaded(
        self,
        game_name: str,
        mod_uid: str,
        file_id: str | None = None,
        file_name: str | None = None,
        version: str | None = None,
    ) -> str | None:
        """Check if a Thunderstore package version is already downloaded for this mod."""
        return self.thunderstore_service.check_existing_download(
            game_id=game_name,
            mod_uid=mod_uid,
            file_id=file_id,
            expected_filename=file_name,
            version=version,
        )

    def get_github_token(self) -> str | None:
        """Retrieve the stored GitHub Personal Access Token from the OS keyring."""
        return get_github_token()

    def set_github_token(self, token: str) -> None:
        """Store a GitHub Personal Access Token in the OS keyring."""
        set_github_token(token)

    def delete_github_token(self) -> None:
        """Delete the stored GitHub Personal Access Token from the OS keyring."""
        delete_github_token()

    def delete_local_file(
        self,
        game_name: str,
        file_name: str,
        mod_uid: str | None = None,
        title: str | None = None,
    ) -> None:
        """Safely deletes a single downloaded archive file."""
        self.mod_service.delete_local_file(game_name, file_name, mod_uid=mod_uid, title=title)

    def delete_other_versions(
        self,
        game_name: str,
        mod_uid: str,
        title: str,
        keep_file_name: str,
    ) -> list[str]:
        """Safely deletes all downloaded archive files for a mod variant except keep_file_name."""
        return self.mod_service.delete_other_versions(game_name, mod_uid, title, keep_file_name)

    def delete_local_mod(self, game_name: str, mod_uid: str, title: str | None = None) -> None:
        """Safely deletes an entire mod or specific variant."""
        self.mod_service.delete_local_mod(game_name, mod_uid, title=title)

    def delete_mods_batch(
        self,
        game_name: str,
        items: list[Any],
        progress_callback: Callable[[int, int, str], None] | None = None,
        cancel_token: threading.Event | None = None,
    ) -> BatchResult:
        """Safely delete multiple mods in a single coordinated batch."""
        return self.mod_service.delete_mods_batch(
            game_name,
            items,
            progress_callback=progress_callback,
            cancel_token=cancel_token,
        )

    def verify_game_deployment(
        self,
        game_name: str,
        skip_ignored: bool = True,
        progress_callback: Any = None,
        cancel_token: threading.Event | None = None,
    ) -> Any:
        """Scan and verify deployment integrity for Enabled mods."""
        return self.repair_service.verify_game_deployment(
            game_name,
            skip_ignored=skip_ignored,
            progress_callback=progress_callback,
            cancel_token=cancel_token,
        )

    def verify_mods_integrity(
        self,
        game_name: str,
        mod_uids: list[str],
        progress_callback: Callable[[int, int, str], None] | None = None,
        cancel_token: threading.Event | None = None,
    ) -> Any:
        """Verify integrity for a specific list of mod IDs."""
        return self.repair_service.verify_mods_integrity(
            game_name,
            mod_uids=mod_uids,
            progress_callback=progress_callback,
            cancel_token=cancel_token,
        )

    def repair_mod(
        self,
        game_name: str,
        mod_uid: str,
        title: str | None = None,
        *,
        file_name: str | None = None,
        issues: Any = None,
        expected_profile_id: str | None = None,
        require_enabled: bool = True,
    ) -> bool:
        """Repair deployment for a single mod."""
        return self.repair_service.repair_mod(
            game_name,
            mod_uid=mod_uid,
            title=title,
            file_name=file_name,
            issues=issues,
            expected_profile_id=expected_profile_id,
            require_enabled=require_enabled,
        )

    def repair_mods_batch(
        self,
        game_name: str,
        mod_uids: list[str],
        progress_callback: Callable[[int, int, str], None] | None = None,
        cancel_token: threading.Event | None = None,
        *,
        report: GameScanReport | None = None,
    ) -> list[str]:
        """Repair deployment for multiple mods. Returns repaired mod IDs."""
        return self.repair_service.repair_mods_batch(
            game_name,
            mod_uids=mod_uids,
            progress_callback=progress_callback,
            cancel_token=cancel_token,
            report=report,
        )

    def ignore_mod_repair(
        self, game_name: str, mod_uid: str, ignored: bool = True, rel_path: str = "*"
    ) -> None:
        """Mark or unmark a mod repair warning as ignored."""
        self.repair_service.ignore_mod_repair(
            game_name, mod_uid=mod_uid, ignored=ignored, rel_path=rel_path
        )

    def ignore_mods_repair_batch(
        self, game_name: str, mod_uids: list[str], ignored: bool = True
    ) -> None:
        """Mark multiple mods as ignored for repair."""
        self.repair_service.ignore_mods_repair_batch(game_name, mod_uids=mod_uids, ignored=ignored)

    def fetch_and_store_mod_requirements(
        self,
        game_name: str,
        mod_uid: str,
        overwrite_overrides: bool = False,
        bypass_cooldown: bool = False,
        allow_v3_fallback: bool = True,
    ) -> dict[str, Any]:
        """Fetch mod requirements from Nexus API and save to DB with anti-abuse throttling."""
        queue = self.nexus_fetch_queue
        game = get_game_domain(game_name)
        if queue is not None and "requirements" in queue.portions(game, str(mod_uid)):
            return queue.refresh_requirements(
                game,
                str(mod_uid),
                overwrite_overrides=overwrite_overrides,
                bypass_cooldown=bypass_cooldown,
                allow_v3_fallback=allow_v3_fallback,
            )
        return self.dependency_service.fetch_and_store_mod_requirements(
            game_name,
            str(mod_uid),
            overwrite_overrides=overwrite_overrides,
            bypass_cooldown=bypass_cooldown,
            allow_v3_fallback=allow_v3_fallback,
        )

    def clear_mod_requirement_overrides(self, game_name: str, mod_uid: str) -> None:
        """Clear all requirement overrides and custom requirements for a specific mod."""
        game_domain = get_game_domain(game_name)
        self.db.clear_mod_requirement_overrides(game_domain, mod_uid)

    def has_mod_requirements_synced(self, game_name: str, mod_uid: str) -> bool:
        """Check if requirements for a mod have been synced/recorded in the DB."""
        game_domain = get_game_domain(game_name)
        return self.db.has_mod_requirements_synced(game_domain, str(mod_uid))

    def get_synced_mod_uids(self, game_name: str, mod_uids: list[str] | None = None) -> set[str]:
        """Get set of mod IDs whose requirements have been synced from Nexus."""
        return self.dependency_service.get_synced_mod_uids(game_name, mod_uids)

    def delete_mod_requirements(self, game_name: str, mod_uid: str) -> None:
        """Permanently delete all requirement records and sync markers for a mod."""
        game_domain = get_game_domain(game_name)
        self.db.delete_mod_requirements(game_domain, str(mod_uid))

    def delete_mod_requirements_batch(self, game_name: str, mod_uids: list[str]) -> None:
        """Permanently delete all requirement records for multiple mods."""
        game_domain = get_game_domain(game_name)
        self.db.delete_mod_requirements_batch(game_domain, mod_uids)

    def revert_to_default_requirements(self, game_name: str, mod_uid: str) -> dict[str, Any]:
        """
        Revert requirements for a mod back to upstream Nexus defaults.
        Clears custom user overrides for this mod only and re-fetches from Nexus.
        """
        return self.fetch_and_store_mod_requirements(
            game_name, mod_uid, overwrite_overrides=True, bypass_cooldown=True
        )

    # -------------------------------------------------------------------------
    # Activity Feed Delegation
    # -------------------------------------------------------------------------

    def get_activity_feed(self, game_name: str, limit: int | None = None) -> list[dict[str, Any]]:
        """Retrieve active upstream file activities for a game."""
        game_domain = get_game_domain(game_name)
        return self.activity_service.get_feed(game_domain, limit)

    def get_activity_unread_count(self, game_name: str) -> int:
        """Get count of active (un-dismissed) activity items."""
        if not game_name:
            return 0
        game_domain = get_game_domain(game_name)
        if not game_domain:
            return 0
        return self.activity_service.get_unread_count(game_domain)

    def get_known_activity_keys(self, game_name: str) -> set[tuple[str, str]]:
        """Retrieve parent UUID/file keys currently in history for a game."""
        game_domain = get_game_domain(game_name)
        return self.activity_service.get_known_activity_keys(game_domain)

    def dismiss_activity(self, game_name: str, activity_uid: str) -> bool:
        """Dismiss a single activity item."""
        game_domain = get_game_domain(game_name)
        return self.activity_service.dismiss_activity(game_domain, activity_uid)

    def dismiss_all_activities(self, game_name: str) -> int:
        """Dismiss all active activity items for a game."""
        game_domain = get_game_domain(game_name)
        return self.activity_service.dismiss_all(game_domain)

    def is_notes_matching_optional(self, notes: str | None) -> bool:
        """Evaluate if notes match configured optional keywords/regex."""
        if not notes:
            return False
        notes_clean = notes.lower().strip()
        for pattern in config.optional_dependency_keywords:
            pat = pattern.strip().lower()
            if not pat:
                continue
            try:
                if re.search(rf"\b{re.escape(pat)}\b", notes_clean) or pat in notes_clean:
                    return True
            except Exception:
                logger.debug(
                    "Regex match failed for pattern %s, falling back to substring search",
                    pat,
                    exc_info=True,
                )
                if pat in notes_clean:
                    return True
        return False

    def get_mod_requirements(self, game_name: str, mod_uid: str) -> list[dict[str, Any]]:
        """Get requirements (Nexus + Custom) for a mod from DB."""
        game_domain = get_game_domain(game_name)
        nexus_reqs = self.db.get_mod_requirements(game_domain, str(mod_uid))
        custom_reqs = self.db.get_custom_mod_requirements(game_domain, str(mod_uid))
        return nexus_reqs + custom_reqs

    def get_mod_dlc_requirements(self, game_name: str, mod_uid: str) -> list[dict[str, Any]]:
        """Get DLC requirements for a mod from DB."""
        game_domain = get_game_domain(game_name)
        return self.db.get_mod_dlc_requirements(game_domain, str(mod_uid))

    def set_requirement_override(
        self,
        game_name: str,
        mod_uid: str,
        req_mod_uid: str,
        is_ignored: bool = False,
        is_optional: bool | None = None,
        replacement_mod_uid: str | None = None,
        replacement_mod_name: str | None = None,
    ) -> None:
        """Set user override flags (ignored/optional/replacement)."""
        return self.dependency_service.set_requirement_override(
            game_name,
            mod_uid,
            req_mod_uid,
            is_ignored=is_ignored,
            is_optional=is_optional,
            replacement_mod_uid=replacement_mod_uid,
            replacement_mod_name=replacement_mod_name,
        )

    def set_dependency_alias(
        self,
        game_name: str,
        source_mod_uid: str,
        target_mod_uid: str,
        target_mod_name: str = "",
        is_global: bool = True,
        scoped_mod_uid: str = "",
        notes: str = "",
    ) -> None:
        """Set a dependency alias (source satisfied by replacement)."""
        return self.dependency_service.set_dependency_alias(
            game_name,
            source_mod_uid,
            target_mod_uid,
            target_mod_name=target_mod_name,
            is_global=is_global,
            scoped_mod_uid=scoped_mod_uid,
            notes=notes,
        )

    def get_dependency_aliases(
        self, game_name: str, scoped_mod_uid: str | None = None
    ) -> list[dict[str, Any]]:
        """Retrieve global and/or mod-scoped dependency aliases."""
        return self.dependency_service.get_dependency_aliases(
            game_name, scoped_mod_uid=scoped_mod_uid
        )

    def remove_dependency_alias(
        self,
        game_name: str,
        source_mod_uid: str,
        is_global: bool = True,
        scoped_mod_uid: str = "",
        target_mod_uid: str | None = None,
    ) -> None:
        """Remove a dependency alias."""
        return self.dependency_service.remove_dependency_alias(
            game_name,
            source_mod_uid,
            is_global=is_global,
            scoped_mod_uid=scoped_mod_uid,
            target_mod_uid=target_mod_uid,
        )

    def get_aliases_for_target(self, game_name: str, target_mod_uid: str) -> list[dict[str, Any]]:
        """Retrieve all alias records where target_mod_uid acts as replacement."""
        return self.dependency_service.get_aliases_for_target(game_name, target_mod_uid)

    def add_custom_mod_requirement(
        self,
        game_name: str,
        mod_uid: str,
        req_mod_uid: str,
        req_mod_name: str = "",
        notes: str = "",
        url: str = "",
        is_optional: bool = False,
        **kwargs: Any,
    ) -> None:
        """Add a custom user-defined requirement link."""
        return self.dependency_service.add_custom_mod_requirement(
            game_name,
            mod_uid,
            req_mod_uid,
            req_mod_name=req_mod_name,
            notes=notes,
            url=url,
            is_optional=is_optional,
            **kwargs,
        )

    def add_custom_requirements_batch(
        self,
        game_name: str,
        target_mod_uids: list[str],
        req_mod_uid: str,
        req_mod_name: str = "",
        notes: str = "",
        url: str = "",
        is_optional: bool = False,
    ) -> None:
        """Atomically assign a custom requirement to multiple mods simultaneously."""
        return self.dependency_service.add_custom_requirements_batch(
            game_name,
            target_mod_uids,
            req_mod_uid,
            req_mod_name=req_mod_name,
            notes=notes,
            url=url,
            is_optional=is_optional,
        )

    def get_unresolved_external_requirements(self, game_name: str) -> list[dict[str, Any]]:
        """Retrieve unresolved external requirement candidates across the library."""
        return self.dependency_service.get_unresolved_external_requirements(game_name)

    def remove_custom_mod_requirement(self, game_name: str, mod_uid: str, req_mod_uid: str) -> None:
        """Remove a custom user-defined requirement link."""
        return self.dependency_service.remove_custom_mod_requirement(
            game_name, mod_uid, req_mod_uid
        )

    def get_custom_mod_requirements(
        self, game_name: str, mod_uid: str | None = None
    ) -> list[dict[str, Any]]:
        """Retrieve custom mod requirements."""
        return self.dependency_service.get_custom_mod_requirements(game_name, mod_uid=mod_uid)

    def set_framework_override(self, game_name: str, mod_uid: str, tier: bool | int | str) -> None:
        """Explicitly override a mod's Core / Utility tier status."""
        return self.dependency_service.set_framework_override(game_name, mod_uid, tier)

    def get_framework_overrides(self, game_name: str) -> dict[str, int]:
        """Retrieve explicit tier overrides for a game (mod_uid -> int)."""
        return self.dependency_service.get_framework_overrides(game_name)

    def remove_framework_override(self, game_name: str, mod_uid: str) -> None:
        """Remove a manual tier override."""
        return self.dependency_service.remove_framework_override(game_name, mod_uid)

    def fetch_missing_requirements(
        self,
        game_name: str,
        progress_cb: Any = None,
        max_workers: int = 4,
        cancel_token: threading.Event | None = None,
    ) -> tuple[int, int, list[str]]:
        """
        Fetch requirements only for local mods that have not yet been synced.
        Respects Nexus API rate limits and polite concurrency
        (default 4 workers).
        Returns (successful_count, failed_count, failed_mod_names).
        """
        return self.dependency_service.fetch_missing_requirements(
            game_name,
            progress_cb=progress_cb,
            max_workers=max_workers,
            cancel_token=cancel_token,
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
        Respects Nexus API rate limits and polite concurrency
        (default 4 workers).
        Returns (successful_count, failed_count, failed_mod_names).
        """
        return self.dependency_service.fetch_all_requirements(
            game_name,
            progress_cb=progress_cb,
            max_workers=max_workers,
            cancel_token=cancel_token,
        )

    def _run_parallel_requirements_sync(
        self,
        game_name: str,
        mods_to_sync: list[dict[str, Any]],
        progress_cb: Any = None,
        max_workers: int = 4,
        cancel_token: threading.Event | None = None,
    ) -> tuple[int, int, list[str]]:
        return self.dependency_service._run_parallel_requirements_sync(
            game_name,
            mods_to_sync,
            progress_cb=progress_cb,
            max_workers=max_workers,
            cancel_token=cancel_token,
        )

    def get_dependency_status(
        self,
        game_name: str,
        mod_uid: str,
        local_mods: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """
        Evaluate requirement statuses against local mod library.
        Applies overrides, keyword auto-matching, and dependency aliases.
        """
        return self.dependency_service.get_dependency_status(
            game_name, str(mod_uid), local_mods=local_mods
        )

    def get_dependency_statuses_batch(
        self,
        game_name: str,
        mod_uids: list[str],
        local_mods: list[dict[str, Any]] | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """Batch evaluate requirement statuses against local mod library."""
        return self.dependency_service.get_dependency_statuses_batch(
            game_name, mod_uids, local_mods=local_mods
        )

    def classify_mod_tiers(
        self,
        game_name: str,
        local_mods: Any = None,
    ) -> dict[str, str]:
        """Classify local mods into tiers ('engine', 'utility', 'standard')."""
        return self.dependency_service.classify_mod_tiers(game_name, local_mods=local_mods)

    def get_core_mod_uids(
        self,
        game_name: str,
        local_mods: Any = None,
    ) -> set[str]:
        """Identify local mods classified as Core / Engine mods."""
        return self.dependency_service.get_core_mod_uids(game_name, local_mods=local_mods)

    def get_utility_mod_uids(
        self,
        game_name: str,
        local_mods: Any = None,
    ) -> set[str]:
        """Identify local mods classified as Shared Utility mods."""
        return self.dependency_service.get_utility_mod_uids(game_name, local_mods=local_mods)

    def get_framework_mod_uids(
        self,
        game_name: str,
        local_mods: Any = None,
    ) -> set[str]:
        """
        Identify local mods classified as frameworks/core dependencies
        (Core / Engine or Shared Utility).
        """
        return self.dependency_service.get_framework_mod_uids(game_name, local_mods=local_mods)

    def get_unsatisfied_mod_uids(
        self,
        game_name: str,
        local_mods: Any = None,
    ) -> set[str]:
        """
        Identify local mods that have missing (hard) requirements.
        Fast bulk evaluation using cached DB requirements and aliases.
        """
        return self.dependency_service.get_unsatisfied_mod_uids(game_name, local_mods=local_mods)

    def get_dependents_for_mod(self, game_name: str, req_mod_uid: str) -> list[dict[str, Any]]:
        """Get all mods in the active game that require req_mod_uid."""
        return self.dependency_service.get_dependents_for_mod(game_name, req_mod_uid)

    def get_dependents_for_mods_batch(
        self, game_name: str, req_mod_uids: list[str]
    ) -> dict[str, list[dict[str, Any]]]:
        """Group dependents by effective requirement target, including aliases."""
        return self.dependency_service.get_dependents_for_mods_batch(game_name, req_mod_uids)

    def get_active_dependents_for_mods(
        self, game_name: str, mod_uids: list[str]
    ) -> dict[str, list[dict[str, Any]]]:
        """
        Check if any currently enabled/staged mods depend on the given mod_uids.
        Returns a mapping of {mod_uid: [list of dependent mod dicts]} for those
        with active dependents.
        """
        return self.dependency_service.get_active_dependents_for_mods(game_name, mod_uids)

    def get_deactivation_impact(
        self,
        game_name: str,
        target_file_names: set[str] | list[str],
        target_mod_uids: set[str] | list[str],
    ) -> dict[str, list[dict[str, Any]]]:
        """
        Evaluate which active dependent mods will genuinely lose requirement satisfaction
        if the specified target_file_names are deactivated (disabled, unstaged, or deleted).
        """
        return self.dependency_service.get_deactivation_impact(
            game_name, target_file_names, target_mod_uids
        )

    def validate_deployment_dependencies(
        self, game_name: str, staged_only: bool = True
    ) -> list[dict[str, Any]]:
        """
        Validate dependencies for deployment.
        Returns list of unmet requirement issue dictionaries.
        """
        return self.dependency_service.validate_deployment_dependencies(
            game_name, staged_only=staged_only
        )

    def get_library_dependency_graph(
        self, game_name: str, focus_mod_uid: str | None = None
    ) -> dict[str, Any]:
        """
        Builds a directed dependency graph for the local library.
        Returns {'nodes': [...], 'edges': [...]}.
        """
        return self.dependency_service.get_library_dependency_graph(
            game_name, focus_mod_uid=focus_mod_uid
        )

    def reset_mods_db(self, game_id: str | None = None) -> None:
        """Reset mod list databases and clear internal cache."""
        self.db.reset_mods_db(game_id)
        from dunamodmanager.core.cache.memory_cache import memory_cache

        memory_cache.clear()

    def reset_dependency_db(self, game_id: str | None = None) -> None:
        """Reset dependency and requirements databases."""
        self.db.reset_dependency_db(game_id)

    def reset_download_history(self, game_id: str | None = None) -> None:
        """Reset download history database."""
        self.db.reset_download_history(game_id)

    def reset_entire_db(self, game_id: str | None = None) -> None:
        """Completely reset all database tables and internal caches."""
        self.db.reset_entire_db(game_id)
        from dunamodmanager.core.cache.memory_cache import memory_cache

        memory_cache.clear()

    def delete_mod_requirement(self, game_name: str, mod_uid: str, req_mod_uid: str) -> None:
        """Permanently delete/suppress a requirement link for a mod."""
        return self.dependency_service.delete_mod_requirement(game_name, mod_uid, req_mod_uid)

    def get_ignored_dependencies(self, game_name: str) -> list[dict[str, Any]]:
        """Return all requirement links currently marked as ignored."""
        return self.dependency_service.get_ignored_dependencies(game_name)

    def get_ignored_dependencies_summary(self, game_name: str) -> list[dict[str, Any]]:
        """
        Return a consolidated summary of ignored dependencies.

        Distinguishes between mods ignored altogether vs for specific mods.
        """
        return self.dependency_service.get_ignored_dependencies_summary(game_name)

    def set_ignored_dependency_for_all(
        self, game_name: str, req_mod_uid: str, is_ignored: bool
    ) -> None:
        """Ignore or un-ignore a target mod across all parent mods."""
        return self.dependency_service.set_ignored_dependency_for_all(
            game_name, req_mod_uid, is_ignored
        )

    def set_ignored_dependency_selective(
        self,
        game_name: str,
        req_mod_uid: str,
        ignored_parent_ids: list[str],
        all_parent_ids: list[str],
    ) -> None:
        """Set requirement is_ignored selectively for specific parent mods."""
        return self.dependency_service.set_ignored_dependency_selective(
            game_name, req_mod_uid, ignored_parent_ids, all_parent_ids
        )

    def set_optional_dependency_for_all(
        self, game_name: str, req_mod_uid: str, is_optional: bool = True
    ) -> None:
        """Mark or unmark a target mod as optional across all parent mods."""
        return self.dependency_service.set_optional_dependency_for_all(
            game_name, req_mod_uid, is_optional
        )

    def remove_ignored_dependency(self, game_name: str, mod_uid: str, req_mod_uid: str) -> None:
        """Un-ignore a requirement override."""
        return self.dependency_service.remove_ignored_dependency(game_name, mod_uid, req_mod_uid)

    # ── Missing Dependencies Analyzer ────────────────────────────────────
    def find_missing_dependencies(self, game_name: str) -> dict[str, Any]:
        """Analyze all requirements and return missing dependency groups with metrics."""
        return self.dependency_service.find_missing_dependencies(
            game_name, self.get_local_mods(game_name)
        )

    def find_dependency_conflicts(self, game_name: str) -> list[dict[str, Any]]:
        """Identify dependency conflicts including circular dependency chains."""
        return self.dependency_service.find_dependency_conflicts(
            game_name, self.get_local_mods(game_name)
        )

    def find_dependencies_overview(self, game_name: str) -> dict[str, Any]:
        """Comprehensive dependency inspection combining missing, conflicts, and overrides."""
        return self.dependency_service.find_dependencies_overview(
            game_name, self.get_local_mods(game_name)
        )

    # ── Profiles Management Facade ────────────────────────────────────────
    def get_profiles(self, game_name: str) -> list[dict[str, Any]]:
        """Get all profiles defined for a game."""
        return self.profile_service.get_profiles(game_name)

    def get_active_profile(self, game_name: str) -> dict[str, Any] | None:
        """Get the currently active profile for a game."""
        return self.profile_service.get_active_profile(game_name)

    def _get_deployment_lock(self, game_domain: str) -> threading.RLock:
        return self.db.get_deployment_lock(get_game_domain(game_domain))

    def create_profile(self, game_name: str, profile_id: str, name: str) -> None:
        """Create a new profile."""
        self.profile_service.create_profile(game_name, profile_id, name)

    def rename_profile(self, game_name: str, profile_id: str, new_name: str) -> None:
        """Rename an existing profile."""
        self.profile_service.rename_profile(game_name, profile_id, new_name)

    def activate_profile(
        self,
        game_name: str,
        profile_id: str,
        apply_loadout: bool = True,
        progress_callback: Callable[[int, int, str], None] | None = None,
        cancel_token: threading.Event | None = None,
    ) -> dict[str, Any] | None:
        """Activate a profile and optionally stage/enable mods to match state."""
        game_domain = get_game_domain(game_name)
        if hasattr(self, "launcher_service") and self.launcher_service.is_game_running(game_name):
            raise RuntimeError(f"Cannot switch profiles while '{game_name}' is running.")

        with self._get_deployment_lock(game_domain):
            if apply_loadout:
                res = self.profile_service.apply_profile_loadout(
                    game_name,
                    profile_id,
                    self,
                    progress_callback=progress_callback,
                    cancel_token=cancel_token,
                )
            else:
                res = None
                prior_active = self.profile_service.get_active_profile(game_domain)
                prior_pid = str(prior_active["profile_id"]) if prior_active else None
                if str(profile_id) != "default":
                    existing_ids = {
                        str(p["profile_id"]) for p in self.profile_service.get_profiles(game_domain)
                    }
                    if str(profile_id) not in existing_ids:
                        raise ValueError(
                            f"Profile '{profile_id}' does not exist for game '{game_domain}'."
                        )

                plugin = plugin_registry.find_plugin(game_domain)
                relinked_to_target = False
                if plugin is not None and hasattr(self, "deploy_order_service"):
                    self.deploy_order_service.relink_all_orders(
                        game_name, profile_id=profile_id, plugin=plugin
                    )
                    relinked_to_target = True

                try:
                    self.profile_service.activate_profile(game_name, profile_id)
                except Exception:
                    if (
                        relinked_to_target
                        and prior_pid
                        and prior_pid != str(profile_id)
                        and plugin is not None
                        and hasattr(self, "deploy_order_service")
                    ):
                        try:
                            self.deploy_order_service.relink_all_orders(
                                game_name, profile_id=prior_pid, plugin=plugin
                            )
                        except Exception as rollback_err:
                            logger.error(
                                "Failed rolling back deployed order to profile '%s' after "
                                "profile activation failure: %s",
                                prior_pid,
                                rollback_err,
                            )
                    raise

            return res

    def duplicate_profile(self, game_name: str, profile_id: str, new_name: str) -> str:
        """Duplicate an existing profile with a new name."""
        return self.profile_service.duplicate_profile(game_name, profile_id, new_name)

    def delete_profile(self, game_name: str, profile_id: str) -> None:
        """Delete a profile."""
        self.profile_service.delete_profile(game_name, profile_id)

    def export_profile(
        self,
        game_name: str,
        profile_id: str,
        file_path: Any,
        *,
        expected_revision: Any | None = None,
        overwrite: bool | None = None,
    ) -> Any:
        """Export a profile and its mod states to a JSON file."""
        return self.profile_service.export_profile(
            game_name,
            profile_id,
            file_path,
            expected_revision=expected_revision,
            overwrite=overwrite,
        )

    def import_profile(self, game_name: str, file_path: Any) -> str:
        """Import a profile from a JSON file, MO2 modlist, or archive."""
        local_mods = self.get_local_mods(game_name)
        new_pid, _ = self.profile_service.import_profile_detailed(
            game_name, file_path, local_mods=local_mods
        )
        return new_pid

    def import_profile_detailed(
        self, game_name: str, file_path: Any, local_mods: list[dict[str, Any]] | None = None
    ) -> tuple[str, Any]:
        """Import a profile in any supported format with detailed result summary."""
        if local_mods is None:
            local_mods = self.get_local_mods(game_name)
        return self.profile_service.import_profile_detailed(
            game_name, file_path, local_mods=local_mods
        )

    def import_profile_from_text(
        self,
        game_name: str,
        text: str,
        profile_name: str | None = None,
        local_mods: list[dict[str, Any]] | None = None,
    ) -> tuple[str, Any]:
        """Import a profile by parsing a list of URLs or freeform text."""
        if local_mods is None:
            local_mods = self.get_local_mods(game_name)
        return self.profile_service.import_profile_from_text(
            game_name, text, profile_name=profile_name, local_mods=local_mods
        )

    def save_current_loadout_to_profile(self, game_name: str, profile_id: str) -> None:
        """Save the current enabled/staged status of all local mods into a profile."""
        self.profile_service.save_current_loadout_to_profile(
            game_name, profile_id, self.get_local_mods(game_name)
        )

    def update_profile_mod_state(
        self,
        game_name: str,
        profile_id: str,
        mod_uid: str,
        file_name: str,
        status: str,
    ) -> None:
        """Update a single mod state mapping in a profile."""
        self.profile_service.update_profile_mod_state(
            game_name, profile_id, mod_uid, file_name, status
        )

    # ── User Tags Facade ──────────────────────────────────────────────────
    def create_tag(
        self,
        game_name: str,
        name: str,
        color: str = "#3584e4",
        description: str = "",
        is_hidden: bool | int = False,
    ) -> str:
        """Create a custom user tag and return its ID."""
        return self.db.tags.create_tag(
            get_game_domain(game_name),
            name,
            color,
            description,
            is_hidden=is_hidden,
        )

    def update_tag(
        self,
        game_name: str,
        tag_id: str,
        name: str | None = None,
        color: str | None = None,
        description: str | None = None,
        is_hidden: bool | int | None = None,
    ) -> None:
        """Update an existing custom tag."""
        self.db.tags.update_tag(
            get_game_domain(game_name),
            tag_id,
            name=name,
            color=color,
            description=description,
            is_hidden=is_hidden,
        )

    def get_tags(self, game_name: str, include_internal: bool = False) -> list[dict[str, Any]]:
        """Get all custom tags for a game."""
        return [
            dict(r)
            for r in self.db.tags.get_tags(
                get_game_domain(game_name), include_internal=include_internal
            )
        ]

    def ensure_troubleshooting_tags(self, game_name: str) -> None:
        """Ensure standardized internal troubleshooting tags exist for a game."""
        self.db.ensure_troubleshooting_tags(get_game_domain(game_name))

    def delete_tag(self, game_name: str, tag_id: str) -> None:
        """Delete a custom tag and its assignments."""
        self.db.tags.delete_tag(get_game_domain(game_name), tag_id)

    def add_mod_tag(self, game_name: str, mod_uid: str, tag_id: str) -> None:
        """Assign a tag to a mod."""
        self.db.tags.add_mod_tag(get_game_domain(game_name), mod_uid, tag_id)

    def remove_mod_tag(self, game_name: str, mod_uid: str, tag_id: str) -> None:
        """Remove a tag assignment from a mod."""
        self.db.tags.remove_mod_tag(get_game_domain(game_name), mod_uid, tag_id)

    def get_tags_for_mod(
        self, game_name: str, mod_uid: str, include_internal: bool = False
    ) -> list[dict[str, Any]]:
        """Get all tags assigned to a specific mod."""
        return [
            dict(r)
            for r in self.db.tags.get_tags_for_mod(
                get_game_domain(game_name), mod_uid, include_internal=include_internal
            )
        ]

    def get_all_mod_tags(
        self, game_name: str, include_internal: bool = False
    ) -> dict[str, list[dict[str, Any]]]:
        """Get all mod tags keyed by mod_uid."""
        return self.db.tags.get_all_mod_tags_for_game(
            get_game_domain(game_name), include_internal=include_internal
        )

    def add_mod_tags_batch(self, game_name: str, mod_uids: list[str], tag_id: str) -> None:
        """Assign a tag to multiple mods in a single transaction."""
        self.db.tags.add_mod_tags_batch(get_game_domain(game_name), mod_uids, tag_id)

    def remove_mod_tags_batch(self, game_name: str, mod_uids: list[str], tag_id: str) -> None:
        """Remove a tag assignment from multiple mods in a single transaction."""
        self.db.tags.remove_mod_tags_batch(get_game_domain(game_name), mod_uids, tag_id)

    # ── Update Ignore Facade ──────────────────────────────────────────────
    def is_mod_update_ignored(
        self, game_name: str, mod_uid: str, candidate_version: str | None = None
    ) -> bool:
        """Check if updates are ignored for a mod."""
        return self.update_service.is_update_ignored(game_name, mod_uid, candidate_version)

    def set_mod_update_ignored(
        self,
        game_name: str,
        mod_uid: str,
        ignored_version: str = "",
        ignored: bool = True,
    ) -> None:
        """Mark or unmark updates as ignored for a mod."""
        self.update_service.set_update_ignored(game_name, mod_uid, ignored_version, ignored)

    def toggle_mod_update_ignored(self, game_name: str, mod_uid: str) -> bool:
        """Toggle update ignore status for a mod and return the new state."""
        ignored_map = self.get_all_ignored_updates(game_name)
        has_rule = str(mod_uid) in ignored_map
        new_val = not has_rule
        self.set_mod_update_ignored(game_name, mod_uid, ignored=new_val)
        return new_val

    def get_all_ignored_updates(self, game_name: str) -> dict[str, str]:
        """Get all ignored updates for a game."""
        return self.update_service.get_all_ignored_updates(game_name)

    # ── Zombie Record Cleanup Facade ──────────────────────────────────────
    def cleanup_zombie_records(self, game_name: str) -> dict[str, int]:
        """Clean up orphaned dependency and override records for a game."""
        return self.repair_service.cleanup_zombie_records(game_name)

    def cleanup_partial_downloads(self, max_age_seconds: int = 0) -> int:
        """Sweep and delete uncleaned partial download files."""
        from dunamodmanager.core.cleanup import cleanup_partial_downloads

        return cleanup_partial_downloads(max_age_seconds=max_age_seconds)

    def download_mod(
        self,
        game_domain: str,
        mod_uid: str,
        file_id: str | None = None,
        expected_filename: str | None = None,
        url: str | None = None,
    ) -> Any:
        """Queue a mod download via the downloader or Nexus API."""
        from dunamodmanager.core.downloader import GameDownloadInProgressError, downloader

        resolved_domain = get_game_domain(game_domain)
        if downloader.is_game_blocked(resolved_domain) is True:
            raise GameDownloadInProgressError(resolved_domain)

        identity = self.provider_identity_service.require(game_domain, mod_uid)
        if downloader.is_game_blocked(identity.game_domain) is True:
            raise GameDownloadInProgressError(identity.game_domain)
        reference = (
            ProviderModReference(identity.game_domain, identity.source, identity.provider_mod_id)
            if identity.provider_mod_id is not None
            else None
        )
        str_fid = str(file_id) if file_id is not None else ""
        download_dir = self.config.get_game_download_dir(identity.game_domain)
        if str_fid:
            from dunamodmanager.core.archive_publication import find_existing_archive

            existing_file = find_existing_archive(
                self.db, download_dir, identity.game_domain, identity.mod_uid, str_fid
            )
            if existing_file:
                raise ValueError(f"File already downloaded: {existing_file}")
        if not url and str_fid and identity.source == ModSourceType.NEXUS:
            links = self.nexus_client.get_download_link(
                identity.game_domain, identity.provider_mod_id, str_fid
            )
            url = links[0].get("URI") if links else None
        if url:
            if self._defer_nexus_download_info:
                self.configure_nexus_fetch_queue()
            queue = self.nexus_fetch_queue
            if (
                self.config.nexus_download_fetch_queue_enabled is not True
                or identity.source != ModSourceType.NEXUS
            ):
                queue = None

            def accepted(_job: Any) -> None:
                _job.deferred_information = False
                if (
                    self.config.nexus_download_fetch_queue_enabled is not True
                    or identity.source != ModSourceType.NEXUS
                ):
                    return
                live_queue = self.nexus_fetch_queue
                if live_queue is None:
                    return
                meta = self.db.get_mod_metadata(identity.game_domain, identity.mod_uid)
                deferred = live_queue.begin(
                    identity.game_domain,
                    identity.mod_uid,
                    str_fid,
                    metadata=meta is None
                    or not meta["name"]
                    or meta["category_id"] is None
                    or meta["version"] is None
                    or meta["name"] == f"Mod {identity.mod_uid}",
                    requirements=bool(self.config.refetch_requirements_on_update),
                    policy="update",
                    interest_id=_job.request_id,
                )
                _job.deferred_information = bool(deferred)

            def progress(job: Any) -> None:
                if job.cancelled or str(job.status) in ("Error", "Cancelled"):
                    if live_queue := self.nexus_fetch_queue:
                        live_queue.remove_interest(
                            identity.game_domain,
                            identity.mod_uid,
                            str_fid,
                            interest_id=job.request_id,
                        )

            admission = (
                {"on_accepted": accepted, "on_progress": progress, "on_error": progress}
                if queue is not None
                else {}
            )
            meta_row = self.db.get_mod_metadata(identity.game_domain, identity.mod_uid)
            title = (
                str(meta_row["name"])
                if meta_row is not None and meta_row["name"]
                else expected_filename or identity.mod_uid
            )
            if reference is not None:
                from dunamodmanager.core.services.provider_download import queue_provider_download

                return queue_provider_download(
                    downloader,
                    db=self.db,
                    download_dir=download_dir,
                    game_domain=identity.game_domain,
                    mod_uid=identity.mod_uid,
                    file_id=str_fid,
                    download_url=url,
                    title=title,
                    expected_filename=expected_filename,
                    reference=reference,
                    is_premium=True,
                    **admission,
                )
            return downloader.queue_download(
                game_domain=identity.game_domain,
                mod_uid=identity.mod_uid,
                file_id=str_fid,
                url=url,
                expected_filename=expected_filename,
                reference=reference,
                database=self.db,
                download_dir=download_dir,
                **admission,
            )
        return None

    def register_post_launch_cleanup(self, delay_seconds: float = 2.0) -> threading.Thread:
        """Register post-launch background cleanup sequence."""
        from dunamodmanager.core.cleanup import register_post_launch_cleanup

        return register_post_launch_cleanup(self.db, delay_seconds=delay_seconds)

    # -------------------------------------------------------------------------
    # Modding Tools Facade
    # -------------------------------------------------------------------------

    def get_registered_tools(self, game_name: str) -> list[Tool]:
        """Returns all registered modding tools for a game."""
        game_id = get_game_domain(game_name)
        return self._db.tools.list_tools(game_id)

    def get_tool(self, game_name: str, tool_id: str) -> Tool | None:
        """Retrieves a single registered tool by identifier."""
        game_id = get_game_domain(game_name)
        return self._db.tools.get_tool(game_id, tool_id)

    def resolve_registered_tool(self, game_name: str, tool_id: str) -> Tool | None:
        """Use an exact tool ID or an unambiguous saved registration for a preset ID."""
        game_id = get_game_domain(game_name)
        exact = self._db.tools.get_tool(game_id, tool_id)
        if exact is not None:
            return exact
        matches = self.tool_discovery_service.get_preset_registrations(game_id, tool_id)
        if len(matches) > 1:
            raise ValueError(
                translate("ui.troubleshooting.toasts.multiple_tool_registrations", tool_id=tool_id)
            )
        return matches[0] if matches else None

    def save_tool(self, tool: Tool) -> None:
        """Saves or updates a modding tool registration."""
        self.mod_service.save_tool(tool)

    def delete_tool(self, game_name: str, tool_id: str) -> bool:
        """Deletes a modding tool registration."""
        game_id = get_game_domain(game_name)
        return self.mod_service.delete_tool(game_id, tool_id)

    def get_tools_for_mod(self, game_name: str, mod_uid: str) -> list[Tool]:
        """Returns all tools associated with an installed mod."""
        game_id = get_game_domain(game_name)
        return self._db.tools.get_tools_for_mod(game_id, mod_uid)

    def discover_candidate_tools_for_mod(
        self,
        game_name: str,
        mod_uid: str,
        mod_name: str,
        has_deployable_files: bool | None = None,
        *,
        staging_dir: Path | None = None,
        staging_index: Any | None = None,
    ) -> list[Tool]:
        """Auto-discovers candidate tools from an installed mod's staging files."""
        game_id = get_game_domain(game_name)
        if staging_dir is None:
            from dunamodmanager.core.staging import get_mod_staging_dir

            staging_dir = get_mod_staging_dir(
                game_id, mod_uid, mod_name, staging_index=staging_index
            )
        return self.tool_discovery_service.discover_tools_in_staging(
            game_id,
            mod_uid,
            mod_name,
            staging_dir,
            has_deployable_files=has_deployable_files,
        )

    def discover_all_staged_tools(self, game_name: str) -> list[Tool]:
        """Fast auto-discovery of candidate tools from all staged mods for a game."""
        game_id = get_game_domain(game_name)
        return self.tool_discovery_service.discover_all_staged_tools(game_id)

    def discover_candidate_tools_in_directory(
        self, game_name: str, directory_path: Path | str
    ) -> list[Tool]:
        """Auto-discovers candidate tools from an external standalone directory."""
        game_id = get_game_domain(game_name)
        dir_obj = Path(directory_path) if isinstance(directory_path, str) else directory_path
        return self.tool_discovery_service.discover_tools_in_directory(game_id, dir_obj)

    def get_recommended_tools(self, game_name: str) -> list[PreconfiguredTool]:
        """Returns all pre-configured/recommended tools for a game."""
        game_id = get_game_domain(game_name)
        return self.tool_discovery_service.get_recommended_tools(game_id)

    def is_tool_system_configured(self, game_name: str) -> bool:
        """Determines if modding tools are configured or registered for the game."""
        game_id = get_game_domain(game_name)
        if hasattr(self, "tool_discovery_service") and self.tool_discovery_service:
            return self.tool_discovery_service.is_tool_system_configured(game_id)
        return False

    def get_uninstalled_recommended_tools(
        self,
        game_name: str,
        registered_tools: list[Tool] | None = None,
        installed_mod_summaries: list[dict[str, Any]] | None = None,
    ) -> list[PreconfiguredTool]:
        """Returns recommended tools for a game that are not yet installed locally."""
        game_id = get_game_domain(game_name)
        if registered_tools is None:
            registered_tools = self._db.tools.list_tools(game_id)
        if installed_mod_summaries is None:
            installed_mod_summaries = self._db.get_installed_mod_summaries(game_id)
        return self.tool_discovery_service.get_uninstalled_recommended_tools(
            game_id,
            registered_tools=registered_tools,
            installed_mod_summaries=installed_mod_summaries,
        )

    def launch_tool(
        self, game_name: str, tool_id: str, *, tool_override: Tool | None = None
    ) -> subprocess.Popen[bytes]:
        """Prepare saved or unsaved tools on a worker without persisting overrides.

        Returns the dispatched process, not verified Windows-child readiness.
        Observe tool_runner_service state/events for completion and log failures.
        """
        game_id = get_game_domain(game_name)
        tool = (
            tool_override
            if tool_override is not None
            else self._db.tools.get_tool(game_id, tool_id)
        )
        if tool is not None and (tool.game_id != game_id or tool.tool_id != tool_id):
            raise ValueError("Tool override identity does not match the requested game/tool")
        if tool is not None:
            ToolRunnerType(tool.runner_type)
            ToolDeploymentStrategy(tool.deployment_strategy)
            if not tool.tool_id or not tool.executable_path.strip():
                raise ValueError("Tool identity and executable path are required")
        if not tool:
            raise KeyError(f"Tool '{tool_id}' is not registered for game '{game_name}'.")

        tool = replace(tool)
        plugin = plugin_registry.get_plugin(game_id)
        deployment_root = plugin.deployment_root
        steam_app_id = plugin.steam_app_id
        if tool.runner_type == ToolRunnerType.PROTON and not steam_app_id and deployment_root:
            steam_app_id = self.launcher_service._detect_steam_app_id(Path(deployment_root))

        staging_dir = None
        if tool.is_mod_backed and tool.mod_uid:
            from dunamodmanager.core.config import config
            from dunamodmanager.core.staging import get_mod_staging_dir

            # Query real mod name from metadata (preventing tool custom display name mismatch)
            mod_meta = self._db.get_mod_metadata(game_id, tool.mod_uid)
            mod_name = mod_meta["name"] if mod_meta and "name" in mod_meta.keys() else ""
            candidate_dir = get_mod_staging_dir(game_id, tool.mod_uid, mod_name)
            if (candidate_dir / tool.executable_path).exists():
                staging_dir = candidate_dir
            else:
                staging_root = config.get_game_staging_dir(game_id)
                if staging_root.exists() and staging_root.is_dir():
                    for p in staging_root.iterdir():
                        if p.is_dir() and p.name.endswith(f"_{tool.mod_uid}"):
                            if (p / tool.executable_path).exists():
                                staging_dir = p
                                break
                if not staging_dir:
                    staging_dir = candidate_dir

        from copy import copy

        from dunamodmanager.core.services.tool_arguments import expand_tool_arguments

        context = copy(plugin)
        context.steam_app_id = steam_app_id
        tool = expand_tool_arguments(context, tool)
        return self.tool_runner_service.launch_tool(
            tool,
            deployment_root=deployment_root,
            staging_dir=staging_dir,
            steam_app_id=steam_app_id,
            plugin=context,
        )

    def check_tool_system_health(self, game_name: str) -> dict[str, Any]:
        """Checks Protontricks and Steam runtime readiness for tool execution."""
        game_id = get_game_domain(game_name)
        plugin = plugin_registry.get_plugin(game_id)
        dep_root = plugin.deployment_root

        protontricks_ready = self.tool_runner_service.is_protontricks_available()
        protontricks_path = self.tool_runner_service.get_protontricks_path()
        flatpak_steam = self.tool_runner_service.is_flatpak_steam(dep_root)
        configured_tools = self._db.tools.list_tools(game_id)

        return {
            "protontricks_available": protontricks_ready,
            "protontricks_path": str(protontricks_path) if protontricks_path else None,
            "flatpak_steam": flatpak_steam,
            "tools_count": len(configured_tools),
        }

    # ── Adult Content & System Tag Facade ────────────────────────────────
    def ensure_system_tag(
        self,
        game_name: str,
        tag_id: str,
        name: str,
        color: str = "#e01b24",
        description: str = "",
    ) -> None:
        """Ensure a system tag exists for a game."""
        self.db.ensure_system_tag(get_game_domain(game_name), tag_id, name, color, description)

    def is_mod_adult(self, game_name: str, mod_uid: str) -> bool:
        """Check if a mod is flagged as adult content."""
        return self.db.is_mod_adult(get_game_domain(game_name), str(mod_uid))

    def set_mod_adult_status(self, game_name: str, mod_uid: str, is_adult: bool) -> None:
        """Set adult content status for a mod and manage system_adult tag."""
        domain = get_game_domain(game_name)
        self.db.set_mod_adult_status(domain, str(mod_uid), is_adult)
        if is_adult:
            self.db.ensure_system_tag(
                domain, "system_adult", "Adult", "#e01b24", "Nexus Mods adult content"
            )
            self.db.add_mod_tag(domain, str(mod_uid), "system_adult")
        else:
            self.db.remove_mod_tag(domain, str(mod_uid), "system_adult")

    # ── Nexus Endorsements & Tracking Facade ──────────────────────────────
    def endorse_mod(
        self, game_name: str, mod_uid: str, version: str | None = None
    ) -> dict[str, Any] | None:
        """Endorse a mod on Nexus Mods."""
        domain = get_game_domain(game_name)
        identity = self.provider_identity_service.require(domain, mod_uid)
        if identity.source != ModSourceType.NEXUS:
            return None
        return self.api.endorse_mod(domain, int(str(identity.provider_mod_id)), version)

    def abstain_mod(
        self, game_name: str, mod_uid: str, version: str | None = None
    ) -> dict[str, Any] | None:
        """Abstain from endorsing a mod on Nexus Mods."""
        domain = get_game_domain(game_name)
        identity = self.provider_identity_service.require(domain, mod_uid)
        if identity.source != ModSourceType.NEXUS:
            return None
        return self.api.abstain_mod(domain, int(str(identity.provider_mod_id)), version)

    def track_mod(self, game_name: str, mod_uid: str) -> dict[str, Any] | None:
        """Track a mod on Nexus Mods."""
        domain = get_game_domain(game_name)
        identity = self.provider_identity_service.require(domain, mod_uid)
        if identity.source != ModSourceType.NEXUS:
            return None
        return self.api.track_mod(domain, int(str(identity.provider_mod_id)))

    def untrack_mod(self, game_name: str, mod_uid: str) -> dict[str, Any] | None:
        """Untrack a mod on Nexus Mods."""
        domain = get_game_domain(game_name)
        identity = self.provider_identity_service.require(domain, mod_uid)
        if identity.source != ModSourceType.NEXUS:
            return None
        return self.api.untrack_mod(domain, int(str(identity.provider_mod_id)))

    # ── Staging Customization & Recipes Facade ─────────────────────────
    def get_staging_recipe(
        self, game_name: str, mod_uid: str, profile_id: str = "", variant_key: str = ""
    ) -> StagingRecipe | None:
        """Fetch exact staging recipe matching (game, mod, profile)."""
        domain = get_game_domain(game_name)
        return self.staging_recipe_service.get_recipe(
            domain, str(mod_uid), profile_id=profile_id, variant_key=variant_key
        )

    def resolve_staging_recipe(
        self,
        game_name: str,
        mod_uid: str,
        profile_id: str = "",
        title: str = "",
        file_name: str = "",
    ) -> StagingRecipe | None:
        """Resolve effective staging recipe, checking profile-specific override first."""
        domain = get_game_domain(game_name)
        return self.staging_recipe_service.resolve_recipe(
            domain, str(mod_uid), profile_id=profile_id, title=title, file_name=file_name
        )

    def has_multiple_files_for_mod(self, game_name: str, mod_uid: str) -> bool:
        """Check if a mod has multiple associated files in local storage/database."""
        domain = get_game_domain(game_name)
        return self._db.count_local_files_for_mod(domain, str(mod_uid)) > 1

    def save_staging_recipe(self, recipe: StagingRecipe) -> None:
        """Persist or update a staging recipe."""
        self.staging_recipe_service.save_recipe(recipe)

    def delete_staging_recipe(
        self, game_name: str, mod_uid: str, profile_id: str = "", variant_key: str = ""
    ) -> bool:
        """Delete an exact staging recipe."""
        domain = get_game_domain(game_name)
        return self.staging_recipe_service.delete_recipe(
            domain, str(mod_uid), profile_id=profile_id, variant_key=variant_key
        )

    def promote_staging_recipe_to_global(
        self,
        recipe: StagingRecipe,
        *,
        delete_profile_id: str,
        delete_variant_key: str,
    ) -> None:
        """Atomically replace a profile override with a global staging recipe."""
        self.staging_recipe_service.promote_recipe_to_global(
            recipe,
            delete_profile_id=delete_profile_id,
            delete_variant_key=delete_variant_key,
        )

    def delete_all_mod_staging_recipes(self, game_name: str, mod_uid: str) -> int:
        """Delete all staging recipes (global and profile overrides) for a mod."""
        domain = get_game_domain(game_name)
        return self.staging_recipe_service.delete_all_mod_recipes(domain, str(mod_uid))

    def apply_recipe_to_staging(self, staging_dir: Path, recipe: StagingRecipe) -> list[Path]:
        """Apply a declarative recipe to a staging directory."""
        return self.staging_recipe_service.apply_recipe_to_staging(staging_dir, recipe)

    def evaluate_recipe_drift(
        self,
        *args: Any,
        **kwargs: Any,
    ) -> RecipeDriftResult:
        """Evaluate an existing recipe against a newly downloaded mod version archive."""
        return self.staging_recipe_service.evaluate_recipe_drift(*args, **kwargs)

    def evaluate_update_drift(
        self,
        recipe: StagingRecipe,
        new_archive_files: list[str],
        new_fomod_config: Any | None = None,
    ) -> RecipeDriftResult:
        """Evaluate an existing recipe against a newly downloaded mod version archive."""
        return self.staging_recipe_service.evaluate_update_drift(
            recipe, new_archive_files, new_fomod_config=new_fomod_config
        )

    def reextract_and_apply_recipe(
        self,
        staging_dir: Path,
        archive_path: Path,
        recipe: StagingRecipe | None = None,
        existing_recipe: StagingRecipe | None = None,
    ) -> list[Path]:
        """
        Safely re-extract an archive into staging, preserving user custom files
        and applying recipe.
        """
        return self.staging_recipe_service.reextract_and_apply_recipe(
            staging_dir, archive_path, recipe=recipe, existing_recipe=existing_recipe
        )

    def apply_and_save_recipe(
        self,
        recipe: StagingRecipe,
        staging_dir: Path,
        archive_path: Path | None,
        *,
        title: str,
        file_name: str,
        deploy: bool = False,
        replace_profile_override: bool = False,
    ) -> RecipeChangeResult:
        """Apply a recipe to staging, refresh deployment if needed, and save atomically."""
        return self.staging_recipe_service.apply_and_save_recipe(
            recipe,
            staging_dir,
            archive_path,
            title=title,
            file_name=file_name,
            deploy=deploy,
            replace_profile_override=replace_profile_override,
        )

    def reset_mod_configuration(
        self,
        game_name: str,
        mod_uid: str,
        staging_dir: Path,
        archive_path: Path,
        *,
        title: str,
        file_name: str,
    ) -> RecipeChangeResult:
        """Reset a mod variant's staging recipe and restore pristine or auto-transformed layout."""
        return self.staging_recipe_service.reset_mod_configuration(
            game_name,
            str(mod_uid),
            staging_dir,
            archive_path,
            title=title,
            file_name=file_name,
        )

    def get_standard_roots(self, game_name: str) -> set[str]:
        """Return lowercase standard staging root folders derived from the game plugin."""
        return self.staging_recipe_service.get_standard_roots(game_name)

    def detect_variant_folders(
        self,
        staging_dir: Path,
        accepted_roots: set[str] | None = None,
        game_id: str | None = None,
    ) -> list[str]:
        """Detect top-level variant subfolders (e.g. body refits) in a staging directory."""
        return self.staging_recipe_service.detect_variant_folders(
            staging_dir, accepted_roots=accepted_roots, game_id=game_id
        )

    def get_suggested_deployment_targets(self, game_name: str) -> list[str]:
        """Inspect game plugin deployment rules and return candidate deployment directories."""
        plugin = plugin_registry.find_plugin(game_name)
        if not plugin:
            return []
        return plugin.get_suggested_deployment_targets()

    def get_subfolder_preferred_targets(self, game_name: str) -> set[str]:
        """Return target directories where mods are typically wrapped in a per-mod subfolder."""
        plugin = plugin_registry.find_plugin(game_name)
        if not plugin:
            return set()
        return plugin.get_subfolder_preferred_targets()
