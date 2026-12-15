"""Downloads navigation and recovery at the secondary download entry points."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from gi.repository import GLib

from dunamodmanager.core.config import config
from dunamodmanager.core.i18n import translate
from dunamodmanager.gui.controllers.update_checker import UpdateCheckController
from dunamodmanager.gui.dialogs import provider_mod_dialog
from dunamodmanager.gui.mod_details import requirements_section
from dunamodmanager.gui.models import ModItem

GITHUB_URL = "https://github.com/TestTeam/TestPackage"
THUNDERSTORE_URL = "https://thunderstore.io/c/test-community/p/TestTeam/TestPackage/"
NEXUS_URL = "https://www.nexusmods.com/test_game/mods/123"
MOD_UID = "4e444f38-d3b0-53f1-8298-b58bca08cb77"


def _dispatch(task, on_success=None, on_error=None):
    try:
        result = task()
    except Exception as error:
        if on_error is None:
            raise
        on_error(error)
    else:
        if on_success is not None:
            on_success(result)


@pytest.fixture
def download_window():
    # This is the MainWindow navigation API. No view_stack is exposed.
    return SimpleNamespace(manager=Mock(), switch_to_downloads=Mock(), show_toast=Mock())


@pytest.mark.parametrize("focus", [False, True])
@pytest.mark.parametrize(
    ("dialog_type", "url", "download_method"),
    [
        (provider_mod_dialog.AddGitHubModDialog, GITHUB_URL, "download_github_release_asset"),
        (
            provider_mod_dialog.AddThunderstoreModDialog,
            THUNDERSTORE_URL,
            "download_thunderstore_package",
        ),
    ],
)
def test_add_mod_download_respects_focus(
    monkeypatch, test_plugin, download_window, focus, dialog_type, url, download_method
):
    monkeypatch.setattr(config, "focus_downloads_on_start", focus)
    monkeypatch.setattr(provider_mod_dialog, "run_in_background", _dispatch)
    controller = SimpleNamespace(
        manager=download_window.manager, window=download_window, show_toast=Mock()
    )
    dialog = dialog_type(controller=controller, game_id=test_plugin.game_id)
    try:
        dialog.url_row.set_text(url)
        dialog.confirm_btn.emit("clicked")
        download = getattr(controller.manager, download_method)
        download.assert_called_once()
        assert download.call_args.args[:2] == (test_plugin.game_id, url)
        assert download_window.switch_to_downloads.call_count == int(focus)
    finally:
        dialog.destroy()


@pytest.mark.parametrize("focus", [False, True])
@pytest.mark.parametrize(
    ("provider", "url", "download_method"),
    [
        ("github", GITHUB_URL, "download_github_release_asset"),
        ("thunderstore", THUNDERSTORE_URL, "download_thunderstore_package"),
        ("nexus", NEXUS_URL, "download_mod"),
    ],
)
def test_update_download_respects_focus(
    monkeypatch, test_plugin, download_window, focus, provider, url, download_method
):
    monkeypatch.setattr(config, "focus_downloads_on_start", focus)
    monkeypatch.setattr(config, f"open_{provider}_updates_in_browser", False)
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.update_checker.run_in_background", _dispatch
    )
    window = download_window
    window.manager.get_mod_browser_url.return_value = url
    window.manager.db.get_mod_files_all.return_value = []
    controller = UpdateCheckController(window)
    item = ModItem(mod_uid=MOD_UID, source=provider, title="Test Package", update_file_id="456")

    controller.open_update_urls([item])

    download = getattr(window.manager, download_method)
    download.assert_called_once()
    assert download.call_args.args[0] == test_plugin.game_id
    assert window.switch_to_downloads.call_count == int(focus)


@pytest.mark.parametrize("focus", [False, True])
@pytest.mark.parametrize("failure", ["before_queue", "during_transfer"])
def test_requirement_download_is_visible_and_retryable(
    monkeypatch, test_plugin, download_window, focus, failure
):
    monkeypatch.setattr(config, "focus_downloads_on_start", focus)
    monkeypatch.setattr(requirements_section, "run_in_background", _dispatch)
    manager = download_window.manager
    manager.get_dependency_status.return_value = []
    manager.get_mod_dlc_requirements.return_value = []
    download = manager.download_thunderstore_package
    if failure == "before_queue":
        download.side_effect = [ConnectionError("connection lost"), MOD_UID]
    else:
        download.return_value = MOD_UID
    mod = ModItem(mod_uid=MOD_UID, title="Test Mod")
    section = requirements_section.ModRequirementsSection(
        manager=download_window.manager,
        get_current_item=lambda: mod,
        get_root_window=lambda: download_window,
    )
    card = section._create_requirement_card(
        {"req_mod_name": "Test Dependency", "url": THUNDERSTORE_URL, "status": "missing"},
        mod,
        test_plugin.game_id,
    )
    context = GLib.MainContext.default()
    try:
        button = card.btn_install_ts
        button.emit("clicked")
        download.assert_called_once()
        if failure == "during_transfer":
            assert not button.get_sensitive()
            assert download_window.switch_to_downloads.call_count == int(focus)
            download.call_args.kwargs["on_error"]("connection lost")
            while context.pending():
                context.iteration(False)
        else:
            assert download_window.switch_to_downloads.call_count == 0
        assert button.get_sensitive()
        download_window.show_toast.assert_called_with(
            translate(
                "ui.mod_details.install_req_thunderstore_failed",
                name="Test Dependency",
                error="connection lost",
            )
        )

        button.emit("clicked")
        assert download.call_count == 2
        assert download.call_args.args == (test_plugin.game_id, THUNDERSTORE_URL)
        assert not button.get_sensitive()
        expected_switches = 2 * int(focus) if failure == "during_transfer" else int(focus)
        assert download_window.switch_to_downloads.call_count == expected_switches

        download.call_args.kwargs["on_complete"](Mock())
        while context.pending():
            context.iteration(False)
        assert button.get_sensitive()
        manager.get_dependency_status.assert_called_once_with(test_plugin.game_id, MOD_UID)
    finally:
        card.cleanup()
        section.cleanup()
