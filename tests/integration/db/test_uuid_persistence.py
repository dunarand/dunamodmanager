"""UUID relationships, isolation, and rollback on the current baseline schema."""

import sqlite3
from uuid import UUID, uuid4

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.db import DatabaseManager
from dunamodmanager.core.models import (
    ModIdentity,
    ModSourceType,
    ProviderModReference,
    StagingRecipe,
)
from dunamodmanager.core.models.tool import Tool
from tests.integration.identity_helpers import local_mod_identity


def _mod(
    db: DatabaseManager,
    raw_id: str = "100",
    game: str = "test_game",
    source: ModSourceType = ModSourceType.NEXUS,
) -> ModIdentity:
    return db.identities.get_or_create(ProviderModReference(game, source, raw_id))


def _populate(db: DatabaseManager, mod: ModIdentity, dependency: ModIdentity) -> None:
    """Create owned state through the actual repositories, including optional metadata."""
    game, uid = mod.game_domain, mod.mod_uid
    db.save_mod_metadata(game, uid, {"name": "Synthetic Mod", "version": "1"})
    db.save_mod_files(
        game,
        uid,
        [{"file_id": "10", "name": "File", "version": "1"}],
        [
            {"old_file_id": "9", "new_file_id": "10"},
        ],
    )
    db.save_local_file(game, uid, "mod.zip", "Enabled")
    db.save_downloaded_archive(game, uid, "10", "mod.zip", 100, "test_hash")
    db.set_active_file(game, uid, "Synthetic Mod", "mod.zip")
    db.set_mod_repair_ignored(game, uid)
    db.updates.set_mod_update_ignored(game, uid, "2")
    db.save_mod_requirements(
        game,
        uid,
        [{"req_mod_uid": dependency.mod_uid}],
        [
            {"dlc_id": "test_dlc", "dlc_name": "Test DLC"},
        ],
    )
    db.add_custom_mod_requirement(game, uid, dependency.mod_uid, "Required Mod")
    db.set_requirement_override(game, uid, dependency.mod_uid, is_optional=True)
    db.set_framework_override(game, uid, True)
    db.profiles.create_profile(game, "test_profile", "Test Profile")
    db.profiles.save_profile_state(
        game,
        "test_profile",
        [
            {"mod_uid": uid, "file_name": "mod.zip", "status": "Enabled"},
        ],
    )
    tag = db.tags.create_tag(game, "Test Tag")
    db.tags.add_mod_tag(game, uid, tag)
    db.deploy_order.set_mod_order(game, "test_profile", uid, 1000)
    db.deploy_order.set_plugin_load_orders(
        game,
        "test_profile",
        [
            ("test_plugin.esp", 0, 1, uid, "BODY"),
        ],
    )
    db.overwrites.set_mod_overwrite(game, "test_profile", uid, dependency.mod_uid)
    db.recipes.save_recipe(StagingRecipe(game, uid))
    db.tools.save_tool(Tool("test_tool", game, "Tool", "/test/tool", mod_uid=uid))
    db.record_activities(
        [
            {
                "game_id": game,
                "mod_uid": uid,
                "file_id": "10",
                "mod_title": "Synthetic Mod",
                "file_name": "mod.zip",
            }
        ]
    )


def test_files_and_local_state_do_not_require_fetched_metadata(
    isolated_db: DatabaseManager,
) -> None:
    db = isolated_db
    mod = _mod(db)
    db.save_mod_files(mod.game_domain, mod.mod_uid, [{"file_id": "10", "name": "File"}])
    db.save_local_file(mod.game_domain, mod.mod_uid, "mod.zip")

    assert db.get_mod_metadata(mod.game_domain, mod.mod_uid) is None
    assert db.get_mod_files_all(mod.game_domain, mod.mod_uid)[0]["file_id"] == "10"
    assert db.count_local_files_for_mod(mod.game_domain, mod.mod_uid) == 1


