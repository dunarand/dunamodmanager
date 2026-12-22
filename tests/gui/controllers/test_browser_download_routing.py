"""Browser download journeys with synthetic games and mocked providers."""

from dataclasses import replace
from unittest.mock import Mock

import gi
import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.gui.main_window import MainWindow
from tests.nexus_payloads import nexus_file, nexus_metadata

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk  # noqa: E402

NXM_URL = "nxm://second_domain/mods/123/files/456?key=test-key&expires=123"
THUNDERSTORE_URL = "ror2mm://v1/install/thunderstore.io/TestTeam/TestPackage/1.2.3/"


@pytest.fixture
def browser_window(monkeypatch, test_plugin, tmp_path):
    active = replace(
        test_plugin,
        game_id="first_game",
        domain_name="first_domain",
        display_name="First Game",
        domains={"nexus": "first_domain", "thunderstore": "first-community"},
    )
    other_root = tmp_path / "second_game"
    other_root.mkdir()
    other = replace(
        active,
        game_id="second_game",
        domain_name="second_domain",
        display_name="Second Game",
        domains={"nexus": "second_domain", "thunderstore": "second-community"},
        deployment_root=other_root,
    )
    for game in (active, other):
        plugin_registry.register(game)
    config.state.active_game_id = active.game_id

    def dispatch(task, on_success=None, on_error=None, *args, heavy=False, **kwargs):
        try:
            result = task(*args, **kwargs)
        except Exception as error:
            if on_error is None:
                raise
            on_error(error)
        else:
            if on_success is not None:
                on_success(result)

    monkeypatch.setattr(config, "focus_downloads_on_start", False)
    monkeypatch.setattr("dunamodmanager.gui.main_window.run_in_background", dispatch)
    win = MainWindow()
    monkeypatch.setattr(win, "show_toast", Mock())
    service = win.manager.thunderstore_service
    response = Mock()
    monkeypatch.setattr(service, "_get_dev_delegate", lambda: None)
    monkeypatch.setattr(service, "_get", lambda *_args, **_kwargs: response)
    monkeypatch.setattr(service, "download_package", Mock())

    nexus = Mock()
    nexus.get_mod_files.return_value = {
        "files": [nexus_file(file_id="456", file_name="test-package.zip")],
        "file_updates": [],
    }
    nexus.get_mod.return_value = nexus_metadata(name="Test Package", version="1.2.3", category_id=1)
    nexus.get_download_link.return_value = [{"URI": "https://example.test/test-package.zip"}]
    win.manager.nexus_client = nexus
    monkeypatch.setattr(win.manager.nxm_service, "downloader", Mock())

    try:
        yield win, active, other, response
    finally:
        win.destroy()
        service.close()


def _list_in_communities(response, *communities):
    response.json.return_value = {
        "namespace": "TestTeam",
        "name": "TestPackage",
        "is_deprecated": False,
        "community_listings": [
            {"community": name, "categories": [], "has_nsfw_content": False} for name in communities
        ],
        "latest": {
            "version_number": "1.2.3",
            "description": "Package summary",
            "dependencies": [],
            "date_created": "2026-12-01T00:00:00Z",
        },
    }


@pytest.mark.parametrize("route", ["shared", "other", "unsupported"])
def test_thunderstore_browser_link_routes_using_listed_communities(browser_window, route):
    win, active, other, response = browser_window
    if route == "shared":
        _list_in_communities(
            response, other.thunderstore_community, active.thunderstore_community.upper()
        )
        target = active
    elif route == "other":
        _list_in_communities(response, other.thunderstore_community)
        target = other
    else:
        # The string also matches a game ID. Membership must use its Thunderstore community.
        _list_in_communities(response, active.game_id)
        target = None

    win.show_toast.reset_mock()
    win.handle_protocol_url(THUNDERSTORE_URL)

    download = win.manager.thunderstore_service.download_package
    if target is None:
        download.assert_not_called()
        assert config.active_game_id == active.game_id
        win.show_toast.assert_called_once()
    else:
        download.assert_called_once()
        assert download.call_args.kwargs["game_id"] == target.game_id
        assert download.call_args.kwargs["community"] == target.thunderstore_community
        assert download.call_args.kwargs["url_or_slug"] == THUNDERSTORE_URL
        assert config.active_game_id == target.game_id


