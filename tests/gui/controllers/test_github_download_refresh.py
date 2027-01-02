from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Gio", "2.0")
from gi.repository import Gio, Gtk  # noqa: E402

from dunamodmanager.core.config import config  # noqa: E402
from dunamodmanager.core.events import DownloadCompleted, ModListUpdated, event_bus  # noqa: E402
from dunamodmanager.gui.controllers.mod_actions.ingestion import (  # noqa: E402
    IngestionActionsMixin,
)
from dunamodmanager.gui.controllers.mod_sync import ModSyncController  # noqa: E402
from dunamodmanager.gui.models import ModItem  # noqa: E402


class _MockWindow:
    def __init__(self) -> None:
        self.active_game = "test_game"
        self.viewed_profile_id = None
        self.profile_draft_session = None
        self.list_store = Gio.ListStore.new(ModItem)
        self.selection_model = Gtk.SingleSelection.new(self.list_store)
        self.stack = Gtk.Stack()
        self.stack.add_named(Gtk.Box(), "empty")
        self.stack.add_named(Gtk.Box(), "list")
        self.stack.set_visible_child_name("empty")
        self.filter = MagicMock()
        self.details_pane = MagicMock()
        self.details_pane.current_item = None
        self.downloads_pane = MagicMock()
        self._mod_index_by_group: dict[str, ModItem] = {}
        self._mod_index_by_id: dict[str, ModItem] = {}
        self._selection_idle_id = 0
        self.col_scroll = MagicMock()
        self.spinner = MagicMock()

    def get_mounted_pane(self, stack_name: str) -> object | None:
        return self.downloads_pane if stack_name == "downloads" else None

    def _get_selected_mods(self) -> list[ModItem]:
        return []

    def _get_mod_item_by_id(self, mod_uid: str) -> ModItem | None:
        return self._mod_index_by_id.get(str(mod_uid))

    def _refresh_item_inplace(self, item: ModItem) -> None:
        pass

    def _build_filter_panel_content(self) -> None:
        pass


class _MockModActions(IngestionActionsMixin):
    def __init__(self, window: _MockWindow) -> None:
        self.window = window


def test_on_download_completed_dispatches_reload_for_matching_game(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DownloadCompleted event triggers reload_mod_item when game matches active game."""
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.mod_actions.ingestion.get_game_domain",
        lambda g: "test_game" if g in ("test_game", "Test Game") else "other_game",
    )
    win = _MockWindow()
    win.reload_mod_item = MagicMock()  # type: ignore[attr-defined]
    actions = _MockModActions(win)

    ev = DownloadCompleted(
        game_domain="test_game",
        mod_uid="3f0f9d8b-690c-5e9e-a009-1eb023b6169c",
        file_id="asset_456",
        file_name="repo-1.0.0.zip",
        file_path=Path("/tmp/repo-1.0.0.zip"),
        title="Repo Mod",
    )

    actions._on_download_completed(ev)
    win.reload_mod_item.assert_called_once_with("3f0f9d8b-690c-5e9e-a009-1eb023b6169c")
    win.downloads_pane.reload_history.assert_called_once()


def test_on_download_completed_ignores_other_game(monkeypatch: pytest.MonkeyPatch) -> None:
    """DownloadCompleted event does not reload mod item if event belongs to another game."""
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.mod_actions.ingestion.get_game_domain",
        lambda g: "other_game" if g == "other_game" else "test_game",
    )
    win = _MockWindow()
    win.reload_mod_item = MagicMock()  # type: ignore[attr-defined]
    actions = _MockModActions(win)

    ev = DownloadCompleted(
        game_domain="other_game",
        mod_uid="3f0f9d8b-690c-5e9e-a009-1eb023b6169c",
        file_id="asset_456",
        file_name="repo-1.0.0.zip",
        file_path=Path("/tmp/repo-1.0.0.zip"),
        title="Repo Mod",
    )

    actions._on_download_completed(ev)
    win.reload_mod_item.assert_not_called()
    win.downloads_pane.reload_history.assert_called_once()


def test_reload_mod_item_adds_new_github_mod_and_updates_ui(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """reload_mod_item creates ModItem, appends to store, transitions stack, and emits event."""
    monkeypatch.setattr(config, "get_active_game_id", lambda: "test_game")
    win = _MockWindow()
    win.stack.set_visible_child_name("empty")
    ctrl = ModSyncController(win)  # type: ignore[arg-type]

    fake_mod_dict = {
        "mod_uid": "3f0f9d8b-690c-5e9e-a009-1eb023b6169c",
        "title": "Repo Mod",
        "game_domain": "test_game",
        "files": [{"file_name": "repo-1.0.0.zip", "status": "Downloaded"}],
        "active_file": "repo-1.0.0.zip",
        "author": "owner",
        "version": "1.0.0",
        "status": "Downloaded",
    }

    mock_manager = MagicMock()
    mock_manager.get_local_mods.return_value = [fake_mod_dict]
    ctrl.manager = mock_manager

    events_received: list[ModListUpdated] = []
    unsub = event_bus.subscribe(ModListUpdated, events_received.append)
    try:
        with patch(
            "dunamodmanager.gui.controllers.mod_sync.run_in_background",
            side_effect=lambda task, ok, err: ok(task()),
        ):
            ctrl.reload_mod_item("3f0f9d8b-690c-5e9e-a009-1eb023b6169c")

        # Mod item appended to list store
        assert win.list_store.get_n_items() == 1
        item = win.list_store.get_item(0)
        assert isinstance(item, ModItem)
        assert item.mod_uid == "3f0f9d8b-690c-5e9e-a009-1eb023b6169c"

        # Stack switched from 'empty' to 'list'
        assert win.stack.get_visible_child_name() == "list"

        # Filter model updated
        win.filter.changed.assert_called_once_with(Gtk.FilterChange.DIFFERENT)

        # ModListUpdated event published
        assert any(e.game_id == "test_game" for e in events_received)
    finally:
        unsub()


def test_reload_mod_item_deduplicates_in_flight_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Simultaneous reload_mod_item calls for the same mod ID are deduplicated while in-flight."""
    monkeypatch.setattr(config, "get_active_game_id", lambda: "test_game")
    win = _MockWindow()
    ctrl = ModSyncController(win)  # type: ignore[arg-type]

    run_bg_calls = []
    with patch(
        "dunamodmanager.gui.controllers.mod_sync.run_in_background",
        side_effect=lambda task, ok, err: run_bg_calls.append(task),
    ):
        ctrl.reload_mod_item("github_owner_repo_999")
        ctrl.reload_mod_item("github_owner_repo_999")

    # Only one background task was scheduled
    assert len(run_bg_calls) == 1
    assert ("test_game", "github_owner_repo_999") in ctrl._pending_mod_reloads
