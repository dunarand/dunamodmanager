from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.core.plugins.models import (
    DeploymentManifest,
    DeploymentRecord,
)
from dunamodmanager.core.verifier import (
    repair_mod_deployment,
    verify_game_deployment,
    verify_mod_integrity,
)

pytestmark = pytest.mark.usefixtures("test_plugin")


@pytest.fixture(autouse=True)
def configured_staging_root(tmp_path, monkeypatch):
    from dunamodmanager.core.config import config

    monkeypatch.setattr(config, "staging_root", tmp_path / "staging")


@pytest.mark.parametrize("tamper", ["same_game_name", "source_link", "legacy_alias"])
def test_verify_symlink_rejects_target_outside_staging(tmp_path, monkeypatch, test_plugin, tamper):
    from dunamodmanager.core import staging
    from dunamodmanager.core.config import config

    game_id = test_plugin.game_id
    mod_uid = "00000000-0000-4000-8000-000000000123"
    staged = config.get_game_staging_dir(game_id) / "test_mod"
    staged.mkdir()
    external = tmp_path / "external" / test_plugin.display_name
    external.mkdir(parents=True)
    outside = external / "data.bin"
    outside.write_bytes(b"same content")
    source = staged / "data.bin"
    if tamper == "source_link":
        source.symlink_to(outside)
    else:
        source.write_bytes(b"same content")
    if tamper == "legacy_alias":
        (config.staging_root / test_plugin.display_name).symlink_to(
            external, target_is_directory=True
        )
    (test_plugin.deployment_root / source.name).symlink_to(outside)
    DeploymentManifest(
        mod_uid=mod_uid,
        file_name="mod.zip",
        deployed_files=[DeploymentRecord(source.name, "symlink")],
    ).save(staged / ".dmm_manifest.json")
    monkeypatch.setattr(staging, "get_mod_staging_dir", lambda *args, **kwargs: staged)

    issues = verify_mod_integrity(test_plugin.display_name, mod_uid, "Test Mod", "mod.zip")

    assert [(issue.rel_path, issue.issue_type) for issue in issues] == [
        (source.name, "overwritten_symlink")
    ]


@pytest.mark.parametrize("fail_scan", [False, True])
def test_game_scan_closes_its_owned_manager(monkeypatch, fail_scan):
    from dunamodmanager.core import manager as manager_module

    owned = MagicMock()
    owned.db.get_ignored_repairs.return_value = set()
    owned.db.get_ignored_repairs_map.return_value = {}
    owned.get_local_mods.return_value = []
    if fail_scan:
        owned.get_local_mods.side_effect = PermissionError("Cannot read installed mods")
    monkeypatch.setattr(manager_module, "ModManager", lambda: owned)

    if fail_scan:
        with pytest.raises(PermissionError, match="Cannot read installed mods"):
            verify_game_deployment("test_game")
    else:
        assert verify_game_deployment("test_game").total_enabled == 0

    owned.close.assert_called_once_with()


def test_game_scan_closes_owned_services_if_manager_has_no_close(monkeypatch):
    from dunamodmanager.core import manager as manager_module

    owned = SimpleNamespace(
        db=MagicMock(),
        conflict_service=MagicMock(),
        thunderstore_service=MagicMock(),
        launcher_service=MagicMock(),
        tool_runner_service=MagicMock(),
        deploy_order_service=MagicMock(),
    )
    owned.deploy_order_service.recover_game_interrupted_relinks.side_effect = PermissionError(
        "Cannot recover deployment"
    )
    monkeypatch.setattr(manager_module, "ModManager", lambda: owned)

    with pytest.raises(PermissionError, match="Cannot recover deployment"):
        verify_game_deployment("test_game")

    for resource in (
        owned.db,
        owned.conflict_service,
        owned.thunderstore_service,
        owned.launcher_service,
        owned.tool_runner_service,
    ):
        resource.close.assert_called_once_with()


