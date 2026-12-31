from unittest.mock import MagicMock, patch

from dunamodmanager.core.api import NexusAPIClient
from dunamodmanager.core.manager import ModManager
from tests.integration.identity_helpers import local_mod_identity
from tests.integration.identity_helpers import mod_identity as _mod_identity


def test_api_get_mod_requirements(request):
    parent_1 = "28390"
    client = NexusAPIClient()
    request.addfinalizer(client.close)

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.headers = {}
    mock_response.json.return_value = {
        "data": {
            "mod": {
                "modId": 28390,
                "name": "Test Base Mod",
                "legacyModRequirementsEnabled": True,
                "modRequirements": {
                    "nexusRequirements": {
                        "totalCount": 2,
                        "nodes": [
                            {
                                "modId": 7780,
                                "modName": "Test Core Library",
                                "notes": "Required",
                                "url": "https://example.com/7780",
                                "externalRequirement": False,
                            },
                            {
                                "modId": 32370,
                                "modName": "Test Item Framework",
                                "notes": "Optional - for item editor",
                                "url": "",
                                "externalRequirement": False,
                            },
                        ],
                    },
                    "dlcRequirements": [
                        {
                            "notes": "Required DLC",
                            "gameExpansion": {
                                "id": "1",
                                "name": "Test Expansion",
                            },
                        }
                    ],
                    "modsRequiringThisMod": {
                        "totalCount": 1,
                        "nodes": [
                            {
                                "modId": 28800,
                                "modName": "Test Camera",
                                "notes": "",
                                "url": "",
                            }
                        ],
                    },
                },
            }
        }
    }

    with (
        patch.object(client, "_request_with_backoff", return_value=mock_response),
        patch.object(client, "resolve_numeric_game_id", return_value="3333"),
    ):
        res = client.get_mod_requirements("test_game", parent_1)

        assert res["mod_id"] == parent_1
        assert res["mod_name"] == "Test Base Mod"
        assert len(res["nexus_requirements"]) == 2
        assert res["nexus_requirements"][0]["mod_id"] == "7780"
        assert res["nexus_requirements"][0]["mod_name"] == "Test Core Library"
        assert len(res["dlc_requirements"]) == 1
        assert res["dlc_requirements"][0]["dlc_name"] == "Test Expansion"
        assert len(res["mods_requiring_this_mod"]) == 1


def test_manager_dependency_status_and_framework_detection(isolated_db, request):
    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    parent_2 = _mod_identity(manager.db, "test_game", "101")
    parent_3 = _mod_identity(manager.db, "test_game", "102")
    parent_4 = _mod_identity(manager.db, "test_game", "103")
    parent_5 = _mod_identity(manager.db, "test_game", "104")
    manager.db = isolated_db

    # Setup requirements:
    # Mod 28390 requires 7780 (Test Core Library) and 32370 (Test Item Framework, optional notes)
    # Mod 2804 requires 1511 (Script Extender)
    isolated_db.save_mod_requirements(
        "test_game",
        parent_1,
        [
            {
                "req_mod_uid": parent_3,
                "req_mod_name": "Test Core Library",
                "notes": "Required",
                "url": "",
                "is_external": False,
            },
            {
                "req_mod_uid": parent_5,
                "req_mod_name": "Test Item Framework",
                "notes": "Optional - for item editor",
                "url": "",
                "is_external": False,
            },
        ],
    )
    isolated_db.save_mod_requirements(
        "test_game",
        parent_2,
        [
            {
                "req_mod_uid": parent_4,
                "req_mod_name": "Script Extender",
                "notes": "",
                "url": "",
                "is_external": False,
            }
        ],
    )

    # Local library setup:
    # 7780 is installed and Disabled (extracted)
    # 1511 is installed but Downloaded
    # 28390 is Disabled
    # 2804 is Disabled
    # 32370 is NOT installed (Missing, but optional)
    mock_local_mods = [
        {"mod_uid": parent_1, "title": "Test Base Mod", "status": "Disabled"},
        {"mod_uid": parent_2, "title": "Test Reload", "status": "Disabled"},
        {"mod_uid": parent_3, "title": "Test Core Library", "status": "Disabled"},
        {"mod_uid": parent_4, "title": "Script Extender", "status": "Downloaded"},
    ]

    with patch.object(manager, "get_local_mods", return_value=mock_local_mods):
        # 1. Dependency status for Mod 28390
        statuses_28390 = manager.get_dependency_status(
            "test_game", parent_1, local_mods=mock_local_mods
        )
        assert len(statuses_28390) == 2
        st_core_lib = next(s for s in statuses_28390 if s["req_mod_uid"] == parent_3)
        assert st_core_lib["status"] == "disabled"
        st_redwindows = next(s for s in statuses_28390 if s["req_mod_uid"] == parent_5)
        assert st_redwindows["status"] == "missing_optional"
        assert st_redwindows["is_optional"] is True

        # 2. Dependency status for Mod 2804
        statuses_2804 = manager.get_dependency_status(
            "test_game", parent_2, local_mods=mock_local_mods
        )
        assert len(statuses_2804) == 1
        st_extender = statuses_2804[0]
        assert st_extender["status"] == "downloaded"

        # 3. Framework detection:
        # Both 7780 and 1511 are in local library AND required by local mods
        framework_ids = manager.get_framework_mod_uids("test_game", local_mods=mock_local_mods)
        assert parent_3 in framework_ids
        assert parent_4 in framework_ids
        assert parent_1 not in framework_ids

        # 4. Deployment validation:
        # Disabled mods: 28390 (deps: 7780 disabled, 32370 optional),
        # 2804 (deps: 1511 downloaded)
        issues = manager.validate_deployment_dependencies("test_game", staged_only=True)
        assert len(issues) == 2
        issue_by_mod = {i["mod_uid"]: i for i in issues}
        assert issue_by_mod[parent_1]["req_mod_uid"] == parent_3
        assert issue_by_mod[parent_1]["issue_type"] == "disabled"
        assert issue_by_mod[parent_2]["req_mod_uid"] == parent_4
        assert issue_by_mod[parent_2]["issue_type"] == "disabled"

        # 5. Dependency Graph Generation
        graph = manager.get_library_dependency_graph("test_game")
        assert "nodes" in graph
        assert "edges" in graph
        node_ids = {n["id"] for n in graph["nodes"]}
        assert parent_1 in node_ids
        assert parent_3 in node_ids
        assert parent_4 in node_ids
        assert parent_5 in node_ids


def test_dependency_status_with_grouped_active_mod(isolated_db, request):
    """Ensure mods with grouped status ('1 Enabled') are marked active."""
    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    parent_2 = _mod_identity(manager.db, "test_game", "101")
    manager.db = isolated_db

    isolated_db.save_mod_requirements(
        "test_game",
        parent_1,
        [
            {
                "req_mod_uid": parent_2,
                "req_mod_name": "Script Extender",
                "notes": "",
                "url": "",
                "is_external": False,
            }
        ],
    )

    # Simulating real get_local_mods() group format where status is "1 Enabled"
    mock_local_mods = [
        {
            "mod_uid": parent_1,
            "title": "Test Reload",
            "status": "1 Enabled",
            "files": [{"file_name": "manualReload.zip", "status": "Enabled"}],
        },
        {
            "mod_uid": parent_2,
            "title": "Script Extender",
            "status": "1 Enabled",
            "files": [{"file_name": "Script Extender.zip", "status": "Enabled"}],
        },
    ]

    with patch.object(manager, "get_local_mods", return_value=mock_local_mods):
        statuses = manager.get_dependency_status("test_game", parent_1, local_mods=mock_local_mods)
        assert len(statuses) == 1
        assert statuses[0]["req_mod_uid"] == parent_2
        assert statuses[0]["is_staged"] is True
        assert statuses[0]["status"] == "enabled"