def test_matching_provider_and_file_ids_remain_isolated(isolated_db: DatabaseManager) -> None:
    db = isolated_db
    mods = [
        _mod(db, game="test_game_a"),
        _mod(db, game="test_game_b"),
        _mod(db, "team/package", "test_game_a", ModSourceType.THUNDERSTORE),
        _mod(db, "team/package", "test_game_a", ModSourceType.GITHUB),
    ]
    for index, mod in enumerate(mods):
        db.save_mod_metadata(mod.game_domain, mod.mod_uid, {"name": f"Mod {index}"})
        db.save_mod_files(mod.game_domain, mod.mod_uid, [{"file_id": "10", "version": str(index)}])
        db.save_downloaded_archive(mod.game_domain, mod.mod_uid, "10", f"{index}.zip", 1, "hash")
    for index, mod in enumerate(mods):
        metadata = db.get_mod_metadata(mod.game_domain, mod.mod_uid)
        assert metadata is not None and metadata["name"] == f"Mod {index}"
        assert metadata["source"] == mod.source
        assert metadata["provider_mod_id"] == mod.provider_mod_id
        assert db.get_mod_files_all(mod.game_domain, mod.mod_uid)[0]["version"] == str(index)
        assert (
            db.get_downloaded_archive_filename(mod.game_domain, mod.mod_uid, "10") == f"{index}.zip"
        )


@pytest.mark.parametrize("bad_parent", ["100", "", "00000000-0000-4000-8000-000000000001"])
def test_unknown_parents_cannot_enter_metadata_or_files(
    isolated_db: DatabaseManager,
    bad_parent: str,
) -> None:
    db = isolated_db
    with pytest.raises(sqlite3.IntegrityError):
        db.save_mod_metadata("test_game", bad_parent, {"name": "Invalid"})
    with pytest.raises(sqlite3.IntegrityError):
        db.save_mod_files("test_game", bad_parent, [{"file_id": "10"}])
    with db.get_connection() as conn:
        assert conn.execute("SELECT count(*) FROM mod_metadata").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM mod_files").fetchone()[0] == 0


def test_valid_uuid_cannot_be_written_under_another_game(isolated_db: DatabaseManager) -> None:
    db = isolated_db
    mod = _mod(db)
    db.save_mod_metadata(mod.game_domain, mod.mod_uid, {"name": "Original"})
    with pytest.raises(sqlite3.IntegrityError):
        db.save_local_file("other_game", mod.mod_uid, "mod.zip")
    with pytest.raises(sqlite3.IntegrityError):
        db.save_mod_metadata("other_game", mod.mod_uid, {"name": "Wrong Game"})
    assert db.get_mod_metadata(mod.game_domain, mod.mod_uid)["name"] == "Original"
    assert db.count_local_files_for_mod(mod.game_domain, mod.mod_uid) == 0


def test_download_history_uses_source_fields_instead_of_uuid_format(
    isolated_db: DatabaseManager,
) -> None:
    db = isolated_db
    upstream = _mod(db)
    local = local_mod_identity(db, upstream.game_domain)
    for mod in (upstream, local):
        db.save_downloaded_archive(mod.game_domain, mod.mod_uid, "10", "mod.zip", 100, "hash")
    history = db.get_download_history()
    assert len(history) == 1 and history[0]["mod_uid"] == upstream.mod_uid
    assert db.get_download_history_stats() == (1, 100)


def test_metadata_batch_scope_failure_rolls_back_prior_updates(
    isolated_db: DatabaseManager,
) -> None:
    db = isolated_db
    first, second = _mod(db), _mod(db, "200")
    db.save_mod_metadata(first.game_domain, first.mod_uid, {"name": "Original"})
    db.save_mod_metadata(second.game_domain, second.mod_uid, {"name": "Other Original"})
    with pytest.raises(sqlite3.IntegrityError):
        db.save_mod_metadata_batch(
            [
                (first.game_domain, first.mod_uid, {"name": "Changed"}),
                ("other_game", second.mod_uid, {"name": "Wrong Game"}),
            ]
        )
    assert db.get_mod_metadata(first.game_domain, first.mod_uid)["name"] == "Original"
    assert db.get_mod_metadata(second.game_domain, second.mod_uid)["name"] == "Other Original"


