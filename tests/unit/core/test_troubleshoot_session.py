"""Unit tests for TroubleshootingSessionManager and snapshot restore."""

from unittest.mock import MagicMock

from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.services.batch_mod_service import BatchResult
from dunamodmanager.core.troubleshooting.session import (
    ModSnapshot,
    ModSnapshotEntry,
    TroubleshootingSessionManager,
)


def test_session_start_and_navigation():
    """Verify session lifecycle and history stack push/pop."""
    mock_mgr = MagicMock()
    mock_mgr.get_local_mods.return_value = [
        {
            "mod_uid": "2083affc-e827-5049-84f5-f62d6af5638d",
            "title": "Mod One",
            "is_enabled": True,
            "file_name": "mod1.zip",
        },
        {
            "mod_uid": "6edc24a9-c96f-5312-b38c-ac2ea002d118",
            "title": "Mod Two",
            "is_enabled": False,
            "file_name": "mod2.zip",
        },
    ]

    session = TroubleshootingSessionManager()
    assert session.is_active is False

    snap = session.start_session("test_game", mock_mgr, entry_step="step_1")
    assert session.is_active is True
    assert session.game_id == "test_game"
    assert session.get_current_step() == "step_1"
    assert len(snap.mods) == 2
    assert snap.mods["2083affc-e827-5049-84f5-f62d6af5638d"].is_enabled is True
    assert snap.mods["6edc24a9-c96f-5312-b38c-ac2ea002d118"].is_enabled is False

    # Stack navigation
    assert session.can_go_back() is False
    session.push_step("step_2")
    assert session.get_current_step() == "step_2"
    assert session.can_go_back() is True

    session.push_step("step_3")
    assert session.get_current_step() == "step_3"

    popped = session.pop_step()
    assert popped == "step_2"
    assert session.get_current_step() == "step_2"

    popped2 = session.pop_step()
    assert popped2 == "step_1"
    assert session.can_go_back() is False


def test_session_snapshot_restore():
    """Verify 1-click snapshot restore re-enables and disables shifted mods."""
    mock_mgr = MagicMock()
    # Initial state: mod1 enabled, mod2 disabled
    mock_mgr.get_local_mods.return_value = [
        {
            "mod_uid": "2083affc-e827-5049-84f5-f62d6af5638d",
            "title": "Mod One",
            "is_enabled": True,
            "file_name": "mod1.zip",
        },
        {
            "mod_uid": "6edc24a9-c96f-5312-b38c-ac2ea002d118",
            "title": "Mod Two",
            "is_enabled": False,
            "file_name": "mod2.zip",
        },
    ]

    session = TroubleshootingSessionManager()
    session.start_session("test_game", mock_mgr)

    # State shifted during troubleshooting: mod1 disabled, mod2 enabled
    mock_mgr.get_local_mods.return_value = [
        {
            "mod_uid": "2083affc-e827-5049-84f5-f62d6af5638d",
            "title": "Mod One",
            "is_enabled": False,
            "file_name": "mod1.zip",
        },
        {
            "mod_uid": "6edc24a9-c96f-5312-b38c-ac2ea002d118",
            "title": "Mod Two",
            "is_enabled": True,
            "file_name": "mod2.zip",
        },
    ]

    mock_mgr.enable_mods_batch.return_value = BatchResult(
        successful=[("2083affc-e827-5049-84f5-f62d6af5638d", "Mod One", "mod1.zip")],
        failed=[],
    )
    mock_mgr.disable_mods_batch.return_value = BatchResult(
        successful=[("6edc24a9-c96f-5312-b38c-ac2ea002d118", "Mod Two", "mod2.zip")],
        failed=[],
    )

    result = session.restore_snapshot(mock_mgr)
    assert result.restored_count == 2
    assert result.error_count == 0
    assert len(result.failed_items) == 0

    # Verify calls
    mock_mgr.enable_mods_batch.assert_called_once()
    mock_mgr.disable_mods_batch.assert_called_once()

    args_enable, _ = mock_mgr.enable_mods_batch.call_args
    assert args_enable[0] == "test_game"
    assert args_enable[1] == [("2083affc-e827-5049-84f5-f62d6af5638d", "Mod One", "mod1.zip")]

    args_disable, _ = mock_mgr.disable_mods_batch.call_args
    assert args_disable[0] == "test_game"
    assert args_disable[1] == [("6edc24a9-c96f-5312-b38c-ac2ea002d118", "Mod Two", "mod2.zip")]


