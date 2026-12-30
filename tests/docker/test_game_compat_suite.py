"""Tests for the offline Docker game-config compatibility verification suite."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from docker.scenarios.scenario_lib.game_compat import (
    DEFAULT_CATALOG_DIR,
    _check_archive_transform_rules,
    _check_portable_paths,
    _seed_fake_game_env,
    load_compat_catalog,
    verify_game_config,
)
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import (
    ArchiveTransformCondition,
    ArchiveTransformMapping,
    ArchiveTransformRule,
    DeploymentRule,
    DeployOrderConfig,
)


def test_verify_game_configs_host_guard_blocks_unisolated_execution() -> None:
    """Running verify_game_configs.py outside container without override must exit non-zero."""
    env = dict(os.environ)
    env.pop("DMM_DEV_CONTAINER", None)
    env.pop("DMM_DEV_ALLOW_HOST", None)

    proc = subprocess.run(
        [sys.executable, "docker/scenarios/verify_game_configs.py"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "Host Environment Protection Guard" in proc.stderr


def test_directory_catalog_loading_and_verification(tmp_path: Path) -> None:
    """Directory catalogs load _common.yaml plus per-game YAML files and verify end-to-end."""
    catalog_dir = tmp_path / "game_compat"
    catalog_dir.mkdir()
    (catalog_dir / "_common.yaml").write_text(
        """schema_version: 1
common_cases:
  - id: "guard_zip_slip_traversal"
    description: "Zip Slip traversal rejected"
    kind: "guard_reject_extract"
    files:
      "../../escaped_evil.txt": "evil"
      "ok.txt": "ok"
""",
        encoding="utf-8",
    )
    (catalog_dir / "cyberpunk2077.yaml").write_text(
        """schema_version: 1
domain: "cyberpunk2077"
cases:
  - id: "cp_valid_archive"
    description: "Canonical archive deploys cleanly"
    kind: "deploy"
    expected_rule_id: null
    files:
      - "archive/pc/mod/sample.archive"
      - "README.md"
    expected_deployed:
      - "archive/pc/mod/sample.archive"
  - id: "cp_guard_fomod"
    description: "FOMOD archive is skipped"
    kind: "guard_no_deploy"
    expected_rule_id: null
    expected_skipped_reason: "fomod"
    files:
      "fomod/ModuleConfig.xml": "<config/>"
      "00 Main/archive/pc/mod/opt.archive": "arc"
    expected_deployed: []
    expected_issues:
      is_fomod: true
""",
        encoding="utf-8",
    )

    catalog = load_compat_catalog(catalog_dir)
    assert "cyberpunk2077" in catalog["games"]
    assert len(catalog["common_cases"]) == 1

    report = verify_game_config("cyberpunk2077", catalog)
    assert report.passed, f"cyberpunk2077 failed: {[c.errors for c in report.failed_checks]}"
    assert len(report.checks) >= 5


def test_present_bundled_catalogs_pass() -> None:
    """Any per-game YAML catalogs present in DEFAULT_CATALOG_DIR pass cleanly."""
    if not DEFAULT_CATALOG_DIR.is_dir():
        return
    catalog = load_compat_catalog(DEFAULT_CATALOG_DIR)
    for domain in sorted((catalog.get("games") or {}).keys()):
        report = verify_game_config(domain, catalog)
        assert report.passed, f"{domain} failed: {[c.errors for c in report.failed_checks]}"


def test_verify_game_config_catches_unexpected_deployment_and_rule_mismatch() -> None:
    """The verifier must fail when a guard clause or transform expectation is violated."""
    synthetic_catalog = {
        "schema_version": 1,
        "common_cases": [],
        "games": {
            "cyberpunk2077": {
                "cases": [
                    {
                        "id": "intentionally_wrong_expectation",
                        "description": (
                            "Expects no deploy on a valid archive so verifier must report failure"
                        ),
                        "kind": "guard_no_deploy",
                        "expected_rule_id": "nonexistent_rule",
                        "files": ["archive/pc/mod/valid.archive"],
                        "expected_deployed": [],
                    }
                ]
            }
        },
    }

    report = verify_game_config("cyberpunk2077", synthetic_catalog)
    assert not report.passed
    failed = {c.name: c.errors for c in report.failed_checks}
    assert "intentionally_wrong_expectation" in failed
    joined = " ".join(failed["intentionally_wrong_expectation"])
    assert "Expected transform rule" in joined
    assert "Deployed files mismatch" in joined


def test_verify_game_configs_cli_json_output(tmp_path: Path) -> None:
    """CLI emits structured JSON report and exits 0 when sandboxed override is enabled."""
    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()
    (catalog_dir / "cyberpunk2077.yaml").write_text(
        """schema_version: 1
