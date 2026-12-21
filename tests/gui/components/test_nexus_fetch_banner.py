from types import SimpleNamespace
from unittest.mock import Mock

import gi
import pytest

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from dunamodmanager.core.config import config  # noqa: E402
from dunamodmanager.core.game_domain import get_game_domain  # noqa: E402
from dunamodmanager.core.i18n import translate, translate_plural  # noqa: E402
from dunamodmanager.gui import symbolic_icons as icons  # noqa: E402
from dunamodmanager.gui.downloads.fetch_banner import NexusFetchBanner  # noqa: E402
from dunamodmanager.gui.mod_details.pending_metadata import PendingMetadataLabel  # noqa: E402
from dunamodmanager.gui.mod_details.requirements_section import ModRequirementsSection  # noqa: E402
from dunamodmanager.gui.models import ModItem  # noqa: E402
from dunamodmanager.gui.preferences.behavior_page import _build_nexus_fetch_preferences  # noqa: E402
from tests.async_helpers import find_widgets, wait_until  # noqa: E402


class QueueControls:
    def __init__(self):
        self.paused = False
        self.pending = 2
        self.active = 0
        self.failed = 0
        self.dispatched = []
        self.persistence_failed = False
        self.status_override = None

    def snapshot(self):
        if self.status_override is not None:
            status = self.status_override
        elif self.persistence_failed:
            status = "persistence"
        elif self.active:
            status = "fetching"
        elif self.paused:
            status = "paused"
        elif self.failed:
            status = "failed"
        elif self.pending:
            status = "collecting"
        else:
            status = "idle"
        return SimpleNamespace(
            pending=self.pending,
            active=self.active,
            failed=self.failed,
            completed=0,
            paused=self.paused,
            remaining_seconds=42,
            status=status,
        )

    def pause(self):
        self.paused = True

    def resume(self):
        self.paused = False

    def fetch_now(self):
        self.dispatched.append(self.pending)
        self.pending = 0

    def retry_failed(self):
        if self.persistence_failed:
            self.persistence_failed = False
            self.failed = 0
            return
        self.pending += self.failed
        self.failed = 0


@pytest.fixture
def queue_banner(monkeypatch):
    def dispatch(task, on_success=None, on_error=None):
        try:
            result = task()
        except Exception as error:
            if on_error is None:
                raise
            on_error(error)
        else:
            if on_success:
                on_success(result)

    monkeypatch.setattr("dunamodmanager.gui.downloads.fetch_banner.run_in_background", dispatch)
    queue = QueueControls()
    banner = NexusFetchBanner(lambda: queue)
    banner.refresh()
    yield queue, banner
    banner.run_dispose()


def test_manual_dispatch_keeps_timer_paused_and_accepts_later_work(queue_banner):
    queue, banner = queue_banner
    banner.pause_button.emit("clicked")
    assert queue.paused
    banner.fetch_button.emit("clicked")
    assert queue.dispatched == [2]
    assert queue.paused
    assert banner.get_visible()
    assert not banner.fetch_button.get_sensitive()
    queue.pending = 3
    banner.refresh()
    banner.fetch_button.emit("clicked")
    assert queue.dispatched == [2, 3]
    assert queue.paused
    banner.pause_button.emit("clicked")
    assert not queue.paused
    assert not banner.get_visible()


def test_retry_keeps_successes_and_updates_available_manual_work(queue_banner):
    queue, banner = queue_banner
    queue.pending = 0
    queue.failed = 1
    banner.refresh()
    assert banner.retry_button.get_visible()
    banner.retry_button.emit("clicked")
    assert queue.failed == 0
    assert queue.pending == 1
    assert not banner.retry_button.get_visible()
    assert banner.fetch_button.get_sensitive()


def test_persistence_warning_retry_keeps_pending_collection_and_pause(queue_banner):
    queue, banner = queue_banner
    queue.paused = True
    queue.active = 2
    queue.persistence_failed = True
    queue.failed = 1
    banner.refresh()
    assert translate("ui.downloads.fetch_queue.persistence_failed") in banner.label.get_text()
    assert translate_plural("ui.downloads.fetch_queue.failed", 1) in banner.label.get_text()
    assert (
        translate_plural("ui.downloads.fetch_queue.fetching", 2, completed=0)
        in banner.label.get_text()
    )
    assert banner.retry_button.get_visible()
    banner.retry_button.emit("clicked")
    assert not queue.persistence_failed
    assert queue.pending == 2
    assert queue.paused
    assert not banner.retry_button.get_visible()
    assert translate("ui.downloads.fetch_queue.persistence_failed") not in banner.label.get_text()


