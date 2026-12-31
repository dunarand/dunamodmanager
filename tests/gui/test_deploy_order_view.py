"""Tests for DeployOrderPane and ToolsSection load order navigation integration."""

import threading
from pathlib import Path
from typing import Any
from unittest.mock import ANY, MagicMock, patch

import gi  # type: ignore
import pytest

from tests.async_helpers import find_widgets, wait_until
from tests.gui.identity_data import uid as fixture_uid

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402  # type: ignore

from dunamodmanager.core.plugins import (  # noqa: E402
    BaseGamePlugin,
    DeployOrderConfig,
    plugin_registry,
)
from dunamodmanager.gui.library_pane.tools_section import ToolsSection  # noqa: E402
from dunamodmanager.gui.views.deploy_order_view import DeployOrderPane  # noqa: E402


@pytest.fixture(autouse=True)
def mounted_order_panes():
    windows = []
    panes = []

    def mount(pane):
        if pane.get_root() is None:
            window = Gtk.Window()
            window.set_default_size(1000, 700)
            window.set_child(pane)
            Gtk.Widget.set_visible(window, True)
            windows.append(window)
            panes.append(pane)
        return pane

    yield mount
    for pane in panes:
        pane._on_destroy()
    for window in windows:
        window.destroy()


def _ordered_rows(pane):
    by_uid = {row._mod_uid: row for row in pane._row_widgets if getattr(row, "_mod_uid", None)}
    return [
        by_uid[str(record.item["mod_uid"])]
        for record in pane.visible_model
        if record.item is not None and str(record.item["mod_uid"]) in by_uid
    ]


def render_rows(pane):
    pane._render_rows()
    if pane._items:
        wait_until(
            lambda: (
                bool(pane._row_widgets) and any(row.get_height() > 0 for row in pane._row_widgets)
            )
        )


def wait_for_viewport(pane):
    painted = []
    records = tuple(pane.visible_model)
    frame_clock = pane.get_frame_clock()
    handler = frame_clock.connect_after(
        "after-paint", lambda *_: painted.append(tuple(pane.visible_model) == records)
    )
    try:
        pane.order_list.queue_allocate()
        wait_until(lambda: any(painted))
    finally:
        frame_clock.disconnect(handler)


def test_tools_section_deploy_order_nav_item() -> None:
    """Test ToolsSection includes Deploy Order row and triggers activation callback."""
    mock_win = MagicMock()
    callback_called = False

    def on_open_order() -> None:
        nonlocal callback_called
        callback_called = True

    section = ToolsSection(mock_win, on_open_deploy_order=on_open_order)
    assert hasattr(section, "deploy_order_row")
    assert getattr(section.deploy_order_row, "target_id", None) == "deploy_order"

    cb = getattr(section.deploy_order_row, "_action_cb", None)
    assert callable(cb)
    cb()
    assert callback_called is True


def test_deploy_order_pane_unsupported_game() -> None:
    """Test DeployOrderPane renders unsupported status page when deploy order is disabled."""
    mock_win = MagicMock()
    mock_win.current_game = "unsupported_game"
    mock_mgr = MagicMock()

    unsupported_plugin = BaseGamePlugin(
        game_id="unsupported_game",
        domain_name="unsupported_game",
        display_name="Unsupported Game",
        deploy_order=DeployOrderConfig(enabled=False),
    )
    plugin_registry.register(unsupported_plugin)

    pane = DeployOrderPane(mock_win, mock_mgr)
    pane.load_orders()

    assert pane.stack.get_visible_child_name() == "unsupported"
    assert pane.relink_btn.get_sensitive() is False
    assert pane.reset_btn.get_sensitive() is False
    assert pane.rule_banner.get_revealed() is False


def test_deploy_order_pane_empty_state() -> None:
    """Test DeployOrderPane renders empty status page when no mods are ordered."""
    mock_win = MagicMock()
    mock_win.current_game = "mock_order_game"
    mock_mgr = MagicMock()

    supported_plugin = BaseGamePlugin(
        game_id="mock_order_game",
        domain_name="mock_order_game",
        display_name="Mock Order Game",
        deploy_order=DeployOrderConfig(
            enabled=True,
            rule="last_wins",
            target_patterns=["*.archive"],
        ),
    )
    plugin_registry.register(supported_plugin)

    mock_mgr.get_deploy_order.return_value = []

    pane = DeployOrderPane(mock_win, mock_mgr)
    # Directly invoke fetch logic
    pane._items = []
    pane._render_rows()

    assert pane.stack.get_visible_child_name() == "empty"


def test_deploy_order_pane_rows_and_move_action(
    monkeypatch: pytest.MonkeyPatch, mounted_order_panes
) -> None:
    """Test DeployOrderPane creates mod rows, editable entries, and handles moving items."""

    def sync_run_in_background(task: Any, on_success: Any = None, on_error: Any = None) -> None:
        try:
            res = task()
            if on_success:
                on_success(res)
        except Exception as e:
            if on_error:
                on_error(e)

    monkeypatch.setattr(
        "dunamodmanager.gui.views.deploy_order_view.run_in_background",
        sync_run_in_background,
    )

    mock_win = MagicMock()
    mock_win.current_game = "mock_order_game"
    mock_mgr = MagicMock()

    supported_plugin = BaseGamePlugin(
        game_id="mock_order_game",
        domain_name="mock_order_game",
        display_name="Mock Order Game",
        deploy_order=DeployOrderConfig(
            enabled=True,
            rule="last_wins",
            target_patterns=["*.archive"],
        ),
    )
    plugin_registry.register(supported_plugin)

    pane = DeployOrderPane(mock_win, mock_mgr)

    items = [
        {
            "game_id": "mock_order_game",
            "profile_id": "default",
            "mod_uid": "08a14791-9e48-57c1-98f4-efb2b6df2c25",
            "provider_mod_id": "1001",
            "order_index": 10,
            "tier": "HEAD",
            "title": "Test Audio Mod",
            "status": "enabled",
            "is_enabled": True,
        },
        {
            "game_id": "mock_order_game",
            "profile_id": "default",
            "mod_uid": "f91bd76e-ebf1-52d2-b4a3-6e16cdd22b07",
            "provider_mod_id": "1002",
            "order_index": 20,
            "tier": "HEAD",
            "title": "Test Texture Mod",
            "status": "downloaded",
            "is_enabled": False,
        },
    ]

    pane._items = list(items)
    mounted_order_panes(pane)
    render_rows(pane)

    assert pane.stack.get_visible_child_name() == "content"
    assert len(pane._row_widgets) == 2

    rows = _ordered_rows(pane)
    row0 = rows[0]
    row1 = rows[1]
    assert row0.get_title() == items[0]["title"]
    assert "1001" in (row0.get_subtitle() or "")
    assert row1.get_title() == items[1]["title"]
    assert "1002" in (row1.get_subtitle() or "")

    # Sequence label: simple numbers 1, 2...
    assert hasattr(row0, "_seq_label")
    assert row0._seq_label.get_label() == "1"
    assert row1._seq_label.get_label() == "2"

    # Compact Editable Order Index Entry exists on row
    assert hasattr(row0, "_order_entry")
    assert row0._order_entry.get_text() == "10"
    assert row1._order_entry.get_text() == "20"

    # Test editing order index updates in-memory and marks dirty
    row0._order_entry.set_text("50")
    pane._handle_entry_change(row0._order_entry, pane._items[0])
    assert mock_mgr.set_mod_deploy_order.call_count == 0
    assert pane._is_dirty is True
    assert pane.apply_btn.get_sensitive() is True
    assert pane.discard_btn.get_sensitive() is True

    # Re-sorted: mod 202 (index 20) now before mod 101 (index 50)
    assert pane._items[0]["mod_uid"] == "f91bd76e-ebf1-52d2-b4a3-6e16cdd22b07"
    assert pane._items[1]["mod_uid"] == "08a14791-9e48-57c1-98f4-efb2b6df2c25"

    # Drag reorder item 1 to 0 updates in-memory without calling manager yet
    pane._reorder_drag(1, 0)
    assert pane._items[0]["mod_uid"] == "08a14791-9e48-57c1-98f4-efb2b6df2c25"
    assert pane._items[1]["mod_uid"] == "f91bd76e-ebf1-52d2-b4a3-6e16cdd22b07"
    assert pane._is_dirty is True
    assert mock_mgr.reorder_mods.call_count == 0

    # Now clicking Apply commits the changes
    pane._on_apply_changes()
    mock_mgr.apply_deploy_orders.assert_called_once_with(
        "mock_order_game",
        [
            ("08a14791-9e48-57c1-98f4-efb2b6df2c25", "HEAD", 1, 100),
            ("f91bd76e-ebf1-52d2-b4a3-6e16cdd22b07", "HEAD", 2, 110),
        ],
        auto_relink=True,
        progress_callback=ANY,
    )
    assert pane._is_dirty is False
    assert pane.apply_btn.get_sensitive() is False
    assert pane.discard_btn.get_sensitive() is False


def test_deploy_order_model_is_complete_and_widgets_follow_viewport(mounted_order_panes):
    count = 1000
    window = MagicMock(current_game="test_game")
    pane = mounted_order_panes(DeployOrderPane(window, MagicMock()))
    pane._items = [
        dict(
            mod_uid=fixture_uid(i),
            title=f"Mod {i}",
            tier="HEAD",
            tier_index=i + 1,
            order_index=100 + i * 10,
        )
        for i in range(count)
    ]
    render_rows(pane)
    assert [record.item["mod_uid"] for record in pane.order_model] == [
        item["mod_uid"] for item in pane._items
    ]
    adjustment = pane.scrolled.get_vadjustment()
    wait_until(lambda: adjustment.get_upper() > adjustment.get_page_size())
    first = pane._items[0]["mod_uid"]
    last = pane._items[-1]["mod_uid"]
    assert first in {row._mod_uid for row in pane._row_widgets}
    initial_rows = len(pane._row_widgets)

    def _scroll_to_bottom() -> bool:
        target = max(0.0, adjustment.get_upper() - adjustment.get_page_size())
        if abs(adjustment.get_value() - target) > 1.0:
            adjustment.set_value(target)
        return last in {row._mod_uid for row in pane._row_widgets}

    wait_until(_scroll_to_bottom)
    rows = [
        row for row in find_widgets(pane.scrolled, Adw.ActionRow) if getattr(row, "_item", None)
    ]
    assert {row._mod_uid for row in rows} == {row._mod_uid for row in pane._row_widgets}
    # GTK's factory overscan is bounded independently of a thousand-record profile.
    assert max(initial_rows, len(rows)) < 250
    assert len(rows) < count // 2
    adjustment.set_value(0)
    wait_until(lambda: first in {row._mod_uid for row in pane._row_widgets})


def test_deploy_order_resize_at_top_requests_viewport_draw(monkeypatch, mounted_order_panes):
    pane = mounted_order_panes(DeployOrderPane(MagicMock(current_game="test_game"), MagicMock()))
    pane.stack.set_visible_child_name("content")
    wait_until(pane.order_list.get_mapped)
    adjustment = pane.scrolled.get_vadjustment()
    adjustment.configure(0, 0, 500, 1, 20, 50)
    draw = MagicMock()
    monkeypatch.setattr(pane.order_list, "queue_draw", draw)

    adjustment.set_page_size(150)
    assert adjustment.get_value() == 0
    draw.assert_called_once_with()

    pane._on_destroy()
    draw.reset_mock()
    adjustment.set_page_size(200)
    draw.assert_not_called()


def test_deploy_order_pane_jump_to_mod() -> None:
    """Test Jump to Mod button invokes select_mod_by_id on parent window."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()

    pane = DeployOrderPane(mock_win, mock_mgr)
    pane._on_jump_to_mod("08a14791-9e48-57c1-98f4-efb2b6df2c25")

    mock_win.select_mod_by_id.assert_called_once_with("08a14791-9e48-57c1-98f4-efb2b6df2c25")


def test_deploy_order_pane_reset_and_relink_actions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test reset order and relink all trigger manager operations."""

    def sync_run_in_background(task: Any, on_success: Any = None, on_error: Any = None) -> None:
        try:
            res = task()
            if on_success:
                on_success(res)
        except Exception as e:
            if on_error:
                on_error(e)

    monkeypatch.setattr(
        "dunamodmanager.gui.views.deploy_order_view.run_in_background",
        sync_run_in_background,
    )

    mock_win = MagicMock()
    mock_win.current_game = "testgame"
    mock_mgr = MagicMock()
    mock_mgr.deploy_order_service = MagicMock()

    pane = DeployOrderPane(mock_win, mock_mgr)

    pane._items = [
        {
            "mod_uid": "27f9c579-86a8-52e2-a419-b6a1dde2e6f8",
            "order_index": 50,
            "tier": "HEAD",
            "title": "Mod 1",
        },
        {
            "mod_uid": "7c38d926-28b5-5369-941e-1ccb751943be",
            "order_index": 999,
            "tier": "UNORDERED",
            "title": "Mod 2",
        },
    ]
    pane._render_rows()
    pane._on_reset_order()
    assert pane._is_dirty is True
    assert pane._items[0]["order_index"] is None
    assert pane._items[1]["order_index"] is None
    assert pane._items[0]["tier"] == "UNORDERED"
    assert pane._items[1]["tier"] == "UNORDERED"

    pane._on_relink_all()
    mock_mgr.relink_all_deploy_orders.assert_called_once_with("testgame", progress_callback=ANY)

    pane._on_auto_sort()
    mock_mgr.deploy_order_service.sort_body_by_conflicts.assert_called_once_with(
        game_name="testgame", profile_id=None, auto_relink=True
    )