def test_session_end_with_restore():
    """Verify ending session cleans up state and optionally restores."""
    mock_mgr = MagicMock()
    mock_mgr.get_local_mods.return_value = [
        {
            "mod_uid": "aa28c91d-6eaa-5f16-9034-419d9585236d",
            "title": "M1",
            "is_enabled": True,
            "file_name": "m1.zip",
        }
    ]
    mock_mgr.enable_mods_batch.return_value = BatchResult([], [])
    mock_mgr.disable_mods_batch.return_value = BatchResult([], [])

    session = TroubleshootingSessionManager()
    session.start_session("test_game", mock_mgr)
    assert session.is_active is True

    session.end_session(restore=True, manager=mock_mgr)
    assert session.is_active is False
    assert session.snapshot is None
    assert len(session.history_stack) == 0


def test_mod_snapshot_serialization():
    """Verify ModSnapshot serialization to/from dictionary."""
    snap = ModSnapshot(game_id="test_game")
    d = snap.to_dict()
    assert d["game_id"] == "test_game"
    restored = ModSnapshot.from_dict(d)
    assert restored.game_id == "test_game"


def test_snapshot_capture_and_restore_with_scanner_group_format():
    """Verify snapshot correctly captures and restores realistic scanner mod group dicts."""
    from dunamodmanager.core.models.enums import ModStatus

    mock_mgr = MagicMock()
    # Initial state: mod100 enabled, mod200 disabled in realistic scanner group format
    mock_mgr.get_local_mods.return_value = [
        {
            "mod_uid": "6dcf3a00-ca67-5330-b45d-a0288305979e",
            "title": "Core Framework",
            "status": "1 Enabled",
            "active_status": ModStatus.ENABLED,
            "active_file_name": "framework_v1.zip",
            "files": [{"file_name": "framework_v1.zip", "status": ModStatus.ENABLED}],
        },
        {
            "mod_uid": "ff716cc2-9b3b-5723-b580-64a9d0b232e7",
            "title": "CompilerTool",
            "status": "1 Disabled",
            "active_status": ModStatus.DISABLED,
            "active_file_name": "compiler_tool_v1.zip",
            "files": [{"file_name": "compiler_tool_v1.zip", "status": ModStatus.DISABLED}],
        },
    ]

    session = TroubleshootingSessionManager()
    snap = session.start_session("test_game", mock_mgr)

    assert len(snap.mods) == 2
    assert snap.mods["6dcf3a00-ca67-5330-b45d-a0288305979e"].is_enabled is True
    assert snap.mods["6dcf3a00-ca67-5330-b45d-a0288305979e"].file_name == "framework_v1.zip"
    assert snap.mods["ff716cc2-9b3b-5723-b580-64a9d0b232e7"].is_enabled is False
    assert snap.mods["ff716cc2-9b3b-5723-b580-64a9d0b232e7"].file_name == "compiler_tool_v1.zip"

    # Now simulate mod100 being disabled during bisection
    mock_mgr.get_local_mods.return_value = [
        {
            "mod_uid": "6dcf3a00-ca67-5330-b45d-a0288305979e",
            "title": "Core Framework",
            "status": "1 Disabled",
            "active_status": ModStatus.DISABLED,
            "active_file_name": "framework_v1.zip",
            "files": [{"file_name": "framework_v1.zip", "status": ModStatus.DISABLED}],
        },
        {
            "mod_uid": "ff716cc2-9b3b-5723-b580-64a9d0b232e7",
            "title": "CompilerTool",
            "status": "1 Disabled",
            "active_status": ModStatus.DISABLED,
            "active_file_name": "compiler_tool_v1.zip",
            "files": [{"file_name": "compiler_tool_v1.zip", "status": ModStatus.DISABLED}],
        },
    ]

    mock_mgr.enable_mods_batch.return_value = BatchResult(
        successful=[("6dcf3a00-ca67-5330-b45d-a0288305979e", "Core Framework", "framework_v1.zip")],
        failed=[],
    )

    result = session.restore_snapshot(mock_mgr)
    assert result.restored_count == 1
    assert result.error_count == 0

    mock_mgr.enable_mods_batch.assert_called_once()
    args_enable, _ = mock_mgr.enable_mods_batch.call_args
    assert len(args_enable[1]) == 1
    assert args_enable[1][0] == (
        "6dcf3a00-ca67-5330-b45d-a0288305979e",
        "Core Framework",
        "framework_v1.zip",
    )


