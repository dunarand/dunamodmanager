"""Unit tests for OverwriteRepository CRUD, DAG cycle detection, and cascade cleanup."""

from pathlib import Path

import pytest

from dunamodmanager.core.db.connection import ConnectionManager
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.db.repositories.overwrite_repo import (
    OverwriteCycleError,
    OverwriteRepository,
)
from dunamodmanager.core.db.schema import init_schema
from dunamodmanager.core.models.mod_component import ModComponent
from tests.unit.identity_support import seed_identity


@pytest.mark.parametrize("rule_kind", ["none", "parent", "component", "mixed"])
def test_ancestry_snapshot_preserves_selector_expansion(temp_db, rule_kind):
    repo = temp_db.overwrites
    dominant = "7611bb1f-8a6a-56b7-aea3-9195dcd2ba40"
    middle = "52bd2025-699a-5130-b7ec-aec70dec4c9b"
    subordinate = "40689e5a-7d46-5d47-8d0a-054b57c8de99"
    if rule_kind in ("parent", "mixed"):
        repo.set_mod_overwrite(
            "test_game",
            "default",
            dominant,
            middle,
            dominant_component="provider" if rule_kind == "mixed" else "",
        )
        repo.set_mod_overwrite("test_game", "default", middle, subordinate)
    elif rule_kind == "component":
        repo.set_mod_overwrite(
            "test_game",
            "default",
            dominant,
            subordinate,
            dominant_component="provider",
            subordinate_component="first",
        )

    for folder in ("first", "second"):
        snapshot = repo.snapshot_ancestry("test_game", "default", subordinate, source_folder=folder)
        expected = repo.get_all_dominants("test_game", "default", subordinate)
        expected |= repo.get_all_dominants(
            "test_game", "default", subordinate, source_folder=folder
        )
        assert snapshot.component == ModComponent(subordinate, folder)
        assert snapshot.for_component("test_game", "default", subordinate, folder) == expected
        if rule_kind == "parent":
            assert snapshot.dominants == {dominant, middle}
        elif rule_kind == "mixed":
            assert snapshot.dominants == {f"{dominant}::provider", middle}
        elif rule_kind == "component" and folder == "first":
            assert snapshot.dominants == {f"{dominant}::provider"}
        else:
            assert not snapshot.dominants

    repo.restore_profile_overwrites("test_game", "default", [])
    assert snapshot.for_component("test_game", "default", subordinate, "second") == expected
    assert not repo.snapshot_ancestry(
        "test_game", "default", subordinate, source_folder="second"
    ).dominants
    for scope in (
        ("other_game", "default", subordinate, "second"),
        ("test_game", "other_profile", subordinate, "second"),
        ("test_game", "default", dominant, "second"),
        ("test_game", "default", subordinate, "first"),
    ):
        with pytest.raises(ValueError, match="different component or profile"):
            snapshot.for_component(*scope)


@pytest.fixture
def temp_db(isolated_db) -> DatabaseManager:
    """Fixture providing a freshly initialized DatabaseManager."""
    for uid in [
        "7611bb1f-8a6a-56b7-aea3-9195dcd2ba40",
        "52bd2025-699a-5130-b7ec-aec70dec4c9b",
        "40689e5a-7d46-5d47-8d0a-054b57c8de99",
        "6a55cbb1-b65b-55d8-aec0-e4c2d9729bd9",
        "b846c612-b7ac-532e-b80d-1dae808ad628",
        "2df141d1-4517-5148-8259-ba73a581f972",
        "c2408a40-9ab7-5be3-a727-eee836d96fe0",
        "71b95046-ef28-52af-8368-b0b06a9fc459",
        "caabb8d5-2e7d-5b6f-802a-2091e2c87f20",
        "a3fc7713-71a3-5c43-a4cf-c74151d4a2dd",
        "6538d9d1-5ae1-51bc-b061-51324f6fe31c",
        "ddf49a81-96a6-5ec8-8a5d-245f99a49c77",
        "153ecf59-97ac-5c42-9fa9-29638db9b038",
        "1cb22adf-1e07-59d7-82b4-bbcf0d2d17f6",
        "8cdb503e-6034-59b1-a31b-c4b91669aa2b",
    ]:
        seed_identity(isolated_db, uid, "test_game")
    return isolated_db