def test_fetch_all_requirements(isolated_db, request):
    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    parent_2 = _mod_identity(manager.db, "test_game", "101")
    manager.db = isolated_db

    mock_local_mods = [
        {"mod_uid": parent_2, "title": "Test Reload"},
        {"mod_uid": parent_1, "title": "Script Extender"},
        {"mod_uid": None, "title": "Non Nexus Mod"},
    ]

    mock_res = {
        "mod_uid": parent_1,
        "nexus_requirements": [],
        "dlc_requirements": [],
    }

    with (
        patch.object(manager, "get_local_mods", return_value=mock_local_mods),
        patch.object(manager, "fetch_and_store_mod_requirements", return_value=mock_res),
    ):
        progress_calls = []

        def _on_prog(curr, tot, title):
            progress_calls.append((curr, tot, title))

        success, failed, failed_mods = manager.fetch_all_requirements(
            "test_game", progress_cb=_on_prog
        )
        assert success == 2
        assert failed == 0
        assert len(failed_mods) == 0
        assert len(progress_calls) == 2


def test_fetch_missing_requirements(isolated_db, request):
    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    parent_2 = _mod_identity(manager.db, "test_game", "101")
    manager.db = isolated_db

    mock_local_mods = [
        {"mod_uid": parent_2, "title": "Test Reload"},
        {"mod_uid": parent_1, "title": "Script Extender"},
    ]

    # Pre-sync 1511
    isolated_db.save_mod_requirements("test_game", parent_1, [], [])

    mock_res = {
        "mod_uid": parent_2,
        "nexus_requirements": [],
        "dlc_requirements": [],
    }

    with (
        patch.object(manager, "get_local_mods", return_value=mock_local_mods),
        patch.object(
            manager, "fetch_and_store_mod_requirements", return_value=mock_res
        ) as mock_fetch,
    ):
        success, failed, failed_mods = manager.fetch_missing_requirements("test_game")
        assert success == 1
        assert failed == 0
        mock_fetch.assert_called_once_with("test_game", parent_2)


def test_get_unsatisfied_mod_uids(isolated_db, request):
    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    parent_2 = _mod_identity(manager.db, "test_game", "101")
    parent_3 = _mod_identity(manager.db, "test_game", "102")
    parent_4 = _mod_identity(manager.db, "test_game", "103")
    parent_5 = _mod_identity(manager.db, "test_game", "104")
    manager.db = isolated_db

    # Mod 2804 requires 1511 (missing)
    isolated_db.save_mod_requirements(
        "test_game",
        parent_1,
        [
            {
                "req_mod_uid": parent_3,
                "req_mod_name": "Script Extender",
                "notes": "",
                "url": "",
                "is_external": False,
            }
        ],
    )
    # Mod 28390 requires 7780 (installed) and 32370 (optional)
    isolated_db.save_mod_requirements(
        "test_game",
        parent_2,
        [
            {
                "req_mod_uid": parent_4,
                "req_mod_name": "Test Core Library",
                "notes": "",
                "url": "",
                "is_external": False,
            },
            {
                "req_mod_uid": parent_5,
                "req_mod_name": "redwindows",
                "notes": "Optional dependency",
                "url": "",
                "is_external": False,
            },
        ],
    )

    installed_ids = {parent_1, parent_2, parent_4}
    unsatisfied = manager.get_unsatisfied_mod_uids("test_game", local_mods=installed_ids)
    assert parent_1 in unsatisfied
    assert parent_2 not in unsatisfied


def test_dependency_alias_resolution(isolated_db, request):
    """Test global and scoped dependency alias replacement."""
    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    parent_2 = _mod_identity(manager.db, "test_game", "101")
    parent_3 = _mod_identity(manager.db, "test_game", "102")
    manager.db = isolated_db

    # Mod 100 requires outdated Mod 50
    isolated_db.save_mod_requirements(
        "test_game",
        parent_1,
        [
            {
                "req_mod_uid": parent_2,
                "req_mod_name": "Old Framework",
                "notes": "",
                "url": "",
                "is_external": False,
            }
        ],
    )

    # Local mods have Mod 100 and modern Replacement Mod 55
    mock_local_mods = [
        {"mod_uid": parent_1, "title": "Mod 100", "status": "Disabled"},
        {"mod_uid": parent_3, "title": "New Framework", "status": "Disabled"},
    ]

    # Without alias: Mod 100 has missing requirement #50
    statuses_before = manager.get_dependency_status(
        "test_game", parent_1, local_mods=mock_local_mods
    )
    assert statuses_before[0]["status"] == "missing"

    # Add global alias: Mod 50 -> Mod 55
    manager.set_dependency_alias(
        "test_game",
        source_mod_uid=parent_2,
        target_mod_uid=parent_3,
        target_mod_name="New Framework",
        is_global=True,
    )

    # With alias: Mod 100 requirement #50 is now satisfied by #55 (disabled/staged)
    statuses_after = manager.get_dependency_status(
        "test_game", parent_1, local_mods=mock_local_mods
    )
    assert statuses_after[0]["status"] == "disabled"
    assert statuses_after[0]["is_staged"] is True

    # Test unsatisfied ids check
    unsatisfied = manager.get_unsatisfied_mod_uids("test_game", local_mods={parent_1, parent_3})
    assert parent_1 not in unsatisfied


def test_get_library_dependency_graph_with_replacement_alias(isolated_db, request):
    """
    Test that get_library_dependency_graph resolves aliases and points edges
    to replacement mods.
    """
    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    parent_2 = _mod_identity(manager.db, "test_game", "101")
    parent_3 = _mod_identity(manager.db, "test_game", "102")
    manager.db = isolated_db

    # Mod 100 requires 5266 (Material and Texture Override)
    isolated_db.save_mod_requirements(
        "test_game",
        parent_1,
        [
            {
                "req_mod_uid": parent_2,
                "req_mod_name": "Material and Texture Override",
                "notes": "Required",
            }
        ],
        [],
    )

    # Global alias: 5266 -> 25246 (Material and Texture Override Resolved)
    manager.set_dependency_alias(
        "test_game",
        source_mod_uid=parent_2,
        target_mod_uid=parent_3,
        target_mod_name="Material and Texture Override (Crashes Resolved)",
        is_global=True,
    )

    mock_local = [
        {"mod_uid": parent_1, "title": "Dependent Mod", "status": "Enabled"},
        {
            "mod_uid": parent_3,
            "title": "Material and Texture Override (Crashes Resolved)",
            "status": "Enabled",
        },
    ]

    with patch.object(manager, "get_local_mods", return_value=mock_local):
        graph = manager.get_library_dependency_graph("test_game")
        nodes = {n["id"]: n for n in graph["nodes"]}
        edges = graph["edges"]

        # 25246 should be present in nodes as installed
        assert parent_3 in nodes
        assert nodes[parent_3]["is_installed"] is True

        # Edge from 100 should point to effective target 25246
        alias_edge = next((e for e in edges if e["source"] == parent_1), None)
        assert alias_edge is not None
        assert alias_edge["target"] == parent_3
        assert alias_edge["is_aliased"] is True
        assert alias_edge["original_req_uid"] == parent_2
        assert alias_edge["replacement_mod_uid"] == parent_3


def test_remove_replacement_alias_restores_original_dependency(isolated_db, request):
    """
    Test that removing a replacement alias restores the original dependency
    status and clears replacement overrides so missing dependencies show.
    """
    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    parent_2 = _mod_identity(manager.db, "test_game", "101")
    parent_3 = _mod_identity(manager.db, "test_game", "102")
    manager.db = isolated_db

    # Mod 200 requires 5555 (Virtual Car Dealer)
    isolated_db.save_mod_requirements(
        "test_game",
        parent_1,
        [
            {
                "req_mod_uid": parent_2,
                "req_mod_name": "Virtual Car Dealer",
                "notes": "Required",
            }
        ],
        [],
    )

    # User points 5555 to 9999 (Test Shop) which IS installed and active
    manager.set_requirement_override(
        "test_game",
        parent_1,
        parent_2,
        is_ignored=False,
        is_optional=False,
        replacement_mod_uid=parent_3,
        replacement_mod_name="Test Shop",
    )
    manager.set_dependency_alias(
        "test_game",
        source_mod_uid=parent_2,
        target_mod_uid=parent_3,
        target_mod_name="Test Shop",
        is_global=True,
    )

    mock_local = [
        {"mod_uid": parent_1, "title": "Car Mod", "status": "Enabled"},
        {"mod_uid": parent_3, "title": "Test Shop", "status": "Enabled"},
    ]

    with patch.object(manager, "get_local_mods", return_value=mock_local):
        # When alias is active, requirement resolves to Test Shop (enabled)
        status_before = manager.get_dependency_status("test_game", parent_1, local_mods=mock_local)
        assert len(status_before) == 1
        assert status_before[0]["effective_req_uid"] == parent_3
        assert status_before[0]["is_staged"] is True
        assert status_before[0]["status"] == "enabled"

        # Now remove the replacement alias
        manager.remove_dependency_alias("test_game", parent_2, is_global=True)

        # After deletion, requirement should point back to Virtual Car Dealer
        # and since 5555 is not installed, status must be 'missing'
        status_after = manager.get_dependency_status("test_game", parent_1, local_mods=mock_local)
        assert len(status_after) == 1
        assert status_after[0]["effective_req_uid"] == parent_2
        assert status_after[0]["replacement_mod_uid"] is None
        assert status_after[0]["is_installed"] is False
        assert status_after[0]["is_staged"] is False
        assert status_after[0]["status"] == "missing"


