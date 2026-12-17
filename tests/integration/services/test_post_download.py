"""Unit tests for Post-Download Scheduler and Auto-Switch Pipeline (Tasks 3.38 & 3.39)."""

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from typing import Any
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.events import (
    DownloadCompleted,
    ModVersionSwitched,
    event_bus,
)
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.services import post_download_service
from dunamodmanager.core.services.post_download_service import (
    PostDownloadScheduler,
    get_post_download_scheduler,
)


@pytest.fixture(autouse=True)
def cleanup_post_download_schedulers() -> Generator[None, None, None]:
    created: list[PostDownloadScheduler] = []
    orig_init = PostDownloadScheduler.__init__

    def wrapped_init(self: PostDownloadScheduler, *args: Any, **kwargs: Any) -> None:
        orig_init(self, *args, **kwargs)
        created.append(self)

    PostDownloadScheduler.__init__ = wrapped_init  # type: ignore[method-assign]
    try:
        yield
    finally:
        PostDownloadScheduler.__init__ = orig_init  # type: ignore[method-assign]
        for s in created:
            s.stop()


@pytest.fixture
def mock_manager():
    """Mock ModManager with controlled returns."""
    parent_1 = _fixture_uid("1001")
    manager = MagicMock()
    manager.get_local_mods.return_value = [
        {
            "mod_uid": parent_1,
            "title": "Core Framework",
            "active_file": "framework_v1.0.0.zip",
            "status": "Enabled",
            "all_files": ["framework_v1.0.0.zip", "framework_v1.1.0.zip"],
        }
    ]
    manager.get_mod_issues.return_value = {
        "is_fomod": False,
        "nested_archives": [],
        "has_deployable_files": True,
        "unrecognized_items": [],
    }
    manager.get_dependency_status.return_value = []
    manager.set_active_version.return_value = {
        "active_file": "framework_v1.1.0.zip",
        "status": "Enabled",
        "previous_file": "framework_v1.0.0.zip",
        "previous_status": "Enabled",
        "replaced_files": ["framework_v1.0.0.zip"],
    }
    return manager


def test_download_completed_event_creation():
    """Test DownloadCompleted event dataclass."""
    ev = DownloadCompleted(
        game_domain="test_game",
        mod_uid=_fixture_uid("1001"),
        file_id="2002",
        file_name="test_mod.zip",
        file_path=Path("/tmp/test_mod.zip"),
        title="Test Mod",
        is_update=True,
    )
    assert ev.game_domain == "test_game"
    assert ev.mod_uid == _fixture_uid("1001")
    assert ev.file_id == "2002"
    assert ev.file_name == "test_mod.zip"
    assert ev.is_update is True


def test_mod_version_switched_event_creation():
    """Test ModVersionSwitched event dataclass."""
    ev = ModVersionSwitched(
        game_id="test_game",
        mod_uid=_fixture_uid("1001"),
        title="Test Mod",
        new_file_name="test_v2.zip",
        previous_file_name="test_v1.zip",
        status="Enabled",
        success=True,
    )
    assert ev.success is True
    assert ev.status == "Enabled"
    assert ev.previous_file_name == "test_v1.zip"


def test_post_download_scheduler_disabled_by_default(mock_manager):
    """When auto_switch_version_on_update is False, no switch occurs."""
    scheduler = PostDownloadScheduler(manager=mock_manager)
    config.auto_switch_version_on_update = False

    ev = DownloadCompleted(
        game_domain="test_game",
        mod_uid=_fixture_uid("1001"),
        file_id="2002",
        file_name="framework_v1.1.0.zip",
        file_path=Path("/tmp/framework_v1.1.0.zip"),
        title="Core Framework",
    )

    result = scheduler.handle_auto_version_switch(ev)
    assert result is False
    mock_manager.set_active_version.assert_not_called()
    scheduler.shutdown()


