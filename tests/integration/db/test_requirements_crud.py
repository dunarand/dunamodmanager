import pytest

from dunamodmanager.core.db import DatabaseManager
from dunamodmanager.core.manager import ModManager
from tests.integration.identity_helpers import mod_identity as _mod_identity


def test_db_requirements_crud(isolated_db):
    parent_1 = _mod_identity(isolated_db, "test_game", "100")
    parent_2 = _mod_identity(isolated_db, "test_game", "101")
    parent_3 = _mod_identity(isolated_db, "test_game", "102")
    nexus_reqs = [
        {
            "req_mod_uid": parent_2,
            "req_mod_name": "Test Core Library",
            "notes": "Core library",
            "url": "",
            "is_external": False,
        },
        {
            "req_mod_uid": parent_3,
            "req_mod_name": "Offsite Tool",
            "notes": "External download",
            "url": "https://github.com/test",
            "is_external": True,
        },
    ]
    dlc_reqs = [{"dlc_id": "1", "dlc_name": "Test Expansion", "notes": "Main DLC"}]

    isolated_db.save_mod_requirements("test_game", parent_1, nexus_reqs, dlc_reqs)

    # Retrieve requirements
    reqs = isolated_db.get_mod_requirements("test_game", parent_1)
    assert len(reqs) == 2
    codeware = next(r for r in reqs if r["req_mod_uid"] == parent_2)
    assert codeware["req_mod_name"] == "Test Core Library"
    assert codeware["is_external"] is False
    assert codeware["is_ignored"] is False
    assert not codeware["is_optional_override"]

    # Retrieve DLC
    dlcs = isolated_db.get_mod_dlc_requirements("test_game", parent_1)
    assert len(dlcs) == 1
    assert dlcs[0]["dlc_name"] == "Test Expansion"

    # Set override
    isolated_db.set_requirement_override(
        "test_game", parent_1, parent_2, is_ignored=True, is_optional=True
    )
    reqs_after = isolated_db.get_mod_requirements("test_game", parent_1)
    codeware_after = next(r for r in reqs_after if r["req_mod_uid"] == parent_2)
    assert codeware_after["is_ignored"] is True
    assert codeware_after["is_optional_override"] is True

    # Clear override
    isolated_db.set_requirement_override(
        "test_game", parent_1, parent_2, is_ignored=False, is_optional=False
    )
    reqs_cleared = isolated_db.get_mod_requirements("test_game", parent_1)
    codeware_cleared = next(r for r in reqs_cleared if r["req_mod_uid"] == parent_2)
    assert codeware_cleared["is_ignored"] is False
    assert codeware_cleared["is_optional_override"] is False


def test_custom_mod_requirements(isolated_db, request):
    """Test adding, retrieving, and removing custom user requirements."""
    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    parent_2 = _mod_identity(manager.db, "test_game", "101")

    # Add custom requirement: Mod 200 requires Mod 300
    manager.add_custom_mod_requirement(
        "test_game",
        mod_uid=parent_1,
        req_mod_uid=parent_2,
        req_mod_name="Custom Dependency",
        notes="Added by user",
        is_optional=False,
    )

    reqs = manager.get_mod_requirements("test_game", parent_1)
    assert len(reqs) == 1
    assert reqs[0]["req_mod_uid"] == parent_2
    assert reqs[0]["req_mod_name"] == "Custom Dependency"
    assert reqs[0]["is_custom"] is True

    # Remove custom requirement
    manager.remove_custom_mod_requirement("test_game", parent_1, parent_2)
    reqs_cleared = manager.get_mod_requirements("test_game", parent_1)
    assert len(reqs_cleared) == 0


def test_framework_overrides(isolated_db, request):
    """Test explicit manual core framework status overrides."""
    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    parent_1 = _mod_identity(manager.db, "test_game", "100")

    mock_local_mods = [
        {"mod_uid": parent_1, "title": "Obscure Core Tool", "status": "Disabled"},
    ]

    # Without override or dependents, mod 500 is not detected as framework
    fw_ids = manager.get_framework_mod_uids("test_game", local_mods=mock_local_mods)
    assert parent_1 not in fw_ids

    # Explicitly mark 500 as core framework
    manager.set_framework_override("test_game", parent_1, True)
    fw_ids_after = manager.get_framework_mod_uids("test_game", local_mods=mock_local_mods)
    assert parent_1 in fw_ids_after

    # Explicitly unmark
    manager.set_framework_override("test_game", parent_1, False)
    fw_ids_unmarked = manager.get_framework_mod_uids("test_game", local_mods=mock_local_mods)
    assert parent_1 not in fw_ids_unmarked


