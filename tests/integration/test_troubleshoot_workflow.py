"""Integration tests for Troubleshooting system with synthetic game fixtures and hooks."""

import zipfile
from typing import Any
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.troubleshooting.bisector import BisectorStage
from dunamodmanager.core.troubleshooting.context import TroubleshootingContext
from dunamodmanager.core.troubleshooting.engine import TroubleshootingEngine
from dunamodmanager.core.troubleshooting.models import (
    ResolutionActionType,
    TroubleshootNodeType,
    TroubleshootSeverity,
)
from dunamodmanager.core.troubleshooting.session import TroubleshootingSessionManager
from tests.integration.identity_helpers import mod_identity

CORE_FRAMEWORK_UID = "00000000-0000-4000-8000-000000000001"
SCRIPT_COMPILER_UID = "00000000-0000-4000-8000-000000000002"
CULPRIT_MOD_UID = "00000000-0000-4000-8000-000000000003"
REGULAR_MOD_UID = "00000000-0000-4000-8000-000000000004"

SYNTHETIC_TROUBLESHOOT_YAML = """schema_version: 1
game_id: "test_game"

preflight_checks:
  - id: "staging_integrity"
    tool: "verify_deployments"
    label: "Verify Staged File Deployment Integrity"
    description: "Scan deployed game directory for broken links or desynchronized files."
  - id: "dependency_check"
    tool: "check_dependencies"
    label: "Check for Missing Mod Prerequisites"
    description: "Verify all required framework libraries and prerequisites are installed."
  - id: "conflict_check"
    tool: "check_conflicts"
    label: "Check for File Collisions & Mod Conflicts"
    description: "Scan active mods for unresolved file collisions and duplicate variants."
  - id: "gamelogs_parser"
    tool: "gamelogs_parser"
    label: "Parse Latest Game Logs"
    description: "Scan recent game and engine logs for crash signatures and error messages."

entry_point: "select_symptom"

steps:
  select_symptom:
    type: "question"
    title: "What issue are you encountering?"
    description: "Select the symptom that best describes your problem."
    options:
      - id: "crash_startup"
        label: "Game crashes immediately on launch"
        icon: "dialog-error-symbolic"
        next: "analyze_startup_logs"
      - id: "script_error"
        label: "Script compilation error popup"
        icon: "code-symbolic"
        next: "run_script_hook"
      - id: "crash_gameplay"
        label: "Game crashes randomly during gameplay"
        icon: "system-run-symbolic"
        next: "start_bisection"

  analyze_startup_logs:
    type: "action"
    tool: "parse_game_logs"
    next: "start_bisection"

  run_script_hook:
    type: "custom_python"
    module: "troubleshoot_hooks"
    function: "triage_script_errors"
    fallback_next: "start_bisection"

  start_bisection:
    type: "bisector"
    capture_snapshot: true
    mode: "culprit"
    initial_conflict_check: true
    exclude_tiers:
      - "core_engine"
    preserve_dependencies: true
    on_complete: "show_bisection_resolution"
"""

