"""Unit and integration tests for core manager features and workflows."""

from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.services.dependency import DependencyService


def test_find_missing_dependencies(tmp_env):
    """Test modbase-wide missing dependency detection."""
    manager: ModManager = tmp_env["manager"]
    db: DatabaseManager = tmp_env["db"]
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    parent_3 = _mod_identity(db, "test_game", "102")
    parent_4 = _mod_identity(db, "test_game", "103")
    domain = tmp_env["game_domain"]
    game_name = tmp_env["game_name"]

    # Insert installed mods
    db.save_mod_metadata(domain, parent_1, {"name": "Installed Mod A"})
    db.save_mod_metadata(domain, parent_2, {"name": "Installed Mod B"})

    # Mod 10 requires missing Mod 99 and missing optional Mod 88
    db.requirements.save_mod_requirements(
        domain,
        parent_1,
        [
            {"req_mod_uid": parent_3, "req_mod_name": "Core Lib", "notes": ""},
            {
                "req_mod_uid": parent_4,
                "req_mod_name": "Extra Textures",
                "notes": "Optional recommendation",
            },
        ],
    )

    local_mods = [
        {"mod_uid": parent_1, "title": "Installed Mod A"},
        {"mod_uid": parent_2, "title": "Installed Mod B"},
    ]

    analysis = manager.dependency_service.find_missing_dependencies(
        game_name, local_mods=local_mods
    )

    assert analysis["total_missing"] == 1
    assert analysis["total_optional_missing"] == 1
    assert analysis["affected_mods_count"] == 1
    assert len(analysis["items"]) == 2

    # Check that item 99 is marked not optional
    item_99 = next(it for it in analysis["items"] if it["req_mod_uid"] == parent_3)
    assert not item_99["is_optional"]
    assert item_99["required_by"][0]["mod_uid"] == parent_1

    # Alias Mod 99 to installed Mod 20
    manager.set_dependency_alias(
        game_name,
        source_mod_uid=parent_3,
        target_mod_uid=parent_2,
        target_mod_name="Installed Mod B",
        is_global=True,
    )

    # Re-analyze
    analysis2 = manager.dependency_service.find_missing_dependencies(
        game_name, local_mods=local_mods
    )
    assert analysis2["total_missing"] == 0
    assert analysis2["resolved_via_aliases_count"] == 1


def test_find_missing_dependencies_installed_enabled_status(tmp_env):
    """Test that dependency analyzer requires dependencies and parents to be enabled."""
    manager: ModManager = tmp_env["manager"]
    db: DatabaseManager = tmp_env["db"]
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    parent_3 = _mod_identity(db, "test_game", "102")
    parent_4 = _mod_identity(db, "test_game", "103")
    parent_5 = _mod_identity(db, "test_game", "104")
    parent_6 = _mod_identity(db, "test_game", "105")
    domain = tmp_env["game_domain"]
    game_name = tmp_env["game_name"]

    # 1. Mod 10 (Enabled) requires Mod 20 (Downloaded/Disabled)
    db.save_mod_metadata(domain, parent_1, {"name": "Active Mod"})
    db.save_mod_metadata(domain, parent_2, {"name": "Disabled Dependency"})
    db.requirements.save_mod_requirements(
        domain,
        parent_1,
        [{"req_mod_uid": parent_2, "req_mod_name": "Disabled Dependency", "notes": ""}],
    )

    local_mods = [
        {"mod_uid": parent_1, "title": "Active Mod", "status": "Enabled"},
        {"mod_uid": parent_2, "title": "Disabled Dependency", "status": "Disabled"},
    ]

    analysis = manager.dependency_service.find_missing_dependencies(
        game_name, local_mods=local_mods
    )

    # Mod 20 is downloaded but disabled -> should be flagged as unsatisfied
    assert analysis["total_missing"] == 1
    assert analysis["affected_mods_count"] == 1
    assert len(analysis["items"]) == 1
    item = analysis["items"][0]
    assert item["req_mod_uid"] == parent_2
    assert item["is_downloaded"] is True

    # 2. When Mod 20 is enabled, requirement becomes satisfied
    local_mods_enabled = [
        {"mod_uid": parent_1, "title": "Active Mod", "status": "Enabled"},
        {"mod_uid": parent_2, "title": "Disabled Dependency", "status": "Enabled"},
    ]
    analysis_enabled = manager.dependency_service.find_missing_dependencies(
        game_name, local_mods=local_mods_enabled
    )
    assert analysis_enabled["total_missing"] == 0
    assert analysis_enabled["affected_mods_count"] == 0

    # 3. If parent mod is Disabled, its requirements are NOT analyzed
    db.save_mod_metadata(domain, parent_3, {"name": "Inactive Parent Mod"})
    db.requirements.save_mod_requirements(
        domain,
        parent_3,
        [{"req_mod_uid": parent_6, "req_mod_name": "Nonexistent Mod", "notes": ""}],
    )
    local_mods_disabled_parent = [
        {"mod_uid": parent_3, "title": "Inactive Parent Mod", "status": "Disabled"},
    ]
    analysis_disabled_parent = manager.dependency_service.find_missing_dependencies(
        game_name, local_mods=local_mods_disabled_parent
    )
    assert analysis_disabled_parent["total_missing"] == 0
    assert analysis_disabled_parent["affected_mods_count"] == 0

    # 4. Alias to a disabled mod does not resolve dependency until target is enabled
    db.save_mod_metadata(domain, parent_4, {"name": "Mod Requiring Alias"})
    db.requirements.save_mod_requirements(
        domain,
        parent_4,
        [{"req_mod_uid": parent_5, "req_mod_name": "Ghost Lib", "notes": ""}],
    )
    manager.set_dependency_alias(
        game_name,
        source_mod_uid=parent_5,
        target_mod_uid=parent_2,
        target_mod_name="Disabled Dependency",
        is_global=True,
    )

    # Mod 20 is disabled
    local_mods_alias_disabled = [
        {"mod_uid": parent_4, "title": "Mod Requiring Alias", "status": "Enabled"},
        {"mod_uid": parent_2, "title": "Disabled Dependency", "status": "Disabled"},
    ]
    analysis_alias = manager.dependency_service.find_missing_dependencies(
        game_name, local_mods=local_mods_alias_disabled
    )
    assert analysis_alias["total_missing"] == 1
    assert analysis_alias["resolved_via_aliases_count"] == 0

    # Mod 20 is enabled
    local_mods_alias_enabled = [
        {"mod_uid": parent_4, "title": "Mod Requiring Alias", "status": "Enabled"},
        {"mod_uid": parent_2, "title": "Disabled Dependency", "status": "Enabled"},
    ]
    analysis_alias_ok = manager.dependency_service.find_missing_dependencies(
        game_name, local_mods=local_mods_alias_enabled
    )
    assert analysis_alias_ok["total_missing"] == 0
    assert analysis_alias_ok["resolved_via_aliases_count"] == 1