def test_delete_mod_requirement(isolated_db, request):
    """Test manual deletion of a requirement link."""
    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    parent_2 = _mod_identity(manager.db, "test_game", "101")

    isolated_db.save_mod_requirements(
        "test_game",
        parent_1,
        [{"req_mod_uid": parent_2, "req_mod_name": "Target Mod 999", "notes": ""}],
        [],
    )

    all_reqs = isolated_db.get_all_requirements_for_game("test_game")
    assert len(all_reqs) == 1

    manager.delete_mod_requirement("test_game", parent_1, parent_2)

    all_reqs_after = isolated_db.get_all_requirements_for_game("test_game")
    assert len(all_reqs_after) == 0


def test_delete_mod_requirements_and_batch(isolated_db, request):
    """Test delete_mod_requirements and batch clear sync markers and rows."""
    from dunamodmanager.core.manager import ModManager

    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    parent_2 = _mod_identity(manager.db, "test_game", "101")
    parent_3 = _mod_identity(manager.db, "test_game", "102")
    parent_4 = _mod_identity(manager.db, "test_game", "103")
    game_domain = "test_game"

    # Initially unsynced
    assert manager.has_mod_requirements_synced(game_domain, parent_1) is False

    # Save requirements
    isolated_db.save_mod_requirements(
        game_domain,
        parent_1,
        [{"req_mod_uid": parent_4, "req_mod_name": "Test Framework", "notes": ""}],
        [],
    )
    assert manager.has_mod_requirements_synced(game_domain, parent_1) is True
    assert len(manager.get_mod_requirements(game_domain, parent_1)) == 1

    # Delete single
    manager.delete_mod_requirements(game_domain, parent_1)
    assert manager.has_mod_requirements_synced(game_domain, parent_1) is False
    assert len(manager.get_mod_requirements(game_domain, parent_1)) == 0

    # Save multiple and batch delete
    isolated_db.save_mod_requirements(
        game_domain, parent_2, [{"req_mod_uid": parent_4, "req_mod_name": "Test Framework"}], []
    )
    isolated_db.save_mod_requirements(game_domain, parent_3, [], [])  # standalone 0 deps
    assert manager.has_mod_requirements_synced(game_domain, parent_2) is True
    assert manager.has_mod_requirements_synced(game_domain, parent_3) is True

    manager.delete_mod_requirements_batch(game_domain, [parent_2, parent_3])
    assert manager.has_mod_requirements_synced(game_domain, parent_2) is False
    assert manager.has_mod_requirements_synced(game_domain, parent_3) is False


def test_scoped_deletion_preserves_global_aliases_and_other_overrides(isolated_db, request):
    """Test deleting requirements for mod A does not touch global aliases or mod B overrides."""
    from dunamodmanager.core.manager import ModManager

    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    parent_2 = _mod_identity(manager.db, "test_game", "101")
    parent_3 = _mod_identity(manager.db, "test_game", "102")
    parent_4 = _mod_identity(manager.db, "test_game", "103")
    parent_5 = _mod_identity(manager.db, "test_game", "104")
    game_domain = "test_game"

    # 1. Global alias
    isolated_db.set_dependency_alias(
        game_domain,
        source_mod_uid=parent_1,
        target_mod_uid=parent_2,
        target_mod_name="Global Replacement",
        is_global=True,
    )

    # 2. Mod A requirements & overrides
    isolated_db.save_mod_requirements(
        game_domain,
        parent_3,
        [{"req_mod_uid": parent_1, "req_mod_name": "Req 999"}],
        [],
    )
    isolated_db.set_requirement_override(
        game_domain,
        mod_uid=parent_3,
        req_mod_uid=parent_1,
        is_optional=True,
    )

    # 3. Mod B requirements & overrides
    isolated_db.save_mod_requirements(
        game_domain,
        parent_4,
        [{"req_mod_uid": parent_5, "req_mod_name": "Req 888"}],
        [],
    )
    isolated_db.set_requirement_override(
        game_domain,
        mod_uid=parent_4,
        req_mod_uid=parent_5,
        is_ignored=True,
    )

    # Delete Mod A
    manager.delete_mod_requirements(game_domain, parent_3)

    # Verify Global Alias is NOT deleted
    aliases = isolated_db.get_dependency_aliases(game_domain)
    assert any(str(a["source_mod_uid"]) == parent_1 for a in aliases)

    # Verify Mod B overrides are NOT deleted
    overrides_b = isolated_db.get_requirement_overrides(game_domain, parent_4)
    assert len(overrides_b) == 1
    assert overrides_b[0]["is_ignored"] == 1