def test_snapshot_capture_and_restore_handles_missing_current_mod():
    """Verify capture and restore support 'id' key and recover mods missing from get_local_mods."""

    mock_mgr = MagicMock()
    # Snapshot identities use explicit permanent parent UUIDs.
    mock_mgr.get_local_mods.return_value = [
        {
            "mod_uid": "71414672-2834-5f56-a944-3f513119c1ca",
            "title": "Alpha Mod",
            "is_enabled": True,
            "file_name": "alpha.zip",
            "status": "enabled",
        },
        {
            "mod_uid": "ec4ed176-445e-5f12-8f1f-cf66d4c100b3",
            "title": "Beta Mod",
            "is_enabled": False,
            "file_name": "beta.zip",
            "status": "disabled",
        },
    ]

    session = TroubleshootingSessionManager()
    snap = session.start_session("test_game", mock_mgr)

    assert "71414672-2834-5f56-a944-3f513119c1ca" in snap.mods
    assert snap.mods["71414672-2834-5f56-a944-3f513119c1ca"].is_enabled is True
    assert "ec4ed176-445e-5f12-8f1f-cf66d4c100b3" in snap.mods
    assert snap.mods["ec4ed176-445e-5f12-8f1f-cf66d4c100b3"].is_enabled is False

    # Simulate: mod_alpha disabled during bisection and missing from get_local_mods
    mock_mgr.get_local_mods.return_value = [
        {
            "mod_uid": "ec4ed176-445e-5f12-8f1f-cf66d4c100b3",
            "title": "Beta Mod",
            "is_enabled": False,
            "file_name": "beta.zip",
        },
    ]

    mock_mgr.enable_mods_batch.return_value = BatchResult(
        successful=[("71414672-2834-5f56-a944-3f513119c1ca", "Alpha Mod", "alpha.zip")],
        failed=[],
    )

    result = session.restore_snapshot(mock_mgr)
    assert result.restored_count == 1
    assert result.error_count == 0
    # Must have attempted to re-enable mod_alpha despite it missing from current_mods map
    mock_mgr.enable_mods_batch.assert_called_once()
    args_enable = mock_mgr.enable_mods_batch.call_args[0]
    assert args_enable[1][0][0] == "71414672-2834-5f56-a944-3f513119c1ca"


