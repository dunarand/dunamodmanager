"""Real scenario CLI lifecycle, oracle infrastructure, and candidate preparation."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from docker.scenarios.seed_modlist import resolve_catalog_path
from dunamodmanager.core.dev.catalog import load_scenario_catalog

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "docker/scenarios/seed_modlist.py"
CASES = (
    "culprit",
    "conflict",
    "conflict_bisection",
    "no_issues",
    "vanilla_damaged",
    "framework_crash",
    "save_prereq",
    "dependency_propagation",
    "filtered_path",
    "filtered_dep",
)


@pytest.fixture
def cli_env(tmp_path):
    env = dict(os.environ, HOME=str(tmp_path), DMM_DEV_ALLOW_HOST="1")
    for kind in ("CONFIG", "DATA", "CACHE", "STATE"):
        env[f"XDG_{kind}_HOME"] = str(tmp_path / kind.lower())
    for key in (
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "BROADWAY_DISPLAY",
        "GDK_BACKEND",
        "DMM_DEV_SCENARIO",
        "DMM_DEV_SCENARIO_PHASE",
        "DMM_DEV_STRESS_MODS",
        "DMM_DEV_FAKE_CONFLICTS",
        "DMM_DEV_FAKE_TROUBLESHOOT",
    ):
        env.pop(key, None)
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + str(ROOT)
    return env


def run_cli(env, *args):
    return subprocess.run(
        [sys.executable, str(CLI), *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def checked(env, *args):
    result = run_cli(env, *args)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@pytest.mark.parametrize("previous_game", [False, True])
def test_stress_lifecycle_uses_explicit_domain_and_active_count(cli_env, previous_game):
    if previous_game:
        checked(cli_env, "seed", "--scenario", "update_chains")
    output = checked(cli_env, "seed", "--scenario", "stress", "--count", "10", "--force")
    assert "Installed: 10 mods (0 failures)" in output
    catalog_path = Path(cli_env["HOME"]) / ".cache/dmm-dev/scenarios/stress/stress_10.json"
    catalog = load_scenario_catalog(catalog_path)
    assert catalog.game_domain
    checked(cli_env, "list")
    checked(cli_env, "phase")
    checked(cli_env, "phase", "--set", "published")
    checked(cli_env, "phase", "--set", "installed")
    # Reuse the existing deployment root after switching to another active game.
    checked(cli_env, "seed", "--scenario", "update_chains")
    raw = json.loads(catalog_path.read_text())
    raw["game_domain"] = ""
    catalog_path.write_text(json.dumps(raw))
    checked(cli_env, "seed", "--scenario", "stress", "--count", "10")
    # The active pointer can also refer to a legacy invalid cache at reset time.
    catalog_path.write_text(json.dumps(raw))
    output = checked(cli_env, "reset", "--scenario", "stress")
    assert output.count("Removed mod [") == len(catalog.mods)
    assert not catalog_path.exists()
    assert "No scenario is currently active" in run_cli(cli_env, "phase").stdout


def test_cached_empty_domain_is_repaired_without_regenerating_mods(tmp_path):
    path = resolve_catalog_path("stress", count=3)
    raw = json.loads(path.read_text())
    raw["game_domain"] = ""
    raw["mods"][0]["name"] = "Retained synthetic fixture"
    path.write_text(json.dumps(raw))
    assert resolve_catalog_path("stress", count=3) == path
    repaired = json.loads(path.read_text())
    assert repaired["game_domain"]
    assert repaired["mods"] == raw["mods"]


def test_cached_catalog_write_failure_preserves_original(monkeypatch):
    path = resolve_catalog_path("stress", count=3)
    raw = json.loads(path.read_text())
    raw["game_domain"] = ""
    path.write_text(json.dumps(raw))
    original = path.read_bytes()

    def no_space(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("dunamodmanager.core.utils.atomic_io.os.replace", no_space)
    with pytest.raises(OSError):
        resolve_catalog_path("stress", count=3)
    assert path.read_bytes() == original
    assert not list(path.parent.glob("*.tmp"))


def test_security_cli_initializes_real_oracle_and_returns_all_verdicts(cli_env):
    output = checked(cli_env, "seed", "--scenario", "security", "--force")
    assert "Summary: 25 passed, 0 failed out of 25 total threat cases." in output
    assert output.count("PASS (") == 25


def test_security_display_unavailable_is_infrastructure_error(cli_env):
    script = (
        "from unittest.mock import patch; "
        "from docker.scenarios.seed_modlist import main; "
        "import sys; "
        "\nwith patch('scripts.test_display.shutil.which', return_value=None):\n"
        " sys.exit(main(['seed','--scenario','security']))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        env=cli_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert "Infrastructure error starting security oracle" in result.stdout
    assert "PASS (" not in result.stdout
    assert "threat case(s) failed evaluation" not in result.stdout


@pytest.mark.parametrize("case", CASES)
def test_bisection_case_independent(cli_env, case):
    result = run_cli(cli_env, "bisect", "--case", case)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Step 1" in result.stdout


def test_bisection_cases_sequential(cli_env):
    for case in CASES:
        result = run_cli(cli_env, "bisect", "--case", case)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Step 1" in result.stdout


def test_bisection_restores_disabled_fixture_baseline(cli_env):
    checked(cli_env, "bisect", "--case", "culprit")
    script = """
