"""Integration tests for dependency conflicts, cycle detection, and overview aggregation."""

from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.manager import ModManager


def test_circular_dependency_detection_two_mods(tmp_env):
    """Test detecting circular dependency between two enabled mods."""
    manager: ModManager = tmp_env["manager"]
    db: DatabaseManager = tmp_env["db"]
    domain = tmp_env["game_domain"]
    parent_1 = _mod_identity(db, domain, "100")
    parent_2 = _mod_identity(db, domain, "101")
    game_name = tmp_env["game_name"]

    # Mod 10 requires Mod 20, Mod 20 requires Mod 10
    db.save_mod_metadata(domain, parent_1, {"name": "Synthetic Mod A"})
    db.save_mod_metadata(domain, parent_2, {"name": "Synthetic Mod B"})

    db.requirements.save_mod_requirements(
        domain,
        parent_1,
        [{"req_mod_uid": parent_2, "req_mod_name": "Synthetic Mod B", "notes": ""}],
    )
    db.requirements.save_mod_requirements(
        domain,
        parent_2,
        [{"req_mod_uid": parent_1, "req_mod_name": "Synthetic Mod A", "notes": ""}],
    )

    local_mods = [
        {"mod_uid": parent_1, "title": "Synthetic Mod A", "status": "Enabled"},
        {"mod_uid": parent_2, "title": "Synthetic Mod B", "status": "Enabled"},
    ]

    cycles = manager.dependency_service.find_dependency_cycles(game_name, local_mods=local_mods)
    assert len(cycles) == 1
    assert set(cycles[0]["cycle"][:-1]) == {parent_1, parent_2}

    conflicts_with_mods = manager.dependency_service.find_dependency_conflicts(
        game_name, local_mods=local_mods
    )
    assert len(conflicts_with_mods) == 1
    assert conflicts_with_mods[0]["type"] == "cycle"


def test_circular_dependency_ignored_when_mod_disabled(tmp_env):
    """Test cycle is not reported if one of the participating mods is disabled."""
    manager: ModManager = tmp_env["manager"]
    db: DatabaseManager = tmp_env["db"]
    domain = tmp_env["game_domain"]
    parent_1 = _mod_identity(db, domain, "100")
    parent_2 = _mod_identity(db, domain, "101")
    game_name = tmp_env["game_name"]

    db.save_mod_metadata(domain, parent_1, {"name": "Synthetic Mod A"})
    db.save_mod_metadata(domain, parent_2, {"name": "Synthetic Mod B"})

    db.requirements.save_mod_requirements(
        domain,
        parent_1,
        [{"req_mod_uid": parent_2, "req_mod_name": "Synthetic Mod B", "notes": ""}],
    )
    db.requirements.save_mod_requirements(
        domain,
        parent_2,
        [{"req_mod_uid": parent_1, "req_mod_name": "Synthetic Mod A", "notes": ""}],
    )

    # Mod 20 is Disabled
    local_mods = [
        {"mod_uid": parent_1, "title": "Synthetic Mod A", "status": "Enabled"},
        {"mod_uid": parent_2, "title": "Synthetic Mod B", "status": "Disabled"},
    ]

    cycles = manager.dependency_service.find_dependency_cycles(game_name, local_mods=local_mods)
    assert len(cycles) == 0


def test_find_dependencies_overview_aggregation(tmp_env):
    """Test find_dependencies_overview aggregates missing, conflicts, aliases, and overrides."""
    manager: ModManager = tmp_env["manager"]
    db: DatabaseManager = tmp_env["db"]
    domain = tmp_env["game_domain"]
    parent_1 = _mod_identity(db, domain, "100")
    parent_2 = _mod_identity(db, domain, "101")
    parent_3 = _mod_identity(db, domain, "102")
    parent_4 = _mod_identity(db, domain, "103")
    game_name = tmp_env["game_name"]

    db.save_mod_metadata(domain, parent_1, {"name": "Synthetic Mod A"})
    db.save_mod_metadata(domain, parent_2, {"name": "Synthetic Mod B"})

    # Mod 10 requires missing Mod 99
    db.requirements.save_mod_requirements(
        domain,
        parent_1,
        [{"req_mod_uid": parent_4, "req_mod_name": "Missing Required Lib", "notes": ""}],
    )

    local_mods = [
        {"mod_uid": parent_1, "title": "Synthetic Mod A", "status": "Enabled"},
        {"mod_uid": parent_2, "title": "Synthetic Mod B", "status": "Enabled"},
    ]

    # Add an alias
    manager.set_dependency_alias(
        game_name,
        source_mod_uid=parent_3,
        target_mod_uid=parent_2,
        target_mod_name="Synthetic Mod B",
        is_global=True,
    )

    overview = manager.dependency_service.find_dependencies_overview(
        game_name, local_mods=local_mods
    )

    assert overview["total_missing"] == 1
    assert len(overview["items"]) == 1
    assert overview["conflicts_count"] == 0
    assert overview["aliases_count"] == 1
    assert overview["aliases"][0]["source_mod_uid"] == parent_3


def test_circular_dependency_deduplication(tmp_env):
    """Test that circular dependencies are deduplicated and canonically reported."""
    manager: ModManager = tmp_env["manager"]
    db: DatabaseManager = tmp_env["db"]
    domain = tmp_env["game_domain"]
    parent_1 = _mod_identity(db, domain, "100")
    parent_2 = _mod_identity(db, domain, "101")
    game_name = tmp_env["game_name"]

    # Mod 10 <-> Mod 20 circular dependency
    db.save_mod_metadata(domain, parent_1, {"name": "Mod 10"})
    db.save_mod_metadata(domain, parent_2, {"name": "Mod 20"})

    db.requirements.save_mod_requirements(
        domain,
        parent_1,
        [{"req_mod_uid": parent_2, "req_mod_name": "Mod 20", "notes": ""}],
    )
    db.requirements.save_mod_requirements(
        domain,
        parent_2,
        [{"req_mod_uid": parent_1, "req_mod_name": "Mod 10", "notes": ""}],
    )

    local_mods = [
        {"mod_uid": parent_1, "title": "Mod 10", "status": "Enabled"},
        {"mod_uid": parent_2, "title": "Mod 20", "status": "Enabled"},
    ]

    cycles = manager.dependency_service.find_dependency_cycles(game_name, local_mods=local_mods)
    # Even though DFS could explore 10 -> 20 -> 10 and 20 -> 10 -> 20,
    # exactly 1 cycle should be returned
    assert len(cycles) == 1
    assert cycles[0]["cycle"][0] == cycles[0]["cycle"][-1]
    assert set(cycles[0]["cycle"][:-1]) == {parent_1, parent_2}
    assert cycles[0]["description"] in {"Mod 10 ➔ Mod 20 ➔ Mod 10", "Mod 20 ➔ Mod 10 ➔ Mod 20"}

    conflicts = manager.dependency_service.find_dependency_conflicts(
        game_name,
        local_mods=local_mods,
    )
    assert len(conflicts) == 1
    assert conflicts[0]["severity"] == "info"
    assert conflicts[0]["title"] == "Circular Reference (2 mods)"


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
