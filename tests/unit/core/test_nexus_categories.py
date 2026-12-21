"""Game-scoped category catalogues survive provider failures and cached metadata."""

import errno
from contextlib import closing
from unittest.mock import Mock

import pytest
import requests

from dunamodmanager.core.config import config
from dunamodmanager.core.models import ModSourceType, ProviderModReference
from dunamodmanager.core.services import mod_metadata_sync
from dunamodmanager.core.services.nexus_service import NexusService
from dunamodmanager.core.services.nxm_service import NxmService
from dunamodmanager.core.services.offsite_service import OffsiteModService
from tests.integration.identity_helpers import local_mod_identity
from tests.nexus_payloads import nexus_file as mod_file
from tests.nexus_payloads import nexus_metadata as mod_metadata


@pytest.mark.parametrize("cached_metadata", [False, True])
def test_browser_download_resolves_categories_for_each_game(
    isolated_db, monkeypatch, cached_metadata
):
    db = isolated_db
    monkeypatch.setattr(config, "auto_fetch_requirements_on_download", False)
    api = Mock()
    api.get_mod.return_value = mod_metadata(category_id=17)
    api.get_mod_files.return_value = {
        "files": [mod_file(file_id=42, file_name="test-mod.zip")],
        "file_updates": [],
    }
    api.get_download_link.return_value = [{"URI": "https://example.test/mod.zip"}]
    api.get_game_info.side_effect = lambda game: {
        "categories": [{"category_id": 17, "name": f"{game} category"}]
    }
    queue = Mock()
    on_error = Mock()
    with closing(NxmService(db, api=api, downloader=queue)) as service:
        for game in ("test_game", "other_game"):
            if cached_metadata:
                identity = db.identities.get_or_create(
                    ProviderModReference(game, ModSourceType.NEXUS, "100")
                )
                db.save_mod_metadata(game, identity.mod_uid, api.get_mod.return_value)
            service.handle_nxm_url(f"nxm://{game}/mods/100/files/42", on_error=on_error)
            assert db.get_category_name(game, 17) == f"{game} category"
            assert db.get_category_name(game, 1) is None
        # A second file for an existing mod reuses the cached catalogue.
        service.handle_nxm_url("nxm://test_game/mods/100/files/42", on_error=on_error)
    on_error.assert_not_called()
    assert queue.queue_download.call_count == 3
    assert api.get_game_info.call_count == 2
    assert api.get_mod.call_count == (0 if cached_metadata else 2)


def test_missing_category_is_repaired_in_existing_catalogue(isolated_db):
    db = isolated_db
    db.save_categories("test_game", [{"category_id": 1, "name": "Cached"}])
    api = Mock()
    api.get_game_info.return_value = {"categories": [{"category_id": 17, "name": "Gameplay"}]}
    NexusService(db, lambda: api).ensure_game_categories("test_game", 17)
    assert db.get_category_name("test_game", 17) == "Gameplay"
    assert db.get_category_name("test_game", 1) == "Cached"


@pytest.mark.parametrize(
    "response",
    [
        None,
        {},
        {"categories": []},
        {"categories": "invalid"},
        {"categories": [{"category_id": 17, "name": "Updated"}, None]},
        {"categories": [{"category_id": True, "name": "Invalid ID"}]},
        {"categories": [{"category_id": 17, "name": " "}]},
    ],
)
def test_invalid_catalogue_preserves_cached_names(isolated_db, response):
    db = isolated_db
    db.save_categories("test_game", [{"category_id": 17, "name": "Saved"}])
    api = Mock()
    api.get_game_info.return_value = response
    NexusService(db, lambda: api).ensure_game_categories("test_game", force=True)
    assert db.get_game_categories("test_game") == [(17, "Saved")]