def test_failed_action_persists_across_refresh_and_clears_on_success(queue_banner, monkeypatch):
    queue, banner = queue_banner
    queue.paused = True
    original_fetch_now = queue.fetch_now

    def fail():
        raise OSError(28, "state write failed")

    monkeypatch.setattr(queue, "fetch_now", fail)
    banner.refresh()
    banner.fetch_button.emit("clicked")
    assert queue.pending == 2
    assert queue.paused
    assert banner.fetch_button.get_sensitive()
    assert banner.get_visible()
    assert translate("ui.downloads.fetch_queue.action_failed") in banner.label.get_text()

    # Periodic 1s refresh ticks must not overwrite the transient action error
    banner.refresh()
    assert translate("ui.downloads.fetch_queue.action_failed") in banner.label.get_text()

    # Next successful action clears the transient error
    monkeypatch.setattr(queue, "fetch_now", original_fetch_now)
    banner.fetch_button.emit("clicked")
    assert translate("ui.downloads.fetch_queue.action_failed") not in banner.label.get_text()


def test_idle_error_banner_has_no_leading_newline(queue_banner):
    queue, banner = queue_banner
    queue.pending = 0
    queue.active = 0
    queue.paused = False
    queue.failed = 2
    banner.refresh()
    text = banner.label.get_text()
    assert not text.startswith("\n")
    assert text == translate_plural("ui.downloads.fetch_queue.failed", 2)
    assert banner.retry_button.get_visible()
    assert not banner.timer_pill.get_visible()


def test_banner_header_timer_pill_and_status_icons(queue_banner):
    queue, banner = queue_banner
    assert banner.timer_pill.get_visible()
    assert banner.timer_label.get_text() == "00:42"
    assert banner.status_icon.get_icon_name() == icons.PENDING
    assert "flat" in banner.fetch_button.get_css_classes()
    assert "flat" in banner.pause_button.get_css_classes()
    assert banner.fetch_button.get_tooltip_text() == translate("ui.downloads.fetch_queue.fetch_now")
    assert banner.fetch_button.get_sensitive()

    queue.paused = True
    banner.refresh()
    assert banner.timer_pill.get_visible()
    assert banner.timer_label.get_text() == translate(
        "ui.downloads.fetch_queue.timer_paused", remaining="00:42"
    )
    assert banner.status_icon.get_icon_name() == icons.PAUSE
    assert translate("ui.downloads.fetch_queue.resume_timer") in (
        banner.pause_button.get_tooltip_text() or ""
    )

    queue.paused = False
    queue.pending = 0
    queue.active = 1
    banner.refresh()
    assert not banner.timer_pill.get_visible()
    assert banner.status_icon.get_icon_name() == icons.REFRESH
    assert not banner.fetch_button.get_sensitive()

    queue.active = 0
    queue.failed = 1
    queue.status_override = "auth"
    banner.refresh()
    assert banner.status_icon.get_icon_name() == icons.ERROR
    assert banner.account_button.get_visible()

    queue.status_override = "cooldown"
    banner.refresh()
    assert banner.status_icon.get_icon_name() == icons.WARNING
    assert not banner.account_button.get_visible()


def test_destroyed_and_closed_banner_rejects_late_refresh_and_controls(queue_banner):
    queue, banner = queue_banner
    banner.close()
    banner.fetch_button.emit("clicked")
    banner.refresh()
    assert queue.dispatched == []
    banner.run_dispose()
    banner.fetch_button.emit("clicked")
    banner.refresh()
    assert queue.dispatched == []