def test_snapshot_restore_fallback_staging_recovery(tmp_path):
    """Restore staged files with the active profile's order and conflict context."""
    from types import SimpleNamespace
    from unittest.mock import patch

    mock_mgr = MagicMock()
    mock_mgr.db.profiles.get_active_profile.return_value = {"profile_id": "profile_1"}
    mock_mgr.db.deploy_order.get_mod_tier_info.return_value = {"tier": "TAIL", "order_index": 9000}
    mock_mgr.db.tools.get_tools_for_mod.return_value = []
    mock_mgr.get_local_mods.return_value = [
        {
            "mod_uid": "fe8f3c7d-ad86-5274-918c-9d152ca6c2bb",
            "title": "Failed Mod",
            "is_enabled": False,
            "file_name": "missing_archive.zip",
        },
    ]

    session = TroubleshootingSessionManager()
    snap = ModSnapshot(
        game_id="test_game",
        mods={
            "fe8f3c7d-ad86-5274-918c-9d152ca6c2bb": ModSnapshotEntry(
                mod_uid="fe8f3c7d-ad86-5274-918c-9d152ca6c2bb",
                title="Failed Mod",
                file_name="missing_archive.zip",
                is_enabled=True,
                status="enabled",
            )
        },
    )
    session.snapshot = snap
    session.game_id = "test_game"
    session.is_active = True

    # Batch enable fails (e.g. archive not found in downloads)
    mock_mgr.enable_mods_batch.return_value = BatchResult(
        successful=[],
        failed=[
            (
                ("fe8f3c7d-ad86-5274-918c-9d152ca6c2bb", "Failed Mod", "missing_archive.zip"),
                FileNotFoundError("Missing"),
            )
        ],
    )

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    (staging_dir / ".dmm_staged").write_text("missing_archive.zip")
    deployment_root = tmp_path / "game"
    deployment_root.mkdir()
    plugin = SimpleNamespace(
        deployment_root=deployment_root,
        deploy_order=SimpleNamespace(
            enabled=True,
            is_sequential_strategy=False,
            is_bethesda_strategy=False,
            is_manifest_strategy=True,
        ),
    )

    with (
        patch("dunamodmanager.core.staging.build_staging_index", return_value=None),
        patch(
            "dunamodmanager.core.staging.get_mod_staging_dir",
            return_value=staging_dir,
        ),
        patch(
            "dunamodmanager.core.staging.stage_mod",
            return_value=[],
        ) as mock_stage_mod,
        patch("dunamodmanager.core.plugins.plugin_registry.get_plugin", return_value=plugin),
        patch(
            "dunamodmanager.core.services.manifest.sync_service.ManifestSyncService",
        ) as manifest_service,
    ):
        res = session.restore_snapshot(mock_mgr)
        assert res.restored_count == 1
        assert res.error_count == 0
        mock_stage_mod.assert_called_once_with(
            staging_dir,
            deployment_root,
            plugin=plugin,
            order_index=9000,
            conflict_service=mock_mgr.conflict_service,
            game_id="test_game",
            profile_id="profile_1",
            tier="TAIL",
            is_isolated_tool=False,
        )
        mock_mgr.db.update_local_file_status.assert_called_once_with(
            "test_game", "missing_archive.zip", ModStatus.ENABLED
        )
        manifest_service.return_value.sync_manifest.assert_called_once_with(
            plugin, profile_id="profile_1", raise_on_error=True, preserve_external=True
        )


def test_session_manager_serialization_roundtrip():
    """Verify TroubleshootingSessionManager serialization and deserialization."""
    session = TroubleshootingSessionManager()
    session.game_id = "testgame"
    session.is_active = True
    session.history_stack = ["step1", "step2"]
    session.state = {"key": "value", "count": 42}
    session.snapshot = ModSnapshot(
        game_id="testgame",
        mods={
            "2083affc-e827-5049-84f5-f62d6af5638d": ModSnapshotEntry(
                mod_uid="2083affc-e827-5049-84f5-f62d6af5638d",
                title="Mod 1",
                file_name="mod1.zip",
                is_enabled=True,
                status="enabled",
            )
        },
    )

    data = session.to_dict()
    assert data["game_id"] == "testgame"
    assert data["is_active"] is True
    assert data["history_stack"] == ["step1", "step2"]
    assert data["state"] == {"key": "value", "count": 42}
    assert "2083affc-e827-5049-84f5-f62d6af5638d" in data["snapshot"]["mods"]

    restored = TroubleshootingSessionManager.from_dict(data)
    assert restored.game_id == "testgame"
    assert restored.is_active is True
    assert restored.history_stack == ["step1", "step2"]
    assert restored.state == {"key": "value", "count": 42}
    assert restored.snapshot is not None
    assert restored.snapshot.mods["2083affc-e827-5049-84f5-f62d6af5638d"].title == "Mod 1"