def test_verify_mod_integrity_symlinks_healthy(tmp_path: Path) -> None:
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    staging_dir = tmp_path / "staging" / "Test Game" / "Mod_00000000-0000-4000-8000-000000000123"
    staging_dir.mkdir(parents=True)

    file_a = staging_dir / "bin" / "x64" / "plugin.dll"
    file_a.parent.mkdir(parents=True)
    file_a.write_text("dummy binary")

    # Manifest
    manifest = DeploymentManifest(
        mod_uid="00000000-0000-4000-8000-000000000123",
        file_name="mod.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="bin/x64/plugin.dll",
                strategy="symlink",
            )
        ],
    )
    manifest.save(staging_dir / ".dmm_manifest.json")

    # Create deployed symlink in game_dir
    dest_file = game_dir / "bin" / "x64" / "plugin.dll"
    dest_file.parent.mkdir(parents=True)
    dest_file.symlink_to(file_a)

    mock_plugin = MagicMock()
    mock_plugin.deployment_root = game_dir

    with (
        patch(
            "dunamodmanager.core.plugins.registry.plugin_registry.get_plugin",
            return_value=mock_plugin,
        ),
        patch(
            "dunamodmanager.core.staging.get_mod_staging_dir",
            return_value=staging_dir,
        ),
    ):
        issues = verify_mod_integrity(
            "Test Game", "00000000-0000-4000-8000-000000000123", "Mod", "mod.zip"
        )
        assert len(issues) == 0


def test_verify_mod_integrity_broken_or_missing_symlink(tmp_path: Path) -> None:
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    staging_dir = tmp_path / "staging" / "Test Game" / "Mod_00000000-0000-4000-8000-000000000123"
    staging_dir.mkdir(parents=True)

    file_a = staging_dir / "mods" / "mod.archive"
    file_a.parent.mkdir(parents=True)
    file_a.write_text("content")

    manifest = DeploymentManifest(
        mod_uid="00000000-0000-4000-8000-000000000123",
        file_name="mod.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="mods/mod.archive",
                strategy="symlink",
            )
        ],
    )
    manifest.save(staging_dir / ".dmm_manifest.json")

    # Target not created in game_dir -> missing symlink
    mock_plugin = MagicMock()
    mock_plugin.deployment_root = game_dir

    with (
        patch(
            "dunamodmanager.core.plugins.registry.plugin_registry.get_plugin",
            return_value=mock_plugin,
        ),
        patch(
            "dunamodmanager.core.staging.get_mod_staging_dir",
            return_value=staging_dir,
        ),
    ):
        issues = verify_mod_integrity(
            "Test Game", "00000000-0000-4000-8000-000000000123", "Mod", "mod.zip"
        )
        assert len(issues) == 1
        assert issues[0].issue_type == "missing_symlink"

        # Now create broken dangling symlink
        dest_file = game_dir / "mods" / "mod.archive"
        dest_file.parent.mkdir(parents=True)
        dest_file.symlink_to(tmp_path / "nonexistent.file")

        issues2 = verify_mod_integrity(
            "Test Game", "00000000-0000-4000-8000-000000000123", "Mod", "mod.zip"
        )
        assert len(issues2) == 1
        assert issues2[0].issue_type == "broken_symlink"


def test_verify_mod_integrity_checksum_mismatch(tmp_path: Path) -> None:
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    staging_dir = tmp_path / "staging" / "Test Game" / "Mod_00000000-0000-4000-8000-000000000456"
    staging_dir.mkdir(parents=True)

    file_a = staging_dir / "plugin.dll"
    file_a.write_text("original text")

    manifest = DeploymentManifest(
        mod_uid="00000000-0000-4000-8000-000000000456",
        file_name="mod.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="plugin.dll",
                strategy="copy",
                sha256="expected_hash",
            )
        ],
    )
    manifest.save(staging_dir / ".dmm_manifest.json")

    dest_file = game_dir / "plugin.dll"
    dest_file.write_text("tampered text")

    mock_plugin = MagicMock()
    mock_plugin.deployment_root = game_dir

    with (
        patch(
            "dunamodmanager.core.plugins.registry.plugin_registry.get_plugin",
            return_value=mock_plugin,
        ),
        patch(
            "dunamodmanager.core.staging.get_mod_staging_dir",
            return_value=staging_dir,
        ),
        patch(
            "dunamodmanager.core.verifier.compute_file_sha256",
            return_value="actual_hash",
        ),
    ):
        issues = verify_mod_integrity(
            "Test Game", "00000000-0000-4000-8000-000000000456", "Mod", "mod.zip"
        )
        assert len(issues) == 1
        assert issues[0].issue_type == "checksum_mismatch"


