"""Disposable inputs and real engine ownership for benchmark drivers.

Environment contexts mutate process-wide configuration and must run serially.
Call construction, preparation, lifecycle operations and cleanup off the GTK loop.
"""

from __future__ import annotations

import os
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from functools import wraps
from inspect import unwrap
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from docker.scenarios.scenario_lib.benchmark_phases import phase
from docker.scenarios.scenario_lib.identities import scenario_mod_uid
from docker.scenarios.scenario_lib.stress_generator import generate_stress_catalog
from dunamodmanager.core.dev.archive_builder import build_scenario_archive
from dunamodmanager.core.dev.catalog import ScenarioCatalog
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.parser import clear_game_domain_cache
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentRule, DeployOrderConfig
from dunamodmanager.core.state import StateManager

if TYPE_CHECKING:
    from dunamodmanager.core.db.manager import DatabaseManager
    from dunamodmanager.core.manager import ModManager
    from dunamodmanager.core.services.batch_mod_service import BatchResult


def benchmark_plugin(game_dir: Path, game_id: str = "benchgame") -> BaseGamePlugin:
    """Configure an ordinary, clonable plugin instead of overriding dataclass init."""
    return BaseGamePlugin(
        game_id=game_id,
        domain_name=game_id,
        display_name="Benchmark Game",
        exe_names=["bench.exe"],
        deployment_root=game_dir,
        deployment_rules=[
            DeploymentRule(pattern="DMM_SCENARIO.txt", strategy="ignore"),
            DeploymentRule(pattern="**", strategy="symlink"),
        ],
        deploy_order=DeployOrderConfig(
            enabled=True,
            target_patterns=["archive/pc/mod/*.archive", "**/*.archive"],
            prefix_format="{index:04d}_",
            step_size=10,
        ),
    )


def require_complete(result: BatchResult, expected: int) -> BatchResult:
    """Reject failed or incomplete work before publishing benchmark timings."""
    if result.failed or len(result.successful) != expected:
        error = result.failed[0][1] if result.failed else None
        raise RuntimeError(
            f"Benchmark batch incomplete: {len(result.successful)}/{expected} succeeded, "
            f"{len(result.failed)} failed"
        ) from error
    return result