def test_persistent_session_lifecycle(tmp_path):
    """Verify saving, checking, loading, and clearing persistent session."""
    from unittest.mock import patch

    from dunamodmanager.core.troubleshooting.bisector import BisectorEngine, BisectorStage
    from dunamodmanager.core.troubleshooting.persistence import (
        clear_troubleshooting_session,
        has_saved_troubleshooting_session,
        load_troubleshooting_session,
        load_troubleshooting_session_data,
        save_troubleshooting_session,
    )

    fake_session_file = tmp_path / "troubleshooting_session.json"

    with patch(
        "dunamodmanager.core.troubleshooting.persistence.get_session_file_path",
        return_value=fake_session_file,
    ):
        # Initially no saved session
        assert not has_saved_troubleshooting_session()
        assert load_troubleshooting_session_data() is None

        # Create session and bisector
        session = TroubleshootingSessionManager()
        session.game_id = "testgame"
        session.is_active = True
        session.history_stack = ["symptom", "bisect"]
        session.snapshot = ModSnapshot(
            game_id="testgame",
            mods={
                "53b0737d-a562-5d45-aadf-87484d659dff": ModSnapshotEntry(
                    mod_uid="53b0737d-a562-5d45-aadf-87484d659dff",
                    title="W1 Mod",
                    file_name="w1.zip",
                    is_enabled=True,
                    status="enabled",
                )
            },
        )

        mock_mgr = MagicMock()
        mock_mgr.get_local_mods.return_value = []
        bisector = BisectorEngine(manager=mock_mgr)
        bisector.game_id = "testgame"
        bisector.stage = BisectorStage.STAGE_2_BISECTION
        bisector.current_test_group = {"53b0737d-a562-5d45-aadf-87484d659dff"}
        bisector.currently_deployed_ids = set()
        bisector.step_number = 2
        bisector.total_estimated_steps = 5

        # Save session
        save_troubleshooting_session(session, bisector)
        assert fake_session_file.is_file()
        assert has_saved_troubleshooting_session()

        raw_data = load_troubleshooting_session_data()
        assert raw_data is not None
        assert raw_data["game_id"] == "testgame"

        # Load session objects
        res = load_troubleshooting_session(mock_mgr)
        assert res is not None
        loaded_session, loaded_bisector = res
        assert loaded_session is not None
        assert loaded_session.game_id == "testgame"
        assert loaded_session.is_active is True
        assert loaded_session.snapshot is not None
        assert "53b0737d-a562-5d45-aadf-87484d659dff" in loaded_session.snapshot.mods

        assert loaded_bisector is not None
        assert loaded_bisector.game_id == "testgame"
        assert loaded_bisector.stage == BisectorStage.STAGE_2_BISECTION
        assert loaded_bisector.step_number == 2
        assert loaded_bisector.current_test_group == {"53b0737d-a562-5d45-aadf-87484d659dff"}

        # Clear session
        clear_troubleshooting_session()
        assert not fake_session_file.is_file()
        assert not has_saved_troubleshooting_session()


