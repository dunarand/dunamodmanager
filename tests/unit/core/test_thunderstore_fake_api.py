"""Unit tests for FakeThunderstoreClient and offline dev harness integration."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.dev import dev_harness
from dunamodmanager.core.dev.fake_api import FakeThunderstoreClient
from dunamodmanager.core.services.thunderstore_service import ThunderstoreModService


def test_fake_thunderstore_client_package_and_versions() -> None:
    client = FakeThunderstoreClient()

    # Community index exposes the preconfigured fixture package dynamically
    index = client.get_community_index("test_community")
    assert len(index) >= 1
    entry = index[0]
    namespace = entry["namespace"]
    pkg_name = entry["name"]
    latest_version = entry["versions"][0]["version_number"]

    # Preconfigured fixture package
    pkg = client.get_package(namespace, pkg_name)
    assert pkg["namespace"] == namespace
    assert pkg["name"] == pkg_name
    assert pkg["is_pinned"] is True
    assert pkg["latest"]["version_number"] == latest_version
    assert pkg["community_listings"][0]["community"]

    # Specific version
    ver_pkg = client.get_package_version(namespace, pkg_name, "5.4.2200")
    assert ver_pkg["version_number"] == "5.4.2200"

    # Readme & changelog
    readme = client.get_package_readme(namespace, pkg_name, latest_version)
    assert pkg_name.replace("_", " ") in readme["markdown"]

    changelog = client.get_package_changelog(namespace, pkg_name, latest_version)
    assert latest_version in changelog["markdown"]

    # Metrics
    metrics = client.get_package_metrics(namespace, pkg_name)
    assert metrics["rating_score"] == entry["rating_score"]
    assert metrics["latest_version"] == latest_version


def test_fake_thunderstore_client_generic_synthesizer() -> None:
    client = FakeThunderstoreClient()
    pkg = client.get_package("custom_author", "awesome_plugin")
    assert pkg["namespace"] == "custom_author"
    assert pkg["name"] == "awesome_plugin"
    assert pkg["full_name"] == "custom_author-awesome_plugin"
    assert pkg["latest"]["version_number"] == "1.0.0"


def test_fake_thunderstore_client_simulation_errors() -> None:
    client = FakeThunderstoreClient()
    client.simulate_network_error = True

    import requests

    with pytest.raises(requests.RequestException):
        client.get_package("any", "pkg")

    client.simulate_network_error = False
    client.simulate_rate_limit = True

    from dunamodmanager.core.api.transport import RateLimitError

    with pytest.raises(RateLimitError):
        client.get_package("any", "pkg")


def test_thunderstore_service_offline_with_dev_harness(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DMM_DEV_FAKE_API", "1")
    dev_harness.reset()

    db = MagicMock()
    mgr = MagicMock()
    service = ThunderstoreModService(db, manager=mgr)

    # Community package index exposes the preconfigured fixture package
    index_lookup = service.fetch_community_package_index("test_community")
    assert len(index_lookup) > 0
    seeded_entry = next(iter(index_lookup.values()))
    namespace = seeded_entry["namespace"]
    pkg_name = seeded_entry["name"]
    latest_version = seeded_entry["versions"][0]["version_number"]

    # Fetching summary uses fake client with zero real network requests
    summary = service.fetch_package_summary(f"{namespace}/{pkg_name}")
    assert summary.namespace == namespace
    assert summary.name == pkg_name
    assert summary.latest_version == latest_version

    # Pinned version
    pinned_summary = service.fetch_package_summary(
        f"{namespace}/{pkg_name}/5.4.2200",
    )
    assert pinned_summary.namespace == namespace

    dev_harness.reset()
