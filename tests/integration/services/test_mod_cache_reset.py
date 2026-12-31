"""Offline ownership across the all-games cache reset."""

from copy import deepcopy
from unittest.mock import MagicMock
from zipfile import ZipFile

import requests

from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models import ModSourceType, ProviderModReference
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services import mod_metadata_sync


def test_deployed_library_survives_reset_refresh_and_restart(
    tmp_path, test_plugin, monkeypatch, request
):
    other = deepcopy(test_plugin)
    other.domain_name = other.game_id = "other_game"
    other.deployment_root = tmp_path / "other_root"
    other.deployment_root.mkdir()
    plugin_registry.register(other)
    games = (test_plugin, other)
    manager = ModManager()
    request.addfinalizer(manager.close)
    expected = {}
    for plugin in games:
        game = plugin.domain_name
        archive = tmp_path / f"{game}.zip"
        with ZipFile(archive, "w") as zf:
            zf.writestr("local.txt", game)
        uid = manager.offsite_service.ingest_from_path(game, archive, custom_name="Chosen Name")
        expected[game] = {uid: ("Chosen Name", archive.name, "local.txt")}
        manager.db.save_categories(game, [{"category_id": 1, "name": "Sample"}])

    game = test_plugin.domain_name
    filename = "Sample-101-1-0-1700000000.zip"
    archive = manager.config.get_game_download_dir(game) / filename
    with ZipFile(archive, "w") as zf:
        zf.writestr("provider.txt", game)
    uid = manager.db.identities.get_or_create(
        ProviderModReference(game, ModSourceType.NEXUS, "101")
    ).mod_uid
    manager.db.save_mod_metadata(game, uid, {"name": "Provider Mod", "version": "1.0"})
    manager.db.save_mod_files(
        game, uid, [{"file_id": 555, "name": "Provider Mod", "category_id": 1}], []
    )
    manager.db.save_downloaded_archive(game, uid, "555", filename, archive.stat().st_size, "")
    manager.db.save_local_file(game, uid, filename, "Downloaded")
    expected[game][uid] = ("Provider Mod", filename, "provider.txt")

    def check_enabled(current):
        for plugin in games:
            game = plugin.domain_name
            rows = current.get_local_mods(game)
            assert {row["mod_uid"] for row in rows} == set(expected[game])
            for row in rows:
                title, name, payload = expected[game][row["mod_uid"]]
                assert (row["title"], row["active_file_name"], row["active_status"]) == (
                    title,
                    name,
                    "Enabled",
                )
                assert (plugin.deployment_root / payload).read_text() == game

    for plugin in games:
        game = plugin.domain_name
        for uid, (title, name, _) in expected[game].items():
            manager.enable_mod(game, uid, title, name)
    check_enabled(manager)
    manager.reset_mods_db()
    for plugin in games:
        assert manager.db.get_category_name(plugin.domain_name, 1) is None
    check_enabled(manager)

    client = MagicMock()
    for call in (client.get_game_info, client.get_mods_batch, client.get_mod, client.get_mod_files):
        call.side_effect = requests.ConnectionError("offline")
    monkeypatch.setattr(mod_metadata_sync, "NexusAPIClient", lambda: client)
    for plugin in games:
        mod_metadata_sync.parse_and_fetch_mods(plugin.domain_name, force_fetch=True)
    assert client.get_mods_batch.called
    check_enabled(manager)
    manager.db.close()

    reopened = ModManager()
    request.addfinalizer(reopened.close)
    check_enabled(reopened)
    for plugin in games:
        game = plugin.domain_name
        for row in reopened.get_local_mods(game):
            uid = row["mod_uid"]
            reopened.disable_mod(game, uid, row["title"], row["active_file_name"])
            payload = plugin.deployment_root / expected[game][uid][2]
            assert not payload.exists() and not payload.is_symlink()
        disabled = reopened.get_local_mods(game)
        assert len(disabled) == len(expected[game])
        assert all(row["active_status"] == "Disabled" for row in disabled)
    reopened.db.close()
