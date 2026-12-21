import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.core.models import ModSourceType, ProviderModReference
from dunamodmanager.core.parser import (
    extract_mod_info,
    get_game_domain,
    get_game_name,
)
from dunamodmanager.core.services.mod_metadata_sync import (
    _calculate_smart_update_cutoff,
    parse_and_fetch_mods,
)
from tests.nexus_payloads import nexus_file, nexus_files_snapshot, nexus_metadata

pytestmark = pytest.mark.usefixtures("test_plugin")


def _parent(db, raw):
    return db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, raw)
    ).mod_uid


def test_extract_mod_info_legacy():
    # Test old naming convention
    filename = "Sample Menu Mod-790-2-12-5-1749642728.zip"
    res = extract_mod_info(filename)
    assert res is not None
    assert res["provider_mod_id"] == "790"
    assert res["raw_version"] == "2.12.5"
    assert res["timestamp"] == 1749642728


def test_extract_mod_info_legacy_hyphenated_numbers():
    # Test file with numbers in the mod title (e.g. 02) before the real mod ID
    filename = "equipment-02-framework-10777-1-0-1700000000.zip"
    res = extract_mod_info(filename)
    assert res is not None
    assert res["name"] == "equipment-02-framework"
    assert res["provider_mod_id"] == "10777"
    assert res["raw_version"] == "1.0"
    assert res["timestamp"] == 1700000000

    # Test file with dependency versions in the title (e.g. for TET 1.31.0)
    filename2 = "Sample-Future-for-CET-1-31-0-16300-2-0-3-1725547466.zip"
    res2 = extract_mod_info(filename2)
    assert res2 is not None
    assert res2["name"] == "Sample-Future-for-CET-1-31-0"
    assert res2["provider_mod_id"] == "16300"
    assert res2["raw_version"] == "2.0.3"
    assert res2["timestamp"] == 1725547466


def test_extract_mod_info_legacy_date_version():
    # Test file with year in version string (Mod 14130 with version 2.12.2024.04.09)
    filename = "Some-Great-Mod-14130-2-12-2024-04-09-1712684000.zip"
    res = extract_mod_info(filename)
    assert res is not None
    assert res["name"] == "Some-Great-Mod"
    assert res["provider_mod_id"] == "14130"
    assert res["raw_version"] == "2.12.2024.04.09"
    assert res["timestamp"] == 1712684000

    # Test file with title containing year/game numbers
    filename_game = "Test-Game-02-Radio-Extender-1234-1-0-1700000000.zip"
    res_game = extract_mod_info(filename_game)
    assert res_game is not None
    assert res_game["name"] == "Test-Game-02-Radio-Extender"
    assert res_game["provider_mod_id"] == "1234"
    assert res_game["raw_version"] == "1.0"


def test_extract_mod_info_legacy_small_mod_id():
    # Test games with Mod ID < 100 where version has multiple numbers
    fn_silksong = "BepInEx-5.4.23.2_with_ConfigurationManager.zip-26-5-4-23-2-1757114398.zip"
    res = extract_mod_info(fn_silksong)
    assert res is not None
    assert res["name"] == "BepInEx-5.4.23.2_with_ConfigurationManager.zip"
    assert res["provider_mod_id"] == "26"
    assert res["raw_version"] == "5.4.23.2"
    assert res["timestamp"] == 1757114398

    # Simple mod with single-digit Mod ID
    fn_simple = "SimpleMod-7-1-0-1700000000.zip"
    res_simple = extract_mod_info(fn_simple)
    assert res_simple is not None
    assert res_simple["name"] == "SimpleMod"
    assert res_simple["provider_mod_id"] == "7"
    assert res_simple["raw_version"] == "1.0"
    assert res_simple["timestamp"] == 1700000000


def test_extract_mod_info_modern():
    # Test new naming convention with hash
    filename = "Accurate Speedometer 5387 2.0 2026-06-19T16-59Z Q6xF6lICy.zip"
    res = extract_mod_info(filename)
    assert res is not None
    assert res["provider_mod_id"] == "5387"
    assert res["raw_version"] == "2.0"
    assert res["timestamp"] == 1781888340


