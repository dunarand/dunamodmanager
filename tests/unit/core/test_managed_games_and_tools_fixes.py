"""Unit tests for managed games dynamic updates, tool lifecycle states, and RMB menu fixes."""

from pathlib import Path
from threading import Event, get_ident
from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.core.events import GamePluginsChanged
from dunamodmanager.core.models.enums import ModStatus, ToolDeploymentStrategy, ToolRunnerType
from dunamodmanager.core.models.tool import Tool
from dunamodmanager.core.services.mod_service import ModService
from dunamodmanager.core.watcher import DirectoryWatcher


@pytest.mark.parametrize("stop_before_notification", [False, True])
def test_directory_watcher_debounces_plugin_changes_and_drains_notifications(
    tmp_path: Path, monkeypatch, stop_before_notification: bool
):
    from gi.repository import GLib

    from dunamodmanager.core.events import event_bus
    from dunamodmanager.core.plugins.registry import plugin_registry

    watcher = DirectoryWatcher(db=MagicMock())
    callbacks = {}
    posted = Event()
    reload_threads = []
    caller = get_ident()

    def schedule(callback):
        source_id = max(callbacks, default=0) + 1
        callbacks[source_id] = callback
        return source_id

    def post(callback):
        source_id = schedule(callback)
        posted.set()
        return source_id

    monkeypatch.setattr(GLib, "timeout_add", lambda _delay, callback: schedule(callback))
    monkeypatch.setattr(GLib, "idle_add", post)
    monkeypatch.setattr(GLib, "source_remove", callbacks.pop)
    monkeypatch.setattr(plugin_registry, "reload_all", lambda: reload_threads.append(get_ident()))
    publish = MagicMock()
    monkeypatch.setattr(event_bus, "publish", publish)

    try:
        for name in ("custom_game.yaml", "another_game.yml", "custom_game.yaml"):
            file = MagicMock()
            file.get_path.return_value = str(tmp_path / name)
            watcher._on_plugins_changed(MagicMock(), file, MagicMock(), MagicMock())
        assert len(callbacks) == 1
        assert not reload_threads
        publish.assert_not_called()

        _, debounce = callbacks.popitem()
        assert debounce() is False
        assert posted.wait(5)
        assert len(reload_threads) == 1 and reload_threads[0] != caller
        publish.assert_not_called()

        if stop_before_notification:
            assert watcher.stop()
            assert not callbacks
            publish.assert_not_called()
        else:
            _, deliver = callbacks.popitem()
            assert deliver() is False
            assert [call.args[0] for call in publish.call_args_list] == [
                GamePluginsChanged(domain_name="another_game"),
                GamePluginsChanged(domain_name="custom_game"),
            ]
    finally:
        watcher.stop()


def test_known_games_filters_out_deleted_plugins(isolated_db, monkeypatch, request):
    """Verify ModManager.get_known_games filters out games whose plugins were deleted."""
    from dunamodmanager.core.manager import ModManager

    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    # DB has an orphaned game whose plugin was deleted
    monkeypatch.setattr(
        manager.db, "get_known_games", MagicMock(return_value=["test_game", "deleted_game_domain"])
    )

    with patch("dunamodmanager.core.manager.plugin_registry") as mock_registry:
        mock_registry.get_all_plugins.return_value = []

        def mock_find(game_id: str):
            if game_id == "test_game":
                plugin = MagicMock()
                plugin.display_name = "Test Game"
                plugin.game_id = "test_game"
                return plugin
            return None

        mock_registry.find_plugin.side_effect = mock_find

        known_games = manager.get_known_games()
        assert "Test Game" in known_games
        assert "deleted_game_domain" not in known_games


