"""Synthetic game configuration for isolated service integration tests."""

import pytest


@pytest.fixture(autouse=True)
def service_test_plugin(test_plugin):
    """Register the synthetic domain used by service workflow fixtures."""
    return test_plugin


@pytest.fixture
def tmp_env(isolated_db, test_plugin, tmp_path):
    """Provide a service manager and its temporary game environment."""
    from dunamodmanager.core.manager import ModManager

    manager = ModManager(db=isolated_db)
    try:
        yield {
            "db": isolated_db,
            "manager": manager,
            "game_domain": test_plugin.domain_name,
            "game_name": test_plugin.display_name,
            "tmp_path": tmp_path,
        }
    finally:
        manager.close()