def test_extract_mod_info_invalid():
    assert extract_mod_info("random_file.txt") is None


def test_get_game_domain():
    assert get_game_domain("Test Game") == "test_game"
    assert get_game_domain("Unknown Game") == "unknowngame"
    assert get_game_domain("Other Game: Expanded") == "othergameexpanded"
    assert get_game_domain("Third Game") == "thirdgame"
    assert get_game_name("test_game") == "Test Game"


def test_parse_and_fetch_mods_smart_update_skips_old_mods(
    isolated_db,
    tmp_path: Path,
) -> None:
    """Smart update check skips cached mods older than the configured cutoff."""
    db = isolated_db
    dl_dir = tmp_path / "downloads" / "test_game"
    dl_dir.mkdir(parents=True)

    old_ts = int(time.time() - (3 * 365 * 86400))  # 3 years old
    new_ts = int(time.time() - (10 * 86400))  # 10 days old

    # Files on disk
    old_file = dl_dir / f"old_mod-100-1-0-{old_ts}.zip"
    new_file = dl_dir / f"new_mod-200-1-0-{new_ts}.zip"
    old_file.touch()
    new_file.touch()

    mock_config = MagicMock()
    mock_config.db_path = db.db_path
    mock_config.get_game_download_dir.return_value = dl_dir
    mock_config.smart_update_enabled = True
    mock_config.smart_update_value = 1
    mock_config.smart_update_unit = "years"

    # Seed DB with existing metadata
    db.save_mod_metadata(
        "test_game",
        _parent(db, "100"),
        {"name": "Old Mod", "category_id": 1, "version": "1.0"},
    )
    db.save_mod_files(
        "test_game",
        _parent(db, "100"),
        [
            {
                "file_id": "101",
                "name": "Old Mod",
                "version": "1.0",
                "uploaded_timestamp": old_ts,
            }
        ],
        [],
    )

    db.save_mod_metadata(
        "test_game",
        _parent(db, "200"),
        {"name": "New Mod", "category_id": 1, "version": "1.0"},
    )
    db.save_mod_files(
        "test_game",
        _parent(db, "200"),
        [
            {
                "file_id": "201",
                "name": "New Mod",
                "version": "1.0",
                "uploaded_timestamp": new_ts,
            }
        ],
        [],
    )

    mock_client = MagicMock()
    mock_client.get_mod.return_value = {
        "name": "Updated",
        "category_id": 1,
        "version": "2.0",
    }
    mock_client.get_mod_files.return_value = {"files": [], "file_updates": []}

    with (
        patch("dunamodmanager.core.services.mod_metadata_sync.config", mock_config),
        patch(
            "dunamodmanager.core.services.mod_metadata_sync.NexusAPIClient",
            return_value=mock_client,
        ),
    ):
        parse_and_fetch_mods("Test Game", force_fetch=True)

    # Mod 100 (3 yrs old) was skipped!
    # Mod 200 (10 days old) was fetched for files
    # (lazy metadata: get_mod skipped because metadata already exists)
    called_files_ids = [call.args[1] for call in mock_client.get_mod_files.call_args_list]
    assert "100" not in called_files_ids
    assert "200" in called_files_ids
    # get_mod was not called for Mod 200 because it already has valid metadata in DB
    called_mod_ids = [call.args[1] for call in mock_client.get_mod.call_args_list]
    assert "200" not in called_mod_ids


