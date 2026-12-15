"""
Unit tests for specialized domain services (ModService, DependencyService,
ProfileService, UpdateService).
"""

from unittest.mock import MagicMock, patch

from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.services.batch_mod_service import BatchModService, BatchResult
from dunamodmanager.core.services.dependency import DependencyService
from dunamodmanager.core.services.game_launcher_service import GameLauncherService
from dunamodmanager.core.services.mod_service import ModService
from dunamodmanager.core.services.nexus_service import NexusService
from dunamodmanager.core.services.profile_service import ProfileService
from dunamodmanager.core.services.update_service import UpdateService


def test_dependency_service_framework_scoring(tmp_path, request):
    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "testgame", "100")
    parent_2 = _mod_identity(db, "testgame", "101")
    mock_api = MagicMock()
    dep_svc = DependencyService(db, mock_api)
    game_id = "testgame"

    # Test keyword matching for Core / Framework
    score_cet = dep_svc.calculate_framework_score(
        game_name=game_id,
        mod_uid=parent_1,
        title="Core Script Extender",
        category_name="Utilities",
        in_degree=5,
        out_degree=0,
    )
    assert score_cet > 50.0

    score_regular = dep_svc.calculate_framework_score(
        game_name=game_id,
        mod_uid=parent_2,
        title="Cool Jacket Reskin",
        category_name="Clothing",
        in_degree=0,
        out_degree=2,
    )
    assert score_regular < 0.0

    # Test explicit override
    db.requirements.set_framework_override(game_id, parent_2, tier=True)
    score_overridden = dep_svc.calculate_framework_score(
        game_name=game_id,
        mod_uid=parent_2,
        title="Cool Jacket Reskin",
    )
    assert score_overridden >= 1000.0


def test_dependency_service_optional_matching(tmp_path, request):
    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    mock_api = MagicMock()
    dep_svc = DependencyService(db, mock_api)

    assert dep_svc.is_notes_matching_optional("Optional for HD textures") is True
    assert dep_svc.is_notes_matching_optional("Suggested enhancement") is True
    assert dep_svc.is_notes_matching_optional("Recommended preset") is True
    assert dep_svc.is_notes_matching_optional("Hard requirement, must install") is False
    assert dep_svc.is_notes_matching_optional(None) is False


def test_profile_service(tmp_path, request):
    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    prof_svc = ProfileService(db)
    game_id = "test_game"

    prof_svc.create_profile(game_id, "p1", "Profile 1")
    prof_svc.create_profile(game_id, "p2", "Profile 2")

    profiles = prof_svc.get_profiles(game_id)
    assert len(profiles) == 2

    prof_svc.activate_profile(game_id, "p1")
    active = prof_svc.get_active_profile(game_id)
    assert active is not None
    assert active["profile_id"] == "p1"

    # Save loadout
    local_mods = [
        {"mod_uid": parent_1, "file_name": "mod1.zip", "status": "Enabled"},
        {"mod_uid": parent_2, "file_name": "mod2.zip", "status": "Downloaded"},
    ]
    prof_svc.save_current_loadout_to_profile(game_id, "p1", local_mods)
    states = prof_svc.get_profile_states(game_id, "p1")
    assert "mod1.zip" in states
    assert states["mod1.zip"]["status"] == "Enabled"


def test_update_service(tmp_path, request):
    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    mock_api = MagicMock()
    upd_svc = UpdateService(db, mock_api)
    mod_uid = _mod_identity(db, "test_game", "100")
    game_id = "test_game"

    assert upd_svc.is_update_ignored(game_id, mod_uid) is False
    upd_svc.set_update_ignored(game_id, mod_uid, ignored_version="2.0")
    assert upd_svc.is_update_ignored(game_id, mod_uid, candidate_version="2.0") is True
    assert upd_svc.is_update_ignored(game_id, mod_uid, candidate_version="2.1") is False


def test_batch_service_extract_mod_triple():
    mod_uid = _fixture_uid("batch-dict")
    item = {"mod_uid": mod_uid, "title": "Test Mod", "file_name": "test.zip"}
    assert BatchModService.extract_mod_triple(item) == (mod_uid, "Test Mod", "test.zip")