@dataclass
class BenchmarkEnvironment:
    root: Path
    plugin: BaseGamePlugin
    db: DatabaseManager
    manager: ModManager
    profile_id: str = "default"
    catalog: ScenarioCatalog | None = None
    identities: dict[int, str] = field(default_factory=dict)
    archives: dict[tuple[int, int], Path] = field(default_factory=dict)
    items: list[tuple[str, str, str]] = field(default_factory=list)
    _staged_dirs: dict[int, Path] | None = field(default=None, repr=False)

    @property
    def game_id(self) -> str:
        return self.plugin.domain_name

    @property
    def staged_dirs(self) -> dict[int, Path]:
        if self._staged_dirs is not None:
            return self._staged_dirs
        if self.catalog is None:
            return {}
        from dunamodmanager.core.staging import get_mod_staging_dir

        self._staged_dirs = {
            mod.mod_id: get_mod_staging_dir(self.game_id, uid, title, file_name=name)
            for mod, (uid, title, name) in zip(self.catalog.mods, self.items, strict=True)
        }
        return self._staged_dirs

    @phase("fixture.prepare")
    def prepare(
        self, count: int = 100, extract_mode: str = "mock", catalog: ScenarioCatalog | None = None
    ) -> tuple[ScenarioCatalog, dict[tuple[int, int], Path], float, float]:
        """Seed identities, requirements, archive ownership and active-profile inputs.

        Mock mode empties ZIP layout members at the input boundary. Real mode
        retains catalog bytes, including tiny sparse markers, without expansion.
        Both modes extract real ZIPs using the production batch API.
        """
        if extract_mode not in {"mock", "real"}:
            raise ValueError(f"Invalid extract_mode: {extract_mode!r}")
        if self.catalog is not None:
            raise RuntimeError("Benchmark environment already prepared")
        t0 = time.perf_counter()
        catalog = catalog or generate_stress_catalog(count=count, game_domain=self.game_id)
        if catalog.game_domain != self.game_id:
            raise ValueError("Catalog does not belong to benchmark game")
        self.catalog = catalog
        self.identities = {
            mod.mod_id: scenario_mod_uid(self.db, self.game_id, mod.mod_id, deterministic=True)
            for mod in catalog.mods
        }
        t_catalog = time.perf_counter() - t0
        t0 = time.perf_counter()
        from dunamodmanager.core.config import config

        download_dir = config.get_game_download_dir(self.game_id)
        download_dir.mkdir(parents=True, exist_ok=True)
        for mod in catalog.mods:
            revision = mod.get_revision("installed")
            if revision is None or not revision.files:
                raise ValueError(f"Missing installed fixture file for {mod.mod_id}")
            file = revision.files[0]
            archive = download_dir / file.file_name
            payload_file = (
                replace(file, layout=dict.fromkeys(file.layout, ""))
                if extract_mode == "mock"
                else file
            )
            build_scenario_archive(archive, mod.mod_id, payload_file, mod_name=mod.name)
            self.archives[mod.mod_id, file.file_id] = archive
            self.items.append((self.identities[mod.mod_id], mod.name, file.file_name))
        t_archives = time.perf_counter() - t0
        t0 = time.perf_counter()
        with self.db.get_connection():
            for mod, (uid, _, file_name) in zip(catalog.mods, self.items, strict=True):
                revision = mod.get_revision("installed")
                assert revision is not None
                file = revision.files[0]
                self.db.save_mod_metadata(
                    self.game_id,
                    uid,
                    {"name": mod.name, "author": mod.author, "version": file.version},
                )
                self.db.save_downloaded_archive(
                    self.game_id,
                    uid,
                    str(file.file_id),
                    file_name,
                    self.archives[mod.mod_id, file.file_id].stat().st_size,
                    "",
                )
                self.db.save_local_file(self.game_id, uid, file_name, str(ModStatus.DOWNLOADED))
                self.db.save_mod_requirements(
                    self.game_id,
                    uid,
                    [
                        {
                            "req_mod_uid": self.identities[req.mod_id],
                            "req_mod_name": req.mod_name,
                            "notes": req.notes,
                            "url": req.url,
                            "is_external": req.is_external,
                        }
                        for req in revision.requirements
                    ],
                )
        from dunamodmanager.core.staging import get_mod_staging_dir

        self._staged_dirs = {
            mod.mod_id: get_mod_staging_dir(self.game_id, uid, title, file_name=name)
            for mod, (uid, title, name) in zip(catalog.mods, self.items, strict=True)
        }
        return catalog, self.archives, t_archives, t_catalog + time.perf_counter() - t0

    @phase("fixture.stage")
    def stage(self) -> BatchResult:
        return require_complete(
            self.manager.stage_mods_batch(
                self.game_id, self.items, sync_profile_id=self.profile_id
            ),
            len(self.items),
        )

    @phase("fixture.enable")
    def enable(self) -> BatchResult:
        return require_complete(
            self.manager.enable_mods_batch(self.game_id, self.items, profile_id=self.profile_id),
            len(self.items),
        )

    @phase("fixture.disable")
    def disable(self) -> BatchResult:
        return require_complete(
            self.manager.disable_mods_batch(self.game_id, self.items, profile_id=self.profile_id),
            len(self.items),
        )

    @phase("fixture.delete")
    def delete(self) -> BatchResult:
        # Empty titles request full parent deletion, including metadata/archives.
        items = [(uid, "", file_name) for uid, _, file_name in self.items]
        return require_complete(self.manager.delete_mods_batch(self.game_id, items), len(items))