def test_verify_mod_integrity_ignores_checksum_for_mutable_files(
    tmp_path: Path,
) -> None:
    """Mutable files (config.json, settings.ini, logs) bypass hash checks."""
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    staging_dir = tmp_path / "staging" / "Test Game" / "Mod_00000000-0000-4000-8000-000000000789"
    staging_dir.mkdir(parents=True)

    manifest = DeploymentManifest(
        mod_uid="00000000-0000-4000-8000-000000000789",
        file_name="mod.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="mods/config/settings.json",
                strategy="copy",
                sha256="hash1",
            ),
            DeploymentRecord(
                rel_path="plugins/sample/config.ini",
                strategy="copy",
                sha256="hash2",
            ),
            DeploymentRecord(
                rel_path="logs/mod.log",
                strategy="copy",
                sha256="hash3",
            ),
        ],
    )
    manifest.save(staging_dir / ".dmm_manifest.json")

    for rec in manifest.deployed_files:
        dest_file = game_dir / rec.rel_path
        dest_file.parent.mkdir(parents=True, exist_ok=True)
        dest_file.write_text("modified in game runtime")

    mock_plugin = MagicMock()
    mock_plugin.deployment_root = game_dir

    with (
        patch(
            "dunamodmanager.core.plugins.registry.plugin_registry.get_plugin",
            return_value=mock_plugin,
        ),
        patch(
            "dunamodmanager.core.staging.get_mod_staging_dir",
            return_value=staging_dir,
        ),
        patch(
            "dunamodmanager.core.verifier.compute_file_sha256",
            return_value="different_runtime_hash",
        ),
    ):
        issues = verify_mod_integrity(
            "Test Game", "00000000-0000-4000-8000-000000000789", "Mod", "mod.zip"
        )
        assert len(issues) == 0


def test_verify_mod_integrity_missing_mutable_file_reports_issue(
    tmp_path: Path,
) -> None:
    """Missing mutable files are still detected and reported as missing."""
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    staging_dir = tmp_path / "staging" / "Test Game" / "Mod_00000000-0000-4000-8000-000000000789"
    staging_dir.mkdir(parents=True)

    manifest = DeploymentManifest(
        mod_uid="00000000-0000-4000-8000-000000000789",
        file_name="mod.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="mods/config/settings.json",
                strategy="copy",
                sha256="hash1",
            )
        ],
    )
    manifest.save(staging_dir / ".dmm_manifest.json")

    mock_plugin = MagicMock()
    mock_plugin.deployment_root = game_dir

    with (
        patch(
            "dunamodmanager.core.plugins.registry.plugin_registry.get_plugin",
            return_value=mock_plugin,
        ),
        patch(
            "dunamodmanager.core.staging.get_mod_staging_dir",
            return_value=staging_dir,
        ),
    ):
        issues = verify_mod_integrity(
            "Test Game", "00000000-0000-4000-8000-000000000789", "Mod", "mod.zip"
        )
        assert len(issues) == 1
        assert issues[0].issue_type == "missing_file"


def test_verify_game_deployment_filters_ignored(tmp_path: Path) -> None:
    mock_manager = MagicMock()
    mock_manager.get_local_mods.return_value = [
        {
            "mod_uid": "00000000-0000-4000-8000-000000000001",
            "title": "Healthy Mod",
            "active_status": "Enabled",
            "active_file_name": "f1.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000002",
            "title": "Broken Mod",
            "active_status": "Enabled",
            "active_file_name": "f2.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000003",
            "title": "Ignored Broken Mod",
            "active_status": "Enabled",
            "active_file_name": "f3.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000004",
            "title": "Downloaded Mod",
            "active_status": "Downloaded",
            "active_file_name": "f4.zip",
        },
    ]
    mock_manager.db.get_ignored_repairs.return_value = {"00000000-0000-4000-8000-000000000003"}
    mock_manager.db.get_ignored_repairs_map.return_value = {
        "00000000-0000-4000-8000-000000000003": {"*"}
    }

    with (
        patch("dunamodmanager.core.manager.ModManager", return_value=mock_manager),
        patch(
            "dunamodmanager.core.verifier.verify_mod_integrity",
            side_effect=lambda g, mid, t, f, *, conflict_service, db: (
                []
                if mid == "00000000-0000-4000-8000-000000000001"
                else [MagicMock(issue_type="missing_symlink")]
            ),
        ),
    ):
        report = verify_game_deployment("Test Game", skip_ignored=True)
        assert report.total_enabled == 3
        assert report.healthy_count == 1
        assert report.mods_needing_repair_count == 1
        assert "00000000-0000-4000-8000-000000000002" in report.issues_by_mod
        assert (
            "00000000-0000-4000-8000-000000000003" not in report.issues_by_mod
        )  # Skipped because ignored


