"""Unit tests for TroubleshootingEngine state machine and decision tree execution."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.models.game_logs import CrashSignature, DiagnosticSessionReport
from dunamodmanager.core.troubleshooting.context import TroubleshootingContext
from dunamodmanager.core.troubleshooting.engine import TroubleshootingEngine
from dunamodmanager.core.troubleshooting.models import (
    ConditionPredicate,
    PreflightCheck,
    QuestionOption,
    ResolutionAction,
    ResolutionActionType,
    TroubleshootConfig,
    TroubleshootNodeType,
    TroubleshootSeverity,
    TroubleshootStep,
)


def test_resolution_hook_uses_mod_id_when_title_lookup_fails(monkeypatch):
    manager = SimpleNamespace(get_mod_title=MagicMock(side_effect=RuntimeError("database closed")))
    context = TroubleshootingContext(game_id="test_game", manager=manager)
    engine = TroubleshootingEngine()
    action = ResolutionAction.disable_mod("mod_b", label="Disable mod")
    resolve = MagicMock(return_value=[action])
    monkeypatch.setattr(
        engine.hook_loader, "load_module", lambda *_: SimpleNamespace(resolve_mod_conflict=resolve)
    )

    hook = engine.get_resolution_hook(context)
    assert hook("test_game", "mod_a", "mod_b", "Mod A") == [action]
    resolve.assert_called_once_with(context, "mod_a", "mod_b", "Mod A", "mod_b")


def test_load_config_bundled_generic():
    """Verify loading bundled generic troubleshoot.yaml."""
    engine = TroubleshootingEngine()
    config_obj = engine.load_config("generic")
    assert config_obj.game_id == "generic"
    assert config_obj.entry_point == "select_symptom"
    assert len(config_obj.steps) > 0
    assert "select_symptom" in config_obj.steps
    assert config_obj.steps["select_symptom"].type == TroubleshootNodeType.QUESTION


def test_load_config_game_specific(tmp_path):
    """A synthetic bundled game config overrides the generic fallback."""
    folder = tmp_path / "test_game"
    folder.mkdir()
    (folder / "troubleshoot.yaml").write_text(
        "game_id: test_game\nentry_point: question\nsteps:\n"
        "  question:\n    type: question\n    title: Test question\n",
        encoding="utf-8",
    )
    config_obj = TroubleshootingEngine(bundled_dir=tmp_path).load_config("test_game")
    assert config_obj.game_id == "test_game"
    assert config_obj.entry_point == "question"
    assert config_obj.steps["question"].type == TroubleshootNodeType.QUESTION


def test_shared_workflow_uses_the_active_game_and_keeps_its_override(tmp_path):
    bundled = tmp_path / "bundled"
    user = tmp_path / "user"
    shared = bundled / "_workflows" / "shared_loader"
    shared.mkdir(parents=True)
    (shared / "troubleshoot.yaml").write_text(
        "entry_point: first\nsteps:\n  first:\n    type: question\n    options:\n"
        "      - {id: proceed, label: Proceed, next: last}\n"
        "  last: {type: resolution, title: Shared result}\n",
        encoding="utf-8",
    )
    for domain in ("test_game", "second_game"):
        folder = bundled / domain
        folder.mkdir()
        (folder / "troubleshoot.yaml").write_text("workflow: shared_loader\n", encoding="utf-8")
    override = user / "test_game"
    override.mkdir(parents=True)
    (override / "troubleshooting.yaml").write_text(
        "steps:\n  last: {title: Per-game result}\n", encoding="utf-8"
    )
    engine = TroubleshootingEngine(user_dir=user, bundled_dir=bundled)
    for domain, title in (("test_game", "Per-game result"), ("second_game", "Shared result")):
        workflow = engine.load_config(domain)
        assert workflow.game_id == domain
        ctx = TroubleshootingContext(game_id=workflow.game_id, game_path=tmp_path)
        selection = engine.execute_step(workflow, workflow.entry_point, ctx, user_input="proceed")
        result = engine.execute_step(workflow, selection.next_step_id, ctx)
        assert result.is_resolution
        assert result.resolution_title == title


@pytest.mark.parametrize("failure", ["unknown", "escape", "symlink", "unreadable", "malformed"])
def test_unavailable_shared_workflow_falls_back_to_generic(tmp_path, monkeypatch, failure):
    bundled = tmp_path / "bundled"
    game = bundled / "test_game"
    game.mkdir(parents=True)
    generic = bundled / "generic"
    generic.mkdir()
    (generic / "troubleshoot.yaml").write_text(
        "entry_point: safe_fallback\nsteps:\n  safe_fallback: {type: resolution}\n",
        encoding="utf-8",
    )
    shared = bundled / "_workflows" / "shared_loader"
    shared.mkdir(parents=True)
    outside = tmp_path / "external"
    outside.mkdir()
    external_yaml = outside / "troubleshoot.yaml"
    valid_yaml = "entry_point: external\nsteps:\n  external: {type: resolution}\n"
    external_yaml.write_text(valid_yaml, encoding="utf-8")
    (game / "troubleshoot.yaml").write_text(
        "workflow: ../../external\n" if failure == "escape" else "workflow: shared_loader\n",
        encoding="utf-8",
    )
    shared_yaml = shared / "troubleshoot.yaml"
    if failure == "symlink":
        shared_yaml.symlink_to(external_yaml)
    elif failure == "malformed":
        shared_yaml.write_text("entry_point: missing\nsteps: {}\n", encoding="utf-8")
    elif failure == "unreadable":
        shared_yaml.write_text(valid_yaml, encoding="utf-8")
        read_text = Path.read_text

        def deny_shared_file(path, *args, **kwargs):
            if path == shared_yaml:
                raise PermissionError(path)
            return read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", deny_shared_file)

    engine = TroubleshootingEngine(user_dir=tmp_path / "user", bundled_dir=bundled)
    assert engine.load_config(game.name).entry_point == "safe_fallback"


@pytest.mark.parametrize("lookup", ["relative", "absolute", "game_link", "generic_link"])
def test_load_config_ignores_paths_outside_plugin_roots(tmp_path, lookup):
    external = tmp_path / "external"
    external.mkdir()
    external_yaml = external / "troubleshoot.yaml"
    external_yaml.write_text("entry_point: outside_plugin\n", encoding="utf-8")
    user = tmp_path / "user"
    user.mkdir()
    bundled = tmp_path / "bundled"
    generic = bundled / "generic"
    generic.mkdir(parents=True)
    (generic / "troubleshooting.yaml").write_text("entry_point: generic_step\n", encoding="utf-8")
    game_id = "test_game"
    if lookup == "relative":
        game_id = "../external"
    elif lookup == "absolute":
        game_id = str(external)
    elif lookup == "game_link":
        (user / game_id).symlink_to(external, target_is_directory=True)
    else:
        (generic / "troubleshoot.yaml").symlink_to(external_yaml)

    engine = TroubleshootingEngine(user_dir=user, bundled_dir=bundled)
    assert engine.load_config(game_id).entry_point == "generic_step"


def test_execute_question_step():
    """Verify question step rendering and user selection transition."""
    engine = TroubleshootingEngine()
    step = TroubleshootStep(
        id="q1",
        type=TroubleshootNodeType.QUESTION,
        title="Choose Option",
        options=[
            QuestionOption(
                id="opt_a",
                label="Option A",
                next="step_a",
                set_state={"selected": "A"},
            ),
            QuestionOption(
                id="opt_b",
                label="Option B",
                next="step_b",
            ),
        ],
    )
    config_obj = TroubleshootConfig(steps={"q1": step})
    ctx = TroubleshootingContext(game_id="test_game")

    # Without user input -> question metadata returned
    res_render = engine.execute_step(config_obj, "q1", ctx)
    assert not res_render.is_resolution
    assert res_render.data["type"] == "question"
    assert len(res_render.data["options"]) == 2

    # With user input selecting opt_a -> transition to step_a and state set
    res_select = engine.execute_step(config_obj, "q1", ctx, user_input="opt_a")
    assert res_select.next_step_id == "step_a"
    assert ctx.get_state("selected") == "A"


def test_execute_branch_step():
    """Verify branch step evaluating predicate conditions."""
    engine = TroubleshootingEngine()
    step = TroubleshootStep(
        id="b1",
        type=TroubleshootNodeType.BRANCH,
        conditions=[
            ConditionPredicate(
                check="has_crash_signature",
                signature="compiler_tool_error",
                next="goto_compiler_tool",
            ),
            ConditionPredicate(
                check="has_faulting_mod",
                next="goto_faulting_mod",
            ),
            ConditionPredicate(
                check="eq",
                key="custom_code",
                value=42,
                next="goto_code_42",
            ),
        ],
        default_next="goto_default",
    )
    config_obj = TroubleshootConfig(steps={"b1": step})
    ctx = TroubleshootingContext(game_id="test_game")

    # Initial state: neither condition matches -> default_next
    res = engine.execute_step(config_obj, "b1", ctx)
    assert res.next_step_id == "goto_default"

    # Match eq condition
    ctx.set_state("custom_code", 42)
    res_code = engine.execute_step(config_obj, "b1", ctx)
    assert res_code.next_step_id == "goto_code_42"

    # Match has_faulting_mod
    ctx.set_state("faulting_mod_uid", "mod_culprit")
    res_mod = engine.execute_step(config_obj, "b1", ctx)
    assert res_mod.next_step_id == "goto_faulting_mod"

    # Match has_crash_signature (highest priority in order)
    ctx.set_state("crash_signature", "Compiler Tool Error")
    res_sig = engine.execute_step(config_obj, "b1", ctx)
    assert res_sig.next_step_id == "goto_compiler_tool"


@pytest.mark.parametrize(
    ("signature", "expected_step"),
    [
        ("redscript_compilation_failure", "matched"),
        ("REDscript Compilation Failure", "matched"),
        (" REDSCRIPT--compilation___failure! ", "matched"),
        ("different_error", "fallback"),
    ],
)
def test_parsed_crash_signature_drives_branch(signature: str, expected_step: str):
    engine = TroubleshootingEngine()
    config_obj = TroubleshootConfig(
        steps={
            "parse": TroubleshootStep(
                id="parse", type=TroubleshootNodeType.ACTION, tool="parse_game_logs", next="branch"
            ),
            "branch": TroubleshootStep(
                id="branch",
                type=TroubleshootNodeType.BRANCH,
                conditions=[
                    ConditionPredicate(
                        check="has_crash_signature", signature=signature, next="matched"
                    )
                ],
                default_next="fallback",
            ),
        }
    )
    logs = MagicMock()
    logs.analyze_session.return_value = DiagnosticSessionReport(
        game_id="test_game",
        crash_signature=CrashSignature(
            pattern_name="REDscript Compilation Failure",
            matched_text="Compilation failed",
            source_file="script.log",
        ),
    )
    context = TroubleshootingContext(game_id="test_game", logs=logs)

    parsed = engine.execute_step(config_obj, "parse", context)
    assert parsed.next_step_id == "branch"
    assert context.get_state("crash_signature") == "redscript_compilation_failure"
    assert engine.execute_step(config_obj, "branch", context).next_step_id == expected_step

    logs.analyze_session.return_value = DiagnosticSessionReport(game_id="test_game")
    engine.execute_step(config_obj, "parse", context)
    assert engine.execute_step(config_obj, "branch", context).next_step_id == "fallback"


def test_log_parse_failure_clears_previous_findings_and_refreshes():
    engine = TroubleshootingEngine()
    logs = MagicMock()
    logs.analyze_session.side_effect = PermissionError("Cannot read test log")
    context = TroubleshootingContext(game_id="test_game", logs=logs)
    context.set_state("crash_signature", "script_compilation_failure")
    context.set_state("faulting_mod_uid", "test_mod")
    context.set_state("faulting_mods", ["test_mod"])

    result = engine.run_preflight_check(
        PreflightCheck(
            id="parse_logs",
            tool="parse_game_logs",
            label="Parse game logs",
            params={"force_refresh": True},
        ),
        context,
    )

    assert result["status"] == "warning"
    assert result["findings"] == []
    assert context.get_state("crash_signature") is None
    assert context.get_state("faulting_mod_uid") is None
    assert context.get_state("faulting_mods") is None
    logs.analyze_session.assert_called_once_with(game_name="test_game", force_refresh=True)


def test_execute_resolution_step_with_interpolation():
    """Verify resolution step interpolates $context variables into action targets and labels."""
    engine = TroubleshootingEngine()
    step = TroubleshootStep(
        id="res_step",
        type=TroubleshootNodeType.RESOLUTION,
        title="Culprit Found",
        severity=TroubleshootSeverity.ERROR,
        description="A bad mod was identified.",
        actions=[
            ResolutionAction(
                type="disable_mod",
                label="Disable {target}",
                target="$context.faulting_mod_uid",
            ),
            ResolutionAction(
                type="restore_snapshot",
                label="Restore Snapshot",
                target="session",
            ),
        ],
    )
    config_obj = TroubleshootConfig(steps={"res_step": step})
    ctx = TroubleshootingContext(game_id="test_game")
    ctx.set_state("faulting_mod_uid", "mod_bad_123")

    res = engine.execute_step(config_obj, "res_step", ctx)
    assert res.is_resolution is True
    assert res.resolution_title == "Culprit Found"
    assert res.resolution_severity == TroubleshootSeverity.ERROR
    assert len(res.resolution_actions) == 2

    action1 = res.resolution_actions[0]
    assert action1.target == "mod_bad_123"
    assert action1.label == "Disable mod_bad_123"

    action2 = res.resolution_actions[1]
    assert action2.target == "session"


def test_execute_resolution_step_culprit_mod_identification():
    """Verify resolution step explicitly displays detected culprit mod name and details."""
    engine = TroubleshootingEngine()
    step = TroubleshootStep(
        id="show_faulting_mod_resolution",
        type=TroubleshootNodeType.RESOLUTION,
        title="Faulting Mod Detected: {mod_name}",
        severity=TroubleshootSeverity.ERROR,
        description=(
            "Log inspection identified '{mod_name}' (ID: {mod_uid}) as the crashing module."
        ),
        actions=[
            ResolutionAction(
                type="disable_mod",
                label="Disable Culprit Mod: {mod_name}",
                target="$context.faulting_mod_uid",
            ),
            ResolutionAction(
                type="reinstall_mod",
                label="Clean Reinstall Mod: {mod_name}",
                target="$context.faulting_mod_uid",
            ),
        ],
    )
    config_obj = TroubleshootConfig(steps={"show_faulting_mod_resolution": step})
    ctx = TroubleshootingContext(game_id="test_game")
    ctx.set_state("faulting_mod_uid", "mod_123")
    ctx.set_state("faulting_mod_name", "CyberVehicleFramework")
    ctx.set_state("faulting_file", "vehicle_speed.reds")

    res = engine.execute_step(config_obj, "show_faulting_mod_resolution", ctx)
    assert res.is_resolution is True
    assert res.resolution_title == "Faulting Mod Detected: CyberVehicleFramework"
    assert "CyberVehicleFramework" in (res.resolution_description or "")
    assert "mod_123" in (res.resolution_description or "")

    dis_act = res.resolution_actions[0]
    assert dis_act.label == "Disable Culprit Mod: CyberVehicleFramework"
    assert dis_act.target == "mod_123"

    reinstall_act = res.resolution_actions[1]
    assert reinstall_act.label == "Clean Reinstall Mod: CyberVehicleFramework"
    assert reinstall_act.target == "mod_123"


def test_execute_resolution_step_fallback_for_generic_placeholders():
    """Verify resolution step replaces generic placeholder text when faulting mod is set."""
    engine = TroubleshootingEngine()
    step = TroubleshootStep(
        id="generic_res",
        type=TroubleshootNodeType.RESOLUTION,
        severity=TroubleshootSeverity.ERROR,
        actions=[
            ResolutionAction(
                type="disable_mod",
                target="$context.faulting_mod_uid",
            ),
            ResolutionAction(
                type="reinstall_mod",
                target="$context.faulting_mod_uid",
            ),
        ],
    )
    config_obj = TroubleshootConfig(steps={"generic_res": step})
    ctx = TroubleshootingContext(game_id="test_game")
    ctx.set_state("faulting_mod_uid", "999")
    ctx.set_state("faulting_mod_name", "TweakScriptMod")
    ctx.set_state("faulting_file", "tweak.reds")

    res = engine.execute_step(config_obj, "generic_res", ctx)
    assert res.resolution_title == "Faulting Mod Detected: TweakScriptMod"
    assert "TweakScriptMod" in (res.resolution_description or "")
    assert "999" in (res.resolution_description or "")
    assert res.resolution_actions[0].label == "Disable Culprit Mod: TweakScriptMod"
    assert res.resolution_actions[1].label == "Clean Reinstall Mod: TweakScriptMod"


def test_execute_resolution_actions():
    """Verify executing resolution actions (disable_mod, restore_snapshot, open_url)."""
    engine = TroubleshootingEngine()
    mock_mgr = MagicMock()
    mock_mgr.get_local_mods.return_value = [
        {
            "mod_uid": "050d45ad-e4b4-5226-846e-87f5eb758c54",
            "title": "Bad Mod",
            "is_enabled": True,
            "file_name": "bad.zip",
        }
    ]

    mock_session = MagicMock()
    from dunamodmanager.core.troubleshooting.session import ModSnapshot

    mock_session.snapshot = ModSnapshot("test_game")
    mock_session.restore_snapshot.return_value = MagicMock(restored_count=1, error_count=0)

    ctx = TroubleshootingContext(
        game_id="test_game",
        manager=mock_mgr,
        session=mock_session,
    )

    # Disable mod action
    act_disable = ResolutionAction.disable_mod("050d45ad-e4b4-5226-846e-87f5eb758c54")
    out_dis = engine.execute_resolution_action(act_disable, ctx)
    assert out_dis["success"] is True
    mock_mgr.disable_mod.assert_called_once_with(
        "test_game", "050d45ad-e4b4-5226-846e-87f5eb758c54", "Bad Mod", "bad.zip"
    )

    # Restore snapshot action
    act_restore = ResolutionAction.restore_snapshot()
    out_res = engine.execute_resolution_action(act_restore, ctx)
    assert out_res["success"] is True
    mock_session.restore_snapshot.assert_called_once_with(mock_mgr)


def test_navigate_view_returns_destination():
    action = ResolutionAction(type=ResolutionActionType.NAVIGATE_VIEW, target="game_logs")
    context = TroubleshootingContext(game_id="test_game")

    assert TroubleshootingEngine().execute_resolution_action(action, context) == {
        "success": True,
        "navigate_to": "game_logs",
    }


@pytest.mark.parametrize(
    ("target", "enabled"), [(None, True), ("", True), ("  ", True), ("game_logs", False)]
)
def test_navigate_view_rejects_missing_destination_or_disabled_action(
    target: str | None, enabled: bool
):
    action = ResolutionAction(
        type=ResolutionActionType.NAVIGATE_VIEW, target=target, enabled=enabled
    )
    context = TroubleshootingContext(game_id="test_game")

    result = TroubleshootingEngine().execute_resolution_action(action, context)

    assert result["success"] is False
    assert result["error"]
    assert "navigate_to" not in result


def test_preflight_checks_execution(tmp_path: Path):
    """Verify running preflight checks."""
    dep_dir = tmp_path / "game"
    dep_dir.mkdir()
    (dep_dir / "valid.txt").write_text("ok", encoding="utf-8")

    ctx = TroubleshootingContext(game_id="test_game", deployment_root=dep_dir)
    engine = TroubleshootingEngine()

    config_obj = TroubleshootConfig(
        preflight_checks=[
            PreflightCheck(id="c1", tool="verify_deployments", label="Verify Deployments"),
            PreflightCheck(id="c2", tool="unknown_tool", label="Unknown"),
        ]
    )

    results = engine.run_all_preflights(config_obj, ctx)
    assert len(results) == 2
    assert results[0]["id"] == "c1"
    assert results[0]["status"] == "pass"
    assert results[1]["id"] == "c2"
    assert results[1]["status"] == "error"
    assert "not recognized or unavailable" in results[1]["message"]


def test_preflight_gamelogs_parser_tool(tmp_path: Path):
    """Verify gamelogs_parser preflight tool execution and count formatting."""
    from unittest.mock import MagicMock

    from dunamodmanager.core.models.game_logs import DiagnosticSessionReport

    mock_report = DiagnosticSessionReport(
        game_id="test_game",
        critical_count=1,
        error_count=2,
        warning_count=5,
    )
    mock_logs = MagicMock()
    mock_logs.analyze_session.return_value = mock_report

    ctx = TroubleshootingContext(game_id="test_game", logs=mock_logs)
    engine = TroubleshootingEngine()

    check = PreflightCheck(
        id="gamelogs_parser", tool="gamelogs_parser", label="Parse Latest Game Logs"
    )
    res = engine.run_preflight_check(check, ctx)

    assert res["id"] == "gamelogs_parser"
    assert res["status"] == "error"
    assert res["critical_count"] == 1
    assert res["error_count"] == 2
    assert res["warning_count"] == 5
    assert "1 critical, 2 error(s), 5 warning(s) found" in res["message"]


def test_preflight_conflict_check_tool_pass():
    """Verify check_conflicts preflight passes when no collisions exist."""
    from dunamodmanager.core.services.conflict_service import DeploymentHealthReport

    mock_conflict_service = MagicMock()
    mock_conflict_service.scan_for_collisions.return_value = DeploymentHealthReport(
        game_id="test_game",
        profile_id="default",
        physical_collisions=[],
        order_collisions=[],
        variant_collisions=[],
        checksum_mismatches=[],
        missing_links=[],
        is_healthy=True,
    )
    mock_manager = MagicMock()
    mock_manager.conflict_service = mock_conflict_service

    ctx = TroubleshootingContext(game_id="test_game", manager=mock_manager)
    engine = TroubleshootingEngine()

    check = PreflightCheck(
        id="conflict_check",
        tool="check_conflicts",
        label="Check for File Collisions & Mod Conflicts",
    )
    res = engine.run_preflight_check(check, ctx)

    assert res["id"] == "conflict_check"
    assert res["status"] == "pass"
    assert res["findings"] == []
    assert ctx.get_state("unresolved_conflicts_count") == 0
    mock_conflict_service.close.assert_not_called()


def test_preflight_closes_owned_conflict_service_after_scan_error(monkeypatch):
    from dunamodmanager.core.services import conflict_service

    service = MagicMock()
    service.scan_for_collisions.side_effect = PermissionError("Cannot inspect staging")
    monkeypatch.setattr(conflict_service, "ConflictService", lambda db: service)
    ctx = TroubleshootingContext(game_id="test_game", manager=SimpleNamespace(db=object()))
    check = PreflightCheck(id="conflict_check", tool="check_conflicts", label="Check conflicts")

    result = TroubleshootingEngine().run_preflight_check(check, ctx)

    assert result["status"] == "warning"
    assert "Cannot inspect staging" in result["message"]
    service.close.assert_called_once_with()


def test_preflight_conflict_check_tool_with_collisions():
    """Verify check_conflicts preflight detects unresolved physical and variant collisions."""
    from dunamodmanager.core.services.conflict_service import (
        CollisionType,
        DeploymentHealthReport,
        FileCollision,
    )

    phys_col = FileCollision(
        collision_type=CollisionType.PHYSICAL,
        rel_path="r6/scripts/clash.reds",
        competing_selectors=[
            "8d5699c8-8534-5c29-9f9f-17eb2662aae8",
            "9843189b-edb8-51dc-be40-602089fb1754",
        ],
        competing_titles={
            "8d5699c8-8534-5c29-9f9f-17eb2662aae8": "Mod Alpha",
            "9843189b-edb8-51dc-be40-602089fb1754": "Mod Beta",
        },
        winning_selector=None,
        is_resolved=False,
    )
    var_col = FileCollision(
        collision_type=CollisionType.VARIANT,
        rel_path="r6/tweaks/var.yaml",
        competing_selectors=["71a5c5c7-bd45-5775-ad0c-3240ab3a5204"],
        competing_titles={"71a5c5c7-bd45-5775-ad0c-3240ab3a5204": "Mod Gamma"},
        winning_selector=None,
        is_resolved=False,
    )

    mock_conflict_service = MagicMock()
    mock_conflict_service.scan_for_collisions.return_value = DeploymentHealthReport(
        game_id="test_game",
        profile_id="default",
        physical_collisions=[phys_col],
        order_collisions=[],
        variant_collisions=[var_col],
        checksum_mismatches=[],
        missing_links=[],
        is_healthy=False,
    )
    mock_manager = MagicMock()
    mock_manager.conflict_service = mock_conflict_service

    ctx = TroubleshootingContext(game_id="test_game", manager=mock_manager)
    engine = TroubleshootingEngine()

    check = PreflightCheck(
        id="conflict_check",
        tool="check_conflicts",
        label="Check for File Collisions & Mod Conflicts",
    )
    res = engine.run_preflight_check(check, ctx)

    assert res["id"] == "conflict_check"
    assert res["status"] == "error"
    assert len(res["findings"]) == 2
    assert "r6/scripts/clash.reds" in res["findings"][0]
    assert "Mod Gamma" in res["findings"][1]
    assert ctx.get_state("unresolved_conflicts_count") == 2
    assert "r6/scripts/clash.reds" in ctx.get_state("unresolved_collisions")
    assert set(ctx.get_state("conflicting_mod_uids")) == {
        "8d5699c8-8534-5c29-9f9f-17eb2662aae8",
        "9843189b-edb8-51dc-be40-602089fb1754",
        "71a5c5c7-bd45-5775-ad0c-3240ab3a5204",
    }


def test_evaluate_condition_has_conflicts():
    """Verify _evaluate_condition recognizes has_conflicts predicate."""
    engine = TroubleshootingEngine()
    ctx = TroubleshootingContext(game_id="test_game")

    cond = ConditionPredicate(check="has_conflicts", next="resolve_conflicts")
    assert engine._evaluate_condition(cond, ctx) is False

    ctx.set_state("unresolved_conflicts_count", 1)
    assert engine._evaluate_condition(cond, ctx) is True


def test_preflight_conflict_check_tool_with_resolved_variants():
    """Verify check_conflicts passes when variant and physical collisions are resolved."""
    from dunamodmanager.core.services.conflict_service import (
        CollisionType,
        DeploymentHealthReport,
        FileCollision,
    )

    phys_col = FileCollision(
        collision_type=CollisionType.PHYSICAL,
        rel_path="r6/scripts/clash.reds",
        competing_selectors=[
            "8d5699c8-8534-5c29-9f9f-17eb2662aae8",
            "9843189b-edb8-51dc-be40-602089fb1754",
        ],
        competing_titles={
            "8d5699c8-8534-5c29-9f9f-17eb2662aae8": "Mod Alpha",
            "9843189b-edb8-51dc-be40-602089fb1754": "Mod Beta",
        },
        winning_selector="8d5699c8-8534-5c29-9f9f-17eb2662aae8",
        is_resolved=True,
    )
    var_col = FileCollision(
        collision_type=CollisionType.VARIANT,
        rel_path="r6/tweaks/var.yaml",
        competing_selectors=["71a5c5c7-bd45-5775-ad0c-3240ab3a5204"],
        competing_titles={"71a5c5c7-bd45-5775-ad0c-3240ab3a5204": "Mod Gamma"},
        winning_selector="71a5c5c7-bd45-5775-ad0c-3240ab3a5204",
        is_resolved=True,
    )

    mock_conflict_service = MagicMock()
    mock_conflict_service.scan_for_collisions.return_value = DeploymentHealthReport(
        game_id="test_game",
        profile_id="default",
        physical_collisions=[phys_col],
        order_collisions=[],
        variant_collisions=[var_col],
        checksum_mismatches=[],
        missing_links=[],
        is_healthy=True,
    )
    mock_manager = MagicMock()
    mock_manager.conflict_service = mock_conflict_service

    ctx = TroubleshootingContext(game_id="test_game", manager=mock_manager)
    engine = TroubleshootingEngine()

    check = PreflightCheck(
        id="conflict_check",
        tool="check_conflicts",
        label="Check for File Collisions & Mod Conflicts",
    )
    res = engine.run_preflight_check(check, ctx)

    assert res["id"] == "conflict_check"
    assert res["status"] == "pass"
    assert res["findings"] == []
    assert "No unresolved file collisions or variant conflicts detected." in res["message"]
    assert ctx.get_state("unresolved_conflicts_count") == 0
    assert ctx.get_state("unresolved_collisions") == []
    assert ctx.get_state("conflicting_mod_uids") == []


def test_bundled_workflow_label_keeps_transition_and_source(tmp_path):
    shared = tmp_path / "_workflows" / "test_flow"
    game = tmp_path / "testgame"
    for folder, text in ((shared, "Shared"), (game, "Custom")):
        (folder / "translations").mkdir(parents=True)
        (folder / "translations/en-US.json").write_text('{"text":"' + text + '"}')
    (shared / "troubleshoot.yaml").write_text(
        "entry_point: start\nsteps:\n  start:\n    type: question\n    title: i18n:local.text\n"
        "    options: [{id: go, label: i18n:local.text, next: finish}]\n"
        "  finish: {type: resolution}\n"
    )
    (game / "troubleshoot.yaml").write_text(
        "workflow: test_flow\nsteps:\n  start:\n    options: [{id: go, label: i18n:local.text}]\n"
    )
    user = tmp_path / "user" / "Test Game"
    user.mkdir(parents=True)
    (user / "troubleshoot.yaml").write_text("steps: {finish: {title: i18n:local.text}}")
    engine = TroubleshootingEngine(user_dir=user.parent, bundled_dir=tmp_path)
    cfg = engine.load_config("Test Game")
    step = cfg.steps["start"]
    assert step.title == "Shared"
    assert step.options[0].label == "Custom"
    assert step.options[0].next == "finish"
    assert cfg.steps["finish"].title == "Custom"