def test_get_library_dependency_graph_optional_nodes(isolated_db, request):
    """
    Test that get_library_dependency_graph identifies optional uninstalled nodes
    and flags them with status 'missing_optional' and is_optional=True.
    """
    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    parent_2 = _mod_identity(manager.db, "test_game", "101")
    parent_3 = _mod_identity(manager.db, "test_game", "102")
    manager.db = isolated_db

    # Mod 300 requires 400 (mandatory) and 500 (optional)
    isolated_db.save_mod_requirements(
        "test_game",
        parent_1,
        [
            {
                "req_mod_uid": parent_2,
                "req_mod_name": "Mandatory Requirement",
                "notes": "Required",
            },
            {
                "req_mod_uid": parent_3,
                "req_mod_name": "Optional Requirement",
                "notes": "Optional - Recommended only",
            },
        ],
        [],
    )

    mock_local = [{"mod_uid": parent_1, "title": "Main Mod", "status": "Enabled"}]

    with patch.object(manager, "get_local_mods", return_value=mock_local):
        graph = manager.get_library_dependency_graph("test_game")
        nodes = {n["id"]: n for n in graph["nodes"]}

        assert parent_2 in nodes
        assert nodes[parent_2]["status"] == "missing"
        assert nodes[parent_2]["is_optional"] is False

        assert parent_3 in nodes
        assert nodes[parent_3]["status"] == "missing_optional"
        assert nodes[parent_3]["is_optional"] is True


def test_ignored_dependencies_in_graph_and_manager(isolated_db, request):
    """
    Test ignored dependency classification in graph and manager retrieval.
    """
    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    parent_2 = _mod_identity(manager.db, "test_game", "101")
    manager.db = isolated_db

    # Mod 600 requires 700 (which will be marked as ignored)
    isolated_db.save_mod_requirements(
        "test_game",
        parent_1,
        [
            {
                "req_mod_uid": parent_2,
                "req_mod_name": "Ignored Target Mod",
                "notes": "Not needed",
            },
        ],
        [],
    )

    manager.set_requirement_override("test_game", parent_1, parent_2, is_ignored=True)

    ignored_list = manager.get_ignored_dependencies("test_game")
    assert len(ignored_list) == 1
    assert ignored_list[0]["mod_uid"] == parent_1
    assert ignored_list[0]["req_mod_uid"] == parent_2

    mock_local = [{"mod_uid": parent_1, "title": "Caller Mod", "status": "Enabled"}]

    with patch.object(manager, "get_local_mods", return_value=mock_local):
        graph = manager.get_library_dependency_graph("test_game")
        nodes = {n["id"]: n for n in graph["nodes"]}

        assert parent_2 in nodes
        assert nodes[parent_2]["status"] == "ignored"
        assert nodes[parent_2]["is_ignored"] is True

        # Now remove ignored status
        manager.remove_ignored_dependency("test_game", parent_1, parent_2)
        assert len(manager.get_ignored_dependencies("test_game")) == 0

        graph_after = manager.get_library_dependency_graph("test_game")
        nodes_after = {n["id"]: n for n in graph_after["nodes"]}
        assert nodes_after[parent_2]["status"] == "missing"
        assert nodes_after[parent_2]["is_ignored"] is False


def test_ignored_dependencies_summary_and_selective(isolated_db, request):
    """Test consolidated summary and selective parent ignore."""
    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    parent_2 = _mod_identity(manager.db, "test_game", "101")
    parent_3 = _mod_identity(manager.db, "test_game", "102")
    manager.db = isolated_db

    isolated_db.save_mod_requirements(
        "test_game",
        parent_1,
        [{"req_mod_uid": parent_3, "req_mod_name": "Target Shared Mod", "notes": ""}],
        [],
    )
    isolated_db.save_mod_requirements(
        "test_game",
        parent_2,
        [{"req_mod_uid": parent_3, "req_mod_name": "Target Shared Mod", "notes": ""}],
        [],
    )

    # Ignore for only mod 100
    manager.set_ignored_dependency_selective(
        "test_game",
        parent_3,
        ignored_parent_ids=[parent_1],
        all_parent_ids=[parent_1, parent_2],
    )

    summary = manager.get_ignored_dependencies_summary("test_game")
    assert len(summary) == 1
    assert summary[0]["req_mod_uid"] == parent_3
    assert summary[0]["is_altogether"] is False
    assert len(summary[0]["ignored_parents"]) == 1

    # Now ignore for all
    manager.set_ignored_dependency_for_all("test_game", parent_3, True)
    summary_all = manager.get_ignored_dependencies_summary("test_game")
    assert len(summary_all) == 1
    assert summary_all[0]["is_altogether"] is True


def test_unmark_as_optional_overrides_nexus_or_notes(isolated_db, request):
    """Test explicitly unmarking optional overrides notes/Nexus defaults."""
    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    parent_2 = _mod_identity(manager.db, "test_game", "101")
    manager.db = isolated_db

    # Requirement has "optional" in notes
    isolated_db.save_mod_requirements(
        "test_game",
        parent_1,
        [
            {
                "req_mod_uid": parent_2,
                "req_mod_name": "Sample Storefront Mod",
                "notes": "Optional requirement",
            }
        ],
        [],
    )

    reqs = manager.get_dependency_status("test_game", parent_1)
    assert reqs[0]["is_optional"] is True

    # User explicitly unmarks as optional
    manager.set_optional_dependency_for_all("test_game", parent_2, False)

    reqs_after = manager.get_dependency_status("test_game", parent_1)
    assert reqs_after[0]["is_optional"] is False
    assert reqs_after[0]["is_optional_override"] is False

    # Also check graph node evaluation
    mock_local = [{"mod_uid": parent_1, "title": "Test Outfit", "status": "Enabled"}]
    with patch.object(manager, "get_local_mods", return_value=mock_local):
        graph = manager.get_library_dependency_graph("test_game")
        nodes = {n["id"]: n for n in graph["nodes"]}
        assert nodes[parent_2]["status"] == "missing"  # not missing_optional!
        assert nodes[parent_2]["is_optional"] is False


def test_mark_as_optional_default_argument(isolated_db, request):
    """Test calling set_optional_dependency_for_all with default is_optional=True."""
    from dunamodmanager.core.parser import get_game_domain

    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    parent_2 = _mod_identity(manager.db, "test_game", "101")
    manager.db = isolated_db
    domain = get_game_domain("test_game")

    isolated_db.save_mod_requirements(
        domain,
        parent_1,
        [
            {
                "req_mod_uid": parent_2,
                "req_mod_name": "Test Requirement",
                "notes": "",
            }
        ],
        [],
    )

    reqs = manager.get_dependency_status("test_game", parent_1)
    assert len(reqs) == 1
    assert reqs[0]["is_optional"] is False

    # Mark as optional without specifying is_optional argument (defaults to True)
    manager.set_optional_dependency_for_all("test_game", parent_2)

    reqs_after = manager.get_dependency_status("test_game", parent_1)
    assert len(reqs_after) == 1
    assert reqs_after[0]["is_optional"] is True
    assert reqs_after[0]["is_optional_override"] is True