def test_deploy_order_pane_cleanup_on_destroy() -> None:
    """Test DeployOrderPane cleans up event bus observers on destroy."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()

    pane = DeployOrderPane(mock_win, mock_mgr)
    assert len(pane._unsub_callbacks) == 3

    mock_unsub1 = MagicMock()
    mock_unsub2 = MagicMock()
    mock_unsub3 = MagicMock()
    pane._unsub_callbacks = [mock_unsub1, mock_unsub2, mock_unsub3]

    pane._on_destroy()
    mock_unsub1.assert_called_once()
    mock_unsub2.assert_called_once()
    mock_unsub3.assert_called_once()
    assert len(pane._unsub_callbacks) == 0


def test_deploy_order_pane_batch_progress_tracking(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test DeployOrderPane initiates and updates batch progress tasks on window."""

    def sync_run_in_background(task: Any, on_success: Any = None, on_error: Any = None) -> None:
        try:
            res = task()
            if on_success:
                on_success(res)
        except Exception as e:
            if on_error:
                on_error(e)

    monkeypatch.setattr(
        "dunamodmanager.gui.views.deploy_order_view.run_in_background",
        sync_run_in_background,
    )

    mock_win = MagicMock()
    mock_win.current_game = "test_game"
    mock_mgr = MagicMock()

    pane = DeployOrderPane(mock_win, mock_mgr)

    # 1. Apply changes triggers batch task
    pane._items = [
        {"mod_uid": "27f9c579-86a8-52e2-a419-b6a1dde2e6f8", "order_index": 1, "title": "Mod 1"}
    ]
    pane._render_rows()
    pane._set_dirty(True)
    pane._on_apply_changes()
    from tests.async_helpers import wait_until

    wait_until(lambda: mock_win.finish_batch_task.called)
    mock_win.start_batch_task.assert_any_call("deploy_order_apply", ANY, 1)
    mock_win.finish_batch_task.assert_any_call("deploy_order_apply", ANY, True)

    # 2. Relink all triggers batch task
    pane._items = [
        {"mod_uid": "27f9c579-86a8-52e2-a419-b6a1dde2e6f8", "order_index": 1, "title": "Mod 1"}
    ]
    pane._on_relink_all()
    wait_until(lambda: mock_win.finish_batch_task.call_count >= 2)
    mock_win.start_batch_task.assert_any_call("deploy_order_relink", ANY, 1)
    mock_win.finish_batch_task.assert_any_call("deploy_order_relink", ANY, True)

    # 3. Discard reverts dirty state
    pane._set_dirty(True)
    pane._on_discard_changes()
    assert pane._is_dirty is False


def test_deploy_order_pane_search_filtering(mounted_order_panes) -> None:
    """Test DeployOrderPane search bar filters rows by mod title and ID."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()

    pane = DeployOrderPane(mock_win, mock_mgr)
    assert hasattr(pane, "search_entry")

    pane._items = [
        {
            "mod_uid": "08a14791-9e48-57c1-98f4-efb2b6df2c25",
            "order_index": 1,
            "title": "Audio Overhaul",
        },
        {
            "mod_uid": "f91bd76e-ebf1-52d2-b4a3-6e16cdd22b07",
            "order_index": 2,
            "title": "Neon Texture Fix",
        },
    ]
    mounted_order_panes(pane)
    render_rows(pane)
    assert len(pane._row_widgets) == 2

    original = [item["mod_uid"] for item in pane._items]
    for query, expected in (
        ("audio", original[:1]),
        (original[1], original[1:]),
        ("nonexistent", []),
        ("", original),
    ):
        pane.search_entry.set_text(query)
        pane._search_debounce_timer.cancel()
        pane._refresh_visible_model()
        assert [r.item["mod_uid"] for r in pane.visible_model if r.item] == expected
        assert [r.item["mod_uid"] for r in pane.order_model] == original


def test_deploy_order_pane_drag_reorder(mounted_order_panes) -> None:
    """Test DeployOrderPane drag-and-drop reordering between arbitrary indices."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()

    pane = DeployOrderPane(mock_win, mock_mgr)
    pane._items = [
        {"mod_uid": "27f9c579-86a8-52e2-a419-b6a1dde2e6f8", "order_index": 1, "title": "Mod 1"},
        {"mod_uid": "7c38d926-28b5-5369-941e-1ccb751943be", "order_index": 2, "title": "Mod 2"},
        {"mod_uid": "e0a08ab1-70df-5fbd-8d98-2cdea45fd1ae", "order_index": 3, "title": "Mod 3"},
    ]
    mounted_order_panes(pane)
    render_rows(pane)
    assert len(pane._row_widgets) == 3

    # Move item 0 to position 2
    pane._reorder_drag(0, 2)
    assert [it["mod_uid"] for it in pane._items] == [
        "7c38d926-28b5-5369-941e-1ccb751943be",
        "e0a08ab1-70df-5fbd-8d98-2cdea45fd1ae",
        "27f9c579-86a8-52e2-a419-b6a1dde2e6f8",
    ]
    assert pane._is_dirty is True

    # Out of bounds should be a no-op
    pane._reorder_drag(-1, 2)
    assert [it["mod_uid"] for it in pane._items] == [
        "7c38d926-28b5-5369-941e-1ccb751943be",
        "e0a08ab1-70df-5fbd-8d98-2cdea45fd1ae",
        "27f9c579-86a8-52e2-a419-b6a1dde2e6f8",
    ]
    pane._reorder_drag(0, 5)
    assert [it["mod_uid"] for it in pane._items] == [
        "7c38d926-28b5-5369-941e-1ccb751943be",
        "e0a08ab1-70df-5fbd-8d98-2cdea45fd1ae",
        "27f9c579-86a8-52e2-a419-b6a1dde2e6f8",
    ]

    # Same index should be a no-op
    pane._reorder_drag(1, 1)
    assert [it["mod_uid"] for it in pane._items] == [
        "7c38d926-28b5-5369-941e-1ccb751943be",
        "e0a08ab1-70df-5fbd-8d98-2cdea45fd1ae",
        "27f9c579-86a8-52e2-a419-b6a1dde2e6f8",
    ]


def test_deploy_order_pane_discard_changes() -> None:
    """Test DeployOrderPane discarding changes resets dirty flag and reloads orders."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()

    pane = DeployOrderPane(mock_win, mock_mgr)
    pane._is_dirty = True
    pane.load_orders = MagicMock()

    pane._on_discard_changes()
    assert pane._is_dirty is False
    pane.load_orders.assert_called_once()


def test_deploy_order_pane_apply_changes_flow(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test DeployOrderPane apply changes flow with success and error handling."""

    def sync_run_in_background(task: Any, on_success: Any = None, on_error: Any = None) -> None:
        try:
            res = task()
            if on_success:
                on_success(res)
        except Exception as e:
            if on_error:
                on_error(e)

    monkeypatch.setattr(
        "dunamodmanager.gui.views.deploy_order_view.run_in_background",
        sync_run_in_background,
    )

    mock_win = MagicMock()
    mock_win.current_game = "testgame"
    mock_mgr = MagicMock()
    mock_mgr.apply_deploy_orders = MagicMock()

    pane = DeployOrderPane(mock_win, mock_mgr)

    # 1. Not dirty -> early return
    pane._is_dirty = False
    pane._on_apply_changes()
    mock_mgr.apply_deploy_orders.assert_not_called()

    # 2. Dirty -> applies changes and resets dirty
    pane._is_dirty = True
    pane._items = [
        {
            "mod_uid": "c1eadddb-e1c2-5adf-9f58-198d45560e11",
            "order_index": 10,
            "tier": "HEAD",
            "title": "Mod 1",
        },
        {
            "mod_uid": "69ef0155-d7ae-5917-91a6-5575e802eac4",
            "order_index": 20,
            "tier": "HEAD",
            "title": "Mod 2",
        },
    ]
    pane._render_rows()
    pane._on_apply_changes()
    mock_mgr.apply_deploy_orders.assert_called_once_with(
        "testgame",
        [
            ("c1eadddb-e1c2-5adf-9f58-198d45560e11", "HEAD", 1, 10),
            ("69ef0155-d7ae-5917-91a6-5575e802eac4", "HEAD", 2, 20),
        ],
        auto_relink=True,
        progress_callback=ANY,
    )
    assert pane._is_dirty is False

    # 3. Error case -> dirty flag remains True
    mock_mgr.apply_deploy_orders.side_effect = RuntimeError("Save failure")
    pane._is_dirty = True
    pane._on_apply_changes()
    assert pane._is_dirty is True


def test_deploy_order_pane_tiered_pinning(
    monkeypatch: pytest.MonkeyPatch,
    ordered_test_game: Any,
) -> None:
    """Test pinning mods to Head/Tail and unpinning back to UNORDERED."""
    from dunamodmanager.core.models.enums import DeployOrderTier

    def sync_run_in_background(task: Any, on_success: Any = None, on_error: Any = None) -> None:
        try:
            res = task()
            if on_success:
                on_success(res)
        except Exception as e:
            if on_error:
                on_error(e)

    monkeypatch.setattr(
        "dunamodmanager.gui.views.deploy_order_view.run_in_background",
        sync_run_in_background,
    )

    mock_win = MagicMock()
    mock_win.current_game = "test_game"
    mock_mgr = MagicMock()
    mock_mgr.deploy_order_service = MagicMock()

    pane = DeployOrderPane(mock_win, mock_mgr)
    pane._items = [
        {
            "mod_uid": "e85f46ad-2490-538b-844a-e8aa2e22df0c",
            "order_index": None,
            "tier": DeployOrderTier.UNORDERED,
            "title": "Mod 10",
        },
        {
            "mod_uid": "b8a541e1-db4b-5ecf-8f84-356918c4c6c3",
            "order_index": None,
            "tier": DeployOrderTier.UNORDERED,
            "title": "Mod 20",
        },
        {
            "mod_uid": "61f01ccb-e9d3-5c58-bddc-8e5748e40c45",
            "order_index": None,
            "tier": DeployOrderTier.UNORDERED,
            "title": "Mod 30",
        },
    ]
    pane._render_rows()

    # Pin Mod 10 to HEAD
    pane._on_change_mod_tier("e85f46ad-2490-538b-844a-e8aa2e22df0c", DeployOrderTier.HEAD)
    assert pane._is_dirty is True
    mod10 = next(
        it for it in pane._items if it["mod_uid"] == "e85f46ad-2490-538b-844a-e8aa2e22df0c"
    )
    assert mod10["tier"] == "HEAD"
    assert mod10["order_index"] == 100

    # Pin Mod 30 to TAIL
    pane._on_change_mod_tier("61f01ccb-e9d3-5c58-bddc-8e5748e40c45", DeployOrderTier.TAIL)
    mod30 = next(
        it for it in pane._items if it["mod_uid"] == "61f01ccb-e9d3-5c58-bddc-8e5748e40c45"
    )
    assert mod30["tier"] == "TAIL"
    assert mod30["order_index"] == 9000

    # Unpin Mod 10 back to UNORDERED
    pane._on_change_mod_tier("e85f46ad-2490-538b-844a-e8aa2e22df0c", DeployOrderTier.UNORDERED)
    mod10 = next(
        it for it in pane._items if it["mod_uid"] == "e85f46ad-2490-538b-844a-e8aa2e22df0c"
    )
    assert mod10["tier"] == "UNORDERED"
    assert mod10["order_index"] is None


def test_deploy_order_pane_collapsible_sections_preserve_model(mounted_order_panes):
    pane = mounted_order_panes(DeployOrderPane(MagicMock(current_game="test_game"), MagicMock()))
    pane._items = [
        dict(mod_uid=fixture_uid(i), title=f"Mod {i}", tier=tier, tier_index=1, order_index=100)
        for i, tier in enumerate(("HEAD", "BODY", "TAIL"))
    ]
    render_rows(pane)
    for section, tier in (("head", "HEAD"), ("body", "BODY"), ("tail", "TAIL")):
        pane._toggle_section(section)
        assert tier not in [record.item["tier"] for record in pane.visible_model if record.item]
        assert pane.order_model.get_n_items() == 3
        pane._toggle_section(section)
        assert tier in [record.item["tier"] for record in pane.visible_model if record.item]
    assert [
        r.section for r in pane.visible_model if r.item is None and not r.section.endswith("-empty")
    ] == [
        "search",
        "head",
        "body",
        "tail",
    ]


