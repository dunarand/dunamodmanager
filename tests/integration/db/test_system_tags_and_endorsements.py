"""Tests for non-deletable system tags, adult content tagging, and Nexus endorsements/tracking."""

from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.manager import ModManager
from tests.integration.identity_helpers import mod_identity as _mod_identity


@pytest.fixture
def tags_repo(isolated_db):
    return isolated_db.tags


@pytest.fixture
def mods_repo(isolated_db):
    return isolated_db.mods


def test_system_tag_creation_and_non_deletable(tags_repo):
    game_id = "test_game"

    # Create normal tag
    user_tag_id = tags_repo.create_tag(game_id, "Gameplay", "#3584e4")
    # Create system tag
    sys_tag_id = tags_repo.create_tag(game_id, "SystemTag", "#e01b24", is_system=True)

    tags = tags_repo.get_tags(game_id)
    tag_map = {t["tag_id"]: t for t in tags}

    assert user_tag_id in tag_map
    assert sys_tag_id in tag_map
    assert tag_map[user_tag_id]["is_system"] == 0
    assert tag_map[sys_tag_id]["is_system"] == 1

    # Normal tag can be renamed and deleted
    tags_repo.update_tag(game_id, user_tag_id, name="Renamed Gameplay")
    tags_repo.delete_tag(game_id, user_tag_id)
    assert not any(t["tag_id"] == user_tag_id for t in tags_repo.get_tags(game_id))

    # System tag cannot be deleted
    with pytest.raises(ValueError, match="Cannot delete system tag"):
        tags_repo.delete_tag(game_id, sys_tag_id)

    # System tag cannot be renamed
    with pytest.raises(ValueError, match="Cannot rename system tag"):
        tags_repo.update_tag(game_id, sys_tag_id, name="New Name")

    # System tag can have color or description updated
    tags_repo.update_tag(game_id, sys_tag_id, color="#00ff00", description="Updated description")
    tags = tags_repo.get_tags(game_id)
    updated_sys = next(t for t in tags if t["tag_id"] == sys_tag_id)
    assert updated_sys["color"] == "#00ff00"
    assert updated_sys["description"] == "Updated description"


def test_ensure_system_tag(tags_repo):
    game_id = "another_game"
    tags_repo.ensure_system_tag(game_id, "system_adult", "Adult", "#e01b24", "Adult mods")

    tags = tags_repo.get_tags(game_id)
    assert len(tags) == 1
    assert tags[0]["tag_id"] == "system_adult"
    assert tags[0]["name"] == "Adult"
    assert tags[0]["is_system"] == 1

    # Calling again is idempotent
    tags_repo.ensure_system_tag(game_id, "system_adult", "Adult", "#e01b24", "Adult mods")
    tags = tags_repo.get_tags(game_id)
    assert len(tags) == 1


def test_get_all_mod_tags_includes_is_system(tags_repo):
    parent_1 = _mod_identity(tags_repo.conn_mgr, "test_game", "100")
    game_id = "test_game"
    tags_repo.ensure_system_tag(game_id, "system_adult", "Adult")
    user_tag = tags_repo.create_tag(game_id, "Custom", "#112233")

    tags_repo.add_mod_tag(game_id, parent_1, "system_adult")
    tags_repo.add_mod_tag(game_id, parent_1, user_tag)

    all_tags = tags_repo.get_all_mod_tags_for_game(game_id)
    assert parent_1 in all_tags
    tags_101 = {t["tag_id"]: t for t in all_tags[parent_1]}

    assert tags_101["system_adult"]["is_system"] is True
    assert tags_101[user_tag]["is_system"] is False


def test_mod_metadata_adult_flag(mods_repo):
    parent_1 = _mod_identity(mods_repo.conn_mgr, "test_game", "100")
    game_id = "test_game"
    mod_uid = parent_1

    mods_repo.save_mod_metadata(
        game_id,
        mod_uid,
        {
            "name": "Adult Mod",
            "version": "1.0",
            "contains_adult_content": True,
        },
    )

    assert mods_repo.is_mod_adult(game_id, mod_uid) is True

    # Update adult status to False
    mods_repo.set_mod_adult_status(game_id, mod_uid, False)
    assert mods_repo.is_mod_adult(game_id, mod_uid) is False

    # Update back to True
    mods_repo.set_mod_adult_status(game_id, mod_uid, True)
    assert mods_repo.is_mod_adult(game_id, mod_uid) is True


def test_mod_manager_adult_facade(tmp_path, monkeypatch, request):
    from dunamodmanager.core.config import config

    monkeypatch.setattr(config, "db_path", tmp_path / "dmm.sqlite")
    manager = ModManager()
    request.addfinalizer(manager.close)
    parent_1 = _mod_identity(manager.db, "test_game", "100")

    game_name = "test_game"
    mod_uid = parent_1

    # Set as adult
    manager.set_mod_adult_status(game_name, mod_uid, True)
    assert manager.is_mod_adult(game_name, mod_uid) is True
    tags = manager.get_tags_for_mod(game_name, mod_uid)
    assert any(t["tag_id"] == "system_adult" for t in tags)

    # Unset as adult
    manager.set_mod_adult_status(game_name, mod_uid, False)
    assert manager.is_mod_adult(game_name, mod_uid) is False
    tags = manager.get_tags_for_mod(game_name, mod_uid)
    assert not any(t["tag_id"] == "system_adult" for t in tags)


def test_mod_manager_endorse_and_track_facades(monkeypatch, request):
    manager = ModManager()
    request.addfinalizer(manager.close)
    parent_1 = _mod_identity(manager.db, "test_game", "123")
    manager.api = MagicMock()

    manager.api.endorse_mod.return_value = {"status": "endorsed"}
    manager.api.abstain_mod.return_value = {"status": "abstained"}
    manager.api.track_mod.return_value = {"status": "tracked"}
    manager.api.untrack_mod.return_value = {"status": "untracked"}

    res1 = manager.endorse_mod("test_game", parent_1, "1.0")
    manager.api.endorse_mod.assert_called_once_with("test_game", 123, "1.0")
    assert res1 == {"status": "endorsed"}

    res2 = manager.abstain_mod("test_game", parent_1, "1.0")
    manager.api.abstain_mod.assert_called_once_with("test_game", 123, "1.0")
    assert res2 == {"status": "abstained"}

    res3 = manager.track_mod("test_game", parent_1)
    manager.api.track_mod.assert_called_once_with("test_game", 123)
    assert res3 == {"status": "tracked"}

    res4 = manager.untrack_mod("test_game", parent_1)
    manager.api.untrack_mod.assert_called_once_with("test_game", 123)
    assert res4 == {"status": "untracked"}