def test_set_and_query_overwrites(temp_db: DatabaseManager) -> None:
    """Verify overwrite persistence, ordered querying, and dominance resolution."""
    game_id = "test_game"
    profile_id = "default"
    repo = temp_db.overwrites

    # Initially empty
    assert repo.get_mod_overwrites(game_id, profile_id) == []
    assert (
        repo.get_dominant_mod(
            game_id,
            profile_id,
            "2df141d1-4517-5148-8259-ba73a581f972",
            "c2408a40-9ab7-5be3-a727-eee836d96fe0",
        )
        is None
    )

    # Set rule: A > B (A overwrites B)
    repo.set_mod_overwrite(
        game_id,
        profile_id,
        "2df141d1-4517-5148-8259-ba73a581f972",
        "c2408a40-9ab7-5be3-a727-eee836d96fe0",
    )

    rules = repo.get_mod_overwrites(game_id, profile_id)
    assert len(rules) == 1
    assert rules[0]["dominant_mod_uid"] == "2df141d1-4517-5148-8259-ba73a581f972"
    assert rules[0]["subordinate_mod_uid"] == "c2408a40-9ab7-5be3-a727-eee836d96fe0"

    # Pairwise dominance checks
    assert (
        repo.get_dominant_mod(
            game_id,
            profile_id,
            "2df141d1-4517-5148-8259-ba73a581f972",
            "c2408a40-9ab7-5be3-a727-eee836d96fe0",
        )
        == "2df141d1-4517-5148-8259-ba73a581f972"
    )
    assert (
        repo.get_dominant_mod(
            game_id,
            profile_id,
            "c2408a40-9ab7-5be3-a727-eee836d96fe0",
            "2df141d1-4517-5148-8259-ba73a581f972",
        )
        == "2df141d1-4517-5148-8259-ba73a581f972"
    )
    assert (
        repo.get_dominant_mod(
            game_id,
            profile_id,
            "2df141d1-4517-5148-8259-ba73a581f972",
            "71b95046-ef28-52af-8368-b0b06a9fc459",
        )
        is None
    )

    # Add rule: B > C (B overwrites C)
    repo.set_mod_overwrite(
        game_id,
        profile_id,
        "c2408a40-9ab7-5be3-a727-eee836d96fe0",
        "71b95046-ef28-52af-8368-b0b06a9fc459",
    )

    # Transitive dominance: A > B > C means A dominates C
    assert (
        repo.get_dominant_mod(
            game_id,
            profile_id,
            "2df141d1-4517-5148-8259-ba73a581f972",
            "71b95046-ef28-52af-8368-b0b06a9fc459",
        )
        == "2df141d1-4517-5148-8259-ba73a581f972"
    )
    assert (
        repo.get_dominant_mod(
            game_id,
            profile_id,
            "71b95046-ef28-52af-8368-b0b06a9fc459",
            "2df141d1-4517-5148-8259-ba73a581f972",
        )
        == "2df141d1-4517-5148-8259-ba73a581f972"
    )
    assert (
        repo.get_dominant_mod(
            game_id,
            profile_id,
            "c2408a40-9ab7-5be3-a727-eee836d96fe0",
            "71b95046-ef28-52af-8368-b0b06a9fc459",
        )
        == "c2408a40-9ab7-5be3-a727-eee836d96fe0"
    )

    # Only the direct rules are persisted, even though the winner is transitive.
    assert {
        (row["dominant_mod_uid"], row["subordinate_mod_uid"])
        for row in repo.get_mod_overwrites(game_id, profile_id)
    } == {
        ("2df141d1-4517-5148-8259-ba73a581f972", "c2408a40-9ab7-5be3-a727-eee836d96fe0"),
        ("c2408a40-9ab7-5be3-a727-eee836d96fe0", "71b95046-ef28-52af-8368-b0b06a9fc459"),
    }

    assert repo.get_all_dominants(game_id, profile_id, "71b95046-ef28-52af-8368-b0b06a9fc459") == {
        "2df141d1-4517-5148-8259-ba73a581f972",
        "c2408a40-9ab7-5be3-a727-eee836d96fe0",
    }
    assert repo.get_all_dominants(game_id, profile_id, "c2408a40-9ab7-5be3-a727-eee836d96fe0") == {
        "2df141d1-4517-5148-8259-ba73a581f972"
    }
    assert (
        repo.get_all_dominants(game_id, profile_id, "2df141d1-4517-5148-8259-ba73a581f972") == set()
    )

    # Candidate set dominance resolution
    assert (
        repo.get_dominant_mod(
            game_id,
            profile_id,
            [
                "71b95046-ef28-52af-8368-b0b06a9fc459",
                "c2408a40-9ab7-5be3-a727-eee836d96fe0",
                "2df141d1-4517-5148-8259-ba73a581f972",
            ],
        )
        == "2df141d1-4517-5148-8259-ba73a581f972"
    )
    assert (
        repo.get_dominant_mod(
            game_id,
            profile_id,
            ["71b95046-ef28-52af-8368-b0b06a9fc459", "c2408a40-9ab7-5be3-a727-eee836d96fe0"],
        )
        == "c2408a40-9ab7-5be3-a727-eee836d96fe0"
    )

    # Candidate set with unresolved competitor
    assert (
        repo.get_dominant_mod(
            game_id,
            profile_id,
            ["2df141d1-4517-5148-8259-ba73a581f972", "ddf49a81-96a6-5ec8-8a5d-245f99a49c77"],
        )
        is None
    )