def test_deploy_order_pane_viewing_inactive_profile(
    monkeypatch: pytest.MonkeyPatch,
    ordered_test_game: Any,
) -> None:
    """Verify DeployOrderPane disables physical relink and passes profile_id in view mode."""

    def sync_run_in_background(task: Any, on_success: Any = None, on_error: Any = None) -> None:
        try:
            res = task()
            if on_success:
                on_success(res)
        except Exception as e:
            if on_error:
                on_error(e)

    monkeypatch.setattr(
        "dunamodmanager.gui.views.deploy_order_view.run_in_background",
        sync_run_in_background,
    )

    mock_win = MagicMock()
    mock_win.current_game = "test_game"
    mock_win.is_viewing_inactive_profile = True
    mock_win.viewed_profile_id = "prof_draft_99"

    mock_mgr = MagicMock()
    mock_mgr.get_deploy_order.return_value = [
        {
            "mod_uid": "c1eadddb-e1c2-5adf-9f58-198d45560e11",
            "order_index": 10,
            "tier": "HEAD",
            "title": "Mod 1",
        },
    ]
    mock_mgr.db = MagicMock()
    mock_mgr.db.profiles = MagicMock()
    mock_mgr.db.profiles.get_profile.return_value = {"name": "Draft Profile"}

    from dunamodmanager.core.plugins.registry import plugin_registry

    plugin = plugin_registry.find_plugin("test_game")
    if not plugin:
        mock_p = MagicMock()
        mock_p.deploy_order = MagicMock()
        mock_p.deploy_order.enabled = True
        mock_p.deploy_order.rule = "last_wins"
        monkeypatch.setattr(plugin_registry, "find_plugin", lambda _: mock_p)

    pane = DeployOrderPane(mock_win, mock_mgr)
    pane.current_game = "test_game"
    pane.load_orders()

    # Relink button must be disabled in view mode
    assert pane.relink_btn.is_sensitive() is False
    mock_mgr.get_deploy_order.assert_called_with("test_game", profile_id="prof_draft_99")

    # Applying changes must pass auto_relink=False and profile_id="prof_draft_99"
    pane._is_dirty = True
    pane._items = [
        {
            "mod_uid": "c1eadddb-e1c2-5adf-9f58-198d45560e11",
            "order_index": 10,
            "tier": "HEAD",
            "title": "Mod 1",
        },
    ]
    pane._render_rows()
    pane._on_apply_changes()
    mock_mgr.apply_deploy_orders.assert_called_once_with(
        "test_game",
        [("c1eadddb-e1c2-5adf-9f58-198d45560e11", "HEAD", 1, 10)],
        profile_id="prof_draft_99",
        auto_relink=False,
        progress_callback=ANY,
    )


def test_deploy_order_mode_aware_middle_section(
    monkeypatch: pytest.MonkeyPatch, mounted_order_panes
) -> None:
    """Verify mode-aware middle section title, desc, and row drag/order entry controls."""
    mock_win = MagicMock()
    mock_win.current_game = "linear_game"
    mock_mgr = MagicMock()

    # 1. Total linear plugin (sequential index / no prefix rename)
    linear_plugin = BaseGamePlugin(
        game_id="linear_game",
        domain_name="linear_game",
        display_name="Linear Game",
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="sequential_index",
            target_patterns=["*.esp", "*.esm"],
            step_size=10,
        ),
    )
    plugin_registry.register(linear_plugin)

    mock_mgr.get_deploy_order.return_value = [
        {
            "mod_uid": "b6cc3ced-c898-5804-8ee6-4221d2a23247",
            "title": "Base Engine",
            "tier": "HEAD",
            "tier_index": 1,
            "order_index": 100,
            "orderable_files": ["engine.esm"],
        },
        {
            "mod_uid": "ed7d6a70-d847-574c-b674-4cc3f3077f17",
            "title": "Content Mod",
            "tier": "BODY",
            "tier_index": 1,
            "order_index": 1000,
            "orderable_files": ["content.esp"],
        },
    ]

    def sync_run_in_background(task: Any, on_success: Any = None, on_error: Any = None) -> None:
        res = task()
        if on_success:
            on_success(res)

    monkeypatch.setattr(
        "dunamodmanager.gui.views.deploy_order_view.run_in_background",
        sync_run_in_background,
    )

    pane = DeployOrderPane(mock_win, mock_mgr)
    mounted_order_panes(pane)
    pane.load_orders()
    wait_until(lambda: len(pane._row_widgets) == 2)

    assert (
        "Body" in pane.body_group.get_title()
        or "Standard Load Order" in pane.body_group.get_title()
    )
    assert len(pane._row_widgets) == 2

    # Linear mode: BODY items have drag handles and order entries
    ordered_rows = _ordered_rows(pane)
    head_row = ordered_rows[0]
    body_row = ordered_rows[1]
    assert body_row._item["tier"] == "BODY"
    assert body_row._order_entry is not None
    assert body_row._seq_label is not None
    assert body_row.has_css_class("column-drag-row")
    assert "engine.esm" in (head_row.get_tooltip_text() or "")
    assert "content.esp" in (body_row.get_tooltip_text() or "")

    # 2. Sparse mode (uses_prefix_rename = True)
    sparse_plugin = BaseGamePlugin(
        game_id="sparse_game",
        domain_name="sparse_game",
        display_name="Sparse Game",
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            target_patterns=["archive/pc/mod/*.archive"],
        ),
    )
    plugin_registry.register(sparse_plugin)
    mock_win.current_game = "sparse_game"

    mock_mgr.get_deploy_order.return_value = [
        {
            "mod_uid": "fa994eda-fe32-5142-8a6c-a5b48e08fd42",
            "title": "Loose Archive",
            "tier": "UNORDERED",
            "tier_index": 1,
            "order_index": None,
            "orderable_files": ["archive/pc/mod/loose.archive"],
        },
    ]

    pane_sparse = DeployOrderPane(mock_win, mock_mgr)
    mounted_order_panes(pane_sparse)
    pane_sparse.load_orders()
    wait_until(lambda: bool(pane_sparse._row_widgets))

    assert "Unordered" in pane_sparse.body_group.get_title()
    sparse_row = _ordered_rows(pane_sparse)[0]
    assert not sparse_row._order_entry.get_visible()
    assert not sparse_row._prefix_box.get_visible()


def test_deploy_order_tier_change_preserves_other_mod(
    monkeypatch: pytest.MonkeyPatch, mounted_order_panes
) -> None:
    """Verify tier changes update the current row binding and preserve other mod orders."""
    mock_win = MagicMock()
    mock_win.current_game = "test_game"
    mock_mgr = MagicMock()

    test_plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            target_patterns=["*.archive"],
        ),
    )
    plugin_registry.register(test_plugin)

    mock_mgr.get_deploy_order.return_value = [
        {
            "mod_uid": "27f9c579-86a8-52e2-a419-b6a1dde2e6f8",
            "title": "Mod One",
            "tier": "UNORDERED",
            "order_index": None,
        },
        {
            "mod_uid": "7c38d926-28b5-5369-941e-1ccb751943be",
            "title": "Mod Two",
            "tier": "UNORDERED",
            "order_index": None,
        },
    ]

    def sync_run_in_background(task: Any, on_success: Any = None, on_error: Any = None) -> None:
        res = task()
        if on_success:
            on_success(res)

    monkeypatch.setattr(
        "dunamodmanager.gui.views.deploy_order_view.run_in_background",
        sync_run_in_background,
    )

    pane = DeployOrderPane(mock_win, mock_mgr)
    mounted_order_panes(pane)
    pane.load_orders()
    wait_until(lambda: len(pane._row_widgets) == 2)

    assert len(pane._row_widgets) == 2

    # Move Mod 1 to HEAD
    pane._on_change_mod_tier("27f9c579-86a8-52e2-a419-b6a1dde2e6f8", "HEAD")

    # The other mod remains unchanged when the model is rebound.
    row_2_after = [
        r
        for r in pane._row_widgets
        if getattr(r, "_item", {}).get("mod_uid") == "7c38d926-28b5-5369-941e-1ccb751943be"
    ][0]
    assert row_2_after._item["tier"] == "UNORDERED"
    assert row_2_after._item["order_index"] is None

    # Mod 1 is now in HEAD list box
    row_1_after = [
        r
        for r in pane._row_widgets
        if getattr(r, "_item", {}).get("mod_uid") == "27f9c579-86a8-52e2-a419-b6a1dde2e6f8"
    ][0]
    assert row_1_after.get_ancestor(Gtk.ListView) == pane.order_list
    assert row_1_after._item["tier"] == "HEAD"
    assert row_1_after._item["order_index"] == 100


def test_deploy_order_export_import_service(tmp_path: Any) -> None:
    """Verify DeployOrderService export and import plain-text format round-trip."""
    from dunamodmanager.core.db.manager import DatabaseManager
    from dunamodmanager.core.models.enums import DeployOrderTier, ModStatus
    from dunamodmanager.core.services.deploy_order_service import DeployOrderService

    db_path = tmp_path / "test_dmm.sqlite"
    db = DatabaseManager(db_path)
    try:
        from tests.gui.identity_data import seed_parents

        seed_parents(
            db,
            [
                "08a14791-9e48-57c1-98f4-efb2b6df2c25",
                "27f9c579-86a8-52e2-a419-b6a1dde2e6f8",
                "2f905727-079e-5c75-ada3-d9b3777d8824",
                "61f01ccb-e9d3-5c58-bddc-8e5748e40c45",
                "69ef0155-d7ae-5917-91a6-5575e802eac4",
                "78f2f25b-9833-5654-b6f6-50294bc54538",
                "7c38d926-28b5-5369-941e-1ccb751943be",
                "7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
                "b6cc3ced-c898-5804-8ee6-4221d2a23247",
                "b8a541e1-db4b-5ecf-8f84-356918c4c6c3",
                "c1eadddb-e1c2-5adf-9f58-198d45560e11",
                "e0a08ab1-70df-5fbd-8d98-2cdea45fd1ae",
                "e85f46ad-2490-538b-844a-e8aa2e22df0c",
                "ed7d6a70-d847-574c-b674-4cc3f3077f17",
                "f91bd76e-ebf1-52d2-b4a3-6e16cdd22b07",
                "fa994eda-fe32-5142-8a6c-a5b48e08fd42",
            ],
            game="roundtrip_game",
        )

        plugin = BaseGamePlugin(
            game_id="roundtrip_game",
            domain_name="roundtrip_game",
            display_name="Roundtrip Game",
            deploy_order=DeployOrderConfig(
                enabled=True,
                strategy="prefix_rename",
                target_patterns=["*.archive"],
                step_size=10,
            ),
        )
        plugin_registry.register(plugin)

        # Setup local files in DB
        db.save_local_file(
            "roundtrip_game",
            "08a14791-9e48-57c1-98f4-efb2b6df2c25",
            "Framework Mod",
            ModStatus.ENABLED,
        )
        db.save_local_file(
            "roundtrip_game",
            "7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
            "Standard Mod",
            ModStatus.ENABLED,
        )
        db.save_local_file(
            "roundtrip_game",
            "78f2f25b-9833-5654-b6f6-50294bc54538",
            "Override Mod",
            ModStatus.ENABLED,
        )

        mock_mgr = MagicMock()
        mock_mgr.get_local_mods.return_value = [
            {
                "mod_uid": "08a14791-9e48-57c1-98f4-efb2b6df2c25",
                "title": "Framework Mod",
                "active_status": ModStatus.ENABLED,
            },
            {
                "mod_uid": "7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
                "title": "Standard Mod",
                "active_status": ModStatus.ENABLED,
            },
            {
                "mod_uid": "78f2f25b-9833-5654-b6f6-50294bc54538",
                "title": "Override Mod",
                "active_status": ModStatus.ENABLED,
            },
        ]
        svc = DeployOrderService(db, manager=mock_mgr)

        # Fake has_orderable_files to True
        svc.has_orderable_files = lambda *args, **kwargs: True  # type: ignore

        # Set up initial order: 101 in HEAD, 103 in TAIL
        svc.set_mod_tier(
            "roundtrip_game", "08a14791-9e48-57c1-98f4-efb2b6df2c25", DeployOrderTier.HEAD
        )
        svc.set_mod_tier(
            "roundtrip_game", "78f2f25b-9833-5654-b6f6-50294bc54538", DeployOrderTier.TAIL
        )

        export_file = tmp_path / "order_export.txt"
        ok = svc.export_deploy_order("roundtrip_game", export_file)
        assert ok is True
        assert export_file.exists()

        content = export_file.read_text(encoding="utf-8")
        assert "[HEAD]" in content
        assert "08a14791-9e48-57c1-98f4-efb2b6df2c25" in content
        assert "[BODY]" in content
        assert "7de77ab8-a9ad-530a-a2d0-6818cd9293c6" in content
        assert "[TAIL]" in content
        assert "78f2f25b-9833-5654-b6f6-50294bc54538" in content

        # Now import it back
        imported_orders = svc.import_deploy_order("roundtrip_game", export_file)
        assert len(imported_orders) == 3

        order_map = {m: (t, oi) for m, t, _, oi in imported_orders}
        assert order_map["08a14791-9e48-57c1-98f4-efb2b6df2c25"] == (DeployOrderTier.HEAD, 100)
        assert order_map["7de77ab8-a9ad-530a-a2d0-6818cd9293c6"] == (
            DeployOrderTier.UNORDERED,
            None,
        )
        assert order_map["78f2f25b-9833-5654-b6f6-50294bc54538"] == (DeployOrderTier.TAIL, 9000)
    finally:
        db.close()


