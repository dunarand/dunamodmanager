"""Activity UUID actions, filter transitions and asynchronous cover consumers."""

from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import NAMESPACE_URL, uuid5

import gi
import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.events import ActivityFeedUpdated, GameSelected, event_bus
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models import ModSourceType
from dunamodmanager.gui.activity_feed import pane as module
from dunamodmanager.gui.styles import apply_app_css
from tests.async_helpers import find_widgets, reclaim_weakrefs, wait_until

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Adw, Gdk, GLib, Gtk  # noqa: E402


def _mounted_cards(view):
    cards = []
    child = view.cards_box.get_first_child()
    while child is not None:
        cards.append(child)
        child = child.get_next_sibling()
    return cards


def _mounted_uids(view):
    return [str(card.activity["activity_uid"]) for card in _mounted_cards(view)]


def _drain_pending_render(view):
    wait_until(lambda: view._render_idle_id == 0 and view._pending_render_state is None)


def _activity(index=1, category="UPDATE"):
    return {
        "activity_uid": str(uuid5(NAMESPACE_URL, f"activity:{index}")),
        "mod_uid": str(uuid5(NAMESPACE_URL, f"parent:{index}")),
        "file_id": str(index),
        "game_id": "test_game",
        "mod_title": f"Test Mod {index}",
        "file_name": f"part_{index}.zip",
        "version": "2.0",
        "category_name": category,
        "category_id": 2,
        "file_size": 2048,
        "uploaded_timestamp": index,
    }


@pytest.fixture
def context(monkeypatch):
    def run(task, on_success=None, on_error=None):
        try:
            result = task()
        except Exception as error:
            if on_error:
                on_error(error)
            else:
                raise
        else:
            if on_success:
                on_success(result)

    monkeypatch.setattr(module, "run_in_background", run)
    monkeypatch.setattr(module.texture_cache, "load_cover_async", MagicMock())
    manager = MagicMock()
    manager.get_mod_identity.return_value = SimpleNamespace(
        game_domain="test_game", source=ModSourceType.NEXUS, provider_mod_id="42"
    )
    manager.db.mods.get_mod_metadata.return_value = None
    manager.get_mod_browser_url.return_value = "https://www.nexusmods.com/test_game/mods/42"
    window = MagicMock(manager=manager)
    return manager, window


def test_activity_feed_without_selected_game_shows_empty_state(context, monkeypatch):
    manager, window = context
    monkeypatch.setattr(config, "get_active_game_id", lambda: "")
    dispatch = MagicMock()
    monkeypatch.setattr(module, "run_in_background", dispatch)

    # Each pane represents a new launch with the same empty selection.
    for _ in range(2):
        view = module.ActivityFeedPane(window)
        host = Adw.Window()
        host.set_content(view)
        try:
            Gtk.Widget.set_visible(host, True)
            wait_until(view.get_mapped)
            view.reload_feed()
            assert view.stack.get_visible_child_name() == "empty"
            assert _mounted_uids(view) == []
            assert not view.dismiss_all_btn.get_sensitive()
            assert not view.filter_container.get_visible()
            assert not view.pager.get_visible()
            assert not view._feed_loading
        finally:
            view._on_destroy()
            host.destroy()

    dispatch.assert_not_called()
    manager.get_activity_feed.assert_not_called()


def test_clearing_game_selection_discards_pending_feed_and_can_reload(context, monkeypatch):
    manager, window = context
    monkeypatch.setattr(config, "get_active_game_id", lambda: "test_game")
    row = _activity()
    manager.get_activity_feed.return_value = [row]
    view = module.ActivityFeedPane(window)
    jobs = []
    try:
        view.reload_feed()
        _drain_pending_render(view)
        assert _mounted_uids(view) == [row["activity_uid"]]

        monkeypatch.setattr(
            module,
            "run_in_background",
            lambda task, on_success=None, on_error=None: jobs.append((task, on_success)),
        )
        view.reload_feed()
        assert len(jobs) == 1
        manager.get_activity_feed.reset_mock()
        monkeypatch.setattr(config, "get_active_game_id", lambda: "")
        view.reload_feed()
        assert len(jobs) == 1
        manager.get_activity_feed.assert_not_called()
        assert not view._feed_loading
        assert view.stack.get_visible_child_name() == "empty"
        assert _mounted_uids(view) == []
        assert view._raw_items == []
        assert not view.dismiss_all_btn.get_sensitive()

        monkeypatch.setattr(config, "get_active_game_id", lambda: "test_game")
        jobs[0][1]([row])
        assert view.stack.get_visible_child_name() == "empty"
        assert _mounted_uids(view) == []
        view.reload_feed()
        assert len(jobs) == 2
        task, loaded = jobs[1]
        loaded(task())
        _drain_pending_render(view)
        manager.get_activity_feed.assert_called_once_with("test_game")
        assert _mounted_uids(view) == [row["activity_uid"]]
        assert view.dismiss_all_btn.get_sensitive()
    finally:
        view._on_destroy()


def test_activity_feed_pane_render_and_actions(context):
    manager, window = context
    row = _activity()
    manager.get_activity_feed.return_value = [row]
    view = module.ActivityFeedPane(window=window)
    view.reload_feed()
    assert view.stack.get_visible_child_name() == "feed"
    assert view.dismiss_all_btn.get_sensitive()
    view._on_dismiss_single(row["activity_uid"])
    manager.dismiss_activity.assert_called_with("test_game", row["activity_uid"])
    assert view._raw_items == []
    manager.get_activity_feed.return_value = []
    view.reload_feed()
    assert view.stack.get_visible_child_name() == "empty"
    assert not view.dismiss_all_btn.get_sensitive()


