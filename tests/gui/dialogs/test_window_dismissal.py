# pyright: reportAttributeAccessIssue=false
"""Unit tests verifying window dismissal (Escape key) and title button configuration."""

from unittest.mock import MagicMock, patch

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
from gi.repository import Adw, Gdk, Gtk  # noqa: E402

from dunamodmanager.core.services.dmm_update_service import DmmReleaseInfo  # noqa: E402
from dunamodmanager.gui.batch_requirements_dialog import (  # noqa: E402
    BatchAssignRequirementsDialog,
)
from dunamodmanager.gui.components.search_picker import SearchPickerDialog  # noqa: E402
from dunamodmanager.gui.components.tools.tool_config_dialog import (  # noqa: E402
    ToolConfigDialog,
)
from dunamodmanager.gui.dependency_graph.dialogs.add_ignored_dependency import (  # noqa: E402
    AddIgnoredDependencyDialog,
)
from dunamodmanager.gui.dependency_graph.dialogs.dependency_alias import (  # noqa: E402
    DependencyAliasDialog,
)
from dunamodmanager.gui.dependency_graph.dialogs.ignored_dependency import (  # noqa: E402
    IgnoredDependencySelectorDialog,
)
from dunamodmanager.gui.dependency_graph.window import (  # noqa: E402
    DependencyGraphWindow,
)
from dunamodmanager.gui.dmm_update_dialog import DmmUpdateDialog  # noqa: E402
from dunamodmanager.gui.models import ModItem  # noqa: E402
from dunamodmanager.gui.preferences.dialogs.custom_game import (  # noqa: E402
    AddCustomGameDialog,
)
from dunamodmanager.gui.preferences.dialogs.ignored_updates import (  # noqa: E402
    IgnoredUpdatesDialog,
)
from dunamodmanager.gui.preferences.dialogs.keyword_rule import (  # noqa: E402
    KeywordRuleDialog,
)
from dunamodmanager.gui.profiles_dialog import (  # noqa: E402
    ProfilesDialog,
    UrlImportDialog,
)
from dunamodmanager.gui.recipe_editor_dialog import RecipeEditorDialog  # noqa: E402
from dunamodmanager.gui.tags_dialog import TagsDialog  # noqa: E402
from dunamodmanager.gui.variant_dialog import VariantSelectorDialog  # noqa: E402


def _trigger_escape(window: Gtk.Widget) -> bool:
    """Helper to simulate Escape key press on a widget with EventControllerKey."""
    controllers = window.observe_controllers()
    for i in range(controllers.get_n_items()):
        ctrl = controllers.get_item(i)
        if isinstance(ctrl, Gtk.EventControllerKey):
            # Emit key-pressed with Gdk.KEY_Escape
            return bool(ctrl.emit("key-pressed", Gdk.KEY_Escape, 0, Gdk.ModifierType(0)))
    return False


def _find_header_bar(root: Gtk.Widget) -> Adw.HeaderBar | None:
    """Walks the widget hierarchy to find an Adw.HeaderBar."""
    if isinstance(root, Adw.HeaderBar):
        return root
    child = root.get_first_child()
    while child:
        res = _find_header_bar(child)
        if res:
            return res
        child = child.get_next_sibling()
    return None


@pytest.fixture
def dummy_parent():
    win = Gtk.Window()
    yield win
    win.destroy()


def test_dmm_update_dialog_dismissal_and_header(dummy_parent):
    rel = DmmReleaseInfo(
        version="2.0.0",
        tag_name="v2.0.0",
        release_date="2026-10-10",
        changelog_markdown="Changes",
    )
    dlg = DmmUpdateDialog(parent=dummy_parent, release=rel)
    header = _find_header_bar(dlg)
    assert header is not None
    assert header.get_show_end_title_buttons() is True

    with patch.object(dlg, "close") as mock_close:
        handled = _trigger_escape(dlg)
        assert handled is True
        mock_close.assert_called_once()
    dlg.destroy()


def test_variant_dialog_dismissal_and_header(dummy_parent):
    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Test Mod",
    )
    on_cancel = MagicMock()
    dlg = VariantSelectorDialog(
        parent=dummy_parent,
        mod_item=item,
        variants=["Var1", "Var2"],
        on_cancel_callback=on_cancel,
    )
    header = _find_header_bar(dlg)
    assert header is not None
    assert header.get_show_end_title_buttons() is True

    Gtk.Widget.set_visible(dlg, True)
    assert dlg.get_visible()
    assert _trigger_escape(dlg)
    on_cancel.assert_called_once()
    assert not dlg.get_visible()
    dlg.destroy()