def test_post_download_scheduler_initial_download_skipped(mock_manager):
    """When download is for a brand new mod (not an update), auto-switch is skipped."""
    scheduler = PostDownloadScheduler(manager=mock_manager)
    config.auto_switch_version_on_update = True

    ev = DownloadCompleted(
        game_domain="test_game",
        mod_uid=_fixture_uid("9999"),  # Not in mock local mods
        file_id="5555",
        file_name="new_mod.zip",
        file_path=Path("/tmp/new_mod.zip"),
        title="Brand New Mod",
    )

    result = scheduler.handle_auto_version_switch(ev)
    assert result is False
    mock_manager.set_active_version.assert_not_called()
    scheduler.shutdown()


def test_post_download_scheduler_same_active_file_skipped(mock_manager):
    """When downloaded file is already the active file, auto-switch is skipped."""
    scheduler = PostDownloadScheduler(manager=mock_manager)
    config.auto_switch_version_on_update = True

    ev = DownloadCompleted(
        game_domain="test_game",
        mod_uid=_fixture_uid("1001"),
        file_id="1001",
        file_name="framework_v1.0.0.zip",  # Already active
        file_path=Path("/tmp/framework_v1.0.0.zip"),
        title="Core Framework",
    )

    result = scheduler.handle_auto_version_switch(ev)
    assert result is False
    mock_manager.set_active_version.assert_not_called()
    scheduler.shutdown()


def test_post_download_scheduler_successful_auto_switch(mock_manager):
    """Valid update cleanly stages, verifies, and switches active version."""
    scheduler = PostDownloadScheduler(manager=mock_manager)
    config.auto_switch_version_on_update = True

    switched_events = []
    unsub = event_bus.subscribe(ModVersionSwitched, lambda e: switched_events.append(e))

    ev = DownloadCompleted(
        game_domain="test_game",
        mod_uid=_fixture_uid("1001"),
        file_id="2002",
        file_name="framework_v1.1.0.zip",
        file_path=Path("/tmp/framework_v1.1.0.zip"),
        title="Core Framework",
    )

    result = scheduler.handle_auto_version_switch(ev)
    assert result is True
    mock_manager.stage_mod.assert_called_once_with(
        "test_game", _fixture_uid("1001"), "Core Framework", "framework_v1.1.0.zip"
    )
    mock_manager.set_active_version.assert_called_once_with(
        "test_game",
        _fixture_uid("1001"),
        "Core Framework",
        "framework_v1.1.0.zip",
        previous_status="Enabled",
        previous_file="framework_v1.0.0.zip",
    )

    assert len(switched_events) == 1
    assert switched_events[0].success is True
    assert switched_events[0].new_file_name == "framework_v1.1.0.zip"
    assert switched_events[0].status == "Enabled"

    unsub()
    scheduler.shutdown()


def test_post_download_scheduler_blocks_fomod(mock_manager):
    """FOMOD archive blocks auto-activation because user configuration is required."""
    scheduler = PostDownloadScheduler(manager=mock_manager)
    config.auto_switch_version_on_update = True

    mock_manager.get_mod_issues.return_value = {
        "is_fomod": True,
        "nested_archives": [],
        "has_deployable_files": True,
    }

    switched_events = []
    unsub = event_bus.subscribe(ModVersionSwitched, lambda e: switched_events.append(e))

    ev = DownloadCompleted(
        game_domain="test_game",
        mod_uid=_fixture_uid("1001"),
        file_id="2002",
        file_name="framework_v1.1.0.zip",
        file_path=Path("/tmp/framework_v1.1.0.zip"),
        title="Core Framework",
    )

    result = scheduler.handle_auto_version_switch(ev)
    assert result is False
    mock_manager.stage_mod.assert_called_once()
    mock_manager.set_active_version.assert_not_called()

    assert len(switched_events) == 1
    assert switched_events[0].success is False
    assert "FOMOD" in switched_events[0].reason

    unsub()
    scheduler.shutdown()