def test_activity_feed_pane_category_filtering(context):
    manager, window = context
    rows = [_activity(1), _activity(2, "OPTIONAL"), _activity(3, "MISCELLANEOUS")]
    manager.get_activity_feed.return_value = rows
    view = module.ActivityFeedPane(window=window)
    view.reload_feed()
    view.set_filter_category("UPDATE")
    assert [row["activity_uid"] for row in view._filtered_items] == [rows[0]["activity_uid"]]
    view._on_dismiss_single(rows[0]["activity_uid"])
    assert view._current_filter == "ALL"
    assert "UPDATE" not in view._filter_buttons
    assert {row["activity_uid"] for row in view._filtered_items} == {
        rows[1]["activity_uid"],
        rows[2]["activity_uid"],
    }


def test_activity_feed_pane_set_filter_category_and_mutual_exclusion(context):
    manager, window = context
    rows = [_activity(1), _activity(2, "NEW_MAIN_BRANCH")]
    manager.get_activity_feed.return_value = rows
    view = module.ActivityFeedPane(window=window)
    view.reload_feed()
    view.set_filter_category("NEW_MAIN_BRANCH")
    assert view._filter_buttons["NEW_MAIN_BRANCH"].get_active()
    assert not view._filter_buttons["ALL"].get_active()
    assert view._filtered_items == [rows[1]]
    view._filter_buttons["ALL"].set_active(True)
    assert view._current_filter == "ALL" and len(view._filtered_items) == 2


def test_flowbox_filter_buttons_are_detached_on_reload_and_dismissal(context, monkeypatch):
    adw = module.Adw
    monkeypatch.setattr(
        module,
        "Adw",
        SimpleNamespace(
            HeaderBar=adw.HeaderBar,
            WindowTitle=adw.WindowTitle,
            Clamp=adw.Clamp,
            StatusPage=adw.StatusPage,
        ),
    )
    manager, window = context
    update, optional = _activity(1, "UPDATE"), _activity(2, "OPTIONAL")
    manager.get_activity_feed.return_value = [update, optional]
    manager.dismiss_activity.return_value = True
    view = module.ActivityFeedPane(window=window)
    try:
        view.reload_feed()
        old_update_pill = view._filter_buttons["UPDATE"]
        view.reload_feed()

        update_pill = view._filter_buttons["UPDATE"]
        assert update_pill is not old_update_pill
        assert old_update_pill.get_parent() is None
        old_update_pill.set_active(True)
        assert view._filter_buttons["ALL"].get_active()
        assert view._filtered_items == [update, optional]

        update_pill.set_active(True)
        assert view._filtered_items == [update]
        view._on_dismiss_single(update["activity_uid"])

        assert update_pill.get_parent() is None
        assert view._filter_buttons["ALL"].get_active()
        assert view._filtered_items == [optional]
    finally:
        view._on_destroy()


def test_activity_feed_card_actions_and_navigation(context, monkeypatch):
    manager, window = context
    row = _activity()
    dismissed, opened = [], []
    monkeypatch.setattr(module, "open_url", opened.append)
    card = module.ActivityFeedCard(row, window, lambda uid, card: dismissed.append((uid, card)))
    card._on_jump_clicked(None)
    window.navigation.switch_to_mods_list.assert_called_with("test_game", row["mod_uid"])
    card._on_nexus_clicked(None)
    assert opened[-1] == manager.get_mod_browser_url.return_value
    card._on_download_clicked(None)
    assert opened[-1] == manager.get_mod_browser_url.return_value + "?tab=files&file_id=1"
    card.dismiss_btn.emit("clicked")
    assert dismissed == [(row["activity_uid"], card)]


def test_activity_feed_card_cover_loading(context):
    manager, window = context
    row = _activity()
    manager.db.mods.get_mod_metadata.return_value = {
        "picture_url": "https://example.invalid/cover.png"
    }
    card = module.ActivityFeedCard(row, window, lambda uid, card: None)
    card._on_card_map(card)
    args = module.texture_cache.load_cover_async.call_args.args
    assert args[:2] == (row["mod_uid"], "https://example.invalid/cover.png")
    assert manager.db.mods.get_mod_metadata.call_args.args == ("test_game", row["mod_uid"])
    assert card.cover_stack.get_visible_child_name() == "picture"
    assert card.cover_picture.get_paintable() is None
    args[2](None, None)
    assert card.cover_stack.get_visible_child_name() == "placeholder"


def test_activity_feed_pane_pagination(context):
    manager, window = context
    rows = [_activity(index) for index in range(60)]
    manager.get_activity_feed.return_value = rows
    view = module.ActivityFeedPane(window=window)
    view.reload_feed()
    assert len(view._raw_items) == 60
    view._on_dismiss_single(rows[0]["activity_uid"])
    assert len(view._raw_items) == 59
    assert rows[0]["activity_uid"] not in {row["activity_uid"] for row in view._raw_items}


def test_activity_feed_card_rich_text_description(context):
    from dunamodmanager.gui.components.rich_text_viewer import RichTextView

    _, window = context
    row = _activity()
    row["description"] = (
        "Fixed bug.<br /><b>Important:</b> [url=https://example.invalid]changelog[/url]."
    )
    card = module.ActivityFeedCard(row, window, lambda uid, card: None)
    assert isinstance(card.desc_view, RichTextView)
    buffer = card.desc_view.get_buffer()
    text = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True)
    assert "Fixed bug.\nImportant:" in text and "changelog" in text
    assert "<br" not in text and "[url" not in text
    row = dict(row, description="")
    empty = module.ActivityFeedCard(row, window, lambda uid, card: None)
    assert empty.desc_view is None