def test_legacy_author_requirements_use_graphql_without_website(request):
    client = NexusAPIClient()
    request.addfinalizer(client.close)
    payload = {
        "data": {
            "mod": {
                "modId": 101,
                "name": "Test Parent",
                "legacyModRequirementsEnabled": True,
                "modRequirements": {
                    "nexusRequirements": {
                        "totalCount": 2,
                        "nodes": [
                            {
                                "id": "a",
                                "gameId": "42",
                                "modId": "201",
                                "modName": "Test Archive Framework",
                                "notes": "Required for custom items",
                                "url": "https://www.nexusmods.com/test_game/mods/201",
                                "externalRequirement": False,
                            },
                            {
                                "id": "b",
                                "gameId": "42",
                                "modId": "202",
                                "modName": "Test Framework",
                                "notes": "Required for tweaks",
                                "url": "https://www.nexusmods.com/test_game/mods/202",
                                "externalRequirement": False,
                            },
                        ],
                    },
                    "dlcRequirements": [],
                    "modsRequiringThisMod": {"totalCount": 0, "nodes": []},
                },
            }
        }
    }
    response = MagicMock(status_code=200)
    response.json.return_value = payload
    with (
        patch.object(client, "resolve_numeric_game_id", return_value="42"),
        patch.object(client, "_request_with_backoff", return_value=response) as transport,
        patch.object(
            client.session, "get", side_effect=AssertionError("Website requested")
        ) as website,
    ):
        data = client.get_mod_requirements("test_game", "101")
    assert data["nexus_requirements"] == [
        {
            "record_id": "a",
            "game_id": "42",
            "mod_id": "201",
            "mod_name": "Test Archive Framework",
            "notes": "Required for custom items",
            "url": "https://www.nexusmods.com/test_game/mods/201",
            "is_external": False,
        },
        {
            "record_id": "b",
            "game_id": "42",
            "mod_id": "202",
            "mod_name": "Test Framework",
            "notes": "Required for tweaks",
            "url": "https://www.nexusmods.com/test_game/mods/202",
            "is_external": False,
        },
    ]
    assert transport.call_count == 1
    website.assert_not_called()


def test_api_v3_requirements_fallback(request):
    """Test falling back to v3 API endpoints when GraphQL returns empty requirements nodes."""
    parent_1 = "32668"
    client = NexusAPIClient()
    request.addfinalizer(client.close)

    mock_gql_response = MagicMock(status_code=200)
    mock_gql_response.headers = {}
    mock_gql_response.json.return_value = {
        "data": {
            "mod": {
                "modId": 32668,
                "name": "Test Parent",
                "legacyModRequirementsEnabled": False,
                "modRequirements": {
                    "nexusRequirements": {"totalCount": 0, "nodes": []},
                    "dlcRequirements": [],
                    "modsRequiringThisMod": {"totalCount": 0, "nodes": []},
                },
            }
        }
    }

    mock_v3_files = MagicMock(status_code=200)
    mock_v3_files.json.return_value = {
        "data": {"mod_files": [{"id": "7840449", "is_active": True}]}
    }

    mock_v3_versions = MagicMock(status_code=200)
    mock_v3_versions.json.return_value = {
        "data": {"versions": [{"id": "14315126154672", "is_primary": True, "category": "main"}]}
    }

    mock_v3_deps = MagicMock(status_code=200)
    mock_v3_deps.json.return_value = {
        "dependency_definitions": [
            {
                "id": "definition-1",
                "ranges": [
                    {
                        "target_mod_file": {
                            "mod": {
                                "game_scoped_id": "4198",
                                "name": "Test Archive Framework",
                                "game": {"id": "42", "domain_name": "test_game"},
                            }
                        }
                    }
                ],
            }
        ],
        "dlc_dependency_definitions": [],
    }

    def side_effect(method, url, **kwargs):
        if "graphql" in kwargs.get("base_url", ""):
            return mock_gql_response
        if "/files" in url:
            return mock_v3_files
        if "/mod-files/7840449/versions" in url:
            return mock_v3_versions
        if "/mod-file-versions/14315126154672/dependencies" in url:
            return mock_v3_deps
        return MagicMock(status_code=404)

    with (
        patch.object(client, "resolve_numeric_game_id", return_value="42"),
        patch.object(client, "_request_with_backoff", side_effect=side_effect),
        patch.object(
            client.session, "get", side_effect=AssertionError("Website requested")
        ) as website,
    ):
        data = client.get_mod_requirements("test_game", parent_1)

    assert len(data["nexus_requirements"]) == 1
    assert data["nexus_requirements"][0]["mod_id"] == "4198"
    assert data["nexus_requirements"][0]["mod_name"] == "Test Archive Framework"
    website.assert_not_called()


def test_api_v3_requirements_fallback_with_numeric_game_id(request):
    """Test v3 fallback calculates global_mod_id mathematically without querying /mods/{id}."""
    parent_1 = "35509"
    client = NexusAPIClient()
    request.addfinalizer(client.close)

    mock_gql_response = MagicMock(status_code=200)
    mock_gql_response.headers = {}
    mock_gql_response.json.return_value = {
        "data": {
            "mod": {
                "modId": 35509,
                "name": "Test Parent",
                "legacyModRequirementsEnabled": False,
                "modRequirements": {
                    "nexusRequirements": {"totalCount": 0, "nodes": []},
                    "dlcRequirements": [],
                    "modsRequiringThisMod": {"totalCount": 0, "nodes": []},
                },
            }
        }
    }

    # (3333 << 32) | 35509 = 14315126033077
    mock_v3_files = MagicMock(status_code=200)
    mock_v3_files.json.return_value = {
        "data": {"mod_files": [{"id": "8194446", "is_active": True}]}
    }

    mock_v3_versions = MagicMock(status_code=200)
    mock_v3_versions.json.return_value = {
        "data": {"versions": [{"id": "115160", "is_primary": True, "category": "main"}]}
    }

    mock_v3_deps = MagicMock(status_code=200)
    mock_v3_deps.json.return_value = {
        "dependency_definitions": [
            {
                "id": "definition-1",
                "ranges": [
                    {
                        "target_mod_file": {
                            "mod": {
                                "game_scoped_id": "107",
                                "name": "Core Framework",
                                "game": {"id": "3333", "domain_name": "test_game"},
                            }
                        }
                    }
                ],
            }
        ],
        "dlc_dependency_definitions": [],
    }

    requested_urls = []

    def side_effect(method, url, **kwargs):
        requested_urls.append(url)
        if "graphql" in kwargs.get("base_url", ""):
            return mock_gql_response
        if "/mods/14315126033077/files" in url:
            return mock_v3_files
        if "/mod-files/8194446/versions" in url:
            return mock_v3_versions
        if "/mod-file-versions/115160/dependencies" in url:
            return mock_v3_deps
        return MagicMock(status_code=404)

    with (
        patch.object(client, "_request_with_backoff", side_effect=side_effect),
        patch.object(client, "resolve_numeric_game_id", return_value="3333"),
        patch.object(
            client.session, "get", side_effect=AssertionError("Website requested")
        ) as website,
    ):
        data = client.get_mod_requirements("test_game", parent_1)

    assert len(data["nexus_requirements"]) == 1
    assert data["nexus_requirements"][0]["mod_id"] == "107"
    assert data["nexus_requirements"][0]["mod_name"] == "Core Framework"
    assert not any("/games/test_game/mods/35509" in u for u in requested_urls)
    website.assert_not_called()


def test_classify_mod_tier_no_false_positives(isolated_db):
    """Test that standalone mods with engine keywords in title are not classified as engine."""
    parent_1 = _mod_identity(isolated_db, "test_game", "100")
    parent_2 = _mod_identity(isolated_db, "test_game", "101")
    parent_3 = _mod_identity(isolated_db, "test_game", "102")
    parent_4 = _mod_identity(isolated_db, "test_game", "103")
    from dunamodmanager.core.services.dependency import DependencyService

    client = MagicMock()
    service = DependencyService(isolated_db, client)

    # Standalone mod mentioning the framework in title (in_degree=0)
    tier = service.classify_mod_tier(
        "test_game",
        parent_1,
        title="Framework Fast Travel Addon",
        in_degree=0,
        out_degree=0,
    )
    assert tier == "standard"

    # Standalone mod mentioning Test Archive Framework in title (in_degree=0)
    tier_preset = service.classify_mod_tier(
        "test_game",
        parent_2,
        title="Preset for Test Archive Framework",
        in_degree=0,
        out_degree=0,
    )
    assert tier_preset == "standard"

    # Exact match for a generic extender title.
    tier_exact = service.classify_mod_tier(
        "test_game",
        parent_3,
        title="Script Extender",
        in_degree=0,
        out_degree=0,
    )
    assert tier_exact == "engine"

    # A widely used framework without loader evidence is a shared utility.
    tier_framework = service.classify_mod_tier(
        "test_game",
        parent_4,
        title="Test Archive Framework",
        in_degree=15,
        out_degree=2,
    )
    assert tier_framework == "utility"


