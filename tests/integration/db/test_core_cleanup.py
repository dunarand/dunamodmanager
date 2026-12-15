"""Unit and integration tests for core manager features and workflows."""

from dunamodmanager.core.db.manager import DatabaseManager
from tests.integration.identity_helpers import mod_identity as _mod_identity


def test_cleanup_zombie_records(isolated_db: DatabaseManager, test_plugin):
    """Test cleanup of orphaned requirements, overrides, and invalid aliases."""
    db = isolated_db
    domain = test_plugin.domain_name
    parent_1 = _mod_identity(db, domain, "100")
    parent_2 = _mod_identity(db, domain, "101")
    parent_3 = _mod_identity(db, domain, "102")
    parent_4 = _mod_identity(db, domain, "103")

    # Insert a valid mod
    db.save_mod_metadata(domain, parent_1, {"name": "Mod 100", "author": "Tester"})

    # Insert custom requirements referencing valid and orphaned mods
    db.requirements.add_custom_mod_requirement(domain, parent_1, parent_2, is_optional=False)
    db.requirements.add_custom_mod_requirement(domain, parent_3, parent_4, is_optional=False)

    # Insert requirement override referencing orphaned mod
    db.requirements.set_requirement_override(domain, parent_1, parent_2, is_ignored=True)
    db.requirements.set_requirement_override(domain, parent_3, parent_2, is_ignored=True)

    # Insert aliases
    db.requirements.set_dependency_alias(domain, parent_2, parent_1, "Mod 100", is_global=True)
    db.requirements.set_dependency_alias(domain, parent_3, parent_3, "Orphan Mod", is_global=True)

    # Simulate a genuinely dangling parent; registry stubs alone remain valid.
    with db.get_connection() as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            with conn:
                conn.execute("DELETE FROM mod_identities WHERE mod_uid = ?", (parent_3,))
        finally:
            conn.execute("PRAGMA foreign_keys = ON")
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    # Run cleanup
    res = db.cleanup_zombie_records(domain)
    assert res == {
        "orphaned_custom_reqs": 1,
        "orphaned_overrides": 1,
        "invalid_aliases": 1,
    }
    with db.get_connection() as conn:
        overrides = conn.execute(
            "SELECT mod_uid, req_mod_uid FROM mod_requirement_overrides WHERE game_id = ?",
            (domain,),
        ).fetchall()
        aliases = conn.execute(
            "SELECT source_mod_uid, target_mod_uid FROM mod_dependency_aliases WHERE game_id = ?",
            (domain,),
        ).fetchall()
        assert [tuple(row) for row in overrides] == [(parent_1, parent_2)]
        assert [tuple(row) for row in aliases] == [(parent_2, parent_1)]

    # Verify that valid custom requirement on mod 100 remains
    reqs = db.requirements.get_custom_mod_requirements(domain, parent_1)
    assert len(reqs) == 1
    assert str(reqs[0]["req_mod_uid"]) == parent_2


def test_cleanup_removes_dangling_dependency_aliases(isolated_db: DatabaseManager) -> None:
    db = isolated_db
    domain = "test_game"
    source = _mod_identity(db, domain, "100")
    target = _mod_identity(db, domain, "101")
    scope = _mod_identity(db, domain, "102")
    removed = _mod_identity(db, domain, "103")

    db.set_dependency_alias(domain, source, target)
    db.set_dependency_alias(domain, source, target, is_global=False, scoped_mod_uid=scope)
    db.set_dependency_alias(domain, removed, target)
    db.set_dependency_alias(domain, target, removed)
    db.set_dependency_alias(domain, source, target, is_global=False, scoped_mod_uid=removed)

    with db.get_connection() as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            with conn:
                conn.execute(
                    "DELETE FROM mod_identities WHERE game_domain = ? AND mod_uid = ?",
                    (domain, removed),
                )
        finally:
            conn.execute("PRAGMA foreign_keys = ON")
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert len(conn.execute("PRAGMA foreign_key_check(mod_dependency_aliases)").fetchall()) == 3

    assert db.cleanup_zombie_records(domain)["invalid_aliases"] == 3
    assert {
        (row["source_mod_uid"], row["target_mod_uid"], row["scoped_mod_uid"])
        for row in db.get_dependency_aliases(domain)
    } == {(source, target, None), (source, target, scope)}
    assert db.cleanup_zombie_records(domain)["invalid_aliases"] == 0


def test_mod_delete_cascades_dependencies(isolated_db: DatabaseManager, test_plugin):
    """Test that deleting a mod cascade-deletes related requirement records."""
    db = isolated_db
    domain = test_plugin.domain_name
    parent_1 = _mod_identity(db, domain, "100")
    parent_2 = _mod_identity(db, domain, "101")

    # Insert mod and requirements
    db.save_mod_metadata(domain, parent_1, {"name": "Mod 500"})
    db.requirements.add_custom_mod_requirement(domain, parent_1, parent_2)
    db.requirements.set_requirement_override(domain, parent_1, parent_2, is_ignored=True)
    db.tags.create_tag(domain, "TestTag")
    tags = db.tags.get_tags(domain)
    db.tags.add_mod_tag(domain, parent_1, str(tags[0]["tag_id"]))

    # Delete mod
    db.mods.delete_mod(domain, parent_1)

    # Assert cascade cleanup
    assert len(db.requirements.get_custom_mod_requirements(domain, parent_1)) == 0
    assert len(db.requirements.get_requirement_overrides(domain, parent_1)) == 0
    assert len(db.tags.get_tags_for_mod(domain, parent_1)) == 0