def test_dismissal_retains_surviving_cards_and_builds_single_successor(context, monkeypatch):
    manager, window = context
    rows = [_activity(i, "UPDATE" if i % 2 == 0 else "OPTIONAL") for i in range(30)]
    manager.get_activity_feed.return_value = list(rows)
    manager.dismiss_activity.return_value = True

    constructed_uids = []
    orig_card = module.ActivityFeedCard

    class SpyCard(orig_card):
        def __init__(self, activity, win, on_dismiss_cb):
            constructed_uids.append(str(activity["activity_uid"]))
            super().__init__(activity, win, on_dismiss_cb)

    monkeypatch.setattr(module, "ActivityFeedCard", SpyCard)

    view = module.ActivityFeedPane(window=window)
    try:
        view.reload_feed()
        _drain_pending_render(view)
        assert len(constructed_uids) == 25
        before_cards = {str(c.activity["activity_uid"]): c for c in _mounted_cards(view)}
        retained_target = _mounted_cards(view)[0]
        retained_target.cover_stack.set_visible_child_name("picture")

        dismissed_uid = str(rows[5]["activity_uid"])
        successor_uid = str(rows[25]["activity_uid"])
        constructed_uids.clear()
        calls_before_dismiss = manager.get_activity_feed.call_count

        def _dismiss_with_event(game_id, uid):
            assert game_id == "test_game"
            assert uid == dismissed_uid
            event_bus.publish(
                ActivityFeedUpdated(
                    game_id="test_game", unread_count=29, dismissed_activity_uid=uid
                )
            )
            return True

        manager.dismiss_activity.side_effect = _dismiss_with_event
        view._on_dismiss_single(dismissed_uid, before_cards[dismissed_uid])
        wait_until(lambda: not GLib.MainContext.default().pending())

        # Only the single new successor entering page 1 is constructed.
        assert constructed_uids == [successor_uid]
        assert manager.get_activity_feed.call_count == calls_before_dismiss

        after_cards = _mounted_cards(view)
        expected_uids = [str(rows[i]["activity_uid"]) for i in range(26) if i != 5]
        assert [str(c.activity["activity_uid"]) for c in after_cards] == expected_uids
        for card in after_cards[:-1]:
            uid = str(card.activity["activity_uid"])
            assert card is before_cards[uid]
        assert retained_target.cover_stack.get_visible_child_name() == "picture"
        assert view._filter_buttons["ALL"].get_tooltip_text() == translate(
            "ui.activity_feed.filter_count", category=module.get_category_label("ALL"), count=29
        )
    finally:
        view._on_destroy()


def test_dismissal_scroll_preservation_clamping_and_filter_reset(context):
    manager, window = context
    rows = [_activity(i) for i in range(30)]
    manager.get_activity_feed.return_value = list(rows)
    manager.dismiss_activity.return_value = True

    view = module.ActivityFeedPane(window=window)
    try:
        view.reload_feed()
        _drain_pending_render(view)

        vadj = view.scrolled.get_vadjustment()
        assert vadj is not None
        vadj.configure(240.0, 0.0, 600.0, 20.0, 100.0, 200.0)
        assert vadj.get_value() == 240.0

        # Dismissing keeps the prior scroll offset clamped within valid bounds.
        view._on_dismiss_single(str(rows[2]["activity_uid"]))
        wait_until(lambda: not GLib.MainContext.default().pending())
        max_scroll = max(0.0, vadj.get_upper() - vadj.get_page_size())
        assert vadj.get_value() == pytest.approx(min(240.0, max_scroll))

        # Switching page resets scroll to the top.
        vadj.set_value(100.0)
        view._on_page_changed(2)
        _drain_pending_render(view)
        assert vadj.get_value() == 0.0

        # Filtering resets scroll to the top as well.
        vadj.set_value(80.0)
        view.set_filter_category("ALL")
        _drain_pending_render(view)
        assert vadj.get_value() == 0.0
    finally:
        view._on_destroy()


def test_bounded_chunked_materialization_and_page_slice_membership(context, monkeypatch):
    manager, window = context
    rows = [_activity(i, "UPDATE" if i % 2 == 0 else "OPTIONAL") for i in range(60)]
    manager.get_activity_feed.return_value = list(rows)

    orig_step = module.ActivityFeedPane._step_render_chunk
    turn_builds = []

    def spy_step(self, state):
        before = len(_mounted_cards(self))
        res = orig_step(self, state)
        after = len(_mounted_cards(self))
        turn_builds.append(after - before)
        return res

    monkeypatch.setattr(module.ActivityFeedPane, "_step_render_chunk", spy_step)

    view = module.ActivityFeedPane(window=window)
    try:
        view.reload_feed()
        # Synchronous Turn 0 constructs at most one chunk; full 25 cards take multiple turns.
        assert 1 <= len(_mounted_cards(view)) <= view.RENDER_CHUNK_CARD_LIMIT
        assert view._render_idle_id != 0

        _drain_pending_render(view)
        assert all(delta <= view.RENDER_CHUNK_CARD_LIMIT for delta in turn_builds)
        assert len(turn_builds) > 1
        assert _mounted_uids(view) == [str(rows[i]["activity_uid"]) for i in range(25)]

        # Navigating to page 2 swaps visible cards cleanly with no hidden cross-page cache.
        turn_builds.clear()
        view._on_page_changed(2)
        _drain_pending_render(view)
        assert _mounted_uids(view) == [str(rows[i]["activity_uid"]) for i in range(25, 50)]
        assert all(delta <= view.RENDER_CHUNK_CARD_LIMIT for delta in turn_builds)
        assert len(turn_builds) > 1

        # Filtering keeps matching mounted cards in exact order without rebuilding them.
        view._on_page_changed(1)
        _drain_pending_render(view)
        all_page1 = {str(c.activity["activity_uid"]): c for c in _mounted_cards(view)}
        view.set_filter_category("UPDATE")
        _drain_pending_render(view)
        update_rows = [r for r in rows if r["category_name"] == "UPDATE"][:25]
        assert _mounted_uids(view) == [str(r["activity_uid"]) for r in update_rows]
        for card in _mounted_cards(view):
            uid = str(card.activity["activity_uid"])
            if uid in all_page1:
                assert card is all_page1[uid]
    finally:
        view._on_destroy()


