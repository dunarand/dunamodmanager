from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.core.cache.memory_cache import memory_cache
from dunamodmanager.core.config import AppConfig
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.downloader import (
    DownloadManager,
    GameDownloadInProgressError,
    downloader,
)
from dunamodmanager.core.events import DownloadCompleted, GamePluginsChanged, event_bus
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models import ModSourceType, ProviderModReference
from dunamodmanager.core.models.enums import DownloadStatus
from dunamodmanager.core.models.game_logs import DiagnosticSessionReport, LogTimeWindow
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.overlay import PluginOverlayLoader
from dunamodmanager.core.plugins.registry import GamePluginRegistry, plugin_registry
from dunamodmanager.core.services.game_removal import GameRemovalOptions
from dunamodmanager.core.services.github_service import GitHubModService
from dunamodmanager.core.services.nxm_service import NxmService
from dunamodmanager.core.services.post_download_service import PostDownloadScheduler
from dunamodmanager.core.services.thunderstore_service import ThunderstoreModService
from tests.integration.identity_helpers import local_mod_identity


@pytest.fixture
def configured_manager(
    tmp_path: Path, isolated_db: DatabaseManager, request: pytest.FixtureRequest
):
    config_dir = tmp_path / "config"
    bundled = tmp_path / "bundled"
    bundled.mkdir()
    overlay = PluginOverlayLoader(bundled_dir=bundled, user_dir=config_dir / "plugins")
    registry = GamePluginRegistry(overlay_loader=overlay)
    settings = AppConfig(config_dir=config_dir, registry=registry)
    settings.staging_root = tmp_path / "staging"
    settings.downloaded_mods_root = tmp_path / "downloads"

    deployment = tmp_path / "installation"
    deployment.mkdir()
    plugin = BaseGamePlugin("test_game", "test_game", "Test Game", deployment_root=deployment)
    registry.save_plugin(plugin)

    other_deployment = tmp_path / "other_installation"
    other_deployment.mkdir()
    other_plugin = BaseGamePlugin(
        "other_game", "other_game", "Other Game", deployment_root=other_deployment
    )
    registry.save_plugin(other_plugin)

    old_plugins = plugin_registry._plugins
    old_overlay = plugin_registry.overlay_loader
    old_plugins_dir = plugin_registry.plugins_dir
    plugin_registry._plugins = registry._plugins
    plugin_registry.overlay_loader = overlay
    plugin_registry.plugins_dir = overlay.user_dir

    manager = ModManager(db=isolated_db)
    manager.config = settings

    def _restore() -> None:
        manager.close()
        plugin_registry._plugins = old_plugins
        plugin_registry.overlay_loader = old_overlay
        plugin_registry.plugins_dir = old_plugins_dir
        downloader.reset()

    request.addfinalizer(_restore)
    return manager, settings, plugin, other_plugin


def test_remove_game_blocks_when_downloads_active_and_allows_config_only(
    configured_manager,
) -> None:
    manager, _settings, plugin, _other = configured_manager
    events: list[GamePluginsChanged] = []
    unsub = event_bus.subscribe(GamePluginsChanged, events.append)
    try:
        mod_uid = local_mod_identity(manager.db, plugin.domain_name).mod_uid
        downloader.queue_download(
            plugin.domain_name,
            mod_uid,
            "1",
            "https://example.com/mod.zip",
        )

        with pytest.raises(GameDownloadInProgressError):
            manager.remove_game(plugin.domain_name, GameRemovalOptions(downloads=True))
        assert plugin_registry.find_plugin(plugin.domain_name) is not None
        assert events == []

        # Config-only removal does not touch download storage and succeeds.
        assert manager.remove_game(plugin.domain_name, GameRemovalOptions()) is True
        assert plugin_registry.find_plugin(plugin.domain_name) is None
        assert events == [GamePluginsChanged(domain_name=plugin.domain_name, removed=True)]
    finally:
        unsub()