def test_duplicate_file_batch_rolls_back_previous_records(isolated_db: DatabaseManager) -> None:
    db = isolated_db
    mod = _mod(db)
    db.save_mod_files(mod.game_domain, mod.mod_uid, [{"file_id": "original", "version": "1"}])
    with pytest.raises(sqlite3.IntegrityError):
        db.save_mod_files(mod.game_domain, mod.mod_uid, [{"file_id": "10"}, {"file_id": "10"}])
    assert [row["file_id"] for row in db.get_mod_files_all(mod.game_domain, mod.mod_uid)] == [
        "original"
    ]


def test_dependency_stubs_are_unresolved_until_they_have_local_files(
    isolated_db: DatabaseManager,
) -> None:
    db = isolated_db
    parent, required = _mod(db), _mod(db, "200")
    game = parent.game_domain
    db.save_mod_requirements(game, parent.mod_uid, [{"req_mod_uid": required.mod_uid}])
    assert db.get_mod_requirements(game, parent.mod_uid)[0]["req_mod_uid"] == required.mod_uid
    assert {row["mod_uid"] for row in db.get_all_unresolved_external_requirements(game)} == {
        required.mod_uid,
    }
    db.save_local_file(game, required.mod_uid, "required.zip")
    assert db.get_all_unresolved_external_requirements(game) == []
    db.delete_mod(game, required.mod_uid)
    assert {row["mod_uid"] for row in db.get_all_unresolved_external_requirements(game)} == {
        required.mod_uid,
    }
    assert db.get_mod_requirements(game, parent.mod_uid)[0]["req_mod_uid"] == required.mod_uid
    assert (
        db.identities.get_or_create(
            ProviderModReference(game, required.source, required.provider_mod_id or "")
        ).mod_uid
        == required.mod_uid
    )


@pytest.mark.parametrize("bad_target", ["200", "00000000-0000-4000-8000-000000000002"])
def test_invalid_dependency_refresh_preserves_prior_graph(
    isolated_db: DatabaseManager,
    bad_target: str,
) -> None:
    db = isolated_db
    parent, required = _mod(db), _mod(db, "200")
    db.save_mod_requirements(
        parent.game_domain, parent.mod_uid, [{"req_mod_uid": required.mod_uid}]
    )
    expected_error = ValueError if bad_target == "200" else sqlite3.IntegrityError
    with pytest.raises(expected_error):
        db.save_mod_requirements(parent.game_domain, parent.mod_uid, [{"req_mod_uid": bad_target}])
    assert (
        db.get_mod_requirements(parent.game_domain, parent.mod_uid)[0]["req_mod_uid"]
        == required.mod_uid
    )


def test_custom_requirement_batch_is_atomic(isolated_db: DatabaseManager) -> None:
    db = isolated_db
    parent, required = _mod(db), _mod(db, "200")
    with pytest.raises(sqlite3.IntegrityError):
        db.add_custom_mod_requirements_batch(
            parent.game_domain,
            [parent.mod_uid, str(uuid4())],
            required.mod_uid,
        )
    assert db.get_custom_mod_requirements(parent.game_domain, parent.mod_uid) == []


def test_referenced_identity_cannot_be_destroyed_while_dependents_need_it(
    isolated_db: DatabaseManager,
) -> None:
    db = isolated_db
    parent, required = _mod(db), _mod(db, "200")
    db.save_mod_requirements(
        parent.game_domain, parent.mod_uid, [{"req_mod_uid": required.mod_uid}]
    )
    with pytest.raises(sqlite3.IntegrityError), db.get_connection() as conn:
        conn.execute("DELETE FROM mod_identities WHERE mod_uid = ?", (required.mod_uid,))
    assert db.identities.get(required.mod_uid) == required
    assert db.get_mod_requirements(parent.game_domain, parent.mod_uid)


def test_deleted_requirement_override_survives_provider_refresh(
    isolated_db: DatabaseManager,
) -> None:
    db = isolated_db
    parent, required = _mod(db), _mod(db, "200")
    data = [{"req_mod_uid": required.mod_uid}]
    db.save_mod_requirements(parent.game_domain, parent.mod_uid, data)
    db.delete_requirement(parent.game_domain, parent.mod_uid, required.mod_uid)
    db.save_mod_requirements(parent.game_domain, parent.mod_uid, data)
    assert db.get_mod_requirements(parent.game_domain, parent.mod_uid) == []