def test_post_download_scheduler_blocks_nested_variants(mock_manager):
    """Nested variant archives block auto-activation."""
    scheduler = PostDownloadScheduler(manager=mock_manager)
    config.auto_switch_version_on_update = True

    mock_manager.get_mod_issues.return_value = {
        "is_fomod": False,
        "nested_archives": ["option_a.zip", "option_b.zip"],
        "has_deployable_files": True,
    }

    switched_events = []
    unsub = event_bus.subscribe(ModVersionSwitched, lambda e: switched_events.append(e))

    ev = DownloadCompleted(
        game_domain="test_game",
        mod_uid=_fixture_uid("1001"),
        file_id="2002",
        file_name="framework_v1.1.0.zip",
        file_path=Path("/tmp/framework_v1.1.0.zip"),
        title="Core Framework",
    )

    result = scheduler.handle_auto_version_switch(ev)
    assert result is False
    mock_manager.set_active_version.assert_not_called()
    assert len(switched_events) == 1
    assert switched_events[0].success is False
    assert "variant" in switched_events[0].reason.lower()

    unsub()
    scheduler.shutdown()


def test_post_download_scheduler_blocks_no_deployable_files(mock_manager):
    """Archive with no deployable mod files blocks auto-activation."""
    scheduler = PostDownloadScheduler(manager=mock_manager)
    config.auto_switch_version_on_update = True

    mock_manager.get_mod_issues.return_value = {
        "is_fomod": False,
        "nested_archives": [],
        "has_deployable_files": False,
    }

    switched_events = []
    unsub = event_bus.subscribe(ModVersionSwitched, lambda e: switched_events.append(e))

    ev = DownloadCompleted(
        game_domain="test_game",
        mod_uid=_fixture_uid("1001"),
        file_id="2002",
        file_name="framework_v1.1.0.zip",
        file_path=Path("/tmp/framework_v1.1.0.zip"),
        title="Core Framework",
    )

    result = scheduler.handle_auto_version_switch(ev)
    assert result is False
    mock_manager.set_active_version.assert_not_called()
    assert len(switched_events) == 1
    assert switched_events[0].success is False
    assert "No deployable" in switched_events[0].reason

    unsub()
    scheduler.shutdown()


def test_post_download_scheduler_strict_dependency_blocking(mock_manager):
    """Missing dependencies in strict mode block auto-activation."""
    parent_1 = _fixture_uid("2000")
    scheduler = PostDownloadScheduler(manager=mock_manager)
    config.auto_switch_version_on_update = True
    config.dependency_check_on_deploy = "strict"

    mock_manager.get_dependency_status.return_value = [
        {"req_mod_uid": parent_1, "req_mod_name": "Test Framework", "status": "missing"}
    ]

    switched_events = []
    unsub = event_bus.subscribe(ModVersionSwitched, lambda e: switched_events.append(e))

    ev = DownloadCompleted(
        game_domain="test_game",
        mod_uid=_fixture_uid("1001"),
        file_id="2002",
        file_name="framework_v1.1.0.zip",
        file_path=Path("/tmp/framework_v1.1.0.zip"),
        title="Core Framework",
    )

    result = scheduler.handle_auto_version_switch(ev)
    assert result is False
    mock_manager.set_active_version.assert_not_called()
    assert len(switched_events) == 1
    assert switched_events[0].success is False
    assert "Missing required dependency" in switched_events[0].reason

    unsub()
    scheduler.shutdown()


def test_post_download_scheduler_warn_dependency_proceeds(mock_manager):
    """Missing dependencies in warn mode log warning but allow version switch."""
    parent_1 = _fixture_uid("2000")
    scheduler = PostDownloadScheduler(manager=mock_manager)
    config.auto_switch_version_on_update = True
    config.dependency_check_on_deploy = "warn"

    mock_manager.get_dependency_status.return_value = [
        {"req_mod_uid": parent_1, "req_mod_name": "Test Framework", "status": "missing"}
    ]

    ev = DownloadCompleted(
        game_domain="test_game",
        mod_uid=_fixture_uid("1001"),
        file_id="2002",
        file_name="framework_v1.1.0.zip",
        file_path=Path("/tmp/framework_v1.1.0.zip"),
        title="Core Framework",
    )

    result = scheduler.handle_auto_version_switch(ev)
    assert result is True
    mock_manager.set_active_version.assert_called_once()
    scheduler.shutdown()