def test_deploy_order_pane_manifest_strategy_sync_actions(tmp_path: Path) -> None:
    """Test DeployOrderPane configures sync_manifest_btn for manifest strategies."""
    mock_win = MagicMock()
    mock_win.current_game = "manifest_game"
    mock_mgr = MagicMock()

    manifest_plugin = BaseGamePlugin(
        game_id="manifest_game",
        domain_name="manifest_game",
        display_name="Manifest Game",
        deployment_root=tmp_path / "game_dir",
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="text_lines",
            output_file="order.txt",
        ),
    )

    with patch(
        "dunamodmanager.gui.views.deploy_order_view.plugin_registry.find_plugin",
        return_value=manifest_plugin,
    ):
        pane = DeployOrderPane(mock_win, manager=mock_mgr)
        glyph = pane.sync_manifest_btn.get_child()
        pane.load_orders()

        assert pane.sync_manifest_btn.get_visible() is True
        assert pane.sync_manifest_btn.get_child() is glyph
        assert pane.relink_btn.get_visible() is False


def test_deploy_order_pane_bethesda_strategy_ui(tmp_path: Path) -> None:
    """Test DeployOrderPane configures sync button, hides relink, and enables linear body."""
    from dunamodmanager.core.i18n import translate

    mock_win = MagicMock()
    mock_win.current_game = "bethesda_game"
    mock_mgr = MagicMock()

    bethesda_plugin = BaseGamePlugin(
        game_id="bethesda_game",
        domain_name="bethesda_game",
        display_name="Bethesda Game",
        deployment_root=tmp_path / "game_dir",
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="plugins_txt",
            plugins_txt_path=str(tmp_path / "plugins.txt"),
        ),
    )

    with patch(
        "dunamodmanager.gui.views.deploy_order_view.plugin_registry.find_plugin",
        return_value=bethesda_plugin,
    ):
        pane = DeployOrderPane(mock_win, manager=mock_mgr)
        glyph = pane.sync_manifest_btn.get_child()
        pane.load_orders()

        assert pane.sync_manifest_btn.get_visible() is True
        assert pane.sync_manifest_btn.get_child() is glyph
        assert pane.sync_manifest_btn.get_tooltip_text() == translate(
            "ui.deploy_order.sync_plugins_txt_tooltip"
        )
        assert pane.relink_btn.get_visible() is False
        assert "Body" in pane.body_group.get_title()


def test_deploy_order_pane_on_sync_manifest_executes_cleanly(tmp_path: Path) -> None:
    """Test DeployOrderPane._on_sync_manifest executes without AttributeError."""
    from tests.async_helpers import run_in_background_sync

    mock_win = MagicMock()
    mock_win.current_game = "bethesda_sync_game"
    mock_mgr = MagicMock()
    mock_mgr.db = MagicMock()

    bethesda_plugin = BaseGamePlugin(
        game_id="bethesda_sync_game",
        domain_name="bethesda_sync_game",
        display_name="Bethesda Sync Game",
        deployment_root=tmp_path / "game_dir",
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="plugins_txt",
            plugins_txt_path=str(tmp_path / "plugins.txt"),
        ),
    )

    with (
        patch(
            "dunamodmanager.gui.views.deploy_order_view.plugin_registry.find_plugin",
            return_value=bethesda_plugin,
        ),
        patch(
            "dunamodmanager.gui.views.deploy_order_view.run_in_background",
            side_effect=run_in_background_sync,
        ) as mock_bg,
        patch(
            "dunamodmanager.core.services.bethesda.plugins_txt_service.PluginsTxtSyncService"
        ) as sync_service,
    ):
        pane = DeployOrderPane(mock_win, manager=mock_mgr)
        pane.current_game = "bethesda_sync_game"
        pane._check_bethesda_sync_and_quotas = MagicMock()
        sync_service.return_value.check_external_modification.return_value = False
        pane._on_sync_manifest()

        mock_bg.assert_called_once()
        sync_service.return_value.sync_plugins_txt.assert_called_once()
        pane._check_bethesda_sync_and_quotas.assert_called_once()


def test_deploy_order_pane_on_sync_manifest_strategy_success_and_stale_guards(
    tmp_path: Path,
) -> None:
    """Test DeployOrderPane._on_sync_manifest with manifest strategy and stale request guards."""
    from tests.async_helpers import run_in_background_sync

    mock_win = MagicMock()
    mock_win.current_game = "manifest_sync_game"
    mock_mgr = MagicMock()
    mock_mgr.db = MagicMock()

    manifest_plugin = BaseGamePlugin(
        game_id="manifest_sync_game",
        domain_name="manifest_sync_game",
        display_name="Manifest Sync Game",
        deployment_root=tmp_path / "game_dir",
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="text_lines",
            output_file=str(tmp_path / "mod_order.txt"),
        ),
    )

    with (
        patch(
            "dunamodmanager.gui.views.deploy_order_view.plugin_registry.find_plugin",
            return_value=manifest_plugin,
        ),
        patch(
            "dunamodmanager.gui.views.deploy_order_view.run_in_background",
            side_effect=run_in_background_sync,
        ) as mock_bg,
        patch("dunamodmanager.core.services.manifest.sync_service.ManifestSyncService") as service,
    ):
        pane = DeployOrderPane(mock_win, manager=mock_mgr)
        pane.current_game = "manifest_sync_game"
        pane._show_toast = MagicMock()
        pane._check_manifest_sync_state = MagicMock()

        service.return_value.check_external_modification.return_value = False
        service.return_value.sync_manifest.return_value = True
        pane._on_sync_manifest()

        mock_bg.assert_called_once()
        service.return_value.sync_manifest.assert_called_once()
        _, success_fn, error_fn = mock_bg.call_args[0]

        # 1. Successful execution when not stale
        pane._show_toast.assert_called_once()
        pane._check_manifest_sync_state.assert_called_once()

        # 2. Stale success callback ignored (e.g. user switched profile/game)
        pane._show_toast.reset_mock()
        pane._check_manifest_sync_state.reset_mock()
        pane._load_request_id += 1
        success_fn(True)
        pane._show_toast.assert_not_called()
        pane._check_manifest_sync_state.assert_not_called()

        # 3. Error callback surfaces toast when not stale
        pane._show_toast.reset_mock()
        pane._load_request_id -= 1  # restore matching request_id
        err = RuntimeError("Disk full")
        error_fn(err)
        pane._show_toast.assert_called_once()
        assert "Disk full" in pane._show_toast.call_args[0][0]

        # 4. Error callback ignored when stale
        pane._show_toast.reset_mock()
        pane._load_request_id += 1
        error_fn(err)
        pane._show_toast.assert_not_called()


def test_deploy_order_pane_bethesda_validation_errors_render_banner_and_row_warnings(
    tmp_path: Path,
) -> None:
    """Test Bethesda validation errors render error banner and row warning badges."""
    from dunamodmanager.core.services.bethesda.models import (
        LoadOrderValidationError,
        LoadOrderValidationReport,
    )
    from tests.async_helpers import run_in_background_sync

    mock_win = MagicMock()
    mock_win.current_game = "bethesda_val_game"
    mock_mgr = MagicMock()
    mock_mgr.db = MagicMock()

    bethesda_plugin = BaseGamePlugin(
        game_id="bethesda_val_game",
        domain_name="bethesda_val_game",
        display_name="Bethesda Val Game",
        deployment_root=tmp_path / "game_dir",
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="plugins_txt",
            plugins_txt_path=str(tmp_path / "plugins.txt"),
        ),
    )

    with patch(
        "dunamodmanager.gui.views.deploy_order_view.plugin_registry.find_plugin",
        return_value=bethesda_plugin,
    ):
        pane = DeployOrderPane(mock_win, manager=mock_mgr)
        pane.current_game = "bethesda_val_game"

        # 1. Test disabled master error banner
        report_disabled = LoadOrderValidationReport(
            full_plugin_count=2,
            disabled_masters={"Child.esp": ["Parent.esm"]},
        )
        with (
            patch(
                "dunamodmanager.gui.views.deploy_order_view.run_in_background",
                side_effect=run_in_background_sync,
            ),
            patch(
                "dunamodmanager.core.services.bethesda.plugins_txt_service.PluginsTxtSyncService.validate_load_order",
                return_value=report_disabled,
            ) as validate,
        ):
            pane._check_bethesda_sync_and_quotas(bethesda_plugin)
            validate.assert_called_once()

            assert pane.rule_banner.has_css_class("error")
            assert "Disabled master dependencies" in pane.rule_banner.get_title()

        # 2. Test dependency cycles error banner
        report_cycle = LoadOrderValidationReport(
            cycles=[["A.esp", "B.esp", "A.esp"]],
        )
        with (
            patch(
                "dunamodmanager.gui.views.deploy_order_view.run_in_background",
                side_effect=run_in_background_sync,
            ),
            patch(
                "dunamodmanager.core.services.bethesda.plugins_txt_service.PluginsTxtSyncService.validate_load_order",
                return_value=report_cycle,
            ) as validate,
        ):
            pane._check_bethesda_sync_and_quotas(bethesda_plugin)
            validate.assert_called_once()

            assert pane.rule_banner.has_css_class("error")
            assert "Dependency cycles" in pane.rule_banner.get_title()

        # 3. Test malformed header error banner
        report_malformed = LoadOrderValidationReport(
            malformed_headers={"Corrupt.esp": "Invalid TES4 magic"},
        )
        with (
            patch(
                "dunamodmanager.gui.views.deploy_order_view.run_in_background",
                side_effect=run_in_background_sync,
            ),
            patch(
                "dunamodmanager.core.services.bethesda.plugins_txt_service.PluginsTxtSyncService.validate_load_order",
                return_value=report_malformed,
            ) as validate,
        ):
            pane._check_bethesda_sync_and_quotas(bethesda_plugin)
            validate.assert_called_once()

            assert pane.rule_banner.has_css_class("error")
            assert "Corrupted or invalid" in pane.rule_banner.get_title()

        # 4. Test _on_sync_manifest error callback surfaces LoadOrderValidationError
        val_err = LoadOrderValidationError("Fatal errors", report_disabled)
        with (
            patch(
                "dunamodmanager.gui.views.deploy_order_view.run_in_background",
                side_effect=run_in_background_sync,
            ),
            patch(
                "dunamodmanager.core.services.bethesda.plugins_txt_service.PluginsTxtSyncService.check_external_modification",
                return_value=False,
            ),
            patch(
                "dunamodmanager.core.services.bethesda.plugins_txt_service.PluginsTxtSyncService.sync_plugins_txt",
                side_effect=val_err,
            ) as sync,
        ):
            pane._show_toast = MagicMock()
            pane._on_sync_manifest()
            sync.assert_called_once()

            assert pane._show_toast.called is True
            assert pane._bethesda_report is report_disabled


def test_deploy_order_pane_reindex_items_publishes_complete_model(mounted_order_panes) -> None:
    """Test DeployOrderPane._reindex_items synchronizes self._row_widgets with self._items."""
    mock_win = MagicMock()
    mock_win.current_game = "sync_row_game"
    mock_mgr = MagicMock()

    plugin = BaseGamePlugin(
        game_id="sync_row_game",
        domain_name="sync_row_game",
        display_name="Sync Row Game",
        deploy_order=DeployOrderConfig(enabled=True, strategy="prefix_rename"),
    )

    with patch(
        "dunamodmanager.gui.views.deploy_order_view.plugin_registry.find_plugin",
        return_value=plugin,
    ):
        pane = DeployOrderPane(mock_win, manager=mock_mgr)
        item1 = {
            "mod_uid": "b6cc3ced-c898-5804-8ee6-4221d2a23247",
            "title": "Mod 1",
            "tier": "BODY",
            "order_index": 1000,
        }
        item2 = {
            "mod_uid": "ed7d6a70-d847-574c-b674-4cc3f3077f17",
            "title": "Mod 2",
            "tier": "BODY",
            "order_index": 2000,
        }
        pane._items = [item1, item2]

        mounted_order_panes(pane)
        render_rows(pane)
        pane._items = [item2, item1]
        pane._reindex_items()
        render_rows(pane)
        assert [record.item["mod_uid"] for record in pane.order_model] == [
            item2["mod_uid"],
            item1["mod_uid"],
        ]
        assert item2["tier_index"] == 1
        assert item1["tier_index"] == 2


@pytest.fixture
def ordered_test_game(test_plugin):
    from dunamodmanager.core.plugins.models import DeployOrderConfig

    test_plugin.deploy_order = DeployOrderConfig(
        enabled=True, strategy="prefix_rename", target_patterns=["*.archive"], step_size=10
    )
    return test_plugin


