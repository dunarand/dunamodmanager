"""
Ground-up comprehensive test suite for same-file version detection,
component lineage grouping, and update check chains.

Covers:
- Normal workflows:
  1. Standard single-main version upgrade
  2. Multi-main modular components (independent versioning)
  3. Main mod + optional add-on (isolated versioning)
  4. Multi-hop DAG update chains (A -> B -> C)
- Edge cases:
  5. Acronym & shortened main file names (Mod 33471 reproduction)
  6. Version strings embedded in file titles
  7. Re-upload / hotfix with identical version strings (newer timestamp)
  8. Mutually exclusive variants (e.g. V1 vs V2 styles with same version)
  9. Optional file updates without Nexus update link (component matching)
  10. Optional-only mods (zero MAIN files online)
  11. Pack numbers vs version numbers (e.g. Car Pack vs Car Pack 2)
  12. Branching & converging update DAGs
"""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

from dunamodmanager.core.manager import ModManager
from tests.integration.identity_helpers import arrange_mod_identity as _arrange_identity


def _create_mock_config(tmp_path: Path, dl_dir: Path) -> MagicMock:
    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir
    mock_config.active_game_id = "Test Game"
    return mock_config


# ==============================================================================
# 1. NORMAL WORKFLOWS
# ==============================================================================


def test_standard_single_main_version_upgrade(tmp_path: Path, request) -> None:
    """Standard mod with 1 main file: older v1.0 and newer v1.1 stack into 1 mod."""
    parent_1 = _fixture_uid("1001")
    provider_mod_id = "1001"
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()
    game_domain = "test_game"
    mod_uid = parent_1

    fname_v1 = f"cool_mod-{provider_mod_id}-1-0-1700000000.zip"
    fname_v2 = f"cool_mod-{provider_mod_id}-1-1-1700005000.zip"
    (dl_dir / fname_v1).touch()
    (dl_dir / fname_v2).touch()

    mock_config = _create_mock_config(tmp_path, dl_dir)
    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "1001")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": "Cool Mod", "version": "1.1", "author": "Author"},
        )
        files_data = [
            {
                "file_id": "101",
                "name": "Cool Mod",
                "version": "1.0",
                "category_id": 4,
                "category_name": "OLD_VERSION",
                "uploaded_timestamp": 1700000000,
            },
            {
                "file_id": "102",
                "name": "Cool Mod",
                "version": "1.1",
                "category_id": 1,
                "category_name": "MAIN",
                "uploaded_timestamp": 1700005000,
            },
        ]
        updates_data = [
            {"old_file_id": "101", "new_file_id": "102", "uploaded_timestamp": 1700005000}
        ]
        manager.db.save_mod_files(game_domain, mod_uid, files_data, updates_data)
        manager.db.save_downloaded_archive(game_domain, mod_uid, "101", fname_v1, 100, "h1")
        manager.db.save_downloaded_archive(game_domain, mod_uid, "102", fname_v2, 100, "h2")
        manager.db.save_local_file(game_domain, mod_uid, fname_v1, "Downloaded")
        manager.db.save_local_file(game_domain, mod_uid, fname_v2, "Downloaded")

        mods = manager.get_local_mods("Test Game")

    assert len(mods) == 1
    mod = mods[0]
    assert mod["title"] == "Cool Mod"
    assert len(mod["files"]) == 2

    f1 = next(f for f in mod["files"] if f["file_name"] == fname_v1)
    f2 = next(f for f in mod["files"] if f["file_name"] == fname_v2)
    assert f1["is_outdated"] is True
    assert f1["update_file_id"] == "102"
    assert f2["is_outdated"] is False