@pytest.mark.parametrize("game", ["active", "other"])
def test_nxm_browser_link_queues_in_named_game(browser_window, game):
    win, active, other, _response = browser_window
    target = active if game == "active" else other
    url = NXM_URL.replace(other.domain_name, target.domain_name)
    win.handle_protocol_url(url)

    queue = win.manager.nxm_service.downloader.queue_download
    queue.assert_called_once()
    assert queue.call_args.args[0] == target.domain_name
    assert config.active_game_id == target.game_id


@pytest.mark.parametrize("url", [NXM_URL, THUNDERSTORE_URL])
@pytest.mark.parametrize("outcome", ["success", "dialog_cancel", "folder_cancel", "save_failed"])
def test_configure_browser_link_resumes_only_after_game_is_saved(
    browser_window, url, outcome, monkeypatch
):
    win, active, target, response = browser_window
    new_root = target.deployment_root
    plugin_registry.register(replace(target, deployment_root=None))
    _list_in_communities(response, target.thunderstore_community)

    picker = Mock()
    monkeypatch.setattr(Gtk, "FileDialog", lambda **_kwargs: picker)
    if outcome == "save_failed":
        monkeypatch.setattr(
            plugin_registry, "save_plugin", Mock(side_effect=PermissionError("denied"))
        )
    picker.select_folder_finish.return_value = Mock(get_path=lambda: str(new_root))
    if outcome == "folder_cancel":
        picker.select_folder_finish.side_effect = GLib.Error.new_literal(
            Gtk.dialog_error_quark(), "dismissed", Gtk.DialogError.DISMISSED
        )

    nxm = win.manager.nxm_service.downloader.queue_download
    thunderstore = win.manager.thunderstore_service.download_package
    win.show_toast.reset_mock()
    win.handle_protocol_url(url)
    nxm.assert_not_called()
    thunderstore.assert_not_called()

    dialog = win.get_visible_dialog()
    assert dialog is not None
    if outcome == "dialog_cancel":
        dialog.close()
        picker.select_folder.assert_not_called()
    else:
        configure_button = dialog.get_default_widget()
        assert isinstance(configure_button, Gtk.Button)
        configure_button.emit("clicked")
        picker.select_folder.assert_called_once()
        nxm.assert_not_called()
        thunderstore.assert_not_called()
        picker.select_folder.call_args.args[-1](picker, Mock())

    if outcome == "success":
        assert config.active_game_id == target.game_id
        assert plugin_registry.find_plugin(target.game_id).deployment_root == new_root
        assert (plugin_registry.plugins_dir / f"{target.domain_name}.yaml").exists()
        if url == NXM_URL:
            nxm.assert_called_once()
            assert nxm.call_args.args[0] == target.domain_name
            win.manager.nexus_client.get_download_link.assert_called_once_with(
                target.domain_name, "123", "456", key="test-key", expires="123"
            )
            thunderstore.assert_not_called()
        else:
            thunderstore.assert_called_once()
            assert thunderstore.call_args.kwargs["game_id"] == target.game_id
            assert thunderstore.call_args.kwargs["community"] == target.thunderstore_community
            assert thunderstore.call_args.kwargs["url_or_slug"] == url
            nxm.assert_not_called()
    else:
        assert config.active_game_id == active.game_id
        assert plugin_registry.find_plugin(target.game_id).deployment_root is None
        nxm.assert_not_called()
        thunderstore.assert_not_called()
        if outcome == "save_failed":
            win.show_toast.assert_called_once()
