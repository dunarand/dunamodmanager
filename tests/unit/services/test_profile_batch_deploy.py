"""Unit tests for asynchronous parallel profile batch deployment."""

import threading
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models import ModStatus
from dunamodmanager.core.services.batch_mod_service import BatchResult
from tests.unit.identity_support import seed_identity


@pytest.fixture
def profile_test_env(isolated_db, test_plugin):
    """Fixture providing isolated database, manager, and synthetic game."""
    db = isolated_db
    game_domain = test_plugin.domain_name

    for uid in (
        "8445745e-c524-5369-82cf-45014f45c4f3",
        "a8b1c891-2159-55c2-919c-25228e41aa91",
        "35da1d4a-91ed-581a-969f-ddbc7508e3d3",
    ):
        seed_identity(db, uid, game_domain)
    db.profiles.ensure_default_profile(game_domain)

    with ModManager(db=db) as manager:
        yield {
            "db": db,
            "manager": manager,
            "game_domain": game_domain,
            "game_name": test_plugin.display_name,
        }


class BatchManagerDouble(ModManager):
    def __init__(self):
        self.get_local_mods = MagicMock()
        self.disable_mods_batch = MagicMock()
        self.enable_mods_batch = MagicMock()
        self.stage_mods_batch = MagicMock()


def complete_batch(_game, mods, *, progress_callback, **_kwargs):
    for index, (_, title, _) in enumerate(mods, start=1):
        progress_callback(index, len(mods), title)
    return BatchResult(mods, [])


def test_apply_profile_loadout_uses_batch_services(profile_test_env):
    """Verify that apply_profile_loadout invokes batch methods on ModManager."""
    manager: ModManager = profile_test_env["manager"]
    game_name = profile_test_env["game_name"]

    # Create target profile with 2 enabled and 1 disabled
    manager.create_profile(game_name, "prof_target", "Target Profile")
    target_states = [
        {
            "mod_uid": "8445745e-c524-5369-82cf-45014f45c4f3",
            "file_name": "mod1.zip",
            "status": ModStatus.ENABLED,
        },
        {
            "mod_uid": "a8b1c891-2159-55c2-919c-25228e41aa91",
            "file_name": "mod2.zip",
            "status": ModStatus.ENABLED,
        },
        {
            "mod_uid": "35da1d4a-91ed-581a-969f-ddbc7508e3d3",
            "file_name": "mod3.zip",
            "status": ModStatus.DISABLED,
        },
    ]
    manager.profile_service.save_current_loadout_to_profile(game_name, "prof_target", target_states)

    mock_mgr = BatchManagerDouble()
    mock_mgr.get_local_mods.return_value = [
        {
            "mod_uid": "8445745e-c524-5369-82cf-45014f45c4f3",
            "title": "Mod 1",
            "active_file_name": "mod1.zip",
            "active_status": ModStatus.DOWNLOADED,
        },
        {
            "mod_uid": "a8b1c891-2159-55c2-919c-25228e41aa91",
            "title": "Mod 2",
            "active_file_name": "mod2.zip",
            "active_status": ModStatus.DOWNLOADED,
        },
        {
            "mod_uid": "35da1d4a-91ed-581a-969f-ddbc7508e3d3",
            "title": "Mod 3",
            "active_file_name": "mod3.zip",
            "active_status": ModStatus.ENABLED,
        },
    ]
    mock_mgr.disable_mods_batch.side_effect = complete_batch
    mock_mgr.enable_mods_batch.side_effect = complete_batch

    progress_events: list[tuple[int, int, str]] = []

    def _on_progress(current: int, total: int, title: str) -> None:
        progress_events.append((current, total, title))

    res = manager.profile_service.apply_profile_loadout(
        game_name, "prof_target", mock_mgr, progress_callback=_on_progress
    )

    assert res["enabled"] == 2
    assert res["disabled"] == 1
    mock_mgr.disable_mods_batch.assert_called_once()
    mock_mgr.enable_mods_batch.assert_called_once()
    assert progress_events == [(1, 3, "Mod 3"), (2, 3, "Mod 1"), (3, 3, "Mod 2")]


def test_apply_profile_loadout_cancellation_aborts_safely(profile_test_env):
    """Verify that setting cancel_token stops deployment and raises error."""
    manager: ModManager = profile_test_env["manager"]
    game_name = profile_test_env["game_name"]

    manager.create_profile(game_name, "prof_abort", "Abort Profile")
    target_states = [
        {
            "mod_uid": "8445745e-c524-5369-82cf-45014f45c4f3",
            "file_name": "mod1.zip",
            "status": ModStatus.ENABLED,
        },
    ]
    manager.profile_service.save_current_loadout_to_profile(game_name, "prof_abort", target_states)

    mock_mgr = BatchManagerDouble()
    mock_mgr.get_local_mods.return_value = [
        {
            "mod_uid": "8445745e-c524-5369-82cf-45014f45c4f3",
            "title": "Mod 1",
            "active_file_name": "mod1.zip",
            "active_status": ModStatus.DOWNLOADED,
        },
    ]

    cancel_token = threading.Event()
    cancel_token.set()  # Pre-cancelled

    progress = MagicMock()
    with pytest.raises(RuntimeError, match="Profile deployment cancelled by user"):
        manager.profile_service.apply_profile_loadout(
            game_name, "prof_abort", mock_mgr, cancel_token=cancel_token, progress_callback=progress
        )
    mock_mgr.disable_mods_batch.assert_not_called()
    mock_mgr.enable_mods_batch.assert_not_called()
    mock_mgr.stage_mods_batch.assert_not_called()
    progress.assert_not_called()


def test_update_local_files_status_batch_isolates_inactive_profiles(profile_test_env):
    """Verify that update_local_files_status_batch respects sync_profile_states=False."""
    db: DatabaseManager = profile_test_env["db"]
    game_domain = profile_test_env["game_domain"]

    # Active profile is default
    db.profiles.ensure_default_profile(game_domain)
    active_states_before = db.profiles.get_profile_states(game_domain, "default")
    assert len(active_states_before) == 0

    db.save_local_file(
        game_domain, "8445745e-c524-5369-82cf-45014f45c4f3", "test_file_1.zip", ModStatus.DOWNLOADED
    )

    # Batch update local files with sync_profile_states=False
    db.update_local_files_status_batch(
        game_domain,
        [("test_file_1.zip", ModStatus.ENABLED)],
        sync_profile_states=False,
    )

    # Local files table has the record
    assert db.get_local_file_status(game_domain, "test_file_1.zip") == ModStatus.ENABLED

    # But active profile states was NOT polluted!
    active_states_after = db.profiles.get_profile_states(game_domain, "default")
    assert len(active_states_after) == 0