def test_post_download_scheduler_refetches_requirements_from_published_event(mock_manager):
    """A published update reaches the worker and refetches the affected mod's requirements."""
    scheduler = PostDownloadScheduler(manager=mock_manager)
    config.auto_switch_version_on_update = False
    config.refetch_requirements_on_update = True
    refetched = Event()
    fetch = mock_manager.fetch_and_store_mod_requirements
    fetch.side_effect = lambda *_args: refetched.set()

    ev = DownloadCompleted(
        game_domain="test_game",
        mod_uid=_fixture_uid("1001"),
        file_id="2002",
        file_name="framework_v1.1.0.zip",
        file_path=Path("/tmp/framework_v1.1.0.zip"),
        title="Core Framework",
        is_update=True,
    )

    # Publish via event_bus to verify decoupled end-to-end delivery
    event_bus.publish(ev)

    assert refetched.wait(timeout=2.0), "Worker thread timed out processing event"
    fetch.assert_called_once_with(ev.game_domain, ev.mod_uid)
    scheduler.stop()


@pytest.mark.gui
def test_preferences_auto_switch_switch_toggle():
    """Test PreferencesWindow behavior switch for auto_switch_version_on_update."""
    from dunamodmanager.gui.preferences import PreferencesWindow
    from tests.preferences_helpers import select_preferences_tab

    mock_mgr = MagicMock()
    mock_mgr.get_api_key.return_value = "dummy_key"
    mock_mgr.get_known_games.return_value = ["Test Game"]

    win = PreferencesWindow(manager=mock_mgr)
    try:
        select_preferences_tab(win, "behavior")
        win.auto_switch_update_switch.set_active(True)
        assert config.auto_switch_version_on_update is True

        win.auto_switch_update_switch.set_active(False)
        assert config.auto_switch_version_on_update is False
    finally:
        win.destroy()


def test_post_download_scheduler_rejects_path_traversal(mock_manager):
    """File name with path traversal patterns is rejected."""
    scheduler = PostDownloadScheduler(manager=mock_manager)
    config.auto_switch_version_on_update = True

    ev = DownloadCompleted(
        game_domain="test_game",
        mod_uid=_fixture_uid("1001"),
        file_id="2002",
        file_name="../traversal.zip",
        file_path=Path("/tmp/traversal.zip"),
        title="Core Framework",
    )

    result = scheduler.handle_auto_version_switch(ev)
    assert result is False
    mock_manager.stage_mod.assert_not_called()
    mock_manager.set_active_version.assert_not_called()
    scheduler.shutdown()


def test_get_post_download_scheduler_singleton():
    """get_post_download_scheduler returns process-wide singleton."""
    from dunamodmanager.core.services.post_download_service import (
        get_post_download_scheduler,
    )

    s1 = get_post_download_scheduler()
    s2 = get_post_download_scheduler()
    assert s1 is s2
    s1.shutdown()


def test_download_event_creates_fallback_manager_before_any_manager_is_registered(monkeypatch):
    get_post_download_scheduler().stop()
    monkeypatch.setattr(post_download_service, "_default_manager_factory", None)
    monkeypatch.setattr(config, "auto_switch_version_on_update", False)
    monkeypatch.setattr(config, "refetch_requirements_on_update", True)
    fetch = MagicMock()
    monkeypatch.setattr(ModManager, "fetch_and_store_mod_requirements", fetch)
    scheduler = get_post_download_scheduler()
    uid = _fixture_uid("456")
    event = DownloadCompleted(
        game_domain="test_game",
        mod_uid=uid,
        file_id="1",
        file_name="mod.zip",
        file_path=Path("mod.zip"),
        is_update=True,
    )

    scheduler._process_event(event)

    fetch.assert_called_once_with("test_game", uid)
    assert get_post_download_scheduler() is scheduler