def test_api_get_mod_requirements_normalizes_offsite_nexus_url(request):
    parent_1 = "8327"
    client = NexusAPIClient()
    request.addfinalizer(client.close)
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.headers = {}
    mock_response.json.return_value = {
        "data": {
            "mod": {
                "modId": 8327,
                "name": "Chain Top - Asset Loader",
                "legacyModRequirementsEnabled": True,
                "modRequirements": {
                    "nexusRequirements": {
                        "totalCount": 1,
                        "nodes": [
                            {
                                "modId": "0",
                                "modName": "Test Framework",
                                "notes": "",
                                "url": "https://www.nexusmods.com/test_game/mods/4197",
                                "externalRequirement": True,
                            }
                        ],
                    },
                    "dlcRequirements": [],
                    "modsRequiringThisMod": {"totalCount": 0, "nodes": []},
                },
            }
        }
    }

    with (
        patch.object(client, "_request_with_backoff", return_value=mock_response),
        patch.object(client, "resolve_numeric_game_id", return_value="3333"),
    ):
        res = client.get_mod_requirements("test_game", parent_1)
        assert res["mod_id"] == parent_1
        assert len(res["nexus_requirements"]) == 1
        req = res["nexus_requirements"][0]
        assert req["mod_id"] == "4197"
        assert req["mod_name"] == "Test Framework"
        assert req["is_external"] is False


def test_multi_offsite_requirements_no_collision_mod_33343(isolated_db, request):
    parent_1 = _mod_identity(isolated_db, "test_game", "100")
    client = NexusAPIClient()
    request.addfinalizer(client.close)
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.headers = {}
    mock_response.json.return_value = {
        "data": {
            "mod": {
                "modId": 33343,
                "name": "Sample Overhaul Mod",
                "legacyModRequirementsEnabled": True,
                "modRequirements": {
                    "nexusRequirements": {
                        "totalCount": 9,
                        "nodes": [
                            {
                                "modId": "107",
                                "modName": "Core Framework",
                                "notes": "required",
                                "url": "",
                                "externalRequirement": False,
                            },
                            {
                                "modId": "4591",
                                "modName": "RadioExt",
                                "notes": "required",
                                "url": "",
                                "externalRequirement": False,
                            },
                            {
                                "modId": "2380",
                                "modName": "Script Runtime",
                                "notes": "required",
                                "url": "",
                                "externalRequirement": False,
                            },
                            {
                                "modId": "0",
                                "modName": "Docker Desktop",
                                "notes": "optional",
                                "url": "https://www.docker.com/",
                                "externalRequirement": True,
                            },
                            {
                                "modId": "0",
                                "modName": "FFmpeg",
                                "notes": "required",
                                "url": "https://www.gyan.dev/ffmpeg/builds/",
                                "externalRequirement": True,
                            },
                            {
                                "modId": "0",
                                "modName": "Ollama",
                                "notes": "optional",
                                "url": "https://ollama.com/",
                                "externalRequirement": True,
                            },
                            {
                                "modId": "0",
                                "modName": "Python 3.10+",
                                "notes": "required",
                                "url": "https://www.python.org/",
                                "externalRequirement": True,
                            },
                            {
                                "modId": "0",
                                "modName": "Spotify Premium",
                                "notes": "optional",
                                "url": "https://developer.spotify.com/dashboard",
                                "externalRequirement": True,
                            },
                            {
                                "modId": "0",
                                "modName": "Virtual Audio Cable",
                                "notes": "required",
                                "url": "https://vb-audio.com/Cable/",
                                "externalRequirement": True,
                            },
                        ],
                    },
                    "dlcRequirements": [],
                    "modsRequiringThisMod": {"totalCount": 0, "nodes": []},
                },
            }
        }
    }

    with (
        patch.object(client, "_request_with_backoff", return_value=mock_response),
        patch.object(client, "resolve_numeric_game_id", return_value="3333"),
    ):
        data = client.get_mod_requirements("test_game", "33343")
        reqs = data["nexus_requirements"]
        assert len(reqs) == 9

        # Ensure all 6 off-site requirements have unique ext_ IDs
        ext_reqs = [r for r in reqs if r["is_external"]]
        assert len(ext_reqs) == 6
        ext_ids = [r["mod_id"] for r in ext_reqs]
        assert len(set(ext_ids)) == 6
        assert "ext_docker_desktop" in ext_ids
        assert "ext_ffmpeg" in ext_ids
        assert "ext_ollama" in ext_ids
        assert "ext_python_3_10" in ext_ids
        assert "ext_spotify_premium" in ext_ids
        assert "ext_virtual_audio_cable" in ext_ids

        # Save to database and verify zero collisions / zero lost rows
        from dunamodmanager.core.models import ModSourceType
        from dunamodmanager.core.services.provider_identity_service import ProviderIdentityService

        references = []
        for raw in reqs:
            item = {"req_mod_name": raw["mod_name"], "notes": raw["notes"], "url": raw["url"]}
            if not raw["is_external"]:
                item.update(source=ModSourceType.NEXUS, provider_mod_id=raw["mod_id"])
            references.append(item)
        resolved = ProviderIdentityService(isolated_db).resolve_requirements(
            "test_game", parent_1, references
        )
        isolated_db.save_mod_requirements("test_game", parent_1, resolved, [])
        saved_reqs = isolated_db.get_mod_requirements("test_game", parent_1)
        assert len(saved_reqs) == 9

        # Verify all 6 external requirements survived in the database
        saved_ext = [r for r in saved_reqs if r["is_external"]]
        assert len(saved_ext) == 6
        saved_ext_names = {r["req_mod_name"] for r in saved_ext}
        assert saved_ext_names == {
            "Docker Desktop",
            "FFmpeg",
            "Ollama",
            "Python 3.10+",
            "Spotify Premium",
            "Virtual Audio Cable",
        }


def test_get_library_dependency_graph_has_hidden_tag(isolated_db, request):
    """Test that get_library_dependency_graph correctly sets has_hidden_tag on nodes."""
    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    parent_2 = _mod_identity(manager.db, "test_game", "101")
    manager.db = isolated_db

    # Create two mods: 100 with hidden tag, 200 with normal tag
    t1 = isolated_db.create_tag("test_game", "HiddenTag", is_hidden=True)
    isolated_db.add_mod_tag("test_game", parent_1, t1)
    t2 = isolated_db.create_tag("test_game", "VisibleTag", is_hidden=False)
    isolated_db.add_mod_tag("test_game", parent_2, t2)

    mock_local = [
        {"mod_uid": parent_1, "title": "Mod One", "status": "Enabled"},
        {"mod_uid": parent_2, "title": "Mod Two", "status": "Enabled"},
    ]

    with patch.object(manager, "get_local_mods", return_value=mock_local):
        graph = manager.get_library_dependency_graph("test_game")
        node_map = {n["id"]: n for n in graph["nodes"]}

        assert node_map[parent_1]["has_hidden_tag"] is True
        assert node_map[parent_2]["has_hidden_tag"] is False


