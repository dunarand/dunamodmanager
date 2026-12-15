"""Unit tests for modular DB repositories (profiles, tags, updates, requirements)."""

from pathlib import Path

import pytest

from dunamodmanager.core.db.manager import DatabaseManager
from tests.integration.identity_helpers import mod_identity as _mod_identity


def test_profiles_repository(tmp_path: Path, request):
    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    game_id = "test_game"

    # Create profile
    db.profiles.create_profile(game_id, "profile_a", "Profile A")
    db.profiles.create_profile(game_id, "vanilla_plus", "Vanilla Plus")

    profiles = db.profiles.get_profiles(game_id)
    assert len(profiles) == 2

    # Activate profile
    db.profiles.set_active_profile(game_id, "vanilla_plus")
    active = db.profiles.get_active_profile(game_id)
    assert active is not None
    assert active["profile_id"] == "vanilla_plus"

    # Save state
    db.profiles.save_profile_state(
        game_id,
        "vanilla_plus",
        [
            {"mod_uid": parent_1, "file_name": "mod1.zip", "status": "Enabled"},
            {"mod_uid": parent_2, "file_name": "mod2.zip", "status": "Downloaded"},
        ],
    )
    states = db.profiles.get_profile_states(game_id, "vanilla_plus")
    assert len(states) == 2

    # Delete default profile is guarded
    with pytest.raises(ValueError, match="Cannot delete the default profile"):
        db.profiles.delete_profile(game_id, "default")

    # Delete active profile is guarded
    with pytest.raises(ValueError, match="Cannot delete the active profile"):
        db.profiles.delete_profile(game_id, "vanilla_plus")

    # Delete inactive profile succeeds
    db.profiles.delete_profile(game_id, "profile_a")
    assert len(db.profiles.get_profiles(game_id)) == 1


def test_tags_repository(tmp_path: Path, request):
    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    parent_3 = _mod_identity(db, "test_game", "102")
    game_id = "test_game"

    # Create tags
    tag_id1 = db.tags.create_tag(game_id, "Graphics", "#e01b24")
    tag_id2 = db.tags.create_tag(game_id, "Gameplay", "#2ec27e")

    tags = db.tags.get_tags(game_id)
    assert len(tags) == 2

    # Assign tag
    db.tags.add_mod_tag(game_id, parent_1, tag_id1)
    db.tags.add_mod_tag(game_id, parent_1, tag_id2)

    mod_tags = db.tags.get_tags_for_mod(game_id, parent_1)
    assert len(mod_tags) == 2

    all_tags = db.tags.get_all_mod_tags_for_game(game_id)
    assert parent_1 in all_tags
    assert len(all_tags[parent_1]) == 2

    # Remove tag
    db.tags.remove_mod_tag(game_id, parent_1, tag_id1)
    mod_tags_after = db.tags.get_tags_for_mod(game_id, parent_1)
    assert len(mod_tags_after) == 1

    # Batch assign tag to multiple mods
    db.tags.add_mod_tags_batch(game_id, [parent_1, parent_2, parent_3], tag_id1)
    assert len(db.tags.get_tags_for_mod(game_id, parent_1)) == 2
    assert len(db.tags.get_tags_for_mod(game_id, parent_2)) == 1
    assert len(db.tags.get_tags_for_mod(game_id, parent_3)) == 1

    # Batch remove tag from multiple mods
    db.tags.remove_mod_tags_batch(game_id, [parent_1, parent_2], tag_id1)
    assert len(db.tags.get_tags_for_mod(game_id, parent_1)) == 1
    assert len(db.tags.get_tags_for_mod(game_id, parent_2)) == 0
    assert len(db.tags.get_tags_for_mod(game_id, parent_3)) == 1


def test_updates_repository(tmp_path: Path, request):
    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    game_id = "test_game"

    assert db.updates.is_mod_update_ignored(game_id, parent_1) is False

    # Ignore specific version
    db.updates.set_mod_update_ignored(game_id, parent_1, ignored_version="2.1.0")
    assert db.updates.is_mod_update_ignored(game_id, parent_1, "2.1.0") is True
    assert db.updates.is_mod_update_ignored(game_id, parent_1, "2.2.0") is False

    # Ignore all versions
    db.updates.set_mod_update_ignored(game_id, parent_1, ignored_version="")
    assert db.updates.is_mod_update_ignored(game_id, parent_1, "9.9.9") is True

    # Unignore
    db.updates.set_mod_update_ignored(game_id, parent_1, ignored=False)
    assert db.updates.is_mod_update_ignored(game_id, parent_1) is False
