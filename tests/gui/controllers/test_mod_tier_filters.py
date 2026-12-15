"""Unit tests for centralized mod tier detection and library pane filters."""

from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.db import DatabaseManager
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.services.dependency import DependencyService


@pytest.fixture
def temp_db(isolated_db):
    from tests.gui.identity_data import seed_parents

    seed_parents(
        isolated_db,
        [
            "08a14791-9e48-57c1-98f4-efb2b6df2c25",
            "606dba1d-b2dc-5cd1-9043-df665af91a3f",
            "62f6df0a-a03a-53e1-9dd3-b12f821423b9",
            "89c01bab-11cf-5f82-a478-ac7c19d2f285",
            "96e48cd0-fac0-56ca-a73b-8a0d66fbb900",
            "a3f7a9ae-614d-54aa-8372-8b6e66d2147b",
            "c24de3fe-5d4f-5ad1-9433-7f5b6cfecd4c",
            "cddfa1ac-cf32-5074-8fa4-04579ec96f31",
            "cf1970be-e10b-57a4-8e6f-d118c06e280e",
            "e27e4cbd-fae4-57cb-b11f-17c090e45fab",
            "f91bd76e-ebf1-52d2-b4a3-6e16cdd22b07",
        ],
    )
    return isolated_db


@pytest.fixture
def dep_service(temp_db):
    client = MagicMock()
    return DependencyService(temp_db, client)


def test_centralized_classify_mod_tiers_and_helpers(temp_db, dep_service):
    """Tier classification and helper UUID sets agree for synthetic parents."""
    game_id = "test_game"

    # Set up mock requirements in DB
    # 301 requires 101 (Script Extender) and 202 (Test Audio Pack)
    # 401 requires 501 (Test Framework)
    # 601 requires 701 (Generic Shared Helper, category Utilities)
    # 801 is a standalone mod with 0 dependents
    temp_db.save_mod_requirements(
        game_id,
        "a3f7a9ae-614d-54aa-8372-8b6e66d2147b",
        [
            {
                "mod_uid": "08a14791-9e48-57c1-98f4-efb2b6df2c25",
                "req_mod_uid": "08a14791-9e48-57c1-98f4-efb2b6df2c25",
                "req_mod_name": "Script Extender",
                "is_optional": False,
                "is_ignored": False,
            },
            {
                "mod_uid": "f91bd76e-ebf1-52d2-b4a3-6e16cdd22b07",
                "req_mod_uid": "f91bd76e-ebf1-52d2-b4a3-6e16cdd22b07",
                "req_mod_name": "Test Audio Pack",
                "is_optional": False,
                "is_ignored": False,
            },
        ],
    )
    temp_db.save_mod_requirements(
        game_id,
        "96e48cd0-fac0-56ca-a73b-8a0d66fbb900",
        [
            {
                "mod_uid": "e27e4cbd-fae4-57cb-b11f-17c090e45fab",
                "req_mod_uid": "e27e4cbd-fae4-57cb-b11f-17c090e45fab",
                "req_mod_name": "Test Framework",
                "is_optional": False,
                "is_ignored": False,
            },
        ],
    )
    temp_db.save_mod_requirements(
        game_id,
        "89c01bab-11cf-5f82-a478-ac7c19d2f285",
        [
            {
                "mod_uid": "606dba1d-b2dc-5cd1-9043-df665af91a3f",
                "req_mod_uid": "606dba1d-b2dc-5cd1-9043-df665af91a3f",
                "req_mod_name": "Generic Shared Helper",
                "is_optional": False,
                "is_ignored": False,
            },
        ],
    )

    local_mods = [
        {
            "mod_uid": "08a14791-9e48-57c1-98f4-efb2b6df2c25",
            "title": "Script Extender",
            "category_name": "Utilities",
        },
        {
            "mod_uid": "f91bd76e-ebf1-52d2-b4a3-6e16cdd22b07",
            "title": "Test Audio Pack",
            "category_name": "Audio",
        },
        {
            "mod_uid": "e27e4cbd-fae4-57cb-b11f-17c090e45fab",
            "title": "Script Extender",
            "category_name": "Utilities",
        },
        {
            "mod_uid": "606dba1d-b2dc-5cd1-9043-df665af91a3f",
            "title": "Generic Shared Helper",
            "category_name": "Utilities",
        },
        {
            "mod_uid": "62f6df0a-a03a-53e1-9dd3-b12f821423b9",
            "title": "Cool Vehicle Mod",
            "category_name": "Vehicles",
        },
    ]

    tiers = dep_service.classify_mod_tiers(game_id, local_mods=local_mods)
    assert tiers["08a14791-9e48-57c1-98f4-efb2b6df2c25"] == "engine"
    assert tiers["e27e4cbd-fae4-57cb-b11f-17c090e45fab"] == "engine"
    assert tiers["606dba1d-b2dc-5cd1-9043-df665af91a3f"] == "utility"
    assert tiers["f91bd76e-ebf1-52d2-b4a3-6e16cdd22b07"] == "standard"
    assert tiers["62f6df0a-a03a-53e1-9dd3-b12f821423b9"] == "standard"

    core_ids = dep_service.get_core_mod_uids(game_id, local_mods=local_mods)
    assert core_ids == {
        "08a14791-9e48-57c1-98f4-efb2b6df2c25",
        "e27e4cbd-fae4-57cb-b11f-17c090e45fab",
    }

    util_ids = dep_service.get_utility_mod_uids(game_id, local_mods=local_mods)
    assert util_ids == {"606dba1d-b2dc-5cd1-9043-df665af91a3f"}

    fw_ids = dep_service.get_framework_mod_uids(game_id, local_mods=local_mods)
    assert fw_ids == {
        "08a14791-9e48-57c1-98f4-efb2b6df2c25",
        "e27e4cbd-fae4-57cb-b11f-17c090e45fab",
        "606dba1d-b2dc-5cd1-9043-df665af91a3f",
    }