SYNTHETIC_TROUBLESHOOT_HOOKS = r'''"""Synthetic troubleshooting hooks for test_game."""

from __future__ import annotations

import re
from typing import Any

from dunamodmanager.core.troubleshooting.context import TroubleshootingContext
from dunamodmanager.core.troubleshooting.models import (
    ResolutionAction,
    StepResult,
    TroubleshootSeverity,
)


def triage_script_errors(context: TroubleshootingContext) -> StepResult:
    """Parse game log for script errors and return remediation actions."""
    candidate_logs = ("logs/script.log", "logs/engine.log")
    log_text: str | None = None
    for log_path in candidate_logs:
        log_text = context.read_game_log(log_path)
        if log_text:
            break

    if not log_text:
        return StepResult.checkpoint(
            next_step_id="start_bisection",
            title="Script Log Not Found",
            message="No script log was found in game directory.",
            severity=TroubleshootSeverity.INFO,
            findings=["logs/script.log not found"],
        )

    lines = log_text.splitlines()
    error_lines = [
        line.strip()
        for line in lines
        if "[ERROR]" in line or "compilation failed" in line.lower()
    ]

    if not error_lines:
        return StepResult.checkpoint(
            next_step_id="start_bisection",
            title="No Script Errors Detected",
            message="Script compilation clean. Proceeding to bisection.",
            severity=TroubleshootSeverity.INFO,
            findings=["0 compilation errors found"],
        )

    culprit_keyword = ""
    for line in error_lines:
        match = re.search(r"scripts[/\\]([^/\\]+)", line, re.IGNORECASE)
        if match:
            culprit_keyword = match.group(1)
            break

    active_mods = context.mods.get_active_mods()
    matched_mod: dict[str, Any] | None = None
    if culprit_keyword:
        for mod in active_mods:
            mod_name = str(mod.get("name", ""))
            if culprit_keyword.lower() in mod_name.lower():
                matched_mod = mod
                break

    actions: list[ResolutionAction] = []
    if matched_mod:
        mod_uid = str(matched_mod.get("mod_uid", ""))
        mod_name = str(matched_mod.get("name", culprit_keyword))
        actions.append(
            ResolutionAction(
                type="disable_mod",
                label=f"Disable Culprit Mod: {mod_name}",
                description=f"Disable {mod_name} ({mod_uid}) to prevent script errors",
                target=mod_uid,
            )
        )
        actions.append(
            ResolutionAction(
                type="reinstall_mod",
                label=f"Clean Reinstall Mod: {mod_name}",
                description=f"Clean reinstall files for {mod_name} to restore uncorrupted scripts",
                target=mod_uid,
            )
        )

    return StepResult.resolution(
        title="Script Compilation Failure",
        description=f"Found script compilation error in {culprit_keyword or 'unknown'}",
        severity=TroubleshootSeverity.ERROR,
        actions=actions,
    )
'''


@pytest.fixture
def synthetic_troubleshoot_env(test_plugin: BaseGamePlugin) -> BaseGamePlugin:
    """Fixture providing synthetic troubleshoot config and hooks for test_game."""
    user_plugins_dir = config.config_dir / "plugins" / test_plugin.game_id
    user_plugins_dir.mkdir(parents=True, exist_ok=True)
    (user_plugins_dir / "troubleshoot.yaml").write_text(
        SYNTHETIC_TROUBLESHOOT_YAML, encoding="utf-8"
    )
    (user_plugins_dir / "troubleshoot_hooks.py").write_text(
        SYNTHETIC_TROUBLESHOOT_HOOKS, encoding="utf-8"
    )
    return test_plugin


@pytest.fixture
def mock_manager() -> MagicMock:
    """Fixture providing a mock ModManager with active mods using permanent UUID identities."""
    mgr = MagicMock()
    mock_db = MagicMock()
    mgr.db = mock_db

    installed = [
        {
            "id": CORE_FRAMEWORK_UID,
            "mod_uid": CORE_FRAMEWORK_UID,
            "name": "Core Framework",
            "title": "Core Framework",
            "status": "enabled",
            "is_enabled": True,
            "tier": "core_engine",
        },
        {
            "id": SCRIPT_COMPILER_UID,
            "mod_uid": SCRIPT_COMPILER_UID,
            "name": "Script Compiler",
            "title": "Script Compiler",
            "status": "enabled",
            "is_enabled": True,
            "tier": "core_engine",
        },
        {
            "id": CULPRIT_MOD_UID,
            "mod_uid": CULPRIT_MOD_UID,
            "name": "Custom Widget Mod",
            "title": "Custom Widget Mod",
            "status": "enabled",
            "is_enabled": True,
            "tier": "regular",
        },
        {
            "id": REGULAR_MOD_UID,
            "mod_uid": REGULAR_MOD_UID,
            "name": "Virtual Vehicle Pack",
            "title": "Virtual Vehicle Pack",
            "status": "enabled",
            "is_enabled": True,
            "tier": "regular",
        },
    ]
    enabled_ids = {m["mod_uid"] for m in installed}

    def _current_mods(_game_id: str | None = None) -> list[dict[str, Any]]:
        return [
            {
                **m,
                "is_enabled": m["mod_uid"] in enabled_ids,
                "status": "enabled" if m["mod_uid"] in enabled_ids else "disabled",
            }
            for m in installed
        ]

    def _enable_batch(_game_id: str, items: list[Any], **_kw: Any) -> None:
        enabled_ids.update(str(item[0]) for item in items)

    def _disable_batch(_game_id: str, items: list[Any], **_kw: Any) -> None:
        enabled_ids.difference_update(str(item[0]) for item in items)

    mgr.disable_mods_batch.side_effect = _disable_batch
    mgr.enable_mods_batch.side_effect = _enable_batch
    mock_db.get_installed_mods.return_value = installed
    mgr.get_installed_mods.return_value = installed
    mgr.get_local_mods.side_effect = _current_mods
    mgr.get_local_mods.return_value = installed
    mgr.get_mod_title.side_effect = lambda _gid, uid: {
        m["mod_uid"]: m["title"] for m in installed
    }.get(uid, "Unknown Mod")
    return mgr


