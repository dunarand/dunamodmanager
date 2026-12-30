"""Tests for the offline Docker game-config compatibility verification suite."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from docker.scenarios.scenario_lib.game_compat import (
    DEFAULT_CATALOG_DIR,
    load_compat_catalog,
    verify_game_config,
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
