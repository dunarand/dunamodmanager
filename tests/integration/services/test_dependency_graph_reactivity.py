"""Tests for Dependency Graph real-time reactivity to mod operations and domain events."""

import zipfile
from unittest.mock import MagicMock, patch

import gi
import pytest

from tests.integration.identity_helpers import arrange_mod_identity as _arrange_identity

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("WebKit", "6.0")

from gi.repository import Adw, GLib, Gtk  # type: ignore # noqa: E402

from dunamodmanager.core.events import (  # noqa: E402
    DependenciesUpdated,
    GameSelected,
    ModListUpdated,
    ModStatusChanged,
    ProfileActivated,
    event_bus,
)
from dunamodmanager.core.i18n import translate  # noqa: E402
from dunamodmanager.gui.dependency_graph import DependencyGraphWindow  # noqa: E402
from dunamodmanager.gui.dependency_graph import actions as graph_actions  # noqa: E402
from dunamodmanager.gui.dependency_graph import window as graph_window  # noqa: E402
from dunamodmanager.gui.mod_details import ModPropertiesWindow  # noqa: E402
from dunamodmanager.gui.models import ModItem  # noqa: E402

pytestmark = pytest.mark.gui


def _drain_glib(max_iterations: int = 50) -> None:
    ctx = GLib.MainContext.default()
    count = 0
    while ctx.iteration(False) and count < max_iterations:
        count += 1


@pytest.fixture(autouse=True)
def clean_event_bus():
    """Ensure event bus subscribers and active window instance are isolated per test."""
    _drain_glib()

    orig_subscribers = {k: list(v) for k, v in event_bus._subscribers.items()}
    orig_instance = DependencyGraphWindow._instance
    event_bus.clear()
    DependencyGraphWindow._instance = None
    try:
        yield
    finally:
        _drain_glib()
        DependencyGraphWindow._instance = orig_instance
        event_bus.clear()
        for k, v in orig_subscribers.items():
            event_bus._subscribers[k].extend(v)


def test_dependency_graph_subscribes_and_unsubscribes():
    Adw.init()
    mock_mgr = MagicMock()
    mock_mgr.get_library_dependency_graph.return_value = {"nodes": [], "edges": []}

    win = DependencyGraphWindow("Test Game", mock_mgr)
    assert len(win._event_unsubscribers) == 6
    assert DependencyGraphWindow._instance is win

    # Close window and verify cleanup
    win.close()
    assert DependencyGraphWindow._instance is None
    assert len(win._event_unsubscribers) == 0
    assert win._refresh_debounce_id == 0


def test_dependency_graph_reacts_to_mod_status_changed():
    Adw.init()
    mock_mgr = MagicMock()
    mock_mgr.get_library_dependency_graph.return_value = {"nodes": [], "edges": []}

    win = DependencyGraphWindow("Test Game", mock_mgr)
    try:
        _drain_glib()

        win.debounced_refresh = MagicMock()

        # Event for the same game triggers debounced refresh
        event_bus.publish(
            ModStatusChanged(
                game_id="test_game",
                mod_uid=_fixture_uid("123"),
                old_status="Disabled",
                new_status="Enabled",
            )
        )

        _drain_glib()

        win.debounced_refresh.assert_called_once_with(preserve_camera=True)

        # Event for a different game is ignored
        win.debounced_refresh.reset_mock()
        event_bus.publish(
            ModStatusChanged(
                game_id="another_game",
                mod_uid=_fixture_uid("456"),
                old_status="Disabled",
                new_status="Enabled",
            )
        )
        _drain_glib()
        win.debounced_refresh.assert_not_called()
    finally:
        win.close()


def test_dependency_graph_reacts_to_dependencies_updated():
    Adw.init()
    mock_mgr = MagicMock()
    mock_mgr.get_library_dependency_graph.return_value = {"nodes": [], "edges": []}

    win = DependencyGraphWindow("Test Game", mock_mgr)
    try:
        _drain_glib()

        win.debounced_refresh = MagicMock()

        event_bus.publish(DependenciesUpdated(game_id="test_game", mod_uid=_fixture_uid("789")))

        _drain_glib()

        win.debounced_refresh.assert_called_once_with(preserve_camera=True)
    finally:
        win.close()