def test_remove_game_clears_caches_and_purges_jobs_before_event(configured_manager) -> None:
    manager, settings, plugin, other_plugin = configured_manager
    domain = plugin.domain_name
    other_domain = other_plugin.domain_name

    # Seed jobs: finished/errored for removed game + completed for other game.
    uid = local_mod_identity(manager.db, domain).mod_uid
    other_uid = local_mod_identity(manager.db, other_domain).mod_uid
    done_job = downloader.queue_download(domain, uid, "1", "https://example.com/a.zip")
    done_job.status = DownloadStatus.COMPLETED
    err_job = downloader.queue_download(domain, uid, "2", "https://example.com/b.zip")
    err_job.status = DownloadStatus.ERROR
    other_job = downloader.queue_download(other_domain, other_uid, "3", "https://example.com/c.zip")
    other_job.status = DownloadStatus.COMPLETED

    # Seed caches.
    manager._vanilla_dirs_cache[domain] = {"bin"}
    manager._vanilla_dirs_cache[other_domain] = {"other_bin"}
    manager.mod_service._vanilla_dirs_cache[domain] = {"bin"}
    manager.mod_service._vanilla_dirs_cache[other_domain] = {"other_bin"}
    manager.mod_service.inspector_service._vanilla_dirs_cache[domain] = {"bin"}
    manager.mod_service.inspector_service._vanilla_dirs_cache[other_domain] = {"other_bin"}
    manager.log_diagnostic_service._report_cache[(domain, LogTimeWindow.ALL)] = (
        DiagnosticSessionReport(game_id=domain, time_window=LogTimeWindow.ALL)
    )
    manager.log_diagnostic_service._report_cache[(other_domain, LogTimeWindow.ALL)] = (
        DiagnosticSessionReport(game_id=other_domain, time_window=LogTimeWindow.ALL)
    )
    memory_cache.set("k", "v")

    observed_in_listener: list[dict[str, object]] = []

    def _on_removed(evt: GamePluginsChanged) -> None:
        observed_in_listener.append(
            {
                "event": evt,
                "blocked": downloader.is_game_blocked(domain),
                "jobs": list(downloader.get_jobs()),
                "mgr_vanilla": dict(manager._vanilla_dirs_cache),
                "mod_vanilla": dict(manager.mod_service._vanilla_dirs_cache),
                "insp_vanilla": dict(manager.mod_service.inspector_service._vanilla_dirs_cache),
                "diag_cache": dict(manager.log_diagnostic_service._report_cache),
                "memory_cache": memory_cache.get("k"),
            }
        )

    unsub = event_bus.subscribe(GamePluginsChanged, _on_removed)
    try:
        with (
            patch.object(
                manager.conflict_service,
                "clear_cache",
                wraps=manager.conflict_service.clear_cache,
            ) as mock_conflict_clear,
            patch.object(
                manager.deploy_order_service,
                "clear_orderable_cache",
                wraps=manager.deploy_order_service.clear_orderable_cache,
            ) as mock_order_clear,
        ):
            result = manager.remove_game(
                domain,
                GameRemovalOptions(
                    downloads=True,
                    staging=True,
                    deployed=True,
                    prune_database=True,
                ),
            )

        assert result is True
        mock_conflict_clear.assert_called_once_with(clear_manifests=True)
        mock_order_clear.assert_called_once_with()
    finally:
        unsub()

    assert len(observed_in_listener) == 1
    snap = observed_in_listener[0]
    assert snap["event"] == GamePluginsChanged(domain_name=domain, removed=True)
    assert snap["blocked"] is False
    assert snap["jobs"] == [other_job]
    assert domain not in snap["mgr_vanilla"]  # type: ignore[operator]
    assert other_domain in snap["mgr_vanilla"]  # type: ignore[operator]
    assert domain not in snap["mod_vanilla"]  # type: ignore[operator]
    assert domain not in snap["insp_vanilla"]  # type: ignore[operator]
    assert (domain, LogTimeWindow.ALL) not in snap["diag_cache"]  # type: ignore[operator]
    assert (other_domain, LogTimeWindow.ALL) in snap["diag_cache"]  # type: ignore[operator]
    assert snap["memory_cache"] is None
    assert not (settings.downloaded_mods_root / domain).exists()