def test_stale_queued_work_cancelled_on_filter_page_game_change_and_teardown(context, monkeypatch):
    manager, window = context
    rows_game1 = [_activity(i, "UPDATE" if i < 30 else "OPTIONAL") for i in range(60)]
    rows_game2 = [dict(_activity(100 + i, "MAIN"), game_id="other_game") for i in range(6)]
    manager.get_activity_feed.side_effect = lambda gid: (
        list(rows_game2) if gid == "other_game" else list(rows_game1)
    )

    view = module.ActivityFeedPane(window=window)
    try:
        view.reload_feed()
        stale_idle_id = view._render_idle_id
        assert stale_idle_id != 0
        assert len(_mounted_cards(view)) <= view.RENDER_CHUNK_CARD_LIMIT

        # Filter switch cancels stale ALL render work and materializes OPTIONAL cards only.
        view.set_filter_category("OPTIONAL")
        assert view._render_idle_id != stale_idle_id
        _drain_pending_render(view)
        assert _mounted_uids(view) == [str(rows_game1[i]["activity_uid"]) for i in range(30, 55)]

        # Page change during active chunking cancels earlier page work.
        view.set_filter_category("ALL")
        assert view._render_idle_id != 0
        view._on_page_changed(3)
        _drain_pending_render(view)
        assert _mounted_uids(view) == [str(rows_game1[i]["activity_uid"]) for i in range(50, 60)]

        # Game selection cancels queued chunked work and ignores stale game results.
        view._on_page_changed(1)
        assert view._render_idle_id != 0
        old_update_pill = view._filter_buttons["UPDATE"]
        monkeypatch.setattr(config, "get_active_game_id", lambda: "other_game")
        event_bus.publish(GameSelected(game_id="other_game"))
        wait_until(lambda: view._render_idle_id == 0 and not GLib.MainContext.default().pending())
        assert _mounted_cards(view) == []
        assert old_update_pill.get_parent() is None
        old_update_pill.set_active(True)
        assert view._current_filter == "ALL"

        # Simulated reload once mapped loads the newly selected game.
        view.reload_feed()
        _drain_pending_render(view)
        assert _mounted_uids(view) == [str(r["activity_uid"]) for r in rows_game2]

        # Teardown removes queued render/event sources and invalidates mounted card covers.
        mounted = _mounted_cards(view)
        prev_gens = [card._cover_generation for card in mounted]
        view.set_filter_category("ALL")
        view._raw_items = list(rows_game1)
        view._apply_current_filter()
        assert view._render_idle_id != 0
        view._on_destroy()
        assert view._destroyed
        assert view._render_idle_id == 0
        assert not view._scroll_restorer.is_active
        assert view._event_idle_sources == set()
        assert view._unsubscribers == []
        assert _mounted_cards(view) == []
        assert all(c._cover_generation > g for c, g in zip(mounted, prev_gens, strict=True))
    finally:
        if not view._destroyed:
            view._on_destroy()


def test_stale_reload_callback_ignored_after_generation_or_game_change(context, monkeypatch):
    manager, window = context
    pending_callbacks = []

    def deferred_run(task, on_success=None, on_error=None):
        pending_callbacks.append((task(), on_success, on_error))

    monkeypatch.setattr(module, "run_in_background", deferred_run)

    first_rows = [_activity(1)]
    second_rows = [_activity(2)]
    other_rows = [dict(_activity(3), game_id="other_game")]
    manager.get_activity_feed.side_effect = [first_rows, second_rows, other_rows]

    view = module.ActivityFeedPane(window=window)
    try:
        view.reload_feed()
        view.reload_feed()
        res1, cb1, _ = pending_callbacks[0]
        res2, cb2, _ = pending_callbacks[1]

        # Out-of-order stale generation result must be dropped.
        cb1(res1)
        assert view._raw_items == []
        cb2(res2)
        assert view._raw_items == second_rows

        # Result for previous game after active game switches must be dropped too.
        view.reload_feed()
        res3, cb3, _ = pending_callbacks[2]
        assert res3 == other_rows
        monkeypatch.setattr(config, "get_active_game_id", lambda: "other_game")
        cb3(res3)
        assert view._raw_items == second_rows
    finally:
        view._on_destroy()


def test_cover_generation_isolation_drops_stale_resolution_and_unrealize(context, monkeypatch):
    manager, window = context
    row = _activity(9)
    manager.db.mods.get_mod_metadata.return_value = {
        "picture_url": "https://example.invalid/cover.png"
    }

    pending_bg = []
    pending_textures = []
    monkeypatch.setattr(
        module, "run_in_background", lambda fn, ok=None, err=None: pending_bg.append((fn(), ok))
    )
    monkeypatch.setattr(
        module.texture_cache,
        "load_cover_async",
        lambda uid, url, cb, w, h: pending_textures.append((uid, url, cb)),
    )

    card = module.ActivityFeedCard(row, window, lambda uid, c: None)
    card._load_cover(row["mod_uid"])
    url_res, resolved_cb = pending_bg.pop()

    # Invalidation via unrealize before metadata resolution drops texture loading.
    card._invalidate_cover_request()
    resolved_cb(url_res)
    assert pending_textures == []

    # Invalidation after texture request started drops texture assignment.
    card._load_cover(row["mod_uid"])
    url_res2, resolved_cb2 = pending_bg.pop()
    resolved_cb2(url_res2)
    assert len(pending_textures) == 1
    _, _, loaded_cb = pending_textures.pop()
    card._invalidate_cover_request()
    pixbuf = Gdk.MemoryTexture.new(1, 1, Gdk.MemoryFormat.R8G8B8A8, GLib.Bytes.new(b"\x00" * 4), 4)
    loaded_cb(None, pixbuf)
    assert card.cover_stack.get_visible_child_name() == "placeholder"
    assert card.cover_picture.get_paintable() is None

    # Valid uncancelled flow renders texture cleanly.
    card._load_cover(row["mod_uid"])
    url_res3, resolved_cb3 = pending_bg.pop()
    resolved_cb3(url_res3)
    _, _, loaded_cb3 = pending_textures.pop()
    loaded_cb3(None, pixbuf)
    assert card.cover_stack.get_visible_child_name() == "picture"
    assert card.cover_picture.get_paintable() is pixbuf


