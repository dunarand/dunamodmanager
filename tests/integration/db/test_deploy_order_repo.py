"""Integration tests for DeployOrderRepository and profile cascade deletion."""

from pathlib import Path

from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.models.enums import DeployOrderTier
from tests.integration.identity_helpers import mod_identity as _mod_identity


def test_deploy_order_repository_crud(tmp_path: Path, request) -> None:
    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    parent_3 = _mod_identity(db, "test_game", "102")
    parent_4 = _mod_identity(db, "test_game", "103")
    game_id = "test_game"
    profile_id = "default"

    # Create profile
    db.profiles.create_profile(game_id, profile_id, "Default Profile")

    # Set individual mod orders
    db.deploy_order.set_mod_order(game_id, profile_id, parent_1, 20)
    db.deploy_order.set_mod_order(game_id, profile_id, parent_2, 10)
    db.deploy_order.set_mod_order(game_id, profile_id, parent_3, 30)

    # Fetch ordered mods (must be sorted by order_index ASC)
    ordered = db.deploy_order.get_ordered_mods(game_id, profile_id)
    assert len(ordered) == 3
    assert [row["mod_uid"] for row in ordered] == [parent_2, parent_1, parent_3]
    assert [row["order_index"] for row in ordered] == [10, 20, 30]

    # Check individual order lookup
    assert db.deploy_order.get_mod_order_index(game_id, profile_id, parent_2) == 10
    assert db.deploy_order.get_mod_order_index(game_id, profile_id, parent_1) == 20
    assert db.deploy_order.get_mod_order_index(game_id, profile_id, parent_4) is None

    # Update order for existing mod
    db.deploy_order.set_mod_order(game_id, profile_id, parent_2, 40)
    assert db.deploy_order.get_mod_order_index(game_id, profile_id, parent_2) == 40
    ordered_after_update = db.deploy_order.get_ordered_mods(game_id, profile_id)
    assert [row["mod_uid"] for row in ordered_after_update] == [parent_1, parent_3, parent_2]

    # Remove single mod order
    db.deploy_order.remove_mod_order(game_id, profile_id, parent_1)
    assert db.deploy_order.get_mod_order_index(game_id, profile_id, parent_1) is None
    assert len(db.deploy_order.get_ordered_mods(game_id, profile_id)) == 2


def test_deploy_order_batch_and_renumber(tmp_path: Path, request) -> None:
    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    parent_3 = _mod_identity(db, "test_game", "102")
    parent_4 = _mod_identity(db, "test_game", "103")
    game_id = "test_game"
    profile_id = "default"

    db.profiles.create_profile(game_id, profile_id, "Default Profile")
    empty_orders = db.deploy_order.snapshot_profile_orders(game_id, profile_id)

    # Set batch orders with irregular / spaced indices
    batch = [
        (parent_1, 3),
        (parent_2, 15),
        (parent_3, 75),
        (parent_4, 100),
    ]
    db.deploy_order.set_batch_mod_orders(game_id, profile_id, batch)

    ordered = db.deploy_order.get_ordered_mods(game_id, profile_id)
    assert len(ordered) == 4
    assert [row["order_index"] for row in ordered] == [3, 15, 75, 100]

    # Renumber with standard step size 10
    db.deploy_order.renumber_orders(game_id, profile_id, step_size=10)
    renumbered = db.deploy_order.get_ordered_mods(game_id, profile_id)
    assert [row["order_index"] for row in renumbered] == [10, 20, 30, 40]
    assert [row["mod_uid"] for row in renumbered] == [parent_1, parent_2, parent_3, parent_4]

    db.deploy_order.restore_profile_orders(game_id, profile_id, empty_orders)
    assert db.deploy_order.get_ordered_mods(game_id, profile_id) == []
    assert [row["profile_id"] for row in db.profiles.get_profiles(game_id)] == [profile_id]


