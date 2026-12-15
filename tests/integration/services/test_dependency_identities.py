"""Dependency consumers use UUID targets independently of provider/file identity."""

import sqlite3
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models import ModSourceType, ModStatus, ModTier, ProviderModReference
from dunamodmanager.core.plugins.models import ProxyOverrideRule
from dunamodmanager.core.services.dependency import tier_classifier
from dunamodmanager.core.services.dependency.facade import DependencyService
from dunamodmanager.core.troubleshooting.bisector import BisectorEngine
from tests.integration.identity_helpers import local_mod_identity


def _mod(db, raw, source=ModSourceType.NEXUS, game="test_game", installed=True):
    uid = db.identities.get_or_create(ProviderModReference(game, source, raw)).mod_uid
    db.save_mod_metadata(game, uid, {"name": "Same display name"})
    if installed:
        db.save_local_file(game, uid, f"{uid}.zip", ModStatus.ENABLED)
    return uid


def _service(db):
    return DependencyService(
        db, get_local_mods_fn=lambda game: db.get_installed_mod_summaries(game)
    )


def test_configured_loader_matches_provider_identity_and_exact_package_title(
    isolated_db, test_plugin
):
    db = isolated_db
    game = test_plugin.domain_name
    rule = ProxyOverrideRule(
        id="loader",
        name="Example Loader",
        target_dll="example",
        url="https://thunderstore.io/c/test-game/p/Team/ExampleLoaderPack_TestGame/",
    )
    test_plugin.proxy_overrides = [rule]
    test_plugin.framework_onboarding.rule_id = rule.id

    github = _mod(db, "Team/ExampleLoader", ModSourceType.GITHUB, game=game)
    package = _mod(db, "team/exampleloaderpack_testgame", ModSourceType.THUNDERSTORE, game=game)
    offsite = local_mod_identity(db, game).mod_uid
    db.save_local_file(game, offsite, "loader.zip", ModStatus.ENABLED)
    lookalike = _mod(db, "AnotherTeam/ExampleLoaderAddon", ModSourceType.THUNDERSTORE, game=game)
    for uid, name in {
        github: "Example Loader",
        package: "Renamed package",
        offsite: "ExampleLoaderPack TestGame",
        lookalike: "ExampleLoaderPack TestGame Add-on",
    }.items():
        db.save_mod_metadata(game, uid, {"name": name})
    service = _service(db)
    expected = {
        github: ModTier.ENGINE,
        package: ModTier.ENGINE,
        offsite: ModTier.ENGINE,
        lookalike: ModTier.STANDARD,
    }
    assert service.classify_mod_tiers(game) == expected
    assert service.classify_mod_tier(game, package, "Renamed package") == ModTier.ENGINE
    assert (
        service.classify_mod_tier(
            game, lookalike, "ExampleLoaderPack TestGame Add-on", in_degree=20
        )
        == ModTier.STANDARD
    )
    assert service.get_core_mod_uids(game) == {github, package, offsite}
    assert {
        node["mod_uid"]: node["tier"]
        for node in service.get_library_dependency_graph(game)["nodes"]
    } == expected

    service.set_framework_override(game, package, ModTier.UTILITY)
    assert service.get_utility_mod_uids(game) == {package}
    service.set_framework_override(game, package, ModTier.STANDARD)
    assert service.classify_mod_tiers(game)[package] == ModTier.STANDARD


def test_official_loader_identity_survives_release_title_changes(
    isolated_db, test_plugin, monkeypatch
):
    db = isolated_db
    game = test_plugin.domain_name
    package = "LoaderTeam/ExampleLoader"
    monkeypatch.setattr(
        tier_classifier, "_CORE_PROVIDER_PACKAGES", ((ModSourceType.GITHUB, package),)
    )
    official = _mod(db, package.lower(), ModSourceType.GITHUB, game=game)
    fork = _mod(db, "OtherTeam/ExampleLoader", ModSourceType.GITHUB, game=game)
    other_provider = _mod(db, package, ModSourceType.THUNDERSTORE, game=game)
    for uid in (official, fork, other_provider):
        db.save_mod_metadata(game, uid, {"name": "ExampleLoader linux x64"})

    service = _service(db)
    assert service.classify_mod_tiers(game) == {
        official: ModTier.ENGINE,
        fork: ModTier.STANDARD,
        other_provider: ModTier.STANDARD,
    }


