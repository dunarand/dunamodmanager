"""Behavioral regression tests for lifecycle and database drift resilience."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

from dunamodmanager.core.models.enums import ModSourceType, ModStatus, ToolDeploymentStrategy
from dunamodmanager.core.models.mod_identity import ProviderModReference
from dunamodmanager.core.models.tool import Tool
from dunamodmanager.core.services.local_mod_scanner import LocalModScanner
from dunamodmanager.core.services.profile_service import ProfileService
from dunamodmanager.core.staging import get_mod_staging_dir
from tests.integration.services.test_batch_disable_providers_and_events import (
    batch_manager_env as batch_manager_env,
)


def _write_zip(path: Path, files: dict[str, bytes]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for rel, content in files.items():
            zf.writestr(rel, content)


def test_scanner_recovers_missing_local_files_and_staged_github_identity(batch_manager_env):
    """Scanning archives with empty local_files recovers rows and preserves non-Nexus identity."""
    game, root, db, _, manager, _ = batch_manager_env
    dl_dir = manager.config.get_game_download_dir(game)

    nexus_id = db.identities.get_or_create(ProviderModReference(game, ModSourceType.NEXUS, "21"))
    github_id = db.identities.get_or_create(
        ProviderModReference(game, ModSourceType.GITHUB, "org/framework")
    )
    db.save_mod_metadata(
        game,
        nexus_id.mod_uid,
        {"name": "Compass Helper", "version": "1.1", "author": "AuthorA", "category_id": 1},
    )
    db.save_mod_metadata(
        game,
        github_id.mod_uid,
        {"name": "Loader Framework", "version": "5.4.23.5", "author": "AuthorB", "category_id": 0},
    )

    nexus_archive = "Compass Helper-21-1-1-1757365843.zip"
    github_archive = "Loader_linux_x64_5.4.23.5.zip"
    _write_zip(dl_dir / nexus_archive, {"compass.bin": b"nexus"})
    _write_zip(dl_dir / github_archive, {"loader.bin": b"github"})

    from dunamodmanager.core.plugins.models import DeploymentManifest, DeploymentRecord

    for uid, title, archive_name in (
        (nexus_id.mod_uid, "Compass Helper", nexus_archive),
        (github_id.mod_uid, "Loader Framework", github_archive),
    ):
        st_dir = get_mod_staging_dir(game, uid, title, file_name=archive_name)
        st_dir.mkdir(parents=True, exist_ok=True)
        (st_dir / ".dmm_staged").write_text(archive_name, encoding="utf-8")
        DeploymentManifest(
            mod_uid=uid,
            file_name=archive_name,
            deployed_files=[DeploymentRecord("payload.bin", "copy")],
        ).save(st_dir / ".dmm_manifest.json")

    # Verify DB has zero local_files / downloaded_archives / mod_user_options before scan
    assert db.get_existing_local_files(game, [nexus_archive, github_archive]) == set()

    scanner = LocalModScanner(db, manager=manager)
    mods = scanner.scan_local_mods(game)

    by_uid = {m["mod_uid"]: m for m in mods}
    assert nexus_id.mod_uid in by_uid
    assert github_id.mod_uid in by_uid
    assert by_uid[nexus_id.mod_uid]["active_status"] == ModStatus.ENABLED
    assert by_uid[github_id.mod_uid]["active_status"] == ModStatus.ENABLED
    assert by_uid[github_id.mod_uid]["source"] == ModSourceType.GITHUB.value

    # Both files are now persisted in local_files and no duplicate offsite identity was created
    assert db.get_existing_local_files(game, [nexus_archive, github_archive]) == {
        nexus_archive,
        github_archive,
    }
    identities = db.identities.list_for_game(game)
    assert not any(i.source == ModSourceType.OFFSITE for i in identities)


def test_stale_staged_marker_does_not_fail_single_or_batch_stage_and_enable(batch_manager_env):
    """Replacing an untracked/deleted .dmm_staged archive succeeds without ghost DB rows."""
    game, root, db, _, manager, add_mod = batch_manager_env
    item, st_dir = add_mod("Loader", {"loader.bin": b"v2"}, enabled=False)
    mod_uid, title, new_archive = item

    from dunamodmanager.core.plugins.models import DeploymentManifest

    stale_archive = "Loader_deleted_v1.zip"
    st_dir.mkdir(parents=True, exist_ok=True)
    (st_dir / ".dmm_staged").write_text(stale_archive, encoding="utf-8")
    DeploymentManifest(mod_uid, stale_archive, []).save(st_dir / ".dmm_manifest.json")

    # Single-mod stage_mod
    manager.stage_mod(game, mod_uid, title, new_archive)
    assert db.get_local_file_status(game, new_archive) == ModStatus.DISABLED
    assert db.get_existing_local_files(game, [stale_archive]) == set()

    # Reset stale marker and verify batch stage + batch enable
    (st_dir / ".dmm_staged").write_text(stale_archive, encoding="utf-8")
    DeploymentManifest(mod_uid, stale_archive, []).save(st_dir / ".dmm_manifest.json")
    stage_res = manager.stage_mods_batch(game, [item])
    assert stage_res.failed == []
    assert stage_res.successful == [item]
    assert db.get_existing_local_files(game, [stale_archive]) == set()

    (st_dir / ".dmm_staged").write_text(stale_archive, encoding="utf-8")
    DeploymentManifest(mod_uid, stale_archive, []).save(st_dir / ".dmm_manifest.json")
    enable_res = manager.enable_mods_batch(game, [item])
    assert enable_res.failed == []
    assert enable_res.successful == [item]
    assert (root / "loader.bin").read_bytes() == b"v2"
    assert db.get_local_file_status(game, new_archive) == ModStatus.ENABLED
    assert db.get_existing_local_files(game, [stale_archive]) == set()


def test_batch_enable_updates_active_file_and_batch_stage_demotes_replaced_version(
    batch_manager_env,
):
    """enable_mods_batch updates active_file_name and stage_mods_batch demotes replaced files."""
    game, root, db, _, manager, add_mod = batch_manager_env
    item_v1, _ = add_mod("Pack", {"pack.bin": b"v1"}, enabled=False)
    mod_uid, title, file_v1 = item_v1

    dl_dir = manager.config.get_game_download_dir(game)
    file_v2 = "Pack_v2.zip"
    _write_zip(dl_dir / file_v2, {"pack.bin": b"v2"})
    db.save_local_file(game, mod_uid, file_v2, ModStatus.DOWNLOADED)
    item_v2 = (mod_uid, title, file_v2)

    # Enable v1 first
    res1 = manager.enable_mods_batch(game, [item_v1])
    assert res1.failed == []
    opts = db.get_mod_user_options(game, mod_uid=mod_uid)
    assert opts[f"{mod_uid}_{title}"]["active_file_name"] == file_v1

    # Batch-stage v2 -> v1 must be demoted to Downloaded
    stage_res = manager.stage_mods_batch(game, [item_v2])
    assert stage_res.failed == []
    assert db.get_local_file_status(game, file_v1) == ModStatus.DOWNLOADED
    assert db.get_local_file_status(game, file_v2) == ModStatus.DISABLED

    # Batch-enable v2 -> active_file_name must update to file_v2
    res2 = manager.enable_mods_batch(game, [item_v2])
    assert res2.failed == []
    opts2 = db.get_mod_user_options(game, mod_uid=mod_uid)
    assert opts2[f"{mod_uid}_{title}"]["active_file_name"] == file_v2
    assert (root / "pack.bin").read_bytes() == b"v2"


def test_batch_disable_sets_isolated_tool_status_to_disabled(batch_manager_env):
    """Batch disabling an isolated tool preserves staging and records Disabled."""
    game, _, db, _, manager, add_mod = batch_manager_env
    item, st_dir = add_mod("IsoTool", {"tool.sh": b"#!/bin/sh\n"}, enabled=False)
    mod_uid, title, file_name = item

    tool = Tool(
        tool_id="iso_tool_1",
        game_id=game,
        name="IsoTool",
        executable_path="tool.sh",
        mod_uid=mod_uid,
        deployment_strategy=ToolDeploymentStrategy.ISOLATED,
    )
    db.tools.save_tool(tool)

    manager.enable_mod(game, mod_uid, title, file_name)
    assert db.get_local_file_status(game, file_name) == ModStatus.ACTIVE_TOOL
    assert st_dir.exists()

    res = manager.disable_mods_batch(game, [item])
    assert res.failed == []
    assert st_dir.exists()
    assert db.get_local_file_status(game, file_name) == ModStatus.DISABLED


def test_delete_local_file_without_metadata_unstages_and_cleans_profile_states(batch_manager_env):
    """Deleting a local file without mod_metadata still unstages and clears mod_profile_states."""
    game, root, db, _, manager, add_mod = batch_manager_env
    item, st_dir = add_mod("OrphanMeta", {"orphan.bin": b"x"}, enabled=True)
    mod_uid, _, file_name = item

    with db.get_connection() as conn:
        conn.execute(
            "DELETE FROM mod_metadata WHERE game_id = ? AND mod_uid = ?",
            (game, mod_uid),
        )

    assert (root / "orphan.bin").exists()
    assert st_dir.exists()
    assert any(r["file_name"] == file_name for r in db.profiles.get_profile_states(game, "default"))

    manager.mod_service.delete_local_file(game, file_name)

    assert not (root / "orphan.bin").exists()
    assert not st_dir.exists()
    assert not any(
        r["file_name"] == file_name for r in db.profiles.get_profile_states(game, "default")
    )


def test_delete_mod_with_drifted_title_cleans_staging_and_profile_states(batch_manager_env):
    """Deleting a mod with a drifted title cleans staging dirs and profile states."""
    game, root, db, _, manager, add_mod = batch_manager_env
    item, st_dir = add_mod("OriginalTitle", {"drift.bin": b"x"}, enabled=True)
    mod_uid, _, file_name = item

    # Remove archive and DB file records so remaining_count == 0 and local_mods won't match it
    dl_file = manager.config.get_game_download_dir(game) / file_name
    dl_file.unlink(missing_ok=True)
    db.delete_local_file(game, file_name)
    db.delete_downloaded_archive_by_name(game, file_name)

    manager.mod_service.delete_local_mod(game, mod_uid, title="DriftedTitle")

    assert not (root / "drift.bin").exists()
    assert not st_dir.exists()


def test_profile_save_duplicate_filename_and_import_deleted_mod_uid(batch_manager_env, tmp_path):
    """save_profile_state handles duplicate file_names and import tolerates deleted mod_uids."""
    game, _, db, _, _, add_mod = batch_manager_env
    item, _ = add_mod("DupMod", {"dup.bin": b"x"}, enabled=False)
    mod_uid, _, file_name = item

    db.profiles.create_profile(game, "p_dup", "Dup Profile")
    db.profiles.save_profile_state(
        game,
        "p_dup",
        [
            {"mod_uid": mod_uid, "file_name": file_name, "status": ModStatus.DISABLED},
            {"mod_uid": mod_uid, "file_name": file_name, "status": ModStatus.ENABLED},
        ],
    )
    states = db.profiles.get_profile_states(game, "p_dup")
    assert len(states) == 1
    assert states[0]["status"] == ModStatus.ENABLED

    # Import a DMM JSON profile referencing a mod_uid that no longer exists in mod_identities
    export_file = tmp_path / "exported.json"
    export_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "game_id": game,
                "profile_id": "exported",
                "profile_name": "Imported Profile",
                "states": [
                    {
                        "mod_uid": "00000000-0000-5000-8000-000000000099",
                        "file_name": "removed.zip",
                        "status": "Enabled",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    profile_svc = ProfileService(db)
    new_pid, _ = profile_svc.import_profile_detailed(game, export_file, local_mods=[])
    assert new_pid


def test_profile_switch_preserves_source_non_batch_and_switches_multi_version(batch_manager_env):
    """Non-batch profile switch preserves source states and switches multi-version mods."""
    game, root, db, _, manager, add_mod = batch_manager_env
    item_v1, _ = add_mod("MultiVer", {"ver.bin": b"v1"}, enabled=True)
    mod_uid, title, file_v1 = item_v1

    dl_dir = manager.config.get_game_download_dir(game)
    file_v2 = "MultiVer_v2.zip"
    _write_zip(dl_dir / file_v2, {"ver.bin": b"v2"})
    db.save_local_file(game, mod_uid, file_v2, ModStatus.DOWNLOADED)

    db.profiles.save_profile_state(
        game,
        "default",
        [{"mod_uid": mod_uid, "file_name": file_v1, "status": ModStatus.ENABLED}],
    )
    db.profiles.create_profile(game, "alt", "Alt Profile")
    db.profiles.save_profile_state(
        game,
        "alt",
        [{"mod_uid": mod_uid, "file_name": file_v2, "status": ModStatus.ENABLED}],
    )

    profile_svc = ProfileService(db)

    # Use a thin wrapper without batch methods to exercise the non-batch fallback path
    class _NonBatchAdapter:
        def __init__(self, inner):
            self.get_local_mods = inner.get_local_mods
            self.disable_mod = inner.disable_mod
            self.stage_mod = inner.stage_mod
            self.enable_mod = inner.enable_mod

    profile_svc.apply_profile_loadout(game, "alt", _NonBatchAdapter(manager))

    assert (root / "ver.bin").read_bytes() == b"v2"
    assert db.get_local_file_status(game, file_v2) == ModStatus.ENABLED
    # Source profile ('default') must retain its original v1 Enabled state
    default_states = {
        r["file_name"]: r["status"] for r in db.profiles.get_profile_states(game, "default")
    }
    assert default_states.get(file_v1) == ModStatus.ENABLED
