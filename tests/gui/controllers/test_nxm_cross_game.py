"""Unit and behavioral tests for Cross-Game NXM Download Routing and Download History context."""

from unittest.mock import MagicMock, patch

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gio  # type: ignore # noqa: E402

from dunamodmanager.core.downloader import DownloadJob  # noqa: E402
from dunamodmanager.gui.controllers.navigation import NavigationController  # noqa: E402
from dunamodmanager.gui.downloads.pane import DownloadsPane  # noqa: E402
from dunamodmanager.gui.main_window import MainWindow  # noqa: E402
from dunamodmanager.gui.models import ModItem  # noqa: E402


def _create_mock_plugin(
    game_id: str, domain_name: str, display_name: str, is_configured: bool = True
):
    plugin = MagicMock()
    plugin.game_id = game_id
    plugin.domain_name = domain_name
    plugin.display_name = display_name
    plugin.is_configured = is_configured
    return plugin


def test_download_history_click_delegates_to_window() -> None:
    """Clicking a row in download history invokes switch_to_mods_list with job game and mod ID."""
    pane = DownloadsPane()
    try:
        mock_window = MagicMock()
        mock_window.switch_to_mods_list = MagicMock()
        pane.window = mock_window

        job = DownloadJob(
            game_domain="test_game_b",
            mod_uid="98679a96-926f-5000-a8f2-1eebf0e9c33e",
            file_id="808",
            url="",
            title="Test Mod",
            status="Completed",
            expected_filename="test_mod_archive.zip",
        )

        pane._on_row_click(job)
        mock_window.switch_to_mods_list.assert_called_once_with(
            "test_game_b", "98679a96-926f-5000-a8f2-1eebf0e9c33e"
        )
    finally:
        pane._on_destroy()


def test_download_history_requires_permanent_parent_identity():
    """A download cannot silently become an unbound filename-only library record."""
    import pytest

    with pytest.raises(TypeError):
        DownloadJob(game_domain="test_game", mod_uid=None, file_id="808", url="")


def test_navigation_switch_to_mods_list_cross_game_context_switch() -> None:
    """switch_to_mods_list switches active game when target game differs from active game."""
    win = MagicMock()
    win._scroll_to_mod_source_id = 0
    win._search_query = ""
    win.search_entry.get_text.return_value = ""
    win.has_active_filters = False
    win.selection_model = MagicMock()
    win.selection_model.get_n_items.return_value = 0
    win.list_store = Gio.ListStore.new(ModItem)
    win.nav_list = MagicMock()
    win.nav_list.get_first_child.return_value = None
    win.on_game_selected = MagicMock()
    win.stack = MagicMock()

    controller = NavigationController(win)

    plugin_a = _create_mock_plugin("test_game_a", "testgame_a", "Test Game A", is_configured=True)
    plugin_b = _create_mock_plugin("test_game_b", "testgame_b", "Test Game B", is_configured=True)

    def _find_plugin(ident: str):
        if ident in ("test_game_a", "testgame_a"):
            return plugin_a
        if ident in ("test_game_b", "testgame_b"):
            return plugin_b
        return None

    with (
        patch(
            "dunamodmanager.gui.controllers.navigation.get_active_game_id",
            return_value="test_game_a",
        ),
        patch(
            "dunamodmanager.gui.controllers.navigation.plugin_registry.find_plugin",
            side_effect=_find_plugin,
        ),
    ):
        controller.switch_to_mods_list("test_game_b", "500")

    win.on_game_selected.assert_called_once_with("test_game_b")
    win.stack.set_visible_child_name.assert_called_with("list")


def test_handle_protocol_url_dispatches_properly() -> None:
    """Protocol URLs reach the corresponding handler on a real window."""
    win = MainWindow()
    try:
        with (
            patch.object(win, "handle_ror2mm_url") as thunderstore,
            patch.object(win, "handle_nxm_url") as nexus,
        ):
            url = "ror2mm://v1/install/thunderstore.io/author/pkg/1.0.0/"
            win.handle_protocol_url(url)
            thunderstore.assert_called_once_with(url)
            nexus.assert_not_called()

            thunderstore.reset_mock()
            win.handle_protocol_url("nxm://game/mods/1/files/2")
            nexus.assert_called_once_with("nxm://game/mods/1/files/2")
            thunderstore.assert_not_called()
    finally:
        win.destroy()


def test_is_protocol_game_managed_excludes_unconfigured_bundled_preset_with_db_rows(
    tmp_path,
) -> None:
    """Protocol routing must treat a deleted bundled preset with leftover DB rows as unmanaged."""
    from dunamodmanager.core.plugins.base import BaseGamePlugin

    win = MainWindow.__new__(MainWindow)
    win.manager = MagicMock()
    win.manager.db.get_known_games.return_value = ["deleted_bundled", "unmounted_game"]

    deleted_bundled = BaseGamePlugin(
        game_id="Deleted Bundled",
        domain_name="deleted_bundled",
        display_name="Deleted Bundled",
        deployment_root=None,
    )
    unmounted_configured = BaseGamePlugin(
        game_id="Unmounted Game",
        domain_name="unmounted_game",
        display_name="Unmounted Game",
        deployment_root=tmp_path / "missing_drive" / "game",
    )

    assert win._is_protocol_game_managed(deleted_bundled) is False
    assert win._is_protocol_game_managed(unmounted_configured) is True


pytestmark = pytest.mark.usefixtures("test_plugin")
