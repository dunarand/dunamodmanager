"""Collection deadlines, manual control and independently persisted Nexus results."""

import errno
import json
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from dunamodmanager.core.api.transport import RateLimitError
from dunamodmanager.core.events import GamePluginsChanged, NexusCredentialsChanged, event_bus
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models import ModSourceType, ProviderModReference
from dunamodmanager.core.services.dependency import DependencyService
from dunamodmanager.core.services.nexus_download_fetch import NexusDownloadFetchQueue
from dunamodmanager.core.state import StateManager
from tests.unit.core.api.test_mod_metadata_batch import rest_metadata


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def test_interrupted_collection_restores_portions_and_policies_for_same_mod(
    queue_factory, tmp_path
):
    state = StateManager(tmp_path / "runtime")
    queue = queue_factory(state=state)
    uid = begin(queue, req=False)
    assert queue.wait_idle()
    assert queue.close()
    journal = state.get_runtime_section("nexus_download_fetch_queue")
    duplicate = dict(journal["intents"][0], portions=["requirements"], policies=["download"])
    journal["intents"].append(duplicate)
    state.save_runtime_section("nexus_download_fetch_queue", journal)
    restored = queue_factory(state=StateManager(state.state_dir))
    restored.configure()
    assert restored.portions("test_game", uid) == {"metadata", "requirements"}
    restored.fetch_now()
    assert restored.wait_idle()
    assert restored.manager.db.has_mod_requirements_synced("test_game", uid)


def requirements(mid):
    return {
        "game_id": "42",
        "mod_id": mid,
        "mod_name": f"Test Mod {mid}",
        "nexus_requirements": [],
        "dlc_requirements": [],
        "mods_requiring_this_mod": [],
    }


def combined(_game, ids, **kwargs):
    return {
        mid: {
            **({"metadata": rest_metadata(mid)} if mid in kwargs["metadata_ids"] else {}),
            **({"requirements": requirements(mid)} if mid in kwargs["requirement_ids"] else {}),
        }
        for mid in ids
    }


@pytest.fixture
def queue_factory(isolated_db):
    queues = []

    def create(*, paused=True, clock=None, state=None):
        cfg = SimpleNamespace(
            nexus_download_fetch_window_seconds=60,
            nexus_download_fetch_start_paused=paused,
            nexus_download_fetch_queue_enabled=True,
            auto_fetch_requirements_on_download=True,
            refetch_requirements_on_update=False,
            auto_tag_adult_content=False,
        )
        api = SimpleNamespace(
            get_mod_download_info_batch=Mock(side_effect=combined),
            get_mod_metadata_batch=Mock(return_value={}),
            get_mod_requirements_batch=Mock(return_value={}),
            get_mod=Mock(side_effect=lambda _game, mid: rest_metadata(str(mid))),
            get_mod_requirements=Mock(
                side_effect=lambda _game, mid, allow_v3_fallback=True: requirements(str(mid))
            ),
            resolve_numeric_game_id=Mock(return_value="42"),
            record_action=Mock(),
        )
        manager = SimpleNamespace(
            db=isolated_db,
            config=cfg,
            nexus_client=api,
            dependency_service=DependencyService(isolated_db, api=api),
        )
        queue = NexusDownloadFetchQueue(manager, clock=clock or Clock(), state=state)
        queues.append(queue)
        return queue

    yield create
    for queue in queues:
        queue.close()


def begin(
    queue,
    mid="101",
    file_id="1",
    *,
    game="test_game",
    metadata=True,
    req=True,
    interest_id=None,
):
    db = queue.manager.db
    identity = db.identities.get_or_create(ProviderModReference(game, ModSourceType.NEXUS, mid))
    db.save_categories(game, [{"category_id": 7, "name": "Test category"}])
    queue.begin(
        game,
        identity.mod_uid,
        file_id,
        metadata=metadata,
        requirements=req,
        interest_id=interest_id,
    )
    return identity.mod_uid


def test_new_information_resets_window_but_duplicate_interest_does_not(queue_factory):
    clock = Clock()
    queue = queue_factory(paused=False, clock=clock)
    begin(queue)
    assert queue.wait_idle()
    clock.advance(20)
    assert queue.snapshot().remaining_seconds == 40
    begin(queue, file_id="2")
    assert queue.snapshot().pending == 1
    assert queue.snapshot().remaining_seconds == 40
    begin(queue, "102")
    assert queue.snapshot().remaining_seconds == 60
    assert queue.snapshot().pending == 2
    queue.manager.nexus_client.get_mod_download_info_batch.assert_not_called()


def test_pause_holds_full_batches_indefinitely_and_resume_uses_remaining_time(queue_factory):
    clock = Clock()
    queue = queue_factory(paused=False, clock=clock)
    begin(queue)
    clock.advance(20)
    queue.pause()
    clock.advance(100_000)
    assert not queue.dispatch_due()
    assert queue.snapshot().remaining_seconds == 40
    for mid in range(102, 110):
        begin(queue, str(mid))
    assert queue.snapshot().pending == 9
    assert queue.snapshot().remaining_seconds == 60
    queue.manager.nexus_client.get_mod_download_info_batch.assert_not_called()
    queue.resume()
    assert queue.wait_idle()
    clock.advance(59)
    assert not queue.dispatch_due()
    clock.advance(1)
    assert queue.dispatch_due()
    assert queue.wait_idle()
    assert queue.snapshot().failed == 0
    assert queue.snapshot().pending == 0
    assert queue.manager.nexus_client.get_mod_download_info_batch.call_count == 3


def test_manual_fetch_preserves_pause_and_later_arrivals_remain_held(queue_factory):
    queue = queue_factory()
    uid = begin(queue)
    assert queue.fetch_now()
    assert not queue.fetch_now()
    assert queue.wait_idle()
    assert queue.snapshot().paused
    assert queue.snapshot().failed == 0
    assert not queue.portions("test_game", uid)
    assert queue.manager.db.has_mod_requirements_synced("test_game", uid)
    begin(queue, "102")
    assert queue.snapshot().paused and queue.snapshot().pending == 1
    assert not queue.dispatch_due()
    assert queue.manager.nexus_client.get_mod_download_info_batch.call_count == 1


def test_new_arrivals_during_active_snapshot_do_not_join_sent_request(queue_factory):
    queue = queue_factory()
    entered, release = Event(), Event()

    def blocked(game, ids, **kwargs):
        entered.set()
        assert release.wait(5)
        return combined(game, ids, **kwargs)

    queue.manager.nexus_client.get_mod_download_info_batch.side_effect = blocked
    uid = begin(queue)
    queue.fetch_now()
    try:
        assert entered.wait(5)
        begin(queue, file_id="2")
        later = begin(queue, "102")
        assert queue.snapshot().active == 1
        assert queue.snapshot().pending == 1
        assert queue.portions("test_game", later) == {"metadata", "requirements"}
    finally:
        release.set()
    assert queue.wait_idle()
    assert queue.manager.db.has_mod_requirements_synced("test_game", uid)
    assert not queue.manager.db.has_mod_requirements_synced("test_game", later)
    assert queue.snapshot().paused
    assert queue.manager.nexus_client.get_mod_download_info_batch.call_count == 1


def test_cancellation_keeps_shared_interest_until_last_download_is_removed(queue_factory):
    queue = queue_factory()
    uid = begin(queue)
    begin(queue, file_id="2")
    queue.remove_interest("test_game", uid, "1")
    assert queue.snapshot().pending == 1
    queue.remove_interest("test_game", uid, "2")
    assert queue.snapshot().pending == 0
    assert not queue.portions("test_game", uid)
    assert not queue.fetch_now()
    queue.manager.nexus_client.get_mod_download_info_batch.assert_not_called()
    assert queue.manager.db.get_mod_metadata("test_game", uid) is None