def test_preferences_changes_save_and_reconfigure_in_worker(monkeypatch):
    monkeypatch.setattr(config, "nexus_download_fetch_queue_enabled", False)
    monkeypatch.setattr(config, "nexus_download_fetch_window_seconds", 90)
    monkeypatch.setattr(config, "nexus_download_fetch_start_paused", False)
    work = []

    def capture(task, on_error=None, **_kwargs):
        work.append((task, on_error))

    monkeypatch.setattr(
        "dunamodmanager.gui.preferences.behavior_page.run_in_background",
        capture,
    )
    save = Mock()
    monkeypatch.setattr(config, "save_settings", save)
    manager = SimpleNamespace(configure_nexus_fetch_queue=Mock())
    toasts = []
    win = SimpleNamespace(manager=manager, _closed=False, add_toast=toasts.append)
    page = Adw.PreferencesPage()
    _build_nexus_fetch_preferences(win, page)
    enabled, paused = find_widgets(page, Adw.SwitchRow)
    (window,) = find_widgets(page, Gtk.SpinButton)
    try:
        assert not window.get_sensitive()
        enabled.set_active(True)
        paused.set_active(True)
        # Toggling switches must not truncate non-minute window values
        assert config.nexus_download_fetch_window_seconds == 90
        window.set_value(2)
        assert config.nexus_download_fetch_queue_enabled
        assert config.nexus_download_fetch_window_seconds == 120
        assert config.nexus_download_fetch_start_paused
        save.assert_not_called()
        manager.configure_nexus_fetch_queue.assert_not_called()
        for task, _on_error in work:
            task()
        assert save.call_count == 3
        assert manager.configure_nexus_fetch_queue.call_count == 3

        # Failure reverts config/UI state when window is still open
        work.clear()
        paused.set_active(False)
        assert config.nexus_download_fetch_start_paused is False
        _task, on_error = work[-1]
        on_error(OSError("disk full"))
        assert config.nexus_download_fetch_start_paused is True
        assert paused.get_active() is True
        assert len(toasts) == 1

        # Closed window suppresses failure toast
        work.clear()
        paused.set_active(False)
        win._closed = True
        _task, on_error = work[-1]
        on_error(OSError("disk full"))
        assert len(toasts) == 1
    finally:
        page.run_dispose()


def test_pending_requirements_do_not_present_cached_empty_result_as_ready():
    pending = {"requirements"}
    queue = SimpleNamespace(portions=lambda game, uid: frozenset(pending))
    manager = SimpleNamespace(nexus_fetch_queue=queue)
    item = ModItem(
        mod_uid="9a653256-f6c6-5c63-9647-72b7099158b5",
        source="nexus",
        provider_mod_id="101",
        title="Sample Mod",
    )
    counts = []
    section = ModRequirementsSection(
        manager=manager,
        get_current_item=lambda: item,
        get_root_window=lambda: None,
        on_reqs_updated=counts.append,
    )
    try:
        section.populate_requirements(([], []), item, "test_game", True)
        (header,) = [
            row
            for row in find_widgets(section, Adw.ActionRow)
            if row.get_title() == translate("ui.mod_details.requirements_header")
        ]
        assert counts[-1] == 0
        assert header.get_subtitle() == translate("ui.downloads.fetch_queue.requirements_pending")
        pending.clear()
        section.populate_requirements(([], []), item, "test_game", True)
        assert header.get_subtitle() == translate("ui.mod_details.status_no_reqs")
        assert section.reqs_total == 0
    finally:
        section.cleanup()
        section.run_dispose()


def test_metadata_indicator_follows_pending_work_and_unbinding():
    pending = {("test_game", "mod_uid"): {"metadata", "requirements"}}
    queue = SimpleNamespace(portions=lambda game, uid: pending.get((game, uid), frozenset()))
    owner = Gtk.Box()
    label = PendingMetadataLabel(lambda: queue, owner)
    try:
        label.bind_item("test_game", "mod_uid")
        assert label.get_visible()
        pending[("test_game", "mod_uid")].remove("metadata")
        label.refresh()
        assert not label.get_visible()
        assert "requirements" in queue.portions("test_game", "mod_uid")
        pending[("test_game", "mod_uid")].add("metadata")
        label.bind_item("test_game", "mod_uid")
        assert label.get_visible()
        label.bind_item("test_game", None)
        assert not label.get_visible()
        label.close()
        label.bind_item("test_game", "mod_uid")
        assert not label.get_visible()
    finally:
        label.close()
        label.run_dispose()