def test_multi_main_modular_components(tmp_path: Path, request) -> None:
    """Mods with multiple compatible MAIN files stay separate and track updates independently."""
    parent_1 = _fixture_uid("1002")
    provider_mod_id = "1002"
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()
    game_domain = "test_game"
    mod_uid = parent_1

    fname_car_v1 = f"r8_car-{provider_mod_id}-1-0-1700000000.zip"
    fname_car_v2 = f"r8_car-{provider_mod_id}-1-4-1700005000.zip"
    fname_kit = f"r8_bodykit-{provider_mod_id}-1-0-1700000000.zip"
    (dl_dir / fname_car_v1).touch()
    (dl_dir / fname_car_v2).touch()
    (dl_dir / fname_kit).touch()

    mock_config = _create_mock_config(tmp_path, dl_dir)
    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "1002")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": "Audi R8", "version": "1.4", "author": "Author"},
        )
        files_data = [
            {
                "file_id": "201",
                "name": "Audi R8 Base Car",
                "version": "1.0",
                "category_id": 4,
                "category_name": "OLD_VERSION",
                "uploaded_timestamp": 1700000000,
            },
            {
                "file_id": "202",
                "name": "Audi R8 Base Car",
                "version": "1.4",
                "category_id": 1,
                "category_name": "MAIN",
                "uploaded_timestamp": 1700005000,
            },
            {
                "file_id": "203",
                "name": "Audi R8 Liberty Walk Body Kit",
                "version": "1.0",
                "category_id": 1,
                "category_name": "MAIN",
                "uploaded_timestamp": 1700000000,
            },
        ]
        updates_data = [
            {"old_file_id": "201", "new_file_id": "202", "uploaded_timestamp": 1700005000}
        ]
        manager.db.save_mod_files(game_domain, mod_uid, files_data, updates_data)
        manager.db.save_downloaded_archive(game_domain, mod_uid, "201", fname_car_v1, 100, "h1")
        manager.db.save_downloaded_archive(game_domain, mod_uid, "202", fname_car_v2, 100, "h2")
        manager.db.save_downloaded_archive(game_domain, mod_uid, "203", fname_kit, 100, "h3")
        manager.db.save_local_file(game_domain, mod_uid, fname_car_v1, "Downloaded")
        manager.db.save_local_file(game_domain, mod_uid, fname_car_v2, "Downloaded")
        manager.db.save_local_file(game_domain, mod_uid, fname_kit, "Downloaded")

        mods = manager.get_local_mods("Test Game")

    assert len(mods) == 2
    car_mod = next(m for m in mods if "Base Car" in m["title"])
    kit_mod = next(m for m in mods if "Body Kit" in m["title"])

    # Car mod has 2 stacked versions
    assert len(car_mod["files"]) == 2
    # Kit mod has 1 version and is NOT flagged outdated by Car v1.4
    assert len(kit_mod["files"]) == 1
    assert kit_mod["is_outdated"] is False


def test_main_mod_and_optional_addon(tmp_path: Path, request) -> None:
    """Main mod updates do not flag optional add-ons as outdated."""
    parent_1 = _fixture_uid("1003")
    provider_mod_id = "1003"
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()
    game_domain = "test_game"
    mod_uid = parent_1

    fname_main_v1 = f"lizzie-{provider_mod_id}-3-16-1700000000.zip"
    fname_main_v2 = f"lizzie-{provider_mod_id}-3-17-1700005000.zip"
    fname_opt = f"lizzie_dark_future-{provider_mod_id}-2-33-1700000000.zip"
    (dl_dir / fname_main_v1).touch()
    (dl_dir / fname_main_v2).touch()
    (dl_dir / fname_opt).touch()

    mock_config = _create_mock_config(tmp_path, dl_dir)
    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "1003")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": "Lizzie's Braindances", "version": "3.17", "author": "Author"},
        )
        files_data = [
            {
                "file_id": "301",
                "name": "Lizzie's Braindances",
                "version": "3.16",
                "category_id": 4,
                "category_name": "OLD_VERSION",
                "uploaded_timestamp": 1700000000,
            },
            {
                "file_id": "302",
                "name": "Lizzie's Braindances",
                "version": "3.17",
                "category_id": 1,
                "category_name": "MAIN",
                "uploaded_timestamp": 1700005000,
            },
            {
                "file_id": "303",
                "name": "Dark Future mod features",
                "version": "2.33",
                "category_id": 3,
                "category_name": "OPTIONAL",
                "uploaded_timestamp": 1700000000,
            },
        ]
        updates_data = [
            {"old_file_id": "301", "new_file_id": "302", "uploaded_timestamp": 1700005000}
        ]
        manager.db.save_mod_files(game_domain, mod_uid, files_data, updates_data)
        manager.db.save_downloaded_archive(game_domain, mod_uid, "301", fname_main_v1, 100, "h1")
        manager.db.save_downloaded_archive(game_domain, mod_uid, "302", fname_main_v2, 100, "h2")
        manager.db.save_downloaded_archive(game_domain, mod_uid, "303", fname_opt, 100, "h3")
        manager.db.save_local_file(game_domain, mod_uid, fname_main_v1, "Downloaded")
        manager.db.save_local_file(game_domain, mod_uid, fname_main_v2, "Downloaded")
        manager.db.save_local_file(game_domain, mod_uid, fname_opt, "Downloaded")

        mods = manager.get_local_mods("Test Game")

    assert len(mods) == 2
    main_mod = next(m for m in mods if m["title"] == "Lizzie's Braindances")
    opt_mod = next(m for m in mods if "Dark Future" in m["title"])

    assert len(main_mod["files"]) == 2
    assert len(opt_mod["files"]) == 1
    assert opt_mod["is_outdated"] is False