def test_cancellation_during_request_does_not_publish_metadata(queue_factory):
    queue = queue_factory()
    entered, release = Event(), Event()

    def blocked(game, ids, **kwargs):
        entered.set()
        assert release.wait(5)
        return combined(game, ids, **kwargs)

    queue.manager.nexus_client.get_mod_download_info_batch.side_effect = blocked
    uid = begin(queue)
    queue.fetch_now()
    try:
        assert entered.wait(5)
        queue.remove_interest("test_game", uid, "1")
    finally:
        release.set()
    assert queue.wait_idle()
    assert queue.manager.db.get_mod_metadata("test_game", uid) is None
    assert not queue.manager.db.has_mod_requirements_synced("test_game", uid)


def test_partial_response_repairs_only_missing_portion(queue_factory):
    queue = queue_factory()
    api = queue.manager.nexus_client
    api.get_mod_download_info_batch.return_value = {"101": {"metadata": rest_metadata("101")}}
    api.get_mod_download_info_batch.side_effect = None
    api.get_mod_requirements_batch.return_value = {"101": requirements("101")}
    uid = begin(queue)
    queue.fetch_now()
    assert queue.wait_idle()
    assert queue.snapshot().failed == 0
    assert queue.manager.db.get_mod_metadata("test_game", uid)["version"] == "2.0"
    assert queue.manager.db.has_mod_requirements_synced("test_game", uid)
    api.get_mod_download_info_batch.assert_called_once()
    api.get_mod_requirements_batch.assert_called_once()
    api.get_mod_metadata_batch.assert_not_called()
    api.get_mod.assert_not_called()
    api.get_mod_requirements.assert_not_called()


@pytest.mark.parametrize("error", [requests.ConnectionError("Lost"), RateLimitError("Wait")])
def test_operational_failure_saves_good_portion_without_network_repair(queue_factory, error):
    queue = queue_factory()
    api = queue.manager.nexus_client
    api.get_mod_download_info_batch.side_effect = lambda *_args, **_kwargs: {
        "101": {"metadata": rest_metadata("101"), "errors": {"requirements": error}}
    }
    uid = begin(queue)
    queue.fetch_now()
    assert queue.wait_idle()
    assert queue.snapshot().failed == 1
    assert queue.snapshot().status == (
        "cooldown" if isinstance(error, RateLimitError) else "failed"
    )
    assert queue.portions("test_game", uid) == {"requirements"}
    assert queue.manager.db.get_mod_metadata("test_game", uid)["version"] == "2.0"
    api.get_mod_requirements_batch.assert_not_called()
    api.get_mod_requirements.assert_not_called()


def test_user_edits_during_wait_survive_remote_information(queue_factory):
    queue = queue_factory()
    db = queue.manager.db
    identity = db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "101")
    )
    old = dict(rest_metadata("101"), name="Original", version="1.0", contains_adult_content=False)
    db.save_mod_metadata("test_game", identity.mod_uid, old)
    uid = begin(queue)
    db.save_mod_metadata("test_game", uid, dict(old, name="My title", contains_adult_content=True))
    queue.fetch_now()
    assert queue.wait_idle()
    current = db.get_mod_metadata("test_game", uid)
    assert current["name"] == "My title"
    assert current["contains_adult_content"]
    assert current["version"] == "2.0"


@pytest.mark.parametrize("error_number", [errno.ENOSPC, errno.EACCES])
def test_local_write_failure_retries_cached_result_without_refetch(
    queue_factory, monkeypatch, error_number
):
    queue = queue_factory()
    uid = begin(queue, req=False)
    original = queue.manager.db.save_mod_metadata
    monkeypatch.setattr(
        queue.manager.db,
        "save_mod_metadata",
        Mock(side_effect=OSError(error_number, "Write failed")),
    )
    queue.fetch_now()
    assert queue.wait_idle()
    assert queue.snapshot().failed == 1
    assert queue.manager.db.get_mod_metadata("test_game", uid) is None
    monkeypatch.setattr(queue.manager.db, "save_mod_metadata", original)
    queue.retry_failed()
    assert queue.wait_idle()
    assert queue.snapshot().failed == 0
    assert queue.manager.db.get_mod_metadata("test_game", uid)["version"] == "2.0"
    assert queue.manager.nexus_client.get_mod_download_info_batch.call_count == 1
    assert queue.snapshot().paused


@pytest.mark.parametrize("refetch_updates", [False, True])
def test_window_change_and_policy_change_do_not_resume_paused_collection(
    queue_factory, refetch_updates
):
    queue = queue_factory()
    uid = begin(queue)
    queue.manager.config.nexus_download_fetch_window_seconds = 120
    queue.manager.config.auto_fetch_requirements_on_download = False
    queue.manager.config.refetch_requirements_on_update = refetch_updates
    queue.configure()
    assert queue.snapshot().paused
    assert queue.snapshot().remaining_seconds == 120
    assert queue.portions("test_game", uid) == {"metadata"}
    queue.fetch_now()
    assert queue.wait_idle()
    assert not queue.manager.db.has_mod_requirements_synced("test_game", uid)
    assert queue.manager.db.get_mod_metadata("test_game", uid)["version"] == "2.0"


def test_game_removal_invalidates_only_its_pending_information(queue_factory):
    queue = queue_factory()
    removed = begin(queue)
    retained = begin(queue, game="other_test_game")
    event_bus.publish(GamePluginsChanged(domain_name="test_game", removed=True))
    assert not queue.portions("test_game", removed)
    assert queue.portions("other_test_game", retained)
    queue.fetch_now()
    assert queue.wait_idle()
    assert queue.manager.db.get_mod_metadata("test_game", removed) is None
    assert queue.manager.db.has_mod_requirements_synced("other_test_game", retained)


def test_paused_collection_survives_restart_without_dispatch(queue_factory, tmp_path):
    state = StateManager(tmp_path / "runtime")
    first = queue_factory(state=state)
    uid = begin(first)
    assert first.wait_idle()
    assert first.close()
    restored = queue_factory(state=StateManager(tmp_path / "runtime"), paused=False)
    assert restored.snapshot().paused
    assert restored.snapshot().pending == 1
    assert restored.portions("test_game", uid) == {"metadata", "requirements"}
    assert not restored.dispatch_due()
    restored.manager.nexus_client.get_mod_download_info_batch.assert_not_called()
    restored.fetch_now()
    assert restored.wait_idle()
    assert restored.manager.db.has_mod_requirements_synced("test_game", uid)


def test_saved_countdown_excludes_application_downtime(queue_factory, tmp_path):
    clock = Clock()
    first = queue_factory(state=StateManager(tmp_path / "runtime"), paused=False, clock=clock)
    begin(first)
    clock.advance(20)
    assert first.close()
    clock.advance(5000)
    restored = queue_factory(state=StateManager(tmp_path / "runtime"), clock=clock)
    assert not restored.snapshot().paused
    assert restored.snapshot().remaining_seconds == 40
    assert not restored.dispatch_due()
    restored.pause()


