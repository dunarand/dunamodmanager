import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.core.manager import ModManager


@pytest.mark.parametrize("operation", ["stage", "unstage", "enable", "disable"])
def test_batch_operation_reports_internal_type_error_without_retry(operation, test_plugin, request):
    manager = ModManager()
    request.addfinalizer(manager.close)
    game = test_plugin.domain_name
    uid = _mod_identity(manager.db, game, "100")
    item = SimpleNamespace(mod_uid=uid, title="Test Mod", active_file_name="test_mod.zip")
    manager.db.save_local_file(game, uid, item.active_file_name, "Enabled")
    failure = TypeError("internal operation failure")
    with patch.object(manager, f"{operation}_mod", side_effect=failure) as worker:
        result = getattr(manager, f"{operation}_mods_batch")(game, [item], max_workers=1)
    assert not result.successful
    assert len(result.failed) == 1
    assert result.failed[0] == (item, failure)
    worker.assert_called_once()


def test_stage_mods_batch_progress_and_cancel(request) -> None:
    manager = ModManager()
    request.addfinalizer(manager.close)
    items = [
        MagicMock(
            mod_uid=_mod_identity(manager.db, "test_game", str(i + 100)),
            title=f"Mod {i}",
            active_file_name=f"file_{i}.zip",
        )
        for i in range(10)
    ]

    for item in items:
        manager.db.save_local_file("test_game", item.mod_uid, item.active_file_name, "Disabled")

    progress_reports = []

    def on_progress(cur, total, title):
        progress_reports.append((cur, total, title))

    cancel_token = threading.Event()

    def mock_stage_mod(
        game_name, mod_uid, title, file_name, *, skip_db=False, profile_id=None, staging_index=None
    ):
        if mod_uid == items[2].mod_uid:
            cancel_token.set()
        return []

    with patch.object(manager, "stage_mod", side_effect=mock_stage_mod):
        res = manager.stage_mods_batch(
            "Test Game",
            items,
            max_workers=1,
            progress_callback=on_progress,
            cancel_token=cancel_token,
        )

        assert len(progress_reports) > 0
        assert cancel_token.is_set()
        # Should have stopped before completing all 10 items
        assert len(res.successful) < 10


def test_unstage_mods_batch_progress_and_cancel(request) -> None:
    manager = ModManager()
    request.addfinalizer(manager.close)
    items = [
        MagicMock(
            mod_uid=_mod_identity(manager.db, "test_game", str(i + 100)),
            title=f"Mod {i}",
            active_file_name=f"file_{i}.zip",
        )
        for i in range(10)
    ]

    for item in items:
        manager.db.save_local_file("test_game", item.mod_uid, item.active_file_name, "Disabled")

    progress_reports = []

    def on_progress(cur, total, title):
        progress_reports.append((cur, total, title))

    cancel_token = threading.Event()

    def mock_unstage_mod(
        game_name,
        mod_uid,
        title,
        file_name,
        *,
        skip_db=False,
        staging_index=None,
        profile_id=None,
        clear_conflict_cache=True,
        is_disabled=None,
    ):
        if mod_uid == items[2].mod_uid:
            cancel_token.set()

    with patch.object(manager, "unstage_mod", side_effect=mock_unstage_mod):
        res = manager.unstage_mods_batch(
            "Test Game",
            items,
            max_workers=1,
            progress_callback=on_progress,
            cancel_token=cancel_token,
        )

        assert len(progress_reports) > 0
        assert cancel_token.is_set()
        assert len(res.successful) < 10


def test_parallel_requirements_sync_cancel(request) -> None:
    manager = ModManager()
    request.addfinalizer(manager.close)
    mods = [{"mod_uid": _fixture_uid(str(i)), "title": f"Mod {i}"} for i in range(10)]
    cancel_token = threading.Event()

    def mock_fetch(game_name, mod_uid):
        if mod_uid == _fixture_uid("2"):
            cancel_token.set()

    with patch.object(manager, "fetch_and_store_mod_requirements", side_effect=mock_fetch):
        successful, failed_count, _ = manager._run_parallel_requirements_sync(
            "Test Game",
            mods,
            max_workers=1,
            cancel_token=cancel_token,
        )
        assert cancel_token.is_set()
        assert (successful + failed_count) < 10


def _fixture_uid(label):
    from uuid import NAMESPACE_URL, uuid5

    return str(uuid5(NAMESPACE_URL, "dmm-test:" + label))


def _mod_identity(database, game_domain, provider_id):
    """Allocate fixture parents through the real identity registry."""
    from dunamodmanager.core.db.repositories.mod_identities_repo import ModIdentitiesRepository
    from dunamodmanager.core.models.enums import ModSourceType
    from dunamodmanager.core.models.mod_identity import ProviderModReference

    connection = getattr(database, "conn_mgr", database)
    return (
        ModIdentitiesRepository(connection)
        .get_or_create(ProviderModReference(game_domain, ModSourceType.NEXUS, provider_id))
        .mod_uid
    )
