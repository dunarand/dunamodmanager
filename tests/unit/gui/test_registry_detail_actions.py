"""Detail actions resolve registry state in workers and retain the selected parent."""

from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from dunamodmanager.core.models import ModSourceType
from dunamodmanager.gui.mod_details import properties_window


def test_origin_resolves_registry_in_worker_and_drops_closed_selection(monkeypatch):
    item = SimpleNamespace(mod_uid=str(uuid4()), url="https://example.invalid/stale")
    manager = SimpleNamespace(
        get_mod_browser_url=Mock(return_value="https://example.invalid/current")
    )
    view = SimpleNamespace(
        item=item, manager=manager, game_name="test_game", _load_generation=1, _cover_generation=1
    )
    pending, opened = [], []
    monkeypatch.setattr(properties_window, "run_in_background", lambda *args: pending.append(args))
    monkeypatch.setattr(properties_window, "open_url", opened.append)
    properties_window.ModPropertiesWindow._on_origin_clicked(view, None)
    manager.get_mod_browser_url.assert_not_called()
    task, success, _ = pending.pop()
    url = task()
    manager.get_mod_browser_url.assert_called_once_with("test_game", item.mod_uid)
    success(url)
    assert opened == ["https://example.invalid/current"]
    view._load_generation += 1
    success(url)
    assert len(opened) == 1


@pytest.mark.parametrize("source", [ModSourceType.GITHUB, ModSourceType.THUNDERSTORE])
def test_metadata_refresh_uses_registry_and_existing_uuid(monkeypatch, source):
    module = properties_window
    cls = properties_window.ModPropertiesWindow
    uid = str(uuid4())
    item = SimpleNamespace(
        mod_uid=uid, title="Test Mod", is_thunderstore=source == ModSourceType.THUNDERSTORE
    )
    summary = SimpleNamespace(description="refreshed", picture_url="")
    manager = SimpleNamespace(
        db=SimpleNamespace(get_mod_metadata=Mock(return_value=None)),
        get_mod_identity=Mock(return_value=SimpleNamespace(source=source)),
        get_mod_browser_url=Mock(return_value="https://example.invalid/current"),
        fetch_github_repo_summary=Mock(return_value=summary),
        fetch_thunderstore_package_summary=Mock(return_value=summary),
        github_service=SimpleNamespace(save_summary_to_db=Mock()),
        thunderstore_service=SimpleNamespace(save_summary_to_db=Mock()),
    )
    view = SimpleNamespace(
        item=item,
        manager=manager,
        game_name="test_game",
        _load_generation=1,
        _cover_generation=1,
        btn_refresh_meta=Mock(),
        _show_toast=Mock(),
    )
    pending = []
    monkeypatch.setattr(module, "run_in_background", lambda *args: pending.append(args))
    monkeypatch.setattr(module.config, "get_active_game_id", lambda: "test_game")
    cls._on_refresh_github_metadata_clicked(view)
    manager.get_mod_identity.assert_not_called()
    task, success, _ = pending.pop()
    result = task()
    if source == ModSourceType.GITHUB:
        assert result == (summary, None)
        assert manager.github_service.save_summary_to_db.call_args.kwargs["preserve_existing"]
    else:
        assert result is summary
    service = (
        manager.github_service if source == ModSourceType.GITHUB else manager.thunderstore_service
    )
    assert service.save_summary_to_db.call_args.kwargs["mod_uid"] == uid
    assert service.save_summary_to_db.call_args.kwargs["custom_name"] == "Test Mod"
    view._load_generation += 1
    view._cover_generation += 1
    view.btn_refresh_meta.reset_mock()
    success(summary)
    view.btn_refresh_meta.set_sensitive.assert_not_called()
    assert not hasattr(item, "description")