def test_repair_mod_deployment(tmp_path: Path) -> None:
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    staging_dir = tmp_path / "staging" / "Test Game" / "Mod_00000000-0000-4000-8000-000000000123"
    staging_dir.mkdir(parents=True)
    (staging_dir / "mod_file.bin").write_text("data")

    mock_plugin = MagicMock()
    mock_plugin.deployment_root = game_dir
    mock_plugin.deploy_order.enabled = True
    mock_plugin.deploy_order.uses_prefix_rename = True
    mock_plugin.deploy_order.is_sequential_strategy = False

    mock_db = MagicMock()
    mock_db.deploy_order.get_mod_tier_info.return_value = {"tier": "head", "order_index": 10}

    with (
        patch(
            "dunamodmanager.core.plugins.registry.plugin_registry.get_plugin",
            return_value=mock_plugin,
        ),
        patch(
            "dunamodmanager.core.staging.get_mod_staging_dir",
            return_value=staging_dir,
        ),
        patch("dunamodmanager.core.staging.stage_mod") as mock_stage,
        patch("dunamodmanager.core.db.DatabaseManager", return_value=mock_db),
    ):
        res = repair_mod_deployment(
            "Test Game", "00000000-0000-4000-8000-000000000123", "Mod", "mod.zip"
        )
        assert res is True
        mock_stage.assert_called_once()
        assert mock_stage.call_args.args == (staging_dir, game_dir)
        assert mock_stage.call_args.kwargs["plugin"] == mock_plugin
        assert mock_stage.call_args.kwargs["order_index"] == 10
        assert mock_stage.call_args.kwargs["preserve_superseded"] is True
        mock_db.update_local_file_status.assert_called_once_with("test_game", "mod.zip", "Enabled")
        mock_db.set_mod_repair_ignored.assert_called_once_with(
            "test_game", "00000000-0000-4000-8000-000000000123", False
        )


def test_verify_game_deployment_detects_deleted_symlinks_and_copies(
    tmp_path: Path,
) -> None:
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    staging_dir = tmp_path / "staging" / "Test Game" / "Mod_00000000-0000-4000-8000-000000000123"
    staging_dir.mkdir(parents=True)

    # Staged files
    symlink_src = staging_dir / "bin" / "x64" / "plugin.dll"
    symlink_src.parent.mkdir(parents=True)
    symlink_src.write_text("dll")

    copy_src = staging_dir / "mods" / "config.json"
    copy_src.parent.mkdir(parents=True)
    copy_src.write_text("json")

    manifest = DeploymentManifest(
        mod_uid="00000000-0000-4000-8000-000000000123",
        file_name="mod.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="bin/x64/plugin.dll",
                strategy="symlink",
            ),
            DeploymentRecord(
                rel_path="mods/config.json",
                strategy="copy",
                sha256="dummy_sha",
            ),
        ],
    )
    manifest.save(staging_dir / ".dmm_manifest.json")

    mock_plugin = MagicMock()
    mock_plugin.deployment_root = game_dir

    mock_manager = MagicMock()
    mock_manager.get_local_mods.return_value = [
        {
            "mod_uid": "00000000-0000-4000-8000-000000000123",
            "title": "Mod 123",
            "active_file_name": "mod.zip",
            "files": [
                {
                    "file_name": "mod.zip",
                    "status": "Enabled",
                }
            ],
            "active_status": "Enabled",
        }
    ]
    mock_manager.db.get_ignored_repairs.return_value = set()
    mock_manager.conflict_service.is_path_superseded.return_value = False
    mock_manager.conflict_service.get_path_superseded_by.return_value = None

    with (
        patch(
            "dunamodmanager.core.manager.ModManager",
            return_value=mock_manager,
        ),
        patch(
            "dunamodmanager.core.plugins.registry.plugin_registry.get_plugin",
            return_value=mock_plugin,
        ),
        patch(
            "dunamodmanager.core.staging.get_mod_staging_dir",
            return_value=staging_dir,
        ),
    ):
        report = verify_game_deployment("Test Game")
        assert report.total_enabled == 1
        assert report.healthy_count == 0
        assert report.mods_needing_repair_count == 1
        assert "00000000-0000-4000-8000-000000000123" in report.issues_by_mod
        issues = report.issues_by_mod["00000000-0000-4000-8000-000000000123"]
        issue_types = {i.issue_type for i in issues}
        assert "missing_symlink" in issue_types
        assert "missing_file" in issue_types


