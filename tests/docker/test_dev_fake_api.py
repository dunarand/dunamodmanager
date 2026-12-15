"""Unit tests for the synthetic Nexus Mods API simulation harness."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from dunamodmanager.core.api.client import NexusAPIClient
from dunamodmanager.core.api.transport import RateLimitError
from dunamodmanager.core.dev import dev_harness
from dunamodmanager.core.dev.catalog import (
    get_scenario_state,
    load_scenario_catalog,
    set_scenario_state,
)
from dunamodmanager.core.dev.fake_api import FakeNexusClient


@pytest.fixture(autouse=True)
def clean_dev_api_harness(monkeypatch: pytest.MonkeyPatch):
    """Ensure clean dev harness and environment for each test."""
    monkeypatch.delenv("DMM_DEV_FAKE_API", raising=False)
    dev_harness.reset()
    yield
    dev_harness.reset()


def test_fake_nexus_client_standalone() -> None:
    """Verify FakeNexusClient returns expected synthetic data across all endpoints."""
    fake = FakeNexusClient()

    # User / Auth
    user_info = fake.validate_user()
    assert user_info["name"] == "SimulatedDeveloper"
    assert user_info["is_premium"] is False
    assert fake.get_account_info() == user_info

    limits = fake.check_api_limits()
    assert limits["daily_remaining"] == 2500
    assert limits["hourly_remaining"] == 100

    # Game info
    game_info = fake.get_game_info("test_game")
    assert game_info["id"] == 1001
    assert len(game_info["categories"]) >= 4

    # Mod details & files
    mod_details = fake.get_mod("test_game", "123")
    assert mod_details["mod_id"] == 123
    assert "Simulated Mod 123" in mod_details["name"]
    assert mod_details["status"] == "published"

    files_info = fake.get_mod_files("test_game", "123")
    assert len(files_info["files"]) >= 2
    assert files_info["files"][0]["category_name"] == "MAIN"

    # Download link
    links = fake.get_download_link("test_game", "123", "10001")
    assert len(links) == 1
    assert "https://" in links[0]["URI"]

    # Batch mods
    batch = fake.get_mods_batch("test_game", ["101", "102"])
    assert len(batch) == 2
    assert batch[0]["mod_id"] == 101

    # Endorse & Track
    fake.endorse_mod("test_game", "123", "1.2.0")
    assert fake.get_user_endorsements() == [{"mod_id": 123, "version": "1.2.0"}]
    fake.abstain_mod("test_game", "123")
    assert fake.get_user_endorsements() == []

    fake.track_mod("test_game", "123")
    assert fake.get_tracked_mods() == [{"mod_id": 123, "domain_name": "test_game"}]
    fake.untrack_mod("test_game", "123")
    assert fake.get_tracked_mods() == []


def test_fake_nexus_client_error_simulation() -> None:
    """Verify FakeNexusClient simulates network failures and rate limits."""
    fake = FakeNexusClient()

    # Rate limit simulation
    fake.simulate_rate_limit = True
    with pytest.raises(RateLimitError):
        fake.get_mod("test_game", "999")
    fake.simulate_rate_limit = False

    # Network error simulation
    import requests

    fake.simulate_network_error = True
    with pytest.raises(requests.RequestException):
        fake.get_mod_files("test_game", "999")


def test_nexus_api_client_dev_harness_integration() -> None:
    """Verify NexusAPIClient transparently routes to FakeNexusClient
    when dev_harness.fake_api is active.
    """
    client = NexusAPIClient()

    # Inactive by default
    assert not dev_harness.fake_api
    assert client._get_dev_delegate() is None

    # Enable via runtime override
    dev_harness.set_override("fake_api", True)
    assert dev_harness.fake_api
    assert client._get_dev_delegate() is not None

    mod = client.get_mod("test_game", "456")
    assert mod["mod_id"] == 456
    assert "Simulated Mod 456" in mod["name"]

    files = client.get_mod_files("test_game", "456")
    assert len(files["files"]) >= 2

    links = client.get_download_link("test_game", "456", "10001")
    assert len(links) == 1
    assert "Nexus CDN (Simulated)" in links[0]["name"]

    user = client.validate_user()
    assert user["name"] == "SimulatedDeveloper"


def test_scenario_catalog_loader_and_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ScenarioCatalog loader and state management operations."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("DMM_DEV_SCENARIO", raising=False)
    monkeypatch.delenv("DMM_DEV_SCENARIO_PHASE", raising=False)

    yaml_content = """
scenario: test_scenario
game_domain: test_game
mods:
  - mod_id: 9001
    name: "U01 · Test Mod"
    author: "Test Author"
    install: [1001]
    revisions:
      installed:
        version: "1.0.0"
        summary: "Installed summary"
        description: "Installed description"
        requirements:
          - mod_id: 9002
            mod_name: "Req 9002"
        files:
          - file_id: 1001
            version: "1.0.0"
            file_name: "test_1001.zip"
            category: MAIN
      published:
        version: "1.1.0"
        summary: "Published summary"
        files:
          - file_id: 1001
            version: "1.0.0"
            file_name: "test_1001.zip"
            category: OLD_VERSION
          - file_id: 1002
            version: "1.1.0"
            file_name: "test_1002.zip"
            category: MAIN
        file_updates:
          - old_file_id: 1001
            new_file_id: 1002
hooks:
  - type: dependency_alias
    source_mod_id: 9002
    target_mod_id: 9003