def test_download_event_uses_replacement_factory_on_live_scheduler(monkeypatch):
    get_post_download_scheduler().stop()
    monkeypatch.setattr(post_download_service, "_default_manager_factory", None)
    monkeypatch.setattr(config, "auto_switch_version_on_update", False)
    monkeypatch.setattr(config, "refetch_requirements_on_update", True)
    first = MagicMock()
    second = MagicMock()
    closed = []

    @contextmanager
    def first_factory(scheduler):
        try:
            yield first
        finally:
            closed.append(first)

    @contextmanager
    def second_factory(scheduler):
        try:
            yield second
        finally:
            closed.append(second)

    scheduler = get_post_download_scheduler(manager_factory=first_factory)
    uid = _fixture_uid("456")
    event = DownloadCompleted(
        game_domain="test_game",
        mod_uid=uid,
        file_id="1",
        file_name="mod.zip",
        file_path=Path("mod.zip"),
        is_update=True,
    )
    scheduler._process_event(event)

    assert get_post_download_scheduler(manager_factory=second_factory) is scheduler
    scheduler._process_event(event)

    first.fetch_and_store_mod_requirements.assert_called_once_with("test_game", uid)
    second.fetch_and_store_mod_requirements.assert_called_once_with("test_game", uid)
    assert closed == [first, second]


def test_download_event_uses_live_manager_after_first_manager_closes(monkeypatch):
    get_post_download_scheduler().stop()
    monkeypatch.setattr(config, "auto_switch_version_on_update", False)
    monkeypatch.setattr(config, "refetch_requirements_on_update", True)
    completed = Event()
    scheduler = get_post_download_scheduler()
    try:
        with ModManager() as first, ModManager() as second:
            scheduler = first.post_download_scheduler
            assert scheduler is second.post_download_scheduler
            first_fetch = MagicMock()
            second_fetch = MagicMock(side_effect=lambda *_: completed.set())
            monkeypatch.setattr(first, "fetch_and_store_mod_requirements", first_fetch)
            monkeypatch.setattr(second, "fetch_and_store_mod_requirements", second_fetch)

            first.close()
            uid = _fixture_uid("456")
            event_bus.publish(
                DownloadCompleted(
                    game_domain="test_game",
                    mod_uid=uid,
                    file_id="1",
                    file_name="mod.zip",
                    file_path=Path("mod.zip"),
                    is_update=True,
                )
            )
            assert completed.wait(5)
            second_fetch.assert_called_once_with("test_game", uid)
            first_fetch.assert_not_called()
    finally:
        scheduler.stop()


def test_post_download_scheduler_with_active_file_name_key():
    """Auto-switch succeeds when local_mods uses real active_file_name key."""
    parent_1 = _fixture_uid("30558")
    from dunamodmanager.core.services.post_download_service import (
        get_post_download_scheduler,
    )

    manager = MagicMock()
    manager.get_local_mods.return_value = [
        {
            "mod_uid": parent_1,
            "title": "True First Person Camera",
            "active_file_name": "tfp_v8.0.2.zip",
            "active_status": "Enabled",
            "files": [
                {"file_name": "tfp_v8.0.2.zip", "status": "Enabled"},
                {"file_name": "tfp_v8.0.3.zip", "status": "Downloaded"},
            ],
        }
    ]
    manager.get_mod_issues.return_value = {
        "is_fomod": False,
        "nested_archives": [],
        "has_deployable_files": True,
    }
    manager.get_dependency_status.return_value = []
    manager.set_active_version.return_value = {
        "active_file": "tfp_v8.0.3.zip",
        "status": "Downloaded",
    }

    scheduler = get_post_download_scheduler(manager)
    config.auto_switch_version_on_update = True

    ev = DownloadCompleted(
        game_domain="test_game",
        mod_uid=parent_1,
        file_id="159232",
        file_name="tfp_v8.0.3.zip",
        file_path=Path("/tmp/tfp_v8.0.3.zip"),
        title="True First Person Camera",
    )

    result = scheduler.handle_auto_version_switch(ev)
    assert result is True
    manager.stage_mod.assert_called_once()
    manager.set_active_version.assert_called_once()
    # Since previous status was Enabled, manager.enable_mod should be called to deploy
    manager.enable_mod.assert_called_once_with(
        "test_game", parent_1, "True First Person Camera", "tfp_v8.0.3.zip"
    )
    scheduler.shutdown()


