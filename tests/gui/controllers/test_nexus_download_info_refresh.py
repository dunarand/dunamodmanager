"""Late information updates refresh published mod presentation in place."""

from types import SimpleNamespace
from unittest.mock import Mock

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gio", "2.0")
from gi.repository import Adw, Gio, Gtk  # noqa: E402

from dunamodmanager.core.config import config  # noqa: E402
from dunamodmanager.core.events import NexusDownloadInfoUpdated, event_bus  # noqa: E402
from dunamodmanager.core.i18n import translate  # noqa: E402
from dunamodmanager.gui.controllers.mod_sync import ModSyncController  # noqa: E402
from dunamodmanager.gui.main_window import MainWindow  # noqa: E402
from dunamodmanager.gui.mod_details.pending_metadata import PendingMetadataLabel  # noqa: E402
from dunamodmanager.gui.mod_details.requirements_section import ModRequirementsSection  # noqa: E402
from dunamodmanager.gui.models import ModItem  # noqa: E402
from tests.async_helpers import find_widgets, run_in_background_sync, wait_until  # noqa: E402


@pytest.mark.parametrize(
    "event_kind", ["metadata", "foreign-game", "requirements", "closed", "switched"]
)
def test_late_download_information_updates_published_item_in_place(
    monkeypatch, test_plugin, event_kind
):
    monkeypatch.setattr(config, "get_active_game_id", lambda: test_plugin.game_id)
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.mod_sync.run_in_background", run_in_background_sync
    )
    uid = "3f0f9d8b-690c-5e9e-a009-1eb023b6169c"
    record = {
        "mod_uid": uid,
        "source": "nexus",
        "provider_mod_id": "101",
        "title": "Provisional archive",
        "author": "",
        "categories": "",
        "active_file_name": "sample.zip",
        "files": [{"file_name": "sample.zip", "status": "Downloaded"}],
    }
    manager = SimpleNamespace(get_local_mods=Mock(return_value=[record]))
    refreshed = []
    window = SimpleNamespace(
        manager=manager,
        current_game="other_game" if event_kind == "switched" else test_plugin.game_id,
        viewed_profile_id=None,
        profile_draft_session=None,
        list_store=Gio.ListStore.new(ModItem),
        _subscriptions_cleaned=False,
        _refresh_item_inplace=lambda item: refreshed.append((item.title, item.author)),
    )
    controller = ModSyncController(window)
    window.reload_mod_item = controller.reload_mod_item
    controller.reload_mod_item(uid)
    item = window.list_store.get_item(0)
    assert item.title == "Provisional archive"
    record.update(title="Fetched mod", author="Sample author", categories="Sample category")
    manager.get_local_mods.reset_mock()
    window._subscriptions_cleaned = event_kind == "closed"
    event = NexusDownloadInfoUpdated(
        "other_game" if event_kind == "foreign-game" else test_plugin.domain_name,
        uid,
        metadata=event_kind != "requirements",
        requirements=True,
    )
    delivered = []

    def receive(payload):
        MainWindow._on_nexus_download_info_updated(window, payload)
        delivered.append(payload)

    unsubscribe = event_bus.subscribe(NexusDownloadInfoUpdated, receive, dispatch_to_ui=True)
    try:
        event_bus.publish(event)
        wait_until(lambda: delivered == [event])
        assert window.list_store.get_n_items() == 1
        assert window.list_store.get_item(0) is item
        if event_kind == "metadata":
            assert item.title == "Fetched mod"
            assert item.author == "Sample author"
            assert item.categories == "Sample category"
            assert refreshed == [("Fetched mod", "Sample author")]
            manager.get_local_mods.assert_called_once_with(
                test_plugin.game_id, mod_uids=[uid], profile_id=None, draft_states=None
            )
        else:
            assert item.title == "Provisional archive"
            assert item.author == ""
            assert not refreshed
            manager.get_local_mods.assert_not_called()
    finally:
        unsubscribe()
        controller.cleanup()


def test_pending_indicators_normalize_game_domain_and_clear_on_info_update(test_plugin):
    uid = "3f0f9d8b-690c-5e9e-a009-1eb023b6169c"
    pending = {(test_plugin.domain_name, uid): {"metadata", "requirements"}}
    queue = SimpleNamespace(
        portions=lambda game, mod_uid: pending.get((game, mod_uid), frozenset())
    )
    manager = SimpleNamespace(nexus_fetch_queue=queue)
    item = ModItem(
        mod_uid=uid,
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
        label.bind_item(test_plugin.game_id, uid)
        section.populate_requirements(([], []), item, test_plugin.game_id, True)
        (header,) = [
            row
            for row in find_widgets(section, Adw.ActionRow)
            if row.get_title() == translate("ui.mod_details.requirements_header")
        ]
        assert label.get_visible()
        assert header.get_subtitle() == translate("ui.downloads.fetch_queue.requirements_pending")
        pending.clear()
        label.refresh()
        assert not label.get_visible()
        section._refresh_pending_status()
        assert header.get_subtitle() == translate("ui.mod_details.status_no_reqs")
    finally:
        label.close()
        label.run_dispose()
        section.cleanup()
        section.run_dispose()