def test_affected_mods_keep_required_reasons_per_parent(tmp_env):
    db = tmp_env["db"]
    service = tmp_env["manager"].dependency_service
    domain, game = tmp_env["game_domain"], tmp_env["game_name"]
    alpha, beta, optional, satisfied, inactive, disabled, enabled, shared, ignored, external = (
        _mod_identity(db, domain, str(provider_id)) for provider_id in range(100, 110)
    )
    framework = {"req_mod_uid": shared, "req_mod_name": "Shared Framework"}
    db.requirements.save_mod_requirements(
        domain,
        alpha,
        [
            framework,
            {"req_mod_uid": disabled, "req_mod_name": "Utility"},
            {"req_mod_uid": ignored, "req_mod_name": "Ignored Requirement"},
            {"req_mod_uid": external, "req_mod_name": "External Tool", "is_external": True},
        ],
    )
    db.requirements.set_requirement_override(domain, alpha, ignored, is_ignored=True)
    db.requirements.save_mod_requirements(
        domain, optional, [{**framework, "notes": "Optional recommendation"}]
    )
    for parent in (beta, satisfied, inactive):
        db.requirements.save_mod_requirements(domain, parent, [framework])
    for parent, target in ((beta, disabled), (satisfied, enabled)):
        service.set_dependency_alias(game, shared, target, is_global=False, scoped_mod_uid=parent)

    local_mods = [
        {"mod_uid": uid, "title": title, "status": status}
        for uid, title, status in (
            (alpha, "Alpha", "Enabled"),
            (beta, "Beta", "Enabled"),
            (optional, "Optional Parent", "Enabled"),
            (satisfied, "Satisfied Parent", "Enabled"),
            (inactive, "Inactive Parent", "Disabled"),
            (disabled, "Utility", "Downloaded"),
            (enabled, "Enabled Replacement", "Enabled"),
        )
    ]
    analysis = service.find_dependencies_overview(game, local_mods=local_mods)

    assert analysis["affected_mods_count"] == 2
    assert analysis["affected_mods"] == [
        {
            "mod_uid": alpha,
            "title": "Alpha",
            "missing": ["Shared Framework"],
            "disabled": ["Utility"],
        },
        {"mod_uid": beta, "title": "Beta", "missing": [], "disabled": ["Utility"]},
    ]


def test_optional_dependency_keywords(tmp_env):
    """Test extended keywords and pattern matching for optional dependencies."""
    dep_service: DependencyService = tmp_env["manager"].dependency_service

    assert dep_service.is_notes_matching_optional("Optional recommendation for better lighting")
    assert dep_service.is_notes_matching_optional("Recommended preset")
    assert dep_service.is_notes_matching_optional("Nice to have for HDR displays")
    assert dep_service.is_notes_matching_optional("Not mandatory, highly recommended")
    assert dep_service.is_notes_matching_optional("Soft dependency for optional quests")
    assert dep_service.is_notes_matching_optional("Alternative texture pack")
    assert not dep_service.is_notes_matching_optional("Mandatory core framework requirement")
    assert not dep_service.is_notes_matching_optional("Required script extender")