def test_get_library_dependency_graph_multi_file_hidden_tag(isolated_db, request):
    """Test that get_library_dependency_graph correctly handles multi-file mods:
    - Preserves primary main file title over optional file title.
    - Sets has_hidden_tag when main file, optional file, or multi-main file has hidden tag.
    """
    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    parent_3 = _mod_identity(manager.db, "test_game", "102")
    parent_4 = _mod_identity(manager.db, "test_game", "103")
    parent_5 = _mod_identity(manager.db, "test_game", "104")
    manager.db = isolated_db

    # Create a hidden tag and a normal tag
    hid_tag = isolated_db.create_tag("test_game", "HiddenTag", is_hidden=True)
    norm_tag = isolated_db.create_tag("test_game", "NormalTag", is_hidden=False)

    # Mod 12314: main file tagged in DB directly
    isolated_db.add_mod_tag("test_game", parent_1, hid_tag)

    # Mod 99999: optional file tagged via group_id in DB
    isolated_db.add_mod_tag("test_game", parent_4, hid_tag)

    # Mod 55555: multi-main file with hidden tag attached to user_tags dictionary
    # Mod 77777: clean mod with only normal tag
    isolated_db.add_mod_tag("test_game", parent_3, norm_tag)

    mock_local = [
        # 12314: main file and optional file (optional appears second)
        {"mod_uid": parent_1, "title": "Test Vehicle", "status": "Enabled"},
        {"mod_uid": parent_1, "title": "Test Vehicle · Vehicle Colors", "status": "Enabled"},
        # 99999: main file and optional file (optional tagged in DB)
        {"mod_uid": parent_4, "title": "Super Car", "status": "Enabled"},
        {"mod_uid": parent_4, "title": "Super Car · Extra Skins", "status": "Enabled"},
        # 55555: multi-main mod with tag in user_tags
        {
            "mod_uid": parent_5,
            "title": "Weapon Pack Main A",
            "status": "Enabled",
            "user_tags": [{"name": "HiddenTag", "is_hidden": True}],
        },
        {"mod_uid": parent_5, "title": "Weapon Pack Main B", "status": "Enabled"},
        # 77777: clean visible mod
        {"mod_uid": parent_3, "title": "Clean Mod", "status": "Enabled"},
    ]

    with patch.object(manager, "get_local_mods", return_value=mock_local):
        graph = manager.get_library_dependency_graph("test_game")
        node_map = {n["id"]: n for n in graph["nodes"]}

        # 12314: title should be "Test Vehicle" and has_hidden_tag True
        assert node_map[parent_1]["name"] == "Test Vehicle"
        assert node_map[parent_1]["has_hidden_tag"] is True

        # 99999: optional file tagged in DB -> has_hidden_tag True
        assert node_map[parent_4]["name"] == "Super Car"
        assert node_map[parent_4]["has_hidden_tag"] is True

        # 55555: multi-main file with user_tag -> has_hidden_tag True
        assert node_map[parent_5]["has_hidden_tag"] is True

        # 77777: normal tag -> has_hidden_tag False
        assert node_map[parent_3]["has_hidden_tag"] is False


def test_explicit_dependency_uuid_does_not_match_another_parent_by_name(isolated_db, request):
    """A missing explicit UUID cannot bind to another same-name installed parent."""
    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    parent_2 = _mod_identity(manager.db, "test_game", "101")
    parent_3 = _mod_identity(manager.db, "test_game", "102")
    parent_4 = _mod_identity(manager.db, "test_game", "103")
    manager.db = isolated_db

    isolated_db.save_mod_requirements(
        "test_game",
        parent_1,
        [
            {"req_mod_uid": parent_3, "req_mod_name": "Test Archive Framework", "notes": ""},
            {"req_mod_uid": parent_4, "req_mod_name": "0-Engine", "notes": ""},
        ],
    )

    mock_local = [
        {"mod_uid": parent_1, "title": "Cool Vehicle Mod", "status": "Enabled"},
        {"mod_uid": parent_2, "title": "Test Archive Framework - 1.16.2", "status": "Enabled"},
        {
            "mod_uid": parent_2,
            "title": "0-Engine (Alternative Version)",
            "name": "0-Engine",
            "status": "Enabled",
        },
    ]

    statuses = manager.get_dependency_status("test_game", parent_1, local_mods=mock_local)
    assert len(statuses) == 2
    for s in statuses:
        assert s["status"] == "missing"
        assert s["is_installed"] is False

    unsatisfied = manager.get_unsatisfied_mod_uids("test_game", local_mods=mock_local)
    assert parent_1 in unsatisfied


def test_post_download_auto_switch_dependency_resolution(isolated_db, request):
    """Test that PostDownloadScheduler does not fail auto-switch with false positive
    missing dependencies."""
    from pathlib import Path

    import dunamodmanager.core.config as cfg
    from dunamodmanager.core.events import DownloadCompleted
    from dunamodmanager.core.services.post_download_service import PostDownloadScheduler

    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    parent_2 = _mod_identity(manager.db, "test_game", "101")
    manager.db = isolated_db

    isolated_db.save_mod_requirements(
        "test_game",
        parent_1,
        [{"req_mod_uid": parent_2, "req_mod_name": "Test Archive Framework", "notes": ""}],
    )

    all_local_mods = [
        {
            "mod_uid": parent_1,
            "title": "Super Weapon",
            "active_file_name": "weapon_v1.zip",
            "active_status": "Enabled",
            "files": [{"file_name": "weapon_v1.zip", "status": "Enabled"}],
        },
        {
            "mod_uid": parent_2,
            "title": "Test Archive Framework",
            "active_file_name": "framework.zip",
            "active_status": "Enabled",
            "files": [{"file_name": "framework.zip", "status": "Enabled"}],
        },
    ]

    with (
        patch.object(manager, "get_local_mods", return_value=all_local_mods),
        patch.object(manager, "stage_mod"),
        patch.object(manager, "get_mod_issues", return_value={}),
        patch.object(manager, "set_active_version", return_value={"status": "Enabled"}),
    ):
        scheduler = PostDownloadScheduler(manager=manager)
        cfg.config.auto_switch_version_on_update = True
        cfg.config.dependency_check_on_deploy = "strict"

        ev = DownloadCompleted(
            game_domain="test_game",
            mod_uid=parent_1,
            file_id="600",
            file_name="weapon_v2.zip",
            file_path=Path("/tmp/weapon_v2.zip"),
            title="Super Weapon",
        )

        with patch.object(scheduler, "_validate_version_update", return_value=True):
            res = scheduler.handle_auto_version_switch(ev)
            assert res is True
        scheduler.shutdown()


def test_fetch_and_store_mod_requirements_offsite_mod(isolated_db, request):
    from dunamodmanager.core.parser import get_game_domain

    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    manager.db = isolated_db
    mock_api = MagicMock()
    manager.api = mock_api

    offsite_id = local_mod_identity(isolated_db, "test_game").mod_uid
    result = manager.fetch_and_store_mod_requirements("test_game", offsite_id)

    assert result["from_cache"] is True
    assert result["requirements"] == []
    assert result["dlc_requirements"] == []
    mock_api.get_mod_requirements.assert_not_called()

    game_domain = get_game_domain("test_game")
    isolated_db.save_mod_requirements(
        game_domain,
        offsite_id,
        [{"req_mod_uid": parent_1, "req_mod_name": "Required Lib", "notes": ""}],
    )
    result_with_local = manager.fetch_and_store_mod_requirements("test_game", offsite_id)
    assert len(result_with_local["requirements"]) == 1
    assert result_with_local["requirements"][0]["req_mod_uid"] == parent_1
    mock_api.get_mod_requirements.assert_not_called()


def test_manager_social_actions_offsite_guard(isolated_db, request):
    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    mock_api = MagicMock()
    manager.api = mock_api

    offsite_id = local_mod_identity(isolated_db, "test_game").mod_uid
    assert manager.endorse_mod("test_game", offsite_id) is None
    assert manager.abstain_mod("test_game", offsite_id) is None
    assert manager.track_mod("test_game", offsite_id) is None
    assert manager.untrack_mod("test_game", offsite_id) is None
    mock_api.endorse_mod.assert_not_called()
    mock_api.abstain_mod.assert_not_called()
    mock_api.track_mod.assert_not_called()
    mock_api.untrack_mod.assert_not_called()


def test_nexus_service_batch_mod_action_skips_offsite(isolated_db):
    from dunamodmanager.core.services.nexus_service import NexusService

    mock_client = MagicMock()
    service = NexusService(db=isolated_db, client_or_factory=mock_client)
    local_uids = [local_mod_identity(isolated_db, "test_game").mod_uid for _ in range(2)]

    success, failed, err = service.batch_mod_action("test_game", local_uids, "endorse")
    assert success == 0
    assert failed == 0
    assert err is None
    mock_client.endorse_mod.assert_not_called()