def test_snapshot_multi_file_and_variant_preservation():
    """Verify capture_snapshot and restore_snapshot correctly

    handle multi-file and multi-variant mods.
    """
    from dunamodmanager.core.models.enums import ModStatus
    from dunamodmanager.core.services.batch_mod_service import BatchResult

    # Mod 100 has 2 variants: Var A (Enabled), Var B (Disabled)
    initial_mods = [
        {
            "mod_uid": "6dcf3a00-ca67-5330-b45d-a0288305979e",
            "title": "Mod 100 Var A",
            "status": ModStatus.ENABLED,
            "file_name": "mod100_a.zip",
        },
        {
            "mod_uid": "6dcf3a00-ca67-5330-b45d-a0288305979e",
            "title": "Mod 100 Var B",
            "status": ModStatus.DISABLED,
            "file_name": "mod100_b.zip",
        },
    ]
    mgr = MagicMock()
    mgr.get_local_mods.return_value = initial_mods
    mgr.enable_mods_batch.return_value = BatchResult([], [])
    mgr.disable_mods_batch.return_value = BatchResult([], [])

    session = TroubleshootingSessionManager()
    snap = session.start_session("test_game", mgr)

    assert "6dcf3a00-ca67-5330-b45d-a0288305979e" in snap.mods
    entry = snap.mods["6dcf3a00-ca67-5330-b45d-a0288305979e"]
    assert entry.is_enabled is True
    # Enabled file should be preserved in enabled_files
    enabled_filenames = {fn for _, fn in entry.enabled_files}
    assert "mod100_a.zip" in enabled_filenames
    assert "mod100_b.zip" not in enabled_filenames

    # Serialization check
    d = snap.to_dict()
    restored_snap = ModSnapshot.from_dict(d)
    assert restored_snap.mods["6dcf3a00-ca67-5330-b45d-a0288305979e"].is_enabled is True
    assert ("Mod 100 Var A", "mod100_a.zip") in restored_snap.mods[
        "6dcf3a00-ca67-5330-b45d-a0288305979e"
    ].enabled_files

    # Suppose during troubleshooting, mod100_a.zip was disabled
    mgr.get_local_mods.return_value = [
        {
            "mod_uid": "6dcf3a00-ca67-5330-b45d-a0288305979e",
            "title": "Mod 100 Var A",
            "status": ModStatus.DISABLED,
            "file_name": "mod100_a.zip",
        },
        {
            "mod_uid": "6dcf3a00-ca67-5330-b45d-a0288305979e",
            "title": "Mod 100 Var B",
            "status": ModStatus.DISABLED,
            "file_name": "mod100_b.zip",
        },
    ]
    mgr.enable_mods_batch.reset_mock()
    mgr.disable_mods_batch.reset_mock()

    session.restore_snapshot(mgr)

    # Must re-enable mod100_a.zip, and NEVER touch mod100_b.zip
    assert mgr.enable_mods_batch.called
    en_items = mgr.enable_mods_batch.call_args[0][1]
    en_files = {item[2] for item in en_items}
    assert "mod100_a.zip" in en_files
    assert "mod100_b.zip" not in en_files


def test_bisector_engine_get_current_step_info():
    """Verify BisectorEngine reconstructs BisectorStepInfo accurately."""
    from dunamodmanager.core.troubleshooting.bisector import BisectorEngine, BisectorStage

    mock_mgr = MagicMock()
    mock_mgr.get_local_mods.return_value = []
    engine = BisectorEngine(manager=mock_mgr)
    engine.game_id = "test_game"
    engine.stage = BisectorStage.STAGE_2_BISECTION
    engine.current_test_group = {"aa28c91d-6eaa-5f16-9034-419d9585236d", "m2"}
    engine.currently_deployed_ids = {"aa28c91d-6eaa-5f16-9034-419d9585236d"}
    engine.is_step_deployed = False
    engine.step_number = 3
    engine.total_estimated_steps = 7
    engine.candidates = ["aa28c91d-6eaa-5f16-9034-419d9585236d", "m2", "m3", "m4"]

    info = engine.get_current_step_info()
    assert info.stage == BisectorStage.STAGE_2_BISECTION
    assert info.step_number == 3
    assert info.total_steps == 7
    assert info.is_deployed is False
    assert info.to_enable_count == 1  # "m2" needs to be enabled
    assert info.to_disable_count == 0

    # Mark deployed and reflect the deployed mods in the manager inventory
    engine.is_step_deployed = True
    engine.currently_deployed_ids = {"aa28c91d-6eaa-5f16-9034-419d9585236d", "m2"}
    mock_mgr.get_local_mods.return_value = [
        {
            "mod_uid": "aa28c91d-6eaa-5f16-9034-419d9585236d",
            "title": "Mod 1",
            "is_enabled": True,
        },
        {"mod_uid": "m2", "title": "Mod 2", "is_enabled": True},
    ]
    info_deployed = engine.get_current_step_info()
    assert info_deployed.is_deployed is True
    assert info_deployed.to_enable_count == 0
    assert info_deployed.to_disable_count == 0

    # Isolate culprit
    engine.stage = BisectorStage.COMPLETE
    engine.culprit_mod_uid = "m2"
    info_culprit = engine.get_current_step_info()
    assert info_culprit.is_terminal is True
    assert info_culprit.culprit_mod_uid == "m2"
    assert info_culprit.stage == BisectorStage.COMPLETE