@pytest.mark.parametrize(
    "error",
    [requests.ConnectionError("offline"), requests.Timeout("timeout")],
)
def test_category_network_failure_does_not_block_download(isolated_db, error):
    api = Mock()
    api.get_mod.return_value = mod_metadata(category_id=17)
    api.get_mod_files.return_value = {
        "files": [mod_file(file_id=42, file_name="test-mod.zip")],
        "file_updates": [],
    }
    api.get_download_link.return_value = [{"URI": "https://example.test/mod.zip"}]
    api.get_game_info.side_effect = error
    queue = Mock()
    on_error = Mock()
    with closing(NxmService(isolated_db, api=api, downloader=queue)) as service:
        service.handle_nxm_url("nxm://test_game/mods/100/files/42", on_error=on_error)
    on_error.assert_not_called()
    queue.queue_download.assert_called_once()
    identity = isolated_db.identities.get_by_provider(
        ProviderModReference("test_game", ModSourceType.NEXUS, "100")
    )
    assert identity is not None
    assert isolated_db.get_mod_metadata("test_game", identity.mod_uid)["category_id"] == 17


@pytest.mark.parametrize("error_number", [errno.ENOSPC, errno.EACCES])
def test_catalogue_storage_failure_is_retried(isolated_db, monkeypatch, error_number):
    db = isolated_db
    db.save_categories("test_game", [{"category_id": 17, "name": "Saved"}])
    api = Mock()
    api.get_game_info.return_value = {"categories": [{"category_id": 17, "name": "Updated"}]}
    service = NexusService(db, lambda: api)
    with monkeypatch.context() as scoped:
        scoped.setattr(db, "save_categories", Mock(side_effect=OSError(error_number, "failed")))
        service.ensure_game_categories("test_game", force=True)
    assert db.get_category_name("test_game", 17) == "Saved"
    service.ensure_game_categories("test_game", force=True)
    assert db.get_category_name("test_game", 17) == "Updated"


def test_refresh_repairs_catalogue_without_refetching_cached_mods(
    isolated_db, monkeypatch, tmp_path
):
    db = isolated_db
    game = "test_game"
    identity = db.identities.get_or_create(ProviderModReference(game, ModSourceType.NEXUS, "100"))
    db.save_mod_metadata(game, identity.mod_uid, mod_metadata(category_id=17))
    monkeypatch.setattr(config, "db_path", db.db_path)
    monkeypatch.setattr(config, "get_game_download_dir", lambda _: tmp_path)
    api = Mock()
    api.get_game_info.return_value = {"categories": [{"category_id": 17, "name": "Gameplay"}]}
    monkeypatch.setattr(mod_metadata_sync, "NexusAPIClient", lambda: api)
    mod_metadata_sync.parse_and_fetch_mods(game)
    assert db.get_category_name(game, 17) == "Gameplay"
    api.get_mod.assert_not_called()
    api.get_game_info.reset_mock()
    mod_metadata_sync.parse_and_fetch_mods(game)
    api.get_game_info.assert_not_called()


def test_linking_local_mod_to_nexus_loads_its_category(isolated_db, monkeypatch):
    api = Mock()
    api.get_mod.return_value = mod_metadata(category_id=17)
    api.get_game_info.return_value = {"categories": [{"category_id": 17, "name": "Gameplay"}]}
    api.__enter__ = Mock(return_value=api)
    api.__exit__ = Mock(return_value=False)
    monkeypatch.setattr("dunamodmanager.core.services.offsite_service.NexusAPIClient", lambda: api)
    identity = local_mod_identity(isolated_db, "test_game")
    service = OffsiteModService(isolated_db)
    result = service.update_offsite_metadata(
        "test_game",
        identity.mod_uid,
        name="Local Mod",
        version="1",
        author="Author",
        category_id=0,
        description="Description",
        custom_url="https://www.nexusmods.com/test_game/mods/100",
    )
    assert result is not None
    assert result[1]["category_name"] == "Gameplay"
    assert isolated_db.get_category_name("test_game", 17) == "Gameplay"