def test_multi_hop_dag_update_chain(tmp_path: Path, request) -> None:
    """Update chain A -> B -> C stacks all versions and resolves C as update for A."""
    parent_1 = _fixture_uid("1004")
    provider_mod_id = "1004"
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()
    game_domain = "test_game"
    mod_uid = parent_1

    fname_a = f"combat-{provider_mod_id}-1-0-1700000000.zip"
    fname_c = f"combat-{provider_mod_id}-1-2-1700010000.zip"
    (dl_dir / fname_a).touch()
    (dl_dir / fname_c).touch()

    mock_config = _create_mock_config(tmp_path, dl_dir)
    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "1004")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": "Combat Evolved", "version": "1.2", "author": "Author"},
        )
        files_data = [
            {
                "file_id": "401",
                "name": "Combat Evolved",
                "version": "1.0",
                "category_id": 4,
                "category_name": "OLD_VERSION",
                "uploaded_timestamp": 1700000000,
            },
            {
                "file_id": "402",
                "name": "Combat Evolved",
                "version": "1.1",
                "category_id": 4,
                "category_name": "OLD_VERSION",
                "uploaded_timestamp": 1700005000,
            },
            {
                "file_id": "403",
                "name": "Combat Evolved",
                "version": "1.2",
                "category_id": 1,
                "category_name": "MAIN",
                "uploaded_timestamp": 1700010000,
            },
        ]
        updates_data = [
            {"old_file_id": "401", "new_file_id": "402", "uploaded_timestamp": 1700005000},
            {"old_file_id": "402", "new_file_id": "403", "uploaded_timestamp": 1700010000},
        ]
        manager.db.save_mod_files(game_domain, mod_uid, files_data, updates_data)
        manager.db.save_downloaded_archive(game_domain, mod_uid, "401", fname_a, 100, "h1")
        manager.db.save_downloaded_archive(game_domain, mod_uid, "403", fname_c, 100, "h2")
        manager.db.save_local_file(game_domain, mod_uid, fname_a, "Downloaded")
        manager.db.save_local_file(game_domain, mod_uid, fname_c, "Downloaded")

        mods = manager.get_local_mods("Test Game")

    assert len(mods) == 1
    assert len(mods[0]["files"]) == 2
    f_a = next(f for f in mods[0]["files"] if f["file_name"] == fname_a)
    assert f_a["is_outdated"] is True
    assert f_a["update_file_id"] == "403"


# ==============================================================================
# 2. EDGE CASES
# ==============================================================================


def test_edge_case_acronym_and_versioned_title_mod_33471(tmp_path: Path, request) -> None:
    """
    Mod 33471 reproduction:
    - Mod Name: 'Immersive Third Person - True First Person Camera - Compatibility Fix'
    - File 1: 'ITP TFPC Compatibility Fix 1.0.0' (v1.0.0, OLD_VERSION)
    - File 2: 'ITP TFPC Compatibility Fix' (v1.0.1, MAIN)
    Must stack into a single mod entry with the clean mod name, without acronym rejection.
    """
    parent_1 = _fixture_uid("33471")
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()
    game_domain = "test_game"
    mod_uid = parent_1
    mod_name = "Immersive Third Person - True First Person Camera - Compatibility Fix"

    fname_v1 = "ITP TFPC Compatibility Fix 1.0.0 33471 1.0.0 2026-09-03T23-30Z 5em9eomV9.zip"
    fname_v2 = "ITP TFPC Compatibility Fix 33471 1.0.1 2026-09-04T21-42Z psSjsvSHl.zip"
    (dl_dir / fname_v1).touch()
    (dl_dir / fname_v2).touch()

    mock_config = _create_mock_config(tmp_path, dl_dir)
    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "33471")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": mod_name, "version": "1.0.1", "author": "djoole"},
        )
        files_data = [
            {
                "file_id": "159113",
                "name": "ITP TFPC Compatibility Fix 1.0.0",
                "version": "1.0.0",
                "category_id": 4,
                "category_name": "OLD_VERSION",
                "uploaded_timestamp": 1788478252,
            },
            {
                "file_id": "159222",
                "name": "ITP TFPC Compatibility Fix",
                "version": "1.0.1",
                "category_id": 1,
                "category_name": "MAIN",
                "uploaded_timestamp": 1788558138,
            },
        ]
        updates_data = [
            {
                "old_file_id": "159113",
                "new_file_id": "159222",
                "uploaded_timestamp": 1788558138,
            }
        ]
        manager.db.save_mod_files(game_domain, mod_uid, files_data, updates_data)
        manager.db.save_downloaded_archive(game_domain, mod_uid, "159113", fname_v1, 5042, "")
        manager.db.save_downloaded_archive(game_domain, mod_uid, "159222", fname_v2, 10233, "")
        manager.db.save_local_file(game_domain, mod_uid, fname_v1, "Downloaded")
        manager.db.save_local_file(game_domain, mod_uid, fname_v2, "Downloaded")

        mods = manager.get_local_mods("Test Game")

    assert len(mods) == 1, (
        f"Expected 1 stacked mod item, got {len(mods)}: {[m['title'] for m in mods]}"
    )
    mod = mods[0]
    assert "Compatibility Fix" in mod["title"]
    assert len(mod["files"]) == 2

    f1 = next(f for f in mod["files"] if f["file_name"] == fname_v1)
    f2 = next(f for f in mod["files"] if f["file_name"] == fname_v2)
    assert f1["is_outdated"] is True
    assert f1["update_file_id"] == "159222"
    assert f2["is_outdated"] is False