"""
    catalog = load_scenario_catalog(yaml_content)
    assert catalog.scenario == "test_scenario"
    assert catalog.game_domain == "test_game"
    assert len(catalog.mods) == 1
    assert len(catalog.hooks) == 1

    mod = catalog.get_mod(9001)
    assert mod is not None
    assert mod.name == "U01 · Test Mod"
    assert mod.author == "Test Author"

    rev_inst = mod.get_revision("installed")
    assert rev_inst.version == "1.0.0"
    assert len(rev_inst.files) == 1
    assert rev_inst.files[0].file_id == 1001
    assert len(rev_inst.requirements) == 1
    assert rev_inst.requirements[0].mod_id == 9002

    rev_pub = mod.get_revision("published")
    assert rev_pub.version == "1.1.0"
    assert len(rev_pub.files) == 2
    assert len(rev_pub.file_updates) == 1
    assert rev_pub.file_updates[0].old_file_id == 1001
    assert rev_pub.file_updates[0].new_file_id == 1002

    # State file get / set
    cat_file = tmp_path / "test_cat.yaml"
    cat_file.write_text(yaml_content, encoding="utf-8")

    path, phase = get_scenario_state()
    assert path is None
    assert phase == "installed"

    set_scenario_state(cat_file, "published")
    path, phase = get_scenario_state()
    assert path == cat_file
    assert phase == "published"

    set_scenario_state(None)
    path, phase = get_scenario_state()
    assert path is None


def test_fake_nexus_client_with_scenario_phases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify FakeNexusClient dynamically responds to scenario catalog and phases."""
    cat_file = tmp_path / "scenario.yaml"
    cat_content = """
scenario: unit_test_scenario
game_domain: test_game
mods:
  - mod_id: 8888
    name: "U01 · Phased Mod"
    author: "Phase Author"
    install: [2001]
    revisions:
      installed:
        version: "1.0.0"
        summary: "v1 installed"
        description: "v1 full description"
        picture_url: "https://example.local/v1.png"
        requirements:
          - mod_id: 9991
            mod_name: "Required Core Lib"
            notes: "Critical dependency"
        files:
          - file_id: 2001
            version: "1.0.0"
            file_name: "phased_mod_v1.0.0.zip"
            category: MAIN
      published:
        version: "2.0.0"
        summary: "v2 published"
        description: "v2 full description"
        picture_url: "https://example.local/v2.png"
        requirements: []
        files:
          - file_id: 2001
            version: "1.0.0"
            file_name: "phased_mod_v1.0.0.zip"
            category: OLD_VERSION
          - file_id: 2002
            version: "2.0.0"
            file_name: "phased_mod_v2.0.0.zip"
            category: MAIN
        file_updates:
          - old_file_id: 2001
            new_file_id: 2002
"""
    cat_file.write_text(cat_content, encoding="utf-8")

    monkeypatch.setenv("DMM_DEV_SCENARIO", str(cat_file))
    monkeypatch.setenv("DMM_DEV_SCENARIO_PHASE", "installed")

    fake = FakeNexusClient()

    # Scenario catalog I/O belongs in workers, as in application requests.
    with ThreadPoolExecutor(max_workers=1) as pool:
        # --- Phase: installed ---
        mod_v1 = pool.submit(fake.get_mod, "test_game", "8888").result(timeout=3)
        assert mod_v1["mod_id"] == 8888
        assert mod_v1["name"] == "U01 · Phased Mod"
        assert mod_v1["version"] == "1.0.0"
        assert mod_v1["summary"] == "v1 installed"
        assert mod_v1["picture_url"] == "https://example.local/v1.png"

        files_v1 = pool.submit(fake.get_mod_files, "test_game", "8888").result(timeout=3)
        assert len(files_v1["files"]) == 1
        assert files_v1["files"][0]["file_id"] == 2001
        assert files_v1["file_updates"] == []

        reqs_v1 = pool.submit(fake.get_mod_requirements, "test_game", "8888").result(timeout=3)
        assert len(reqs_v1["nexus_requirements"]) == 1
        assert reqs_v1["nexus_requirements"][0]["mod_id"] == "9991"

        links = pool.submit(fake.get_download_link, "test_game", "8888", "2001").result(timeout=3)
        assert "8765/archives/8888/2001/phased_mod_v1.0.0.zip" in links[0]["URI"]

        # --- Phase: published ---
        monkeypatch.setenv("DMM_DEV_SCENARIO_PHASE", "published")

        mod_v2 = pool.submit(fake.get_mod, "test_game", "8888").result(timeout=3)
        assert mod_v2["version"] == "2.0.0"
        assert mod_v2["summary"] == "v2 published"
        assert mod_v2["picture_url"] == "https://example.local/v2.png"

        files_v2 = pool.submit(fake.get_mod_files, "test_game", "8888").result(timeout=3)
        assert len(files_v2["files"]) == 2
        assert len(files_v2["file_updates"]) == 1
        assert files_v2["file_updates"][0]["old_file_id"] == 2001
        assert files_v2["file_updates"][0]["new_file_id"] == 2002

        reqs_v2 = pool.submit(fake.get_mod_requirements, "test_game", "8888").result(timeout=3)
        assert len(reqs_v2["nexus_requirements"]) == 0

        # Batch queries with catalog
        batch_mods = pool.submit(fake.get_mods_batch, "test_game", ["8888", "9999"]).result(
            timeout=3
        )
        assert len(batch_mods) == 2
        assert batch_mods[0]["name"] == "U01 · Phased Mod"
        assert batch_mods[1]["name"] == "Simulated Mod 9999"

        batch_versions = pool.submit(fake.get_mod_file_versions_batch, ["2002", "99999"]).result(
            timeout=3
        )
        assert batch_versions["2002"]["version"] == "2.0.0"
        assert batch_versions["99999"]["version"] == "1.2.0"

        # Uncataloged mod fallback
        fallback_mod = pool.submit(fake.get_mod, "test_game", "12345").result(timeout=3)
        assert fallback_mod["name"] == "Simulated Mod 12345"
        assert fallback_mod["version"] == "1.2.0"