from pathlib import Path
from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.dev.catalog import load_scenario_catalog
from dunamodmanager.core.models.enums import is_mod_dict_enabled
catalog = load_scenario_catalog(Path('docker/scenarios/catalogs/bisection.yaml'))
manager = ModManager(DatabaseManager(config.db_path))
mods = manager.get_local_mods(catalog.game_domain)
assert mods and all(is_mod_dict_enabled(mod) for mod in mods)
items = [(mod['mod_uid'], mod['title'], mod['active_file_name']) for mod in mods]
result = manager.disable_mods_batch(catalog.game_domain, items)
assert not result.failed and len(result.successful) == len(items)
assert not any(is_mod_dict_enabled(mod) for mod in manager.get_local_mods(catalog.game_domain))
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        env=cli_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    output = checked(cli_env, "bisect", "--case", "dependency_propagation")
    assert "Restoring the installed bisection fixture baseline" in output
    assert "Verified: Transitive dependency" in output


def test_bisection_fixtures_survive_ui_game_switch_without_reconstruction(cli_env):
    """UI game switch benchmark must not corrupt persistent settings or force bisection rebuild."""
    checked(cli_env, "seed", "--scenario", "bisection", "--force")
    settings_file = Path(cli_env["XDG_CONFIG_HOME"]) / "dunamodmanager" / "settings.json"
    settings_before = settings_file.read_bytes() if settings_file.exists() else None

    ui_bench_script = ROOT / "docker/scenarios/benchmark_ui_stress.py"
    ui_env = dict(cli_env)
    for k in ("DISPLAY", "WAYLAND_DISPLAY", "BROADWAY_DISPLAY", "XAUTHORITY", "GDK_BACKEND"):
        if k in os.environ:
            ui_env[k] = os.environ[k]
    ui_proc = subprocess.run(
        [
            sys.executable,
            str(ui_bench_script),
            "--suite",
            "game-switch",
            "--count",
            "4",
            "--mock",
            "--json",
        ],
        cwd=ROOT,
        env=ui_env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert ui_proc.returncode == 0, ui_proc.stdout + ui_proc.stderr
    settings_after = settings_file.read_bytes() if settings_file.exists() else None
    assert settings_after == settings_before

    output = checked(cli_env, "bisect", "--case", "culprit")
    assert "Unavailable fixture IDs:" not in output
    assert "Restoring the installed bisection fixture baseline" not in output
    assert "Culprit Mod Isolated & Verified" in output


@pytest.mark.usefixtures("allow_host_dev_scripts")
def test_bisection_failed_seed_does_not_navigate(monkeypatch, capsys):
    from docker.scenarios import seed_modlist

    monkeypatch.setattr(seed_modlist, "get_scenario_state", lambda: (None, "installed"))
    monkeypatch.setattr(seed_modlist, "cmd_seed", lambda args: 1)
    assert seed_modlist.main(["bisect", "--case", "dependency_propagation"]) == 1
    assert "fixture seeding failed; navigation was not started" in capsys.readouterr().out


@pytest.mark.usefixtures("allow_host_dev_scripts")
def test_bisection_unavailable_fixtures_returns_actionable_error(monkeypatch, capsys):
    from docker.scenarios import seed_modlist
    from dunamodmanager.core.manager import ModManager

    monkeypatch.setattr(seed_modlist, "cmd_seed", lambda args: 0)
    monkeypatch.setattr(ModManager, "get_local_mods", lambda *args, **kwargs: [])
    assert seed_modlist.main(["bisect", "--case", "filtered_path"]) == 1
    output = capsys.readouterr().out
    assert "requires enabled installed fixtures" in output
    assert "seed --scenario bisection --force" in output
    assert "Starting automated bisection navigation" not in output


def test_bisection_restores_files_missing_between_invocations(cli_env):
    checked(cli_env, "bisect", "--case", "culprit")
    script = """
import os
import shutil
from pathlib import Path
from dunamodmanager.core.config import config
from dunamodmanager.core.dev.catalog import load_scenario_catalog
catalog = load_scenario_catalog(Path('docker/scenarios/catalogs/bisection.yaml'))
for root in (config.get_game_download_dir(catalog.game_domain),
             config.get_game_staging_dir(catalog.game_domain)):
 assert root.resolve().is_relative_to(Path(os.environ['HOME']).resolve())
 shutil.rmtree(root)
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        env=cli_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    output = checked(cli_env, "bisect", "--case", "filtered_dep")
    assert "Unavailable fixture IDs" in output
    assert "Restoring the installed bisection fixture baseline" in output
    assert "Bisection Complete! Terminal: True" in output


def test_cached_nonempty_invalid_domain_still_rejected():
    path = resolve_catalog_path("stress", count=3)
    raw = json.loads(path.read_text())
    raw["game_domain"] = "../invalid_game"
    path.write_text(json.dumps(raw))
    original = path.read_bytes()
    with pytest.raises(ValueError, match="non-empty game domain"):
        resolve_catalog_path("stress", count=3)
    assert path.read_bytes() == original


@pytest.mark.gui
@pytest.mark.usefixtures("allow_host_dev_scripts")
def test_embedded_security_seed_preserves_callers_display(monkeypatch):
    from gi.repository import Gdk, Gtk

    from docker.scenarios import seed_modlist

    assert Gtk.init_check()
    display = Gdk.Display.get_default()
    assert display is not None and not display.is_closed()
    monkeypatch.setattr(seed_modlist, "_seed_catalog", lambda args, path: 0)
    assert seed_modlist.main(["seed", "--scenario", "security"]) == 0
    assert Gdk.Display.get_default() == display and not display.is_closed()