def test_failed_dismissal_and_dismiss_all_preserve_cards_and_restore_sensitivity(context):
    manager, window = context
    rows = [_activity(1, "UPDATE"), _activity(2, "OPTIONAL")]
    manager.get_activity_feed.return_value = list(rows)

    view = module.ActivityFeedPane(window=window)
    try:
        view.reload_feed()
        _drain_pending_render(view)
        cards = _mounted_cards(view)
        assert len(cards) == 2

        # Boolean False persistence rejection keeps the card and re-enables its button.
        manager.dismiss_activity.return_value = False
        view._on_dismiss_single(str(rows[0]["activity_uid"]), cards[0])
        assert _mounted_uids(view) == [str(rows[0]["activity_uid"]), str(rows[1]["activity_uid"])]
        assert cards[0].dismiss_btn.get_sensitive()
        assert view._filter_buttons["ALL"].get_tooltip_text() == translate(
            "ui.activity_feed.filter_count", category=module.get_category_label("ALL"), count=2
        )

        # Worker exception keeps the card, counts, and button sensitivity intact.
        manager.dismiss_activity.side_effect = PermissionError("denied")
        view._on_dismiss_single(str(rows[1]["activity_uid"]), cards[1])
        assert _mounted_uids(view) == [str(rows[0]["activity_uid"]), str(rows[1]["activity_uid"])]
        assert cards[1].dismiss_btn.get_sensitive()
        assert len(view._raw_items) == 2

        # Failed dismiss-all restores dismiss_all_btn sensitivity when items remain.
        manager.dismiss_all_activities.side_effect = RuntimeError("db locked")
        view._on_dismiss_all_clicked(view.dismiss_all_btn)
        assert view.dismiss_all_btn.get_sensitive()

        # Filtered dismiss-all deletes only matching category items.
        manager.dismiss_activity.side_effect = None
        manager.dismiss_activity.return_value = True
        view.set_filter_category("UPDATE")
        _drain_pending_render(view)
        manager.get_activity_feed.return_value = [rows[1]]
        view._on_dismiss_all_clicked(view.dismiss_all_btn)
        _drain_pending_render(view)
        manager.dismiss_activity.assert_called_with("test_game", str(rows[0]["activity_uid"]))
        assert _mounted_uids(view) == [str(rows[1]["activity_uid"])]
        assert view.dismiss_all_btn.get_sensitive()
    finally:
        view._on_destroy()


def test_empty_no_match_and_last_page_clamping_outcomes(context):
    manager, window = context
    rows = [_activity(i) for i in range(27)]
    manager.get_activity_feed.return_value = list(rows)
    manager.dismiss_activity.return_value = True

    view = module.ActivityFeedPane(window=window)
    try:
        view.reload_feed()
        _drain_pending_render(view)

        # Navigate to last page with 2 items [25, 26]; dismissing [25] keeps [26] on page 2.
        view._on_page_changed(2)
        _drain_pending_render(view)
        last_page_cards = _mounted_cards(view)
        assert [str(c.activity["activity_uid"]) for c in last_page_cards] == [
            str(rows[25]["activity_uid"]),
            str(rows[26]["activity_uid"]),
        ]
        survivor_last = last_page_cards[1]
        view._on_dismiss_single(str(rows[25]["activity_uid"]), last_page_cards[0])
        assert view._current_page == 2
        assert _mounted_cards(view) == [survivor_last]

        # Dismissing the lone item on page 2 clamps back to page 1 cleanly.
        view._on_dismiss_single(str(rows[26]["activity_uid"]), survivor_last)
        _drain_pending_render(view)
        assert view._current_page == 1
        assert len(_mounted_cards(view)) == 25
        assert not view.pager.btn_next.get_sensitive()

        # Unknown filter selection via set_filter_category safely falls back to ALL.
        view.set_filter_category("NON_EXISTENT")
        _drain_pending_render(view)
        assert view._current_filter == "ALL"

        # No-match filter state clears cards, hides pager, and displays empty state.
        view._current_filter = "NON_EXISTENT"
        view._apply_current_filter()
        assert view._filtered_items == []
        assert _mounted_cards(view) == []
        assert not view.pager.get_visible()
        assert view.stack.get_visible_child_name() == "empty"

        # Recovering to ALL and reloading empty feed updates empty/filter/button controls.
        view.set_filter_category("ALL")
        _drain_pending_render(view)
        assert view.stack.get_visible_child_name() == "feed"
        manager.get_activity_feed.return_value = []
        view.reload_feed()
        assert view.stack.get_visible_child_name() == "empty"
        assert not view.filter_container.get_visible()
        assert not view.pager.get_visible()
        assert not view.dismiss_all_btn.get_sensitive()
    finally:
        view._on_destroy()


def test_old_reload_cannot_resurrect_a_successful_dismissal(context, monkeypatch):
    manager, window = context
    rows = [_activity(i) for i in range(30)]
    manager.get_activity_feed.return_value = rows
    view = module.ActivityFeedPane(window)
    callbacks = []
    try:
        view.reload_feed()
        _drain_pending_render(view)

        def deferred(task, on_success=None, on_error=None):
            callbacks.append((task(), on_success))

        monkeypatch.setattr(module, "run_in_background", deferred)
        view.reload_feed()
        manager.dismiss_activity.return_value = True
        view._on_dismiss_single(str(rows[0]["activity_uid"]))
        callbacks[1][1](callbacks[1][0])
        callbacks[0][1](callbacks[0][0])
        _drain_pending_render(view)
        assert rows[0] not in view._raw_items
        assert _mounted_uids(view) == [str(row["activity_uid"]) for row in rows[1:26]]
    finally:
        view._on_destroy()