def test_cycle_prevention(temp_db: DatabaseManager) -> None:
    """Verify DFS cycle prevention rejects self-loops and cyclic chains (A > B > C > A)."""
    game_id = "test_game"
    profile_id = "default"
    repo = temp_db.overwrites

    # 1. Self-overwrite rejection
    with pytest.raises(OverwriteCycleError, match="cannot overwrite itself"):
        repo.set_mod_overwrite(
            game_id,
            profile_id,
            "2df141d1-4517-5148-8259-ba73a581f972",
            "2df141d1-4517-5148-8259-ba73a581f972",
        )

    # 2. Direct cycle: A > B, then attempt B > A
    repo.set_mod_overwrite(
        game_id,
        profile_id,
        "2df141d1-4517-5148-8259-ba73a581f972",
        "c2408a40-9ab7-5be3-a727-eee836d96fe0",
    )
    with pytest.raises(OverwriteCycleError, match="cyclic overwrite dependency"):
        repo.set_mod_overwrite(
            game_id,
            profile_id,
            "c2408a40-9ab7-5be3-a727-eee836d96fe0",
            "2df141d1-4517-5148-8259-ba73a581f972",
        )

    # 3. Transitive 3-node cycle: A > B, B > C, then attempt C > A
    repo.set_mod_overwrite(
        game_id,
        profile_id,
        "c2408a40-9ab7-5be3-a727-eee836d96fe0",
        "71b95046-ef28-52af-8368-b0b06a9fc459",
    )
    with pytest.raises(OverwriteCycleError, match="cyclic overwrite dependency"):
        repo.set_mod_overwrite(
            game_id,
            profile_id,
            "71b95046-ef28-52af-8368-b0b06a9fc459",
            "2df141d1-4517-5148-8259-ba73a581f972",
        )

    # Attempt C > B should also fail
    with pytest.raises(OverwriteCycleError, match="cyclic overwrite dependency"):
        repo.set_mod_overwrite(
            game_id,
            profile_id,
            "71b95046-ef28-52af-8368-b0b06a9fc459",
            "c2408a40-9ab7-5be3-a727-eee836d96fe0",
        )

    # 4. Deep transitive cycle: A > B > C > D > E, then attempt E > A
    repo.set_mod_overwrite(
        game_id,
        profile_id,
        "71b95046-ef28-52af-8368-b0b06a9fc459",
        "caabb8d5-2e7d-5b6f-802a-2091e2c87f20",
    )
    repo.set_mod_overwrite(
        game_id,
        profile_id,
        "caabb8d5-2e7d-5b6f-802a-2091e2c87f20",
        "a3fc7713-71a3-5c43-a4cf-c74151d4a2dd",
    )
    with pytest.raises(OverwriteCycleError, match="cyclic overwrite dependency"):
        repo.set_mod_overwrite(
            game_id,
            profile_id,
            "a3fc7713-71a3-5c43-a4cf-c74151d4a2dd",
            "2df141d1-4517-5148-8259-ba73a581f972",
        )
    with pytest.raises(OverwriteCycleError, match="cyclic overwrite dependency"):
        repo.set_mod_overwrite(
            game_id,
            profile_id,
            "a3fc7713-71a3-5c43-a4cf-c74151d4a2dd",
            "71b95046-ef28-52af-8368-b0b06a9fc459",
        )

    # 5. Non-cycle diamond DAG (valid):
    # A > B > D and A > C > D
    repo.set_mod_overwrite(
        game_id,
        profile_id,
        "2df141d1-4517-5148-8259-ba73a581f972",
        "153ecf59-97ac-5c42-9fa9-29638db9b038",
    )
    repo.set_mod_overwrite(
        game_id,
        profile_id,
        "153ecf59-97ac-5c42-9fa9-29638db9b038",
        "a3fc7713-71a3-5c43-a4cf-c74151d4a2dd",
    )

    # 6. Idempotent re-setting of existing rule should succeed without error
    repo.set_mod_overwrite(
        game_id,
        profile_id,
        "2df141d1-4517-5148-8259-ba73a581f972",
        "c2408a40-9ab7-5be3-a727-eee836d96fe0",
    )


