"""Test doubles for services used by bisection workflows."""

from typing import Any
from unittest.mock import MagicMock

from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.services.batch_mod_service import BatchResult
from dunamodmanager.core.services.dependency.facade import DependencyService


def bisector_manager_mock(
    mods: list[dict[str, Any]],
    dependencies: dict[str, list[str]] | None = None,
    tags: dict[str, list[str]] | None = None,
) -> MagicMock:
    manager = MagicMock(spec=ModManager)
    enabled_ids = {str(mod["mod_uid"]) for mod in mods if mod.get("is_enabled", True)}
    titles = {
        str(mod["mod_uid"]): str(mod.get("title") or mod.get("name") or mod["mod_uid"])
        for mod in mods
    }
    mod_tags = tags or {}

    manager.get_local_mods.side_effect = lambda game_name: [
        dict(mod, is_enabled=str(mod["mod_uid"]) in enabled_ids) for mod in mods
    ]
    manager.get_mod_title.side_effect = lambda game_id, mod_uid: titles.get(mod_uid, mod_uid)

    def enable(game_name: str, items: list[tuple[str, str, str]], **kwargs: Any) -> BatchResult:
        enabled_ids.update(item[0] for item in items)
        return BatchResult(items, [])

    def disable(game_name: str, items: list[tuple[str, str, str]], **kwargs: Any) -> BatchResult:
        enabled_ids.difference_update(item[0] for item in items)
        return BatchResult(items, [])

    def add_tags(game_name: str, mod_uids: list[str], tag_id: str) -> None:
        for mod_uid in mod_uids:
            mod_tags.setdefault(mod_uid, []).append(tag_id)

    manager.enable_mods_batch.side_effect = enable
    manager.disable_mods_batch.side_effect = disable
    manager.ensure_troubleshooting_tags.return_value = None
    manager.get_all_mod_tags.side_effect = lambda game_name, **kwargs: {
        mod_uid: [{"tag_id": tag_id} for tag_id in tag_ids] for mod_uid, tag_ids in mod_tags.items()
    }
    manager.add_mod_tags_batch.side_effect = add_tags

    manager.dependency_service = None
    if dependencies:
        service = dependency_service_mock()
        service.get_dependency_status.side_effect = lambda game_name, mod_uid: [
            {"effective_req_uid": dep_uid} for dep_uid in dependencies.get(mod_uid, [])
        ]
        service.get_core_mod_uids.return_value = set()
        manager.dependency_service = service

    return manager


def dependency_service_mock() -> MagicMock:
    service = MagicMock(spec=DependencyService)
    service.get_dependency_status.return_value = []
    service.get_dependency_statuses_batch.side_effect = lambda game, mod_uids: {
        mid: service.get_dependency_status(game, mid) for mid in mod_uids
    }
    return service
