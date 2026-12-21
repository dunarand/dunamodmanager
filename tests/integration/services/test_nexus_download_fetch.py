"""Deferred information does not gate archive admission or duplicate publication reads."""

from contextlib import closing
from unittest.mock import Mock

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.downloader import DownloadManager
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models import ModSourceType, ProviderModReference
from dunamodmanager.core.state import StateManager
from tests.nexus_payloads import nexus_file, nexus_files_snapshot, nexus_metadata


@pytest.fixture
def setup_queue(isolated_db, tmp_path, monkeypatch):
    for key, value in {
        "nexus_download_fetch_queue_enabled": True,
        "nexus_download_fetch_window_seconds": 60,
        "nexus_download_fetch_start_paused": True,
        "auto_fetch_requirements_on_download": True,
        "refetch_requirements_on_update": False,
        "auto_tag_adult_content": False,
        "state": StateManager(tmp_path / "runtime"),
    }.items():
        monkeypatch.setattr(config, key, value)
    monkeypatch.setattr(config, "get_game_download_dir", lambda _: tmp_path)
    api = Mock()
    api.get_mod_files.return_value = nexus_files_snapshot([nexus_file()])
    api.get_download_link.return_value = [{"URI": "https://example.test/test.zip"}]
    api.get_mod_download_info_batch.side_effect = lambda game, ids, **kwargs: {
        mid: {
            **({"metadata": nexus_metadata()} if mid in kwargs["metadata_ids"] else {}),
            **(
                {"requirements": {"requirements": [], "dlc_requirements": []}}
                if mid in kwargs["requirement_ids"]
                else {}
            ),
        }
        for mid in ids
    }
    isolated_db.save_categories("test_game", [{"category_id": 7, "name": "Test category"}])
    with closing(ModManager(db=isolated_db)) as manager:
        manager.nexus_client = api
        queue = manager.enable_nexus_fetch_queue()
        dl = DownloadManager(max_concurrent=0)
        manager.nxm_service.downloader = dl
        try:
            yield manager, queue, api, dl
        finally:
            dl.stop()


def test_admission_defers_metadata_and_requirements_until_manual_fetch(setup_queue):
    manager, queue, api, dl = setup_queue
    on_queued = Mock(side_effect=lambda: queue.snapshot().pending == 1)
    manager.handle_nxm_url("nxm://test_game/mods/101/files/1", on_queued=on_queued)
    assert len(dl.get_jobs()) == 1
    assert queue.snapshot().pending == 1
    api.get_mod.assert_not_called()
    api.get_mod_download_info_batch.assert_not_called()
    on_queued.assert_called_once()
    assert queue.fetch_now()
    assert queue.wait_idle()
    assert queue.snapshot().paused and queue.snapshot().failed == 0
    uid = dl.get_jobs()[0].mod_uid
    assert manager.db.get_mod_metadata("test_game", uid)["name"] == "Test Mod"
    assert manager.db.has_mod_requirements_synced("test_game", uid)
    assert not manager.db.get_download_history()


def test_cancel_then_retry_reattaches_information_interest(setup_queue):
    manager, queue, api, dl = setup_queue
    manager.handle_nxm_url("nxm://test_game/mods/101/files/1")
    job = dl.get_jobs()[0]
    dl.cancel_job(job.mod_uid, job.file_id, job.game_domain)
    assert queue.snapshot().pending == 0
    assert not queue.fetch_now()
    api.get_mod_download_info_batch.assert_not_called()
    dl.retry_job(job)
    assert queue.snapshot().pending == 1
    queue.fetch_now()
    assert queue.wait_idle()
    assert queue.snapshot().failed == 0
    assert manager.db.has_mod_requirements_synced(job.game_domain, job.mod_uid)


def test_publication_uses_prefetched_requirements_once(setup_queue, tmp_path):
    manager, queue, api, dl = setup_queue
    manager.handle_nxm_url("nxm://test_game/mods/101/files/1")
    queue.fetch_now()
    assert queue.wait_idle()
    job = dl.get_jobs()[0]
    job.file_path = tmp_path / "test.zip"
    job.on_complete(job)
    manager.nxm_service._requirements_executor.shutdown(wait=True)
    assert api.get_mod_download_info_batch.call_count == 1
    api.get_mod_requirements.assert_not_called()


def test_direct_update_path_registers_requirement_work(setup_queue, monkeypatch):
    manager, queue, api, dl = setup_queue
    monkeypatch.setattr("dunamodmanager.core.downloader.downloader", dl)
    identity = manager.db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "101")
    )
    manager.db.save_mod_metadata("test_game", identity.mod_uid, nexus_metadata())
    monkeypatch.setattr(config, "refetch_requirements_on_update", True)
    manager.db.save_downloaded_archive("test_game", identity.mod_uid, "0", "old.zip", 1, "")
    job = manager.download_mod("test_game", identity.mod_uid, "1")
    assert job is not None
    assert queue.portions("test_game", identity.mod_uid) == {"requirements"}
    queue.fetch_now()
    assert queue.wait_idle()
    api.get_mod.assert_not_called()
    assert manager.db.has_mod_requirements_synced("test_game", identity.mod_uid)