def test_requirements_repo_get_dependents_for_mod(tmp_path, request):
    db_file = tmp_path / "test_dependents.sqlite"
    db = DatabaseManager(db_file)
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    parent_3 = _mod_identity(db, "test_game", "102")
    game_id = "test_game"

    # Save Nexus requirements for Mod 1 (requires Mod 100)
    db.requirements.save_mod_requirements(
        game_id=game_id,
        mod_uid=parent_1,
        requirements=[
            {
                "req_mod_uid": parent_3,
                "req_mod_name": "Test Archive Framework",
                "notes": "Core extender",
                "url": "",
                "is_external": False,
            }
        ],
        dlc_reqs=[],
    )

    # Save Custom requirement for Mod 2 (requires Mod 100)
    db.requirements.add_custom_mod_requirement(
        game_id=game_id,
        mod_uid=parent_2,
        req_mod_uid=parent_3,
        req_mod_name="Test Archive Framework",
        notes="Custom link",
        is_optional=True,
    )

    # Get dependents for Mod 100
    dependents = db.requirements.get_dependents_for_mod(game_id, parent_3)
    assert len(dependents) == 2
    parent_ids = {str(d["mod_uid"]) for d in dependents}
    assert parent_ids == {parent_1, parent_2}

    # Check custom flag and optional flag
    mod2_dep = next(d for d in dependents if str(d["mod_uid"]) == parent_2)
    assert mod2_dep["is_custom"] is True
    assert mod2_dep["is_optional"] is True


def test_provider_resolution_precedes_requirement_persistence(isolated_db):
    """Provider URLs resolve at the service boundary before UUID persistence."""
    from dunamodmanager.core.models.enums import ModSourceType
    from dunamodmanager.core.services.provider_identity_service import ProviderIdentityService

    parent = _mod_identity(isolated_db, "test_game", "8327")
    service = ProviderIdentityService(isolated_db)
    resolved = service.resolve_requirements(
        "test_game",
        parent,
        [
            {
                "mod_name": "Test Framework",
                "url": "https://www.nexusmods.com/test_game/mods/4197",
                "is_external": True,
            },
            {
                "mod_name": "External Package",
                "url": "https://github.com/test_owner/test_repo",
                "is_external": True,
            },
        ],
    )
    isolated_db.save_mod_requirements("test_game", parent, resolved, [])
    rows = isolated_db.get_mod_requirements("test_game", parent)
    assert len(rows) == 2
    identities = {
        isolated_db.identities.get(row["req_mod_uid"]).source: isolated_db.identities.get(
            row["req_mod_uid"]
        )
        for row in rows
    }
    assert identities[ModSourceType.NEXUS].provider_mod_id == "4197"
    assert identities[ModSourceType.GITHUB].provider_mod_id == "test_owner/test_repo"
    assert identities[ModSourceType.NEXUS].mod_uid != identities[ModSourceType.GITHUB].mod_uid


def test_requirements_cache_isolated_across_databases(tmp_path):
    """Distinct DatabaseManager instances must not share cached requirements."""
    from contextlib import closing

    with (
        closing(DatabaseManager(tmp_path / "db_alpha.sqlite")) as db_a,
        closing(DatabaseManager(tmp_path / "db_beta.sqlite")) as db_b,
    ):
        parent_a = _mod_identity(db_a, "test_game", "100")
        dep_a = _mod_identity(db_a, "test_game", "200")
        parent_b = _mod_identity(db_b, "test_game", "300")
        dep_b = _mod_identity(db_b, "test_game", "400")

        db_a.save_mod_requirements(
            "test_game",
            parent_a,
            [{"req_mod_uid": dep_a, "req_mod_name": "Alpha Dependency"}],
            [],
        )
        db_b.save_mod_requirements(
            "test_game",
            parent_b,
            [{"req_mod_uid": dep_b, "req_mod_name": "Beta Dependency"}],
            [],
        )

        reqs_a = db_a.get_all_requirements_for_game("test_game")
        reqs_b = db_b.get_all_requirements_for_game("test_game")
        assert [r["req_mod_uid"] for r in reqs_a] == [dep_a]
        assert [r["req_mod_uid"] for r in reqs_b] == [dep_b]

        # Resetting one database must not clear or poison the other database's cache.
        db_a.reset_dependency_db()
        assert db_a.get_all_requirements_for_game("test_game") == []
        assert [r["req_mod_uid"] for r in db_b.get_all_requirements_for_game("test_game")] == [
            dep_b
        ]