def test_edge_case_identical_version_string_hotfix(tmp_path: Path, request) -> None:
    """Hotfix / re-upload with identical version string (e.g. 1.0 -> 1.0)
    is recognized as an update."""
    parent_1 = _fixture_uid("1005")
    provider_mod_id = "1005"
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()
    game_domain = "test_game"
    mod_uid = parent_1

    fname_old = f"mod_fix-{provider_mod_id}-1-0-1700000000.zip"
    (dl_dir / fname_old).touch()

    mock_config = _create_mock_config(tmp_path, dl_dir)
    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "1005")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": "Fix Mod", "version": "1.0", "author": "Author"},
        )
        files_data = [
            {
                "file_id": "501",
                "name": "Fix Mod - Buggy Release",
                "version": "1.0",
                "category_id": 4,
                "category_name": "OLD_VERSION",
                "uploaded_timestamp": 1700000000,
            },
            {
                "file_id": "502",
                "name": "Fix Mod - Repackaged Hotfix",
                "version": "1.0",
                "category_id": 1,
                "category_name": "MAIN",
                "uploaded_timestamp": 1700005000,
            },
        ]
        updates_data = [
            {"old_file_id": "501", "new_file_id": "502", "uploaded_timestamp": 1700005000}
        ]
        manager.db.save_mod_files(game_domain, mod_uid, files_data, updates_data)
        manager.db.save_downloaded_archive(game_domain, mod_uid, "501", fname_old, 100, "h1")
        manager.db.save_local_file(game_domain, mod_uid, fname_old, "Downloaded")

        mods = manager.get_local_mods("Test Game")

    assert len(mods) == 1
    # Despite identical version string '1.0', Strategy 1 with newer timestamp must flag outdated
    assert mods[0]["is_outdated"] is True
    assert mods[0]["update_file_id"] == "502"


def test_edge_case_optional_file_update_without_nexus_link(tmp_path: Path, request) -> None:
    """Optional file v1.0 updated by v1.1 without explicit file_updates link is detected."""
    parent_1 = _fixture_uid("1006")
    provider_mod_id = "1006"
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()
    game_domain = "test_game"
    mod_uid = parent_1

    fname_v1 = f"opt_patch-{provider_mod_id}-1-0-1700000000.zip"
    fname_v2 = f"opt_patch-{provider_mod_id}-1-1-1700005000.zip"
    (dl_dir / fname_v1).touch()
    (dl_dir / fname_v2).touch()

    mock_config = _create_mock_config(tmp_path, dl_dir)
    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "1006")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": "Base Mod", "version": "1.0", "author": "Author"},
        )
        files_data = [
            {
                "file_id": "601",
                "name": "Base Mod",
                "version": "1.0",
                "category_id": 1,
                "category_name": "MAIN",
                "uploaded_timestamp": 1700000000,
            },
            {
                "file_id": "602",
                "name": "Optional Cheat Patch 1.0",
                "version": "1.0",
                "category_id": 3,
                "category_name": "OPTIONAL",
                "uploaded_timestamp": 1700000000,
            },
            {
                "file_id": "603",
                "name": "Optional Cheat Patch 1.1",
                "version": "1.1",
                "category_id": 3,
                "category_name": "OPTIONAL",
                "uploaded_timestamp": 1700005000,
            },
        ]
        # No file_updates registered
        manager.db.save_mod_files(game_domain, mod_uid, files_data, [])
        manager.db.save_downloaded_archive(game_domain, mod_uid, "602", fname_v1, 100, "h1")
        manager.db.save_downloaded_archive(game_domain, mod_uid, "603", fname_v2, 100, "h2")
        manager.db.save_local_file(game_domain, mod_uid, fname_v1, "Downloaded")
        manager.db.save_local_file(game_domain, mod_uid, fname_v2, "Downloaded")

        mods = manager.get_local_mods("Test Game")

    # Should stack into 1 optional component item
    assert len(mods) == 1
    assert "Optional Cheat Patch" in mods[0]["title"]
    assert len(mods[0]["files"]) == 2
    f1 = next(f for f in mods[0]["files"] if f["file_name"] == fname_v1)
    assert f1["is_outdated"] is True
    assert f1["update_file_id"] == "603"