def test_post_download_scheduler_preserves_unstaged_status():
    """Unstaged mod ('Downloaded') auto-switches active version without staging."""
    parent_1 = _fixture_uid("40001")
    from dunamodmanager.core.services.post_download_service import (
        get_post_download_scheduler,
    )

    manager = MagicMock()
    manager.get_local_mods.return_value = [
        {
            "mod_uid": parent_1,
            "title": "Unstaged Mod",
            "active_file_name": "unstaged_v1.zip",
            "active_status": "Downloaded",
            "files": [
                {"file_name": "unstaged_v1.zip", "status": "Downloaded"},
                {"file_name": "unstaged_v2.zip", "status": "Downloaded"},
            ],
        }
    ]
    manager.set_active_version.return_value = {
        "active_file": "unstaged_v2.zip",
        "status": "Downloaded",
    }

    scheduler = get_post_download_scheduler(manager)
    config.auto_switch_version_on_update = True

    switched_events = []
    unsub = event_bus.subscribe(ModVersionSwitched, lambda e: switched_events.append(e))

    ev = DownloadCompleted(
        game_domain="test_game",
        mod_uid=parent_1,
        file_id="88888",
        file_name="unstaged_v2.zip",
        file_path=Path("/tmp/unstaged_v2.zip"),
        title="Unstaged Mod",
    )

    result = scheduler.handle_auto_version_switch(ev)
    assert result is True
    # Crucial: stage_mod and enable_mod should NOT be called
    manager.stage_mod.assert_not_called()
    manager.enable_mod.assert_not_called()
    manager.set_active_version.assert_called_once_with(
        "test_game",
        parent_1,
        "Unstaged Mod",
        "unstaged_v2.zip",
        previous_status="Downloaded",
        previous_file="unstaged_v1.zip",
    )

    assert len(switched_events) == 1
    assert switched_events[0].success is True
    assert switched_events[0].status == "Downloaded"
    assert switched_events[0].new_file_name == "unstaged_v2.zip"

    unsub()
    scheduler.shutdown()


def test_post_download_scheduler_rejects_optional_and_misc_category():
    """Downloaded file in OPTIONAL (3) or MISCELLANEOUS (5) category is not auto-switched."""
    parent_1 = _fixture_uid("4200")
    from dunamodmanager.core.services.post_download_service import PostDownloadScheduler

    manager = MagicMock()
    manager.get_local_mods.return_value = [
        {
            "mod_uid": parent_1,
            "title": "Sample Texture Pack",
            "active_file_name": "Sample Texture Pack-4200-3-3-1.zip",
            "active_status": "Enabled",
            "files": [
                {"file_name": "Sample Texture Pack-4200-3-3-1.zip", "status": "Enabled"},
            ],
        }
    ]
    # Online files metadata
    manager.db.get_mod_files_all.return_value = [
        {
            "file_id": 150479,
            "name": "Sample Texture Pack Material Patch",
            "category_id": 3,
            "category_name": "OPTIONAL",
            "version": "1.0.0",
        },
        {
            "file_id": 133232,
            "name": "Sample Texture Pack - Misc Stuff",
            "category_id": 5,
            "category_name": "MISCELLANEOUS",
            "version": "1.0.0",
        },
    ]

    scheduler = PostDownloadScheduler(manager=manager)
    config.auto_switch_version_on_update = True

    # 1. Optional file
    ev_optional = DownloadCompleted(
        game_domain="test_game",
        mod_uid=parent_1,
        file_id="150479",
        file_name="Sample Texture Pack Material Patch-4200-1-0.zip",
        file_path=Path("/tmp/Sample Texture Pack Material Patch-4200-1-0.zip"),
        title="Sample Texture Pack",
    )
    assert scheduler.handle_auto_version_switch(ev_optional) is False
    manager.set_active_version.assert_not_called()
    manager.stage_mod.assert_not_called()

    # 2. Misc file
    ev_misc = DownloadCompleted(
        game_domain="test_game",
        mod_uid=parent_1,
        file_id="133232",
        file_name="Sample Texture Pack Misc-4200-1-0.zip",
        file_path=Path("/tmp/Sample Texture Pack Misc-4200-1-0.zip"),
        title="Sample Texture Pack",
    )
    assert scheduler.handle_auto_version_switch(ev_misc) is False
    manager.set_active_version.assert_not_called()
    manager.stage_mod.assert_not_called()

    scheduler.shutdown()