def test_queue_admission_failure_does_not_register_fetch_work(setup_queue):
    manager, queue, api, dl = setup_queue
    dl.queue_download = Mock(side_effect=OSError("disk unavailable"))
    errors = []
    with pytest.raises(OSError):
        manager.handle_nxm_url("nxm://test_game/mods/101/files/1", on_error=errors.append)
    assert queue.snapshot().pending == 0
    api.get_mod_download_info_batch.assert_not_called()


def test_direct_update_keeps_automatic_requirements_disabled_by_update_policy(
    setup_queue, monkeypatch
):
    manager, queue, api, dl = setup_queue
    monkeypatch.setattr("dunamodmanager.core.downloader.downloader", dl)
    identity = manager.db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "101")
    )
    manager.db.save_mod_metadata("test_game", identity.mod_uid, nexus_metadata())
    manager.db.save_downloaded_archive("test_game", identity.mod_uid, "0", "old.zip", 1, "")
    assert manager.download_mod("test_game", identity.mod_uid, "1") is not None
    assert not queue.portions("test_game", identity.mod_uid)
    assert not queue.fetch_now()
    assert queue.wait_idle()
    api.get_mod_download_info_batch.assert_not_called()
    api.get_mod_requirements.assert_not_called()


@pytest.mark.parametrize("mode", ["retry", "redownload"])
def test_retried_and_redownloaded_intents_survive_restart_after_prior_terminal_status(
    isolated_db, tmp_path, monkeypatch, mode
):
    state_dir = tmp_path / "runtime"
    for key, value in {
        "nexus_download_fetch_queue_enabled": True,
        "nexus_download_fetch_window_seconds": 60,
        "nexus_download_fetch_start_paused": True,
        "auto_fetch_requirements_on_download": True,
        "refetch_requirements_on_update": False,
        "auto_tag_adult_content": False,
        "state": StateManager(state_dir),
    }.items():
        monkeypatch.setattr(config, key, value)
    monkeypatch.setattr(config, "get_game_download_dir", lambda _: tmp_path)
    api = Mock()
    api.get_mod_files.return_value = nexus_files_snapshot([nexus_file()])
    api.get_download_link.return_value = [{"URI": "https://example.test/test.zip"}]
    api.get_mod_download_info_batch.side_effect = lambda game, ids, **kwargs: {
        mid: {
            **({"metadata": nexus_metadata()} if mid in kwargs["metadata_ids"] else {}),
            **(
                {"requirements": {"requirements": [], "dlc_requirements": []}}
                if mid in kwargs["requirement_ids"]
                else {}
            ),
        }
        for mid in ids
    }
    isolated_db.save_categories("test_game", [{"category_id": 7, "name": "Test category"}])

    dl = DownloadManager(max_concurrent=0)
    try:
        with closing(ModManager(db=isolated_db)) as manager:
            manager.nexus_client = api
            manager.enable_nexus_fetch_queue()
            manager.nxm_service.downloader = dl
            manager.handle_nxm_url("nxm://test_game/mods/101/files/1")
            job = dl.get_jobs()[0]
            if mode == "retry":
                dl.cancel_job(job.mod_uid, job.file_id, job.game_domain)
                dl.retry_job(job)
            else:
                dl.cancel_job(job.mod_uid, job.file_id, job.game_domain)
                isolated_db.save_downloaded_archive(
                    "test_game", job.mod_uid, "1", "test.zip", 10, "", status="Error"
                )
                manager.handle_nxm_url("nxm://test_game/mods/101/files/1")
            uid = job.mod_uid
            assert manager.stop_nexus_fetch_queue()

        monkeypatch.setattr(config, "state", StateManager(state_dir))
        with closing(ModManager(db=isolated_db)) as restored_manager:
            restored_manager.nexus_client = api
            restored_queue = restored_manager.enable_nexus_fetch_queue()
            assert restored_queue.snapshot().pending == 1
            assert restored_queue.portions("test_game", uid) == {"metadata", "requirements"}
            restored_queue.fetch_now()
            assert restored_queue.wait_idle()
            assert restored_manager.db.has_mod_requirements_synced("test_game", uid)
    finally:
        dl.stop()