def test_session_start_deferred_snapshot():
    """Verify deferred snapshot creation during session lifecycle."""
    mock_mgr = MagicMock()
    mock_mgr.get_local_mods.return_value = [
        {
            "mod_uid": "aa28c91d-6eaa-5f16-9034-419d9585236d",
            "title": "Mod 1",
            "is_enabled": True,
            "file_name": "m1.zip",
        }
    ]

    session = TroubleshootingSessionManager()
    snap = session.start_session("test_game", mock_mgr, capture_snapshot=False)
    assert snap is None
    assert session.snapshot is None
    assert session.is_active is True

    # Now capture explicitly
    captured = session.capture_session_snapshot(mock_mgr)
    assert captured is not None
    assert session.snapshot is not None
    assert len(session.snapshot.mods) == 1
    assert "aa28c91d-6eaa-5f16-9034-419d9585236d" in session.snapshot.mods

    # Calling again does not overwrite or fail
    recaptured = session.capture_session_snapshot(mock_mgr)
    assert recaptured is captured


def test_engine_snapshot_step_and_configuration():
    """Verify TroubleshootingEngine handles explicit snapshot steps and capture_snapshot flags."""
    from dunamodmanager.core.troubleshooting.context import TroubleshootingContext
    from dunamodmanager.core.troubleshooting.engine import TroubleshootingEngine
    from dunamodmanager.core.troubleshooting.models import (
        ResolutionAction,
        TroubleshootConfig,
        TroubleshootNodeType,
        TroubleshootStep,
    )

    mock_mgr = MagicMock()
    mock_mgr.get_local_mods.return_value = [
        {
            "mod_uid": "aa28c91d-6eaa-5f16-9034-419d9585236d",
            "title": "Mod 1",
            "is_enabled": True,
            "file_name": "m1.zip",
        }
    ]

    session = TroubleshootingSessionManager()
    session.start_session("test_game", mock_mgr, capture_snapshot=False)
    assert session.snapshot is None

    context = TroubleshootingContext(
        game_id="test_game",
        manager=mock_mgr,
        session=session,
    )

    engine = TroubleshootingEngine()

    # 1. Step of type SNAPSHOT
    cfg = TroubleshootConfig(
        game_id="test_game",
        entry_point="snap_step",
        steps={
            "snap_step": TroubleshootStep(
                id="snap_step",
                type=TroubleshootNodeType.SNAPSHOT,
                next="next_step",
            )
        },
    )

    res = engine.execute_step(cfg, "snap_step", context)
    assert res.next_step_id == "next_step"
    assert session.snapshot is not None
    assert len(session.snapshot.mods) == 1

    # 2. Step with capture_snapshot flag
    session.snapshot = None
    cfg_flag = TroubleshootConfig(
        game_id="test_game",
        entry_point="flag_step",
        steps={
            "flag_step": TroubleshootStep(
                id="flag_step",
                type=TroubleshootNodeType.QUESTION,
                capture_snapshot=True,
            )
        },
    )
    engine.execute_step(cfg_flag, "flag_step", context)
    assert session.snapshot is not None

    # 3. Action step with tool capture_snapshot
    session.snapshot = None
    cfg_action = TroubleshootConfig(
        game_id="test_game",
        entry_point="tool_step",
        steps={
            "tool_step": TroubleshootStep(
                id="tool_step",
                type=TroubleshootNodeType.ACTION,
                tool="capture_snapshot",
                next="end_step",
            )
        },
    )
    engine.execute_step(cfg_action, "tool_step", context)
    assert session.snapshot is not None

    # 4. ResolutionAction of type CAPTURE_SNAPSHOT
    session.snapshot = None
    action_res = engine.execute_resolution_action(
        ResolutionAction.capture_snapshot(),
        context,
    )
    assert action_res.get("success") is True
    assert session.snapshot is not None

    # 5. Modlist-altering action (disable_mod) mandatorily captures snapshot if not yet active
    session.snapshot = None
    disable_res = engine.execute_resolution_action(
        ResolutionAction.disable_mod("aa28c91d-6eaa-5f16-9034-419d9585236d"),
        context,
    )
    assert disable_res.get("success") is True
    assert session.snapshot is not None
    assert "aa28c91d-6eaa-5f16-9034-419d9585236d" in session.snapshot.mods