def test_delete_mod_invalidates_scoped_requirements_cache_after_commit(tmp_path):
    """Deleting a mod invalidates the scoped requirements cache only after commit."""
    from contextlib import closing

    with closing(DatabaseManager(tmp_path / "db_delete.sqlite")) as db:
        parent = _mod_identity(db, "test_game", "100")
        dep = _mod_identity(db, "test_game", "200")
        db.save_mod_metadata("test_game", parent, {"name": "Parent Mod", "version": "1.0"})
        db.save_mod_requirements(
            "test_game",
            parent,
            [{"req_mod_uid": dep, "req_mod_name": "Dep Mod"}],
            [],
        )

        # Warm the scoped requirements cache.
        assert [r["req_mod_uid"] for r in db.get_all_requirements_for_game("test_game")] == [dep]

        # Rolled-back outer transaction must preserve cached requirements.
        try:
            with db.get_connection():
                db.delete_mod("test_game", parent)
                raise RuntimeError("abort delete")
        except RuntimeError:
            pass
        assert [r["req_mod_uid"] for r in db.get_all_requirements_for_game("test_game")] == [dep]

        # Committed deletion must immediately invalidate the scoped cache.
        db.delete_mod("test_game", parent)
        assert db.get_all_requirements_for_game("test_game") == []


def test_batch_requirement_writes_emit_single_game_event_and_suppress_on_rollback(tmp_path):
    """Batch requirement writes emit one game-scoped event on commit and none on rollback."""
    from contextlib import closing

    from dunamodmanager.core.events import DependenciesUpdated, event_bus

    with closing(DatabaseManager(tmp_path / "db_batch_reqs.sqlite")) as db:
        with closing(DatabaseManager(db.db_path)) as peer:
            mod_a = _mod_identity(db, "test_game", "101")
            mod_b = _mod_identity(db, "test_game", "102")
            mod_c = _mod_identity(db, "test_game", "103")
            dep = _mod_identity(db, "test_game", "201")
            batch_mods = [mod_a, mod_b, mod_c]

            # Warm caches on both primary and peer.
            assert db.get_all_requirements_for_game("test_game") == []
            assert peer.get_all_requirements_for_game("test_game") == []

            events: list[DependenciesUpdated] = []
            unsub = event_bus.subscribe(DependenciesUpdated, events.append)
            try:
                # 1. Rolled-back batch add emits no events and leaves caches empty.
                with pytest.raises(RuntimeError, match="abort batch add"):
                    with db.get_connection():
                        db.add_custom_mod_requirements_batch(
                            "test_game", batch_mods, dep, req_mod_name="Shared Dep"
                        )
                        raise RuntimeError("abort batch add")
                assert events == []
                assert db.get_all_requirements_for_game("test_game") == []
                assert peer.get_all_requirements_for_game("test_game") == []

                # 2. Committed batch add emits exactly one game-scoped event and refreshes peers.
                db.add_custom_mod_requirements_batch(
                    "test_game", batch_mods, dep, req_mod_name="Shared Dep"
                )
                assert [(e.game_id, e.mod_uid) for e in events] == [("test_game", None)]
                assert sorted(
                    r["mod_uid"] for r in db.get_all_requirements_for_game("test_game")
                ) == sorted(batch_mods)
                assert sorted(
                    r["mod_uid"] for r in peer.get_all_requirements_for_game("test_game")
                ) == sorted(batch_mods)

                events.clear()

                # 3. Rolled-back batch delete emits no events and preserves cached requirements.
                with pytest.raises(RuntimeError, match="abort batch delete"):
                    with db.get_connection():
                        db.delete_mod_requirements_batch("test_game", batch_mods)
                        raise RuntimeError("abort batch delete")
                assert events == []
                assert len(db.get_all_requirements_for_game("test_game")) == 3
                assert len(peer.get_all_requirements_for_game("test_game")) == 3

                # 4. Committed batch delete emits exactly one game-scoped event and clears peers.
                db.delete_mod_requirements_batch("test_game", batch_mods)
                assert [(e.game_id, e.mod_uid) for e in events] == [("test_game", None)]
                assert db.get_all_requirements_for_game("test_game") == []
                assert peer.get_all_requirements_for_game("test_game") == []
            finally:
                unsub()