def test_alias_scope_and_missing_replacements_do_not_hide_requirements(
    isolated_db: DatabaseManager,
) -> None:
    db = isolated_db
    parent, required, replacement = _mod(db), _mod(db, "200"), _mod(db, "300")
    game = parent.game_domain
    db.save_mod_requirements(game, parent.mod_uid, [{"req_mod_uid": required.mod_uid}])
    db.set_dependency_alias(game, required.mod_uid, replacement.mod_uid)
    db.set_dependency_alias(game, required.mod_uid, replacement.mod_uid)
    aliases = db.get_dependency_aliases(game)
    assert len(aliases) == 1 and aliases[0]["scoped_mod_uid"] is None
    assert db.get_all_unresolved_external_requirements(game)
    db.save_local_file(game, replacement.mod_uid, "replacement.zip")
    assert db.get_all_unresolved_external_requirements(game) == []
    db.remove_dependency_alias(game, required.mod_uid)
    assert db.get_all_unresolved_external_requirements(game)
    db.set_requirement_override(
        game, parent.mod_uid, required.mod_uid, replacement_mod_uid=replacement.mod_uid
    )
    assert db.get_all_unresolved_external_requirements(game) == []
    db.delete_mod(game, replacement.mod_uid)
    assert {row["mod_uid"] for row in db.get_all_unresolved_external_requirements(game)} == {
        replacement.mod_uid,
    }


def test_cross_game_alias_failure_preserves_existing_mapping(isolated_db: DatabaseManager) -> None:
    db = isolated_db
    required, replacement, wrong_game = _mod(db), _mod(db, "200"), _mod(db, game="other_game")
    db.set_dependency_alias(required.game_domain, required.mod_uid, replacement.mod_uid)
    with pytest.raises(sqlite3.IntegrityError):
        db.set_dependency_alias(required.game_domain, required.mod_uid, wrong_game.mod_uid)
    assert (
        db.get_dependency_aliases(required.game_domain)[0]["target_mod_uid"] == replacement.mod_uid
    )


def test_scoped_alias_does_not_satisfy_a_different_parent(isolated_db: DatabaseManager) -> None:
    db = isolated_db
    parent, second, required, replacement = [
        _mod(db, str(number)) for number in (100, 200, 300, 400)
    ]
    game = parent.game_domain
    for mod in (parent, second):
        db.save_mod_requirements(game, mod.mod_uid, [{"req_mod_uid": required.mod_uid}])
    db.save_local_file(game, replacement.mod_uid, "replacement.zip")
    db.set_dependency_alias(
        game, required.mod_uid, replacement.mod_uid, is_global=False, scoped_mod_uid=parent.mod_uid
    )
    assert db.get_all_unresolved_external_requirements(game)
    db.set_dependency_alias(
        game, required.mod_uid, replacement.mod_uid, is_global=False, scoped_mod_uid=second.mod_uid
    )
    assert db.get_all_unresolved_external_requirements(game) == []


def test_activity_ids_isolate_same_file_ids_across_mods_and_games(
    isolated_db: DatabaseManager,
) -> None:
    db = isolated_db
    mods = [_mod(db), _mod(db, "200"), _mod(db, game="other_game")]
    activities = [
        {
            "game_id": mod.game_domain,
            "mod_uid": mod.mod_uid,
            "file_id": "10",
            "file_name": "mod.zip",
            "mod_title": "Test Mod",
        }
        for mod in mods
    ]
    assert db.record_activities(activities) == len(mods)
    assert db.record_activities(activities) == 0
    feed = db.get_activity_feed("test_game", limit=0)
    assert len(feed) == 2
    activity_uid = feed[0]["activity_uid"]
    assert UUID(activity_uid).version == 4
    assert db.dismiss_activity(activity_uid)
    assert len(db.get_activity_feed("test_game", limit=0)) == 1
    assert len(db.get_activity_feed("other_game", limit=0)) == 1
    assert db.delete_activities([activity_uid]) == 1
    assert db.get_known_activity_keys("other_game") == {(mods[2].mod_uid, "10")}