@pytest.mark.parametrize("failed", [False, True])
def test_unrelated_updates_during_dismissal_are_reloaded_without_losing_page(
    context, monkeypatch, failed
):
    manager, window = context
    rows = [_activity(i) for i in range(60)]
    manager.get_activity_feed.return_value = rows
    view = module.ActivityFeedPane(window)
    jobs = []
    try:
        view.reload_feed()
        _drain_pending_render(view)
        view._on_page_changed(2)
        _drain_pending_render(view)
        monkeypatch.setattr(view, "get_mapped", lambda: True)
        monkeypatch.setattr(
            module,
            "run_in_background",
            lambda task, on_success=None, on_error=None: jobs.append((task, on_success, on_error)),
        )
        uid = str(rows[28]["activity_uid"])
        view._on_dismiss_single(uid)
        view._on_feed_updated(ActivityFeedUpdated(game_id="other_game"))
        assert not view._refresh_after_dismiss
        view._on_feed_updated(ActivityFeedUpdated(game_id="test_game", dismissed_activity_uid=uid))
        assert not view._refresh_after_dismiss
        view._on_feed_updated(ActivityFeedUpdated(game_id="test_game"))
        assert len(jobs) == 1
        new_row = _activity(100)
        updated = (
            [*rows, new_row]
            if failed
            else [row for row in rows if row["activity_uid"] != uid] + [new_row]
        )
        manager.get_activity_feed.return_value = updated
        if failed:
            jobs[0][2](PermissionError("dismiss denied"))
        else:
            jobs[0][1](True)
        wait_until(lambda: len(jobs) == 2)
        jobs[1][1](jobs[1][0]())
        _drain_pending_render(view)
        assert view._raw_items == updated
        assert view._current_page == 2
        assert _mounted_uids(view) == [str(row["activity_uid"]) for row in updated[25:50]]
    finally:
        view._on_destroy()


@pytest.mark.parametrize(
    "description",
    ["Fixed a typo.", "First fix.\nSecond fix.\nThird fix.", "release " * 35],
    ids=["single-line", "multiline", "wrapped"],
)
def test_fitting_description_does_not_offer_read_more(context, description):
    apply_app_css()
    _, window = context
    card = module.ActivityFeedCard(
        dict(_activity(), description=description), window, lambda *_: None
    )
    host = Adw.Window(default_width=900, default_height=640, content=card)
    try:
        Gtk.Widget.set_visible(host, True)
        preview = card.desc_view
        scroller = card.desc_scroller
        assert preview is not None and scroller is not None
        adjustment = scroller.get_vadjustment()
        wait_until(lambda: preview.get_mapped() and adjustment.get_page_size() > 0)
        label = translate("ui.activity_feed.card.read_more")
        (button,) = [b for b in find_widgets(card, Gtk.Button) if b.get_label() == label]
        wait_until(lambda: adjustment.get_upper() <= adjustment.get_page_size())
        wait_until(lambda: not button.get_mapped() and scroller.get_can_target())
        assert not button.get_mapped()
        assert scroller.get_can_target()
    finally:
        card.cleanup()
        host.destroy()


def test_read_more_tracks_description_wrapping_after_resize(context):
    apply_app_css()
    _, window = context
    card = module.ActivityFeedCard(
        dict(_activity(), description="release " * 35), window, lambda *_: None
    )
    host = Adw.Window(default_width=900, default_height=640, content=card)
    try:
        Gtk.Widget.set_visible(host, True)
        preview = card.desc_view
        scroller = card.desc_scroller
        assert preview is not None and scroller is not None
        adjustment = scroller.get_vadjustment()
        label = translate("ui.activity_feed.card.read_more")
        (button,) = [b for b in find_widgets(card, Gtk.Button) if b.get_label() == label]
        for width, clipped in [(900, False), (400, True), (900, False)]:
            host.set_default_size(width, 640)
            wait_until(
                lambda: (
                    preview.get_mapped()
                    and adjustment.get_page_size() > 0
                    and (adjustment.get_upper() > adjustment.get_page_size()) == clipped
                    and button.get_mapped() == clipped
                    and scroller.get_can_target() != clipped
                )
            )
            assert adjustment.get_value() == adjustment.get_lower()
    finally:
        card.cleanup()
        host.destroy()