def test_blocked_game_prevents_directory_creation_and_db_writes(
    tmp_path: Path, isolated_db: DatabaseManager, request: pytest.FixtureRequest
) -> None:
    cfg = AppConfig(config_dir=tmp_path / "cfg")
    cfg.downloaded_mods_root = tmp_path / "downloads"
    cfg.staging_root = tmp_path / "staging"
    dm = DownloadManager(max_concurrent=0)
    request.addfinalizer(dm.stop)

    manager = ModManager(db=isolated_db)
    manager.config = cfg
    request.addfinalizer(manager.close)

    dl_root = cfg.downloaded_mods_root / "test_game"
    assert not dl_root.exists()

    with dm.block_game_downloads("test_game"):
        nxm = NxmService(isolated_db, api=MagicMock(), downloader=dm)
        request.addfinalizer(nxm.close)
        with pytest.raises(GameDownloadInProgressError):
            nxm.handle_nxm_url("nxm://test_game/mods/100/files/200")
        assert not dl_root.exists()
        assert (
            isolated_db.identities.get_by_provider(
                ProviderModReference("test_game", ModSourceType.NEXUS, "100")
            )
            is None
        )

        gh = GitHubModService(isolated_db, manager=SimpleNamespace(config=cfg, downloader=dm))
        request.addfinalizer(gh.close)
        with patch.object(gh, "fetch_repo_summary") as gh_fetch:
            with pytest.raises(GameDownloadInProgressError):
                gh.download_release_asset("test_game", "https://github.com/org/repo")
            gh_fetch.assert_not_called()
        assert not dl_root.exists()

        ts = ThunderstoreModService(isolated_db, manager=SimpleNamespace(config=cfg, downloader=dm))
        request.addfinalizer(ts.close)
        with patch.object(ts, "fetch_package_summary") as ts_fetch:
            with pytest.raises(GameDownloadInProgressError):
                ts.download_package("test_game", "https://thunderstore.io/c/game/p/ns/pkg/")
            ts_fetch.assert_not_called()
        assert not dl_root.exists()

        with patch("dunamodmanager.core.downloader.downloader", dm):
            with pytest.raises(GameDownloadInProgressError):
                manager.download_mod(
                    "test_game", "missing-uid", "1", url="https://example.com/a.zip"
                )
        assert not dl_root.exists()