def test_nexus_service_batch_mod_action(tmp_path, request):
    mock_client = MagicMock()
    mock_client.endorse_mod.side_effect = [
        {"message": "Endorsed"},
        RuntimeError("API error"),
    ]
    mock_client.abstain_mod.return_value = {"message": "Abstained"}
    mock_client.track_mod.return_value = {"message": "Tracked"}
    mock_client.untrack_mod.return_value = {"message": "Untracked"}

    db = DatabaseManager(tmp_path / "actions.sqlite")
    request.addfinalizer(db.close)
    first = _mod_identity(db, "test_game", "101")
    second = _mod_identity(db, "test_game", "102")
    svc = NexusService(db, lambda: mock_client)

    # Endorse batch: 1 success, 1 fail
    s, f, last_err = svc.batch_mod_action("test_game", [first, second], "endorse")
    assert s == 1
    assert f == 1
    assert "API error" in (last_err or "")
    assert mock_client.endorse_mod.call_count == 2

    # Abstain batch
    s, f, last_err = svc.batch_mod_action("test_game", [first], "abstain")
    assert s == 1 and f == 0 and last_err is None

    # Track batch
    s, f, last_err = svc.batch_mod_action("test_game", [first], "track")
    assert s == 1 and f == 0 and last_err is None

    # Untrack batch
    s, f, last_err = svc.batch_mod_action("test_game", [first], "untrack")
    assert s == 1 and f == 0 and last_err is None


def test_nexus_service_invalid_action():
    import pytest

    svc = NexusService(MagicMock())
    with pytest.raises(ValueError, match="Unsupported action_type"):
        svc.batch_mod_action("test_game", [_fixture_uid("invalid")], "invalid_action")


def test_game_launcher_service_detect_steam_app_id(tmp_path):
    svc = GameLauncherService()

    with patch("dunamodmanager.core.steam.find_steam_app_by_path") as mock_find:
        mock_find.return_value = {"appid": 1091500}
        assert svc._detect_steam_app_id(tmp_path) == "1091500"

        mock_find.return_value = None
        assert svc._detect_steam_app_id(tmp_path) is None

        mock_find.side_effect = RuntimeError("Steam error")
        assert svc._detect_steam_app_id(tmp_path) is None


def test_game_launcher_service_launch_direct(tmp_path):
    svc = GameLauncherService()
    exe = tmp_path / "game"
    exe.write_text("#!/bin/sh\nexit 0\n")
    exe.chmod(0o755)

    from dunamodmanager.core.plugins.base import BaseGamePlugin

    mock_plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=tmp_path,
        launch_method="direct",
        preferred_exe=exe.name,
        exe_names=[exe.name],
    )

    with (
        patch(
            "dunamodmanager.core.services.game_launcher_service.plugin_registry.get_plugin",
            return_value=mock_plugin,
        ),
        patch("dunamodmanager.core.services.game_launcher_service.subprocess.Popen") as mock_popen,
    ):
        svc.launch_game("testgame")
        mock_popen.assert_called_once_with([str(exe)], cwd=str(tmp_path))


def test_mod_service_calculate_mod_sizes(tmp_path, request):
    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir(parents=True)
    f1 = dl_dir / "mod_v1.zip"
    f1.write_bytes(b"12345678")

    staged_dir = tmp_path / "staged" / "Test Game" / parent_1 / "Test Mod"
    staged_dir.mkdir(parents=True)
    (staged_dir / "sub").mkdir(parents=True)
    (staged_dir / "file1.bin").write_bytes(b"abcdef")
    (staged_dir / "sub" / "file2.bin").write_bytes(b"xyz")

    mock_cfg = MagicMock()
    mock_cfg.get_game_download_dir.return_value = dl_dir
    mod_svc = ModService(db, config_provider=lambda: mock_cfg)

    with patch(
        "dunamodmanager.core.services.mod_service.get_mod_staging_dir", return_value=staged_dir
    ):
        files = [{"file_name": "mod_v1.zip"}, {"file_name": "non_existent.zip"}]
        archive_size, staged_size = mod_svc.calculate_mod_sizes(
            game_name="Test Game",
            mod_uid=parent_1,
            title="Test Mod",
            files=files,
            active_status="Enabled",
        )
        assert archive_size == 8
        assert staged_size == 9


def test_batch_result_dataclass_contract():
    res = BatchResult(
        successful=["mod1"],
        failed=[("mod2", RuntimeError("fail"))],
        replaced={"mod1": ["old.zip"]},
    )
    assert len(res) == 2
    successful, failed = res
    assert successful == ["mod1"]
    assert len(failed) == 1
    assert res[0] == ["mod1"]
    assert res[1] == [("mod2", failed[0][1])]
    assert res.replaced == {"mod1": ["old.zip"]}
    assert res[2] == {"mod1": ["old.zip"]}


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