@pytest.mark.parametrize("width", [900, 400], ids=["wide", "narrow"])
def test_read_more_opens_full_description_and_covers_align_with_titles(context, width):
    apply_app_css()
    _, window = context
    last_line = "Final release note."
    row = dict(
        _activity(),
        mod_title="Test mod <A & B>",
        description="\n".join([*(f"Description line {i}" for i in range(80)), last_line]),
    )
    card = module.ActivityFeedCard(row, window, lambda *_: None)
    short_card = module.ActivityFeedCard(
        dict(_activity(2), description="Fixed a typo."), window, lambda *_: None
    )
    texture = Gdk.MemoryTexture.new(
        640,
        360,
        Gdk.MemoryFormat.R8G8B8A8,
        GLib.Bytes.new(bytes([64, 128, 192, 255]) * 640 * 360),
        640 * 4,
    )
    card.cover_picture.set_paintable(texture)
    card.cover_stack.set_visible_child_name("picture")
    host = Adw.Window(default_width=width, default_height=640)
    cards = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    cards.append(card)
    cards.append(short_card)
    host.set_content(cards)
    Gtk.Widget.set_visible(host, True)
    try:
        scroller = card.desc_scroller
        assert scroller is not None
        adj = scroller.get_vadjustment()
        label = translate("ui.activity_feed.card.read_more")
        (read_more,) = [b for b in find_widgets(card, Gtk.Button) if b.get_label() == label]
        (short_read_more,) = [
            b for b in find_widgets(short_card, Gtk.Button) if b.get_label() == label
        ]
        wait_until(
            lambda: (
                read_more.get_mapped()
                and read_more.get_width() > 0
                and adj.get_upper() > adj.get_page_size() > 0
                and short_card.get_width() > 0
            )
        )
        assert not short_read_more.get_mapped()
        assert adj.get_upper() > adj.get_page_size() > 0
        assert adj.get_value() == adj.get_lower()
        ok, preview_bounds = scroller.compute_bounds(card)
        assert ok
        picked = card.pick(
            preview_bounds.get_x() + 2, preview_bounds.get_y() + 2, Gtk.PickFlags.DEFAULT
        )
        assert picked is None or (picked is not scroller and not picked.is_ancestor(scroller))

        read_more.emit("clicked")
        dialog = host.get_visible_dialog()
        assert dialog is not None
        assert dialog.get_title() == row["mod_title"]

        def reader_has_last_line() -> bool:
            for view in find_widgets(dialog, Gtk.TextView):
                buffer = view.get_buffer()
                if last_line in buffer.get_text(
                    buffer.get_start_iter(), buffer.get_end_iter(), True
                ):
                    return True
            return False

        wait_until(reader_has_last_line)
        (reader_scroll,) = find_widgets(dialog, Gtk.ScrolledWindow)
        reader_adj = reader_scroll.get_vadjustment()
        # Libadwaita 1.5 stalls dialog close if called before the sheet child is mapped.
        wait_until(
            lambda: (
                reader_scroll.get_mapped()
                and reader_adj.get_upper() > reader_adj.get_page_size() > 0
            )
        )
        assert dialog.close()
        wait_until(lambda: host.get_visible_dialog() is None)
        ok, cover_bounds = card.cover_stack.compute_bounds(card)
        assert ok and 0 < cover_bounds.get_width() < texture.get_width()
        assert 0 < cover_bounds.get_height() < texture.get_height()
        ok, preview_bounds = scroller.compute_bounds(card)
        assert ok
        ok, read_more_bounds = read_more.compute_bounds(card)
        assert ok
        assert read_more_bounds.get_y() >= preview_bounds.get_y() + preview_bounds.get_height()
        for activity_card in (card, short_card):
            (title_label,) = [
                label
                for label in find_widgets(activity_card, Gtk.Label)
                if label.get_text() == activity_card.activity["mod_title"]
            ]
            cover_ok, cover = activity_card.cover_stack.compute_bounds(activity_card)
            title_ok, title = title_label.compute_bounds(activity_card)
            assert cover_ok and title_ok
            assert cover.get_y() == pytest.approx(title.get_y(), abs=1)
        assert (
            0
            <= cover_bounds.get_x()
            < cover_bounds.get_x() + cover_bounds.get_width()
            <= card.get_width()
        )
        assert (
            0
            <= cover_bounds.get_y()
            < cover_bounds.get_y() + cover_bounds.get_height()
            <= card.get_height()
        )
    finally:
        card.cleanup()
        short_card.cleanup()
        host.destroy()


@pytest.mark.parametrize("delayed", [False, True], ids=["before-layout", "after-layout"])
def test_changelog_link_text_is_visible_on_first_open(context, monkeypatch, delayed):
    from dunamodmanager.gui.components import rich_text_viewer

    apply_app_css()
    _, window = context
    pending = []

    def defer(task, on_success, on_error):
        pending.append((task, on_success))

    monkeypatch.setattr(rich_text_viewer, "run_in_background", defer)
    card = module.ActivityFeedCard(_activity(), window, lambda *_: None)
    host = Adw.Window(default_width=900, default_height=700, content=card)
    Gtk.Widget.set_visible(host, True)
    try:
        wait_until(lambda: card.get_mapped() and card.get_width() > 0 and card.get_height() > 0)
        description = (
            "Thanks to a contributor "
            "([url=https://example.org/profile/test]profile[/url]) for this update."
        )
        card._show_description("Release notes", description)
        dialog = host.get_visible_dialog()
        assert dialog is not None
        (reader,) = find_widgets(dialog, rich_text_viewer.RichTextContainer)
        if delayed:
            wait_until(lambda: reader.get_mapped() and reader.get_height() > 0)
        assert len(pending) == 1
        task, on_success = pending.pop()
        on_success(task())
        (view,) = find_widgets(reader, rich_text_viewer.RichTextView)
        wait_until(lambda: view.get_mapped() and view.get_width() > 0 and view.get_height() > 0)
        # Exercise the same link focus that displays the destination on opening.
        view.grab_focus()
        wait_until(lambda: reader._url_label.get_mapped())
        scroller = reader.get_child()
        adjustment = scroller.get_vadjustment()
        wait_until(lambda: adjustment.get_upper() <= adjustment.get_page_size())
        start = view.get_buffer().get_start_iter()
        wait_until(lambda: view.get_iter_location(start).height > 0)
        location = view.get_iter_location(start)
        visible = view.get_visible_rect()
        assert visible.y <= location.y < visible.y + visible.height
        assert adjustment.get_value() == adjustment.get_lower()
        assert dialog.close()
        wait_until(lambda: host.get_visible_dialog() is None)
    finally:
        card.cleanup()
        host.destroy()