def test_multi_file_optional_dependency_resolution(tmp_env):
    """Test that an active main file with inactive optional files satisfies dependencies."""
    manager: ModManager = tmp_env["manager"]
    db: DatabaseManager = tmp_env["db"]
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    domain = tmp_env["game_domain"]
    game_name = tmp_env["game_name"]

    # Mod 100 requires Mod 30297
    db.save_mod_metadata(domain, parent_1, {"name": "Dependent Mod"})
    db.save_mod_metadata(domain, parent_2, {"name": "Garage"})
    db.requirements.save_mod_requirements(
        domain,
        parent_1,
        [{"req_mod_uid": parent_2, "req_mod_name": "Garage", "notes": ""}],
    )

    # Garage has Main file (Enabled) and Optional extension (Disabled).
    # Optional extension is placed AFTER Main in list to test overwrite prevention.
    local_mods = [
        {"mod_uid": parent_1, "title": "Dependent Mod", "status": "Enabled"},
        {
            "mod_uid": parent_2,
            "title": "Garage",
            "status": "Enabled",
            "file_name": "garage_main.zip",
            "is_optional_file": False,
            "file_category_name": "MAIN",
        },
        {
            "mod_uid": parent_2,
            "title": "Garage · Extension X",
            "status": "Disabled",
            "file_name": "garage_ext.zip",
            "is_optional_file": True,
            "file_category_name": "OPTIONAL",
        },
    ]

    # Evaluate dependency statuses
    statuses = manager.get_dependency_status(game_name, parent_1, local_mods=local_mods)
    assert len(statuses) == 1
    assert statuses[0]["status"] == "enabled"
    assert statuses[0]["is_installed"] is True

    # Find missing dependencies
    analysis = manager.dependency_service.find_missing_dependencies(
        game_name, local_mods=local_mods
    )
    assert analysis["total_missing"] == 0

    # If Main is Disabled and Optional is Enabled, Main takes precedence as primary provider
    local_mods_disabled_main = [
        {"mod_uid": parent_1, "title": "Dependent Mod", "status": "Enabled"},
        {
            "mod_uid": parent_2,
            "title": "Garage",
            "status": "Disabled",
            "file_name": "garage_main.zip",
            "is_optional_file": False,
            "file_category_name": "MAIN",
        },
        {
            "mod_uid": parent_2,
            "title": "Garage · Extension X",
            "status": "Enabled",
            "file_name": "garage_ext.zip",
            "is_optional_file": True,
            "file_category_name": "OPTIONAL",
        },
    ]
    statuses_disabled = manager.get_dependency_status(
        game_name, parent_1, local_mods=local_mods_disabled_main
    )
    assert len(statuses_disabled) == 1
    assert statuses_disabled[0]["status"] == "disabled"


def test_deactivation_impact_optional_files(tmp_env):
    """Test get_deactivation_impact differentiates between optional files and main provider."""
    manager: ModManager = tmp_env["manager"]
    db: DatabaseManager = tmp_env["db"]
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    domain = tmp_env["game_domain"]
    game_name = tmp_env["game_name"]

    db.save_mod_metadata(domain, parent_1, {"name": "Dependent Mod"})
    db.save_mod_metadata(domain, parent_2, {"name": "Garage"})
    db.requirements.save_mod_requirements(
        domain,
        parent_1,
        [{"req_mod_uid": parent_2, "req_mod_name": "Garage", "notes": ""}],
    )

    local_mods = [
        {"mod_uid": parent_1, "title": "Dependent Mod", "status": "Enabled"},
        {
            "mod_uid": parent_2,
            "title": "Garage",
            "status": "Enabled",
            "file_name": "garage_main.zip",
            "active_file_name": "garage_main.zip",
            "is_optional_file": False,
            "file_category_name": "MAIN",
        },
        {
            "mod_uid": parent_2,
            "title": "Garage · Extension X",
            "status": "Enabled",
            "file_name": "garage_ext.zip",
            "active_file_name": "garage_ext.zip",
            "is_optional_file": True,
            "file_category_name": "OPTIONAL",
        },
    ]

    # Point manager to our mock local mods
    manager.get_local_mods = lambda g: local_mods

    # 1. Deactivating ONLY the optional file -> No impact!
    impact_opt = manager.get_deactivation_impact(
        game_name,
        target_file_names={"garage_ext.zip"},
        target_mod_uids={parent_2},
    )
    assert impact_opt == {}

    # 2. Deactivating the main file -> Mod 100 is impacted!
    impact_main = manager.get_deactivation_impact(
        game_name,
        target_file_names={"garage_main.zip"},
        target_mod_uids={parent_2},
    )
    assert parent_2 in impact_main
    assert any(d["mod_uid"] == parent_1 for d in impact_main[parent_2])

    # 3. Deactivating BOTH files -> Mod 100 is impacted!
    impact_both = manager.get_deactivation_impact(
        game_name,
        target_file_names={"garage_main.zip", "garage_ext.zip"},
        target_mod_uids={parent_2},
    )
    assert parent_2 in impact_both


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