def test_version_comparison_edge_cases():
    from dunamodmanager.core.parser import is_version_strictly_newer, parse_version

    # 1. Street sense: 5.6.0 vs 5.2.1 (downgrade/older)
    assert not is_version_strictly_newer("5.2.1", "5.6.0")

    # 2. Vanguard auto: 20.7 vs 20.0
    assert not is_version_strictly_newer("20.0", "20.7")

    # 3. Axellysse virtual atelier: 11 vs 4
    assert not is_version_strictly_newer("4", "11")

    # 4. SDH0's vehicle resources: 1.0.9 vs 1.x
    assert not is_version_strictly_newer("1.x", "1.0.9")

    # 5. Beautiful IRIS III: 1.0 vs 1.0 (exact same)
    assert not is_version_strictly_newer("1.0", "1.0")

    # 6. Night City traffic overhaul: 2.32 vs 2.01
    assert not is_version_strictly_newer("2.01", "2.32")

    # 7. Subleader X Veegee: 1.01 vs 1.1 (1.1 > 1.01 in decimal/mod versioning)
    assert is_version_strictly_newer("1.1", "1.01")
    assert not is_version_strictly_newer("1.01", "1.1")

    # 8. Makeup Enhancer: 1 vs 1 (exact same integer version)
    assert not is_version_strictly_newer("1", "1")

    # 9. Kiroshi optics: 3.0.0 vs 3.0.1 (real upgrade)
    assert is_version_strictly_newer("3.0.1", "3.0.0")

    # 10. Native Interactions Framework: 1.05b vs 1.1.1
    assert is_version_strictly_newer("1.1.1", "1.05b")
    assert not is_version_strictly_newer("1.05b", "1.1.1")
    assert is_version_strictly_newer("1.05b", "1.0.5a")
    assert is_version_strictly_newer("1.0.5a", "1.0.5")

    # 11. Pre-releases & decimals: 0.01 vs 0.1, 1.0.0 vs 1.0.0-alpha
    assert is_version_strictly_newer("0.1", "0.01")
    assert not is_version_strictly_newer("0.01", "0.1")
    assert is_version_strictly_newer("1.0.0", "1.0.0-alpha")
    assert not is_version_strictly_newer("1.0.0-alpha", "1.0.0")

    # 12. Lizzie's Braindances (11077) and DigitalVixenCore (28390) edge cases
    assert is_version_strictly_newer("3.16", "3.15")
    assert not is_version_strictly_newer("3.15", "3.16")
    assert is_version_strictly_newer("3.16", "3.14-Math.PI")
    assert is_version_strictly_newer("4.8.11", "4.8.10")
    assert not is_version_strictly_newer("4.8.10", "4.8.11")
    assert is_version_strictly_newer("4.8.11", "4.8.7")

    # None and empty checks
    assert not is_version_strictly_newer(None, "1.0")
    assert not is_version_strictly_newer("1.0", None)
    assert parse_version(None) == ()


def test_parse_and_fetch_mods_progress_callback(tmp_path: Path):
    db_file = tmp_path / "test.sqlite"
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()

    # Create dummy archive
    (dl_dir / "TestMod-500-1-0-1700000000.zip").write_text("dummy")

    mock_config = MagicMock()
    mock_config.db_path = db_file
    mock_config.get_game_download_dir.return_value = dl_dir
    mock_config.smart_update_enabled = False
    mock_config.smart_update_skip_unstaged = False
    mock_config.smart_update_skip_older_versions = False

    mock_client = MagicMock()
    mock_client.get_game_info.return_value = {"categories": []}
    mock_client.get_mod.return_value = nexus_metadata(name="Test Mod 500", version="1.0")
    mock_client.get_mod_files.return_value = {"files": [], "file_updates": []}

    progress_reports: list[tuple[int, int, str]] = []

    def on_progress(cur: int, tot: int, name: str) -> None:
        progress_reports.append((cur, tot, name))

    with (
        patch("dunamodmanager.core.services.mod_metadata_sync.config", mock_config),
        patch(
            "dunamodmanager.core.services.mod_metadata_sync.NexusAPIClient",
            return_value=mock_client,
        ),
    ):
        outcomes = parse_and_fetch_mods(
            "Test Game", force_fetch=True, progress_callback=on_progress
        )

    assert set(outcomes.values()) == {"checked"}
    assert len(progress_reports) >= 2
    # First report indicates start
    assert progress_reports[0][0] == 0
    assert progress_reports[0][1] == 1
    # Last report indicates completion of item
    assert progress_reports[-1][0] == 1
    assert progress_reports[-1][1] == 1
    assert "Test Mod 500" in progress_reports[-1][2]