def test_dependency_graph_reacts_to_mod_list_updated():
    Adw.init()
    mock_mgr = MagicMock()
    mock_mgr.get_library_dependency_graph.return_value = {"nodes": [], "edges": []}

    win = DependencyGraphWindow("Test Game", mock_mgr)
    try:
        _drain_glib()

        win.debounced_refresh = MagicMock()

        event_bus.publish(ModListUpdated(game_id="Test Game"))

        _drain_glib()

        win.debounced_refresh.assert_called_once_with(preserve_camera=True)
    finally:
        win.close()


def test_dependency_graph_reacts_to_profile_activated():
    Adw.init()
    mock_mgr = MagicMock()
    mock_mgr.get_library_dependency_graph.return_value = {"nodes": [], "edges": []}

    win = DependencyGraphWindow("Test Game", mock_mgr)
    try:
        _drain_glib()

        win.debounced_refresh = MagicMock()

        event_bus.publish(ProfileActivated(game_id="test_game", profile_id="modpack_a"))

        _drain_glib()

        win.debounced_refresh.assert_called_once_with(preserve_camera=True)
    finally:
        win.close()


def test_dependency_graph_reacts_to_game_selected():
    Adw.init()
    mock_mgr = MagicMock()
    mock_mgr.get_library_dependency_graph.return_value = {"nodes": [], "edges": []}

    win = DependencyGraphWindow("Test Game", mock_mgr)
    try:
        _drain_glib()

        win._refresh_graph = MagicMock()

        event_bus.publish(GameSelected(game_id="Another Game"))

        _drain_glib()

        assert win.game_name == "Another Game"
        assert win.game_domain == "anothergame"
        assert win.sub_lbl.get_text() == "Another Game"
        win._refresh_graph.assert_called_with(preserve_camera=False, silent=False)
    finally:
        win.close()


def test_debounced_refresh_coalesces_rapid_calls():
    Adw.init()
    mock_mgr = MagicMock()
    mock_mgr.get_library_dependency_graph.return_value = {"nodes": [], "edges": []}

    win = DependencyGraphWindow("Test Game", mock_mgr)
    try:
        _drain_glib()

        win._refresh_graph = MagicMock()

        # Call debounced_refresh multiple times in rapid succession
        win.debounced_refresh(preserve_camera=True, delay_ms=0)
        win.debounced_refresh(preserve_camera=True, delay_ms=0)
        win.debounced_refresh(preserve_camera=True, delay_ms=0)

        # Before timeout expires, _refresh_graph has not been called
        win._refresh_graph.assert_not_called()

        # Process main context for timeout to fire
        _drain_glib()

        # Should only have been called once with silent=True and preserve_camera=True
        win._refresh_graph.assert_called_once_with(preserve_camera=True, silent=True)
    finally:
        win.close()


@pytest.mark.parametrize("raises", [True, False])
def test_failed_sync_all_reports_failure(monkeypatch, raises):
    manager = MagicMock()
    if raises:
        manager.fetch_all_requirements.side_effect = OSError("network disconnected")
        detail = "network disconnected"
    else:
        manager.fetch_all_requirements.return_value = (0, 1, ["Test Mod"])
        detail = "Test Mod"
    jobs = []
    monkeypatch.setattr(
        graph_window, "run_in_background", lambda *args, **kwargs: jobs.append(args)
    )
    win = DependencyGraphWindow("test_game", manager)
    try:
        win.show_toast = MagicMock()
        win._on_sync_all_clicked(win.sync_all_btn)
        task, success, error = jobs[1]
        assert not win.sync_all_btn.get_sensitive()
        try:
            result = task()
        except OSError as exc:
            error(exc)
        else:
            success(result)

        manager.fetch_all_requirements.assert_called_once_with("test_game")
        assert win.show_toast.call_args.args == (
            translate("ui.preferences.behavior.dependencies.fetch_failed", error=detail),
        )
        assert all(
            call.args != (translate("ui.dependency_graph.sync_complete"),)
            for call in win.show_toast.call_args_list
        )
    finally:
        win.close()