@pytest.mark.parametrize(
    "mutation", [{"version": 2}, {"remaining": float("inf")}, {"paused": "yes"}]
)
def test_invalid_journal_is_rejected_without_dispatch(queue_factory, tmp_path, mutation):
    state_dir = tmp_path / "runtime"
    state = StateManager(state_dir)
    payload = {
        "nexus_download_fetch_queue": {
            "version": 1,
            "paused": True,
            "remaining": 60,
            "intents": [],
            **mutation,
        }
    }
    state.state_path.parent.mkdir(parents=True, exist_ok=True)
    state.state_path.write_text(json.dumps(payload, allow_nan=True), encoding="utf-8")
    reloaded = StateManager(state_dir)
    with pytest.raises(ValueError):
        queue_factory(state=reloaded)


def test_changed_credentials_reject_inflight_result_until_explicit_retry(queue_factory):
    queue = queue_factory()
    entered, release = Event(), Event()

    def blocked(game, ids, **kwargs):
        entered.set()
        assert release.wait(5)
        return combined(game, ids, **kwargs)

    api = queue.manager.nexus_client
    api.get_mod_download_info_batch.side_effect = blocked
    uid = begin(queue)
    queue.fetch_now()
    try:
        assert entered.wait(5)
        event_bus.publish(NexusCredentialsChanged())
    finally:
        release.set()
    assert queue.wait_idle()
    assert queue.snapshot().status == "auth"
    assert queue.manager.db.get_mod_metadata("test_game", uid) is None
    api.get_mod_download_info_batch.side_effect = combined
    queue.retry_failed()
    assert queue.wait_idle()
    assert queue.snapshot().failed == 0
    assert queue.manager.db.has_mod_requirements_synced("test_game", uid)


def test_shutdown_restores_active_and_pending_portions_for_same_mod(queue_factory, tmp_path):
    state = StateManager(tmp_path / "runtime")
    first = queue_factory(state=state)
    entered, release = Event(), Event()

    def blocked(game, ids, **kwargs):
        entered.set()
        assert release.wait(5)
        return combined(game, ids, **kwargs)

    first.manager.nexus_client.get_mod_download_info_batch.side_effect = blocked
    uid = begin(first, req=False)
    first.fetch_now()
    try:
        assert entered.wait(5)
        begin(first, file_id="2", metadata=False)
        assert first.snapshot().pending == 1
        assert first.portions("test_game", uid) == {"metadata", "requirements"}
        assert not first.close(timeout=0)
    finally:
        release.set()
    assert first.wait_idle()
    restored = queue_factory(state=StateManager(tmp_path / "runtime"))
    assert restored.snapshot().paused
    assert restored.snapshot().pending == 1
    assert restored.portions("test_game", uid) == {"metadata", "requirements"}
    restored.fetch_now()
    assert restored.wait_idle()
    assert restored.snapshot().failed == 0
    assert restored.manager.db.get_mod_metadata("test_game", uid)["version"] == "2.0"
    assert restored.manager.db.has_mod_requirements_synced("test_game", uid)


def test_update_only_policy_does_not_fetch_requirements_for_fresh_download(queue_factory):
    queue = queue_factory()
    queue.manager.config.auto_fetch_requirements_on_download = False
    queue.manager.config.refetch_requirements_on_update = True
    uid = begin(queue)
    assert queue.portions("test_game", uid) == {"metadata"}
    queue.fetch_now()
    assert queue.wait_idle()
    assert not queue.manager.db.has_mod_requirements_synced("test_game", uid)
    assert (
        queue.manager.nexus_client.get_mod_download_info_batch.call_args.kwargs["requirement_ids"]
        == set()
    )


@pytest.mark.parametrize("initial_auto_fetch", [False, True])
def test_published_update_retains_update_policy_when_initial_download_policy_is_off(
    queue_factory, initial_auto_fetch
):
    queue = queue_factory()
    db = queue.manager.db
    identity = db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "101")
    )
    db.save_downloaded_archive(
        "test_game", identity.mod_uid, "1", "test-v1.zip", 100, "test-hash", status="Completed"
    )
    queue.manager.config.auto_fetch_requirements_on_download = initial_auto_fetch
    queue.manager.config.refetch_requirements_on_update = True
    uid = begin(queue, file_id="2")
    queue.manager.config.auto_fetch_requirements_on_download = False
    queue.configure()
    assert queue.portions("test_game", uid) == {"metadata", "requirements"}
    queue.fetch_now()
    assert queue.wait_idle()
    assert db.has_mod_requirements_synced("test_game", uid)


@pytest.mark.parametrize("synced", [False, True])
def test_requirement_cooldown_only_reuses_known_synced_information(queue_factory, synced):
    queue = queue_factory()
    db = queue.manager.db
    identity = db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "101")
    )
    if synced:
        db.save_mod_requirements("test_game", identity.mod_uid, [], [])
    api = queue.manager.nexus_client
    api.is_action_allowed = Mock(return_value=False)
    uid = begin(queue)
    assert ("requirements" in queue.portions("test_game", uid)) is not synced
    queue.fetch_now()
    assert queue.wait_idle()
    requested = api.get_mod_download_info_batch.call_args.kwargs["requirement_ids"]
    assert requested == (set() if synced else {"101"})
    assert db.has_mod_requirements_synced("test_game", uid)


def test_unauthorized_response_blocks_remaining_chunks_until_credentials_change(queue_factory):
    queue = queue_factory()
    response = requests.Response()
    response.status_code = 401
    api = queue.manager.nexus_client
    api.get_mod_download_info_batch.side_effect = requests.HTTPError(
        "Invalid account", response=response
    )
    for mid in range(101, 110):
        begin(queue, str(mid))
    queue.fetch_now()
    assert queue.wait_idle()
    assert queue.snapshot().failed == 9
    assert queue.snapshot().status == "auth"
    api.get_mod_download_info_batch.assert_called_once()
    api.get_mod_metadata_batch.assert_not_called()
    api.get_mod_requirements_batch.assert_not_called()
    queue.retry_failed()
    assert queue.wait_idle()
    api.get_mod_download_info_batch.assert_called_once()
    later = begin(queue, "110")
    queue.fetch_now()
    assert queue.wait_idle()
    api.get_mod_download_info_batch.assert_called_once()
    assert not queue.manager.db.has_mod_requirements_synced("test_game", later)
    event_bus.publish(NexusCredentialsChanged())
    api.get_mod_download_info_batch.side_effect = combined
    queue.retry_failed()
    assert queue.wait_idle()
    assert queue.snapshot().failed == 0
    assert queue.manager.db.has_mod_requirements_synced("test_game", later)


@pytest.fixture
def owning_manager(isolated_db, tmp_path, monkeypatch, request):
    from dunamodmanager.core.config import config

    for key, value in {
        "state": StateManager(tmp_path / "owned-runtime"),
        "nexus_download_fetch_queue_enabled": True,
        "nexus_download_fetch_window_seconds": 60,
        "nexus_download_fetch_start_paused": True,
        "auto_fetch_requirements_on_download": True,
        "auto_tag_adult_content": False,
    }.items():
        monkeypatch.setattr(config, key, value)
    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    api = Mock()
    api.get_mod_download_info_batch.side_effect = combined
    manager.nexus_client = api
    return manager


def test_client_replacement_preserves_registered_queue_and_pending_intents(owning_manager):
    manager = owning_manager
    queue = manager.enable_nexus_fetch_queue()
    uid = begin(queue)
    old_api = manager.nexus_client
    replacement = Mock()
    replacement.get_mod_download_info_batch.side_effect = combined
    manager.nexus_client = replacement
    assert manager.nexus_fetch_queue is queue
    assert manager.enable_nexus_fetch_queue() is queue
    assert queue.snapshot().paused
    assert queue.snapshot().pending == 1
    queue.fetch_now()
    assert queue.wait_idle()
    assert manager.db.has_mod_requirements_synced("test_game", uid)
    old_api.get_mod_download_info_batch.assert_not_called()
    replacement.get_mod_download_info_batch.assert_called_once()