def test_verify_mod_integrity_shared_identical_symlink_healthy(
    tmp_path: Path,
) -> None:
    """When two mods deploy identical files, verification treats as healthy."""
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    staging_dir_a = (
        tmp_path / "staging" / "Test Game" / "Mod_A_00000000-0000-4000-8000-000000000001"
    )
    staging_dir_a.mkdir(parents=True)
    staging_dir_b = (
        tmp_path / "staging" / "Test Game" / "Mod_B_00000000-0000-4000-8000-000000000002"
    )
    staging_dir_b.mkdir(parents=True)

    shared_content = "// Identical shared dependency script\nprint('fix');\n"

    file_a = staging_dir_a / "mods" / "scripts" / "fix.lua"
    file_a.parent.mkdir(parents=True)
    file_a.write_text(shared_content, encoding="utf-8")

    file_b = staging_dir_b / "mods" / "scripts" / "fix.lua"
    file_b.parent.mkdir(parents=True)
    file_b.write_text(shared_content, encoding="utf-8")

    manifest_b = DeploymentManifest(
        mod_uid="00000000-0000-4000-8000-000000000002",
        file_name="mod_b.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="mods/scripts/fix.lua",
                strategy="symlink",
            )
        ],
    )
    manifest_b.save(staging_dir_b / ".dmm_manifest.json")

    # In game_dir, the symlink currently points to Mod_A
    dest_file = game_dir / "mods" / "scripts" / "fix.lua"
    dest_file.parent.mkdir(parents=True)
    dest_file.symlink_to(file_a)

    mock_plugin = MagicMock()
    mock_plugin.deployment_root = game_dir

    conflict_service = MagicMock()
    conflict_service.get_path_superseded_by.return_value = "00000000-0000-4000-8000-000000000001"

    with (
        patch(
            "dunamodmanager.core.plugins.registry.plugin_registry.get_plugin",
            return_value=mock_plugin,
        ),
        patch(
            "dunamodmanager.core.staging.get_mod_staging_dir",
            return_value=staging_dir_b,
        ),
    ):
        issues_b_unowned = verify_mod_integrity(
            "Test Game",
            "00000000-0000-4000-8000-000000000002",
            "Mod B",
            "mod_b.zip",
        )
        # Without a dominant conflict provider, a misdirected symlink must be flagged
        assert [i.issue_type for i in issues_b_unowned] == ["overwritten_symlink"]

    with (
        patch(
            "dunamodmanager.core.plugins.registry.plugin_registry.get_plugin",
            return_value=mock_plugin,
        ),
        patch(
            "dunamodmanager.core.staging.get_mod_staging_dir",
            return_value=staging_dir_b,
        ),
    ):
        issues_b = verify_mod_integrity(
            "Test Game",
            "00000000-0000-4000-8000-000000000002",
            "Mod B",
            "mod_b.zip",
            conflict_service=conflict_service,
            profile_id="default",
        )
        # Symlink pointing to an active dominant conflict provider stays healthy
        assert len(issues_b) == 0


def test_verify_game_deployment_progress_callback() -> None:
    mock_manager = MagicMock()
    mock_manager.get_local_mods.return_value = [
        {
            "mod_uid": "00000000-0000-4000-8000-000000000001",
            "title": "Mod One",
            "active_status": "Enabled",
            "active_file_name": "one.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000002",
            "title": "Mod Two",
            "active_status": "Enabled",
            "active_file_name": "two.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000003",
            "title": "Mod Three",
            "active_status": "Disabled",
            "active_file_name": "three.zip",
        },
    ]
    mock_manager.db.get_ignored_repairs.return_value = set()

    progress_reports: list[tuple[int, int, str]] = []

    def on_progress(cur: int, tot: int, name: str) -> None:
        progress_reports.append((cur, tot, name))

    with (
        patch("dunamodmanager.core.manager.ModManager", return_value=mock_manager),
        patch("dunamodmanager.core.verifier.verify_mod_integrity", return_value=[]),
    ):
        report = verify_game_deployment(
            "Test Game",
            skip_ignored=True,
            progress_callback=on_progress,
        )

    assert report.total_enabled == 2
    assert len(progress_reports) == 3
    # Initial report
    assert progress_reports[0] == (0, 2, "Verifying 2 mods...")
    # Step reports for enabled mods only
    assert progress_reports[1] == (1, 2, "Mod One")
    assert progress_reports[2] == (2, 2, "Mod Two")