def test_remove_mod_overwrites(temp_db: DatabaseManager) -> None:
    """Verify rule removal and bulk clearing operations."""
    game_id = "test_game"
    profile_id = "default"
    repo = temp_db.overwrites

    repo.set_mod_overwrite(
        game_id,
        profile_id,
        "2df141d1-4517-5148-8259-ba73a581f972",
        "c2408a40-9ab7-5be3-a727-eee836d96fe0",
    )
    repo.set_mod_overwrite(
        game_id,
        profile_id,
        "c2408a40-9ab7-5be3-a727-eee836d96fe0",
        "71b95046-ef28-52af-8368-b0b06a9fc459",
    )
    repo.set_mod_overwrite(
        game_id,
        profile_id,
        "153ecf59-97ac-5c42-9fa9-29638db9b038",
        "1cb22adf-1e07-59d7-82b4-bbcf0d2d17f6",
    )

    assert len(repo.get_mod_overwrites(game_id, profile_id)) == 3

    # Remove single rule
    assert (
        repo.remove_mod_overwrite(
            game_id,
            profile_id,
            "2df141d1-4517-5148-8259-ba73a581f972",
            "c2408a40-9ab7-5be3-a727-eee836d96fe0",
        )
        is True
    )
    assert (
        repo.remove_mod_overwrite(
            game_id,
            profile_id,
            "2df141d1-4517-5148-8259-ba73a581f972",
            "c2408a40-9ab7-5be3-a727-eee836d96fe0",
        )
        is False
    )
    assert len(repo.get_mod_overwrites(game_id, profile_id)) == 2

    # Purging a mod's dependent state removes its rules but leaves unrelated rules.
    deleted = temp_db.delete_all_mod_subsidiary_records(
        game_id, "c2408a40-9ab7-5be3-a727-eee836d96fe0"
    )
    assert deleted["mod_overwrites"] == 1
    assert repo.snapshot_profile_overwrites(game_id, profile_id) == [
        ["153ecf59-97ac-5c42-9fa9-29638db9b038", "1cb22adf-1e07-59d7-82b4-bbcf0d2d17f6", "", ""]
    ]

    repo.restore_profile_overwrites(game_id, profile_id, [])
    assert repo.get_mod_overwrites(game_id, profile_id) == []


def test_profile_cascade_cleanup(temp_db: DatabaseManager) -> None:
    """Verify that deleting a profile removes all its overwrite rules."""
    game_id = "test_game"
    profile_a = "profile_a"
    profile_b = "profile_b"
    repo = temp_db.overwrites

    # Create profiles and rules
    temp_db.profiles.create_profile(game_id, profile_a, "Profile A")
    temp_db.profiles.create_profile(game_id, profile_b, "Profile B")

    repo.set_mod_overwrite(
        game_id,
        profile_a,
        "7611bb1f-8a6a-56b7-aea3-9195dcd2ba40",
        "40689e5a-7d46-5d47-8d0a-054b57c8de99",
    )
    repo.set_mod_overwrite(
        game_id,
        profile_a,
        "40689e5a-7d46-5d47-8d0a-054b57c8de99",
        "b846c612-b7ac-532e-b80d-1dae808ad628",
    )
    repo.set_mod_overwrite(
        game_id,
        profile_b,
        "52bd2025-699a-5130-b7ec-aec70dec4c9b",
        "6a55cbb1-b65b-55d8-aec0-e4c2d9729bd9",
    )

    assert len(repo.get_mod_overwrites(game_id, profile_a)) == 2
    assert len(repo.get_mod_overwrites(game_id, profile_b)) == 1

    # Delete profile_a via ProfilesRepository
    temp_db.profiles.delete_profile(game_id, profile_a)

    # profile_a rules must be completely gone
    assert repo.get_mod_overwrites(game_id, profile_a) == []
    # profile_b rules must remain untouched
    assert len(repo.get_mod_overwrites(game_id, profile_b)) == 1