def test_known_games_excludes_deleted_bundled_preset_with_db_rows(
    tmp_path: Path, isolated_db, monkeypatch, request
):
    """Unconfigured bundled presets with leftover DB rows must not reappear as managed games."""
    from dunamodmanager.core.manager import ModManager
    from dunamodmanager.core.plugins.base import BaseGamePlugin

    unconfigured_bundled = BaseGamePlugin(
        game_id="Deleted Bundled Game",
        domain_name="deleted_bundled",
        display_name="Deleted Bundled Game",
        deployment_root=None,
    )
    unmounted_configured = BaseGamePlugin(
        game_id="Unmounted Game",
        domain_name="unmounted_game",
        display_name="Unmounted Game",
        deployment_root=tmp_path / "missing_drive" / "game",
    )
    mounted_dir = tmp_path / "mounted_game"
    mounted_dir.mkdir()
    mounted_configured = BaseGamePlugin(
        game_id="Mounted Game",
        domain_name="mounted_game",
        display_name="Mounted Game",
        deployment_root=mounted_dir,
    )
    plugins_by_domain = {
        p.domain_name: p for p in (unconfigured_bundled, unmounted_configured, mounted_configured)
    }

    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    monkeypatch.setattr(
        manager.db, "get_known_games", MagicMock(return_value=["deleted_bundled", "unmounted_game"])
    )

    with patch("dunamodmanager.core.manager.plugin_registry") as mock_registry:
        mock_registry.get_all_plugins.return_value = list(plugins_by_domain.values())
        mock_registry.find_plugin.side_effect = lambda gid: plugins_by_domain.get(gid)

        known_games = manager.get_known_games()

    assert "Deleted Bundled Game" not in known_games
    assert "Unmounted Game" in known_games
    assert "Mounted Game" in known_games


def test_delete_bundled_plugin_switches_active_game_only_to_configured_games(tmp_path: Path):
    """Deleting the active bundled profile must fall back only to configured games, not presets."""
    import yaml

    from dunamodmanager.core.plugins.overlay import PluginOverlayLoader
    from dunamodmanager.core.plugins.registry import GamePluginRegistry

    bundled_dir = tmp_path / "bundled"
    user_dir = tmp_path / "user"
    for domain, name in (
        ("alpha_preset", "Alpha Preset"),
        ("beta_game", "Beta Game"),
        ("gamma_game", "Gamma Game"),
    ):
        game_dir = bundled_dir / domain
        game_dir.mkdir(parents=True)
        (game_dir / "game.yaml").write_text(
            yaml.safe_dump(
                {
                    "schema_version": 1,
                    "game_id": name,
                    "domain_name": domain,
                    "display_name": name,
                    "deployment_root": None,
                }
            ),
            encoding="utf-8",
        )

    loader = PluginOverlayLoader(bundled_dir=bundled_dir, user_dir=user_dir)
    registry = GamePluginRegistry(overlay_loader=loader)

    beta_root = tmp_path / "beta_install"
    gamma_root = tmp_path / "gamma_install"
    beta_root.mkdir()
    gamma_root.mkdir()

    beta = registry.get_plugin("beta_game")
    beta.deployment_root = beta_root
    registry.save_plugin(beta)

    gamma = registry.get_plugin("gamma_game")
    gamma.deployment_root = gamma_root
    registry.save_plugin(gamma)

    mock_cfg = MagicMock()
    mock_cfg.active_game_id = "Beta Game"
    mock_cfg.get_active_game_id.return_value = "Beta Game"

    with patch("dunamodmanager.core.config.config", mock_cfg):
        assert registry.delete_plugin("beta_game") is True
        assert mock_cfg.active_game_id == "Gamma Game"
        assert registry.get_plugin("beta_game").deployment_root is None

        mock_cfg.get_active_game_id.return_value = "Gamma Game"
        assert registry.delete_plugin("gamma_game") is True
        assert mock_cfg.active_game_id == ""