domain: "cyberpunk2077"
cases:
  - id: "cp_basic"
    description: "Basic archive deploy"
    kind: "deploy"
    expected_rule_id: null
    files:
      - "archive/pc/mod/basic.archive"
    expected_deployed:
      - "archive/pc/mod/basic.archive"
""",
        encoding="utf-8",
    )

    out_file = tmp_path / "compat_report.json"
    env = dict(os.environ)
    env["DMM_DEV_ALLOW_HOST"] = "1"

    proc = subprocess.run(
        [
            sys.executable,
            "docker/scenarios/verify_game_configs.py",
            "--catalog",
            str(catalog_dir),
            "--games",
            "cyberpunk2077",
            "--json",
            "-o",
            str(out_file),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert out_file.is_file()
    payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert payload["all_passed"] is True
    assert {g["domain"] for g in payload["games"]} == {"cyberpunk2077"}


def test_portable_paths_checks_enabled_deploy_order_paths(tmp_path: Path) -> None:
    """Enabled deploy_order path fields must resolve cleanly; invalid paths fail."""
    valid_plugin = BaseGamePlugin(
        game_id="Test Game",
        domain_name="test_game",
        display_name="Test Game",
        steam_app_id="999001",
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="lsx_manifest",
            output_file="Data/loadorder.txt",
            proton_output_file="%LOCALAPPDATA%/TestGame/modsettings.lsx",
            native_output_file="$XDG_DATA_HOME/TestGame/modsettings.lsx",
            plugins_txt_path="%LOCALAPPDATA%/TestGame/plugins.txt",
            loadorder_txt_path="%LOCALAPPDATA%/TestGame/loadorder.txt",
        ),
    )
    env = _seed_fake_game_env(valid_plugin, tmp_path / "valid")
    outcome = _check_portable_paths(valid_plugin, env["game_dir"], env["prefix_dir"])
    assert outcome.passed, outcome.errors
    assert "5 deploy_order paths" in outcome.details

    bad_plugin = BaseGamePlugin(
        game_id="Test Game",
        domain_name="test_game",
        display_name="Test Game",
        steam_app_id="999002",
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="plugins_txt",
            plugins_txt_path="%UNSUPPORTED_TOKEN%/TestGame/plugins.txt",
            loadorder_txt_path="../../escape/loadorder.txt",
        ),
    )
    bad_outcome = _check_portable_paths(bad_plugin, env["game_dir"], env["prefix_dir"])
    assert not bad_outcome.passed
    joined = " ".join(bad_outcome.errors)
    assert "deploy_order.plugins_txt_path" in joined
    assert "deploy_order.loadorder_txt_path" in joined

    disabled_plugin = BaseGamePlugin(
        game_id="Test Game",
        domain_name="test_game",
        display_name="Test Game",
        deploy_order=DeployOrderConfig(
            enabled=False,
            output_file="%UNSUPPORTED_TOKEN%/ignored.txt",
        ),
    )
    disabled_outcome = _check_portable_paths(disabled_plugin, env["game_dir"], env["prefix_dir"])
    assert disabled_outcome.passed


def test_archive_transform_rules_passes_for_reachable_valid_rules(tmp_path: Path) -> None:
    """Non-overlapping transform rules routing to accepted deployment paths pass."""
    plugin = BaseGamePlugin(
        game_id="Test Game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_rules=[
            DeploymentRule(pattern="Content/Paks/~mods/**", strategy="hardlink"),
            DeploymentRule(pattern="**", strategy="ignore"),
        ],
        archive_transforms=[
            ArchiveTransformRule(
                id="route_mods_dir",
                name="Route ~mods directory",
                when=ArchiveTransformCondition(
                    has_any=["~mods/**"],
                    missing_all=["Content/Paks/**"],
                ),
                route=[ArchiveTransformMapping(match="~mods/**", to="Content/Paks/~mods")],
            ),
            ArchiveTransformRule(
                id="route_loose_pak",
                name="Route loose pak",
                when=ArchiveTransformCondition(
                    has_any=["*.pak"],
                    missing_all=["Content/Paks/**", "~mods/**"],
                ),
                route=[ArchiveTransformMapping(match="*.pak", to="Content/Paks/~mods")],
            ),
        ],
    )
    db = DatabaseManager(tmp_path / "compat.db")
    try:
        outcome = _check_archive_transform_rules(plugin, tmp_path / "work", db)
    finally:
        db.close()

    assert outcome.passed, outcome.errors
    assert "Verified 2/2" in outcome.details


def test_archive_transform_rules_detects_shadowed_dead_rule(tmp_path: Path) -> None:
    """A rule unconditionally shadowed by an earlier rule must be flagged as unreachable."""
    plugin = BaseGamePlugin(
        game_id="Test Game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_rules=[
            DeploymentRule(pattern="Plugins/**", strategy="hardlink"),
            DeploymentRule(pattern="**", strategy="ignore"),
        ],
        archive_transforms=[
            ArchiveTransformRule(
                id="broad_dll_rule",
                name="Broad DLL Rule",
                when=ArchiveTransformCondition(has_any=["*.dll"]),
                route=[ArchiveTransformMapping(match="*.dll", to="Plugins")],
            ),
            ArchiveTransformRule(
                id="dead_shadowed_rule",
                name="Dead Shadowed Rule",
                when=ArchiveTransformCondition(
                    has_any=["*.dll"],
                    missing_all=["Plugins/**"],
                ),
                route=[ArchiveTransformMapping(match="*.dll", to="Plugins")],
            ),
        ],
    )
    db = DatabaseManager(tmp_path / "compat.db")
    try:
        outcome = _check_archive_transform_rules(plugin, tmp_path / "work", db)
    finally:
        db.close()

    assert not outcome.passed
    joined = " ".join(outcome.errors)
    assert "dead_shadowed_rule" in joined
    assert "broad_dll_rule" in joined


def test_archive_transform_rules_detects_transform_routing_to_ignored_path(
    tmp_path: Path,
) -> None:
    """A transform rule whose routed output is ignored by deployment_rules must fail."""
    plugin = BaseGamePlugin(
        game_id="Test Game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_rules=[
            DeploymentRule(pattern="Content/Paks/**", strategy="hardlink"),
            DeploymentRule(pattern="**", strategy="ignore"),
        ],
        archive_transforms=[
            ArchiveTransformRule(
                id="misrouted_pak_rule",
                name="Misrouted PAK Rule",
                when=ArchiveTransformCondition(
                    has_any=["*.pak"],
                    missing_all=["Content/Paks/**"],
                ),
                route=[ArchiveTransformMapping(match="*.pak", to="WrongDir/Paks")],
            ),
        ],
    )
    db = DatabaseManager(tmp_path / "compat.db")
    try:
        outcome = _check_archive_transform_rules(plugin, tmp_path / "work", db)
    finally:
        db.close()

    assert not outcome.passed
    joined = " ".join(outcome.errors)
    assert "misrouted_pak_rule" in joined
    assert "WrongDir/Paks/" in joined
    assert "ignored by deployment_rules" in joined