def test_dependency_audit_backend_regressions(isolated_db, request):
    """Verify fixes for duplicate req IDs, custom overrides, scoped aliases, and 0-dep GraphQL."""
    from dunamodmanager.core.parser import get_game_domain

    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    parent_2 = _mod_identity(manager.db, "test_game", "101")
    parent_3 = _mod_identity(manager.db, "test_game", "102")
    parent_4 = _mod_identity(manager.db, "test_game", "103")
    parent_5 = _mod_identity(manager.db, "test_game", "104")
    parent_6 = _mod_identity(manager.db, "test_game", "105")
    manager.db = isolated_db
    domain = get_game_domain("test_game")

    # 1. Duplicate requirement IDs in save_mod_requirements are deduplicated (no _2 suffix)
    isolated_db.save_mod_requirements(
        domain,
        parent_1,
        [
            {"req_mod_uid": parent_3, "req_mod_name": "Core Lib", "notes": "First note"},
            {"req_mod_uid": parent_3, "req_mod_name": "Core Lib", "notes": "Second note"},
        ],
    )
    saved = isolated_db.get_mod_requirements(domain, parent_1)
    assert len(saved) == 1
    assert saved[0]["req_mod_uid"] == parent_3
    assert "First note" in saved[0]["notes"] and "Second note" in saved[0]["notes"]

    # 2. Custom requirement overrides work in single-mod get_dependency_status
    manager.add_custom_mod_requirement(
        "test_game",
        parent_1,
        parent_2,
        req_mod_name="Custom Dep",
        notes="Custom note",
    )
    manager.set_requirement_override("test_game", parent_1, parent_2, is_ignored=True)
    single_status = manager.get_dependency_status("test_game", parent_1)
    custom_st = next(s for s in single_status if s["req_mod_uid"] == parent_2)
    assert custom_st["status"] == "ignored"
    assert custom_st["is_ignored"] is True

    # 3. Re-aliasing updates target in place without leaving duplicate rows
    manager.set_dependency_alias("test_game", parent_3, parent_4, "Replacement A", is_global=True)
    manager.set_dependency_alias("test_game", parent_3, parent_5, "Replacement B", is_global=True)
    aliases = manager.get_dependency_aliases("test_game")
    assert len(aliases) == 1
    assert aliases[0]["target_mod_uid"] == parent_5

    # 4. Scoped alias is respected in find_missing_dependencies
    manager.remove_dependency_alias("test_game", parent_3, is_global=True)
    manager.set_dependency_alias(
        "test_game",
        parent_3,
        parent_6,
        "Scoped Replacement",
        is_global=False,
        scoped_mod_uid=parent_1,
    )
    local_mods = [
        {"mod_uid": parent_1, "title": "Parent Mod", "status": "Enabled"},
        {"mod_uid": parent_6, "title": "Scoped Replacement", "status": "Enabled"},
    ]
    with patch.object(manager, "get_local_mods", return_value=local_mods):
        missing_report = manager.find_missing_dependencies("test_game")
    assert missing_report["total_missing"] == 0
    assert missing_report["resolved_via_aliases_count"] == 1

    # 5. Zero-dependency GraphQL response with allow_v3_fallback=False does not trigger v3 cascade
    client = NexusAPIClient()
    request.addfinalizer(client.close)
    mock_gql = MagicMock()
    mock_gql.status_code = 200
    mock_gql.json.return_value = {
        "data": {
            "mod": {
                "modId": 999,
                "name": "Zero Dep Mod",
                "legacyModRequirementsEnabled": False,
                "modRequirements": {
                    "nexusRequirements": {"totalCount": 0, "nodes": []},
                    "dlcRequirements": [],
                    "modsRequiringThisMod": {"totalCount": 0, "nodes": []},
                },
            }
        }
    }
    with (
        patch.object(client, "_request_with_backoff", return_value=mock_gql) as mock_req,
        patch.object(client, "resolve_numeric_game_id", return_value="1"),
    ):
        res = client.get_mod_requirements("test_game", "999", allow_v3_fallback=False)
        assert res["nexus_requirements"] == []
        assert mock_req.call_count == 1


def test_fetch_and_revert_thunderstore_mod_requirements(isolated_db, request):
    from dunamodmanager.core.models import ModSourceType, ProviderModReference
    from dunamodmanager.core.parser import get_game_domain
    from dunamodmanager.core.services.provider_identity_service import ProviderIdentityService
    from dunamodmanager.core.services.thunderstore_service import ThunderstorePackageSummary

    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    manager.api = MagicMock()
    manager.api.is_action_allowed.return_value = True

    game_domain = get_game_domain("test_game")
    ts_mod_uid = (
        ProviderIdentityService(isolated_db)
        .for_provider(
            ProviderModReference(game_domain, ModSourceType.THUNDERSTORE, "TestAuthor/MainPkg")
        )
        .mod_uid
    )
    isolated_db.save_mod_metadata(
        game_domain,
        ts_mod_uid,
        {
            "name": "Main Package",
            "version": "1.0.0",
            "custom_url": "https://thunderstore.io/c/test-community/p/TestAuthor/MainPkg/",
        },
    )

    upstream_reqs = [
        {
            "provider_mod_id": "DepTeam/CoreLib",
            "source": ModSourceType.THUNDERSTORE,
            "req_mod_name": "Core Lib",
            "notes": "Requires v1.2.0 or newer",
            "url": "https://thunderstore.io/c/test-community/p/DepTeam/CoreLib/",
            "is_external": False,
        }
    ]
    summary = ThunderstorePackageSummary(
        namespace="TestAuthor",
        name="MainPkg",
        full_name="TestAuthor-MainPkg",
        display_name="Main Package",
        author="TestAuthor",
        description="Test description",
        short_description="Test",
        package_url="https://thunderstore.io/c/test-community/p/TestAuthor/MainPkg/",
        website_url="",
        donation_link=None,
        picture_url=None,
        community="test-community",
        requirements=upstream_reqs,
    )

    with patch.object(
        manager.thunderstore_service, "fetch_package_summary", return_value=summary
    ) as mock_fetch:
        result = manager.fetch_and_store_mod_requirements("test_game", ts_mod_uid)
        assert "error" not in result
        assert len(result["requirements"]) == 1
        assert result["requirements"][0]["req_mod_name"] == "Core Lib"
        mock_fetch.assert_called_once_with(
            "TestAuthor/MainPkg", community="test-community", include_readme=False
        )
        manager.api.get_mod_requirements.assert_not_called()

        req_uid = result["requirements"][0]["req_mod_uid"]
        manager.set_requirement_override(
            "test_game", ts_mod_uid, req_uid, is_ignored=True, is_optional=True
        )
        overridden = isolated_db.get_mod_requirements(game_domain, ts_mod_uid)
        assert overridden[0]["is_ignored"] is True
        assert overridden[0]["is_optional_override"] is True

        # Cooldown active, but revert bypasses cooldown and clears overrides
        manager.api.is_action_allowed.return_value = False
        reverted = manager.revert_to_default_requirements("test_game", ts_mod_uid)
        assert "error" not in reverted
        assert mock_fetch.call_count == 2

        restored = isolated_db.get_mod_requirements(game_domain, ts_mod_uid)
        assert len(restored) == 1
        assert restored[0]["req_mod_uid"] == req_uid
        assert restored[0]["is_ignored"] is False
        assert restored[0]["is_optional_override"] is None


def test_fetch_and_revert_thunderstore_mod_requirements_error_boundary(isolated_db, request):
    from dunamodmanager.core.models import ModSourceType, ProviderModReference
    from dunamodmanager.core.parser import get_game_domain
    from dunamodmanager.core.services.provider_identity_service import ProviderIdentityService

    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    manager.api = MagicMock()
    manager.api.is_action_allowed.return_value = True

    game_domain = get_game_domain("test_game")
    ts_mod_uid = (
        ProviderIdentityService(isolated_db)
        .for_provider(
            ProviderModReference(game_domain, ModSourceType.THUNDERSTORE, "TestAuthor/BrokenPkg")
        )
        .mod_uid
    )

    with patch.object(
        manager.thunderstore_service,
        "fetch_package_summary",
        side_effect=ConnectionError("upstream unavailable"),
    ):
        result = manager.revert_to_default_requirements("test_game", ts_mod_uid)
        assert "upstream unavailable" in str(result.get("error"))
        assert result["requirements"] == []