def test_parse_and_fetch_mods_does_not_override_user_adult_tag(isolated_db, tmp_path: Path):
    """Update check does not re-tag or clobber adult status on existing mods."""
    db_file = isolated_db.db_path
    db = isolated_db
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()

    (dl_dir / "AdultMod-600-1-0-1700000000.zip").write_text("dummy")

    mock_config = MagicMock()
    mock_config.db_path = db_file
    mock_config.get_game_download_dir.return_value = dl_dir
    mock_config.smart_update_enabled = False
    mock_config.smart_update_skip_unstaged = False
    mock_config.smart_update_skip_older_versions = False
    mock_config.auto_tag_adult_content = True

    # Existing mod in DB with metadata: user has deliberately NOT tagged it or set adult to 0
    db.save_mod_metadata(
        "test_game",
        _parent(db, "600"),
        {"name": "Adult Mod", "category_id": 1, "version": "1.0", "contains_adult_content": False},
    )
    db.save_mod_files("test_game", _parent(db, "600"), [{"file_id": 1, "name": "Adult Mod"}], [])

    mock_client = MagicMock()
    mock_client.get_mods_batch.return_value = []
    mock_client.get_mod.return_value = nexus_metadata(
        name="Adult Mod", version="1.0", contains_adult_content=True
    )
    mock_client.get_mod_files.return_value = nexus_files_snapshot(
        [{"file_id": 1, "name": "Adult Mod"}]
    )

    with (
        patch("dunamodmanager.core.services.mod_metadata_sync.config", mock_config),
        patch(
            "dunamodmanager.core.services.mod_metadata_sync.NexusAPIClient",
            return_value=mock_client,
        ),
    ):
        outcomes = parse_and_fetch_mods("Test Game", force_fetch=True)

    assert outcomes[_parent(db, "600")] == "checked"
    assert db.get_mod_metadata("test_game", _parent(db, "600"))["contains_adult_content"] == 0
    # Verify system_adult was NOT assigned to mod 600 during update check
    tags = db.get_tags_for_mod("test_game", _parent(db, "600"))
    assert not any(t["tag_id"] == "system_adult" for t in tags)


def test_parse_and_fetch_mods_refreshes_metadata_when_update_found(isolated_db, tmp_path: Path):
    """When a new file/update is discovered for an existing mod, its metadata is refreshed."""
    db_file = isolated_db.db_path
    db = isolated_db
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()

    (dl_dir / "UpdatedMod-700-1-0-1700000000.zip").write_text("dummy")

    mock_config = MagicMock()
    mock_config.db_path = db_file
    mock_config.get_game_download_dir.return_value = dl_dir
    mock_config.smart_update_enabled = False
    mock_config.smart_update_skip_unstaged = False
    mock_config.smart_update_skip_older_versions = False

    db.save_mod_metadata(
        "test_game",
        _parent(db, "700"),
        nexus_metadata(name="Mod 700", version="1.0", updated_timestamp=1000),
    )
    # Cached file has file_id 1
    db.save_mod_files(
        "test_game",
        _parent(db, "700"),
        [nexus_file(file_id=1, name="Mod 700 v1.0", uploaded_timestamp=1000)],
        [],
    )

    mock_client = MagicMock()
    mock_client.get_mods_batch.return_value = []
    # Upstream has a new file_id 2!
    mock_client.get_mod_files.return_value = nexus_files_snapshot(
        [
            {"file_id": 1, "name": "Mod 700 v1.0", "uploaded_timestamp": 1000},
            {"file_id": 2, "name": "Mod 700 v2.0", "uploaded_timestamp": 2000},
        ]
    )
    mock_client.get_mod.return_value = nexus_metadata(
        name="Mod 700", version="2.0", updated_timestamp=2000
    )

    with (
        patch("dunamodmanager.core.services.mod_metadata_sync.config", mock_config),
        patch(
            "dunamodmanager.core.services.mod_metadata_sync.NexusAPIClient",
            return_value=mock_client,
        ),
    ):
        parse_and_fetch_mods("Test Game", force_fetch=True)

    # get_mod WAS called because a new file (file_id 2) was discovered!
    called_mod_ids = [call.args[1] for call in mock_client.get_mod.call_args_list]
    assert "700" in called_mod_ids

    # And updated_timestamp in DB is now 2000
    meta = db.get_mod_metadata("test_game", _parent(db, "700"))
    assert meta is not None
    assert meta["updated_timestamp"] == 2000
    assert meta["version"] == "2.0"