def test_activity_batch_failure_rolls_back_earlier_entries(isolated_db: DatabaseManager) -> None:
    db = isolated_db
    mod = _mod(db)
    with pytest.raises(sqlite3.IntegrityError):
        db.record_activities(
            [
                {"game_id": mod.game_domain, "mod_uid": mod.mod_uid, "file_id": "10"},
                {"game_id": mod.game_domain, "mod_uid": str(uuid4()), "file_id": "11"},
            ]
        )
    assert db.get_known_activity_keys(mod.game_domain) == set()


def test_recipe_variants_share_parent_uuid_and_resolve_profile_overrides(
    isolated_db: DatabaseManager,
) -> None:
    db = isolated_db
    mod, other = _mod(db), _mod(db, "200")
    game, uid = mod.game_domain, mod.mod_uid
    variant = StagingRecipe.make_variant_key("Component A", "a.zip")
    default = StagingRecipe(game, uid, variant_key=variant, source_archive_name="a.zip")
    override = StagingRecipe(
        game,
        uid,
        profile_id="test_profile",
        variant_key=variant,
        source_archive_name="a.zip",
        excluded_patterns=["skip.txt"],
    )
    db.recipes.save_recipe(default)
    db.recipes.save_recipe(override)
    db.recipes.save_recipe(
        StagingRecipe(
            game,
            uid,
            variant_key=StagingRecipe.make_variant_key("Component B", "b.zip"),
            source_archive_name="b.zip",
        )
    )
    db.recipes.save_recipe(StagingRecipe(game, other.mod_uid))
    resolved = db.recipes.resolve_active_recipe(game, uid, "test_profile", "Component A", "a.zip")
    assert resolved is not None and resolved.mod_uid == uid
    assert resolved.excluded_patterns == ["skip.txt"]
    assert len(db.recipes.get_all_recipes_for_mod(game, uid)) == 3
    assert db.recipes.delete_recipe(game, uid, "test_profile", variant)
    fallback = db.recipes.resolve_active_recipe(game, uid, "test_profile", "Component A", "a.zip")
    assert fallback is not None and fallback.excluded_patterns == []
    assert db.recipes.delete_all_mod_recipes(game, uid) == 2
    assert db.recipes.get_recipe(game, other.mod_uid) is not None


def test_recipe_facade_preserves_variant_selection(isolated_db: DatabaseManager) -> None:
    db = isolated_db
    mod = _mod(db)
    key = StagingRecipe.make_variant_key(title="Component", file_name="mod.zip")
    db.save_staging_recipe(StagingRecipe(mod.game_domain, mod.mod_uid, variant_key=key))
    assert db.get_staging_recipe(mod.game_domain, mod.mod_uid) is None
    recipe = db.get_staging_recipe(mod.game_domain, mod.mod_uid, variant_key=key)
    assert recipe is not None and recipe.variant_key == key
    assert db.delete_staging_recipe(mod.game_domain, mod.mod_uid, variant_key=key)
    assert db.get_staging_recipe(mod.game_domain, mod.mod_uid, variant_key=key) is None


def test_cleanup_queue_rejects_other_game_but_preserves_missing_identity_tombstone(
    isolated_db: DatabaseManager,
) -> None:
    db = isolated_db
    mod = _mod(db)
    with pytest.raises(ValueError):
        db.enqueue_cleanup("other_game", "mod_deletion", {}, mod_uid=mod.mod_uid)
    assert db.get_pending_cleanups() == []
    with db.get_connection() as conn:
        conn.execute("DELETE FROM mod_identities WHERE mod_uid = ?", (mod.mod_uid,))
    item_id = db.enqueue_cleanup(mod.game_domain, "mod_deletion", {}, mod_uid=mod.mod_uid)
    assert db.get_cleanup_item(item_id)["mod_uid"] == mod.mod_uid


