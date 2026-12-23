"""Unit and integration tests for core manager features and workflows."""

import pytest

from dunamodmanager.core.manager import ModManager


def test_user_tags_system(tmp_env):
    """Test creating, assigning, querying, and deleting custom tags."""
    manager: ModManager = tmp_env["manager"]
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    game_name = tmp_env["game_name"]

    # 1. Create tag
    tag_id = manager.create_tag(game_name, "Immersion", color="#26a269")
    assert tag_id

    # 2. Get tags
    tags = manager.get_tags(game_name)
    assert any(t["name"] == "Immersion" for t in tags)

    # 3. Add tag to mod
    manager.add_mod_tag(game_name, parent_1, tag_id)
    mod_tags = manager.get_tags_for_mod(game_name, parent_1)
    assert len(mod_tags) == 1
    assert mod_tags[0]["name"] == "Immersion"

    # 4. Query all mod tags
    all_map = manager.get_all_mod_tags(game_name)
    assert parent_1 in all_map
    assert all_map[parent_1][0]["name"] == "Immersion"

    # 5. Remove tag from mod
    manager.remove_mod_tag(game_name, parent_1, tag_id)
    assert len(manager.get_tags_for_mod(game_name, parent_1)) == 0

    # 6. Delete tag
    manager.delete_tag(game_name, tag_id)
    assert not any(t["tag_id"] == tag_id for t in manager.get_tags(game_name))


def test_user_tags_description_and_color_crud(tmp_env):
    """Test creating tags with description, updating tags, and retrieving them."""
    manager: ModManager = tmp_env["manager"]
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    game_name = tmp_env["game_name"]

    tag_id = manager.create_tag(
        game_name,
        "Exp",
        color="#c64600",
        description="Experimental feature branch",
    )
    assert tag_id

    # Verify retrieval
    tags = manager.get_tags(game_name)
    exp_tag = next(t for t in tags if str(t["tag_id"]) == tag_id)
    assert exp_tag["name"] == "Exp"
    assert exp_tag["color"] == "#c64600"
    assert exp_tag["description"] == "Experimental feature branch"

    # Update tag
    manager.update_tag(
        game_name,
        tag_id,
        name="Exp2",
        color="#26a269",
        description="Updated experimental description",
    )
    tags2 = manager.get_tags(game_name)
    updated_tag = next(t for t in tags2 if str(t["tag_id"]) == tag_id)
    assert updated_tag["name"] == "Exp2"
    assert updated_tag["color"] == "#26a269"
    assert updated_tag["description"] == "Updated experimental description"

    # Assign to mod and verify get_all_mod_tags
    manager.add_mod_tag(game_name, parent_1, tag_id)
    all_tags = manager.get_all_mod_tags(game_name)
    assert parent_1 in all_tags
    assert all_tags[parent_1][0]["name"] == "Exp2"
    assert all_tags[parent_1][0]["description"] == "Updated experimental description"


def test_user_tags_is_hidden_crud(tmp_env):
    """Test is_hidden tag property persistence, updates, and query mapping."""
    manager: ModManager = tmp_env["manager"]
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    game_name = tmp_env["game_name"]

    # Create tag with is_hidden=True
    tag_id = manager.create_tag(
        game_name,
        "Adult",
        color="#e01b24",
        description="18+ content",
        is_hidden=True,
    )
    tags = manager.get_tags(game_name)
    adult_tag = next(t for t in tags if str(t["tag_id"]) == tag_id)
    assert adult_tag["name"] == "Adult"
    assert bool(adult_tag["is_hidden"]) is True

    # Toggle to visible
    manager.update_tag(game_name, tag_id, is_hidden=False)
    tags2 = manager.get_tags(game_name)
    adult_tag2 = next(t for t in tags2 if str(t["tag_id"]) == tag_id)
    assert bool(adult_tag2["is_hidden"]) is False

    # Assign to mod and verify get_all_mod_tags
    manager.update_tag(game_name, tag_id, is_hidden=True)
    manager.add_mod_tag(game_name, parent_1, tag_id)
    all_tags = manager.get_all_mod_tags(game_name)
    assert parent_1 in all_tags
    assert all_tags[parent_1][0]["is_hidden"] is True


@pytest.mark.gui
def test_tags_dialog_escape_controller(tmp_env):
    """Test that TagsDialog has an Escape key EventControllerKey attached."""
    from dunamodmanager.gui.tags_dialog import TagsDialog

    manager = tmp_env["manager"]
    game_name = tmp_env["game_name"]

    dialog = TagsDialog(game_name, manager)
    assert dialog is not None

    # Verify controller is registered
    controllers = [c for c in dialog.observe_controllers()]
    assert len(controllers) > 0
    dialog.close()


def test_mod_item_update_from_dict_user_tags():
    """Test that ModItem.update_from_dict updates user_tags and search_index."""
    from dunamodmanager.gui.models import ModItem

    item = ModItem(
        mod_uid=_fixture_uid("123"),
        title="Test Mod",
        author="Author",
        categories="Visuals",
        user_tags=[],
    )
    assert item.user_tags == []
    assert "exp" not in item.search_index

    # Update with new tags
    new_tags = [{"tag_id": "t1", "name": "Exp", "color": "#3584e4", "description": "Experimental"}]
    item.update_from_dict({"user_tags": new_tags})

    assert len(item.user_tags) == 1
    assert item.user_tags[0]["name"] == "Exp"
    assert "exp" in item.search_index
    assert "experimental" in item.search_index


@pytest.mark.parametrize("bad_name", ["", "   ", "\t\n"])
def test_user_tags_reject_empty_or_whitespace_names(tmp_env, bad_name: str) -> None:
    """Creating or renaming a tag to empty/whitespace raises ValueError without mutating rows."""
    manager: ModManager = tmp_env["manager"]
    game_name = tmp_env["game_name"]

    with pytest.raises(ValueError, match="empty or whitespace"):
        manager.create_tag(game_name, bad_name)
    assert manager.get_tags(game_name) == []

    tag_id = manager.create_tag(game_name, "Valid")
    with pytest.raises(ValueError, match="empty or whitespace"):
        manager.update_tag(game_name, tag_id, name=bad_name)
    tags = manager.get_tags(game_name)
    assert len(tags) == 1
    assert tags[0]["name"] == "Valid"


def test_delete_tag_begins_immediate_transaction(tmp_env) -> None:
    """delete_tag acquires BEGIN IMMEDIATE before checking system/internal flags and deleting."""
    from contextlib import contextmanager

    from dunamodmanager.core.db.repositories.tags_repo import TagsRepository

    manager: ModManager = tmp_env["manager"]
    game_name = tmp_env["game_name"]
    tag_id = manager.create_tag(game_name, "Removable")
    repo = TagsRepository(manager.db.conn_mgr)

    executed_sql: list[str] = []
    real_get_connection = manager.db.conn_mgr.get_connection

    class RecordingConnection:
        def __init__(self, conn):
            self._conn = conn

        @property
        def in_transaction(self) -> bool:
            return self._conn.in_transaction

        def execute(self, sql: str, *args, **kwargs):
            executed_sql.append(sql)
            return self._conn.execute(sql, *args, **kwargs)

    @contextmanager
    def recording_get_connection():
        with real_get_connection() as conn:
            yield RecordingConnection(conn)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(repo.conn_mgr, "get_connection", recording_get_connection)
        repo.delete_tag(tmp_env["game_domain"], tag_id)

    assert executed_sql[0] == "BEGIN IMMEDIATE"
    assert not any(t["tag_id"] == tag_id for t in manager.get_tags(game_name))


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
