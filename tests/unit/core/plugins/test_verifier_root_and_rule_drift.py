"""Tests for verifier target-resolution, physical-root mismatch, and rule-drift checks."""

from __future__ import annotations

from pathlib import Path

from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import (
    DeploymentManifest,
    DeploymentRecord,
    DeploymentRule,
    TargetRootConfig,
)
from dunamodmanager.core.verifier import _verify_from_manifest


def test_verifier_reports_unresolved_target_root_without_falling_back_to_game_root(
    tmp_path: Path,
) -> None:
    """Missing or unresolvable target roots report unresolved_target_root instead of game_root."""
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    staging_dir = tmp_path / "staging" / "mod_1"
    staging_dir.mkdir(parents=True)
    # Place matching file inside game_root to verify no false healthy fallback occurs.
    (game_dir / "Mods").mkdir()
    (game_dir / "Mods" / "pack.dat").write_text("DEC0Y", encoding="utf-8")

    plugin = BaseGamePlugin(
        game_id="sample",
        domain_name="sample",
        display_name="Sample",
        deployment_root=game_dir,
        target_roots={
            "appdata_mods": TargetRootConfig(
                id="appdata_mods",
                label="AppData Mods",
                path="%LOCALAPPDATA%/MissingPrefixGame",
            )
        },
        deployment_rules=[
            DeploymentRule(pattern="Mods/**", strategy="copy", target_root="appdata_mods")
        ],
    )
    manifest = DeploymentManifest(
        mod_uid="4cee8f4d-fcc1-5b66-95af-b50dead93d05",
        file_name="mod.zip",
        deployment_root=str(game_dir),
        deployed_files=[
            DeploymentRecord(
                rel_path="Mods/pack.dat",
                strategy="copy",
                target_root="appdata_mods",
            )
        ],
    )

    issues = _verify_from_manifest(
        manifest=manifest,
        deployment_root=game_dir,
        staging_dir=staging_dir,
        game_name="sample",
        mod_uid=manifest.mod_uid,
        title="Sample Mod",
        file_name="mod.zip",
        plugin=plugin,
    )
    assert len(issues) == 1
    assert issues[0].issue_type == "unresolved_target_root"
    assert issues[0].target_root == "appdata_mods"


def test_verifier_reports_deployment_root_mismatch(tmp_path: Path) -> None:
    """Manifests bound to a different physical deployment root report deployment_root_mismatch."""
    root_a = tmp_path / "game_a"
    root_b = tmp_path / "game_b"
    root_a.mkdir()
    root_b.mkdir()
    staging_dir = tmp_path / "staging" / "mod_1"
    staging_dir.mkdir(parents=True)
    (root_b / "config.ini").write_text("USER_PERSONAL", encoding="utf-8")

    manifest = DeploymentManifest(
        mod_uid="4cee8f4d-fcc1-5b66-95af-b50dead93d05",
        file_name="mod.zip",
        deployment_root=str(root_a),
        deployed_files=[DeploymentRecord(rel_path="config.ini", strategy="copy")],
    )
    issues = _verify_from_manifest(
        manifest=manifest,
        deployment_root=root_b,
        staging_dir=staging_dir,
        game_name="sample",
        mod_uid=manifest.mod_uid,
        title="Sample Mod",
        file_name="mod.zip",
    )
    assert len(issues) == 1
    assert issues[0].issue_type == "deployment_root_mismatch"


def test_verifier_reports_rule_drift_for_strategy_target_and_ignore_changes(
    tmp_path: Path,
) -> None:
    """Changing deployment rules flags active deployments until they are re-applied."""
    game_dir = tmp_path / "game"
    alt_dir = tmp_path / "alt"
    staging_dir = tmp_path / "staging" / "mod_1"
    game_dir.mkdir()
    alt_dir.mkdir()
    staging_dir.mkdir(parents=True)

    src_bin = staging_dir / "a.bin"
    src_txt = staging_dir / "readme.txt"
    src_bin.write_text("BIN", encoding="utf-8")
    src_txt.write_text("TXT", encoding="utf-8")
    (game_dir / "a.bin").symlink_to(src_bin)
    (game_dir / "readme.txt").symlink_to(src_txt)

    plugin = BaseGamePlugin(
        game_id="drift_game",
        domain_name="drift_game",
        display_name="Drift Game",
        deployment_root=game_dir,
        target_roots={"alt": TargetRootConfig(id="alt", label="Alt", path=str(alt_dir))},
        deployment_rules=[
            DeploymentRule(pattern="*.txt", strategy="ignore"),
            DeploymentRule(pattern="**", strategy="copy", target_root="alt"),
        ],
    )
    manifest = DeploymentManifest(
        mod_uid="4cee8f4d-fcc1-5b66-95af-b50dead93d05",
        file_name="mod.zip",
        deployment_root=str(game_dir),
        deployed_files=[
            DeploymentRecord(rel_path="a.bin", strategy="symlink", target_root="game_root"),
            DeploymentRecord(rel_path="readme.txt", strategy="symlink", target_root="game_root"),
        ],
    )

    issues = _verify_from_manifest(
        manifest=manifest,
        deployment_root=game_dir,
        staging_dir=staging_dir,
        game_name="drift_game",
        mod_uid=manifest.mod_uid,
        title="Drift Mod",
        file_name="mod.zip",
        plugin=plugin,
    )
    drift_by_path = {i.rel_path: i for i in issues if i.issue_type == "rule_drift"}
    assert "a.bin" in drift_by_path
    assert "target root changed" in drift_by_path["a.bin"].detail
    assert "readme.txt" in drift_by_path
    assert "ignored" in drift_by_path["readme.txt"].detail