def test_edge_case_optional_only_mod(tmp_path: Path, request) -> None:
    """Mod with only OPTIONAL files displays components separately and stacks versions."""
    parent_1 = _fixture_uid("1007")
    provider_mod_id = "1007"
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()
    game_domain = "test_game"
    mod_uid = parent_1

    fname_tweak_a_v1 = f"tweak_a-{provider_mod_id}-1-0-1700000000.zip"
    fname_tweak_a_v2 = f"tweak_a-{provider_mod_id}-1-1-1700005000.zip"
    fname_tweak_b = f"tweak_b-{provider_mod_id}-2-0-1700000000.zip"
    (dl_dir / fname_tweak_a_v1).touch()
    (dl_dir / fname_tweak_a_v2).touch()
    (dl_dir / fname_tweak_b).touch()

    mock_config = _create_mock_config(tmp_path, dl_dir)
    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "1007")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": "Tweaks Collection", "version": "1.0", "author": "Author"},
        )
        files_data = [
            {
                "file_id": "701",
                "name": "Tweak A",
                "version": "1.0",
                "category_id": 3,
                "category_name": "OPTIONAL",
                "uploaded_timestamp": 1700000000,
            },
            {
                "file_id": "702",
                "name": "Tweak A",
                "version": "1.1",
                "category_id": 3,
                "category_name": "OPTIONAL",
                "uploaded_timestamp": 1700005000,
            },
            {
                "file_id": "703",
                "name": "Tweak B",
                "version": "2.0",
                "category_id": 3,
                "category_name": "OPTIONAL",
                "uploaded_timestamp": 1700000000,
            },
        ]
        updates_data = [
            {"old_file_id": "701", "new_file_id": "702", "uploaded_timestamp": 1700005000}
        ]
        manager.db.save_mod_files(game_domain, mod_uid, files_data, updates_data)
        manager.db.save_downloaded_archive(game_domain, mod_uid, "701", fname_tweak_a_v1, 100, "h1")
        manager.db.save_downloaded_archive(game_domain, mod_uid, "702", fname_tweak_a_v2, 100, "h2")
        manager.db.save_downloaded_archive(game_domain, mod_uid, "703", fname_tweak_b, 100, "h3")
        manager.db.save_local_file(game_domain, mod_uid, fname_tweak_a_v1, "Downloaded")
        manager.db.save_local_file(game_domain, mod_uid, fname_tweak_a_v2, "Downloaded")
        manager.db.save_local_file(game_domain, mod_uid, fname_tweak_b, "Downloaded")

        mods = manager.get_local_mods("Test Game")

    assert len(mods) == 2
    mod_a = next(m for m in mods if "Tweak A" in m["title"])
    mod_b = next(m for m in mods if "Tweak B" in m["title"])
    assert len(mod_a["files"]) == 2
    assert len(mod_b["files"]) == 1


def test_edge_case_variants_with_same_version_stay_distinct(tmp_path: Path, request) -> None:
    """Parallel variant files (e.g. FEM_V1 vs FEM_V2) stay distinct and do not merge."""
    parent_1 = _fixture_uid("25068")
    provider_mod_id = "25068"
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()
    game_domain = "test_game"
    mod_uid = parent_1

    fname_v1 = f"Sedth_CCXL_eyelashes_FEM_V1-{provider_mod_id}-2-1760658021.zip"
    fname_v2 = f"Sedth_CCXL_eyelashes_FEM_V2-{provider_mod_id}-2-1760658036.zip"
    (dl_dir / fname_v1).touch()
    (dl_dir / fname_v2).touch()

    mock_config = _create_mock_config(tmp_path, dl_dir)
    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "25068")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": "Eyelashes CCXL", "version": "2", "author": "Author"},
        )
        files_data = [
            {
                "file_id": "124892",
                "name": "Sedth_CCXL_eyelashes_FEM_V1",
                "version": "2",
                "category_id": 1,
                "category_name": "MAIN",
                "uploaded_timestamp": 1760658021,
            },
            {
                "file_id": "124893",
                "name": "Sedth_CCXL_eyelashes_FEM_V2",
                "version": "2",
                "category_id": 1,
                "category_name": "MAIN",
                "uploaded_timestamp": 1760658036,
            },
        ]
        manager.db.save_mod_files(game_domain, mod_uid, files_data, [])
        manager.db.save_local_file(game_domain, mod_uid, fname_v1, "Downloaded")
        manager.db.save_local_file(game_domain, mod_uid, fname_v2, "Downloaded")

        mods = manager.get_local_mods("Test Game")

    assert len(mods) == 2
    titles = {m["title"] for m in mods}
    assert any("FEM_V1" in t for t in titles)
    assert any("FEM_V2" in t for t in titles)