@contextmanager
def benchmark_environment(game_id: str = "benchgame") -> Iterator[BenchmarkEnvironment]:
    """Own temporary paths, config/state, registry, services and DB connections.

    Callers must finish their operations before exiting this serial context.
    UI operation cancellation/worker containment belongs to the loop observer.
    """
    if os.environ.get("DMM_DEV_CONTAINER") != "1" and os.environ.get("DMM_DEV_ALLOW_HOST") != "1":
        raise RuntimeError(
            "Benchmark environment requires the container or explicit sandbox override"
        )
    from dunamodmanager.core.cleanup import start_deferred_cleanup_pipeline_async
    from dunamodmanager.core.config import AppConfig, config
    from dunamodmanager.core.db.manager import DatabaseManager
    from dunamodmanager.core.manager import ModManager
    from dunamodmanager.core.plugins.registry import plugin_registry
    from dunamodmanager.core.services import post_download_service

    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        temp_config_dir = root / "config"
        temp_config_dir.mkdir(parents=True, exist_ok=True)
        # Construct defaults without loading mutable container settings or creating
        # directories at the process-wide XDG paths. Keep the singleton identity:
        # services already holding it must see the same isolated configuration.
        with patch.dict(
            os.environ,
            {
                "XDG_DATA_HOME": str(root / "data"),
                "XDG_CACHE_HOME": str(root / "cache"),
            },
        ):
            isolated = AppConfig(
                config_dir=temp_config_dir,
                state_manager=StateManager(root / "state", read_only=True),
                read_only=True,
            )
        isolated.read_only = False
        isolated.state = StateManager(root / "state")
        isolated.db_path = root / "benchmark.sqlite"
        isolated.staging_root = root / "staging"
        isolated.downloaded_mods_root = root / "downloads"
        from dunamodmanager.core.i18n import set_locale

        stack.callback(set_locale, config.locale)
        stack.enter_context(patch.dict(config.__dict__, isolated.__dict__, clear=True))
        config._ensure_dirs()
        config.state.set_active_game_id(game_id, auto_save=False)

        # Indirect staging fallback services can construct their own manager.
        # Enforce containment and close every handle, not only the primary DB.
        # All-suite drivers can nest independent fixture contexts. Do not chain
        # the outer fixture's containment guard around the inner fixture's DB.
        database_init = unwrap(DatabaseManager.__init__)

        def forget_database_paths():
            with DatabaseManager._initialization_lock:
                for path in tuple(DatabaseManager._initialized_paths):
                    if Path(path).is_relative_to(root):
                        DatabaseManager._initialized_paths.pop(path, None)

        stack.callback(forget_database_paths)

        @wraps(database_init)
        def own_database(database: DatabaseManager, path: Path) -> None:
            if not Path(path).resolve().is_relative_to(root):
                raise RuntimeError(f"Benchmark database escaped fixture: {path}")

            # Register ownership before schema initialization: a failed schema
            # migration may already have opened a SQLite connection.
            def close_database():
                if hasattr(database, "conn_mgr"):
                    database.close()

            stack.callback(close_database)
            database_init(database, path)

        stack.enter_context(patch.object(DatabaseManager, "__init__", own_database))

        stack.callback(config.state.flush_background_persistence)
        registry = plugin_registry._plugins.copy()

        def restore_registry() -> None:
            plugin_registry._plugins.clear()
            plugin_registry._plugins.update(registry)
            clear_game_domain_cache()

        stack.callback(restore_registry)
        game_root = root / "game"
        game_root.mkdir()
        plugin = benchmark_plugin(game_root, game_id)
        plugin_registry.register(plugin)
        db = DatabaseManager(config.db_path)
        db.profiles.ensure_default_profile(game_id)
        db.profiles.set_active_profile(game_id, "default")
        # The manager's scheduler is process-wide. Keep a preexisting scheduler intact.
        stack.enter_context(patch.object(post_download_service, "_scheduler_instance", None))
        manager = ModManager(db)
        stack.callback(lambda: manager.post_download_scheduler._worker_thread.join(timeout=2.0))
        stack.callback(manager.post_download_scheduler.shutdown)
        stack.callback(manager.conflict_service.close)
        real_start_deferred_cleanup = start_deferred_cleanup_pipeline_async
        cleanup_stop = threading.Event()
        cleanup_workers: list[threading.Thread] = []
        extra_stops: list[threading.Event] = []

        def start_cleanup(
            db: DatabaseManager | None = None,
            delay_seconds: float = 2.0,
            full_sweep: bool = True,
            stop_event: threading.Event | None = None,
            done_event: threading.Event | None = None,
            *args: Any,
            **kwargs: Any,
        ) -> threading.Thread:
            target_stop = cleanup_stop
            if stop_event is not None and stop_event is not cleanup_stop:
                extra_stops.append(stop_event)
            worker = real_start_deferred_cleanup(
                db,
                delay_seconds=delay_seconds,
                full_sweep=full_sweep,
                stop_event=target_stop,
                done_event=done_event,
                *args,
                **kwargs,
            )
            cleanup_workers.append(worker)
            return worker

        def finish_cleanup() -> None:
            cleanup_stop.set()
            for ev in extra_stops:
                ev.set()
            for worker in cleanup_workers:
                if worker.is_alive():
                    worker.join(timeout=2.0)
            for t in threading.enumerate():
                if t.name == "DMM-DeferredCleanup" and t.is_alive() and t not in cleanup_workers:
                    t.join(timeout=1.0)

        for target in (
            "dunamodmanager.core.services.batch_mod_service.start_deferred_cleanup_pipeline_async",
            "dunamodmanager.core.services.mod_service.start_deferred_cleanup_pipeline_async",
            "dunamodmanager.core.cleanup.start_deferred_cleanup_pipeline_async",
        ):
            stack.enter_context(patch(target, start_cleanup))
        stack.callback(finish_cleanup)
        yield BenchmarkEnvironment(root, plugin, db, manager)


def __getattr__(name: str) -> Any:
    if name == "BatchResult":
        from dunamodmanager.core.services.batch_mod_service import BatchResult

        return BatchResult
    if name == "config":
        from dunamodmanager.core.config import config

        return config
    if name == "DatabaseManager":
        from dunamodmanager.core.db.manager import DatabaseManager

        return DatabaseManager
    if name == "ModManager":
        from dunamodmanager.core.manager import ModManager

        return ModManager
    if name == "plugin_registry":
        from dunamodmanager.core.plugins.registry import plugin_registry

        return plugin_registry
    if name == "post_download_service":
        from dunamodmanager.core.services import post_download_service

        return post_download_service
    if name == "get_mod_staging_dir":
        from dunamodmanager.core.staging import get_mod_staging_dir

        return get_mod_staging_dir
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