def test_post_download_scheduler_rejects_multiple_main_variant_mismatch():
    """When multiple MAIN files exist, reject auto-switching to an incompatible variant."""
    parent_1 = _fixture_uid("4200")
    from dunamodmanager.core.services.post_download_service import PostDownloadScheduler

    manager = MagicMock()
    manager.get_local_mods.return_value = [
        {
            "mod_uid": parent_1,
            "title": "Sample Texture Pack",
            "active_file_name": "Sample Texture Pack-4200-3-3-1.zip",
            "active_status": "Enabled",
            "files": [
                {"file_name": "Sample Texture Pack-4200-3-3-1.zip", "status": "Enabled"},
            ],
        }
    ]
    # Multiple MAIN files
    manager.db.get_mod_files_all.return_value = [
        {
            "file_id": 100,
            "name": "Sample Texture Pack Standard",
            "category_id": 1,
            "category_name": "MAIN",
            "version": "3.3.1",
        },
        {
            "file_id": 200,
            "name": "Sample Texture Pack For Alternate Mesh",
            "category_id": 1,
            "category_name": "MAIN",
            "version": "3.4.0",
        },
    ]
    # Not linked in direct update chain
    manager.db.get_latest_file_in_update_chain.return_value = None

    scheduler = PostDownloadScheduler(manager=manager)
    config.auto_switch_version_on_update = True

    ev = DownloadCompleted(
        game_domain="test_game",
        mod_uid=parent_1,
        file_id="200",
        file_name="Sample Texture Pack For Alternate Mesh-4200-3-4-0.zip",
        file_path=Path("/tmp/Sample Texture Pack For Alternate Mesh-4200-3-4-0.zip"),
        title="Sample Texture Pack",
    )

    assert scheduler.handle_auto_version_switch(ev) is False
    manager.set_active_version.assert_not_called()
    manager.stage_mod.assert_not_called()

    scheduler.shutdown()


def test_post_download_scheduler_rejects_older_version():
    """Older or equal version download does not auto-switch."""
    parent_1 = _fixture_uid("1001")
    from dunamodmanager.core.services.post_download_service import PostDownloadScheduler

    manager = MagicMock()
    manager.get_local_mods.return_value = [
        {
            "mod_uid": parent_1,
            "title": "Core Framework",
            "active_file_name": "framework_v2.0.0.zip",
            "active_status": "Enabled",
            "files": [
                {"file_name": "framework_v2.0.0.zip", "status": "Enabled"},
            ],
        }
    ]
    manager.db.get_mod_files_all.return_value = []
    manager.db.get_latest_file_in_update_chain.return_value = None

    scheduler = PostDownloadScheduler(manager=manager)
    config.auto_switch_version_on_update = True

    ev = DownloadCompleted(
        game_domain="test_game",
        mod_uid=parent_1,
        file_id="500",
        file_name="framework_v1.5.0.zip",
        file_path=Path("/tmp/framework_v1.5.0.zip"),
        title="Core Framework",
    )

    assert scheduler.handle_auto_version_switch(ev) is False
    manager.set_active_version.assert_not_called()
    manager.stage_mod.assert_not_called()

    scheduler.shutdown()


def test_config_staging_dir_alias_resolution_prefers_content(tmp_path, test_plugin):
    """Staging and download directory resolution prefers populated alias directory."""
    test_plugin.game_id = test_plugin.display_name
    empty_domain = tmp_path / "test_game"
    empty_domain.mkdir()

    populated_display = tmp_path / "Test Game"
    populated_display.mkdir()
    (populated_display / "mod_123").mkdir()

    # Querying by domain name should find the populated display name dir
    resolved = config._resolve_game_root_dir(tmp_path, "test_game")
    assert resolved == populated_display

    # Querying by display name should also find the populated display name dir
    resolved_display = config._resolve_game_root_dir(tmp_path, "Test Game")
    assert resolved_display == populated_display