def test_activity_feed_cards_and_rich_text_views_reclaimed_after_removal(context):
    """Verify removed cards release signal cycles, textures, and embedded RichTextViews."""
    import weakref

    manager, window = context
    rows = [
        dict(
            _activity(i, "UPDATE" if i % 2 == 0 else "OPTIONAL"),
            description=f"Release notes for item {i} with [b]bold[/b] and [url=https://example.invalid/{i}]link[/url].",
        )
        for i in range(30)
    ]
    manager.get_activity_feed.return_value = list(rows)
    manager.dismiss_activity.return_value = True

    view = module.ActivityFeedPane(window=window)
    try:
        view.reload_feed()
        _drain_pending_render(view)
        page1_cards = _mounted_cards(view)
        assert len(page1_cards) == 25

        texture = Gdk.MemoryTexture.new(
            4,
            4,
            Gdk.MemoryFormat.R8G8B8A8,
            GLib.Bytes.new(b"\xff" * 64),
            16,
        )
        page1_cards[0].cover_picture.set_paintable(texture)
        page1_cards[0].cover_stack.set_visible_child_name("picture")

        card_refs = [weakref.ref(c) for c in page1_cards]
        desc_refs = [weakref.ref(c.desc_view) for c in page1_cards if c.desc_view is not None]
        assert len(desc_refs) == 25

        # Calling cleanup directly on a card is idempotent and clears its cover paintable.
        target = page1_cards[0]
        target.cleanup()
        target.cleanup()
        assert target.cover_picture.get_paintable() is None
        del target
        del page1_cards

        # Switching to page 2 removes and cleans up all page 1 cards.
        view._on_page_changed(2)
        _drain_pending_render(view)
        reclaim_weakrefs(*card_refs, *desc_refs)

        assert all(ref() is None for ref in card_refs)
        assert all(ref() is None for ref in desc_refs)

        # Teardown removes and cleans up remaining page 2 cards as well.
        page2_cards = _mounted_cards(view)
        page2_refs = [weakref.ref(c) for c in page2_cards]
        page2_desc_refs = [weakref.ref(c.desc_view) for c in page2_cards if c.desc_view is not None]
        del page2_cards

        view._on_destroy()
        reclaim_weakrefs(*page2_refs, *page2_desc_refs)
        assert all(ref() is None for ref in page2_refs)
        assert all(ref() is None for ref in page2_desc_refs)
    finally:
        if not view._destroyed:
            view._on_destroy()


@pytest.mark.parametrize("already_loaded", [False, True], ids=["initial-load", "dirty-reload"])
def test_set_filter_category_applies_when_async_feed_finishes(context, monkeypatch, already_loaded):
    manager, window = context
    rows = [_activity(1, "MAIN"), _activity(2, "UPDATE")]
    view = module.ActivityFeedPane(window=window)
    try:
        if already_loaded:
            manager.get_activity_feed.return_value = rows[:1]
            view.reload_feed()
            assert view._filter_buttons["ALL"].get_active()
            assert "UPDATE" not in view._filter_buttons
            assert _mounted_uids(view) == [rows[0]["activity_uid"]]
            view._dirty = True

        manager.get_activity_feed.return_value = rows
        jobs = []
        monkeypatch.setattr(
            module,
            "run_in_background",
            lambda task, on_success=None, on_error=None: jobs.append((task, on_success)),
        )
        view.set_filter_category("UPDATE")
        assert len(jobs) == 1
        assert view._current_filter == "UPDATE"

        # A second call while loading must also preserve the requested category.
        view.set_filter_category("UPDATE")
        assert len(jobs) == 1

        task, complete = jobs[0]
        complete(task())
        _drain_pending_render(view)
        assert view._filter_buttons["UPDATE"].get_active()
        assert not view._filter_buttons["ALL"].get_active()
        assert _mounted_uids(view) == [rows[1]["activity_uid"]]
    finally:
        view._on_destroy()


def test_activity_feed_download_guards_missing_identity_and_shows_toasts(context):
    """Download handler guards identity=None and emits start/error toasts on direct downloads."""
    from dunamodmanager.core.i18n import translate

    manager, window = context
    window._subscriptions_cleaned = False
    row = _activity(1, "UPDATE")
    row["mod_title"] = "Sample Mod"
    card = module.ActivityFeedCard(row, window, lambda *_: None)

    # 1. identity is None -> no AttributeError, shows unavailable toast
    manager.get_mod_identity.return_value = None
    card._on_download_clicked(None)
    window.show_toast.assert_called_with(
        translate("ui.activity_feed.toasts.download_unavailable", title="Sample Mod")
    )

    # 2. Direct Thunderstore download -> shows start toast
    window.show_toast.reset_mock()
    manager.get_mod_identity.return_value = SimpleNamespace(
        game_domain="test_game", source=ModSourceType.THUNDERSTORE, provider_mod_id="Team/Pkg"
    )
    manager.get_mod_browser_url.return_value = "https://thunderstore.io/c/test_game/p/Team/Pkg/"
    old_ts_pref = getattr(config, "open_thunderstore_updates_in_browser", False)
    config.open_thunderstore_updates_in_browser = False
    try:
        card._on_download_clicked(None)
        manager.download_thunderstore_package.assert_called_once()
        window.show_toast.assert_called_once_with(
            translate("ui.activity_feed.toasts.download_started", title="Sample Mod")
        )

        # 3. Direct download worker error -> shows error toast
        window.show_toast.reset_mock()
        manager.download_thunderstore_package.side_effect = RuntimeError("server 503")
        card._on_download_clicked(None)
        window.show_toast.assert_called_once_with(
            translate(
                "ui.activity_feed.toasts.download_failed",
                title="Sample Mod",
                error="server 503",
            )
        )
    finally:
        config.open_thunderstore_updates_in_browser = old_ts_pref
        card.cleanup()


def test_activity_feed_dismiss_failures_emit_error_toasts(context):
    """Single-card and dismiss-all failures surface user-facing error toasts."""
    from dunamodmanager.core.i18n import translate

    manager, window = context
    window._subscriptions_cleaned = False
    rows = [_activity(1, "UPDATE"), _activity(2, "OPTIONAL")]
    manager.get_activity_feed.return_value = rows
    view = module.ActivityFeedPane(window=window)
    try:
        view.reload_feed()
        _drain_pending_render(view)

        manager.dismiss_activity.side_effect = OSError("disk locked")
        view._on_dismiss_single(rows[0]["activity_uid"])
        window.show_toast.assert_called_with(
            translate("ui.activity_feed.toasts.dismiss_failed", error="disk locked")
        )

        window.show_toast.reset_mock()
        manager.dismiss_all_activities.side_effect = RuntimeError("db busy")
        view._on_dismiss_all_clicked(view.dismiss_all_btn)
        window.show_toast.assert_called_with(
            translate("ui.activity_feed.toasts.dismiss_all_failed", error="db busy")
        )
    finally:
        view._on_destroy()