def test_borrowed_manager_cannot_rebind_or_close_fetch_owner(owning_manager):
    owner = owning_manager
    queue = owner.enable_nexus_fetch_queue()
    borrower = ModManager(db=owner.db)
    try:
        borrower.nexus_client = owner.nexus_client
        assert borrower.enable_nexus_fetch_queue() is queue
        with pytest.raises(ValueError, match="owner"):
            borrower.nexus_client = Mock()
    finally:
        borrower.close()
    uid = begin(queue)
    queue.fetch_now()
    assert queue.wait_idle()
    assert owner.db.has_mod_requirements_synced("test_game", uid)


def test_same_database_cannot_get_second_fetch_owner_with_different_client(owning_manager):
    owner = owning_manager
    owner.enable_nexus_fetch_queue()
    other = ModManager(db=owner.db)
    try:
        other.nexus_client = Mock()
        with pytest.raises(ValueError, match="different client"):
            other.enable_nexus_fetch_queue()
    finally:
        other.close()


@pytest.mark.parametrize("explicit_false", [False, True])
def test_initial_adult_classification_distinguishes_placeholder_from_explicit_false(
    queue_factory, explicit_false
):
    queue = queue_factory()
    db = queue.manager.db
    queue.manager.config.auto_tag_adult_content = True
    identity = db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "101")
    )
    db.save_mod_metadata(
        "test_game",
        identity.mod_uid,
        {
            "name": "Pending metadata",
            "contains_adult_content": False,
            "metadata_placeholder": True,
        },
    )
    uid = begin(queue, req=False)
    if explicit_false:
        db.set_mod_adult_status("test_game", uid, False)
    queue.fetch_now()
    assert queue.wait_idle()
    assert queue.snapshot().failed == 0
    assert (
        bool(db.get_mod_metadata("test_game", uid)["contains_adult_content"]) is not explicit_false
    )
    assert db.mods.metadata.get_metadata_provenance("test_game", uid) == (False, explicit_false)
    tags = db.get_tags_for_mod("test_game", uid)
    assert any(tag["tag_id"] == "system_adult" for tag in tags) is not explicit_false


def test_pause_is_durably_saved_while_http_request_remains_blocked(
    queue_factory, tmp_path, monkeypatch
):
    state = StateManager(tmp_path / "runtime")
    saved, entered, release = Event(), Event(), Event()
    save = state.save_runtime_section

    def observe_saved_pause(key, value):
        save(key, value)
        if value.get("paused") is True:
            saved.set()

    monkeypatch.setattr(state, "save_runtime_section", observe_saved_pause)
    queue = queue_factory(paused=False, state=state)

    def blocked(game, ids, **kwargs):
        entered.set()
        assert release.wait(5)
        return combined(game, ids, **kwargs)

    queue.manager.nexus_client.get_mod_download_info_batch.side_effect = blocked
    uid = begin(queue)
    queue.fetch_now()
    try:
        assert entered.wait(5)
        queue.pause()
        assert saved.wait(5)
        assert not release.is_set()
        restored_state = StateManager(tmp_path / "runtime")
        journal = restored_state.get_runtime_section("nexus_download_fetch_queue")
        assert journal["paused"] is True
        assert len(journal["intents"]) == 1
        assert journal["intents"][0]["uid"] == uid
        assert set(journal["intents"][0]["portions"]) == {"metadata", "requirements"}
        assert queue.manager.db.get_mod_metadata("test_game", uid) is None
    finally:
        release.set()
    assert queue.wait_idle()
    assert queue.snapshot().paused
    assert queue.manager.db.has_mod_requirements_synced("test_game", uid)


def test_metadata_refresh_preserves_local_cover_present_before_collection(queue_factory, tmp_path):
    queue = queue_factory()
    db = queue.manager.db
    identity = db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "101")
    )
    local_cover = (tmp_path / "custom-cover.png").as_uri()
    db.save_mod_metadata(
        "test_game",
        identity.mod_uid,
        dict(rest_metadata("101"), version="1.0", picture_url=local_cover),
    )
    uid = begin(queue, req=False)
    queue.fetch_now()
    assert queue.wait_idle()
    assert queue.snapshot().failed == 0
    refreshed = db.get_mod_metadata("test_game", uid)
    assert refreshed["version"] == "2.0"
    assert refreshed["picture_url"] == local_cover


def test_successful_metadata_repair_survives_requirement_repair_transport_failure(queue_factory):
    queue = queue_factory()
    api = queue.manager.nexus_client
    api.get_mod_download_info_batch.side_effect = None
    api.get_mod_download_info_batch.return_value = {}
    api.get_mod_metadata_batch.return_value = {"101": rest_metadata("101")}
    api.get_mod_requirements_batch.side_effect = requests.ConnectionError("Repair disconnected")
    uid = begin(queue)
    queue.fetch_now()
    assert queue.wait_idle()
    assert queue.snapshot().failed == 1
    assert queue.portions("test_game", uid) == {"requirements"}
    assert queue.manager.db.get_mod_metadata("test_game", uid)["version"] == "2.0"
    assert not queue.manager.db.has_mod_requirements_synced("test_game", uid)
    api.get_mod.assert_not_called()
    api.get_mod_requirements.assert_not_called()


def test_new_session_start_paused_setting_applies_after_empty_unpaused_journal(
    queue_factory, tmp_path
):
    state = StateManager(tmp_path / "runtime")
    first = queue_factory(paused=False, state=state)
    begin(first)
    first.fetch_now()
    assert first.wait_idle()
    assert not first.snapshot().paused and first.snapshot().pending == 0
    assert first.close()
    restored_state = StateManager(tmp_path / "runtime")
    journal = restored_state.get_runtime_section("nexus_download_fetch_queue")
    assert journal["paused"] is False and not journal["intents"]
    restored = queue_factory(paused=True, state=restored_state)
    assert restored.snapshot().paused
    assert restored.snapshot().pending == 0
    begin(restored, "102")
    assert not restored.dispatch_due()
    restored.manager.nexus_client.get_mod_download_info_batch.assert_not_called()


def test_empty_paused_journal_preserves_manual_hold_despite_session_default(
    queue_factory, tmp_path
):
    first = queue_factory(paused=False, state=StateManager(tmp_path / "runtime"))
    first.pause()
    assert first.wait_idle()
    assert first.close()
    restored = queue_factory(paused=False, state=StateManager(tmp_path / "runtime"))
    assert restored.snapshot().paused
    assert restored.snapshot().pending == 0
    begin(restored)
    assert not restored.dispatch_due()
    restored.manager.nexus_client.get_mod_download_info_batch.assert_not_called()