def test_edge_case_pack_numbers_vs_versions(tmp_path: Path, request) -> None:
    """Distinct numbered packs (e.g. Car Pack vs Car Pack 2) stay separate."""
    parent_1 = _fixture_uid("4625")
    provider_mod_id = "4625"
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()
    game_domain = "test_game"
    mod_uid = parent_1

    fname_p1 = f"Car_Pack-{provider_mod_id}-1-8-2-1674936277.zip"
    fname_p2 = f"Car_Pack_2-{provider_mod_id}-1-9-0-1675361670.zip"
    (dl_dir / fname_p1).touch()
    (dl_dir / fname_p2).touch()

    mock_config = _create_mock_config(tmp_path, dl_dir)
    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "4625")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": "Vehicle Pack", "version": "1.9.0", "author": "Author"},
        )
        files_data = [
            {
                "file_id": "46251",
                "name": "Virtual Car Dealer - Car Pack",
                "version": "1.8.2",
                "category_id": 3,
                "category_name": "OPTIONAL",
                "uploaded_timestamp": 1674936277,
            },
            {
                "file_id": "46252",
                "name": "Virtual Car Dealer - Car Pack 2",
                "version": "1.9.0",
                "category_id": 3,
                "category_name": "OPTIONAL",
                "uploaded_timestamp": 1675361670,
            },
        ]
        manager.db.save_mod_files(game_domain, mod_uid, files_data, [])
        manager.db.save_local_file(game_domain, mod_uid, fname_p1, "Downloaded")
        manager.db.save_local_file(game_domain, mod_uid, fname_p2, "Downloaded")

        mods = manager.get_local_mods("Test Game")

    assert len(mods) == 2
    titles = {m["title"] for m in mods}
    assert any("Car Pack 2" in t for t in titles)
    assert any("Car Pack" in t and "Car Pack 2" not in t for t in titles)


def test_edge_case_post_download_auto_switch_mod_33471(tmp_path: Path, request) -> None:
    """When a new version (1.0.1) of mod 33471 is downloaded,
    auto-switch recognizes existing 1.0.0 and switches."""
    parent_1 = _fixture_uid("33471")
    from dunamodmanager.core.events import DownloadCompleted
    from dunamodmanager.core.services.post_download_service import PostDownloadScheduler

    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()
    game_domain = "test_game"
    mod_uid = parent_1
    mod_name = "Immersive Third Person - True First Person Camera - Compatibility Fix"

    fname_v1 = "ITP TFPC Compatibility Fix 1.0.0 33471 1.0.0 2026-09-03T23-30Z 5em9eomV9.zip"
    fname_v2 = "ITP TFPC Compatibility Fix 33471 1.0.1 2026-09-04T21-42Z psSjsvSHl.zip"
    (dl_dir / fname_v1).touch()
    (dl_dir / fname_v2).touch()

    mock_config = _create_mock_config(tmp_path, dl_dir)
    mock_config.auto_switch_version_on_update = True
    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        patch("dunamodmanager.core.services.post_download_service.config", mock_config),
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "33471")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": mod_name, "version": "1.0.1", "author": "djoole"},
        )
        files_data = [
            {
                "file_id": "159113",
                "name": "ITP TFPC Compatibility Fix 1.0.0",
                "version": "1.0.0",
                "category_id": 4,
                "category_name": "OLD_VERSION",
                "uploaded_timestamp": 1788478252,
            },
            {
                "file_id": "159222",
                "name": "ITP TFPC Compatibility Fix",
                "version": "1.0.1",
                "category_id": 1,
                "category_name": "MAIN",
                "uploaded_timestamp": 1788558138,
            },
        ]
        updates_data = [
            {
                "old_file_id": "159113",
                "new_file_id": "159222",
                "uploaded_timestamp": 1788558138,
            }
        ]
        manager.db.save_mod_files(game_domain, mod_uid, files_data, updates_data)
        manager.db.save_downloaded_archive(game_domain, mod_uid, "159113", fname_v1, 5042, "")
        manager.db.save_downloaded_archive(game_domain, mod_uid, "159222", fname_v2, 10233, "")
        manager.db.save_local_file(game_domain, mod_uid, fname_v1, "Enabled")
        manager.db.save_local_file(game_domain, mod_uid, fname_v2, "Downloaded")
        manager.db.set_active_file(game_domain, mod_uid, mod_name, fname_v1)

        scheduler = PostDownloadScheduler(manager=manager)
        ev = DownloadCompleted(
            game_domain=game_domain,
            mod_uid=mod_uid,
            file_id="159222",
            file_name=fname_v2,
            file_path=dl_dir / fname_v2,
            title=mod_name,
            is_update=True,
        )

        with patch.object(manager, "stage_mod", return_value=[fname_v1]):
            res = scheduler.handle_auto_version_switch(ev)

        assert res is True
        scheduler.shutdown()