@pytest.mark.gui
def test_mod_context_menu_browse_staged_for_active_tool():
    """Verify 'Browse Staged' is present in RMB context menu for ACTIVE_TOOL."""
    from gi.repository import GLib

    from dunamodmanager.gui.menus.mod_context_menu import _build_files_section
    from dunamodmanager.gui.models import ModItem

    item = ModItem(
        mod_uid="8d5699c8-8534-5c29-9f9f-17eb2662aae8",
        title="ExampleTool",
        active_status=ModStatus.ACTIVE_TOOL,
        active_file_name="example_tool.zip",
        is_tool=True,
        is_isolated_tool=True,
        files=[{"file_name": "example_tool.zip", "status": ModStatus.ACTIVE_TOOL}],
    )

    variant = GLib.Variant.new_string("8d5699c8-8534-5c29-9f9f-17eb2662aae8")
    section = _build_files_section(is_single=True, item=item, single_mod_uid_variant=variant)
    assert section is not None

    browse_staged_found = False
    for i in range(section.get_n_items()):
        label = section.get_item_attribute_value(i, "label")
        if label and "Browse Staged" in label.get_string():
            browse_staged_found = True
            break

    assert browse_staged_found, "'Browse Staged' menu item should be present for ACTIVE_TOOL"


@pytest.mark.gui
def test_mod_context_menu_isolated_tool_two_states():
    """Verify isolated tool has 2 states in RMB menu."""
    from gi.repository import GLib

    from dunamodmanager.gui.menus.mod_context_menu import _build_state_section
    from dunamodmanager.gui.models import ModItem

    # Active isolated tool
    active_item = ModItem(
        mod_uid="8d5699c8-8534-5c29-9f9f-17eb2662aae8",
        title="ExampleTool",
        active_status=ModStatus.ACTIVE_TOOL,
        active_file_name="example_tool.zip",
        is_tool=True,
        is_isolated_tool=True,
        files=[{"file_name": "example_tool.zip", "status": ModStatus.ACTIVE_TOOL}],
    )
    variant = GLib.Variant.new_string("8d5699c8-8534-5c29-9f9f-17eb2662aae8")
    section_active = _build_state_section(
        selected_mods=[active_item],
        is_single=True,
        item=active_item,
        group_id="8d5699c8-8534-5c29-9f9f-17eb2662aae8",
        mod_uid_variant=variant,
    )

    labels = []
    for i in range(section_active.get_n_items()):
        lbl = section_active.get_item_attribute_value(i, "label")
        if lbl:
            labels.append(lbl.get_string())

    assert "Disable" in labels
    assert "Enable" not in labels

    # Downloaded isolated tool
    downloaded_item = ModItem(
        mod_uid="8d5699c8-8534-5c29-9f9f-17eb2662aae8",
        title="ExampleTool",
        active_status=ModStatus.DOWNLOADED,
        active_file_name="example_tool.zip",
        is_tool=True,
        is_isolated_tool=True,
        files=[{"file_name": "example_tool.zip", "status": ModStatus.DOWNLOADED}],
    )
    section_downloaded = _build_state_section(
        selected_mods=[downloaded_item],
        is_single=True,
        item=downloaded_item,
        group_id="8d5699c8-8534-5c29-9f9f-17eb2662aae8",
        mod_uid_variant=variant,
    )

    labels_dl = []
    for i in range(section_downloaded.get_n_items()):
        lbl = section_downloaded.get_item_attribute_value(i, "label")
        if lbl:
            labels_dl.append(lbl.get_string())

    assert "Enable" in labels_dl
    assert "Disable" not in labels_dl


def test_mod_service_isolated_tool_lifecycle(tmp_path: Path):
    """Verify ModService un-stages isolated tools upon disable (2 states)."""
    db = MagicMock()
    db.identities.get.return_value.game_domain = "testgame"
    connection = db.get_connection.return_value.__enter__.return_value
    connection.execute.return_value.fetchall.return_value = []
    service = ModService(db=db)

    tool = Tool(
        tool_id="101_cat",
        game_id="test_game",
        mod_uid="8d5699c8-8534-5c29-9f9f-17eb2662aae8",
        name="ExampleTool",
        executable_path="ExampleTool.exe",
        runner_type=ToolRunnerType.PROTON,
        deployment_strategy=ToolDeploymentStrategy.ISOLATED,
    )
    db.tools.get_tools_for_mod.return_value = [tool]

    with patch.object(service, "unstage_mod") as mock_unstage:
        with patch("dunamodmanager.core.services.mod_service.plugin_registry") as mock_reg:
            mock_plugin = MagicMock()
            mock_plugin.deployment_root = tmp_path
            mock_reg.get_plugin.return_value = mock_plugin

            service.disable_mod(
                "Test Game",
                "8d5699c8-8534-5c29-9f9f-17eb2662aae8",
                "ExampleTool",
                "example_tool.zip",
            )
            mock_unstage.assert_called_once_with(
                "Test Game",
                "8d5699c8-8534-5c29-9f9f-17eb2662aae8",
                "ExampleTool",
                "example_tool.zip",
                skip_db=False,
            )