@pytest.mark.parametrize("error_number", [errno.ENOSPC, errno.EACCES])
def test_journal_failure_preserves_previous_file_and_retries_locally_while_paused(
    queue_factory, tmp_path, monkeypatch, error_number
):
    import dunamodmanager.core.state as state_module

    state = StateManager(tmp_path / "runtime")
    state.save_runtime_section("unrelated_service", {"retained": "original"})
    previous = state.state_path.read_bytes()
    writer = state_module.atomic_write_json
    attempted = Event()

    def rejected_write(*_args, **_kwargs):
        attempted.set()
        raise OSError(error_number, "Journal unavailable")

    monkeypatch.setattr(state_module, "atomic_write_json", rejected_write)
    queue = queue_factory(state=state)
    uid = begin(queue)
    assert attempted.wait(5)
    assert queue.wait_idle()
    assert queue.snapshot().status == "persistence"
    assert queue.snapshot().failed == 1
    assert queue.snapshot().paused
    assert state.state_path.read_bytes() == previous
    previous_state = StateManager(tmp_path / "runtime")
    assert previous_state.get_runtime_section("unrelated_service") == {"retained": "original"}
    assert previous_state.get_runtime_section("nexus_download_fetch_queue") is None
    queue.manager.nexus_client.get_mod_download_info_batch.assert_not_called()

    monkeypatch.setattr(state_module, "atomic_write_json", writer)
    queue.retry_failed()
    assert queue.wait_idle()
    assert queue.snapshot().failed == 0
    assert queue.snapshot().paused and queue.snapshot().pending == 1
    restored = StateManager(tmp_path / "runtime")
    assert restored.get_runtime_section("unrelated_service") == {"retained": "original"}
    journal = restored.get_runtime_section("nexus_download_fetch_queue")
    assert journal["paused"] is True
    assert len(journal["intents"]) == 1
    assert journal["intents"][0]["uid"] == uid
    queue.manager.nexus_client.get_mod_download_info_batch.assert_not_called()


def test_late_unauthorized_old_client_does_not_block_replacement_client(owning_manager):
    manager = owning_manager
    queue = manager.enable_nexus_fetch_queue()
    old_api = manager.nexus_client
    entered, release = Event(), Event()
    response = requests.Response()
    response.status_code = 401

    def unauthorized_later(*_args, **_kwargs):
        entered.set()
        assert release.wait(5)
        raise requests.HTTPError("Old account expired", response=response)

    old_api.get_mod_download_info_batch.side_effect = unauthorized_later
    uid = begin(queue)
    queue.fetch_now()
    replacement = Mock()
    replacement.get_mod_download_info_batch.side_effect = combined
    try:
        assert entered.wait(5)
        manager.nexus_client = replacement
    finally:
        release.set()
    assert queue.wait_idle()
    assert queue.snapshot().failed == 1
    assert manager.db.get_mod_metadata("test_game", uid) is None
    queue.retry_failed()
    assert queue.wait_idle()
    assert queue.snapshot().failed == 0
    assert manager.db.has_mod_requirements_synced("test_game", uid)
    old_api.get_mod_download_info_batch.assert_called_once()
    replacement.get_mod_download_info_batch.assert_called_once()


def test_client_replacement_discards_old_cached_result_after_local_write_failure(
    owning_manager, monkeypatch
):
    manager = owning_manager
    queue = manager.enable_nexus_fetch_queue()
    uid = begin(queue, req=False)
    old_api = manager.nexus_client
    writer = manager.db.save_mod_metadata
    monkeypatch.setattr(
        manager.db, "save_mod_metadata", Mock(side_effect=OSError(errno.ENOSPC, "Disk full"))
    )
    queue.fetch_now()
    assert queue.wait_idle()
    assert queue.snapshot().failed == 1
    assert manager.db.get_mod_metadata("test_game", uid) is None

    def refreshed(game, ids, **kwargs):
        result = combined(game, ids, **kwargs)
        for portions in result.values():
            if "metadata" in portions:
                portions["metadata"]["version"] = "3.0"
        return result

    replacement = Mock()
    replacement.get_mod_download_info_batch.side_effect = refreshed
    manager.nexus_client = replacement
    monkeypatch.setattr(manager.db, "save_mod_metadata", writer)
    queue.retry_failed()
    assert queue.wait_idle()
    assert queue.snapshot().failed == 0
    assert manager.db.get_mod_metadata("test_game", uid)["version"] == "3.0"
    old_api.get_mod_download_info_batch.assert_called_once()
    replacement.get_mod_download_info_batch.assert_called_once()


def test_cancel_last_request_leaves_no_due_work_and_next_arrival_gets_full_window(queue_factory):
    clock = Clock()
    queue = queue_factory(paused=False, clock=clock)
    uid = begin(queue)
    queue.remove_interest("test_game", uid, "1")
    assert queue.wait_idle()
    assert queue.snapshot().pending == 0
    clock.advance(120)
    assert not queue.dispatch_due()
    queue.manager.nexus_client.get_mod_download_info_batch.assert_not_called()
    later = begin(queue, "102")
    assert queue.snapshot().remaining_seconds == 60
    assert queue.portions("test_game", later) == {"metadata", "requirements"}
    assert not queue.dispatch_due()
    queue.pause()


@pytest.mark.parametrize("other_mod", [False, True])
def test_manual_requirement_refresh_removes_only_its_portion_without_flushing_queue(
    queue_factory, other_mod
):
    queue = queue_factory()
    uid = begin(queue)
    later = begin(queue, "102") if other_mod else None
    result = queue.refresh_requirements("test_game", uid, bypass_cooldown=True)
    assert not result.get("error")
    assert queue.manager.db.has_mod_requirements_synced("test_game", uid)
    assert queue.portions("test_game", uid) == {"metadata"}
    assert queue.snapshot().paused
    if later is not None:
        assert queue.portions("test_game", later) == {"metadata", "requirements"}
        assert not queue.manager.db.has_mod_requirements_synced("test_game", later)
    api = queue.manager.nexus_client
    api.get_mod_requirements.assert_called_once()
    api.get_mod_download_info_batch.assert_not_called()
    queue.fetch_now()
    assert queue.wait_idle()
    assert queue.snapshot().failed == 0
    request = api.get_mod_download_info_batch.call_args
    assert request.kwargs["metadata_ids"] == ({"101", "102"} if other_mod else {"101"})
    assert request.kwargs["requirement_ids"] == ({"102"} if other_mod else set())
    api.get_mod_requirements.assert_called_once()


def test_failed_manual_requirement_refresh_keeps_held_information_pending(queue_factory):
    queue = queue_factory()
    uid = begin(queue)
    api = queue.manager.nexus_client
    api.get_mod_requirements.side_effect = requests.ConnectionError("Manual refresh disconnected")
    result = queue.refresh_requirements("test_game", uid, bypass_cooldown=True)
    assert result.get("error")
    assert queue.portions("test_game", uid) == {"metadata", "requirements"}
    assert queue.snapshot().paused and queue.snapshot().pending == 1
    assert not queue.manager.db.has_mod_requirements_synced("test_game", uid)
    api.get_mod_download_info_batch.assert_not_called()
    queue.fetch_now()
    assert queue.wait_idle()
    assert queue.snapshot().failed == 0
    assert queue.manager.db.has_mod_requirements_synced("test_game", uid)