def test_deploy_order_profile_cascade_deletion(tmp_path: Path, request) -> None:
    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    parent_3 = _mod_identity(db, "test_game", "102")
    game_id = "test_game"
    profile_1 = "prof_1"
    profile_2 = "prof_2"

    db.profiles.create_profile(game_id, profile_1, "Profile One")
    db.profiles.create_profile(game_id, profile_2, "Profile Two")

    # Populate orders for both profiles
    db.deploy_order.set_mod_order(game_id, profile_1, parent_1, 10)
    db.deploy_order.set_mod_order(game_id, profile_1, parent_2, 20)

    db.deploy_order.set_mod_order(game_id, profile_2, parent_1, 50)
    db.deploy_order.set_mod_order(game_id, profile_2, parent_3, 60)

    # Delete profile_1
    db.profiles.delete_profile(game_id, profile_1)

    # Profile 1 orders should be completely removed
    assert len(db.deploy_order.get_ordered_mods(game_id, profile_1)) == 0

    # Profile 2 orders should remain intact
    p2_orders = db.deploy_order.get_ordered_mods(game_id, profile_2)
    assert len(p2_orders) == 2
    assert [row["mod_uid"] for row in p2_orders] == [parent_1, parent_3]
    assert [row["order_index"] for row in p2_orders] == [50, 60]


def test_deploy_order_foreign_key_cascade(tmp_path: Path, request) -> None:
    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    game_id = "test_game"
    profile_id = "cascade_test"

    db.profiles.create_profile(game_id, profile_id, "Cascade Test")
    db.deploy_order.set_mod_order(game_id, profile_id, parent_1, 10)

    # Raw DELETE on mod_profiles directly to verify SQLite ON DELETE CASCADE
    with db.get_connection() as conn:
        conn.execute(
            "DELETE FROM mod_profiles WHERE game_id = ? AND profile_id = ?", (game_id, profile_id)
        )

    assert len(db.deploy_order.get_ordered_mods(game_id, profile_id)) == 0


def test_deploy_order_auto_creates_missing_profile(tmp_path: Path, request) -> None:
    """Verify set_mod_order and set_batch_mod_orders automatically create missing profile rows."""
    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    game_id = "test_game"

    # mod_profiles is 100% empty
    assert len(db.profiles.get_profiles(game_id)) == 0

    # set_mod_order without creating profile first must succeed without FK violation
    db.deploy_order.set_mod_order(game_id, parent_2, parent_1, 10)

    # Verify profile was defensively created and order persisted
    assert len(db.profiles.get_profiles(game_id)) == 1
    ordered = db.deploy_order.get_ordered_mods(game_id, parent_2)
    assert len(ordered) == 1
    assert ordered[0]["mod_uid"] == parent_1
    assert ordered[0]["order_index"] == 10