@pytest.mark.gui
def test_refresh_item_isolated_tool_no_intermediate_disabled_state():
    """Verify refresh_item_inplace avoids setting DISABLED on isolated tools."""
    from dunamodmanager.gui.models import ModItem
    from dunamodmanager.gui.views.text_cells import refresh_item_inplace, refresh_items_batch

    item = ModItem(
        mod_uid="8d5699c8-8534-5c29-9f9f-17eb2662aae8",
        title="ExampleTool",
        active_status=ModStatus.ACTIVE_TOOL,
        active_file_name="example_tool.zip",
        is_tool=True,
        is_isolated_tool=True,
        files=[{"file_name": "example_tool.zip", "status": ModStatus.ACTIVE_TOOL}],
    )

    # When disabled action fires with new_status=DISABLED, isolated tool goes directly to DOWNLOADED
    refresh_item_inplace(item, new_status=ModStatus.DISABLED)
    assert item.active_status == ModStatus.DOWNLOADED

    # When staging fires with new_status=STAGED, isolated tool goes directly to ACTIVE_TOOL
    refresh_item_inplace(item, new_status=ModStatus.STAGED)
    assert item.active_status == ModStatus.ACTIVE_TOOL

    # Same for batch refresh
    refresh_items_batch(None, [item], new_status=ModStatus.DISABLED)
    assert item.active_status == ModStatus.DOWNLOADED

    refresh_items_batch(None, [item], new_status=ModStatus.ENABLED)
    assert item.active_status == ModStatus.ACTIVE_TOOL


@pytest.mark.gui
def test_check_structure_and_enable_auto_tools_resolves_domain_without_error():
    """Verify _check_structure_and_enable registers auto-tool using get_game_domain."""
    from dunamodmanager.gui.controllers.mod_actions.lifecycle import LifecycleActionsMixin
    from dunamodmanager.gui.models import ModItem

    controller = LifecycleActionsMixin()
    controller.window = MagicMock()
    controller.manager = MagicMock()

    candidate = Tool(
        tool_id="101_cat",
        game_id="test_game",
        mod_uid="8d5699c8-8534-5c29-9f9f-17eb2662aae8",
        name="ExampleTool",
        executable_path="ExampleTool.exe",
        runner_type=ToolRunnerType.PROTON,
        deployment_strategy=ToolDeploymentStrategy.ISOLATED,
        auto_register=True,
    )

    controller.manager.get_mod_issues.return_value = {
        "is_fomod": False,
        "nested_archives": [],
        "has_deployable_files": False,
        "unrecognized_items": ["ExampleTool.exe"],
    }
    controller.manager.discover_candidate_tools_for_mod.return_value = [candidate]

    item = ModItem(
        mod_uid="8d5699c8-8534-5c29-9f9f-17eb2662aae8",
        title="ExampleTool",
        active_status=ModStatus.DOWNLOADED,
        active_file_name="example_tool.zip",
        files=[{"file_name": "example_tool.zip", "status": ModStatus.DOWNLOADED}],
    )

    controller.show_toast = MagicMock()  # type: ignore[assignment]
    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.get_active_game_id",
            return_value="Test Game",
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.get_game_domain",
            return_value="test_game",
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.run_in_background",
            side_effect=lambda task, on_success=None, on_error=None, *, heavy=False: (
                on_success(task()) if on_success else task()
            ),
        ),
    ):
        controller._check_structure_and_enable("Test Game", [item])

    controller.manager.save_tool.assert_called_with(candidate)
    assert item.is_tool is True
    assert item.is_isolated_tool is True
    assert item.active_status == ModStatus.ACTIVE_TOOL