def test_background_journal_confirmation_does_not_block_memory_only_state_reads(
    tmp_path, monkeypatch
):
    import dunamodmanager.core.utils.persistence_queue as persistence_module
    from dunamodmanager.core.utils.persistence_queue import JsonPersistenceQueue

    state = StateManager(tmp_path / "runtime")
    state.set_active_game_id("test_game", auto_save=False)
    state.persistence_queue = JsonPersistenceQueue()
    entered, release, saved, read = Event(), Event(), Event(), Event()
    writer = persistence_module.atomic_write_json
    failures, values = [], []

    def blocked_writer(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return writer(*args, **kwargs)

    def save_journal():
        try:
            state.save_runtime_section("nexus_download_fetch_queue", {"paused": True})
        except Exception as error:
            failures.append(error)
        finally:
            saved.set()

    def read_active_game():
        try:
            values.append(state.get_active_game_id())
        except Exception as error:
            failures.append(error)
        finally:
            read.set()

    monkeypatch.setattr(persistence_module, "atomic_write_json", blocked_writer)
    save_thread = Thread(target=save_journal)
    read_thread = Thread(target=read_active_game)
    reader_started = False
    save_thread.start()
    try:
        assert entered.wait(5)
        read_thread.start()
        reader_started = True
        assert read.wait(5)
        assert not release.is_set()
        assert not saved.is_set()
        assert values == ["test_game"]
    finally:
        release.set()
        save_thread.join(5)
        if reader_started:
            read_thread.join(5)
        state.flush_background_persistence()
    assert saved.is_set()
    assert not save_thread.is_alive()
    assert not read_thread.is_alive()
    assert failures == []
    restored = StateManager(tmp_path / "runtime")
    assert restored.get_runtime_section("nexus_download_fetch_queue") == {"paused": True}


def test_unsupported_combined_query_uses_separate_batches_for_remaining_session(queue_factory):
    queue = queue_factory()
    api = queue.manager.nexus_client
    api.get_mod_download_info_batch.side_effect = lambda _game, ids, **_kwargs: {
        mid: {"unsupported": True} for mid in ids
    }
    api.get_mod_metadata_batch.side_effect = lambda _game, ids, **_kwargs: {
        mid: rest_metadata(mid) for mid in ids
    }
    api.get_mod_requirements_batch.side_effect = lambda _game, ids, **_kwargs: {
        mid: requirements(mid) for mid in ids
    }
    uids = [begin(queue, str(mid)) for mid in range(101, 109)]
    queue.fetch_now()
    assert queue.wait_idle()
    assert queue.snapshot().failed == 0
    assert all(queue.manager.db.has_mod_requirements_synced("test_game", uid) for uid in uids)
    assert all(
        queue.manager.db.get_mod_metadata("test_game", uid)["version"] == "2.0" for uid in uids
    )
    api.get_mod_download_info_batch.assert_called_once()
    assert api.get_mod_metadata_batch.call_count == 2
    assert api.get_mod_requirements_batch.call_count == 2
    api.get_mod.assert_not_called()
    api.get_mod_requirements.assert_not_called()

    later = begin(queue, "109")
    queue.fetch_now()
    assert queue.wait_idle()
    assert queue.manager.db.has_mod_requirements_synced("test_game", later)
    api.get_mod_download_info_batch.assert_called_once()
    assert api.get_mod_metadata_batch.call_count == 3
    assert api.get_mod_requirements_batch.call_count == 3

    event_bus.publish(NexusCredentialsChanged())
    api.get_mod_download_info_batch.side_effect = combined
    refreshed = begin(queue, "110")
    queue.fetch_now()
    assert queue.wait_idle()
    assert queue.snapshot().failed == 0
    assert queue.manager.db.has_mod_requirements_synced("test_game", refreshed)
    assert api.get_mod_download_info_batch.call_count == 2
    assert api.get_mod_metadata_batch.call_count == 3
    assert api.get_mod_requirements_batch.call_count == 3


def test_duplicate_file_requests_keep_independent_cancellation_interests(queue_factory):
    queue = queue_factory()
    uid = begin(queue, interest_id="request_a")
    assert begin(queue, interest_id="request_b") == uid
    assert queue.snapshot().pending == 1
    queue.remove_interest("test_game", uid, "1", interest_id="request_a")
    assert queue.snapshot().pending == 1
    assert queue.portions("test_game", uid) == {"metadata", "requirements"}
    queue.fetch_now()
    assert queue.wait_idle()
    assert queue.snapshot().failed == 0
    assert queue.manager.db.has_mod_requirements_synced("test_game", uid)
    queue.manager.nexus_client.get_mod_download_info_batch.assert_called_once()


@pytest.mark.parametrize("published_local_file", [False, True])
def test_restored_request_tokens_prune_cancelled_files_but_keep_published_information(
    queue_factory, tmp_path, published_local_file
):
    state = StateManager(tmp_path / "runtime")
    first = queue_factory(state=state)
    uid = begin(first, interest_id="request_a")
    begin(first, interest_id="request_b")
    begin(first, file_id="2", interest_id="request_c")
    db = first.manager.db
    db.save_downloaded_archive(
        "test_game", uid, "1", "first.zip", 100, "test-hash", status="Cancelled"
    )
    if published_local_file:
        db.save_local_file("test_game", uid, "first.zip", "Downloaded")
    assert first.close()
    restored = queue_factory(state=StateManager(tmp_path / "runtime"))
    assert restored.snapshot().paused and restored.snapshot().pending == 1
    assert restored.portions("test_game", uid) == {"metadata", "requirements"}
    restored.remove_interest("test_game", uid, "2", interest_id="request_c")
    assert restored.snapshot().pending == int(published_local_file)
    if published_local_file:
        assert restored.fetch_now()
        assert restored.wait_idle()
        assert restored.snapshot().failed == 0
        assert db.has_mod_requirements_synced("test_game", uid)
        restored.manager.nexus_client.get_mod_download_info_batch.assert_called_once()
    else:
        assert not restored.fetch_now()
        assert not restored.portions("test_game", uid)
        restored.manager.nexus_client.get_mod_download_info_batch.assert_not_called()


def test_concurrent_refresh_requirements_while_processing_does_not_fail(queue_factory):
    queue = queue_factory()
    entered, release = Event(), Event()
    api = queue.manager.nexus_client

    def blocked(game, ids, **kwargs):
        entered.set()
        assert release.wait(5)
        return combined(game, ids, **kwargs)

    api.get_mod_download_info_batch.side_effect = blocked
    uid = begin(queue)
    queue.fetch_now()
    errors: list[Exception] = []
    refreshed: list[dict] = []

    def do_refresh():
        try:
            refreshed.append(queue.refresh_requirements("test_game", uid, bypass_cooldown=True))
        except Exception as err:
            errors.append(err)

    refresh_thread = Thread(target=do_refresh)
    try:
        assert entered.wait(5)
        refresh_thread.start()
        refresh_thread.join(5)
        assert not refresh_thread.is_alive()
        api.get_mod_requirements.assert_called_once()
    finally:
        release.set()
    assert errors == []
    assert refreshed and not refreshed[0].get("error")
    assert queue.wait_idle()
    assert queue.snapshot().failed == 0
    assert queue.manager.db.get_mod_metadata("test_game", uid)["version"] == "2.0"
    assert queue.manager.db.has_mod_requirements_synced("test_game", uid)


@pytest.mark.parametrize("interrupt_mode", ["stop", "auth", "exception"])
def test_completed_active_items_not_misrouted_when_later_chunk_interrupted(
    queue_factory, tmp_path, interrupt_mode
):
    state = StateManager(tmp_path / "runtime")
    queue = queue_factory(state=state)
    entered, release = Event(), Event()
    call_count = 0

    def chunked(game, ids, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return combined(game, ids, **kwargs)
        entered.set()
        assert release.wait(5)
        if interrupt_mode == "exception":
            raise RuntimeError("unexpected processing error")
        return combined(game, ids, **kwargs)

    queue.manager.nexus_client.get_mod_download_info_batch.side_effect = chunked
    uids = [begin(queue, str(mid)) for mid in range(101, 106)]
    queue.fetch_now()
    closed = False
    try:
        assert entered.wait(5)
        if interrupt_mode == "stop":
            assert not queue.close(timeout=0)
            closed = True
        elif interrupt_mode == "auth":
            event_bus.publish(NexusCredentialsChanged())
    finally:
        release.set()
    assert queue.wait_idle()
    for completed_uid in uids[:4]:
        assert queue.manager.db.has_mod_requirements_synced("test_game", completed_uid)
        assert not queue.portions("test_game", completed_uid)
    if interrupt_mode == "stop":
        assert closed
        restored = queue_factory(state=StateManager(tmp_path / "runtime"))
        assert restored.snapshot().pending == 1
        assert restored.portions("test_game", uids[4]) == {"metadata", "requirements"}
    else:
        assert queue.snapshot().failed == 1
        assert queue.portions("test_game", uids[4]) == {"metadata", "requirements"}


def test_stop_nexus_fetch_queue_serializes_creation_without_deadlocking_close(
    owning_manager, monkeypatch
):
    manager = owning_manager
    queue = manager.enable_nexus_fetch_queue()
    original_close = queue.close
    reentry_errors: list[Exception] = []

    def close_checking_reentry(*args, **kwargs):
        try:
            manager.configure_nexus_fetch_queue()
        except Exception as err:
            reentry_errors.append(err)
        return original_close(*args, **kwargs)

    monkeypatch.setattr(queue, "close", close_checking_reentry)
    assert manager.stop_nexus_fetch_queue()
    assert reentry_errors == []
    with pytest.raises(RuntimeError, match="shutting down"):
        manager.enable_nexus_fetch_queue()
    manager.configure_nexus_fetch_queue()
    assert manager.nexus_fetch_queue is None


def test_client_rebind_to_none_preserves_queue_lookup(owning_manager):
    manager = owning_manager
    queue = manager.enable_nexus_fetch_queue()
    manager.nexus_client = None
    assert manager.nexus_fetch_queue is queue
    assert manager.enable_nexus_fetch_queue() is queue


def test_portions_normalizes_game_domain_and_display_name(queue_factory, monkeypatch):
    from dunamodmanager.core.game_domain import clear_game_domain_cache
    from dunamodmanager.core.plugins.registry import plugin_registry

    clear_game_domain_cache()
    monkeypatch.setattr(
        plugin_registry,
        "find_plugin",
        lambda name: (
            SimpleNamespace(domain_name="test_game") if name == "Test Game Display" else None
        ),
    )
    try:
        queue = queue_factory()
        uid = begin(queue)
        assert queue.portions("TEST_GAME", uid) == {"metadata", "requirements"}
        assert queue.portions("Test Game Display", uid) == {"metadata", "requirements"}
    finally:
        clear_game_domain_cache()


def test_missing_categories_uses_single_game_info_call_outside_application_lock(isolated_db):
    from dunamodmanager.core.api.client import NexusAPIClient

    cfg = SimpleNamespace(
        nexus_download_fetch_window_seconds=60,
        nexus_download_fetch_start_paused=True,
        nexus_download_fetch_queue_enabled=True,
        auto_fetch_requirements_on_download=True,
        refetch_requirements_on_update=False,
        auto_tag_adult_content=False,
    )
    client = NexusAPIClient()
    lock_free_during_http: list[bool] = []

    def fake_request(_method, _path, **_kwargs):
        acquired: list[bool] = []

        def probe():
            got = queue._application_lock.acquire(blocking=False)
            if got:
                queue._application_lock.release()
            acquired.append(got)

        probe_thread = Thread(target=probe)
        probe_thread.start()
        probe_thread.join(5)
        lock_free_during_http.append(bool(acquired and acquired[0]))
        response = requests.Response()
        response.status_code = 200
        return SimpleNamespace(
            status_code=200,
            raise_for_status=lambda: None,
            json=lambda: {"id": 42, "categories": [{"category_id": 7, "name": "Test category"}]},
        )

    def batch_with_numeric_lookup(game, ids, **kwargs):
        assert client.resolve_numeric_game_id(game) == "42"
        return combined(game, ids, **kwargs)

    client._request_with_backoff = Mock(side_effect=fake_request)
    client.get_mod_download_info_batch = Mock(side_effect=batch_with_numeric_lookup)
    manager = SimpleNamespace(
        db=isolated_db,
        config=cfg,
        nexus_client=client,
        dependency_service=DependencyService(isolated_db, api=client),
    )
    queue = NexusDownloadFetchQueue(manager, clock=Clock())
    try:
        identity = isolated_db.identities.get_or_create(
            ProviderModReference("test_game", ModSourceType.NEXUS, "101")
        )
        queue.begin("test_game", identity.mod_uid, "1", metadata=True, requirements=True)
        queue.fetch_now()
        assert queue.wait_idle()
        assert queue.snapshot().failed == 0
        assert client._request_with_backoff.call_count == 1
        assert lock_free_during_http == [True]
        assert isolated_db.get_category_name("test_game", 7) == "Test category"
    finally:
        queue.close()


def test_deleted_mod_while_queued_is_not_resurrected_by_deferred_apply(queue_factory):
    from dunamodmanager.core.db.repositories.mods.metadata_repo import (
        purge_mod_records_for_connection,
    )

    queue = queue_factory()
    db = queue.manager.db
    identity = db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "101")
    )
    db.save_mod_metadata("test_game", identity.mod_uid, rest_metadata("101"))
    db.save_local_file("test_game", identity.mod_uid, "existing.zip", "Downloaded")
    uid = begin(queue)
    purge_mod_records_for_connection(db, "test_game", [uid])
    assert db.get_mod_metadata("test_game", uid) is None
    queue.fetch_now()
    assert queue.wait_idle()
    assert queue.snapshot().failed == 0
    assert not queue.portions("test_game", uid)
    assert db.get_mod_metadata("test_game", uid) is None
    assert not db.has_mod_requirements_synced("test_game", uid)


