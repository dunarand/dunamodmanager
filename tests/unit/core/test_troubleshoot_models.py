"""Unit tests for troubleshooting domain models, dataclasses, and enums."""

from dunamodmanager.core.troubleshooting.models import (
    ConditionPredicate,
    PreflightCheck,
    QuestionOption,
    ResolutionAction,
    ResolutionActionType,
    StepResult,
    TroubleshootConfig,
    TroubleshootNodeType,
    TroubleshootSeverity,
    TroubleshootStep,
)


def test_severity_parsing():
    """Verify case-insensitive string parsing to TroubleshootSeverity."""
    assert TroubleshootSeverity.from_str("INFO") == TroubleshootSeverity.INFO
    assert TroubleshootSeverity.from_str("warning") == TroubleshootSeverity.WARNING
    assert TroubleshootSeverity.from_str("Error") == TroubleshootSeverity.ERROR
    assert TroubleshootSeverity.from_str("CRITICAL") == TroubleshootSeverity.CRITICAL
    assert TroubleshootSeverity.from_str("unknown_val") == TroubleshootSeverity.INFO
    assert TroubleshootSeverity.from_str(None) == TroubleshootSeverity.INFO


def test_resolution_action_creation_and_serialization():
    """Verify ResolutionAction creation, factories, and dictionary serialization."""
    act_disable = ResolutionAction.disable_mod("mod_123", label="Disable Glitchy Mod")
    assert act_disable.action_type == ResolutionActionType.DISABLE_MOD
    assert act_disable.target == "mod_123"
    assert act_disable.label == "Disable Glitchy Mod"

    d = act_disable.to_dict()
    assert d["type"] == "disable_mod"
    assert d["target"] == "mod_123"

    restored = ResolutionAction.from_dict(d)
    assert restored.action_type == ResolutionActionType.DISABLE_MOD
    assert restored.target == "mod_123"

    act_url = ResolutionAction.open_url("https://example.com/fix")
    assert act_url.action_type == ResolutionActionType.OPEN_URL
    assert act_url.url == "https://example.com/fix"

    act_snap = ResolutionAction.restore_snapshot()
    assert act_snap.action_type == ResolutionActionType.RESTORE_SNAPSHOT

    # Custom action
    act_custom = ResolutionAction(type="my_custom_action", label="Do Something")
    assert act_custom.action_type == ResolutionActionType.CUSTOM


def test_question_option_serialization():
    """Verify QuestionOption serialization and properties."""
    opt = QuestionOption(
        id="opt1",
        label="Game crashes on launch",
        icon="dialog-error-symbolic",
        description="Immediate crash",
        next="analyze_logs",
        set_state={"symptom": "startup_crash"},
    )
    assert opt.label == "Game crashes on launch"

    d = opt.to_dict()
    assert d["id"] == "opt1"
    assert d["next"] == "analyze_logs"
    assert d["set_state"]["symptom"] == "startup_crash"

    restored = QuestionOption.from_dict(d)
    assert restored.id == "opt1"
    assert restored.next == "analyze_logs"
    assert restored.set_state == {"symptom": "startup_crash"}


def test_condition_predicate_serialization():
    """Verify ConditionPredicate serialization."""
    cond = ConditionPredicate(
        check="has_crash_signature",
        signature="redscript_error",
        next="run_redscript_hook",
    )
    d = cond.to_dict()
    assert d["check"] == "has_crash_signature"
    assert d["signature"] == "redscript_error"
    assert d["next"] == "run_redscript_hook"

    restored = ConditionPredicate.from_dict(d)
    assert restored.check == "has_crash_signature"
    assert restored.signature == "redscript_error"
    assert restored.next == "run_redscript_hook"


def test_preflight_check_serialization():
    """Verify PreflightCheck serialization."""
    check = PreflightCheck(
        id="staging_integrity",
        tool="verify_deployments",
        label="Verify File Deployments",
        description="Checks for broken symlinks",
        params={"timeout": 5},
    )
    d = check.to_dict()
    assert d["id"] == "staging_integrity"
    assert d["tool"] == "verify_deployments"

    restored = PreflightCheck.from_dict(d)
    assert restored.id == "staging_integrity"
    assert restored.params == {"timeout": 5}


def test_troubleshoot_step_serialization():
    """Verify TroubleshootStep parsing and roundtrip."""
    raw_step = {
        "type": "question",
        "title": "Select Symptom",
        "description": "Choose one",
        "options": [
            {
                "id": "c1",
                "label": "Crash",
                "next": "next_step_id",
            }
        ],
    }
    step = TroubleshootStep.from_dict("step1", raw_step)
    assert step.id == "step1"
    assert step.type == TroubleshootNodeType.QUESTION
    assert len(step.options) == 1
    assert step.options[0].id == "c1"

    serialized = step.to_dict()
    assert serialized["type"] == "question"
    assert len(serialized["options"]) == 1


def test_troubleshoot_config_roundtrip():
    """Verify full TroubleshootConfig serialization."""
    raw_config = {
        "schema_version": 1,
        "game_id": "test_game",
        "entry_point": "start",
        "preflight_checks": [
            {
                "id": "check1",
                "tool": "verify_deployments",
                "label": "Deployment check",
            }
        ],
        "steps": {
            "start": {
                "type": "question",
                "title": "Start Diagnosis",
                "options": [
                    {
                        "id": "opt_a",
                        "label": "A",
                        "next": "step_a",
                    }
                ],
            },
            "step_a": {
                "type": "resolution",
                "title": "Done",
                "severity": "INFO",
                "description": "All good",
                "actions": [
                    {
                        "type": "restore_snapshot",
                        "label": "Restore",
                    }
                ],
            },
        },
    }

    config_obj = TroubleshootConfig.from_dict(raw_config)
    assert config_obj.game_id == "test_game"
    assert config_obj.entry_point == "start"
    assert len(config_obj.preflight_checks) == 1
    assert len(config_obj.steps) == 2
    assert config_obj.steps["start"].type == TroubleshootNodeType.QUESTION
    assert config_obj.steps["step_a"].type == TroubleshootNodeType.RESOLUTION

    d = config_obj.to_dict()
    assert d["game_id"] == "test_game"
    assert "start" in d["steps"]


def test_step_result_factories():
    """Verify StepResult factory methods."""
    res_next = StepResult.next_step("step2", step_id="step1", findings=["Found issue"])
    assert res_next.step_id == "step1"
    assert res_next.next_step_id == "step2"
    assert not res_next.is_resolution
    assert res_next.findings == ["Found issue"]

    action = ResolutionAction.disable_mod("mod_x")
    res_diag = StepResult.resolution(
        title="Culprit Found",
        severity=TroubleshootSeverity.ERROR,
        description="Mod mod_x crashed",
        actions=[action],
        step_id="diag_step",
    )
    assert res_diag.is_resolution
    assert res_diag.resolution_title == "Culprit Found"
    assert res_diag.resolution_severity == TroubleshootSeverity.ERROR
    assert len(res_diag.resolution_actions) == 1

    res_err = StepResult.error("Something went wrong", fallback_next="fallback_step")
    assert res_err.error_message == "Something went wrong"
    assert res_err.next_step_id == "fallback_step"