def test_fetch_missing_and_all_requirements_include_thunderstore_mods(isolated_db, request):
    from dunamodmanager.core.models import ModSourceType, ProviderModReference
    from dunamodmanager.core.parser import get_game_domain
    from dunamodmanager.core.services.provider_identity_service import ProviderIdentityService
    from dunamodmanager.core.services.thunderstore_service import ThunderstorePackageSummary

    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    manager.api = MagicMock()
    manager.api.is_action_allowed.return_value = True
    manager.api.get_mod_requirements.return_value = {
        "nexus_requirements": [],
        "dlc_requirements": [],
    }

    game_domain = get_game_domain("test_game")
    nexus_uid = _mod_identity(isolated_db, "test_game", "501")
    ts_uid = (
        ProviderIdentityService(isolated_db)
        .for_provider(ProviderModReference(game_domain, ModSourceType.THUNDERSTORE, "TeamA/ModB"))
        .mod_uid
    )
    offsite_uid = local_mod_identity(isolated_db, game_domain).mod_uid

    local_mods = [
        {"mod_uid": nexus_uid, "title": "Nexus Mod"},
        {"mod_uid": ts_uid, "title": "Thunderstore Mod"},
        {"mod_uid": offsite_uid, "title": "Offsite Mod"},
    ]
    empty_ts_summary = ThunderstorePackageSummary(
        namespace="TeamA",
        name="ModB",
        full_name="TeamA-ModB",
        display_name="Mod B",
        author="TeamA",
        description="",
        short_description="",
        package_url="https://thunderstore.io/package/TeamA/ModB/",
        website_url="",
        donation_link=None,
        picture_url=None,
        community=None,
        requirements=[],
    )

    with (
        patch.object(manager, "get_local_mods", return_value=local_mods),
        patch.object(
            manager.thunderstore_service, "fetch_package_summary", return_value=empty_ts_summary
        ) as mock_ts_fetch,
    ):
        ok_missing, fail_missing, _ = manager.fetch_missing_requirements("test_game", max_workers=1)
        assert (ok_missing, fail_missing) == (2, 0)
        assert manager.api.get_mod_requirements.call_count == 1
        assert mock_ts_fetch.call_count == 1
        assert isolated_db.has_mod_requirements_synced(game_domain, ts_uid) is True

        # Second missing run skips already-synced Nexus and Thunderstore mods
        ok_missing_again, fail_missing_again, _ = manager.fetch_missing_requirements(
            "test_game", max_workers=1
        )
        assert (ok_missing_again, fail_missing_again) == (0, 0)

        # fetch_all_requirements refreshes both Nexus and Thunderstore (not offsite)
        ok_all, fail_all, _ = manager.fetch_all_requirements("test_game", max_workers=1)
        assert (ok_all, fail_all) == (2, 0)
        assert mock_ts_fetch.call_count == 2


def test_revert_offsite_mod_requirements_clears_overrides(isolated_db, request):
    from dunamodmanager.core.parser import get_game_domain

    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)
    manager.api = MagicMock()

    game_domain = get_game_domain("test_game")
    offsite_uid = local_mod_identity(isolated_db, game_domain).mod_uid
    target_uid = _mod_identity(isolated_db, "test_game", "601")

    manager.add_custom_mod_requirement("test_game", offsite_uid, target_uid, "Custom Dep")
    manager.set_requirement_override("test_game", offsite_uid, target_uid, is_ignored=True)
    assert len(manager.get_mod_requirements("test_game", offsite_uid)) == 1

    res = manager.revert_to_default_requirements("test_game", offsite_uid)
    assert res["from_cache"] is True
    remaining = manager.get_mod_requirements("test_game", offsite_uid)
    assert len(remaining) == 1
    assert remaining[0]["req_mod_name"] == "Custom Dep"
    assert remaining[0]["is_ignored"] is False
    manager.api.get_mod_requirements.assert_not_called()


def test_active_tool_dependency_is_exempt_from_downloaded_disabled(isolated_db, request):
    """Required tools in the Active Tool state are satisfied and not flagged as disabled."""
    from dunamodmanager.core.models.enums import ModStatus

    manager = ModManager(db=isolated_db)
    request.addfinalizer(manager.close)

    parent_uid = _mod_identity(isolated_db, "test_game", "700")
    active_tool_uid = _mod_identity(isolated_db, "test_game", "701")
    grouped_tool_uid = _mod_identity(isolated_db, "test_game", "702")
    disabled_tool_uid = _mod_identity(isolated_db, "test_game", "703")

    isolated_db.save_mod_requirements(
        "test_game",
        parent_uid,
        [
            {
                "req_mod_uid": active_tool_uid,
                "req_mod_name": "Active Modding Tool",
                "notes": "",
                "url": "",
                "is_external": False,
            },
            {
                "req_mod_uid": grouped_tool_uid,
                "req_mod_name": "Grouped Modding Tool",
                "notes": "",
                "url": "",
                "is_external": False,
            },
            {
                "req_mod_uid": disabled_tool_uid,
                "req_mod_name": "Disabled Modding Tool",
                "notes": "",
                "url": "",
                "is_external": False,
            },
        ],
    )

    mock_local_mods = [
        {
            "mod_uid": parent_uid,
            "title": "Dependent Mod",
            "status": ModStatus.ENABLED,
            "active_status": ModStatus.ENABLED,
            "files": [{"file_name": "dependent.zip", "status": ModStatus.ENABLED}],
        },
        {
            "mod_uid": active_tool_uid,
            "title": "Active Modding Tool",
            "status": ModStatus.ACTIVE_TOOL,
            "active_status": ModStatus.ACTIVE_TOOL,
            "files": [{"file_name": "active_tool.zip", "status": ModStatus.ACTIVE_TOOL}],
        },
        {
            "mod_uid": grouped_tool_uid,
            "title": "Grouped Modding Tool",
            "status": f"2 {ModStatus.ACTIVE_TOOL}",
            "files": [{"file_name": "grouped_tool.zip", "status": ModStatus.ACTIVE_TOOL}],
        },
        {
            "mod_uid": disabled_tool_uid,
            "title": "Disabled Modding Tool",
            "status": ModStatus.DISABLED,
            "active_status": ModStatus.DISABLED,
            "files": [{"file_name": "disabled_tool.zip", "status": ModStatus.DISABLED}],
        },
    ]

    with patch.object(manager, "get_local_mods", return_value=mock_local_mods):
        overview = manager.find_dependencies_overview("test_game")
        flagged_uids = {item["req_mod_uid"] for item in overview["items"]}
        assert active_tool_uid not in flagged_uids
        assert grouped_tool_uid not in flagged_uids
        assert flagged_uids == {disabled_tool_uid}
        assert overview["items"][0]["is_downloaded"] is True
        assert overview["affected_mods"] == [
            {
                "mod_uid": parent_uid,
                "title": "Dependent Mod",
                "missing": [],
                "disabled": ["Disabled Modding Tool"],
            }
        ]

        statuses = manager.get_dependency_status(
            "test_game", parent_uid, local_mods=mock_local_mods
        )
        status_by_uid = {s["req_mod_uid"]: s["status"] for s in statuses}
        assert status_by_uid[active_tool_uid] == "enabled"
        assert status_by_uid[grouped_tool_uid] == "enabled"
        assert status_by_uid[disabled_tool_uid] == "disabled"

        issues = manager.validate_deployment_dependencies("test_game", staged_only=True)
        assert [i["req_mod_uid"] for i in issues] == [disabled_tool_uid]

        graph = manager.get_library_dependency_graph("test_game")
        nodes_by_id = {n["id"]: n for n in graph["nodes"]}
        assert nodes_by_id[active_tool_uid]["status"] == "enabled"
        assert nodes_by_id[active_tool_uid]["is_enabled"] is True
        assert nodes_by_id[grouped_tool_uid]["status"] == "enabled"
        assert nodes_by_id[grouped_tool_uid]["is_enabled"] is True
        assert nodes_by_id[disabled_tool_uid]["status"] == "disabled"
        assert nodes_by_id[disabled_tool_uid]["is_enabled"] is False
