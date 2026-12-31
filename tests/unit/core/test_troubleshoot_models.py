"""Unit tests for troubleshooting domain models, dataclasses, and enums."""

from dunamodmanager.core.troubleshooting.models import (
    ResolutionAction,
    ResolutionActionType,
    TroubleshootConfig,
    TroubleshootNodeType,
    TroubleshootSeverity,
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


def test_troubleshoot_config_roundtrip():
    """Verify full TroubleshootConfig serialization including options, conditions, and checks."""
    raw_config = {
        "schema_version": 1,
        "game_id": "test_game",
        "entry_point": "start",
        "preflight_checks": [
            {
                "id": "check1",
                "tool": "verify_deployments",
                "label": "Deployment check",
                "description": "Checks for broken symlinks",
                "params": {"timeout": 5},
            }
        ],
        "steps": {
            "start": {
                "type": "question",
                "title": "Start Diagnosis",
                "description": "Choose one",
                "options": [
                    {
                        "id": "opt_a",
                        "label": "Game crashes on launch",
                        "icon": "dialog-error-symbolic",
                        "description": "Immediate crash",
                        "next": "cond_a",
                        "set_state": {"symptom": "startup_crash"},
                    }
                ],
            },
            "cond_a": {
                "type": "branch",
                "title": "Check Signatures",
                "conditions": [
                    {
                        "check": "has_crash_signature",
                        "signature": "loader_error",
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
    assert config_obj.preflight_checks[0].params == {"timeout": 5}
    assert len(config_obj.steps) == 3
    assert config_obj.steps["start"].type == TroubleshootNodeType.QUESTION
    assert config_obj.steps["start"].options[0].set_state == {"symptom": "startup_crash"}
    assert config_obj.steps["cond_a"].type == TroubleshootNodeType.BRANCH
    assert config_obj.steps["cond_a"].conditions[0].check == "has_crash_signature"
    assert config_obj.steps["cond_a"].conditions[0].signature == "loader_error"
    assert config_obj.steps["cond_a"].conditions[0].next == "step_a"
    assert config_obj.steps["step_a"].type == TroubleshootNodeType.RESOLUTION

    serialized = config_obj.to_dict()
    assert serialized["game_id"] == "test_game"
    assert "start" in serialized["steps"]
    restored = TroubleshootConfig.from_dict(serialized)
    assert restored.preflight_checks[0].params == {"timeout": 5}
    assert restored.steps["start"].options[0].set_state == {"symptom": "startup_crash"}
    assert restored.steps["cond_a"].conditions[0].signature == "loader_error"
    assert restored.steps["cond_a"].conditions[0].next == "step_a"