def test_graph_discards_superseded_refresh(monkeypatch):
    manager = MagicMock()
    latest_node = {"id": "latest_uid", "name": "Latest Mod", "provider_mod_id": "1234"}
    manager.get_library_dependency_graph.side_effect = lambda game, **_kwargs: {
        "nodes": [latest_node] if game == "latest_game" else [{"id": "old_uid"}],
        "edges": [],
    }
    jobs = []

    def enqueue(task, on_success, on_error):
        jobs.append((task, on_success, on_error))

    monkeypatch.setattr(graph_window, "run_in_background", enqueue)
    win = DependencyGraphWindow("old_game", manager)
    try:
        win.graph_view.set_graph_data = MagicMock()
        win.show_toast = MagicMock()
        win._on_game_selected_evt(GameSelected(game_id="latest_game"))
        # A silent refresh can supersede a refresh that displayed the loading overlay.
        win._refresh_graph()
        first, second, latest = jobs
        latest[1](latest[0]())
        first[1](first[0]())
        second[2](OSError("stale error"))

        win.graph_view.set_graph_data.assert_called_once()
        call = win.graph_view.set_graph_data.call_args
        assert call.args[0] == [latest_node]
        assert call.kwargs["game_domain"] == "latest_game"
        manager.get_library_dependency_graph.assert_any_call("old_game", focus_mod_uid=None)
        assert not win.loading_box.get_visible()
        win.show_toast.assert_not_called()

    finally:
        win.close()


def test_graph_actions_skip_confirmation_after_close(monkeypatch):
    manager = MagicMock()
    jobs = []
    monkeypatch.setattr(graph_window, "run_in_background", MagicMock())
    monkeypatch.setattr(graph_actions, "run_in_background", lambda *args: jobs.append(args))
    confirm = MagicMock()
    monkeypatch.setattr(graph_actions, "confirm_toggle_tier", confirm)
    win = DependencyGraphWindow("test_game", manager)
    win.show_toast = MagicMock()
    try:
        win.actions.toggle_core("mod_uid", "Test Mod")
        task, success, error = jobs.pop()
        win.close()

        success(task())
        error(OSError("late failure"))
        win.actions.toggle_utility("mod_uid", "Test Mod")

        manager.get_framework_overrides.assert_called_once_with("test_game")
        confirm.assert_not_called()
        win.show_toast.assert_not_called()
        assert not jobs
    finally:
        win.close()


def test_graph_action_uses_original_game_and_only_reports_current_errors(monkeypatch):
    manager = MagicMock()
    jobs = []
    monkeypatch.setattr(graph_window, "run_in_background", MagicMock())
    monkeypatch.setattr(graph_actions, "run_in_background", lambda *args: jobs.append(args))
    win = DependencyGraphWindow("old_game", manager)
    try:
        win.show_toast = MagicMock()
        win.actions.toggle_ignore("mod_uid", "Test Mod")
        win._on_game_selected_evt(GameSelected(game_id="new_game"))
        task, success, _ = jobs.pop()
        success(task())
        manager.db.get_all_requirements_for_game.assert_called_once_with("old_game")
        manager.set_ignored_dependency_for_all.assert_called_once_with("old_game", "mod_uid", True)
        win.show_toast.assert_not_called()

        win.actions.toggle_optional("mod_uid", "Test Mod")
        _, _, error = jobs.pop()
        error(OSError("database unavailable"))
        win.show_toast.assert_called_once_with(
            translate("ui.troubleshooting.toasts.action_failed", error="database unavailable")
        )
    finally:
        win.close()