def test_mod_manager_delegation_to_dependency_service(temp_db):
    """Test that ModManager exposes and properly delegates tier classification methods."""
    mgr = ModManager(db=temp_db)
    try:
        game_id = "test_game"

        mock_mods = [
            {
                "mod_uid": "c24de3fe-5d4f-5ad1-9433-7f5b6cfecd4c",
                "title": "Script Extender",
                "category_name": "Utilities",
            },
        ]

        tiers = mgr.classify_mod_tiers(game_id, local_mods=mock_mods)
        assert tiers.get("c24de3fe-5d4f-5ad1-9433-7f5b6cfecd4c") == "engine"

        cores = mgr.get_core_mod_uids(game_id, local_mods=mock_mods)
        assert "c24de3fe-5d4f-5ad1-9433-7f5b6cfecd4c" in cores

        utils = mgr.get_utility_mod_uids(game_id, local_mods=mock_mods)
        assert "c24de3fe-5d4f-5ad1-9433-7f5b6cfecd4c" not in utils

        fws = mgr.get_framework_mod_uids(game_id, local_mods=mock_mods)
        assert "c24de3fe-5d4f-5ad1-9433-7f5b6cfecd4c" in fws
    finally:
        mgr.close()


def test_framework_overrides_in_classify_mod_tier(temp_db, dep_service):
    """Test that manual framework overrides take precedence in tier classification."""
    game_id = "test_game"

    # Standalone mod marked as framework override True
    temp_db.set_framework_override(game_id, "cddfa1ac-cf32-5074-8fa4-04579ec96f31", True)
    tier_override = dep_service.classify_mod_tier(
        game_id,
        "cddfa1ac-cf32-5074-8fa4-04579ec96f31",
        title="Custom Script Library",
        in_degree=0,
        out_degree=0,
    )
    assert tier_override == "utility"

    # Extender marked as framework override True
    temp_db.set_framework_override(game_id, "c24de3fe-5d4f-5ad1-9433-7f5b6cfecd4c", True)
    tier_ext_override = dep_service.classify_mod_tier(
        game_id,
        "c24de3fe-5d4f-5ad1-9433-7f5b6cfecd4c",
        title="Script Extender",
        in_degree=0,
        out_degree=0,
    )
    assert tier_ext_override == "utility"

    # Extender demoted via framework override False
    temp_db.set_framework_override(game_id, "c24de3fe-5d4f-5ad1-9433-7f5b6cfecd4c", False)
    tier_demoted = dep_service.classify_mod_tier(
        game_id,
        "c24de3fe-5d4f-5ad1-9433-7f5b6cfecd4c",
        title="Script Extender",
        in_degree=0,
        out_degree=0,
    )
    assert tier_demoted == "standard"