def test_deploy_order_tiered_operations(tmp_path: Path, request) -> None:
    """Verify tiered placement (HEAD, BODY, TAIL) and tiered renumbering."""
    from dunamodmanager.core.models.enums import DeployOrderTier

    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    parent_3 = _mod_identity(db, "test_game", "102")
    parent_4 = _mod_identity(db, "test_game", "103")
    game_id = "test_game"
    profile_id = "default"

    db.profiles.create_profile(game_id, profile_id, "Default Profile")

    # Set mod orders in different tiers
    db.deploy_order.set_mod_order(
        game_id, profile_id, parent_1, 100, tier=DeployOrderTier.HEAD, tier_index=1
    )
    db.deploy_order.set_mod_order(
        game_id, profile_id, parent_2, 1000, tier=DeployOrderTier.BODY, tier_index=1
    )
    db.deploy_order.set_mod_order(
        game_id, profile_id, parent_3, 1010, tier=DeployOrderTier.BODY, tier_index=2
    )
    db.deploy_order.set_mod_order(
        game_id, profile_id, parent_4, 9000, tier=DeployOrderTier.TAIL, tier_index=1
    )

    # Verify tiered queries
    head_mods = db.deploy_order.get_mods_by_tier(game_id, profile_id, DeployOrderTier.HEAD)
    assert len(head_mods) == 1
    assert head_mods[0]["mod_uid"] == parent_1
    assert head_mods[0]["tier"] == "HEAD"

    body_mods = db.deploy_order.get_mods_by_tier(game_id, profile_id, DeployOrderTier.BODY)
    assert len(body_mods) == 2
    assert [r["mod_uid"] for r in body_mods] == [parent_2, parent_3]

    tail_mods = db.deploy_order.get_mods_by_tier(game_id, profile_id, DeployOrderTier.TAIL)
    assert len(tail_mods) == 1
    assert tail_mods[0]["mod_uid"] == parent_4

    # Test get_mod_tier_info
    tier_info = db.deploy_order.get_mod_tier_info(game_id, profile_id, parent_1)
    assert tier_info is not None
    assert tier_info["tier"] == "HEAD"
    assert tier_info["tier_index"] == 1
    assert tier_info["order_index"] == 100

    # Move body_mod_2 to HEAD
    db.deploy_order.set_mod_tier(
        game_id, profile_id, parent_3, DeployOrderTier.HEAD, tier_index=2, order_index=110
    )
    head_mods_updated = db.deploy_order.get_mods_by_tier(game_id, profile_id, DeployOrderTier.HEAD)
    assert len(head_mods_updated) == 2
    assert [r["mod_uid"] for r in head_mods_updated] == [parent_1, parent_3]

    # Renumber tiered orders
    db.deploy_order.renumber_tiered_orders(game_id, profile_id, step_size=10)
    ordered = db.deploy_order.get_ordered_mods(game_id, profile_id)
    assert len(ordered) == 4
    # HEAD mods should have base 100
    assert ordered[0]["order_index"] == 100
    assert ordered[1]["order_index"] == 110
    # BODY mod should have base 1000
    assert ordered[2]["order_index"] == 1000
    # TAIL mod should have base 9000
    assert ordered[3]["order_index"] == 9000


def test_set_batch_mod_orders_preserves_explicit_tiers(tmp_path: Path, request) -> None:
    """Ensure updating order_index via 2-tuples preserves HEAD and TAIL tier assignments."""
    db = DatabaseManager(tmp_path / "test_tiers.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    parent_3 = _mod_identity(db, "test_game", "102")
    game_id = "test_game"
    profile_id = "default"

    db.profiles.create_profile(game_id, profile_id, "Default Profile")

    # Set up explicitly tiered mods with 4-tuples
    initial = [
        (parent_1, DeployOrderTier.HEAD, 1, 100),
        (parent_2, DeployOrderTier.BODY, 1, 1000),
        (parent_3, DeployOrderTier.TAIL, 1, 9000),
    ]
    db.deploy_order.set_batch_mod_orders(game_id, profile_id, initial)

    # Re-order using 2-tuples (mod_uid, order_index)
    reordered_batch = [
        (parent_1, 110),
        (parent_2, 1010),
        (parent_3, 9010),
    ]
    db.deploy_order.set_batch_mod_orders(game_id, profile_id, reordered_batch)

    head_info = db.deploy_order.get_mod_tier_info(game_id, profile_id, parent_1)
    body_info = db.deploy_order.get_mod_tier_info(game_id, profile_id, parent_2)
    tail_info = db.deploy_order.get_mod_tier_info(game_id, profile_id, parent_3)

    assert head_info is not None and head_info["tier"] == DeployOrderTier.HEAD
    assert head_info["order_index"] == 110

    assert body_info is not None and body_info["tier"] == DeployOrderTier.BODY
    assert body_info["order_index"] == 1010

    assert tail_info is not None and tail_info["tier"] == DeployOrderTier.TAIL
    assert tail_info["order_index"] == 9010