def test_verify_mod_integrity_with_deploy_order_healthy(tmp_path: Path) -> None:
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    staging_dir = tmp_path / "staging" / "Test Game" / "Mod_00000000-0000-4000-8000-000000000123"
    staging_dir.mkdir(parents=True)

    file_a = staging_dir / "archive" / "pc" / "mod" / "test.archive"
    file_a.parent.mkdir(parents=True)
    file_a.write_text("archive payload")

    manifest = DeploymentManifest(
        mod_uid="00000000-0000-4000-8000-000000000123",
        file_name="mod.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="archive/pc/mod/00010_test.archive",
                strategy="symlink",
                source_rel_path="archive/pc/mod/test.archive",
            )
        ],
    )
    manifest.save(staging_dir / ".dmm_manifest.json")

    dest_file = game_dir / "archive" / "pc" / "mod" / "00010_test.archive"
    dest_file.parent.mkdir(parents=True)
    dest_file.symlink_to(file_a)

    mock_plugin = MagicMock()
    mock_plugin.deployment_root = game_dir

    with (
        patch(
            "dunamodmanager.core.plugins.registry.plugin_registry.get_plugin",
            return_value=mock_plugin,
        ),
        patch("dunamodmanager.core.staging.get_mod_staging_dir", return_value=staging_dir),
    ):
        issues = verify_mod_integrity(
            "Test Game", "00000000-0000-4000-8000-000000000123", "Mod", "mod.zip"
        )

    assert len(issues) == 0


def test_verify_mod_integrity_legacy_manifest_with_prefix_healthy(tmp_path: Path) -> None:
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    staging_dir = tmp_path / "staging" / "Test Game" / "Mod_00000000-0000-4000-8000-000000000123"
    staging_dir.mkdir(parents=True)

    file_a = staging_dir / "archive" / "pc" / "mod" / "test.archive"
    file_a.parent.mkdir(parents=True)
    file_a.write_text("archive payload")

    manifest = DeploymentManifest(
        mod_uid="00000000-0000-4000-8000-000000000123",
        file_name="mod.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="archive/pc/mod/00010_test.archive",
                source_rel_path="archive/pc/mod/test.archive",
                strategy="symlink",
            )
        ],
    )
    manifest.save(staging_dir / ".dmm_manifest.json")

    dest_file = game_dir / "archive" / "pc" / "mod" / "00010_test.archive"
    dest_file.parent.mkdir(parents=True)
    dest_file.symlink_to(file_a)

    mock_plugin = MagicMock()
    mock_plugin.deployment_root = game_dir

    with (
        patch(
            "dunamodmanager.core.plugins.registry.plugin_registry.get_plugin",
            return_value=mock_plugin,
        ),
        patch("dunamodmanager.core.staging.get_mod_staging_dir", return_value=staging_dir),
    ):
        issues = verify_mod_integrity(
            "Test Game", "00000000-0000-4000-8000-000000000123", "Mod", "mod.zip"
        )

    assert len(issues) == 0


def test_verify_mod_integrity_superseded_strategy_healthy_and_broken(tmp_path: Path) -> None:
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    staging_dir = tmp_path / "staging" / "Test Game" / "Mod_Sub"
    staging_dir.mkdir(parents=True)

    file_sub = staging_dir / "mods" / "scripts" / "test.lua"
    file_sub.parent.mkdir(parents=True)
    file_sub.write_text("subordinate payload")

    manifest = DeploymentManifest(
        mod_uid="00000000-0000-4000-8000-000000000005",
        file_name="sub.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="mods/scripts/test.lua",
                strategy="superseded",
                source_rel_path="mods/scripts/test.lua",
                sha256="sub_hash",
            )
        ],
    )
    manifest.save(staging_dir / ".dmm_manifest.json")

    mock_plugin = MagicMock()
    mock_plugin.deployment_root = game_dir

    mock_conflict_service = MagicMock()
    # 1. When conflict_service says dominant mod covers this path -> 0 issues
    mock_conflict_service.is_path_superseded.return_value = True

    with (
        patch(
            "dunamodmanager.core.plugins.registry.plugin_registry.get_plugin",
            return_value=mock_plugin,
        ),
        patch("dunamodmanager.core.staging.get_mod_staging_dir", return_value=staging_dir),
    ):
        issues_healthy = verify_mod_integrity(
            "Test Game",
            "00000000-0000-4000-8000-000000000005",
            "Mod Sub",
            "sub.zip",
            conflict_service=mock_conflict_service,
            profile_id="default",
        )
        assert len(issues_healthy) == 0

        # 2. When dominant mod is removed or broken -> flags issue to repair/restore
        mock_conflict_service.is_path_superseded.return_value = False
        issues_broken = verify_mod_integrity(
            "Test Game",
            "00000000-0000-4000-8000-000000000005",
            "Mod Sub",
            "sub.zip",
            conflict_service=mock_conflict_service,
            profile_id="default",
        )
        assert len(issues_broken) == 1
        assert issues_broken[0].issue_type == "missing_file"