def test_status_batch_rolls_back_on_unknown_owner(isolated_db: DatabaseManager) -> None:
    db = isolated_db
    mod = _mod(db)
    db.save_local_file(mod.game_domain, mod.mod_uid, "mod.zip", "Downloaded")
    with pytest.raises(KeyError):
        db.update_local_files_status_batch(
            mod.game_domain, [("mod.zip", "Enabled"), ("missing.zip", "Enabled")]
        )
    assert db.get_local_file_status(mod.game_domain, "mod.zip") == "Downloaded"
    assert db.count_local_files_for_mod(mod.game_domain, mod.mod_uid) == 1


def test_status_changes_and_profile_snapshot_share_the_same_uuid(
    isolated_db: DatabaseManager,
) -> None:
    db = isolated_db
    mod = _mod(db)
    game, uid = mod.game_domain, mod.mod_uid
    db.save_local_file(game, uid, "mod.zip")
    db.profiles.ensure_default_profile(game)
    db.update_local_file_status(game, "mod.zip", "Enabled")
    state = db.profiles.get_profile_states(game, "default")
    assert len(state) == 1 and state[0]["mod_uid"] == uid and state[0]["status"] == "Enabled"


def test_invalid_profile_snapshot_preserves_previous_state(isolated_db: DatabaseManager) -> None:
    db = isolated_db
    mod, other = _mod(db), _mod(db, game="other_game")
    game = mod.game_domain
    db.profiles.create_profile(game, "test_profile", "Test Profile")
    original = [{"mod_uid": mod.mod_uid, "file_name": "mod.zip", "status": "Enabled"}]
    db.profiles.save_profile_state(game, "test_profile", original)
    with pytest.raises(sqlite3.IntegrityError):
        db.profiles.save_profile_state(
            game,
            "test_profile",
            [
                {"mod_uid": other.mod_uid, "file_name": "wrong.zip", "status": "Enabled"},
            ],
        )
    state = db.profiles.get_profile_states(game, "test_profile")
    assert len(state) == 1 and state[0]["mod_uid"] == mod.mod_uid
    assert state[0]["file_name"] == "mod.zip"


def test_filename_collision_does_not_reassign_owner(isolated_db: DatabaseManager) -> None:
    db = isolated_db
    first, second = _mod(db), _mod(db, "200")
    db.save_local_file(first.game_domain, first.mod_uid, "shared.zip", "Enabled")
    with pytest.raises(ValueError):
        db.save_local_file(first.game_domain, second.mod_uid, "shared.zip")
    assert db.count_local_files_for_mod(first.game_domain, first.mod_uid) == 1
    assert db.count_local_files_for_mod(second.game_domain, second.mod_uid) == 0
    assert db.get_local_file_status(first.game_domain, "shared.zip") == "Enabled"


@pytest.mark.parametrize("delete_identity", [False, True])
def test_owned_state_is_deleted_without_harming_other_mods(
    isolated_db: DatabaseManager,
    delete_identity: bool,
) -> None:
    db = isolated_db
    mod, other = _mod(db), _mod(db, "200")
    _populate(db, mod, other)
    db.save_mod_metadata(other.game_domain, other.mod_uid, {"name": "Other Mod"})
    db.tools.save_tool(Tool("standalone", mod.game_domain, "Standalone", "/test/standalone"))
    cleanup_id = db.enqueue_cleanup(mod.game_domain, "mod_deletion", {}, mod_uid=mod.mod_uid)
    if delete_identity:
        with db.get_connection() as conn:
            conn.execute("DELETE FROM mod_identities WHERE mod_uid = ?", (mod.mod_uid,))
    else:
        assert db.get_installed_mod_summaries(mod.game_domain)
        db.delete_mod(mod.game_domain, mod.mod_uid)
        assert db.get_installed_mod_summaries(mod.game_domain) == []
        assert db.identities.get(mod.mod_uid) == mod
    with db.get_connection() as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
            table = row["name"]
            columns = {column["name"] for column in conn.execute(f"PRAGMA table_info({table})")}
            if "mod_uid" in columns and table not in {"mod_identities", "cleanup_queue"}:
                assert (
                    conn.execute(
                        f"SELECT count(*) FROM {table} WHERE mod_uid = ?", (mod.mod_uid,)
                    ).fetchone()[0]
                    == 0
                ), table
        assert conn.execute("SELECT count(*) FROM mod_overwrites").fetchone()[0] == 0
    assert db.get_mod_metadata(other.game_domain, other.mod_uid) is not None
    assert [tool.tool_id for tool in db.tools.list_tools(mod.game_domain)] == ["standalone"]
    cleanup = db.get_cleanup_item(cleanup_id)
    assert cleanup is not None and cleanup["mod_uid"] == mod.mod_uid