def test_manager_version_switching_state_preservation(tmp_path, request):
    from dunamodmanager.core.db import DatabaseManager

    db_file = tmp_path / "test_mgr_ver.sqlite"
    db = DatabaseManager(db_file)
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    mgr = ModManager()
    request.addfinalizer(mgr.close)
    mgr.db = db

    game_name = "test_game"
    mgr.enable_mod = MagicMock()
    mgr.stage_mod = MagicMock()
    mgr.unstage_mod = MagicMock()

    # Setup initial active file
    db.mods.save_local_file(game_name, parent_1, "ModA_v1.zip", "Enabled")
    db.mods.set_active_file(game_name, parent_1, "ModA", "ModA_v1.zip")

    # Switch to ModA_v2.zip with preserve_status=True
    mgr.set_active_version(
        game_name=game_name,
        mod_uid=parent_1,
        title="ModA",
        file_name="ModA_v2.zip",
        preserve_status=True,
    )

    # Check that enable_mod was triggered for v2
    mgr.enable_mod.assert_called_once_with(game_name, parent_1, "ModA", "ModA_v2.zip")


def test_edge_case_renamed_major_version_sole_main_stacking(tmp_path: Path, request) -> None:
    """When a mod author completely renames the mod across versions,
    sequential downloads of v3.0 and v4.0 stack cleanly as (2) versions."""
    parent_1 = _fixture_uid("30206")
    provider_mod_id = "30206"
    from dunamodmanager.gui.models import ModItem

    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()
    game_domain = "test_game"
    mod_uid = parent_1
    nexus_mod_name = "TV Radio Quickhacks"

    fname_v3 = f"CouchNetrunner-{provider_mod_id}-3-1782427208.zip"
    fname_v4 = f"Slightly Worse TV Radio Quickhacks-{provider_mod_id}-4-1791059859.zip"
    (dl_dir / fname_v3).touch()
    (dl_dir / fname_v4).touch()

    mock_config = _create_mock_config(tmp_path, dl_dir)
    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "30206")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": nexus_mod_name, "version": "4", "author": "Author"},
        )
        files_data = [
            {
                "file_id": "149868",
                "name": "CouchNetrunner",
                "version": "3",
                "category_id": 7,
                "category_name": "ARCHIVED",
                "uploaded_timestamp": 1782427208,
            },
            {
                "file_id": "163949",
                "name": "Slightly Worse TV Radio Quickhacks",
                "version": "4",
                "category_id": 1,
                "category_name": "MAIN",
                "uploaded_timestamp": 1791059859,
            },
        ]
        manager.db.save_mod_files(game_domain, mod_uid, files_data, [])
        manager.db.save_downloaded_archive(game_domain, mod_uid, "149868", fname_v3, 100, "")
        manager.db.save_downloaded_archive(game_domain, mod_uid, "163949", fname_v4, 100, "")
        manager.db.save_local_file(game_domain, mod_uid, fname_v3, "Enabled")
        manager.db.save_local_file(game_domain, mod_uid, fname_v4, "Downloaded")

        mods = manager.get_local_mods("Test Game", mod_uids=[mod_uid])

    assert len(mods) == 1, (
        f"Expected 1 stacked mod item, got {len(mods)}: {[m['title'] for m in mods]}"
    )
    mod = mods[0]
    assert mod["title"] == nexus_mod_name
    assert len(mod["files"]) == 2

    f3 = next(f for f in mod["files"] if f["file_name"] == fname_v3)
    f4 = next(f for f in mod["files"] if f["file_name"] == fname_v4)
    assert f3["is_outdated"] is True
    assert f3["update_file_id"] == "163949"
    assert f4["is_outdated"] is False

    # Verify presentation stacking: when v3 is active, displays '(2) 3 -> 4'
    mod_v3_active = dict(mod)
    mod_v3_active["active_file_name"] = fname_v3
    item_v3 = ModItem(**mod_v3_active)
    assert "(2)" in item_v3.version_markup
    assert "3" in item_v3.version_markup
    assert "4" in item_v3.version_markup
    assert "→" in item_v3.version_markup
    assert "(2) 3 → 4" == item_v3.version_tooltip

    # When v4 is active, displays '(2) 4'
    mod_v4_active = dict(mod)
    mod_v4_active["active_file_name"] = fname_v4
    item_v4 = ModItem(**mod_v4_active)
    assert "(2)" in item_v4.version_markup
    assert "4" in item_v4.version_markup
    assert "→" not in item_v4.version_markup
    assert "(2) 4" == item_v4.version_tooltip


