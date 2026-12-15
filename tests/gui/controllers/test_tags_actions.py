from sqlite3 import OperationalError
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from gi.repository import GLib

from dunamodmanager.core.i18n import translate, translate_plural
from dunamodmanager.gui.controllers.mod_actions import tags
from dunamodmanager.gui.tags_dialog import TagsDialog
from tests.async_helpers import run_in_background_sync


@pytest.fixture
def tag_actions(monkeypatch, test_plugin):
    actions = tags.TagsActionsMixin()
    actions.window = MagicMock()
    actions.show_toast = MagicMock()
    item = SimpleNamespace(mod_uid="mod_a", title="Sample Mod")
    actions.window._get_mod_item_by_id.return_value = item
    actions.window._get_selected_mods.return_value = [
        item,
        SimpleNamespace(mod_uid="mod_b"),
        SimpleNamespace(mod_uid=None),
    ]
    open_dialog = MagicMock()
    pending = MagicMock()
    monkeypatch.setattr(TagsDialog, "open", open_dialog)
    monkeypatch.setattr(tags, "run_in_background", pending)
    return actions, open_dialog, pending, test_plugin.game_id


@pytest.mark.parametrize("batch", [False, True], ids=["single", "batch"])
@pytest.mark.parametrize("game_switch", [None, "before_save", "before_refresh"])
def test_tag_editor_refreshes_only_current_game(tag_actions, monkeypatch, batch, game_switch):
    actions, open_dialog, pending, game = tag_actions
    window = actions.window
    featured = [{"tag_id": "tag_1", "name": "Featured"}]
    actions.manager.get_tags_for_mod.return_value = featured
    actions.manager.get_all_mod_tags.return_value = {"mod_a": featured, "unselected": featured}
    if batch:
        actions.on_batch_add_tags_mod(None, None)
        expected = {"mod_uids": ["mod_a", "mod_b"]}
    else:
        actions.on_manage_tags_mod(None, GLib.Variant("s", "selected_row"))
        window._get_mod_item_by_id.assert_called_once_with("selected_row")
        expected = {"mod_uid": "mod_a", "mod_title": "Sample Mod"}

    open_dialog.assert_called_once()
    arguments = open_dialog.call_args.kwargs.copy()
    saved = arguments.pop("on_tags_updated")
    assert arguments == {
        "game_name": game,
        "manager": actions.manager,
        "parent_window": window,
        **expected,
    }
    if game_switch == "before_save":
        monkeypatch.setattr(tags, "get_active_game_id", lambda: "other_game")
    saved()
    if game_switch == "before_save":
        pending.assert_not_called()
    else:
        pending.assert_called_once()
        if game_switch == "before_refresh":
            monkeypatch.setattr(tags, "get_active_game_id", lambda: "other_game")
        run_in_background_sync(*pending.call_args.args)
        if batch:
            actions.manager.get_all_mod_tags.assert_called_once_with(game, include_internal=True)
        else:
            actions.manager.get_tags_for_mod.assert_called_once_with(game, "mod_a")

    if game_switch is None and batch:
        window.update_multiple_mod_tags_in_place.assert_called_once_with(
            {"mod_a": featured, "mod_b": []}
        )
    else:
        window.update_multiple_mod_tags_in_place.assert_not_called()
    if game_switch is None and not batch:
        window.update_mod_tags_in_place.assert_called_once_with("mod_a", featured)
    else:
        window.update_mod_tags_in_place.assert_not_called()


@pytest.mark.parametrize("outcome", ["missing", "success", "db_error", "stale_error"])
def test_batch_remove_tag_reports_only_current_game_outcomes(tag_actions, monkeypatch, outcome):
    actions, _, pending, game = tag_actions
    manager = actions.manager
    manager.get_tags.return_value = [{"name": "Featured", "tag_id": "tag_1"}]
    manager.get_all_mod_tags.return_value = {}
    error = OperationalError("database is locked")
    if outcome.endswith("error"):
        manager.remove_mod_tags_batch.side_effect = error
    name = "Missing" if outcome == "missing" else "Featured"

    actions.on_batch_remove_tags_mod(None, GLib.Variant("s", name))
    pending.assert_called_once()
    if outcome == "stale_error":
        monkeypatch.setattr(tags, "get_active_game_id", lambda: "other_game")
    run_in_background_sync(*pending.call_args.args)
    manager.get_tags.assert_called_once_with(game)
    if outcome == "missing":
        manager.remove_mod_tags_batch.assert_not_called()
    else:
        manager.remove_mod_tags_batch.assert_called_once_with(game, ["mod_a", "mod_b"], "tag_1")

    update = actions.window.update_multiple_mod_tags_in_place
    if outcome == "success":
        update.assert_called_once_with({"mod_a": [], "mod_b": []})
        actions.show_toast.assert_called_once_with(
            translate_plural("ui.controllers.mod_actions.tags.removed_tag_from_mods", 2, tag=name)
        )
    else:
        update.assert_not_called()
        manager.get_all_mod_tags.assert_not_called()
        if outcome == "db_error":
            actions.show_toast.assert_called_once_with(
                translate("ui.controllers.mod_actions.tags.remove_failed", error=str(error))
            )
        else:
            actions.show_toast.assert_not_called()