def test_sqlite_foreign_key_cascade(tmp_path: Path) -> None:
    """Verify SQLite foreign key ON DELETE CASCADE clears mod_overwrites when profile is deleted."""
    db_file = tmp_path / "fk_cascade.db"
    conn_mgr = ConnectionManager(db_file)
    init_schema(conn_mgr)
    for uid in [
        "7611bb1f-8a6a-56b7-aea3-9195dcd2ba40",
        "52bd2025-699a-5130-b7ec-aec70dec4c9b",
        "40689e5a-7d46-5d47-8d0a-054b57c8de99",
        "6a55cbb1-b65b-55d8-aec0-e4c2d9729bd9",
        "b846c612-b7ac-532e-b80d-1dae808ad628",
        "2df141d1-4517-5148-8259-ba73a581f972",
        "c2408a40-9ab7-5be3-a727-eee836d96fe0",
        "71b95046-ef28-52af-8368-b0b06a9fc459",
        "caabb8d5-2e7d-5b6f-802a-2091e2c87f20",
        "a3fc7713-71a3-5c43-a4cf-c74151d4a2dd",
        "6538d9d1-5ae1-51bc-b061-51324f6fe31c",
        "ddf49a81-96a6-5ec8-8a5d-245f99a49c77",
        "153ecf59-97ac-5c42-9fa9-29638db9b038",
        "1cb22adf-1e07-59d7-82b4-bbcf0d2d17f6",
        "8cdb503e-6034-59b1-a31b-c4b91669aa2b",
    ]:
        seed_identity(conn_mgr, uid, "test_game")

    repo = OverwriteRepository(conn_mgr)
    game_id = "test_game"
    profile_id = "test_profile"

    # Set overwrite rule (auto-creates profile)
    repo.set_mod_overwrite(
        game_id,
        profile_id,
        "2df141d1-4517-5148-8259-ba73a581f972",
        "c2408a40-9ab7-5be3-a727-eee836d96fe0",
    )
    assert len(repo.get_mod_overwrites(game_id, profile_id)) == 1

    # Directly delete profile from mod_profiles table
    with conn_mgr.get_connection() as conn:
        conn.execute(
            "DELETE FROM mod_profiles WHERE game_id = ? AND profile_id = ?",
            (game_id, profile_id),
        )

    # Foreign key CASCADE should have automatically cleaned up mod_overwrites
    with conn_mgr.get_connection() as conn:
        cur = conn.execute(
            "SELECT COUNT(*) AS cnt FROM mod_overwrites WHERE game_id = ? AND profile_id = ?",
            (game_id, profile_id),
        )
        assert cur.fetchone()["cnt"] == 0


def test_cleanup_subsidiary_purge_removes_overwrites(temp_db: DatabaseManager) -> None:
    """Verify that deleting a mod purges its entries in mod_overwrites."""
    game_id = "test_game"
    profile_id = "default"
    repo = temp_db.overwrites

    repo.set_mod_overwrite(
        game_id,
        profile_id,
        "153ecf59-97ac-5c42-9fa9-29638db9b038",
        "1cb22adf-1e07-59d7-82b4-bbcf0d2d17f6",
    )
    repo.set_mod_overwrite(
        game_id,
        profile_id,
        "1cb22adf-1e07-59d7-82b4-bbcf0d2d17f6",
        "8cdb503e-6034-59b1-a31b-c4b91669aa2b",
    )
    assert len(repo.get_mod_overwrites(game_id, profile_id)) == 2

    # Purge mod_y
    deleted_counts = temp_db.delete_all_mod_subsidiary_records(
        game_id, "1cb22adf-1e07-59d7-82b4-bbcf0d2d17f6"
    )
    assert deleted_counts.get("mod_overwrites") == 2

    # Both rules (X > Y and Y > Z) involved mod_y and must be purged
    assert repo.get_mod_overwrites(game_id, profile_id) == []


def test_database_manager_forwarding_methods(temp_db: DatabaseManager) -> None:
    """Verify DatabaseManager facade correctly delegates overwrite methods."""
    game_id = "test_game"
    profile_id = "default"

    temp_db.set_mod_overwrite(
        game_id,
        profile_id,
        "7611bb1f-8a6a-56b7-aea3-9195dcd2ba40",
        "40689e5a-7d46-5d47-8d0a-054b57c8de99",
    )
    overwrites = temp_db.get_mod_overwrites(game_id, profile_id)
    assert len(overwrites) == 1

    assert (
        temp_db.get_dominant_mod(
            game_id,
            profile_id,
            "7611bb1f-8a6a-56b7-aea3-9195dcd2ba40",
            "40689e5a-7d46-5d47-8d0a-054b57c8de99",
        )
        == "7611bb1f-8a6a-56b7-aea3-9195dcd2ba40"
    )

    removed = temp_db.remove_mod_overwrite(
        game_id,
        profile_id,
        "7611bb1f-8a6a-56b7-aea3-9195dcd2ba40",
        "40689e5a-7d46-5d47-8d0a-054b57c8de99",
    )
    assert removed is True
    assert len(temp_db.get_mod_overwrites(game_id, profile_id)) == 0