def test_graph_property_dialog_refreshes_once_when_singleton_closes(monkeypatch):
    monkeypatch.setattr(graph_window, "run_in_background", MagicMock())
    props = Gtk.Window()
    open_properties = MagicMock(return_value=props)
    monkeypatch.setattr(ModPropertiesWindow, "open", open_properties)
    parent = MagicMock()
    item = ModItem(mod_uid="test_uid", title="Test Mod")
    parent.get_mod_item_by_id.return_value = item
    win = DependencyGraphWindow("test_game", MagicMock(), parent_window=parent)
    try:
        win._refresh_graph = MagicMock()
        win.actions.edit_dependency_dialog("test_uid", "Test Mod")
        win.actions.add_dependencies_dialog("test_uid", "Test Mod")
        assert parent.get_mod_item_by_id.call_count == 2
        assert open_properties.call_args.kwargs["item"] is item

        props.emit("close-request")
        win._refresh_graph.assert_called_once_with(preserve_camera=True)

        # Reconnecting for a new visit is allowed, but graph teardown releases the hook.
        win.actions.edit_dependency_dialog("test_uid", "Test Mod")
        win.close()
        props.emit("close-request")
        assert win._refresh_graph.call_count == 1
    finally:
        win.close()
        props.destroy()


def test_mod_manager_publishes_status_changed_on_enable_disable(tmp_path, request):
    parent_1 = _fixture_uid("111")
    from dunamodmanager.core.manager import ModManager
    from dunamodmanager.core.plugins.registry import plugin_registry

    deploy_dir = tmp_path / "deploy"
    staging_dir = tmp_path / "staging"
    dl_dir = tmp_path / "downloads"
    deploy_dir.mkdir(parents=True)
    staging_dir.mkdir(parents=True)
    dl_dir.mkdir(parents=True)

    plugin = plugin_registry.get_plugin("Test Game")
    plugin.deployment_root = deploy_dir

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.data_dir = tmp_path / "data"
    mock_config.get_game_download_dir.return_value = dl_dir
    mock_config.get_game_staging_dir.return_value = staging_dir

    published_events = []
    unsub = event_bus.subscribe(ModStatusChanged, lambda evt: published_events.append(evt))

    try:
        with (
            patch("dunamodmanager.core.manager.config", mock_config),
            patch("dunamodmanager.core.staging.config", mock_config),
        ):
            mgr = ModManager()
            request.addfinalizer(mgr.close)
            _arrange_identity(mgr.db, parent_1, "test_game", "111")
            mod_uid = parent_1
            title = "Sample Mod"
            fname = "sample.zip"
            mgr.db.save_local_file("test_game", mod_uid, fname, "Downloaded")

            # Create dummy archive
            archive_file = dl_dir / fname
            with zipfile.ZipFile(archive_file, "w") as zf:
                zf.writestr("archive/pc/mod/test.archive", "dummy")

            # Create dummy staging directory with .dmm_staged marker
            mod_stage = staging_dir / f"Sample_Mod_{mod_uid}"
            mod_stage.mkdir(parents=True)
            (mod_stage / "mod.bin").write_text("data")
            (mod_stage / ".dmm_staged").write_text(fname)

            # Enable mod
            mgr.enable_mod("Test Game", mod_uid, title, fname)
            assert any(e.mod_uid == mod_uid and e.new_status == "Enabled" for e in published_events)

            published_events.clear()

            # Disable mod
            mgr.disable_mod("Test Game", mod_uid, title, fname)
            assert any(
                e.mod_uid == mod_uid and e.new_status == "Disabled" for e in published_events
            )
    finally:
        unsub()


def _fixture_uid(label):
    from uuid import NAMESPACE_URL, uuid5

    return str(uuid5(NAMESPACE_URL, "dmm-test:" + label))


def _mod_identity(database, game_domain, provider_id):
    """Allocate fixture parents through the real identity registry."""
    from dunamodmanager.core.db.repositories.mod_identities_repo import ModIdentitiesRepository
    from dunamodmanager.core.models.enums import ModSourceType
    from dunamodmanager.core.models.mod_identity import ProviderModReference

    connection = getattr(database, "conn_mgr", database)
    return (
        ModIdentitiesRepository(connection)
        .get_or_create(ProviderModReference(game_domain, ModSourceType.NEXUS, provider_id))
        .mod_uid
    )