def test_post_download_scheduler_enabled_mod_preserves_status_across_domain_alias(tmp_path):
    """An enabled mod correctly preserves Enabled status when auto-switching via domain name."""
    parent_1 = _fixture_uid("31730")
    from dunamodmanager.core.services.post_download_service import PostDownloadScheduler

    manager = MagicMock()
    # Mock manager returning an enabled mod
    manager.get_local_mods.return_value = [
        {
            "mod_uid": parent_1,
            "title": "NCGT - A Driving Simulation",
            "active_file_name": "ncgt_v1.zip",
            "active_status": "Enabled",
            "files": [
                {"file_name": "ncgt_v1.zip", "status": "Enabled"},
                {"file_name": "ncgt_v2.zip", "status": "Downloaded"},
            ],
        }
    ]
    manager.get_mod_issues.return_value = {
        "is_fomod": False,
        "nested_archives": [],
        "has_deployable_files": True,
    }
    manager.get_dependency_status.return_value = []
    manager.set_active_version.return_value = {
        "active_file": "ncgt_v2.zip",
        "status": "Enabled",
        "previous_file": "ncgt_v1.zip",
        "previous_status": "Enabled",
    }

    scheduler = PostDownloadScheduler(manager=manager)
    config.auto_switch_version_on_update = True

    ev = DownloadCompleted(
        game_domain="test_game",
        mod_uid=parent_1,
        file_id="99999",
        file_name="ncgt_v2.zip",
        file_path=Path("/tmp/ncgt_v2.zip"),
        title="NCGT - A Driving Simulation",
    )

    result = scheduler.handle_auto_version_switch(ev)
    assert result is True
    manager.stage_mod.assert_called_once_with(
        "test_game", parent_1, "NCGT - A Driving Simulation", "ncgt_v2.zip"
    )
    manager.set_active_version.assert_called_once_with(
        "test_game",
        parent_1,
        "NCGT - A Driving Simulation",
        "ncgt_v2.zip",
        previous_status="Enabled",
        previous_file="ncgt_v1.zip",
    )

    scheduler.shutdown()


def test_post_download_scheduler_emits_no_idle_debug_poll_logs(caplog, mock_manager):
    """Verify idle PostDownloadScheduler blocks cleanly without periodic debug poll spam."""
    import logging

    with caplog.at_level(
        logging.DEBUG, logger="dunamodmanager.core.services.post_download_service"
    ):
        scheduler = PostDownloadScheduler(manager=mock_manager)
        try:
            assert scheduler._worker_thread.is_alive()
            scheduler.stop(timeout=2.0)
            assert not scheduler._worker_thread.is_alive()
        finally:
            scheduler.shutdown()

    assert not any("poll timed out" in rec.getMessage().lower() for rec in caplog.records)


def test_reset_post_download_scheduler_clears_cancelled_games_and_stale_managers():
    """Resetting the singleton scheduler clears cancelled generations and old managers."""
    from dunamodmanager.core.services.post_download_service import (
        get_post_download_scheduler,
        reset_post_download_scheduler,
    )

    stale_manager = MagicMock()
    stale_manager.get_local_mods.return_value = []
    scheduler = get_post_download_scheduler(stale_manager)
    scheduler.cancel_game("test_game")

    reset_post_download_scheduler()

    parent_uid = _fixture_uid("50001")
    fresh_manager = MagicMock()
    fresh_manager.get_local_mods.return_value = [
        {
            "mod_uid": parent_uid,
            "title": "Fresh Mod",
            "active_file_name": "fresh_v1.zip",
            "active_status": "Downloaded",
            "files": [
                {"file_name": "fresh_v1.zip", "status": "Downloaded"},
                {"file_name": "fresh_v2.zip", "status": "Downloaded"},
            ],
        }
    ]
    fresh_manager.set_active_version.return_value = {
        "active_file": "fresh_v2.zip",
        "status": "Downloaded",
    }

    scheduler = get_post_download_scheduler(fresh_manager)
    config.auto_switch_version_on_update = True
    try:
        event = DownloadCompleted(
            game_domain="test_game",
            mod_uid=parent_uid,
            file_id="99999",
            file_name="fresh_v2.zip",
            file_path=Path("/tmp/fresh_v2.zip"),
            title="Fresh Mod",
        )
        assert scheduler.handle_auto_version_switch(event) is True
        stale_manager.get_local_mods.assert_not_called()
        fresh_manager.set_active_version.assert_called_once()
    finally:
        scheduler.shutdown()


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