class _DummyModItem:
    def __init__(self, mod_uid: str, categories: str = "Utilities", author: str = "Dev") -> None:
        self.mod_uid = mod_uid
        self.categories = categories
        self.author = author
        self.user_tags: list[dict[str, str]] = []
        self.files: list[dict[str, str]] = []
        self.is_outdated = False
        self.active_status = "Enabled"
        self.needs_repair = False


def test_filter_panel_core_and_utility_filtering():
    """Test FilterPanel logic for Core and Shared Utility filters."""
    from dunamodmanager.gui.library_pane.filter_panel import FilterPanel

    mock_window = MagicMock()
    mock_window._search_query = ""
    panel = FilterPanel(window=mock_window)

    # Initially both filters are off
    assert panel.filter_core_mods is False
    assert panel.filter_utility_mods is False
    panel.filter_core_mods = True
    panel.filter_utility_mods = True

    # Resetting
    panel.reset_filters()
    assert panel.filter_core_mods is False
    assert panel.filter_utility_mods is False

    # Set cached IDs
    panel._cached_core_ids = {
        "c24de3fe-5d4f-5ad1-9433-7f5b6cfecd4c",
        "08a14791-9e48-57c1-98f4-efb2b6df2c25",
    }
    panel._cached_utility_ids = {"606dba1d-b2dc-5cd1-9043-df665af91a3f"}

    core_item = _DummyModItem(
        "c24de3fe-5d4f-5ad1-9433-7f5b6cfecd4c", categories="Utilities", author="Test Extender Team"
    )
    util_item = _DummyModItem(
        "606dba1d-b2dc-5cd1-9043-df665af91a3f", categories="Utilities", author="Helper Dev"
    )
    std_item = _DummyModItem(
        "62f6df0a-a03a-53e1-9dd3-b12f821423b9", categories="Vehicles", author="Car Dev"
    )

    # Test with filter_core_mods = True
    panel.filter_core_mods = True
    panel.filter_utility_mods = False
    assert panel.filter_mod_func(core_item) is True
    assert panel.filter_mod_func(util_item) is False
    assert panel.filter_mod_func(std_item) is False

    # Test with filter_utility_mods = True
    panel.filter_core_mods = False
    panel.filter_utility_mods = True
    assert panel.filter_mod_func(core_item) is False
    assert panel.filter_mod_func(util_item) is True
    assert panel.filter_mod_func(std_item) is False


def test_explicit_tier_overrides_and_events(temp_db, dep_service):
    """Test explicit tier overrides (2=engine, 1=utility, 0=standard) and event publishing."""
    from dunamodmanager.core.events import DependenciesUpdated, event_bus

    game_id = "test_game"
    mgr = ModManager(db=temp_db)
    try:
        events_received = []
        unsub = event_bus.subscribe(DependenciesUpdated, lambda ev: events_received.append(ev))

        try:
            # Override to Core / Engine (2)
            mgr.set_framework_override(game_id, "cf1970be-e10b-57a4-8e6f-d118c06e280e", 2)
            assert len(events_received) == 1
            assert events_received[-1].mod_uid == "cf1970be-e10b-57a4-8e6f-d118c06e280e"

            tier = dep_service.classify_mod_tier(
                game_id,
                "cf1970be-e10b-57a4-8e6f-d118c06e280e",
                title="Random Mod Without Engine Keyword",
                in_degree=0,
                out_degree=0,
            )
            assert tier == "engine"

            # Override to Shared Utility (1)
            mgr.set_framework_override(game_id, "cf1970be-e10b-57a4-8e6f-d118c06e280e", 1)
            assert len(events_received) == 2
            tier = dep_service.classify_mod_tier(
                game_id,
                "cf1970be-e10b-57a4-8e6f-d118c06e280e",
                title="Random Mod Without Engine Keyword",
                in_degree=0,
                out_degree=0,
            )
            assert tier == "utility"

            # Override to Regular Mod (0)
            mgr.set_framework_override(game_id, "cf1970be-e10b-57a4-8e6f-d118c06e280e", 0)
            assert len(events_received) == 3
            tier = dep_service.classify_mod_tier(
                game_id,
                "cf1970be-e10b-57a4-8e6f-d118c06e280e",
                title="Script Extender",  # Even if title looks like extender, override 0 demotes
                in_degree=0,
                out_degree=0,
            )
            assert tier == "standard"

            # Remove override (revert to auto-detection)
            mgr.remove_framework_override(game_id, "cf1970be-e10b-57a4-8e6f-d118c06e280e")
            assert len(events_received) == 4
            assert events_received[-1].mod_uid == "cf1970be-e10b-57a4-8e6f-d118c06e280e"
            overrides = mgr.get_framework_overrides(game_id)
            assert "cf1970be-e10b-57a4-8e6f-d118c06e280e" not in overrides

        finally:
            unsub()
    finally:
        mgr.close()