@pytest.mark.parametrize(
    ("title", "category", "in_degree", "expected"),
    [
        ("Example Package", "Libraries", 0, ModTier.STANDARD),
        ("Example Package", "Libraries", 1, ModTier.UTILITY),
        ("Example Package", "Modders Resources", 1, ModTier.STANDARD),
        ("Example Package", "Modders Resources", 2, ModTier.UTILITY),
        ("Mod Settings", "User Interface", 1, ModTier.UTILITY),
        ("Mod Settings Add-on", "User Interface", 5, ModTier.STANDARD),
        ("Example Costume", "Appearance", 25, ModTier.STANDARD),
    ],
)
def test_shared_utility_requires_reusable_role_and_required_dependents(
    isolated_db, title, category, in_degree, expected
):
    db = isolated_db
    mod_uid = _mod(db, "100")
    assert (
        _service(db).classify_mod_tier("test_game", mod_uid, title, category, in_degree=in_degree)
        == expected
    )


def test_utility_evidence_counts_distinct_required_dependents(isolated_db):
    db = isolated_db
    game = "test_game"
    library, alias, client, second_client, prereq_a, prereq_b = (
        _mod(db, str(number)) for number in range(1, 7)
    )
    service = _service(db)
    db.save_mod_metadata(game, library, {"name": "Example Library"})
    db.save_mod_requirements(game, library, [{"req_mod_uid": uid} for uid in (prereq_a, prereq_b)])
    db.save_mod_requirements(game, client, [{"req_mod_uid": uid} for uid in (library, alias)])
    service.set_dependency_alias(game, alias, library, is_global=True)
    db.save_mod_requirements(
        game, second_client, [{"req_mod_uid": library, "notes": "Optional integration"}]
    )
    # Three declared rows resolve to one distinct required dependent. Give the
    # library enough requirements of its own to make the count decisive.
    service.add_custom_mod_requirement(game, library, second_client)
    assert service.classify_mod_tiers(game)[library] == ModTier.STANDARD

    service.set_requirement_override(game, second_client, library, is_optional=False)
    assert service.classify_mod_tiers(game)[library] == ModTier.UTILITY


def test_manager_dependency_queries_use_database_or_explicit_snapshot(isolated_db, request):
    db = isolated_db
    parent = _mod(db, "100")
    target = _mod(db, "200")
    db.save_mod_requirements(
        "test_game", parent, [{"req_mod_uid": target, "req_mod_name": "Target"}]
    )
    manager = ModManager(db=db)
    request.addfinalizer(manager.close)
    manager.get_local_mods = MagicMock(side_effect=AssertionError("Unexpected library scan"))

    assert manager.get_dependency_status("test_game", parent)[0]["status"] == "enabled"
    assert (
        manager.get_dependency_statuses_batch("test_game", [parent])[parent][0]["status"]
        == "enabled"
    )
    assert (
        manager.get_dependency_status("test_game", parent, local_mods=[])[0]["status"] == "missing"
    )
    assert (
        manager.get_dependency_statuses_batch("test_game", [parent], local_mods=[])[parent][0][
            "status"
        ]
        == "missing"
    )

    manager.set_requirement_override("test_game", parent, target, is_ignored=True)
    ignored = manager.get_ignored_dependencies("test_game")
    assert len(ignored) == 1
    assert ignored[0]["parent_mod_title"] == "Same display name"
    summary = manager.get_ignored_dependencies_summary("test_game")
    assert len(summary) == 1
    assert summary[0]["req_mod_uid"] == target
    manager.get_local_mods.assert_not_called()


def test_missing_target_does_not_match_other_provider_with_same_name(isolated_db):
    db = isolated_db
    parent = _mod(db, "100")
    target = _mod(db, "200", installed=False)
    unrelated = _mod(db, "Team/Package", ModSourceType.GITHUB)
    db.save_mod_requirements(
        "test_game", parent, [{"req_mod_uid": target, "req_mod_name": "Same display name"}]
    )
    service = _service(db)
    status = service.get_dependency_status("test_game", parent)
    assert status[0]["effective_req_uid"] == target
    assert status[0]["status"] == "missing"
    assert service.get_unsatisfied_mod_uids("test_game") == {parent}
    graph = service.get_library_dependency_graph("test_game")
    assert any(edge["source"] == parent and edge["target"] == target for edge in graph["edges"])
    assert not any(
        edge["source"] == parent and edge["target"] == unrelated for edge in graph["edges"]
    )
    node = next(node for node in graph["nodes"] if node["id"] == target)
    assert node["provider_mod_id"] == "200"
    assert node["upstream_url"] == "https://www.nexusmods.com/test_game/mods/200"
    assert node["status"] == "missing"