def test_recipe_editor_dialog_header(dummy_parent):
    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Test Mod",
    )
    mock_mgr = MagicMock()
    dlg = RecipeEditorDialog(
        parent=dummy_parent,
        manager=mock_mgr,
        game_name="test_game",
        mod_item=item,
    )
    header = _find_header_bar(dlg)
    assert header is not None
    assert header.get_show_end_title_buttons() is True

    with patch.object(dlg, "close") as mock_close:
        handled = _trigger_escape(dlg)
        assert handled is True
        mock_close.assert_called_once()
    dlg.destroy()


def test_profiles_dialog_headers(dummy_parent):
    mock_mgr = MagicMock()
    dlg = ProfilesDialog(game_name="test_game", manager=mock_mgr, parent_window=dummy_parent)
    header = _find_header_bar(dlg)
    assert header is not None
    assert header.get_show_end_title_buttons() is True
    with patch.object(dlg, "close") as mock_close:
        assert _trigger_escape(dlg) is True
        mock_close.assert_called_once()
    dlg.destroy()

    dlg_url = UrlImportDialog(game_name="test_game", manager=mock_mgr, parent_window=dummy_parent)
    header_url = _find_header_bar(dlg_url)
    assert header_url is not None
    assert header_url.get_show_end_title_buttons() is True
    with patch.object(dlg_url, "close") as mock_close:
        assert _trigger_escape(dlg_url) is True
        mock_close.assert_called_once()
    dlg_url.destroy()


def test_tags_dialog_dismissal_and_header(dummy_parent):
    mock_mgr = MagicMock()
    dlg = TagsDialog(game_name="test_game", manager=mock_mgr, parent_window=dummy_parent)
    header = _find_header_bar(dlg)
    assert header is not None
    assert header.get_show_end_title_buttons() is True

    with patch.object(dlg, "close") as mock_close:
        handled = _trigger_escape(dlg)
        assert handled is True
        mock_close.assert_called_once()
    dlg.destroy()


def test_subdialogs_dismissal_and_headers(dummy_parent):
    mock_mgr = MagicMock()
    mock_mgr.db.get_installed_mod_summaries.return_value = []

    # KeywordRuleDialog
    dlg_kw = KeywordRuleDialog(parent=dummy_parent, old_pat="test")
    header_kw = _find_header_bar(dlg_kw)
    assert header_kw is not None
    assert header_kw.get_show_end_title_buttons() is True
    with patch.object(dlg_kw, "close") as mock_close:
        assert _trigger_escape(dlg_kw) is True
        mock_close.assert_called_once()
    dlg_kw.destroy()

    # IgnoredUpdatesDialog
    dlg_upd = IgnoredUpdatesDialog(parent=dummy_parent, manager=mock_mgr, game_name="test_game")
    header_upd = _find_header_bar(dlg_upd)
    assert header_upd is not None
    assert header_upd.get_show_end_title_buttons() is True
    with patch.object(dlg_upd, "close") as mock_close:
        assert _trigger_escape(dlg_upd) is True
        mock_close.assert_called_once()
    dlg_upd.destroy()

    # AddIgnoredDependencyDialog
    dlg_ign = AddIgnoredDependencyDialog(parent=dummy_parent, manager=mock_mgr)
    header_ign = _find_header_bar(dlg_ign)
    assert header_ign is not None
    assert header_ign.get_show_end_title_buttons() is True
    with patch.object(dlg_ign, "close") as mock_close:
        assert _trigger_escape(dlg_ign) is True
        mock_close.assert_called_once()
    dlg_ign.destroy()

    # DependencyAliasDialog
    dlg_alias = DependencyAliasDialog(parent=dummy_parent, manager=mock_mgr)
    header_alias = _find_header_bar(dlg_alias)
    assert header_alias is not None
    assert header_alias.get_show_end_title_buttons() is True
    with patch.object(dlg_alias, "close") as mock_close:
        assert _trigger_escape(dlg_alias) is True
        mock_close.assert_called_once()
    dlg_alias.destroy()

    # AddCustomGameDialog
    dlg_game = AddCustomGameDialog(parent=dummy_parent)
    header_game = _find_header_bar(dlg_game)
    assert header_game is not None
    assert header_game.get_show_end_title_buttons() is True
    with patch.object(dlg_game, "close") as mock_close:
        assert _trigger_escape(dlg_game) is True
        mock_close.assert_called_once()
    dlg_game.destroy()


