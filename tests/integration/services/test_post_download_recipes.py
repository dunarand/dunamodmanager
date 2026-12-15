"""Integration tests for auto-switch version on update with staging recipes and drift."""

import zipfile
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core import archive, metadata_limits
from dunamodmanager.core.config import config
from dunamodmanager.core.events import DownloadCompleted, ModVersionSwitched, event_bus
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.models.recipe import RecipeDriftResult, RecipeType, StagingRecipe
from dunamodmanager.core.services.post_download_service import PostDownloadScheduler


@pytest.fixture(autouse=True)
def scheduler_resources():
    with ExitStack() as cleanup:
        yield cleanup


@pytest.mark.parametrize("limit", ["archive", "installer"])
def test_auto_switch_refuses_recipe_input_before_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str, scheduler_resources: ExitStack
) -> None:
    staged = tmp_path / "staging"
    staged.mkdir()
    payload = staged / "payload.bin"
    payload.write_bytes(b"prior")
    path = tmp_path / "example_v2.0.0.zip"
    with zipfile.ZipFile(path, "w") as package:
        package.writestr("fomod/ModuleConfig.xml", b"<config/>")
        package.writestr("candidate.bin", b"new")
    if limit == "archive":
        monkeypatch.setattr(archive, "MAX_FILES", 1)
    else:
        monkeypatch.setattr(metadata_limits, "MAX_FOMOD_CONFIG_BYTES", 4)
    monkeypatch.setattr(config, "auto_switch_version_on_update", True)
    monkeypatch.setattr("dunamodmanager.core.staging.get_mod_staging_dir", lambda *a, **kw: staged)

    uid = _fixture_uid("archive-limit")
    manager = MagicMock()
    manager.get_local_mods.return_value = [
        {
            "mod_uid": uid,
            "title": "Example",
            "active_file": "example_v1.0.0.zip",
            "status": ModStatus.ENABLED,
        }
    ]
    manager.resolve_staging_recipe.return_value = StagingRecipe(
        game_id="test_game",
        mod_uid=uid,
        recipe_type=RecipeType.FOMOD,
    )
    manager.get_active_profile.return_value = {"profile_id": "fixture"}
    events = []
    unsub = event_bus.subscribe(ModVersionSwitched, events.append)
    scheduler_resources.callback(unsub)
    scheduler = PostDownloadScheduler(manager=manager)
    scheduler_resources.callback(scheduler.shutdown)
    event = DownloadCompleted(
        game_domain="test_game",
        mod_uid=uid,
        file_id="2",
        file_name=path.name,
        file_path=path,
        title="Example",
    )
    assert scheduler.handle_auto_version_switch(event) is False
    manager.stage_mod.assert_not_called()
    manager.set_active_version.assert_not_called()
    assert len(events) == 1 and not events[0].success
    assert ("too many files" if limit == "archive" else "size limit") in events[0].reason
    assert payload.read_bytes() == b"prior"
    assert set(staged.iterdir()) == {payload}


@pytest.fixture
def mock_recipe_manager():
    parent_1 = _fixture_uid("1001")
    mgr = MagicMock()
    mgr.get_local_mods.return_value = [
        {
            "mod_uid": parent_1,
            "title": "Core Framework",
            "active_file": "framework_v1.0.0.zip",
            "status": "Enabled",
            "all_files": ["framework_v1.0.0.zip", "framework_v1.1.0.zip"],
        }
    ]
    mgr.get_files_for_mod.return_value = [
        {"file_name": "framework_v1.0.0.zip", "category_id": 1, "version": "1.0.0"},
        {"file_name": "framework_v1.1.0.zip", "category_id": 1, "version": "1.1.0"},
    ]
    mgr.get_dependency_status.return_value = []
    mgr.set_active_version.return_value = {"status": "Enabled"}
    return mgr


def test_auto_switch_with_fomod_recipe(
    mock_recipe_manager, tmp_path, monkeypatch, scheduler_resources
):
    """When a FOMOD mod has an active recipe, auto-switch succeeds and replays choices."""
    scheduler = PostDownloadScheduler(manager=mock_recipe_manager)
    scheduler_resources.callback(scheduler.shutdown)
    monkeypatch.setattr(config, "auto_switch_version_on_update", True)

    mock_recipe_manager.get_mod_issues.return_value = {
        "is_fomod": True,
        "nested_archives": [],
        "has_deployable_files": True,
    }

    # Active FOMOD recipe
    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid=_fixture_uid("1001"),
        recipe_type=RecipeType.FOMOD,
        fomod_selections={"General": ["Core Features"]},
    )
    mock_recipe_manager.resolve_staging_recipe.return_value = recipe
    mock_recipe_manager.staging_recipe_service.evaluate_recipe_drift.return_value = (
        RecipeDriftResult(has_drift=False)
    )

    switched_events: list[ModVersionSwitched] = []
    unsub = event_bus.subscribe(ModVersionSwitched, lambda e: switched_events.append(e))
    scheduler_resources.callback(unsub)

    ev = DownloadCompleted(
        game_domain="test_game",
        mod_uid=_fixture_uid("1001"),
        file_id="2002",
        file_name="framework_v1.1.0.zip",
        file_path=tmp_path / "framework_v1.1.0.zip",
        title="Core Framework",
    )

    result = scheduler.handle_auto_version_switch(ev)
    assert result is True
    mock_recipe_manager.stage_mod.assert_called_once()
    mock_recipe_manager.set_active_version.assert_called_once()

    assert len(switched_events) == 1
    assert switched_events[0].success is True
    assert switched_events[0].recipe_drift is False