def test_verify_mod_integrity_tail_tier_prefix_healthy(tmp_path: Path) -> None:
    """Verify fallback scan recognizes TAIL tier prefix (~9010_) without flagging missing files."""
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    staging_dir = tmp_path / "staging" / "test_game" / "Mod_Tail"
    staging_dir.mkdir(parents=True)

    file_a = staging_dir / "archive" / "pc" / "mod" / "override.archive"
    file_a.parent.mkdir(parents=True)
    file_a.write_text("archive payload")

    # Link created with TAIL prefix format (~9010_)
    dest_file = game_dir / "archive" / "pc" / "mod" / "~9010_override.archive"
    dest_file.parent.mkdir(parents=True)
    dest_file.symlink_to(file_a)

    mock_plugin = MagicMock()
    mock_plugin.deployment_root = game_dir
    mock_plugin.deploy_order.enabled = True
    mock_plugin.deploy_order.uses_prefix_rename = True
    mock_plugin.deploy_order.is_orderable_path.return_value = True
    mock_plugin.deploy_order.format_tier_prefix.side_effect = lambda tier, idx: (
        f"~{idx:04d}_" if tier == "TAIL" else f"{idx:04d}_"
    )

    from dunamodmanager.core.plugins.strategies import SymlinkStrategy

    mock_plugin.get_deployment_strategy.return_value = SymlinkStrategy()

    mock_db = MagicMock()
    mock_db.deploy_order.get_mod_tier_info.return_value = {
        "order_index": 9010,
        "tier": "TAIL",
    }

    with (
        patch(
            "dunamodmanager.core.plugins.registry.plugin_registry.get_plugin",
            return_value=mock_plugin,
        ),
        patch("dunamodmanager.core.staging.get_mod_staging_dir", return_value=staging_dir),
        patch("dunamodmanager.core.db.DatabaseManager", return_value=mock_db),
    ):
        issues = verify_mod_integrity(
            "test_game", "tail_00000000-0000-4000-8000-000000000001", "Mod Tail", "tail.zip"
        )

    assert len(issues) == 0


def test_verify_mod_integrity_multi_target_roots(tmp_path: Path) -> None:
    """Multi-target deployment rules (G2) route verification to secondary target roots."""
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    secondary_dir = tmp_path / "secondary"
    secondary_dir.mkdir()

    staging_dir = tmp_path / "staging" / "test_game" / "multi_00000000-0000-4000-8000-000000000001"
    staging_dir.mkdir(parents=True)

    file_sub = staging_dir / "secondary_files" / "config.ini"
    file_sub.parent.mkdir(parents=True)
    file_sub.write_text("config payload", encoding="utf-8")

    dest_file = secondary_dir / "secondary_files" / "config.ini"
    dest_file.parent.mkdir(parents=True)
    dest_file.symlink_to(file_sub)

    mock_plugin = MagicMock()
    mock_plugin.deployment_root = game_dir
    mock_plugin.deploy_order.enabled = False
    mock_plugin.resolve_target_roots.return_value = {
        "game_root": game_dir,
        "secondary_root": secondary_dir,
    }

    mock_rule = MagicMock()
    mock_rule.target_root = "secondary_root"
    mock_plugin.get_deployment_rule.return_value = mock_rule

    from dunamodmanager.core.plugins.strategies import SymlinkStrategy

    mock_plugin.get_deployment_strategy.return_value = SymlinkStrategy()

    with (
        patch(
            "dunamodmanager.core.plugins.registry.plugin_registry.get_plugin",
            return_value=mock_plugin,
        ),
        patch("dunamodmanager.core.staging.get_mod_staging_dir", return_value=staging_dir),
    ):
        issues = verify_mod_integrity(
            "test_game",
            "multi_00000000-0000-4000-8000-000000000001",
            "Multi Target Mod",
            "multi.zip",
        )

    assert len(issues) == 0


def test_verify_fallback_scan_ignores_nested_manager_metadata(tmp_path, monkeypatch, test_plugin):
    staging_dir = tmp_path / "mod"
    metadata = staging_dir / ".dmm_fomod" / "ModuleConfig.xml"
    metadata.parent.mkdir(parents=True)
    metadata.write_text("<config/>", encoding="utf-8")
    (staging_dir / "data.bin").write_bytes(b"payload")
    monkeypatch.setattr(
        "dunamodmanager.core.staging.get_mod_staging_dir", lambda *args, **kwargs: staging_dir
    )

    issues = verify_mod_integrity(
        test_plugin.game_id, "00000000-0000-4000-8000-000000000010", "Test Mod", "mod.zip"
    )

    assert [issue.rel_path for issue in issues] == ["data.bin"]