def test_save_local_files_batch(isolated_db):
    db = isolated_db
    records = [
        ("test_game", _parent(db, "100"), "mod1-100-1-0.zip", "Downloaded"),
        ("test_game", _parent(db, "200"), "mod2-200-1-0.zip", "Downloaded"),
        ("test_game", _parent(db, "300"), "mod3-300-1-0.zip", "Downloaded"),
    ]
    db.save_local_files_batch(records)

    assert db.get_local_file_status("test_game", "mod1-100-1-0.zip") == "Downloaded"
    assert db.get_local_file_status("test_game", "mod2-200-1-0.zip") == "Downloaded"
    assert db.get_local_file_status("test_game", "mod3-300-1-0.zip") == "Downloaded"
    assert db.get_local_file_status("test_game", "nonexistent.zip") == "Downloaded"  # default


def test_calculate_smart_update_cutoff(monkeypatch: pytest.MonkeyPatch) -> None:
    from dunamodmanager.core.config import config

    # Disabled
    monkeypatch.setattr(config, "smart_update_enabled", False)
    assert _calculate_smart_update_cutoff() is None

    # Enabled with days
    monkeypatch.setattr(config, "smart_update_enabled", True)
    monkeypatch.setattr(config, "smart_update_value", 5)
    monkeypatch.setattr(config, "smart_update_unit", "days")
    cutoff = _calculate_smart_update_cutoff()
    assert cutoff is not None
    assert abs(cutoff - (time.time() - 5 * 86400)) < 2.0

    # Enabled with weeks
    monkeypatch.setattr(config, "smart_update_unit", "weeks")
    cutoff_weeks = _calculate_smart_update_cutoff()
    assert cutoff_weeks is not None
    assert abs(cutoff_weeks - (time.time() - 5 * 7 * 86400)) < 2.0

    # Enabled with months
    monkeypatch.setattr(config, "smart_update_unit", "months")
    cutoff_months = _calculate_smart_update_cutoff()
    assert cutoff_months is not None
    assert abs(cutoff_months - (time.time() - 5 * 30 * 86400)) < 2.0

    # Enabled with years
    monkeypatch.setattr(config, "smart_update_unit", "years")
    cutoff_years = _calculate_smart_update_cutoff()
    assert cutoff_years is not None
    assert abs(cutoff_years - (time.time() - 5 * 365 * 86400)) < 2.0

    # Unknown unit defaults to years multiplier
    monkeypatch.setattr(config, "smart_update_unit", "centuries")
    cutoff_default = _calculate_smart_update_cutoff()
    assert cutoff_default is not None
    assert abs(cutoff_default - (time.time() - 5 * 365 * 86400)) < 2.0

    # Non-positive value is clamped to at least 1
    monkeypatch.setattr(config, "smart_update_value", 0)
    monkeypatch.setattr(config, "smart_update_unit", "days")
    cutoff_zero = _calculate_smart_update_cutoff()
    assert cutoff_zero is not None
    assert abs(cutoff_zero - (time.time() - 1 * 86400)) < 2.0


def test_get_game_name_edge_cases() -> None:
    # Empty string or falsy
    assert get_game_name("") == ""

    # Non-string object returns as-is
    assert get_game_name(12345) == 12345  # type: ignore[arg-type]

    # Valid known plugin domain
    assert get_game_name("test_game") == "Test Game"

    # Unknown domain falls back to domain string
    assert get_game_name("unknown_game_domain_xyz") == "unknown_game_domain_xyz"


def test_extract_mod_info_edge_cases() -> None:
    # Empty string
    assert extract_mod_info("") is None

    # File without digits/separators or unparseable
    assert extract_mod_info("just_some_random_text.zip") is None
    assert extract_mod_info("mod-name-only.rar") is None
    assert extract_mod_info("README.txt") is None