def test_auto_switch_with_variant_recipe(
    mock_recipe_manager, tmp_path, monkeypatch, scheduler_resources
):
    """When a mod with nested variants has an active recipe, auto-switch proceeds."""
    scheduler = PostDownloadScheduler(manager=mock_recipe_manager)
    scheduler_resources.callback(scheduler.shutdown)
    monkeypatch.setattr(config, "auto_switch_version_on_update", True)

    mock_recipe_manager.get_mod_issues.return_value = {
        "is_fomod": False,
        "nested_archives": ["Custom_Variant.zip", "Standard_Variant.zip"],
        "has_deployable_files": True,
    }

    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid=_fixture_uid("1001"),
        recipe_type=RecipeType.FILE_FILTER,
        root_subfolder="Custom_Variant",
    )
    mock_recipe_manager.resolve_staging_recipe.return_value = recipe
    mock_recipe_manager.staging_recipe_service.evaluate_recipe_drift.return_value = (
        RecipeDriftResult(has_drift=False)
    )

    switched_events: list[ModVersionSwitched] = []
    unsub = event_bus.subscribe(ModVersionSwitched, lambda e: switched_events.append(e))
    scheduler_resources.callback(unsub)

    ev = DownloadCompleted(
        game_domain="test_game",
        mod_uid=_fixture_uid("1001"),
        file_id="2002",
        file_name="framework_v1.1.0.zip",
        file_path=tmp_path / "framework_v1.1.0.zip",
        title="Core Framework",
    )

    result = scheduler.handle_auto_version_switch(ev)
    assert result is True
    mock_recipe_manager.set_active_version.assert_called_once()

    assert len(switched_events) == 1
    assert switched_events[0].success is True


def test_auto_switch_detects_recipe_drift(
    mock_recipe_manager, tmp_path, monkeypatch, scheduler_resources
):
    """When recipe drift is detected during auto-switch, it flags the event."""
    scheduler = PostDownloadScheduler(manager=mock_recipe_manager)
    scheduler_resources.callback(scheduler.shutdown)
    monkeypatch.setattr(config, "auto_switch_version_on_update", True)

    mock_recipe_manager.get_mod_issues.return_value = {
        "is_fomod": True,
        "nested_archives": [],
        "has_deployable_files": True,
    }

    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid=_fixture_uid("1001"),
        recipe_type=RecipeType.FOMOD,
        fomod_selections={"Step 1": ["Legacy Option"]},
    )
    mock_recipe_manager.resolve_staging_recipe.return_value = recipe
    mock_recipe_manager.staging_recipe_service.evaluate_recipe_drift.return_value = (
        RecipeDriftResult(
            has_drift=True,
            missing_fomod_options=["Legacy Option"],
        )
    )

    switched_events: list[ModVersionSwitched] = []
    unsub = event_bus.subscribe(ModVersionSwitched, lambda e: switched_events.append(e))
    scheduler_resources.callback(unsub)

    ev = DownloadCompleted(
        game_domain="test_game",
        mod_uid=_fixture_uid("1001"),
        file_id="2002",
        file_name="framework_v1.1.0.zip",
        file_path=tmp_path / "framework_v1.1.0.zip",
        title="Core Framework",
    )

    result = scheduler.handle_auto_version_switch(ev)
    assert result is True

    assert len(switched_events) == 1
    assert switched_events[0].success is True
    assert switched_events[0].recipe_drift is True
    assert "Legacy Option" in switched_events[0].drift_reason


@pytest.mark.gui
def test_versioning_actions_handles_drift_event():
    """Recipe drift produces a warning toast with its reason."""
    from dunamodmanager.gui.controllers.mod_actions.versioning import VersionActionsMixin

    class DummyVersioningController(VersionActionsMixin):
        def __init__(self, window: MagicMock) -> None:
            self.window = window
            self.toasts: list[str] = []

        def show_toast(self, message: str) -> None:
            self.toasts.append(message)

    mock_win = MagicMock()
    mock_win._get_mod_item_by_id.return_value = None
    controller = DummyVersioningController(mock_win)

    ev = ModVersionSwitched(
        game_id="test_game",
        mod_uid=_fixture_uid("1001"),
        title="Core Framework",
        new_file_name="framework_v1.1.0.zip",
        previous_file_name="framework_v1.0.0.zip",
        status="Enabled",
        success=True,
        recipe_drift=True,
        drift_reason="Option X was removed upstream",
    )

    controller._on_mod_version_switched(ev)
    assert len(controller.toasts) == 1
    assert "Option X was removed upstream" in controller.toasts[0]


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
