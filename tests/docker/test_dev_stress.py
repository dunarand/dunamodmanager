"""Unit tests for Library Stress simulation harness (`dev_harness.stress_mods`).

Ensures high-volume synthetic mod generation, valid schema contracts,
ModItem compatibility, and non-blocking list virtualization readiness.
"""

from __future__ import annotations

from unittest.mock import MagicMock
from uuid import UUID

import pytest

from dunamodmanager.core.dev import dev_harness
from dunamodmanager.core.dev.fixtures import create_synthetic_mod_library
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.gui.models import ModItem


def test_dev_harness_stress_mods_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flag evaluation via environment variable and runtime overrides."""
    assert dev_harness.stress_mods == 0
    assert not dev_harness.is_active

    monkeypatch.setenv("DMM_DEV_STRESS_MODS", "250")
    assert dev_harness.stress_mods == 250
    assert dev_harness.is_active

    # Runtime override takes precedence
    dev_harness.set_override("stress_mods", 500)
    assert dev_harness.stress_mods == 500

    dev_harness.set_override("stress_mods", None)
    assert dev_harness.stress_mods == 250

    # Invalid string fallback to 0
    monkeypatch.setenv("DMM_DEV_STRESS_MODS", "invalid_number")
    assert dev_harness.stress_mods == 0


def test_create_synthetic_mod_library_contract() -> None:
    """Synthetic mod generator must produce schema-compliant, diversified mod dicts."""
    count = 60
    mods = create_synthetic_mod_library(count, game_id="test_game")
    assert len(mods) == count

    categories_seen = set()
    statuses_seen = set()
    outdated_count = 0
    tool_count = 0

    for i, mod in enumerate(mods, start=1):
        assert UUID(mod["mod_uid"])
        assert mod["title"].startswith(
            (
                "Enhanced",
                "Ultimate",
                "Immersive",
                "HD",
                "Realistic",
                "Advanced",
                "Custom",
                "Dynamic",
                "Minimalist",
                "Expanded",
            )
        )
        assert mod["title"].endswith(f"#{i}")
        assert isinstance(mod["author"], str) and mod["author"]
        assert isinstance(mod["category_id"], int) and mod["category_id"] > 0
        assert isinstance(mod["categories"], str) and mod["categories"]
        categories_seen.add(mod["categories"])

        assert isinstance(mod["active_status"], ModStatus)
        statuses_seen.add(mod["active_status"])

        assert isinstance(mod["files"], list) and len(mod["files"]) >= 1
        active_file = mod["files"][0]
        assert active_file["file_name"] == mod["active_file_name"]
        assert active_file["status"] == mod["active_status"]

        if mod["is_outdated"]:
            outdated_count += 1
            assert mod["update_file_id"]

        if mod["is_tool"]:
            tool_count += 1

    # Verify diversity across categories and statuses
    assert len(categories_seen) >= 4
    assert ModStatus.ENABLED in statuses_seen
    assert ModStatus.DISABLED in statuses_seen
    assert ModStatus.DOWNLOADED in statuses_seen
    assert outdated_count > 0
    assert tool_count > 0


def test_synthetic_mod_item_compatibility() -> None:
    """Synthetic mod dicts must instantiate GUI ModItem instances seamlessly."""
    mods = create_synthetic_mod_library(20, game_id="test_game")
    items = [ModItem(**m) for m in mods]

    assert len(items) == 20
    for idx, item in enumerate(items, start=1):
        assert item.mod_uid == mods[idx - 1]["mod_uid"]
        assert item.title.endswith(f"#{idx}")
        assert item.categories
        assert item.category_id > 0
        assert item.search_index
        assert item.status


def test_mod_manager_stress_mods_injection() -> None:
    """ModManager.get_local_mods must transparently inject synthetic mods when active."""
    from dunamodmanager.core.manager import ModManager

    mock_db = MagicMock()
    mock_scanner = MagicMock()
    mock_scanner.scan_local_mods.return_value = [
        {"mod_uid": "00000000-0000-4000-8000-000000000001", "title": "Real Installed Mod"}
    ]

    manager = object.__new__(ModManager)
    manager.local_mod_scanner = mock_scanner
    manager._db = mock_db

    # Default: stress_mods == 0 -> only real mods
    dev_harness.set_override("stress_mods", 0)
    res = manager.get_local_mods("test_game")
    assert len(res) == 1
    assert res[0]["mod_uid"] == "00000000-0000-4000-8000-000000000001"

    # Enabled: stress_mods == 10 -> real + 10 synthetic mods
    dev_harness.set_override("stress_mods", 10)
    res_stressed = manager.get_local_mods("test_game")
    assert len(res_stressed) == 11
    assert res_stressed[0]["mod_uid"] == "00000000-0000-4000-8000-000000000001"
    expected = create_synthetic_mod_library(10, game_id="test_game")
    assert res_stressed[1]["mod_uid"] == expected[0]["mod_uid"]
    assert res_stressed[10]["mod_uid"] == expected[9]["mod_uid"]

    # Targeted query with mod_uids
    res_targeted = manager.get_local_mods("test_game", mod_uids=[expected[4]["mod_uid"]])
    assert any(m["mod_uid"] == expected[4]["mod_uid"] for m in res_targeted)