def test_deploy_order_precedence_wording_first_wins_vs_last_wins(
    monkeypatch: pytest.MonkeyPatch,
    ordered_test_game: Any,
) -> None:
    """Verify tier headers and descriptions reconcile with first_wins vs last_wins."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    mock_mgr.get_deploy_order.return_value = []
    mock_mgr.deploy_order_service.get_conflicting_order_sources.return_value = []
    from dunamodmanager.core.i18n import translate
    from dunamodmanager.core.plugins.registry import plugin_registry

    mock_p = MagicMock()
    mock_p.deploy_order = MagicMock()
    mock_p.deploy_order.enabled = True
    mock_p.deploy_order.uses_prefix_rename = True
    mock_p.deploy_order.is_bethesda_strategy = False
    mock_p.deploy_order.is_manifest_strategy = False
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda _: mock_p)

    pane = DeployOrderPane(mock_win, mock_mgr)
    pane.current_game = "test_game"

    # 1. Under first_wins
    mock_p.deploy_order.rule = "first_wins"
    pane.load_orders()
    assert pane.head_group.get_title() == translate("ui.deploy_order.tiers.head_title_first_wins")
    assert pane.tail_group.get_title() == translate("ui.deploy_order.tiers.tail_title_first_wins")
    assert pane.tail_group.get_description() == translate(
        "ui.deploy_order.tiers.tail_desc_first_wins"
    )
    assert pane.rule_banner.get_title() == translate("ui.deploy_order.rule_first_wins_desc")

    # 2. Under last_wins
    mock_p.deploy_order.rule = "last_wins"
    pane.load_orders()
    assert pane.head_group.get_title() == translate("ui.deploy_order.tiers.head_title_last_wins")
    assert pane.tail_group.get_title() == translate("ui.deploy_order.tiers.tail_title_last_wins")
    assert pane.tail_group.get_description() == translate(
        "ui.deploy_order.tiers.tail_desc_last_wins"
    )
    assert pane.rule_banner.get_title() == translate("ui.deploy_order.rule_last_wins_desc")


def test_deploy_order_conflicting_external_order_banner(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Verify banner warning when external conflicting order file (modlist.txt) is detected."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    mock_mgr.get_deploy_order.return_value = []
    mock_mgr.deploy_order_service.get_conflicting_order_sources.return_value = []
    from dunamodmanager.core.i18n import translate
    from dunamodmanager.core.plugins.registry import plugin_registry

    mock_p = MagicMock()
    mock_p.deploy_order = MagicMock()
    mock_p.deploy_order.enabled = True
    mock_p.deploy_order.rule = "first_wins"
    mock_p.deploy_order.uses_prefix_rename = True
    mock_p.deploy_order.is_bethesda_strategy = False
    mock_p.deploy_order.is_manifest_strategy = False
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda _: mock_p)

    mock_svc = MagicMock()
    mock_svc.get_conflicting_order_sources.return_value = [tmp_path / "modlist.txt"]
    mock_mgr.deploy_order_service = mock_svc

    pane = DeployOrderPane(mock_win, mock_mgr)
    pane.current_game = "test_game"
    pane.load_orders()

    expected_banner = translate(
        "ui.deploy_order.conflicting_external_order_banner", path="modlist.txt"
    )
    wait_until(lambda: pane.rule_banner.get_title() == expected_banner)
    assert pane.rule_banner.get_title() == expected_banner
    assert pane.rule_banner.has_css_class("warning")


def _drain_glib(max_iterations: int = 50) -> None:
    ctx = GLib.main_context_default()
    count = 0
    while ctx.iteration(False) and count < max_iterations:
        count += 1


def test_load_orders_blocked_db_does_not_block_main_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify that a blocking database profile lookup does not block the GTK callback or thread."""
    mock_win = MagicMock()
    mock_win.current_game = "test_game"
    mock_mgr = MagicMock()

    mock_p = MagicMock()
    mock_p.domain_name = "test_game"
    mock_p.deploy_order = MagicMock()
    mock_p.deploy_order.enabled = True
    mock_p.deploy_order.rule = "last_wins"
    mock_p.deploy_order.uses_prefix_rename = False
    mock_p.deploy_order.is_bethesda_strategy = False
    mock_p.deploy_order.is_manifest_strategy = False
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda _: mock_p)

    started_event = threading.Event()
    release_event = threading.Event()
    worker_done = threading.Event()

    def blocking_ensure_default_profile(domain: str) -> dict[str, Any]:
        started_event.set()
        release_event.wait(timeout=5.0)
        return {"name": "Default Profile"}

    mock_mgr.db = MagicMock()
    mock_mgr.db.profiles = MagicMock()
    mock_mgr.db.profiles.ensure_default_profile.side_effect = blocking_ensure_default_profile

    def tracked_get_deploy_order(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        res = [{"mod_uid": "uid_1", "title": "Mod 1", "tier": "BODY", "order_index": 1000}]
        worker_done.set()
        return res

    mock_mgr.get_deploy_order.side_effect = tracked_get_deploy_order

    pane = DeployOrderPane(mock_win, mock_mgr)
    pane.current_game = "test_game"
    try:
        # load_orders dispatches in background and returns immediately without blocking
        returned_cleanly = False
        pane.load_orders()
        returned_cleanly = True

        assert returned_cleanly is True
        assert started_event.wait(timeout=10.0) is True

        # Main thread remained unblocked; now release double and verify safe main loop update
        release_event.set()
        assert worker_done.wait(timeout=10.0) is True
        wait_until(lambda: len(pane._items) == 1)

        assert len(pane._items) == 1
        assert pane._items[0]["mod_uid"] == "uid_1"
    finally:
        pane._on_destroy()


def test_load_orders_discards_stale_completion_on_game_change() -> None:
    """Verify that an in-flight background load does not publish stale results if game changed."""
    mock_win = MagicMock()
    mock_win.current_game = "game_a"
    mock_mgr = MagicMock()

    task_queue: list[tuple[Any, Any, Any]] = []

    def queue_run_in_background(task: Any, on_success: Any = None, on_error: Any = None) -> None:
        task_queue.append((task, on_success, on_error))

    mock_p_a = MagicMock()
    mock_p_a.domain_name = "game_a"
    mock_p_a.deploy_order = MagicMock()
    mock_p_a.deploy_order.enabled = True
    mock_p_a.deploy_order.rule = "last_wins"
    mock_p_a.deploy_order.uses_prefix_rename = False
    mock_p_a.deploy_order.is_bethesda_strategy = False
    mock_p_a.deploy_order.is_manifest_strategy = False

    mock_p_b = MagicMock()
    mock_p_b.domain_name = "game_b"
    mock_p_b.deploy_order = MagicMock()
    mock_p_b.deploy_order.enabled = True
    mock_p_b.deploy_order.rule = "first_wins"
    mock_p_b.deploy_order.uses_prefix_rename = False
    mock_p_b.deploy_order.is_bethesda_strategy = False
    mock_p_b.deploy_order.is_manifest_strategy = False

    def find_mock_plugin(domain: str) -> Any:
        return mock_p_b if domain == "game_b" else mock_p_a

    with (
        patch(
            "dunamodmanager.gui.views.deploy_order_view.run_in_background", queue_run_in_background
        ),
        patch(
            "dunamodmanager.gui.views.deploy_order_view.plugin_registry.find_plugin",
            side_effect=find_mock_plugin,
        ),
    ):
        mock_mgr.db = MagicMock()
        mock_mgr.db.profiles = MagicMock()
        mock_mgr.db.profiles.ensure_default_profile.side_effect = lambda d: {"name": f"{d}_profile"}

        def mock_get_deploy_order(domain: str, **kwargs: Any) -> list[dict[str, Any]]:
            return [
                {
                    "mod_uid": f"{domain}_mod",
                    "title": f"Mod {domain}",
                    "tier": "BODY",
                    "order_index": 100,
                }
            ]

        mock_mgr.get_deploy_order.side_effect = mock_get_deploy_order

        pane = DeployOrderPane(mock_win, mock_mgr)
        pane.current_game = "game_a"

        # 1. Start loading game_a (task 0 queued)
        pane.load_orders()
        assert len(task_queue) == 1

        # 2. User switches to game_b (task 1 queued)
        pane.on_game_selected("game_b")
        assert len(task_queue) == 2

        # 3. Game B completes first
        task_b, success_b, _ = task_queue[1]
        res_b = task_b()
        success_b(res_b)

        assert len(pane._items) == 1
        assert pane._items[0]["mod_uid"] == "game_b_mod"
        assert pane._active_game_domain == "game_b"

        # 4. Now stale Game A completes later
        task_a, success_a, _ = task_queue[0]
        res_a = task_a()
        success_a(res_a)

        # Must discard stale completion: pane retains Game B items
        assert len(pane._items) == 1
        assert pane._items[0]["mod_uid"] == "game_b_mod"
        assert pane._active_game_domain == "game_b"


def test_load_orders_discards_stale_completion_on_profile_change() -> None:
    """Verify in-flight load does not publish stale state if viewed profile changed."""
    mock_win = MagicMock()
    mock_win.current_game = "test_game"
    mock_win.is_viewing_inactive_profile = True
    mock_win.viewed_profile_id = "prof_alpha"
    mock_mgr = MagicMock()

    task_queue: list[tuple[Any, Any, Any]] = []

    def queue_run_in_background(task: Any, on_success: Any = None, on_error: Any = None) -> None:
        task_queue.append((task, on_success, on_error))

    mock_p = MagicMock()
    mock_p.domain_name = "test_game"
    mock_p.deploy_order = MagicMock()
    mock_p.deploy_order.enabled = True
    mock_p.deploy_order.rule = "last_wins"
    mock_p.deploy_order.uses_prefix_rename = False
    mock_p.deploy_order.is_bethesda_strategy = False
    mock_p.deploy_order.is_manifest_strategy = False

    with (
        patch(
            "dunamodmanager.gui.views.deploy_order_view.run_in_background", queue_run_in_background
        ),
        patch(
            "dunamodmanager.gui.views.deploy_order_view.plugin_registry.find_plugin",
            lambda _: mock_p,
        ),
    ):
        mock_mgr.db = MagicMock()
        mock_mgr.db.profiles = MagicMock()
        mock_mgr.db.profiles.get_profile.side_effect = lambda d, pid: {"name": f"Profile {pid}"}

        def mock_get_deploy_order(
            domain: str, profile_id: str | None = None, **kwargs: Any
        ) -> list[dict[str, Any]]:
            return [
                {
                    "mod_uid": f"{profile_id}_mod",
                    "title": f"Mod {profile_id}",
                    "tier": "BODY",
                    "order_index": 100,
                }
            ]

        mock_mgr.get_deploy_order.side_effect = mock_get_deploy_order

        pane = DeployOrderPane(mock_win, mock_mgr)
        pane.current_game = "test_game"

        # 1. Start loading profile alpha (task 0 queued)
        pane.load_orders()
        assert len(task_queue) == 1

        # 2. Window switches to viewing profile beta (task 1 queued)
        mock_win.viewed_profile_id = "prof_beta"
        pane.load_orders()
        assert len(task_queue) == 2

        # 3. Profile beta completes
        task_beta, success_beta, _ = task_queue[1]
        res_beta = task_beta()
        success_beta(res_beta)

        assert len(pane._items) == 1
        assert pane._items[0]["mod_uid"] == "prof_beta_mod"
        assert "Profile prof_beta" in (pane.title_widget.get_subtitle() or "")

        # 4. Now stale profile alpha completes later
        task_alpha, success_alpha, _ = task_queue[0]
        res_alpha = task_alpha()
        success_alpha(res_alpha)

        # Stale completion must be rejected: items and subtitle remain for prof_beta
        assert len(pane._items) == 1
        assert pane._items[0]["mod_uid"] == "prof_beta_mod"
        assert "Profile prof_beta" in (pane.title_widget.get_subtitle() or "")


def test_load_orders_discards_stale_completion_on_destroy() -> None:
    """Verify that an in-flight background load does not publish widget state after destruction."""
    mock_win = MagicMock()
    mock_win.current_game = "test_game"
    mock_mgr = MagicMock()

    task_queue: list[tuple[Any, Any, Any]] = []

    def queue_run_in_background(task: Any, on_success: Any = None, on_error: Any = None) -> None:
        task_queue.append((task, on_success, on_error))

    mock_p = MagicMock()
    mock_p.domain_name = "test_game"
    mock_p.deploy_order = MagicMock()
    mock_p.deploy_order.enabled = True
    mock_p.deploy_order.rule = "last_wins"
    mock_p.deploy_order.uses_prefix_rename = False
    mock_p.deploy_order.is_bethesda_strategy = False
    mock_p.deploy_order.is_manifest_strategy = False

    with (
        patch(
            "dunamodmanager.gui.views.deploy_order_view.run_in_background", queue_run_in_background
        ),
        patch(
            "dunamodmanager.gui.views.deploy_order_view.plugin_registry.find_plugin",
            lambda _: mock_p,
        ),
    ):
        mock_mgr.db = MagicMock()
        mock_mgr.db.profiles = MagicMock()
        mock_mgr.db.profiles.ensure_default_profile.return_value = {"name": "Default"}
        mock_mgr.get_deploy_order.return_value = [
            {"mod_uid": "destroyed_mod", "title": "Mod X", "tier": "BODY", "order_index": 100}
        ]

        pane = DeployOrderPane(mock_win, mock_mgr)
        pane.current_game = "test_game"

        # 1. Start loading (task 0 queued)
        pane.load_orders()
        assert len(task_queue) == 1
        assert pane._items == []

        # 2. Destroy the pane while work is in flight
        pane.destroy()
        assert pane._is_destroyed is True

        # 3. Background task completes
        task, on_success, _ = task_queue[0]
        res = task()
        on_success(res)

        # Must discard completion: pane._items remains empty, no row widgets rendered
        assert pane._items == []
        assert len(pane._row_widgets) == 0


def test_bethesda_and_manifest_sync_checks_discard_stale_completion() -> None:
    """Verify Bethesda quota checks and Manifest sync queries reject stale completions."""
    mock_win = MagicMock()
    mock_win.current_game = "test_bethesda"
    mock_mgr = MagicMock()

    task_queue: list[tuple[Any, Any, Any]] = []

    def queue_run_in_background(task: Any, on_success: Any = None, on_error: Any = None) -> None:
        task_queue.append((task, on_success, on_error))

    mock_p = MagicMock()
    mock_p.domain_name = "test_bethesda"
    mock_p.deploy_order = MagicMock()
    mock_p.deploy_order.enabled = True
    mock_p.deploy_order.rule = "first_wins"
    mock_p.deploy_order.uses_prefix_rename = False
    mock_p.deploy_order.is_bethesda_strategy = True
    mock_p.deploy_order.is_manifest_strategy = False

    with (
        patch(
            "dunamodmanager.gui.views.deploy_order_view.run_in_background", queue_run_in_background
        ),
        patch(
            "dunamodmanager.gui.views.deploy_order_view.plugin_registry.find_plugin",
            lambda _: mock_p,
        ),
    ):
        pane = DeployOrderPane(mock_win, mock_mgr)
        pane.current_game = "test_bethesda"

        # load_orders starts bethesda check and order fetch
        pane.load_orders()
        assert len(task_queue) == 2

        # Stale scenario: user switches to another game before Bethesda check finishes
        pane.on_game_selected("other_game")

        # Now Bethesda task completes
        b_task, b_success, _ = task_queue[0]
        mock_report = MagicMock()
        mock_report.full_plugin_count = 50
        mock_report.full_plugin_limit = 254
        mock_report.light_plugin_count = 10
        mock_report.light_plugin_limit = 4096
        mock_report.is_over_full_limit = False
        mock_report.is_over_light_limit = False
        mock_report.missing_masters = []
        mock_report.out_of_order_masters = []

        with patch(
            "dunamodmanager.core.services.bethesda.plugins_txt_service.PluginsTxtSyncService.validate_load_order",
            return_value=mock_report,
        ):
            report = b_task()
            b_success(report)

        # Quota check must NOT have updated _bethesda_report because request was stale
        assert getattr(pane, "_bethesda_report", None) is None

        # Manifest check stale test: pane destroyed while check is in flight
        task_queue.clear()
        mock_p_manifest = MagicMock()
        mock_p_manifest.domain_name = "test_manifest"
        mock_p_manifest.deploy_order = MagicMock()
        mock_p_manifest.deploy_order.enabled = True
        mock_p_manifest.deploy_order.rule = "last_wins"
        mock_p_manifest.deploy_order.uses_prefix_rename = False
        mock_p_manifest.deploy_order.is_bethesda_strategy = False
        mock_p_manifest.deploy_order.is_manifest_strategy = True

        with patch(
            "dunamodmanager.gui.views.deploy_order_view.plugin_registry.find_plugin",
            lambda _: mock_p_manifest,
        ):
            pane_manifest = DeployOrderPane(mock_win, mock_mgr)
            pane_manifest.current_game = "test_manifest"
            pane_manifest.load_orders()
            assert len(task_queue) == 2

            # Destroy pane before callback executes
            pane_manifest.destroy()

            m_task, m_success, _ = task_queue[0]
            from dunamodmanager.core.services.manifest.sync_service import ManifestSyncStatus

            with patch(
                "dunamodmanager.core.services.manifest.sync_service.ManifestSyncService.check_sync_state",
                return_value=ManifestSyncStatus.DESYNCED,
            ):
                status = m_task()
                m_success(status)

            # Rule banner must not be revealed on destroyed pane
            assert pane_manifest.rule_banner.get_revealed() is False


def _scaled_items(count=800, lower_tier="TAIL"):
    return [
        dict(
            mod_uid=fixture_uid(i),
            title=f"Synthetic <mod & {i}>",
            tier="HEAD" if i < count // 2 else lower_tier,
            tier_index=i % (count // 2) + 1,
            order_index=(100 if i < count // 2 else 9000) + (i % (count // 2)) * 10,
            orderable_files=[f"mods/item-{i}.pak"],
        )
        for i in range(count)
    ]


def _scroll_to(pane, uid, bottom):
    adjustment = pane.scrolled.get_vadjustment()
    adjustment.set_value(adjustment.get_upper() - adjustment.get_page_size() if bottom else 0)
    wait_until(lambda: any(row._mod_uid == uid for row in pane._row_widgets))
    return next(row for row in pane._row_widgets if row._mod_uid == uid)


def _drag_payload(row):
    """Serialize the real prepare signal's content provider before delivering a drop."""
    provider = row._drag_source.emit("prepare", 0.0, 0.0)
    assert provider is not None
    # Let GDK convert the provider's string GValue through the owned display.
    # ContentProvider.get_value has a broken out-Value annotation in PyGObject.
    clipboard = row.get_display().get_clipboard()
    assert clipboard.set_content(provider)
    result = []

    def written(source, task):
        result.append(source.read_text_finish(task))

    clipboard.read_text_async(None, written)
    wait_until(lambda: bool(result))
    clipboard.set_content(None)
    assert isinstance(result[0], str)
    return result[0]


def test_recycled_controls_resolve_current_item(mounted_order_panes, ordered_test_game):
    window = MagicMock(current_game=ordered_test_game.game_id)
    pane = mounted_order_panes(DeployOrderPane(window, MagicMock()))
    head = [
        dict(
            mod_uid=fixture_uid(i),
            title=f"Synthetic <head & {i}>",
            tier="HEAD",
            tier_index=i + 1,
            order_index=100 + i * 10,
            orderable_files=[f"mods/head-{i}.pak"],
        )
        for i in range(400)
    ]
    unordered = [
        dict(
            mod_uid=fixture_uid(400 + i),
            title=f"Synthetic <unordered & {i}>",
            tier="UNORDERED",
            tier_index=i + 1,
            order_index=None,
            orderable_files=[f"mods/unordered-{i}.pak"],
        )
        for i in range(200)
    ]
    tail = [
        dict(
            mod_uid=fixture_uid(600 + i),
            title=f"Synthetic <tail & {i}>",
            tier="TAIL",
            tier_index=i + 1,
            order_index=9000 + i * 10,
            orderable_files=[f"mods/tail-{i}.pak"],
        )
        for i in range(200)
    ]
    pane._items = head + unordered + tail
    render_rows(pane)
    old = {id(row): (row, row._item, dict(row._item)) for row in pane._row_widgets}
    _scroll_to(pane, pane._items[-1]["mod_uid"], True)
    reused = [
        row for row in pane._row_widgets if id(row) in old and row._item is not old[id(row)][1]
    ]
    reused_tail = [row for row in reused if row._item["tier"] == "TAIL"]
    reused_unordered = [row for row in reused if row._item["tier"] == "UNORDERED"]
    assert len(reused_tail) >= 4, "Scrolling must exercise at least 4 reused tail rows"
    assert reused_unordered, "Scrolling must exercise a reused unordered row"

    def _next_reused_tail_row(exclude: set[int]) -> tuple[Any, Any, dict[str, Any], Any]:
        _drain_glib()
        for row in pane._row_widgets:
            if (
                id(row) in old
                and id(row) not in exclude
                and row._item is not None
                and row._item is not old[id(row)][1]
                and row._item["tier"] == "TAIL"
            ):
                return (row, old[id(row)][1], old[id(row)][2], row._item)
        _scroll_to(pane, pane._items[-1]["mod_uid"], True)
        for row in pane._row_widgets:
            if (
                id(row) in old
                and id(row) not in exclude
                and row._item is not None
                and row._item is not old[id(row)][1]
                and row._item["tier"] == "TAIL"
            ):
                return (row, old[id(row)][1], old[id(row)][2], row._item)
        raise AssertionError("Expected a bound reused TAIL row")

    checked_formers: list[tuple[Any, dict[str, Any]]] = []
    used_rows: set[int] = set()

    jump_row, jump_former, jump_former_state, jump_current = _next_reused_tail_row(used_rows)
    used_rows.add(id(jump_row))
    checked_formers.append((jump_former, jump_former_state))
    assert jump_row.get_title() == jump_current["title"]
    jump_row._jump_button.emit("clicked")
    window.select_mod_by_id.assert_called_once_with(jump_current["mod_uid"])
    assert pane._is_dirty is False

    pin_row = reused_unordered[-1]
    pin_former, pin_former_state = old[id(pin_row)][1], old[id(pin_row)][2]
    pin_current = pin_row._item
    checked_formers.append((pin_former, pin_former_state))
    assert pin_row.get_title() == pin_current["title"]
    assert pin_row._item is pin_current
    pin_row._pin_tail_button.emit("clicked")
    assert pin_current["tier"] == "TAIL"
    assert pin_current["order_index"] == 9000
    assert pane._is_dirty is True

    remove_row, remove_former, remove_former_state, remove_current = _next_reused_tail_row(
        used_rows
    )
    used_rows.add(id(remove_row))
    checked_formers.append((remove_former, remove_former_state))
    assert remove_row.get_title() == remove_current["title"]
    assert remove_row._item is remove_current
    remove_row._remove_button.emit("clicked")
    assert remove_current["tier"] == "UNORDERED"
    assert remove_current["order_index"] is None
    assert pane._is_dirty is True

    activate_row, activate_former, activate_former_state, activate_current = _next_reused_tail_row(
        used_rows
    )
    used_rows.add(id(activate_row))
    checked_formers.append((activate_former, activate_former_state))
    assert activate_row.get_title() == activate_current["title"]
    assert activate_row._item is activate_current
    activate_row._order_entry.set_text("0")
    activate_row._order_entry.emit("activate")
    assert activate_current["tier_index"] == 1
    assert activate_current["order_index"] == 9000
    assert pane._is_dirty is True

    focus_row, focus_former, focus_former_state, focus_current = _next_reused_tail_row(used_rows)
    used_rows.add(id(focus_row))
    checked_formers.append((focus_former, focus_former_state))
    assert focus_row.get_title() == focus_current["title"]
    assert focus_row._item is focus_current
    focus_row._order_entry.set_text("0")
    focus_row._focus_controller.emit("enter")
    focus_row._focus_controller.emit("leave")
    assert focus_current["tier_index"] == 1
    assert focus_current["order_index"] == 9000
    assert pane._is_dirty is True

    for former, former_state in checked_formers:
        assert former == former_state


def test_pending_entry_survives_recycling_without_late_focus_commit(
    mounted_order_panes, ordered_test_game
):
    pane = mounted_order_panes(
        DeployOrderPane(MagicMock(current_game=ordered_test_game.game_id), MagicMock())
    )
    pane._items = _scaled_items()
    render_rows(pane)
    row = next(row for row in pane._row_widgets if row._mod_uid == pane._items[0]["mod_uid"])
    original = row._item
    original_state = dict(original)
    row._focus_controller.emit("enter")
    row._order_entry.set_text("499")
    _scroll_to(pane, pane._items[-1]["mod_uid"], True)
    assert row._item is not original
    current = row._item
    state = dict(current) if current else None
    row._focus_controller.emit("leave")
    assert original == original_state
    assert current is None or current == state
    assert not pane._is_dirty
    rebound = _scroll_to(pane, original["mod_uid"], False)
    assert rebound._order_entry.get_text() == "499"
    rebound._order_entry.emit("activate")
    assert original["tier_index"] > 1
    assert pane._is_dirty


@pytest.mark.parametrize("filtered", [False, True])
def test_drag_payload_survives_source_recycling_and_persists_exact_order(
    filtered, mounted_order_panes, ordered_test_game, monkeypatch, tmp_path
):
    from dunamodmanager.core.db.manager import DatabaseManager
    from dunamodmanager.core.services.deploy_order_service import DeployOrderService
    from tests.gui.identity_data import seed_parents

    db = DatabaseManager(tmp_path / "orders.sqlite")
    try:
        game = ordered_test_game.domain_name
        db.profiles.create_profile(game, "editing", "Editing")
        service = DeployOrderService(db)
        manager = MagicMock()
        manager.apply_deploy_orders.side_effect = service.apply_deploy_orders
        window = MagicMock(current_game=ordered_test_game.game_id)
        window.is_viewing_inactive_profile = True
        window.viewed_profile_id = "editing"
        pane = mounted_order_panes(DeployOrderPane(window, manager))
        pane._items = _scaled_items(lower_tier="HEAD")
        seed_parents(db, [item["mod_uid"] for item in pane._items], game=game)
        # Use a single tier, with distinct tier indices for every model record.
        for i, item in enumerate(pane._items):
            item.update(
                tier_index=i + 1,
                order_index=100 + i * 10,
                title=f"{'Match' if i % 2 == 0 else 'Other'} mod {i}",
            )
        render_rows(pane)
        original = list(pane._items)
        if filtered:
            pane.search_entry.set_text("Match")
            pane._search_debounce_timer.cancel()
            pane._refresh_visible_model()
            wait_until(
                lambda: any(row._mod_uid == original[0]["mod_uid"] for row in pane._row_widgets)
            )
        source = next(row for row in pane._row_widgets if row._mod_uid == original[0]["mod_uid"])
        payload = _drag_payload(source)
        destination = original[-2 if filtered else -1]
        target = _scroll_to(pane, destination["mod_uid"], True)
        assert source._item is not original[0]
        assert target._drop_target.emit("drop", payload, 0.0, 0.0)
        expected = list(original)
        moved = expected.pop(0)
        expected.insert(original.index(destination), moved)
        assert [item["mod_uid"] for item in pane._items] == [item["mod_uid"] for item in expected]
        assert pane._is_dirty

        def synchronous(task, on_success=None, on_error=None):
            try:
                result = task()
            except Exception as error:
                if on_error:
                    on_error(error)
            else:
                if on_success:
                    on_success(result)

        monkeypatch.setattr(
            "dunamodmanager.gui.views.deploy_order_view.run_in_background", synchronous
        )
        pane._on_apply_changes()
        args, kwargs = manager.apply_deploy_orders.call_args
        assert [order[0] for order in args[1]] == [item["mod_uid"] for item in expected]
        assert kwargs["auto_relink"] is False
        assert kwargs["profile_id"] == "editing"
        assert [item["mod_uid"] for item in db.deploy_order.get_ordered_mods(game, "editing")] == [
            item["mod_uid"] for item in expected
        ]
        assert not pane._is_dirty
    finally:
        db.close()


@pytest.mark.parametrize("refusal", ["cross-tier", "sparse-body", "reload", "profile"])
def test_refused_drop_preserves_order_and_pending_edits(
    refusal, mounted_order_panes, ordered_test_game
):
    window = MagicMock(current_game=ordered_test_game.game_id)
    pane = mounted_order_panes(DeployOrderPane(window, MagicMock()))
    pane._items = _scaled_items(count=6)
    if refusal == "sparse-body":
        for item in pane._items:
            item["tier"] = "UNORDERED"
    render_rows(pane)
    ordered = _ordered_rows(pane)
    source = ordered[0]
    payload = _drag_payload(source)
    source._order_entry.set_text("543")
    pending = dict(pane._entry_drafts)
    before = [dict(item) for item in pane._items]
    if refusal == "reload":
        render_rows(pane)
    elif refusal == "profile":
        window.is_viewing_inactive_profile = True
        window.viewed_profile_id = "other-profile"
    target = _ordered_rows(pane)[-1]
    assert not target._drop_target.emit("drop", payload, 0.0, 0.0)
    assert pane._items == before
    assert pane._entry_drafts == pending
    assert not pane._is_dirty


def test_profile_refresh_releases_old_bindings_and_teardown(mounted_order_panes, ordered_test_game):
    import weakref

    window = MagicMock(current_game=ordered_test_game.game_id)
    pane = mounted_order_panes(DeployOrderPane(window, MagicMock()))
    pane._items = _scaled_items()
    render_rows(pane)
    cells = []
    for profile in range(6):
        cells.extend(weakref.ref(row) for row in pane._row_widgets)
        window.is_viewing_inactive_profile = True
        window.viewed_profile_id = f"profile-{profile}"
        pane._items = [dict(item, mod_uid=f"p{profile}-{i}") for i, item in enumerate(pane._items)]
        render_rows(pane)
        assert pane.order_model.get_n_items() == 800
        assert all(pane._bound_item(row) is not None for row in pane._row_widgets)
        assert all(row._mod_uid.startswith(f"p{profile}-") for row in pane._row_widgets)
        assert len(pane._row_widgets) < 250
    pane._on_destroy()
    pane._on_game_selected_evt("other_game")
    pane._refresh_visible_model()
    assert pane.order_model.get_n_items() == 0
    assert pane.visible_model.get_n_items() == 0
    assert not pane._row_widgets
    assert all(ref() is None or ref()._item is None for ref in cells)


@pytest.mark.parametrize("response", ["edit", "discard"])
def test_collision_dialog_preserves_files_orders_and_retry(
    response, mounted_order_panes, tmp_path, monkeypatch, ordered_test_game
):
    from types import SimpleNamespace

    from dunamodmanager.core.config import config
    from dunamodmanager.core.db.manager import DatabaseManager
    from dunamodmanager.core.models.enums import ModStatus
    from dunamodmanager.core.plugins.models import DeploymentManifest, DeploymentRecord
    from dunamodmanager.core.services.deploy_order_service import DeployOrderService
    from tests.gui.identity_data import seed_parents

    plugin = ordered_test_game
    plugin.deploy_order.target_patterns = ["mods/*.pak"]
    game = plugin.domain_name
    staging = tmp_path / "staged"
    staging.mkdir()
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _game: staging)
    db = DatabaseManager(tmp_path / "collision.sqlite")
    try:
        db.profiles.ensure_default_profile(game)
        items = _scaled_items(count=2, lower_tier="HEAD")
        seed_parents(db, [item["mod_uid"] for item in items], game=game)
        manifests = []
        for i, item in enumerate(items):
            uid = item["mod_uid"]
            item.update(
                tier_index=i + 1, order_index=100 + i * 10, orderable_files=["mods/shared.pak"]
            )
            directory = staging / f"Synthetic_{uid}"
            source = directory / "mods/shared.pak"
            source.parent.mkdir(parents=True)
            source.write_text(f"payload-{i}")
            archive = f"item-{i}.zip"
            (directory / ".dmm_staged").write_text(archive)
            db.save_local_file(game, uid, archive, status=ModStatus.ENABLED)
            db.deploy_order.set_mod_order(
                game, "default", uid, item["order_index"], tier="HEAD", tier_index=i + 1
            )
            rel = f"mods/{item['order_index']:04d}_shared.pak"
            target = plugin.deployment_root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(source)
            manifest = directory / ".dmm_manifest.json"
            DeploymentManifest(
                mod_uid=uid,
                file_name=archive,
                deployed_files=[
                    DeploymentRecord(
                        rel_path=rel, source_rel_path="mods/shared.pak", strategy="symlink"
                    )
                ],
            ).save(manifest)
            manifests.append(manifest)
        service = DeployOrderService(db)

        def read_orders(_game):
            orders = {
                row["mod_uid"]: row for row in db.deploy_order.get_ordered_mods(game, "default")
            }
            return [
                dict(
                    item,
                    **{
                        key: orders[item["mod_uid"]][key]
                        for key in ("tier", "tier_index", "order_index")
                    },
                )
                for item in items
            ]

        manager = SimpleNamespace(
            db=db, apply_deploy_orders=service.apply_deploy_orders, get_deploy_order=read_orders
        )
        pane = mounted_order_panes(DeployOrderPane(MagicMock(current_game=plugin.game_id), manager))
        pane._items = [dict(item) for item in items]
        render_rows(pane)
        pane._initial_state = pane._capture_orders_state()

        def synchronous(task, on_success=None, on_error=None):
            try:
                value = task()
            except Exception as error:
                if on_error:
                    on_error(error)
            else:
                if on_success:
                    on_success(value)

        monkeypatch.setattr(
            "dunamodmanager.gui.views.deploy_order_view.run_in_background", synchronous
        )
        dialogs = []
        monkeypatch.setattr(
            Adw.AlertDialog, "present", lambda dialog, _parent: dialogs.append(dialog)
        )
        before_orders = db.deploy_order.get_ordered_mods(game, "default")
        before_manifests = [path.read_bytes() for path in manifests]
        before_links = {
            path.name: path.readlink() for path in (plugin.deployment_root / "mods").iterdir()
        }
        pane._reset_orders_confirmed()
        pending = pane._capture_orders_state()
        pane._on_apply_changes()
        assert pane._is_dirty
        assert len(dialogs) == 1
        assert db.deploy_order.get_ordered_mods(game, "default") == before_orders
        assert [path.read_bytes() for path in manifests] == before_manifests
        assert {
            path.name: path.readlink() for path in (plugin.deployment_root / "mods").iterdir()
        } == before_links
        dialogs[-1].emit("response", response)
        if response == "discard":
            assert pane._capture_orders_state() == pane._initial_state
            assert not pane._is_dirty
        else:
            assert pane._capture_orders_state() == pending
            pane._on_change_mod_tier(items[0]["mod_uid"], "HEAD")
            pane._on_apply_changes()
            assert not pane._is_dirty
            persisted = db.deploy_order.get_ordered_mods(game, "default")
            assert len(persisted) == 1
            assert persisted[0]["mod_uid"] == items[0]["mod_uid"]
            directories = list(staging.iterdir())
            assert directories
            for directory in directories:
                manifest = DeploymentManifest.load(directory / ".dmm_manifest.json")
                assert manifest is not None
                for record in manifest.deployed_files:
                    link = plugin.deployment_root / record.rel_path
                    assert link.is_symlink()
                    assert link.resolve() == (directory / record.source_rel_path).resolve()
    finally:
        db.close()


def test_stale_picker_and_apply_completions_cannot_change_new_profile(
    mounted_order_panes, ordered_test_game, monkeypatch
):
    window = MagicMock(current_game=ordered_test_game.game_id)
    manager = MagicMock()
    pane = mounted_order_panes(DeployOrderPane(window, manager))
    pane._items = _scaled_items(count=4)
    render_rows(pane)
    stale_item = pane._items[0]
    tasks = []
    monkeypatch.setattr(
        "dunamodmanager.gui.views.deploy_order_view.run_in_background",
        lambda task, success=None, error=None: tasks.append((task, success, error)),
    )
    pane._set_dirty(True)
    pane._on_apply_changes()
    window.is_viewing_inactive_profile = True
    window.viewed_profile_id = "new-profile"
    pane._items = [dict(item) for item in pane._items]
    render_rows(pane)
    pane._set_dirty(True)
    state = pane._capture_orders_state()
    pane._on_mod_picked_for_tier(stale_item, "TAIL")
    tasks[0][1](None)
    assert pane._capture_orders_state() == state
    assert pane._is_dirty
    tasks[0][2](PermissionError("old profile apply refused"))
    assert pane._capture_orders_state() == state
    assert pane._is_dirty


def test_apply_completion_keeps_edits_made_while_worker_runs(
    mounted_order_panes, ordered_test_game, monkeypatch
):
    pane = mounted_order_panes(
        DeployOrderPane(MagicMock(current_game=ordered_test_game.game_id), MagicMock())
    )
    pane._items = _scaled_items(count=6)
    render_rows(pane)
    pane._initial_state = pane._capture_orders_state()
    pane._reorder_drag(0, 1)
    applied = pane._capture_orders_state()
    tasks = []
    monkeypatch.setattr(
        "dunamodmanager.gui.views.deploy_order_view.run_in_background",
        lambda task, success=None, error=None: tasks.append((task, success, error)),
    )
    pane._on_apply_changes()
    pane._reorder_drag(0, 2)
    edited = pane._capture_orders_state()
    pane._on_apply_changes()
    assert len(tasks) == 1
    tasks[0][1](None)
    assert pane._initial_state == applied
    assert pane._capture_orders_state() == edited
    assert pane._is_dirty


def test_filter_and_collapse_during_profile_load_cannot_reenable_old_item_actions(
    mounted_order_panes, ordered_test_game, monkeypatch
):
    window = MagicMock(current_game=ordered_test_game.game_id)
    manager = MagicMock()
    next_items = _scaled_items(count=4)
    manager.get_deploy_order.return_value = next_items
    manager.db.profiles.get_profile.return_value = {"name": "Next Profile"}
    manager.deploy_order_service.get_conflicting_order_sources.return_value = []
    pane = mounted_order_panes(DeployOrderPane(window, manager))
    pane._items = _scaled_items(count=6)
    render_rows(pane)
    before = [dict(item) for item in pane._items]
    requests = []
    monkeypatch.setattr(
        "dunamodmanager.gui.views.deploy_order_view.run_in_background",
        lambda task, success=None, error=None: requests.append((task, success, error)),
    )
    window.is_viewing_inactive_profile = True
    window.viewed_profile_id = "next-profile"
    pane.load_orders()
    pane._toggle_section("head")
    pane._toggle_section("head")
    pane._refresh_visible_model()
    # A metadata check may request a redraw before the new profile's item fetch completes.
    pane._render_rows()
    for row in pane._row_widgets:
        row._jump_button.emit("clicked")
        row._remove_button.emit("clicked")
        row._order_entry.set_text("1")
        row._order_entry.emit("activate")
    pane._reset_orders_confirmed()
    pane._set_dirty(True)
    pane._on_apply_changes()
    assert pane._items == before
    manager.apply_deploy_orders.assert_not_called()
    window.select_mod_by_id.assert_not_called()
    fetch, on_success, _ = requests[-1]
    on_success(fetch())
    manager.get_deploy_order.assert_called_once_with(
        ordered_test_game.domain_name, profile_id="next-profile"
    )
    assert [item["mod_uid"] for item in pane._items] == [item["mod_uid"] for item in next_items]
    row = _ordered_rows(pane)[0]
    row._jump_button.emit("clicked")
    window.select_mod_by_id.assert_called_once_with(row._item["mod_uid"])


def test_reorder_drag_preserves_unaffected_record_identity_and_updates_order_values(
    mounted_order_panes, ordered_test_game
):
    window = MagicMock(current_game=ordered_test_game.game_id)
    pane = mounted_order_panes(DeployOrderPane(window, MagicMock()))
    pane._items = _scaled_items(count=6, lower_tier="HEAD")
    for i, it in enumerate(pane._items):
        it["tier_index"] = i + 1
        it["order_index"] = 100 + i * 10
    render_rows(pane)

    initial_order_records = list(pane.order_model)
    initial_uids = [it["mod_uid"] for it in pane._items]
    unaffected_uids = set(initial_uids[3:])

    assert pane._reorder_drag(0, 2)
    assert [it["mod_uid"] for it in pane._items] == [
        initial_uids[1],
        initial_uids[2],
        initial_uids[0],
        *initial_uids[3:],
    ]

    new_order_records = list(pane.order_model)
    for uid in unaffected_uids:
        old_rec = next(r for r in initial_order_records if r.item and r.item["mod_uid"] == uid)
        new_rec = next(r for r in new_order_records if r.item and r.item["mod_uid"] == uid)
        assert old_rec is new_rec

    for row in pane._row_widgets:
        if row._item:
            assert row._seq_label.get_text() == str(row._item["tier_index"])
            assert row._order_entry.get_text() == str(row._item["order_index"])
            assert pane._bound_item(row) is row._item

    assert pane._is_dirty


def test_reset_orders_confirmed_updates_tier_and_preserves_record_identities(
    mounted_order_panes, ordered_test_game
):
    window = MagicMock(current_game=ordered_test_game.game_id)
    pane = mounted_order_panes(DeployOrderPane(window, MagicMock()))
    pane._items = _scaled_items(count=6, lower_tier="HEAD")
    for i, it in enumerate(pane._items):
        it["tier"] = "HEAD" if i < 3 else "TAIL"
        it["tier_index"] = i + 1
        it["order_index"] = 100 + i * 10
    render_rows(pane)

    initial_records_by_uid = {
        r.item["mod_uid"]: r for r in pane.order_model if r.item and "mod_uid" in r.item
    }
    assert len(initial_records_by_uid) == 6

    pane._reset_orders_confirmed()

    assert len(pane._items) == 6
    assert all(it["tier"] == "UNORDERED" for it in pane._items)
    seen_uids = set()
    for r in pane.order_model:
        if r.item and "mod_uid" in r.item:
            uid = r.item["mod_uid"]
            seen_uids.add(uid)
            assert r is initial_records_by_uid[uid]
    assert seen_uids == set(initial_records_by_uid)

    bound_rows = 0
    for row in pane._row_widgets:
        if row._item:
            bound_rows += 1
            assert not row._remove_button.get_visible()
            assert pane._bound_item(row) is row._item
    assert bound_rows >= 1

    assert pane._is_dirty


def test_orderable_files_tooltip_preserved_after_overflow_configuration(
    mounted_order_panes, ordered_test_game
) -> None:
    """File-list tooltip with all orderable paths must not be overwritten by overflow config."""
    window = MagicMock(current_game=ordered_test_game.game_id)
    pane = mounted_order_panes(DeployOrderPane(window, MagicMock()))
    files = [
        "mods/alpha.archive",
        "mods/beta.archive",
        "mods/gamma.archive",
        "mods/delta.archive",
        "mods/epsilon.archive",
    ]
    pane._items = [
        {
            "mod_uid": fixture_uid(1),
            "title": "Synthetic <Mod & Co>",
            "tier": "HEAD",
            "tier_index": 1,
            "order_index": 100,
            "orderable_files": files,
        },
        {
            "mod_uid": fixture_uid(2),
            "title": "Plain <No Files & Mod>",
            "tier": "HEAD",
            "tier_index": 2,
            "order_index": 110,
            "orderable_files": [],
        },
    ]
    render_rows(pane)

    rows = _ordered_rows(pane)
    assert len(rows) == 2
    row_with_files, row_without_files = rows[0], rows[1]
    assert row_with_files.get_use_markup() is False
    assert row_with_files.get_title() == "Synthetic <Mod & Co>"
    assert "+2" in (row_with_files.get_subtitle() or "")
    tooltip = row_with_files.get_tooltip_text() or ""
    for rel_path in files:
        assert rel_path in tooltip

    assert row_without_files.get_use_markup() is False
    assert row_without_files.get_title() == "Plain <No Files & Mod>"
    assert "Plain <No Files & Mod>" in (row_without_files.get_tooltip_text() or "")


def test_conflicting_order_sources_check_runs_off_main_thread_and_rejects_stale_result(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """External conflict source scanning must run in background and honor stale-request guards."""
    from dunamodmanager.core.i18n import translate

    mock_win = MagicMock()
    mock_win.current_game = "async_conflict_game"
    mock_mgr = MagicMock()
    mock_mgr.get_deploy_order.return_value = []
    mock_mgr.db.profiles.ensure_default_profile.return_value = {"name": "Default"}

    plugin_a = BaseGamePlugin(
        game_id="async_conflict_game",
        domain_name="async_conflict_game",
        display_name="Async Conflict Game",
        deploy_order=DeployOrderConfig(
            enabled=True,
            rule="first_wins",
            strategy="prefix_rename",
            target_patterns=["*.archive"],
        ),
    )
    plugin_b = BaseGamePlugin(
        game_id="other_async_game",
        domain_name="other_async_game",
        display_name="Other Async Game",
        deploy_order=DeployOrderConfig(
            enabled=True,
            rule="last_wins",
            strategy="prefix_rename",
            target_patterns=["*.archive"],
        ),
    )
    monkeypatch.setattr(
        plugin_registry,
        "find_plugin",
        lambda domain: plugin_b if domain == "other_async_game" else plugin_a,
    )

    started = threading.Event()
    release = threading.Event()
    main_tid = threading.get_ident()
    call_threads: list[int] = []

    def blocking_conflicts(domain: str) -> list[Path]:
        call_threads.append(threading.get_ident())
        started.set()
        release.wait(timeout=5.0)
        return [tmp_path / "modlist.txt"] if domain == "async_conflict_game" else []

    mock_svc = MagicMock()
    mock_svc.get_conflicting_order_sources.side_effect = blocking_conflicts
    mock_mgr.deploy_order_service = mock_svc

    pane = DeployOrderPane(mock_win, mock_mgr)
    pane.current_game = "async_conflict_game"
    pane.load_orders()

    # load_orders returned immediately with default banner while conflict scan runs off-main
    assert pane.rule_banner.get_title() == translate("ui.deploy_order.rule_first_wins_desc")
    assert started.wait(timeout=5.0) is True
    assert call_threads and call_threads[0] != main_tid

    release.set()
    expected_banner = translate(
        "ui.deploy_order.conflicting_external_order_banner", path="modlist.txt"
    )
    wait_until(lambda: pane.rule_banner.get_title() == expected_banner)
    assert pane.rule_banner.has_css_class("warning")

    # Stale completion after switching games must not overwrite the newer game's banner
    queued: list[tuple[Any, Any, Any]] = []
    monkeypatch.setattr(
        "dunamodmanager.gui.views.deploy_order_view.run_in_background",
        lambda task, success=None, error=None: queued.append((task, success, error)),
    )
    pane.load_orders()
    pane.on_game_selected("other_async_game")
    assert len(queued) == 2
    fetch_current, on_current_success, _ = queued[1]
    on_current_success(fetch_current())
    assert pane.rule_banner.get_title() == translate("ui.deploy_order.rule_last_wins_desc")
    assert not pane.rule_banner.has_css_class("warning")

    fetch_stale, on_stale_success, _ = queued[0]
    on_stale_success(fetch_stale())
    assert pane.rule_banner.get_title() == translate("ui.deploy_order.rule_last_wins_desc")
    assert not pane.rule_banner.has_css_class("warning")
    pane._on_destroy()


def test_profile_activated_event_dispatches_to_ui_thread_without_off_main_stack_reads() -> None:
    """ProfileActivated emitted on a worker thread must only touch GTK stack on the main thread."""
    from dunamodmanager.core.events import ProfileActivated, event_bus

    main_tid = threading.get_ident()
    observed_tids: list[int] = []
    handled = threading.Event()

    mock_stack = MagicMock()

    def tracked_visible_child() -> str:
        observed_tids.append(threading.get_ident())
        handled.set()
        return "library"

    mock_stack.get_visible_child_name.side_effect = tracked_visible_child
    mock_win = MagicMock()
    mock_win.current_game = "test_game"
    mock_win.stack = mock_stack

    pane = DeployOrderPane(mock_win, MagicMock())
    try:
        worker = threading.Thread(
            target=lambda: event_bus.publish(ProfileActivated(game_id="test_game", profile_id="p2"))
        )
        worker.start()
        worker.join(timeout=5.0)

        # Must not have touched GTK stack synchronously from the worker thread
        assert observed_tids == []
        wait_until(handled.is_set)
        assert observed_tids == [main_tid]
    finally:
        pane._on_destroy()


def test_viewport_materialization_avoids_redundant_population_and_fresh_unbinds(
    mounted_order_panes, ordered_test_game
) -> None:
    """Large deploy-order lists materialize only viewport rows without double population."""
    window = MagicMock(current_game=ordered_test_game.game_id)
    pane = mounted_order_panes(DeployOrderPane(window, MagicMock()))
    pane._items = _scaled_items(count=150, lower_tier="HEAD")
    for i, item in enumerate(pane._items):
        item.update(tier_index=i + 1, order_index=100 + i * 10)

    counts = {"create": 0, "unbind": 0, "populate": 0}
    orig_create = pane._create_mod_row
    orig_unbind = pane._unbind_mod_row
    orig_populate = pane._populate_mod_row_content

    def tracked_create():
        counts["create"] += 1
        return orig_create()

    def tracked_unbind(row):
        counts["unbind"] += 1
        return orig_unbind(row)

    def tracked_populate(row, item, **kwargs):
        counts["populate"] += 1
        return orig_populate(row, item, **kwargs)

    pane._create_mod_row = tracked_create  # type: ignore[method-assign]
    pane._unbind_mod_row = tracked_unbind  # type: ignore[method-assign]
    pane._populate_mod_row_content = tracked_populate  # type: ignore[method-assign]

    render_rows(pane)
    assert isinstance(pane._row_widgets, set)
    assert 0 < len(pane._row_widgets) < 40
    assert counts["unbind"] == 0
    assert counts["populate"] == counts["create"] == len(pane._row_widgets)

    counts["create"] = 0
    counts["populate"] = 0
    assert pane._reorder_drag(0, len(pane._items) - 1)
    assert 0 < len(pane._row_widgets) < 40
    assert counts["populate"] <= len(pane._row_widgets)
    for row in pane._row_widgets:
        assert pane._bound_item(row) is row._item
        assert row._seq_label.get_text() == str(row._item["tier_index"])
        assert row._order_entry.get_text() == str(row._item["order_index"])


def test_auto_sort_error_toast_uses_translation_catalog() -> None:
    """Auto-sort error toast routes through the i18n catalog."""
    mock_win = MagicMock()
    mock_mgr = MagicMock()
    mock_mgr.deploy_order_service.sort_body_by_conflicts.side_effect = RuntimeError("sort failed")
    pane = DeployOrderPane(mock_win, mock_mgr)
    pane.current_game = "test_game"
    pane._active_game_domain = "test_game"
    pane._active_profile_id = "default"
    toasts: list[str] = []
    pane._show_toast = toasts.append  # type: ignore[method-assign]

    def _run_sync(task, ok, err=None, **_kw):
        try:
            res = task()
        except Exception as exc:
            if err is not None:
                err(exc)
        else:
            ok(res)

    try:
        with (
            patch(
                "dunamodmanager.gui.views.deploy_order_view.run_in_background",
                side_effect=_run_sync,
            ),
            patch(
                "dunamodmanager.gui.views.deploy_order_view.plugin_registry.find_plugin",
                return_value=None,
            ),
            patch(
                "dunamodmanager.gui.views.deploy_order_view.translate",
                side_effect=lambda key, **kw: f"TR[{key}]:{kw.get('error', '')}",
            ),
        ):
            pane._on_auto_sort()
        assert toasts == ["TR[ui.deploy_order.auto_sort_failed_toast]:sort failed"]
    finally:
        pane._on_destroy()
