"""Unit tests for File Conflict Topology simulation harness (`dev_harness.fake_conflicts`).

Ensures synthetic physical collisions, intra-mod variants, load-order collisions,
and conflict resolution DAG compatibility.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock
from uuid import UUID

import pytest

from dunamodmanager.core.dev import dev_harness
from dunamodmanager.core.dev.fixtures import (
    create_synthetic_conflict_mods,
    create_synthetic_conflict_report,
    create_synthetic_staged_conflicts,
)
from dunamodmanager.core.models.mod_component import ModComponent
from dunamodmanager.core.plugins.models import DeploymentManifest
from dunamodmanager.core.services.conflict_service import (
    CollisionType,
    ConflictService,
    DeploymentHealthReport,
)


def test_dev_harness_fake_conflicts_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flag evaluation via environment variable and runtime overrides."""
    assert not dev_harness.fake_conflicts
    assert not dev_harness.is_active

    monkeypatch.setenv("DMM_DEV_FAKE_CONFLICTS", "1")
    assert dev_harness.fake_conflicts
    assert dev_harness.is_active

    dev_harness.set_override("fake_conflicts", False)
    assert not dev_harness.fake_conflicts

    dev_harness.set_override("fake_conflicts", True)
    assert dev_harness.fake_conflicts


def test_create_synthetic_conflict_mods() -> None:
    """Synthetic conflict mods must represent both colliding mods and variant mods."""
    mods = create_synthetic_conflict_mods("test_game")
    assert len(mods) == 3

    mod_uids = {m["mod_uid"] for m in mods}
    assert len(mod_uids) == 3
    assert all(UUID(uid) for uid in mod_uids)

    for m in mods:
        assert m["active_file_name"]
        assert len(m["files"]) >= 1


def test_create_synthetic_conflict_report_unresolved() -> None:
    """Synthetic conflict report must partition physical, variant, and order collisions."""
    report = create_synthetic_conflict_report("test_game", "default")
    assert isinstance(report, DeploymentHealthReport)
    assert not report.is_healthy
    assert len(report.physical_collisions) == 1
    assert len(report.variant_collisions) == 1
    assert len(report.order_collisions) == 1

    phys = report.physical_collisions[0]
    assert phys.collision_type == CollisionType.PHYSICAL
    assert phys.rel_path == "engine/config/graphics_override.ini"
    mods = create_synthetic_conflict_mods("test_game")
    assert set(phys.competing_selectors) == {mods[0]["mod_uid"], mods[1]["mod_uid"]}
    assert phys.winning_selector is None
    assert not phys.is_resolved

    var = report.variant_collisions[0]
    assert var.collision_type == CollisionType.VARIANT
    assert {ModComponent.from_key(key).mod_uid for key in var.competing_selectors} == {
        mods[2]["mod_uid"]
    }
    assert {ModComponent.from_key(key).source_folder for key in var.competing_selectors} == {
        "4k_pack",
        "2k_pack",
    }
    assert not var.is_resolved

    order = report.order_collisions[0]
    assert order.collision_type == CollisionType.LOAD_ORDER
    assert order.winning_selector in order.competing_selectors
    assert order.is_resolved


def test_synthetic_conflict_report_resolved_winner() -> None:
    """When conflict_service provides dominance resolution, winning mod is reflected."""
    mock_service = MagicMock()
    mock_service.resolve_winner.side_effect = lambda candidates, _g, _p: candidates[0]

    report = create_synthetic_conflict_report("test_game", "default", conflict_service=mock_service)
    phys = report.physical_collisions[0]
    assert phys.winning_selector == phys.competing_selectors[0]
    assert phys.is_resolved

    var = report.variant_collisions[0]
    assert var.winning_selector == var.competing_selectors[0]
    assert var.is_resolved


def test_conflict_service_scan_integration() -> None:
    """ConflictService.scan_for_collisions must inject synthetic collisions when active."""
    mock_db = MagicMock()
    mock_db.profiles.ensure_default_profile.return_value = {"profile_id": "prof_1"}
    mock_db.overwrites.get_dominant_mod.return_value = None

    service = ConflictService(mock_db)
    service._get_active_mods = MagicMock(return_value=[])  # type: ignore[assignment]

    # Inactive: clean report
    dev_harness.set_override("fake_conflicts", False)
    clean_report = service.scan_for_collisions("test_game")
    assert len(clean_report.physical_collisions) == 0
    assert len(clean_report.variant_collisions) == 0
    assert clean_report.is_healthy

    # Active: synthetic collisions injected
    dev_harness.set_override("fake_conflicts", True)
    fake_report = service.scan_for_collisions("test_game")
    assert len(fake_report.physical_collisions) == 1
    assert len(fake_report.variant_collisions) == 1
    assert len(fake_report.order_collisions) == 1
    assert not fake_report.is_healthy


def test_create_synthetic_staged_conflicts(tmp_path: Path) -> None:
    """Physical staged conflict directories must contain valid manifests and overlapping files."""
    staged_dirs = create_synthetic_staged_conflicts(tmp_path, game_domain="test_game")
    assert len(staged_dirs) == 2

    mod_a_dir, mod_b_dir = staged_dirs
    assert (mod_a_dir / "engine" / "config" / "graphics_override.ini").is_file()
    assert (mod_b_dir / "engine" / "config" / "graphics_override.ini").is_file()

    # Verify manifests parse cleanly
    manifest_a = DeploymentManifest.from_json(
        (mod_a_dir / ".dmm_manifest.json").read_text(encoding="utf-8")
    )
    manifest_b = DeploymentManifest.from_json(
        (mod_b_dir / ".dmm_manifest.json").read_text(encoding="utf-8")
    )

    mods = create_synthetic_conflict_mods("test_game")
    assert manifest_a.mod_uid == mods[0]["mod_uid"]
    assert manifest_b.mod_uid == mods[1]["mod_uid"]
    assert manifest_a.deployed_files[0].rel_path == "engine/config/graphics_override.ini"
    assert manifest_b.deployed_files[0].rel_path == "engine/config/graphics_override.ini"