def test_deleting_profile_clears_scoped_state_and_keeps_library_identity(
    isolated_db: DatabaseManager,
) -> None:
    db = isolated_db
    mod, required = _mod(db), _mod(db, "200")
    _populate(db, mod, required)
    db.recipes.save_recipe(StagingRecipe(mod.game_domain, mod.mod_uid, profile_id="test_profile"))
    db.profiles.delete_profile(mod.game_domain, "test_profile")
    assert db.profiles.get_profiles(mod.game_domain) == []
    assert db.deploy_order.get_ordered_mods(mod.game_domain, "test_profile") == []
    assert db.deploy_order.get_plugin_load_orders(mod.game_domain, "test_profile") == []
    assert db.recipes.get_recipe(mod.game_domain, mod.mod_uid, "test_profile") is None
    assert db.recipes.get_recipe(mod.game_domain, mod.mod_uid) is not None
    assert db.count_local_files_for_mod(mod.game_domain, mod.mod_uid) == 1
    assert db.identities.get(mod.mod_uid) == mod


def test_failed_purge_restores_previously_deleted_state(isolated_db: DatabaseManager) -> None:
    db = isolated_db
    mod, required = _mod(db), _mod(db, "200")
    _populate(db, mod, required)
    with db.get_connection() as conn:
        conn.execute(
            "CREATE TRIGGER reject_purge BEFORE DELETE ON local_files "
            "BEGIN SELECT RAISE(ABORT, 'rejected purge'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        db.delete_mod(mod.game_domain, mod.mod_uid)
    assert db.get_mod_metadata(mod.game_domain, mod.mod_uid) is not None
    assert db.get_mod_files_all(mod.game_domain, mod.mod_uid)
    assert db.get_mod_requirements(mod.game_domain, mod.mod_uid)
    assert db.count_local_files_for_mod(mod.game_domain, mod.mod_uid) == 1


def test_maintenance_preserves_metadata_independent_records(isolated_db: DatabaseManager) -> None:
    db = isolated_db
    mod, required = _mod(db), _mod(db, "200")
    directory = config.get_game_download_dir(mod.game_domain)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "mod.zip").write_bytes(b"archive")
    db.save_local_file(mod.game_domain, mod.mod_uid, "mod.zip")
    db.save_mod_files(mod.game_domain, mod.mod_uid, [{"file_id": "10"}])
    db.save_mod_requirements(mod.game_domain, mod.mod_uid, [{"req_mod_uid": required.mod_uid}])
    db.mods.cleanup_orphaned_records()
    assert db.get_mod_files_all(mod.game_domain, mod.mod_uid)
    assert db.get_mod_requirements(mod.game_domain, mod.mod_uid)
    assert db.count_local_files_for_mod(mod.game_domain, mod.mod_uid) == 1


def test_reset_entire_game_leaves_other_game_and_its_identity_intact(
    isolated_db: DatabaseManager,
) -> None:
    db = isolated_db
    mod, dependency = _mod(db), _mod(db, "200")
    _populate(db, mod, dependency)
    other = _mod(db, game="other_game")
    db.save_local_file(other.game_domain, other.mod_uid, "other.zip")
    db.reset_entire_db(mod.game_domain)
    assert db.identities.get(mod.mod_uid) is None
    assert db.identities.get(dependency.mod_uid) is None
    assert db.identities.get(other.mod_uid) == other
    assert db.count_local_files_for_mod(other.game_domain, other.mod_uid) == 1
    with db.get_connection() as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