def test_post_download_scheduler_skips_removed_or_blocked_game(
    configured_manager, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, settings, plugin, _other = configured_manager
    domain = plugin.domain_name
    monkeypatch.setattr(
        "dunamodmanager.core.services.post_download_service.config.auto_switch_version_on_update",
        True,
    )
    monkeypatch.setattr(
        "dunamodmanager.core.services.post_download_service.config.refetch_requirements_on_update",
        True,
    )

    with ExitStack() as stack:
        scheduler = PostDownloadScheduler(manager=manager)
        stack.callback(scheduler.stop)

        event = DownloadCompleted(
            game_domain=domain,
            mod_uid="mod-1",
            file_id="2",
            file_name="mod_v2.zip",
            file_path=settings.downloaded_mods_root / domain / "mod_v2.zip",
            title="Mod",
            is_update=True,
        )

        # Queued while game existed, then cancelled before worker executes.
        with (
            patch.object(manager, "get_local_mods") as get_local_mock,
            patch.object(manager, "fetch_and_store_mod_requirements") as fetch_mock,
        ):
            scheduler.cancel_game(domain)
            scheduler._process_event(event, expected_generation=0)
            get_local_mock.assert_not_called()
            fetch_mock.assert_not_called()

        # Direct call while game downloads are blocked skips staging/DB work.
        with downloader.block_game_downloads(domain):
            with patch.object(manager, "get_local_mods") as get_local_mock:
                assert scheduler.handle_auto_version_switch(event) is False
                get_local_mock.assert_not_called()

        # Direct call after game removal skips staging/DB work.
        manager.remove_game(
            domain, GameRemovalOptions(downloads=True, staging=True, prune_database=True)
        )
        with patch.object(manager, "get_local_mods") as get_local_mock:
            assert scheduler.handle_auto_version_switch(event) is False
            get_local_mock.assert_not_called()
        assert not (settings.downloaded_mods_root / domain).exists()


@pytest.mark.gui
def test_downloads_ui_and_navigation_handle_removed_and_blocked_game(
    tmp_path: Path, isolated_db: DatabaseManager, request: pytest.FixtureRequest
) -> None:
    from dunamodmanager.core.downloader import DownloadJob
    from dunamodmanager.core.i18n import translate
    from dunamodmanager.gui.controllers.navigation import NavigationController
    from dunamodmanager.gui.downloads import DownloadsPane

    mock_manager = MagicMock()
    mock_manager.db = isolated_db
    mock_manager.config.get_game_download_dir.return_value = tmp_path
    mock_manager.get_known_games.return_value = ["Other Game"]

    with patch("dunamodmanager.gui.downloads.pane.ModManager", return_value=mock_manager):
        pane = DownloadsPane(manager=mock_manager)
    request.addfinalizer(pane._on_destroy)

    uid_removed = local_mod_identity(isolated_db, "test_game").mod_uid
    uid_other = local_mod_identity(isolated_db, "other_game").mod_uid

    job_removed = DownloadJob(
        game_domain="test_game",
        mod_uid=uid_removed,
        file_id="10",
        url="https://example.com/a.zip",
        status=DownloadStatus.ERROR,
    )
    job_other = DownloadJob(
        game_domain="other_game",
        mod_uid=uid_other,
        file_id="20",
        url="https://example.com/b.zip",
        status=DownloadStatus.ERROR,
    )

    from dunamodmanager.gui.downloads.row import DownloadRow

    row_removed = DownloadRow(job_removed, get_manager=pane._get_manager)
    row_other = DownloadRow(job_other, get_manager=pane._get_manager)
    removed_key = f"test_game_{uid_removed}_10"
    other_key = f"other_game_{uid_other}_20"
    pane.queue_rows[removed_key] = row_removed
    pane.queue_listbox.append(row_removed)
    pane.history_rows[removed_key] = DownloadRow(job_removed)
    pane.history_rows[other_key] = row_other

    # GamePluginsChanged(removed=True) prunes only the removed game's rows.
    with (
        patch.object(pane, "reload_history") as mock_reload,
        patch.object(pane, "_schedule_stats_update") as mock_stats,
    ):
        pane._on_game_plugins_changed(GamePluginsChanged(domain_name="test_game", removed=True))
    assert removed_key not in pane.queue_rows
    assert removed_key not in pane.history_rows
    assert other_key in pane.history_rows
    mock_reload.assert_called_once()
    mock_stats.assert_called_once()

    # DownloadRow retry while blocked reports delete_downloads_busy without touching download_dir.
    pane.history_listbox.append(row_other)
    with (
        patch("dunamodmanager.gui.downloads.row.downloader") as mock_dl,
        patch(
            "dunamodmanager.gui.downloads.row.run_in_background",
            side_effect=lambda task, ok=None, err=None: ok(task()) if ok else task(),
        ),
    ):
        mock_dl.is_game_blocked.return_value = True
        row_other.job.download_dir = None
        row_other._on_retry_clicked(row_other.retry_btn)
        assert row_other.job.download_dir is None
        mock_dl.retry_job.assert_not_called()
        assert row_other.status_lbl.get_tooltip_text() == translate(
            "ui.game_config.delete_downloads_busy"
        )

    # NavigationController refuses to switch to a deleted/unconfigured game.
    win = MagicMock()
    win._scroll_to_mod_source_id = 0
    win.manager = mock_manager
    win.on_game_selected = MagicMock()
    win.stack = MagicMock()
    ctrl = NavigationController(win)
    with (
        patch(
            "dunamodmanager.gui.controllers.navigation.get_active_game_id",
            return_value="other_game",
        ),
        patch(
            "dunamodmanager.gui.controllers.navigation.plugin_registry.find_plugin",
            return_value=None,
        ),
    ):
        ctrl.switch_to_mods_list("test_game", "mod-1")
    win.on_game_selected.assert_not_called()
    win.stack.set_visible_child_name.assert_not_called()
    win.show_toast.assert_called_once_with(translate("ui.controllers.navigation.mod_not_available"))