def test_scoped_alias_and_replacement_are_uuid_relationships(isolated_db):
    db = isolated_db
    parent = _mod(db, "100")
    second = _mod(db, "101")
    target = _mod(db, "200", installed=False)
    alias = _mod(db, "Team/Package", ModSourceType.GITHUB)
    replacement = _mod(db, "Space/Package", ModSourceType.THUNDERSTORE)
    for uid in (parent, second):
        db.save_mod_requirements(
            "test_game", uid, [{"req_mod_uid": target, "req_mod_name": "Target"}]
        )
    service = _service(db)
    service.set_dependency_alias("test_game", target, alias, is_global=False, scoped_mod_uid=parent)
    service.set_requirement_override("test_game", second, target, replacement_mod_uid=replacement)
    statuses = service.get_dependency_statuses_batch("test_game", [parent, second])
    assert statuses[parent][0]["effective_req_uid"] == alias
    assert statuses[second][0]["effective_req_uid"] == replacement
    assert all(rows[0]["status"] == "enabled" for rows in statuses.values())
    assert not service.get_unsatisfied_mod_uids("test_game")
    assert service.get_synced_mod_uids("test_game", [parent, second]) == {parent, second}
    graph = service.get_library_dependency_graph("test_game")
    assert {(edge["source"], edge["target"]) for edge in graph["edges"]} == {
        (parent, alias),
        (second, replacement),
    }
    assert service.classify_mod_tiers("test_game").keys() == {parent, second, alias, replacement}


def test_cross_game_dependency_rejected_without_changing_graph(isolated_db):
    db = isolated_db
    parent = _mod(db, "100")
    target = _mod(db, "200", game="other_game")
    service = _service(db)
    with pytest.raises(sqlite3.IntegrityError):
        service.add_custom_mod_requirement("test_game", parent, target)
    assert service.get_mod_requirements("test_game", parent) == []
    assert service.get_library_dependency_graph("test_game")["edges"] == []


def test_bisector_batch_traversal_preserves_effective_requirements(isolated_db, monkeypatch):
    db = isolated_db
    from unittest.mock import patch

    from dunamodmanager.core.services.dependency import requirement_checker

    parent, left, right, shared, custom, optional, ignored, external, alias, replacement = (
        _mod(db, str(i)) for i in range(1, 11)
    )
    raw_alias = _mod(db, "1001", installed=False)
    raw_replacement = _mod(db, "1002", installed=False)
    db.save_mod_requirements(
        "test_game",
        parent,
        [
            {"req_mod_uid": left},
            {"req_mod_uid": right},
            {"req_mod_uid": optional, "notes": "optional"},
            {"req_mod_uid": ignored},
            {"req_mod_uid": external, "is_external": True},
            {"req_mod_uid": raw_alias},
        ],
    )
    db.save_mod_requirements("test_game", left, [{"req_mod_uid": shared}])
    db.save_mod_requirements(
        "test_game",
        right,
        [
            {"req_mod_uid": shared},
            {"req_mod_uid": raw_replacement},
        ],
    )
    service = _service(db)
    service.add_custom_mod_requirement("test_game", parent, custom)
    service.set_requirement_override("test_game", parent, ignored, is_ignored=True)
    service.set_requirement_override(
        "test_game", right, raw_replacement, replacement_mod_uid=replacement
    )
    service.set_dependency_alias(
        "test_game", raw_alias, alias, is_global=False, scoped_mod_uid=parent
    )
    engine = BisectorEngine(manager=None, dependency_service=service)
    engine.initial_active_ids = {
        parent,
        left,
        right,
        shared,
        custom,
        optional,
        ignored,
        external,
        alias,
        replacement,
    }
    engine.never_include_ids = {custom}

    def unexpected_single(*args, **kwargs):
        raise AssertionError("Successful batch traversal must not evaluate each mod separately")

    monkeypatch.setattr(service, "get_dependency_status", unexpected_single)
    with patch.object(
        requirement_checker, "_build_local_maps", wraps=requirement_checker._build_local_maps
    ) as build_maps:
        closure = engine.compute_transitive_closure({parent}, "test_game")
        assert closure == {parent, left, right, shared, custom, alias, replacement}
        # Bound library-wide normalization even when a frontier has several parents.
        assert build_maps.call_count < len(closure)
    assert len(engine.dependency_conflicts) == 1
    assert custom in engine.dependency_conflicts[0]
    ordered = engine._sort_candidates_by_dependencies(
        [parent, left, right, shared, custom, alias, replacement], "test_game"
    )
    for dependent, prerequisite in (
        (parent, left),
        (parent, right),
        (parent, custom),
        (parent, alias),
        (left, shared),
        (right, shared),
        (right, replacement),
    ):
        assert ordered.index(prerequisite) < ordered.index(dependent)