def test_batch_requirements_and_search_picker_header(dummy_parent):
    mock_mgr = MagicMock()
    dlg_batch = BatchAssignRequirementsDialog(
        parent=dummy_parent,
        game_name="test_game",
        target_mods=[{"mod_uid": "27f9c579-86a8-52e2-a419-b6a1dde2e6f8", "title": "Mod 1"}],
        manager=mock_mgr,
    )
    header_batch = _find_header_bar(dlg_batch)
    assert header_batch is not None
    assert header_batch.get_show_end_title_buttons() is True
    with patch.object(dlg_batch, "close") as mock_close:
        assert _trigger_escape(dlg_batch) is True
        mock_close.assert_called_once()
    dlg_batch.destroy()

    dlg_search = SearchPickerDialog(parent=dummy_parent, title="Pick Item", items=[])
    header_search = _find_header_bar(dlg_search)
    assert header_search is not None
    assert header_search.get_show_end_title_buttons() is True
    with patch.object(dlg_search, "close") as mock_close:
        assert _trigger_escape(dlg_search) is True
        mock_close.assert_called_once()
    dlg_search.destroy()


def test_tool_config_and_ignored_dep_selector(dummy_parent):
    mock_mgr = MagicMock()
    mock_mgr.db.get_all_requirements_for_game.return_value = []
    mock_mgr.db.get_installed_mod_summaries.return_value = []

    dlg_tool = ToolConfigDialog(parent=dummy_parent, game_id="test_game")
    header_tool = _find_header_bar(dlg_tool)
    assert header_tool is not None
    assert header_tool.get_show_end_title_buttons() is True
    with patch.object(dlg_tool, "close") as mock_close:
        assert _trigger_escape(dlg_tool) is True
        mock_close.assert_called_once()
    dlg_tool.destroy()

    dlg_sel = IgnoredDependencySelectorDialog(
        parent=dummy_parent,
        game_name="test_game",
        req_mod_uid="c1eadddb-e1c2-5adf-9f58-198d45560e11",
        req_mod_name="Test Req",
        manager=mock_mgr,
    )
    header_sel = _find_header_bar(dlg_sel)
    assert header_sel is not None
    assert header_sel.get_show_end_title_buttons() is True
    with patch.object(dlg_sel, "close") as mock_close:
        assert _trigger_escape(dlg_sel) is True
        mock_close.assert_called_once()
    dlg_sel.destroy()


def test_ignored_dependency_close_request_confirms_unsaved_changes(dummy_parent, monkeypatch):
    from tests.async_helpers import run_in_background_sync

    manager = MagicMock()
    manager.db.get_all_requirements_for_game.return_value = []
    manager.db.get_installed_mod_summaries.return_value = []
    monkeypatch.setattr(
        "dunamodmanager.gui.dependency_graph.dialogs.base.run_in_background",
        run_in_background_sync,
    )
    monkeypatch.setattr("dunamodmanager.core.manager.ModManager", lambda: manager)
    shown = []
    monkeypatch.setattr(
        Adw.AlertDialog, "present", lambda dialog, parent: shown.append((dialog, parent))
    )
    selector = IgnoredDependencySelectorDialog(
        parent=dummy_parent,
        game_name="test_game",
        req_mod_uid="c1eadddb-e1c2-5adf-9f58-198d45560e11",
        req_mod_name="Test Req",
    )
    selector._dirty = True

    try:
        assert selector.emit("close-request") is True
        assert len(shown) == 1
        assert shown[0][1] is selector
        shown[0][0].emit("response", "cancel")
        manager.close.assert_not_called()

        assert selector.emit("close-request") is True
        assert len(shown) == 2
        shown[1][0].emit("response", "discard")
        assert selector.emit("close-request") is False
        manager.close.assert_called_once_with()
    finally:
        selector.destroy()


def test_dependency_graph_window_escape_and_header(dummy_parent):
    """Escape clears graph interaction state and leaves the standalone window open."""
    mock_mgr = MagicMock()
    mock_mgr.get_library_dependency_graph.return_value = {"nodes": [], "edges": []}
    DependencyGraphWindow._instance = None
    win = DependencyGraphWindow(
        game_name="test_game",
        mod_manager=mock_mgr,
        parent_window=dummy_parent,
    )
    try:
        assert win.parent_window is dummy_parent
        assert win.get_transient_for() is None
        header = _find_header_bar(win)
        assert header is not None
        assert header.get_show_end_title_buttons() is True

        with (
            patch.object(win, "close") as mock_close,
            patch.object(win.graph_view, "handle_escape") as handle_escape,
        ):
            handled = _trigger_escape(win)
            assert handled is True
            handle_escape.assert_called_once_with()
            mock_close.assert_not_called()
            assert DependencyGraphWindow._instance is win

        # The normal close action still dismisses the window and cleans up.
        win.close()
        assert DependencyGraphWindow._instance is None
    finally:
        win.destroy()
        DependencyGraphWindow._instance = None