def test_troubleshoot_config_loading(synthetic_troubleshoot_env: BaseGamePlugin) -> None:
    """Test loading and validating synthetic troubleshoot.yaml."""
    engine = TroubleshootingEngine()
    cfg = engine.load_config(synthetic_troubleshoot_env.game_id)

    assert cfg.game_id == synthetic_troubleshoot_env.game_id
    assert cfg.entry_point == "select_symptom"
    assert len(cfg.preflight_checks) >= 2
    assert "select_symptom" in cfg.steps
    assert "run_script_hook" in cfg.steps
    assert "start_bisection" in cfg.steps

    symptom_step = cfg.steps["select_symptom"]
    assert symptom_step.type == TroubleshootNodeType.QUESTION
    assert len(symptom_step.options) >= 3


@pytest.mark.parametrize("has_broken_deployment", [False, True])
def test_troubleshoot_preflight_checks(
    synthetic_troubleshoot_env: BaseGamePlugin,
    has_broken_deployment: bool,
) -> None:
    plugin = synthetic_troubleshoot_env
    engine = TroubleshootingEngine()
    cfg = engine.load_config(plugin.game_id)

    title = "Widget Mod"
    provider_mod_id = "300"
    file_name = f"{title}-{provider_mod_id}-1-0-1700000000.zip"
    relative_file = "mods/widget.lua"
    download_dir = config.get_game_download_dir(plugin.game_id)
    with zipfile.ZipFile(download_dir / file_name, "w") as archive:
        archive.writestr(relative_file, "widget payload")

    with ModManager() as manager:
        mod_uid = mod_identity(manager.db, plugin.game_id, provider_mod_id)
        manager.db.save_mod_metadata(plugin.game_id, mod_uid, {"name": title})
        manager.db.save_local_file(plugin.game_id, mod_uid, file_name, ModStatus.DOWNLOADED)
        manager.enable_mod(plugin.game_id, mod_uid, title, file_name=file_name)
        deployed = plugin.deployment_root / relative_file
        assert deployed.is_symlink() and deployed.read_text() == "widget payload"
        if has_broken_deployment:
            deployed.unlink()

        context = TroubleshootingContext(
            game_id=plugin.game_id,
            game_path=plugin.deployment_root,
            deployment_root=plugin.deployment_root,
            manager=manager,
            session=TroubleshootingSessionManager(),
        )
        results = engine.run_all_preflights(cfg, context)

    assert [(result["id"], result["status"]) for result in results] == [
        ("staging_integrity", "error" if has_broken_deployment else "pass"),
        ("dependency_check", "pass"),
        ("conflict_check", "pass"),
        ("gamelogs_parser", "pass"),
    ]
    assert context.get_state("unresolved_conflicts_count") == 0
    expected_findings = (
        [f"[{title}] Symlink missing at {relative_file}"] if has_broken_deployment else []
    )
    assert results[0]["findings"] == expected_findings


def test_troubleshoot_hook_identifies_culprit_mod(
    synthetic_troubleshoot_env: BaseGamePlugin,
    mock_manager: MagicMock,
) -> None:
    """Test custom hook triage identifies the faulting mod from log traceback."""
    game_root = synthetic_troubleshoot_env.deployment_root
    log_file = game_root / "logs" / "script.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text(
        "[INFO] Initializing script compilation...\n"
        "[ERROR] At /scripts/Custom Widget Mod/widget_core.reds:45:12:\n"
        "        Function 'ApplyFx' does not exist on type 'Widget'\n"
        "[ERROR] Script compilation failed with 1 error(s)\n",
        encoding="utf-8",
    )

    engine = TroubleshootingEngine()
    cfg = engine.load_config(synthetic_troubleshoot_env.game_id)
    session = TroubleshootingSessionManager()

    context = TroubleshootingContext(
        game_id=synthetic_troubleshoot_env.game_id,
        game_path=game_root,
        deployment_root=game_root,
        manager=mock_manager,
        session=session,
    )

    step_res = engine.execute_step(cfg, "run_script_hook", context)

    assert step_res.is_resolution is True
    assert step_res.resolution_title == "Script Compilation Failure"
    assert step_res.resolution_severity == TroubleshootSeverity.ERROR
    assert "Custom Widget Mod" in (step_res.resolution_description or "")

    actions = step_res.resolution_actions
    assert len(actions) >= 2

    disable_act = next(
        (a for a in actions if a.action_type == ResolutionActionType.DISABLE_MOD), None
    )
    assert disable_act is not None
    assert disable_act.target == CULPRIT_MOD_UID

    reinstall_act = next(
        (a for a in actions if a.action_type == ResolutionActionType.REINSTALL_MOD), None
    )
    assert reinstall_act is not None
    assert reinstall_act.target == CULPRIT_MOD_UID