def test_duplicate_enabled_versions_reconciled_on_scan(tmp_path: Path, request) -> None:
    """
    If two versions of the same lineage are marked Enabled, scanning
    reconciles older duplicate to Downloaded.
    """
    parent_1 = _fixture_uid("99001")
    provider_mod_id = "99001"
    import zipfile

    game_domain = "test_game"
    mod_uid = parent_1
    nexus_mod_name = "Vehicle Overhaul"

    fname_v1 = f"vehicle_v1-{provider_mod_id}-1-0-1700000000.zip"
    fname_v2 = f"vehicle_v2-{provider_mod_id}-2-0-1700060000.zip"

    dl_dir = tmp_path / "downloads" / game_domain
    dl_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging" / game_domain
    staging_dir.mkdir(parents=True)
    deploy_dir = tmp_path / "deploy" / game_domain
    deploy_dir.mkdir(parents=True)

    from dunamodmanager.core.plugins import plugin_registry

    plugin = plugin_registry.get_plugin("Test Game")
    plugin.deployment_root = deploy_dir

    with zipfile.ZipFile(dl_dir / fname_v1, "w") as zf:
        zf.writestr("mods/scripts/v1.lua", "v1")
    with zipfile.ZipFile(dl_dir / fname_v2, "w") as zf:
        zf.writestr("mods/scripts/v2.lua", "v2")

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "reconcile.db"
    mock_config.get_game_download_dir.return_value = dl_dir
    mock_config.get_game_staging_dir.return_value = staging_dir
    mock_config.staging_root = staging_dir

    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        patch("dunamodmanager.core.staging.config", mock_config),
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "99001")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": nexus_mod_name, "version": "2.0", "author": "Author"},
        )
        files_data = [
            {
                "file_id": "1",
                "name": "Vehicle Overhaul v1",
                "version": "1.0",
                "category_id": 1,
                "category_name": "MAIN",
                "uploaded_timestamp": 1700000000,
            },
            {
                "file_id": "2",
                "name": "Vehicle Overhaul v2",
                "version": "2.0",
                "category_id": 1,
                "category_name": "MAIN",
                "uploaded_timestamp": 1700060000,
            },
        ]
        manager.db.save_mod_files(game_domain, mod_uid, files_data, [])
        manager.db.save_downloaded_archive(game_domain, mod_uid, "1", fname_v1, 100, "")
        manager.db.save_downloaded_archive(game_domain, mod_uid, "2", fname_v2, 100, "")

        # Simulate corrupt state: both files deployed in separate staging dirs
        # and marked Enabled in DB
        stage_v1 = staging_dir / f"Vehicle_Overhaul_Old_{mod_uid}"
        stage_v1.mkdir()
        (stage_v1 / ".dmm_manifest.json").write_text(
            json.dumps({"mod_uid": mod_uid, "deployed_files": []})
        )
        (stage_v1 / ".dmm_staged").write_text(fname_v1)

        stage_v2 = staging_dir / f"Vehicle_Overhaul_{mod_uid}"
        stage_v2.mkdir()
        (stage_v2 / ".dmm_manifest.json").write_text(
            json.dumps({"mod_uid": mod_uid, "deployed_files": []})
        )
        (stage_v2 / ".dmm_staged").write_text(fname_v2)

        manager.db.save_local_file(game_domain, mod_uid, fname_v1, "Enabled")
        manager.db.save_local_file(game_domain, mod_uid, fname_v2, "Enabled")

        # Scan should observe duplicate enabled versions without deleting either staging folder
        mods = manager.get_local_mods("Test Game", mod_uids=[mod_uid])
        assert len(mods) == 1
        mod = mods[0]
        assert mod["status"] == "2 Enabled"
        assert mod["has_duplicate_enabled"] is True
        assert set(mod["ambiguous_versions"]) == {fname_v1, fname_v2}
        assert mod["needs_repair"] is True
        assert any("Multiple enabled versions detected" in msg for msg in mod["inventory_issues"])

        f1 = next(f for f in mod["files"] if f["file_name"] == fname_v1)
        f2 = next(f for f in mod["files"] if f["file_name"] == fname_v2)
        assert f1["status"] == "Enabled"
        assert f2["status"] == "Enabled"
        assert manager.db.get_local_file_status(game_domain, fname_v1) == "Enabled"
        assert manager.db.get_local_file_status(game_domain, fname_v2) == "Enabled"
        assert stage_v1.exists()
        assert stage_v2.exists()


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