def test_save_runtime_section_rolls_back_state_on_failures(tmp_path, monkeypatch):
    import dunamodmanager.core.state as state_module
    from dunamodmanager.core.utils.persistence_queue import JsonPersistenceQueue

    state = StateManager(tmp_path / "runtime")
    state.save_runtime_section("section_a", {"step": 1})

    with pytest.raises(TypeError):
        state.save_runtime_section("section_a", {"bad": object()})
    assert state.get_runtime_section("section_a") == {"step": 1}

    monkeypatch.setattr(state_module, "atomic_write_json", Mock(side_effect=OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        state.save_runtime_section("section_a", {"step": 2})
    assert state.get_runtime_section("section_a") == {"step": 1}

    state.persistence_queue = JsonPersistenceQueue()
    try:
        failing_future = SimpleNamespace(result=Mock(side_effect=OSError("async write failed")))
        monkeypatch.setattr(state.persistence_queue, "submit", Mock(return_value=failing_future))
        with pytest.raises(OSError, match="async write failed"):
            state.save_runtime_section("section_a", {"step": 3})
        assert state.get_runtime_section("section_a") == {"step": 1}
    finally:
        state.flush_background_persistence()


def test_save_loop_clears_saving_flag_when_persist_raises_unexpected_error(
    queue_factory, tmp_path, monkeypatch
):
    state = StateManager(tmp_path / "runtime")
    attempted = Event()

    def unexpected_failure(*_args, **_kwargs):
        attempted.set()
        raise TypeError("unexpected serialization failure")

    monkeypatch.setattr(state, "save_runtime_section", unexpected_failure)
    queue = queue_factory(state=state)
    begin(queue)
    assert attempted.wait(5)
    assert queue.wait_idle(timeout=2.0)
    assert not queue._saving
    assert queue.snapshot().status == "persistence"


def test_restore_all_dead_intents_ignores_stale_paused_and_remaining(queue_factory, tmp_path):
    clock = Clock()
    state = StateManager(tmp_path / "runtime")
    first = queue_factory(state=state, paused=False, clock=clock)
    uid = begin(first)
    clock.advance(45)
    first.manager.db.save_downloaded_archive(
        "test_game", uid, "1", "first.zip", 100, "test-hash", status="Cancelled"
    )
    assert first.close()
    restored = queue_factory(state=StateManager(tmp_path / "runtime"), paused=True, clock=clock)
    assert restored.snapshot().pending == 0
    assert restored.snapshot().paused is True
    assert restored.snapshot().remaining_seconds == 60


def test_unpaused_queue_flushes_complete_per_game_batches_and_keeps_remainder_on_timer(
    queue_factory,
):
    clock = Clock()
    queue = queue_factory(paused=False, clock=clock)
    for mid in ("101", "102", "103"):
        begin(queue, mid)
    assert queue.wait_idle()
    assert queue.snapshot().pending == 3
    queue.manager.nexus_client.get_mod_download_info_batch.assert_not_called()

    # Fourth distinct mod for the same game flushes immediately as a full batch of 4.
    begin(queue, "104")
    assert queue.wait_idle()
    assert queue.snapshot().pending == 0
    assert queue.snapshot().failed == 0
    assert queue.manager.nexus_client.get_mod_download_info_batch.call_count == 1
    first_call = queue.manager.nexus_client.get_mod_download_info_batch.call_args_list[0]
    assert first_call.args[0] == "test_game"
    assert first_call.args[1] == ["101", "102", "103", "104"]

    # Fifth mod starts a fresh countdown window rather than dispatching immediately.
    begin(queue, "105")
    assert queue.wait_idle()
    assert queue.snapshot().pending == 1
    assert queue.snapshot().remaining_seconds == 60
    assert queue.manager.nexus_client.get_mod_download_info_batch.call_count == 1
    clock.advance(60)
    assert queue.dispatch_due()
    assert queue.wait_idle()
    assert queue.snapshot().pending == 0
    assert queue.manager.nexus_client.get_mod_download_info_batch.call_count == 2
    second_call = queue.manager.nexus_client.get_mod_download_info_batch.call_args_list[1]
    assert second_call.args[0] == "test_game"
    assert second_call.args[1] == ["105"]


def test_cross_game_or_duplicate_mod_downloads_do_not_trigger_premature_batch_flush(queue_factory):
    clock = Clock()
    queue = queue_factory(paused=False, clock=clock)
    # Four files of the same mod coalesce into one intent.
    for fid in ("1", "2", "3", "4"):
        begin(queue, "101", file_id=fid)
    # Two mods in game A + two mods in game B = 4 total pending, but neither game has 4.
    begin(queue, "102", game="test_game")
    begin(queue, "201", game="other_game")
    begin(queue, "202", game="other_game")
    assert queue.wait_idle()
    assert queue.snapshot().pending == 4
    queue.manager.nexus_client.get_mod_download_info_batch.assert_not_called()

    # Reaching 4 distinct mods in test_game flushes only test_game's 4 mods without
    # resetting other_game's elapsed countdown window.
    clock.advance(25)
    begin(queue, "103", game="test_game")
    clock.advance(20)
    begin(queue, "104", game="test_game")
    assert queue.wait_idle()
    assert queue.snapshot().pending == 2
    assert queue.snapshot().remaining_seconds == 40
    assert queue.manager.nexus_client.get_mod_download_info_batch.call_count == 1
    first_call = queue.manager.nexus_client.get_mod_download_info_batch.call_args_list[0]
    assert first_call.args[0] == "test_game"
    assert first_call.args[1] == ["101", "102", "103", "104"]

    # Remaining other_game mods flush when their timer expires.
    clock.advance(40)
    assert queue.dispatch_due()
    assert queue.wait_idle()
    assert queue.snapshot().pending == 0
    assert queue.manager.nexus_client.get_mod_download_info_batch.call_count == 2
    second_call = queue.manager.nexus_client.get_mod_download_info_batch.call_args_list[1]
    assert second_call.args[0] == "other_game"
    assert second_call.args[1] == ["201", "202"]


def test_resume_flushes_complete_batches_immediately_and_keeps_partial_remainder_on_timer(
    queue_factory,
):
    clock = Clock()
    queue = queue_factory(paused=True, clock=clock)
    for mid in ("101", "102", "103", "104", "105"):
        begin(queue, mid)
    assert queue.snapshot().pending == 5
    queue.manager.nexus_client.get_mod_download_info_batch.assert_not_called()

    queue.resume()
    assert queue.wait_idle()
    assert queue.snapshot().pending == 1
    assert queue.manager.nexus_client.get_mod_download_info_batch.call_count == 1
    clock.advance(60)
    assert queue.dispatch_due()
    assert queue.wait_idle()
    assert queue.snapshot().pending == 0
    assert queue.manager.nexus_client.get_mod_download_info_batch.call_count == 2


def test_metadata_repo_has_no_core_services_import() -> None:
    """Repository layer must not import service modules directly."""
    import ast
    from pathlib import Path

    repo_path = (
        Path(__file__).resolve().parents[3]
        / "src"
        / "dunamodmanager"
        / "core"
        / "db"
        / "repositories"
        / "mods"
        / "metadata_repo.py"
    )
    tree = ast.parse(repo_path.read_text(encoding="utf-8"), filename=str(repo_path))
    service_imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            if "core.services" in node.module:
                service_imports.append(node.module)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if "core.services" in alias.name:
                    service_imports.append(alias.name)
    assert service_imports == []


def test_purging_mod_with_no_live_queue_prevents_baseline_none_resurrection(
    queue_factory, isolated_db, tmp_path
) -> None:
    """Purging a mod while no queue is alive drops persisted baseline=None intents."""
    from dunamodmanager.core.db.repositories.mods.metadata_repo import (
        purge_mod_records_for_connection,
    )
    from dunamodmanager.core.state import StateManager

    state = StateManager(tmp_path / "state")
    identity = isolated_db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "505")
    )
    uid = identity.mod_uid

    # Queue 1 enqueues a baseline=None intent (no mod_metadata row yet) and closes.
    q1 = queue_factory(paused=True, clock=Clock(), state=state)
    q1.begin("test_game", uid, "1", metadata=True, requirements=False)
    assert q1.wait_idle()
    assert q1.close()
    saved_before = state.get_runtime_section("nexus_download_fetch_queue")
    assert saved_before is not None and len(saved_before["intents"]) == 1

    # Purge while NO queue is alive.
    purge_mod_records_for_connection(isolated_db, "test_game", [uid])
    saved_after = state.get_runtime_section("nexus_download_fetch_queue")
    assert saved_after is not None and saved_after["intents"] == []

    # Queue 2 restores from state: must not resurrect the purged mod.
    q2 = queue_factory(paused=True, clock=Clock(), state=state)
    assert q2.snapshot().pending == 0
    q2.fetch_now()
    assert q2.wait_idle()
    assert isolated_db.get_mod_metadata("test_game", uid) is None

    # Re-downloading the same mod later still works cleanly.
    q2.begin("test_game", uid, "2", metadata=True, requirements=False)
    q2.fetch_now()
    assert q2.wait_idle()
    assert q2.snapshot().failed == 0
    assert isolated_db.get_mod_metadata("test_game", uid) is not None