def test_restore_from_staging_forwards_deploy_order_service_and_checks_manifest_result(
    tmp_path,
) -> None:
    """Staging recovery forwards deploy_order_service and fails when manifest sync returns False."""
    from types import SimpleNamespace
    from unittest.mock import patch

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    (staging_dir / ".dmm_staged").write_text("mod.zip")
    deployment_root = tmp_path / "game"
    deployment_root.mkdir()

    def _run_restore(strategy: str, *, manifest_returns: bool = True):
        mock_mgr = MagicMock()
        mock_mgr.db.profiles.get_active_profile.return_value = {"profile_id": "profile_1"}
        mock_mgr.db.deploy_order.get_mod_tier_info.return_value = None
        mock_mgr.db.tools.get_tools_for_mod.return_value = []
        mock_mgr.get_local_mods.return_value = [
            {
                "mod_uid": "fe8f3c7d-ad86-5274-918c-9d152ca6c2bb",
                "title": "Restored Mod",
                "is_enabled": False,
                "file_name": "mod.zip",
            }
        ]
        mock_mgr.enable_mods_batch.return_value = BatchResult(
            successful=[],
            failed=[
                (
                    ("fe8f3c7d-ad86-5274-918c-9d152ca6c2bb", "Restored Mod", "mod.zip"),
                    FileNotFoundError("Missing"),
                )
            ],
        )

        session = TroubleshootingSessionManager()
        session.snapshot = ModSnapshot(
            game_id="test_game",
            mods={
                "fe8f3c7d-ad86-5274-918c-9d152ca6c2bb": ModSnapshotEntry(
                    mod_uid="fe8f3c7d-ad86-5274-918c-9d152ca6c2bb",
                    title="Restored Mod",
                    file_name="mod.zip",
                    is_enabled=True,
                    status="enabled",
                )
            },
        )
        session.game_id = "test_game"
        session.is_active = True

        plugin = SimpleNamespace(
            deployment_root=deployment_root,
            deploy_order=SimpleNamespace(
                enabled=True,
                is_sequential_strategy=False,
                is_bethesda_strategy=(strategy == "plugins_txt"),
                is_manifest_strategy=(strategy == "manifest"),
            ),
        )

        with (
            patch("dunamodmanager.core.staging.build_staging_index", return_value=None),
            patch("dunamodmanager.core.staging.get_mod_staging_dir", return_value=staging_dir),
            patch("dunamodmanager.core.staging.stage_mod", return_value=[]),
            patch("dunamodmanager.core.plugins.plugin_registry.get_plugin", return_value=plugin),
            patch(
                "dunamodmanager.core.services.bethesda.plugins_txt_service.PluginsTxtSyncService"
            ) as bethesda_cls,
            patch(
                "dunamodmanager.core.services.manifest.sync_service.ManifestSyncService"
            ) as manifest_cls,
        ):
            manifest_cls.return_value.sync_manifest.return_value = manifest_returns
            result = session.restore_snapshot(mock_mgr)
            return result, mock_mgr, plugin, bethesda_cls, manifest_cls

    # 1. Bethesda sync receives manager.deploy_order_service
    res_b, mgr_b, plugin_b, bethesda_cls, _ = _run_restore("plugins_txt")
    assert res_b.restored_count == 1
    assert res_b.error_count == 0
    bethesda_cls.assert_called_once_with(mgr_b.db, deploy_order_service=mgr_b.deploy_order_service)
    bethesda_cls.return_value.sync_plugins_txt.assert_called_once_with(
        plugin_b, profile_id="profile_1"
    )

    # 2. Manifest sync returning False surfaces as a restore error
    res_m, _, _, _, manifest_cls = _run_restore("manifest", manifest_returns=False)
    assert res_m.restored_count == 0
    assert res_m.error_count == 1
    manifest_cls.return_value.sync_manifest.assert_called_once()