def test_verify_fallback_scan_multi_stem_sequential_mod(tmp_path: Path) -> None:
    """Fallback staging scan verifies multi-stem sequential deployments using per-stem indices."""
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.models import DeployOrderConfig
    from dunamodmanager.core.staging import stage_mod

    game_dir = tmp_path / "game"
    game_dir.mkdir()
    staging_dir = tmp_path / "staging" / "test_game" / "SeqMod_00000000-0000-4000-8000-000000000010"
    (staging_dir / "mods").mkdir(parents=True)
    (staging_dir / "mods" / "alpha.pak").write_bytes(b"alpha payload")
    (staging_dir / "mods" / "beta.pak").write_bytes(b"beta payload")

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="sequential_index",
            target_patterns=["mods/*.pak"],
            sequence_format="patch_{index:03d}.pak",
        ),
    )

    stage_mod(staging_dir, game_dir, plugin=plugin, order_index=5)
    # Remove manifest to force fallback staging scan
    manifest_path = staging_dir / ".dmm_manifest.json"
    if manifest_path.exists():
        manifest_path.unlink()

    assert (game_dir / "mods" / "patch_005.pak").is_symlink()
    assert (game_dir / "mods" / "patch_006.pak").is_symlink()

    mock_db = MagicMock()
    mock_db.deploy_order.get_mod_tier_info.return_value = {
        "order_index": 5,
        "tier": "BODY",
    }

    with (
        patch(
            "dunamodmanager.core.plugins.registry.plugin_registry.get_plugin",
            return_value=plugin,
        ),
        patch("dunamodmanager.core.staging.get_mod_staging_dir", return_value=staging_dir),
        patch("dunamodmanager.core.db.DatabaseManager", return_value=mock_db),
    ):
        issues = verify_mod_integrity(
            "test_game",
            "00000000-0000-4000-8000-000000000010",
            "SeqMod",
            "seq.zip",
        )
        assert issues == []

        # Removing the second sequential file must be detected at its computed sequential filename
        (game_dir / "mods" / "patch_006.pak").unlink()
        issues_after_delete = verify_mod_integrity(
            "test_game",
            "00000000-0000-4000-8000-000000000010",
            "SeqMod",
            "seq.zip",
        )

    assert [(i.rel_path, i.issue_type) for i in issues_after_delete] == [
        ("mods/patch_006.pak", "missing_symlink")
    ]


@pytest.mark.parametrize("fallback_strategy", ["symlink", "copy"])
def test_verify_fallback_scan_cross_device_hardlink_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fallback_strategy: str
) -> None:
    """Fallback staging scan honors hardlink rule fallback across different devices."""
    from dunamodmanager.core import staging, verifier
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.models import DeploymentRule

    game_dir = tmp_path / "game"
    game_dir.mkdir()
    staging_dir = (
        tmp_path / "staging" / "test_game" / "FallbackMod_00000000-0000-4000-8000-000000000020"
    )
    (staging_dir / "config").mkdir(parents=True)
    (staging_dir / "config" / "settings.ini").write_text("value=1\n", encoding="utf-8")

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        deployment_rules=[
            DeploymentRule(
                pattern="config/*.ini",
                strategy="hardlink",
                fallback=fallback_strategy,
            )
        ],
    )

    monkeypatch.setattr(staging, "is_same_device", lambda _a, _b: False)
    monkeypatch.setattr(verifier, "is_same_device", lambda _a, _b: False)

    staging.stage_mod(staging_dir, game_dir, plugin=plugin)
    manifest_path = staging_dir / ".dmm_manifest.json"
    if manifest_path.exists():
        manifest_path.unlink()

    deployed = game_dir / "config" / "settings.ini"
    if fallback_strategy == "symlink":
        assert deployed.is_symlink()
    else:
        assert deployed.is_file() and not deployed.is_symlink()
        # Simulate runtime modification to the copied mutable INI file
        deployed.write_text("value=999\nmodified=true\n", encoding="utf-8")

    with (
        patch(
            "dunamodmanager.core.plugins.registry.plugin_registry.get_plugin",
            return_value=plugin,
        ),
        patch("dunamodmanager.core.staging.get_mod_staging_dir", return_value=staging_dir),
    ):
        issues = verify_mod_integrity(
            "test_game",
            "00000000-0000-4000-8000-000000000020",
            "FallbackMod",
            "fallback.zip",
        )

    assert issues == []
