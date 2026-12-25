"""Integration tests for RepairService integrity verification and zombie record cleanup."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.services.repair_service import RepairService
from dunamodmanager.core.verifier import ModVerificationIssue
from tests.integration.identity_helpers import mod_identity as _mod_identity


@pytest.fixture
def repair_env(tmp_path: Path, request) -> dict[str, Any]:
    """Provide a DatabaseManager and configured RepairService."""
    db = DatabaseManager(tmp_path / "test_repair.sqlite")
    request.addfinalizer(db.close)
    game_domain = "test_game"
    game_name = "test_game"

    local_mods: list[dict[str, Any]] = []

    def get_local_mods_fn(name: str, **kwargs: Any) -> list[dict[str, Any]]:
        return list(local_mods)

    service = RepairService(db=db, get_local_mods_fn=get_local_mods_fn)

    return {
        "db": db,
        "service": service,
        "game_domain": game_domain,
        "game_name": game_name,
        "local_mods": local_mods,
    }


def test_verify_game_deployment_reuses_callers_manager(repair_env):
    db = repair_env["db"]
    manager = MagicMock(db=db)
    manager.get_local_mods.return_value = []
    service = RepairService(db=db, manager=manager)
    with patch("dunamodmanager.core.manager.ModManager") as construct_manager:
        report = service.verify_game_deployment(repair_env["game_name"])

    assert report.game_name == repair_env["game_name"]
    assert report.total_enabled == 0
    manager.deploy_order_service.recover_game_interrupted_relinks.assert_called_once_with(
        repair_env["game_name"]
    )
    construct_manager.assert_not_called()
    manager.close.assert_not_called()


def test_verify_mods_integrity_tracks_counts_and_issues(repair_env: dict[str, Any]) -> None:
    """verify_mods_integrity tracks total_enabled, healthy_count, and issues_by_mod."""
    service: RepairService = repair_env["service"]
    game_name: str = repair_env["game_name"]

    mod1_uid = "00000000-0000-4000-8000-000000000001"
    mod2_uid = "00000000-0000-4000-8000-000000000002"
    mod3_uid = "00000000-0000-4000-8000-000000000003"
    mod4_uid = "00000000-0000-4000-8000-000000000004"

    repair_env["local_mods"].extend(
        [
            {
                "mod_uid": mod1_uid,
                "title": "Healthy Enabled Mod",
                "active_file_name": "healthy.zip",
                "files": [{"file_name": "healthy.zip", "status": "Enabled"}],
            },
            {
                "mod_uid": mod2_uid,
                "title": "Damaged Enabled Mod",
                "active_file_name": "damaged.zip",
                "files": [{"file_name": "damaged.zip", "status": "Enabled"}],
            },
            {
                "mod_uid": mod3_uid,
                "title": "Disabled Mod",
                "active_file_name": "disabled.zip",
                "files": [{"file_name": "disabled.zip", "status": "Disabled"}],
            },
            {
                "mod_uid": mod4_uid,
                "title": "Unrequested Enabled Mod",
                "active_file_name": "unrequested.zip",
                "files": [{"file_name": "unrequested.zip", "status": "Enabled"}],
            },
        ]
    )

    issue = ModVerificationIssue(
        mod_uid=mod2_uid,
        title="Damaged Enabled Mod",
        file_name="damaged.zip",
        issue_type="missing_symlink",
        detail="Missing target symlink",
        rel_path="bin/mod.dll",
    )

    def mock_verify_mod(
        gname: str, mid: str, title: str, fname: str, **kwargs
    ) -> list[ModVerificationIssue]:
        assert kwargs["db"] is service.db
        if mid == mod2_uid:
            return [issue]
        return []

    # Only request verification for mod1, mod2, mod3 (mod4 is excluded)
    target_uids = [mod1_uid, mod2_uid, mod3_uid]

    with patch(
        "dunamodmanager.core.services.repair_service.verifier.verify_mod_integrity",
        side_effect=mock_verify_mod,
    ):
        report = service.verify_mods_integrity(game_name, target_uids)

    assert report.total_enabled == 2  # mod1 and mod2 (mod3 is Disabled, mod4 not in target_uids)
    assert report.healthy_count == 1  # mod1 only
    assert report.mods_needing_repair_count == 1
    assert report.has_issues is True
    assert mod2_uid in report.issues_by_mod
    assert len(report.issues_by_mod[mod2_uid]) == 1
    assert report.issues_by_mod[mod2_uid][0].detail == "Missing target symlink"

    assert report.mod_titles[mod1_uid] == "Healthy Enabled Mod"
    assert report.mod_titles[mod2_uid] == "Damaged Enabled Mod"
    assert report.mod_files[mod1_uid] == "healthy.zip"
    assert report.mod_files[mod2_uid] == "damaged.zip"


def test_verify_mods_integrity_cancellation_mid_run(repair_env: dict[str, Any]) -> None:
    """verify_mods_integrity halts verification loop when cancel_token is set."""
    service: RepairService = repair_env["service"]
    game_name: str = repair_env["game_name"]

    mod1_uid = "00000000-0000-4000-8000-000000000010"
    mod2_uid = "00000000-0000-4000-8000-000000000020"
    mod3_uid = "00000000-0000-4000-8000-000000000030"

    repair_env["local_mods"].extend(
        [
            {
                "mod_uid": mod1_uid,
                "title": "Mod 1",
                "active_file_name": "mod1.zip",
                "files": [{"file_name": "mod1.zip", "status": "Enabled"}],
            },
            {
                "mod_uid": mod2_uid,
                "title": "Mod 2",
                "active_file_name": "mod2.zip",
                "files": [{"file_name": "mod2.zip", "status": "Enabled"}],
            },
            {
                "mod_uid": mod3_uid,
                "title": "Mod 3",
                "active_file_name": "mod3.zip",
                "files": [{"file_name": "mod3.zip", "status": "Enabled"}],
            },
        ]
    )

    cancel_token = threading.Event()
    progress_records: list[tuple[int, int, str]] = []

    def on_progress(processed: int, total: int, title: str) -> None:
        progress_records.append((processed, total, title))
        if processed == 1:
            cancel_token.set()

    with patch(
        "dunamodmanager.core.services.repair_service.verifier.verify_mod_integrity",
        return_value=[],
    ):
        report = service.verify_mods_integrity(
            game_name,
            [mod1_uid, mod2_uid, mod3_uid],
            progress_callback=on_progress,
            cancel_token=cancel_token,
        )

    # Cancel token was set during first mod, loop broke before mod 2
    assert report.total_enabled == 1
    assert report.healthy_count == 1
    assert len(progress_records) == 1
    assert progress_records[0] == (1, 3, "Mod 1")


def test_verify_mods_integrity_progress_callback_invocation(
    repair_env: dict[str, Any],
) -> None:
    """verify_mods_integrity calls progress_callback with expected indices and titles."""
    service: RepairService = repair_env["service"]
    game_name: str = repair_env["game_name"]

    mod1_uid = "00000000-0000-4000-8000-000000000101"
    mod2_uid = "00000000-0000-4000-8000-000000000102"

    repair_env["local_mods"].extend(
        [
            {
                "mod_uid": mod1_uid,
                "title": "Mod Alpha",
                "active_file_name": "alpha.zip",
                "files": [{"file_name": "alpha.zip", "status": "Enabled"}],
            },
            {
                "mod_uid": mod2_uid,
                "title": "Mod Beta",
                "active_file_name": "beta.zip",
                "files": [{"file_name": "beta.zip", "status": "Enabled"}],
            },
        ]
    )

    progress_history: list[tuple[int, int, str]] = []

    def track_progress(processed: int, total: int, title: str) -> None:
        progress_history.append((processed, total, title))

    with patch(
        "dunamodmanager.core.services.repair_service.verifier.verify_mod_integrity",
        return_value=[],
    ):
        report = service.verify_mods_integrity(
            game_name,
            [mod1_uid, mod2_uid],
            progress_callback=track_progress,
        )

    assert report.total_enabled == 2
    assert progress_history == [
        (1, 2, "Mod Alpha"),
        (2, 2, "Mod Beta"),
    ]


def test_verify_mods_integrity_loads_ignored_repairs_from_db(
    repair_env: dict[str, Any],
) -> None:
    """verify_mods_integrity loads ignored repair IDs into the scan report."""
    db: DatabaseManager = repair_env["db"]
    service: RepairService = repair_env["service"]
    game_name: str = repair_env["game_name"]
    game_domain: str = repair_env["game_domain"]

    mod_uid = _mod_identity(db, game_domain, "200")
    db.save_mod_metadata(game_domain, mod_uid, {"name": "Ignored Mod", "author": "Tester"})
    db.set_mod_repair_ignored(game_domain, mod_uid, True)

    report = service.verify_mods_integrity(game_name, [mod_uid])
    assert mod_uid in report.ignored_mod_uids


def test_repair_service_cleanup_zombie_records(repair_env: dict[str, Any]) -> None:
    """cleanup_zombie_records deletes orphaned dependencies and overrides from DB."""
    db: DatabaseManager = repair_env["db"]
    service: RepairService = repair_env["service"]
    game_domain: str = repair_env["game_domain"]
    game_name: str = repair_env["game_name"]

    parent_1 = _mod_identity(db, game_domain, "100")
    parent_2 = _mod_identity(db, game_domain, "101")
    parent_3 = _mod_identity(db, game_domain, "102")
    parent_4 = _mod_identity(db, game_domain, "103")

    db.save_mod_metadata(game_domain, parent_1, {"name": "Mod 100", "author": "Tester"})
    db.requirements.add_custom_mod_requirement(game_domain, parent_1, parent_2, is_optional=False)
    db.requirements.add_custom_mod_requirement(game_domain, parent_3, parent_4, is_optional=False)
    db.requirements.set_requirement_override(game_domain, parent_1, parent_2, is_ignored=True)
    db.requirements.set_requirement_override(game_domain, parent_3, parent_2, is_ignored=True)

    db.requirements.set_dependency_alias(game_domain, parent_2, parent_1, "Mod 100")
    db.requirements.set_dependency_alias(game_domain, parent_3, parent_3, "Orphan Mod")

    # Disconnect parent_3 so it becomes dangling
    with db.get_connection() as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            with conn:
                conn.execute("DELETE FROM mod_identities WHERE mod_uid = ?", (parent_3,))
        finally:
            conn.execute("PRAGMA foreign_keys = ON")
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1

    result = service.cleanup_zombie_records(game_name)

    assert result == {
        "orphaned_custom_reqs": 1,
        "orphaned_overrides": 1,
        "invalid_aliases": 1,
    }
    with db.get_connection() as conn:
        overrides = conn.execute(
            "SELECT mod_uid, req_mod_uid FROM mod_requirement_overrides WHERE game_id = ?",
            (game_domain,),
        ).fetchall()
        aliases = conn.execute(
            "SELECT source_mod_uid, target_mod_uid FROM mod_dependency_aliases WHERE game_id = ?",
            (game_domain,),
        ).fetchall()
        assert [tuple(row) for row in overrides] == [(parent_1, parent_2)]
        assert [tuple(row) for row in aliases] == [(parent_2, parent_1)]

    # Verify parent_1 requirement remains valid and untouched
    remaining = db.requirements.get_custom_mod_requirements(game_domain, parent_1)
    assert len(remaining) == 1
    assert str(remaining[0]["req_mod_uid"]) == parent_2


def test_manager_forwards_repair_kwargs(repair_env: dict[str, Any]) -> None:
    """ModManager forwards optional keyword arguments to RepairService."""
    from unittest.mock import MagicMock

    from dunamodmanager.core.manager import ModManager
    from dunamodmanager.core.verifier import GameScanReport

    manager = ModManager(db=repair_env["db"])
    try:
        repair_mock = MagicMock()
        repair_mock.repair_mod.return_value = True
        repair_mock.repair_mods_batch.return_value = ["m1"]
        manager.repair_service = repair_mock

        issues = [MagicMock()]
        assert manager.repair_mod(
            "test_game",
            "m1",
            title="Test Mod",
            file_name="mod.zip",
            issues=issues,
            expected_profile_id="prof_1",
            require_enabled=False,
        )
        repair_mock.repair_mod.assert_called_once_with(
            "test_game",
            mod_uid="m1",
            title="Test Mod",
            file_name="mod.zip",
            issues=issues,
            expected_profile_id="prof_1",
            require_enabled=False,
        )

        report = GameScanReport(game_name="test_game", profile_id="prof_1")
        assert manager.repair_mods_batch("test_game", ["m1"], report=report) == ["m1"]
        repair_mock.repair_mods_batch.assert_called_once_with(
            "test_game",
            mod_uids=["m1"],
            progress_callback=None,
            cancel_token=None,
            report=report,
        )
    finally:
        manager.close()