def test_bisector_dependency_reads_reflect_changes_between_calls_and_games(isolated_db):
    db = isolated_db
    parent, first, second, custom = (_mod(db, str(i)) for i in range(1, 5))
    db.save_mod_requirements("test_game", parent, [{"req_mod_uid": first}])
    service = _service(db)
    engine = BisectorEngine(manager=None, dependency_service=service)
    assert engine.compute_transitive_closure({parent}, "test_game") == {parent, first}
    service.set_dependency_alias("test_game", first, second, is_global=True)
    service.add_custom_mod_requirement("test_game", parent, custom)
    assert engine.compute_transitive_closure({parent}, "test_game") == {parent, second, custom}
    service.set_requirement_override("test_game", parent, first, is_optional=True)
    assert engine.compute_transitive_closure({parent}, "test_game") == {parent, custom}
    other_parent = _mod(db, "1", game="other_game")
    other_child = _mod(db, "2", game="other_game")
    db.save_mod_requirements("other_game", other_parent, [{"req_mod_uid": other_child}])
    assert engine.compute_transitive_closure({other_parent}, "other_game") == {
        other_parent,
        other_child,
    }
    assert engine.compute_transitive_closure({parent}, "test_game") == {parent, custom}


def test_bisector_batch_failure_falls_back_to_individual_requirements(isolated_db, monkeypatch):
    db = isolated_db
    parent, child = (_mod(db, str(i)) for i in range(1, 3))
    db.save_mod_requirements("test_game", parent, [{"req_mod_uid": child}])
    service = _service(db)
    engine = BisectorEngine(manager=None, dependency_service=service)

    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError("Batch read unavailable")

    monkeypatch.setattr(db, "get_all_requirements_for_game", unavailable)
    assert engine.compute_transitive_closure({parent}, "test_game") == {parent, child}
    assert engine._sort_candidates_by_dependencies([parent, child], "test_game") == [child, parent]


def test_deactivation_keeps_other_enabled_component_as_provider(isolated_db):
    db = isolated_db
    parent = _mod(db, "100")
    target = _mod(db, "200")
    db.save_mod_requirements("test_game", parent, [{"req_mod_uid": target}])
    local = [
        {
            "mod_uid": parent,
            "title": "Parent",
            "status": ModStatus.ENABLED,
            "active_file_name": "parent.zip",
        },
        {
            "mod_uid": target,
            "title": "First",
            "status": ModStatus.ENABLED,
            "active_file_name": "first.zip",
        },
        {
            "mod_uid": target,
            "title": "Second",
            "status": ModStatus.ENABLED,
            "active_file_name": "second.zip",
        },
    ]
    service = DependencyService(db, get_local_mods_fn=lambda _: local)
    assert service.get_deactivation_impact("test_game", ["first.zip"], [target]) == {}
    broken = service.get_deactivation_impact("test_game", ["first.zip", "second.zip"], [target])
    assert broken[target][0]["mod_uid"] == parent


def test_search_keeps_provider_identifier_separate_from_library_uuid(isolated_db):
    db = isolated_db
    from dunamodmanager.core.utils.search import score_search_match

    # Deterministically verify with the UUID containing numeric sequence "201"
    failing_uid = "1397d482-b207-4df1-bed5-f16dd4492018"
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO mod_identities (mod_uid, game_domain, source, provider_mod_id) "
            "VALUES (?, ?, ?, ?)",
            (failing_uid, "test_game", ModSourceType.NEXUS.value, "200"),
        )
    uid = _mod(db, "200")
    assert uid == failing_uid

    item = {"mod_uid": uid, "provider_mod_id": "200", "title": "Synthetic Item"}

    # 1. Exact provider-ID matching
    assert score_search_match(item, "200") == 2000
    assert score_search_match(item, "#200") == 2000

    # 2. Exact library-UUID matching
    assert score_search_match(item, uid) == 2000

    # 3. Partial UUID matching according to established contract (non-numeric prefix/segment)
    assert score_search_match(item, uid[:8]) > 0
    assert score_search_match(item, "b207") > 0

    # 4. Numeric query absent from provider ID but present inside UUID
    assert "201" in uid
    assert "2018" in uid
    assert score_search_match(item, "201") == 0
    assert score_search_match(item, "2018") == 0