def test_hidden_metadata_indicator_observes_new_work_without_rebinding(monkeypatch):
    callbacks = {}
    next_source = 1000000
    original_remove = GLib.source_remove

    def add_timer(_seconds, callback):
        nonlocal next_source
        next_source += 1
        callbacks[next_source] = callback
        return next_source

    def remove_timer(source):
        if source in callbacks:
            callbacks.pop(source)
            return True
        return original_remove(source)

    monkeypatch.setattr(GLib, "timeout_add_seconds", add_timer)
    monkeypatch.setattr(GLib, "source_remove", remove_timer)
    pending = set()
    queue = SimpleNamespace(portions=lambda *_args: pending)
    owner = Gtk.Box()
    label = PendingMetadataLabel(lambda: queue, owner)
    owner.append(label)
    window = Gtk.Window()
    window.set_default_size(400, 200)
    window.set_child(owner)
    try:
        label.bind_item("test_game", "mod_uid")
        Gtk.Widget.set_visible(window, True)
        wait_until(owner.get_mapped)
        assert not label.get_visible()
        pending.add("metadata")
        for callback in list(callbacks.values()):
            callback()
        assert label.get_visible()
        pending.clear()
        for callback in list(callbacks.values()):
            callback()
        assert not label.get_visible()
        pending.add("metadata")
        for callback in list(callbacks.values()):
            callback()
        assert label.get_visible()
        Gtk.Widget.set_visible(window, False)
        wait_until(lambda: not owner.get_mapped())
        assert not callbacks
        label.close()
        pending.clear()
        label.refresh()
        assert label.get_visible()
    finally:
        label.close()
        window.destroy()


def test_unnormalized_game_id_normalized_for_pending_indicators():
    mod_uid = "9a653256-f6c6-5c63-9647-72b7099158b5"
    normalized = get_game_domain("Sample Game")
    pending = {(normalized, mod_uid): {"metadata", "requirements"}}
    queue = SimpleNamespace(portions=lambda game, uid: pending.get((game, uid), frozenset()))
    manager = SimpleNamespace(nexus_fetch_queue=queue)
    item = ModItem(
        mod_uid=mod_uid,
        source="nexus",
        provider_mod_id="101",
        title="Sample Mod",
    )
    owner = Gtk.Box()
    label = PendingMetadataLabel(lambda: queue, owner)
    section = ModRequirementsSection(
        manager=manager,
        get_current_item=lambda: item,
        get_root_window=lambda: None,
    )
    try:
        label.bind_item("Sample Game", mod_uid)
        assert label.get_visible()
        section.populate_requirements(([], []), item, "Sample Game", True)
        (header,) = [
            row
            for row in find_widgets(section, Adw.ActionRow)
            if row.get_title() == translate("ui.mod_details.requirements_header")
        ]
        assert header.get_subtitle() == translate("ui.downloads.fetch_queue.requirements_pending")
    finally:
        label.close()
        label.run_dispose()
        section.cleanup()
        section.run_dispose()


def test_manual_requirements_sync_preserves_transient_subtitles_and_timer_lifecycle(monkeypatch):
    monkeypatch.setattr(config, "get_active_game_id", lambda: "test_game")
    deferred = []
    monkeypatch.setattr(
        "dunamodmanager.gui.mod_details.requirements_section.run_in_background",
        lambda task, on_success=None, on_error=None: deferred.append((task, on_success, on_error)),
    )
    queue = SimpleNamespace(portions=lambda _game, _uid: frozenset())
    manager = SimpleNamespace(nexus_fetch_queue=queue)
    item = ModItem(
        mod_uid="9a653256-f6c6-5c63-9647-72b7099158b5",
        source="nexus",
        provider_mod_id="101",
        title="Sample Mod",
    )
    section = ModRequirementsSection(
        manager=manager,
        get_current_item=lambda: item,
        get_root_window=lambda: None,
    )
    window = Gtk.Window()
    window.set_child(section)
    try:
        Gtk.Widget.set_visible(window, True)
        wait_until(section.get_mapped)
        assert section._pending_timer_id > 0

        section.populate_requirements(([{"req_mod_uid": "dep-1"}], []), item, "test_game", True)
        (header,) = [
            row
            for row in find_widgets(section, Adw.ActionRow)
            if row.get_title() == translate("ui.mod_details.requirements_header")
        ]
        assert header.get_subtitle() == translate("ui.mod_details.reqs_summary", mods=1, dlcs=0)

        section._on_sync_requirements_clicked(section.btn_sync)
        assert header.get_subtitle() == translate("ui.mod_details.status_fetching")
        assert section._refresh_pending_status() is True
        assert header.get_subtitle() == translate("ui.mod_details.status_fetching")

        _task, _on_success, on_error = deferred.pop()
        on_error(RuntimeError("network error"))
        assert header.get_subtitle() == translate("ui.mod_details.status_not_fetched")
        assert section._refresh_pending_status() is True
        assert header.get_subtitle() == translate("ui.mod_details.status_not_fetched")

        Gtk.Widget.set_visible(window, False)
        wait_until(lambda: not section.get_mapped())
        assert section._pending_timer_id == 0
    finally:
        section.cleanup()
        assert not section._signal_connections
        window.destroy()
