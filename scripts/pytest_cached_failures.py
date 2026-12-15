"""Keep the test-failed recipe within the scope of pytest's failure cache."""

import pytest


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    # Pytest's --last-failed falls back to the current selection when none of
    # its items are cached failures. Keep only items covered by the cache.
    assert config.cache is not None
    failed = config.cache.get("cache/lastfailed", {})
    selected = []
    deselected = []
    for item in items:
        # A failed collector (such as a module with an import error) covers
        # the items that become available when its collection succeeds.
        target = selected if any(node.nodeid in failed for node in item.listchain()) else deselected
        target.append(item)

    if deselected:
        config.hook.pytest_deselected(items=deselected)
        items[:] = selected
