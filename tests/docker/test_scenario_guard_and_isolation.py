"""Unit tests for scenario script import behavior and RecipeInspector restoration."""

from __future__ import annotations

# ruff: noqa: E402
import errno
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pytest

from docker.scenarios.scenario_lib.benchmark_environment import benchmark_environment
from docker.scenarios.scenario_lib.identities import scenario_mod_uid
from docker.scenarios.scenario_lib.recipe_inspector import RecipeInspector
from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.dev.catalog import ScenarioMod
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.registry import plugin_registry


def test_lazy_ui_suite_imports(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify docker.scenarios.scenario_lib.suites does not import UI packages until requested."""
    ui_module_keys = [
        "docker.scenarios.scenario_lib.suites.activity_feed_ui",
        "docker.scenarios.scenario_lib.suites.analytics_ui",
        "docker.scenarios.scenario_lib.suites.dependency_analyzer_ui",
        "docker.scenarios.scenario_lib.suites.deploy_order_ui",
        "docker.scenarios.scenario_lib.suites.game_switch_ui",
        "dunamodmanager.gui.activity_feed.pane",
    ]
    # Remove cached UI modules and suites module if any are present
    for mod_key in ["docker.scenarios.scenario_lib.suites", *ui_module_keys]:
        # Record even absent entries so imports performed by this test are removed.
        monkeypatch.setitem(sys.modules, mod_key, sys.modules.get(mod_key))
        monkeypatch.delitem(sys.modules, mod_key)

    import docker.scenarios.scenario_lib.suites as suites

    # Verify none of the UI modules were imported by importing suites
    for mod_key in ui_module_keys:
        assert mod_key not in sys.modules, f"{mod_key} was eagerly imported"

    # Verify all 10 suite entrypoints appear in dir(suites) and __all__
    for export in (
        "run_analytics_benchmark",
        "run_bisect_benchmark",
        "run_deploy_order_benchmark",
        "run_game_switch_benchmark",
        "run_recipes_benchmark",
        "run_activity_feed_ui_benchmark",
        "run_analytics_ui_benchmark",
        "run_dependency_analyzer_ui_benchmark",
        "run_deploy_order_ui_benchmark",
        "run_game_switch_ui_benchmark",
    ):
        assert export in dir(suites)
        assert export in suites.__all__

    # Accessing an engine benchmark should NOT load UI modules
    assert callable(suites.run_analytics_benchmark)
    for mod_key in ui_module_keys:
        assert mod_key not in sys.modules

    # Accessing a UI benchmark loads it lazily on demand in an isolated subprocess
    # so we do not import GTK without display in this pytest process
    probe_code = (
        "import sys\n"
        "from pathlib import Path\n"
        "repo_root = Path('.').resolve()\n"
        "sys.path.insert(0, str(repo_root))\n"
        "sys.path.insert(0, str(repo_root / 'src'))\n"
        "import docker.scenarios.scenario_lib.suites as suites\n"
        "assert 'docker.scenarios.scenario_lib.suites.activity_feed_ui' not in sys.modules\n"
        "ui_bench = suites.run_activity_feed_ui_benchmark\n"
        "assert callable(ui_bench)\n"
        "assert 'docker.scenarios.scenario_lib.suites.activity_feed_ui' in sys.modules\n"
    )
    res = subprocess.run(
        [sys.executable, "-c", probe_code],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert res.returncode == 0, f"Lazy import subprocess failed: {res.stderr}"


def _make_subprocess_env(scratch_home: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(scratch_home),
        "PYTHONPATH": f"{REPO_ROOT}:{REPO_ROOT / 'src'}",
        "XDG_CONFIG_HOME": str(scratch_home / ".config"),
        "XDG_DATA_HOME": str(scratch_home / ".local" / "share"),
        "XDG_STATE_HOME": str(scratch_home / ".local" / "state"),
        "XDG_CACHE_HOME": str(scratch_home / ".cache"),
    }


def test_imports_create_no_host_application_state(tmp_path: Path) -> None:
    """Verify importing any scenario module in fresh subprocesses creates zero host state."""
    scratch_home = tmp_path / "scratch_home"
    scratch_home.mkdir()
    env = _make_subprocess_env(scratch_home)

    for mod in (
        "docker.scenarios.seed_modlist",
        "docker.scenarios.benchmark_stress",
        "docker.scenarios.benchmark_ui_stress",
        "docker.scenarios.inspect_recipes",
    ):
        res = subprocess.run(
            [sys.executable, "-c", f"import {mod}"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert res.returncode == 0, f"import {mod} failed: {res.stderr}"

    items = list(scratch_home.rglob("*"))
    assert items == [], f"Unexpected filesystem state created during module imports: {items}"


def test_help_creates_no_host_application_state(tmp_path: Path) -> None:
    """Verify running --help on scenario scripts in fresh subprocesses creates zero state."""
    scratch_home = tmp_path / "scratch_home"
    scratch_home.mkdir()
    env = _make_subprocess_env(scratch_home)

    for script in (
        "docker/scenarios/seed_modlist.py",
        "docker/scenarios/benchmark_stress.py",
        "docker/scenarios/benchmark_ui_stress.py",
        "docker/scenarios/inspect_recipes.py",
    ):
        script_path = str(REPO_ROOT / script)
        res = subprocess.run(
            [sys.executable, script_path, "--help"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert res.returncode == 0, (
            f"{script} --help exited with status {res.returncode}: {res.stderr}"
        )

    # Verify no stateful application directories were created
    items = list(scratch_home.rglob("*"))
    assert items == [], f"Unexpected filesystem state created during --help: {items}"


def test_rejected_host_commands_create_no_application_state_or_display(tmp_path: Path) -> None:
    """Verify commands rejected by container guards exit 1 with zero application state."""
    scratch_home = tmp_path / "scratch_home"
    scratch_home.mkdir()
    env = _make_subprocess_env(scratch_home)

    commands = [
        ("docker/scenarios/seed_modlist.py", ["seed", "--scenario", "update_chains"]),
        ("docker/scenarios/seed_modlist.py", ["phase", "--set", "installed"]),
        ("docker/scenarios/seed_modlist.py", ["reset"]),
        ("docker/scenarios/seed_modlist.py", ["bisect", "--case", "culprit"]),
        ("docker/scenarios/benchmark_stress.py", ["--suite", "core"]),
        ("docker/scenarios/benchmark_ui_stress.py", ["--suite", "sort"]),
        ("docker/scenarios/inspect_recipes.py", ["--catalog", "recipes"]),
    ]

    for script, args in commands:
        script_path = str(REPO_ROOT / script)
        res = subprocess.run(
            [sys.executable, script_path] + args,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert res.returncode == 1, (
            f"{script} {args} did not exit with code 1 on host (got {res.returncode}): {res.stderr}"
        )

    # Zero application or cache directories must exist
    created_items = list(scratch_home.rglob("*"))
    assert created_items == [], f"Host guard leaked state into scratch HOME: {created_items}"


def test_sentinel_staging_survives_recipe_inspector_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RecipeInspector helper calls must stage in dedicated scratch, preserving sentinels."""
    monkeypatch.setenv("DMM_DEV_ALLOW_HOST", "1")
    db_path = tmp_path / "test.db"
    db = DatabaseManager(db_path)
    mgr = ModManager(db=db)

    # Establish sentinel staging directory and marker file under global config.staging_root
    game_domain = "test_game"
    mod_uid = scenario_mod_uid(db, game_domain, 900509)
    sentinel_dir = config.get_game_staging_dir(game_domain) / f"REC09_Multi_File_{mod_uid}"
    sentinel_dir.mkdir(parents=True, exist_ok=True)
    sentinel_file = sentinel_dir / "user_sentinel_keep_safe.txt"
    sentinel_file.write_text("CRITICAL_USER_DATA", encoding="utf-8")

    # Build a synthetic zip for the mod
    zip_path = tmp_path / "REC09_Core_v1.0.0.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("archive/pc/mod/item.archive", b"content")
        zf.writestr("archive/pc/mod/item.xl", b"content")

    mod_data = {
        "mod_id": 900509,
        "name": "REC09 Multi-File",
        "install": [5012],
        "revisions": {
            "installed": {
                "version": "1.0.0",
                "files": [{"file_id": 5012, "file_name": "REC09_Core_v1.0.0.zip"}],
            }
        },
    }
    mod = ScenarioMod.from_dict(mod_data)

    inspector = RecipeInspector(manager=mgr, game_id=game_domain)
    try:
        # Verify inspector owns an isolated scratch staging root distinct from config.staging_root
        assert inspector.staging_root != config.staging_root
        assert inspector._temp_staging_dir is not None

        outcome = inspector.inspect_mod_recipe(
            mod=mod,
            archive_path=zip_path,
            target_file_id=5012,
            target_file_name="REC09_Core_v1.0.0.zip",
        )
        assert outcome.provider_mod_id == 900509

        # Sentinel file in production staging root must survive completely intact
        assert sentinel_file.is_file(), "Pre-existing sentinel staging file was deleted!"
        assert sentinel_file.read_text(encoding="utf-8") == "CRITICAL_USER_DATA"
    finally:
        inspector.close()
        # Clean up sentinel
        sentinel_file.unlink(missing_ok=True)
        sentinel_dir.rmdir()


def test_recipe_inspector_root_restoration_on_success_and_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify deployment_root is restored in finally blocks even when deployment fails."""
    monkeypatch.setenv("DMM_DEV_ALLOW_HOST", "1")
    catalog_path = REPO_ROOT / "docker" / "scenarios" / "catalogs" / "recipes.yaml"

    db_path = tmp_path / "inspect.db"
    db = DatabaseManager(db_path)
    mgr = ModManager(db=db)

    # Create dummy game plugin with an initial deployment root
    initial_root = tmp_path / "original_game_root"
    initial_root.mkdir(parents=True, exist_ok=True)

    dummy_plugin = MagicMock(spec=BaseGamePlugin)
    dummy_plugin.game_id = "test_game"
    dummy_plugin.deployment_root = initial_root
    dummy_plugin.deployment_rules = []

    original_find = plugin_registry.find_plugin
    original_get = plugin_registry.get_plugin
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda gid: dummy_plugin)
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda gid: dummy_plugin)

    inspector = RecipeInspector(manager=mgr, game_id="test_game")
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    # 1. Test benchmark_unstaged_deployment under injected EACCES failure
    import docker.scenarios.scenario_lib.recipe_inspector as ri_module

    def failing_stage_mod(*args: Any, **kwargs: Any) -> list[Any]:
        raise PermissionError(errno.EACCES, "Injected permission failure")

    monkeypatch.setattr(ri_module, "stage_mod", failing_stage_mod)

    with pytest.raises(PermissionError, match="Injected permission failure"):
        inspector.benchmark_unstaged_deployment(catalog_path, cache_base=cache_dir, iterations=1)

    # Plugin deployment_root MUST be restored back to initial_root
    assert dummy_plugin.deployment_root == initial_root

    # 2. Test _benchmark_realistic_deployment under injected failure
    def failing_spec(*args: Any, **kwargs: Any) -> Any:
        raise OSError(errno.EIO, "Injected I/O error")

    monkeypatch.setattr(ri_module.RecipeInspector, "_generate_calibrated_mod_spec", failing_spec)

    monkeypatch.setattr(plugin_registry, "find_plugin", original_find)
    monkeypatch.setattr(plugin_registry, "get_plugin", original_get)
    with benchmark_environment("test_game") as env:
        expected_root = env.plugin.deployment_root
        with RecipeInspector(env.manager, env.game_id) as fixture_inspector:
            with pytest.raises(OSError, match="Injected I/O error"):
                fixture_inspector.run_stress_profile(count=5, extract_mode="mock", environment=env)
        assert env.plugin.deployment_root == expected_root
    assert not env.root.exists()

    # Plugin deployment_root MUST be restored back to initial_root
    assert dummy_plugin.deployment_root == initial_root
    inspector.close()


def test_recipe_inspector_routes_through_production_archive_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify RecipeInspector routes through extract_archive and rejects Zip Slip traversal."""
    monkeypatch.setenv("DMM_DEV_ALLOW_HOST", "1")
    db_path = tmp_path / "test.db"
    db = DatabaseManager(db_path)
    mgr = ModManager(db=db)

    # Construct malicious zip slip archive
    bad_zip = tmp_path / "malicious_slip.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("../../etc_escape.txt", b"escaped content")

    mod_data = {
        "mod_id": 900599,
        "name": "Hostile Slip Mod",
        "install": [9999],
        "revisions": {
            "installed": {
                "version": "1.0.0",
                "files": [{"file_id": 9999, "file_name": "malicious_slip.zip"}],
            }
        },
    }
    mod = ScenarioMod.from_dict(mod_data)

    inspector = RecipeInspector(manager=mgr, game_id="test_game")
    try:
        with pytest.raises(ValueError, match="Path traversal detected"):
            inspector.inspect_mod_recipe(
                mod=mod,
                archive_path=bad_zip,
                target_file_id=9999,
                target_file_name="malicious_slip.zip",
            )
    finally:
        inspector.close()