@pytest.mark.parametrize("explicit_false", [False, True])
def test_immediate_nxm_placeholder_does_not_suppress_adult_content_or_auto_tag(
    isolated_db, tmp_path, monkeypatch, explicit_false
):
    for key, value in {
        "nexus_download_fetch_queue_enabled": False,
        "auto_fetch_requirements_on_download": False,
        "auto_tag_adult_content": True,
    }.items():
        monkeypatch.setattr(config, key, value)
    monkeypatch.setattr(config, "get_game_download_dir", lambda _: tmp_path)
    identity = isolated_db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "101")
    )
    isolated_db.save_categories("test_game", [{"category_id": 7, "name": "Test category"}])
    isolated_db.save_mod_metadata(
        "test_game",
        identity.mod_uid,
        {
            "name": "Pending metadata",
            "contains_adult_content": False,
            "metadata_placeholder": True,
        },
    )
    if explicit_false:
        isolated_db.set_mod_adult_status("test_game", identity.mod_uid, False)

    api = Mock()
    api.get_mod_files.return_value = nexus_files_snapshot([nexus_file()])
    api.get_mod.return_value = dict(nexus_metadata(), contains_adult_content=True)
    api.get_download_link.return_value = [{"URI": "https://example.test/test.zip"}]
    dl = DownloadManager(max_concurrent=0)
    try:
        with closing(ModManager(db=isolated_db)) as manager:
            manager.nexus_client = api
            manager.nxm_service.downloader = dl
            manager.handle_nxm_url("nxm://test_game/mods/101/files/1")
        saved = isolated_db.get_mod_metadata("test_game", identity.mod_uid)
        assert bool(saved["contains_adult_content"]) is (not explicit_false)
        tags = isolated_db.get_tags_for_mod("test_game", identity.mod_uid)
        assert any(tag["tag_id"] == "system_adult" for tag in tags) is (not explicit_false)
    finally:
        dl.stop()


def test_retry_uses_live_queue_and_clears_deferred_when_queue_disabled(setup_queue, monkeypatch):
    manager, queue, _api, dl = setup_queue
    manager.handle_nxm_url("nxm://test_game/mods/101/files/1")
    job = dl.get_jobs()[0]
    assert job.deferred_information is True
    dl.cancel_job(job.mod_uid, job.file_id, job.game_domain)
    assert queue.snapshot().pending == 0

    monkeypatch.setattr(config, "nexus_download_fetch_queue_enabled", False)
    dl.retry_job(job)
    assert job.deferred_information is False
    assert queue.snapshot().pending == 0


def test_on_accepted_runs_outside_downloader_lock_and_rolls_back_on_error(tmp_path):
    from threading import Thread
    from uuid import uuid4

    dl = DownloadManager(max_concurrent=0)
    try:
        lock_states: list[bool] = []

        def check_unlocked(_job):
            acquired: list[bool] = []

            def probe():
                got = dl._lock.acquire(blocking=False)
                if got:
                    dl._lock.release()
                acquired.append(got)

            probe_thread = Thread(target=probe)
            probe_thread.start()
            probe_thread.join(5)
            lock_states.append(bool(acquired and acquired[0]))

        uid_1 = str(uuid4())
        uid_2 = str(uuid4())
        job = dl.queue_download(
            "test_game",
            uid_1,
            "1",
            "https://example.test/a.zip",
            download_dir=tmp_path,
            on_accepted=check_unlocked,
        )
        assert lock_states == [True]
        dl.cancel_job(job.mod_uid, job.file_id, job.game_domain)
        dl.retry_job(job)
        assert lock_states == [True, True]

        with pytest.raises(RuntimeError, match="rejected"):
            dl.queue_download(
                "test_game",
                uid_2,
                "2",
                "https://example.test/b.zip",
                download_dir=tmp_path,
                on_accepted=Mock(side_effect=RuntimeError("rejected")),
            )
        assert all(existing.mod_uid != uid_2 for existing in dl.get_jobs())
    finally:
        dl.stop()


def test_direct_update_on_manually_imported_local_file_registers_requirements(
    setup_queue, monkeypatch
):
    manager, queue, _api, dl = setup_queue
    monkeypatch.setattr("dunamodmanager.core.downloader.downloader", dl)
    identity = manager.db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "101")
    )
    manager.db.save_mod_metadata("test_game", identity.mod_uid, nexus_metadata())
    manager.db.save_local_file("test_game", identity.mod_uid, "manual.zip", "Downloaded")
    monkeypatch.setattr(config, "refetch_requirements_on_update", True)
    job = manager.download_mod("test_game", identity.mod_uid, "1")
    assert job is not None
    assert queue.portions("test_game", identity.mod_uid) == {"requirements"}


def test_remove_job_and_reset_release_fetch_queue_interests(setup_queue):
    manager, queue, _api, dl = setup_queue
    manager.handle_nxm_url("nxm://test_game/mods/101/files/1")
    manager.handle_nxm_url("nxm://test_game/mods/102/files/1")
    jobs = dl.get_jobs()
    assert len(jobs) == 2
    assert queue.snapshot().pending == 2

    dl.remove_job(jobs[0].mod_uid, jobs[0].file_id, jobs[0].game_domain)
    assert queue.snapshot().pending == 1
    assert not queue.portions(jobs[0].game_domain, jobs[0].mod_uid)
    assert queue.portions(jobs[1].game_domain, jobs[1].mod_uid)

    dl.reset()
    assert queue.snapshot().pending == 0
    assert not queue.portions(jobs[1].game_domain, jobs[1].mod_uid)