def test_framework_scoring_engine_extender_vs_asset_mod(tmp_path):
    db_file = tmp_path / "test_fw.sqlite"
    db = DatabaseManager(db_file)
    try:
        from tests.gui.identity_data import seed_parents

        seed_parents(
            db,
            [
                "08a14791-9e48-57c1-98f4-efb2b6df2c25",
                "606dba1d-b2dc-5cd1-9043-df665af91a3f",
                "62f6df0a-a03a-53e1-9dd3-b12f821423b9",
                "89c01bab-11cf-5f82-a478-ac7c19d2f285",
                "96e48cd0-fac0-56ca-a73b-8a0d66fbb900",
                "a3f7a9ae-614d-54aa-8372-8b6e66d2147b",
                "c24de3fe-5d4f-5ad1-9433-7f5b6cfecd4c",
                "cddfa1ac-cf32-5074-8fa4-04579ec96f31",
                "cf1970be-e10b-57a4-8e6f-d118c06e280e",
                "e27e4cbd-fae4-57cb-b11f-17c090e45fab",
                "f91bd76e-ebf1-52d2-b4a3-6e16cdd22b07",
            ],
        )
        mock_api = MagicMock()
        dep_svc = DependencyService(db, mock_api)
        game_id = "test_game"

        # Engine extender should have high score and classify with 0 or 1 dependent
        score_axl = dep_svc.calculate_framework_score(
            game_name=game_id,
            mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
            title="Script Extender",
            category_name="Utilities",
            in_degree=1,
            out_degree=0,
        )
        assert score_axl >= 70.0
        assert dep_svc.is_core_engine("Script Extender") is True

        # Minor asset mod with 2 dependents and no keywords should NOT classify as core
        score_sound = dep_svc.calculate_framework_score(
            game_name=game_id,
            mod_uid="f91bd76e-ebf1-52d2-b4a3-6e16cdd22b07",
            title="Test Audio Pack",
            category_name="Audio",
            in_degree=2,
            out_degree=0,
        )
        assert score_sound == 8.0  # 2 * 4.0 in_degree weight
        assert dep_svc.is_core_engine("Test Audio Pack") is False

        # Check get_framework_mod_uids
        local_mods = [
            {
                "mod_uid": "08a14791-9e48-57c1-98f4-efb2b6df2c25",
                "title": "Script Extender",
                "category_name": "Utilities",
            },
            {
                "mod_uid": "f91bd76e-ebf1-52d2-b4a3-6e16cdd22b07",
                "title": "Test Audio Pack",
                "category_name": "Audio",
            },
        ]
        # Set up requirement that points to both
        db.requirements.save_mod_requirements(
            game_id=game_id,
            mod_uid="a3f7a9ae-614d-54aa-8372-8b6e66d2147b",
            requirements=[
                {
                    "req_mod_uid": "08a14791-9e48-57c1-98f4-efb2b6df2c25",
                    "req_mod_name": "Script Extender",
                    "notes": "",
                    "url": "",
                    "is_external": False,
                },
                {
                    "req_mod_uid": "f91bd76e-ebf1-52d2-b4a3-6e16cdd22b07",
                    "req_mod_name": "Test Audio Pack",
                    "notes": "",
                    "url": "",
                    "is_external": False,
                },
            ],
            dlc_reqs=[],
        )

        fw_ids = dep_svc.get_framework_mod_uids(game_id, local_mods=local_mods)
        assert "08a14791-9e48-57c1-98f4-efb2b6df2c25" in fw_ids  # Script Extender is classified
        assert (
            "f91bd76e-ebf1-52d2-b4a3-6e16cdd22b07" not in fw_ids
        )  # Sound pack with 1 dependent is NOT classified
    finally:
        db.close()


pytestmark = pytest.mark.usefixtures("test_plugin")