def test_troubleshoot_hook_fallback_to_bisection_when_clean(
    synthetic_troubleshoot_env: BaseGamePlugin,
    mock_manager: MagicMock,
) -> None:
    """Test custom hook falls back to bisection when no script errors are present."""
    game_root = synthetic_troubleshoot_env.deployment_root
    log_file = game_root / "logs" / "script.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text(
        "[INFO] Initializing script compilation...\n"
        "[INFO] Compilation completed successfully in 120ms\n",
        encoding="utf-8",
    )

    engine = TroubleshootingEngine()
    cfg = engine.load_config(synthetic_troubleshoot_env.game_id)
    session = TroubleshootingSessionManager()

    context = TroubleshootingContext(
        game_id=synthetic_troubleshoot_env.game_id,
        game_path=game_root,
        deployment_root=game_root,
        manager=mock_manager,
        session=session,
    )

    step_res = engine.execute_step(cfg, "run_script_hook", context)

    assert step_res.is_resolution is False
    assert step_res.next_step_id == "start_bisection"


def test_full_troubleshooting_and_bisection_flow(
    synthetic_troubleshoot_env: BaseGamePlugin,
    mock_manager: MagicMock,
) -> None:
    """Test end-to-end user path: symptom question -> bisector rounds -> resolution."""
    game_id = synthetic_troubleshoot_env.game_id
    game_root = synthetic_troubleshoot_env.deployment_root
    engine = TroubleshootingEngine()
    cfg = engine.load_config(game_id)
    session = TroubleshootingSessionManager()

    context = TroubleshootingContext(
        game_id=game_id,
        game_path=game_root,
        deployment_root=game_root,
        manager=mock_manager,
        session=session,
    )

    # 1. User answers symptom question: "crash_gameplay"
    q_res = engine.execute_step(cfg, "select_symptom", context, user_input="crash_gameplay")
    assert q_res.next_step_id == "start_bisection"

    # 2. Transition to bisector step
    b_res = engine.execute_step(cfg, "start_bisection", context)
    assert b_res.data.get("type") == "bisector"

    # 3. Initialize Bisector Engine
    bisector = engine.create_bisector(context)
    bisector.auto_deploy = True
    step1 = bisector.start_bisection(game_id)

    assert step1.stage == BisectorStage.STAGE_0_VANILLA
    assert len(step1.deployed_mod_uids) == 0

    # Stage 0: Game ran cleanly with 0 mods
    step2 = bisector.record_outcome(game_id, crashed=False)
    assert step2.stage == BisectorStage.STAGE_1_FRAMEWORK

    # Stage 1: Game ran cleanly with core engine frameworks
    step3 = bisector.record_outcome(game_id, crashed=False)
    assert step3.stage == BisectorStage.STAGE_2_BISECTION

    # The game crashes exactly when the faulty mod is deployed.
    final_step = step3
    for _ in range(len(mock_manager.get_local_mods.return_value) * 2):
        if final_step.is_terminal:
            break
        mock_manager.enable_mods_batch.reset_mock()
        final_step = bisector.record_outcome(
            game_id, crashed=CULPRIT_MOD_UID in final_step.deployed_mod_uids
        )

    assert final_step.is_terminal
    assert final_step.culprit_mod_uid == CULPRIT_MOD_UID
    assert final_step.resolution_title is not None
    assert final_step.resolution_actions
    assert bisector.currently_deployed_ids == {
        CORE_FRAMEWORK_UID,
        SCRIPT_COMPILER_UID,
        CULPRIT_MOD_UID,
        REGULAR_MOD_UID,
    }
    restore_call = mock_manager.enable_mods_batch.call_args
    assert restore_call.args[0] == game_id
    assert {item[0] for item in restore_call.args[1]} == {REGULAR_MOD_UID}
    assert restore_call.kwargs["batch_db_update"] is True
