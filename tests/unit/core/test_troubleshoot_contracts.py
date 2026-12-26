"""Unit tests for troubleshooting resolution contracts, tool execution, preflight
checks, and conditions.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.core import i18n
from dunamodmanager.core.troubleshooting.bisector import (
    BisectorStage,
)
from dunamodmanager.core.troubleshooting.context import TroubleshootingContext
from dunamodmanager.core.troubleshooting.engine import TroubleshootingEngine
from dunamodmanager.core.troubleshooting.formatters import (
    get_step_prompt_message,
    get_step_prompt_title,
)
from dunamodmanager.core.troubleshooting.hooks import TroubleshootingHookLoader
from dunamodmanager.core.troubleshooting.models import (
    ConditionPredicate,
    PreflightCheck,
    ResolutionAction,
    ResolutionActionType,
    TroubleshootConfig,
    TroubleshootNodeType,
    TroubleshootSeverity,
    TroubleshootStep,
)
from dunamodmanager.core.troubleshooting.session import ModSnapshot

# ── Reinstall & Update Execution Contracts ───────────────────────────────


class TestReinstallAndUpdateContracts:
    """Verify reinstall and update actions execute truthfully or fail truthfully."""

    def test_reinstall_mod_executes_via_manager(self) -> None:
        """Supported reinstall_mod delegates to manager.reinstall_mod and succeeds."""
        mock_mgr = MagicMock()
        mock_mgr.get_local_mods.return_value = [{"mod_uid": "mod_a", "title": "Mod Alpha"}]
        context = TroubleshootingContext(
            game_id="test_game",
            manager=mock_mgr,
            session=SimpleNamespace(snapshot=ModSnapshot("test_game")),
        )
        engine = TroubleshootingEngine()

        action = ResolutionAction.reinstall_mod("mod_a", label="Clean Reinstall Mod Alpha")
        res = engine.execute_resolution_action(action, context)

        assert res["success"] is True
        assert res.get("action") == "reinstall_mod"
        mock_mgr.reinstall_mod.assert_called_once_with("test_game", "mod_a")

    def test_update_mod_executes_via_manager(self) -> None:
        """Supported update_mod delegates to manager.update_mod and succeeds."""
        mock_mgr = MagicMock()
        mock_mgr.get_local_mods.return_value = [{"mod_uid": "mod_a", "title": "Mod Alpha"}]
        context = TroubleshootingContext(
            game_id="test_game",
            manager=mock_mgr,
            session=SimpleNamespace(snapshot=ModSnapshot("test_game")),
        )
        engine = TroubleshootingEngine()

        action = ResolutionAction(
            type=ResolutionActionType.UPDATE_MOD,
            target="mod_a",
            label="Update Mod Alpha",
        )
        res = engine.execute_resolution_action(action, context)

        assert res["success"] is True
        assert res.get("action") == "update_mod"
        mock_mgr.update_mod.assert_called_once_with("test_game", "mod_a")

    def test_reinstall_mod_returns_truthful_failure_when_unsupported(self) -> None:
        """If manager lacks reinstall_mod, return a truthful failure."""
        mgr = SimpleNamespace(get_local_mods=MagicMock(return_value=[]))
        context = TroubleshootingContext(
            game_id="test_game",
            manager=mgr,
            session=SimpleNamespace(snapshot=ModSnapshot("test_game")),
        )
        engine = TroubleshootingEngine()

        action = ResolutionAction.reinstall_mod("mod_a", label="Clean Reinstall Mod Alpha")
        res = engine.execute_resolution_action(action, context)

        assert res["success"] is False
        assert "not supported" in res["error"].lower()

    def test_update_mod_returns_truthful_failure_when_unsupported(self) -> None:
        """If manager lacks update_mod, return a truthful failure."""
        mgr = SimpleNamespace(get_local_mods=MagicMock(return_value=[]))
        context = TroubleshootingContext(
            game_id="test_game",
            manager=mgr,
            session=SimpleNamespace(snapshot=ModSnapshot("test_game")),
        )
        engine = TroubleshootingEngine()

        action = ResolutionAction(
            type=ResolutionActionType.UPDATE_MOD,
            target="mod_a",
            label="Update Mod Alpha",
        )
        res = engine.execute_resolution_action(action, context)

        assert res["success"] is False
        assert "not supported" in res["error"].lower()

    def test_reinstall_mod_failure_retains_session_state(self) -> None:
        """When manager reinstall raises an error, return failure without mutating snapshot."""
        mock_mgr = MagicMock()
        mock_mgr.reinstall_mod.side_effect = PermissionError("EACCES disk locked")
        mock_snap = ModSnapshot("test_game")
        session = SimpleNamespace(snapshot=mock_snap)
        context = TroubleshootingContext(
            game_id="test_game",
            manager=mock_mgr,
            session=session,
        )
        engine = TroubleshootingEngine()

        action = ResolutionAction.reinstall_mod("mod_a", label="Clean Reinstall")
        res = engine.execute_resolution_action(action, context)

        assert res["success"] is False
        assert "EACCES disk locked" in res["error"]
        assert session.snapshot is mock_snap

    def test_reject_unknown_action_kinds(self) -> None:
        """Unknown or arbitrary action kinds must be rejected with success=False."""
        context = TroubleshootingContext(
            game_id="test_game",
            manager=MagicMock(),
            session=SimpleNamespace(snapshot=ModSnapshot("test_game")),
        )
        engine = TroubleshootingEngine()

        action = ResolutionAction(type="unsupported_random_action", label="Random")
        res = engine.execute_resolution_action(action, context)

        assert res["success"] is False
        assert "unsupported" in res["error"].lower() or "unrecognized" in res["error"].lower()


# ── Tool Launch Game Attribute Lookup & Boundary ─────────────────────────


@pytest.mark.gui
class TestToolLaunchBoundary:
    """Verify tool launch resolutions use context game ID and asynchronous boundary."""

    @pytest.mark.gui
    def test_tool_launch_uses_captured_context_game_id(self) -> None:
        """Pane tool launch must use context game ID rather than undefined current_game."""
        from dunamodmanager.gui.views.troubleshooting_pane import TroubleshootingPane

        mock_window = MagicMock()
        mock_mgr = MagicMock()
        tool_obj = SimpleNamespace(name="Save Editor", tool_id="package_save_tool")
        mock_mgr.resolve_registered_tool.return_value = tool_obj
        mock_proc = SimpleNamespace(pid=9999)
        mock_mgr.launch_tool.return_value = mock_proc

        pane = TroubleshootingPane(mock_window, mock_mgr)
        pane.context = TroubleshootingContext(game_id="game_omega", manager=mock_mgr)
        pane.active_game_id = "other_test_game"

        action = ResolutionAction.launch_tool(tool_id="save_tool", label="Open Save Tool")

        with patch("dunamodmanager.gui.views.troubleshooting_pane.run_in_background") as mock_bg:
            pane._execute_resolution_action(action)
            mock_mgr.resolve_registered_tool.assert_not_called()
            work = mock_bg.call_args.args[0]
            mock_bg.call_args.kwargs["on_success"](work())

        mock_mgr.resolve_registered_tool.assert_called_once_with("game_omega", "save_tool")
        mock_mgr.launch_tool.assert_called_once_with("game_omega", "package_save_tool")
        pane.cleanup()

    @pytest.mark.gui
    @pytest.mark.parametrize("stale", [False, True])
    def test_tool_launch_unregistered_tool_falls_back_to_url(self, stale: bool) -> None:
        """When tool is not registered but action specifies a URL, open the URL."""
        from dunamodmanager.gui.views.troubleshooting_pane import TroubleshootingPane

        mock_window = MagicMock()
        mock_mgr = MagicMock()
        mock_mgr.resolve_registered_tool.return_value = None

        pane = TroubleshootingPane(mock_window, mock_mgr)
        pane.context = TroubleshootingContext(game_id="game_omega", manager=mock_mgr)
        pane.active_game_id = "game_omega"

        action = ResolutionAction.launch_tool(
            tool_id="missing_tool",
            label="Missing Tool",
            fallback_url="https://example.com/tool",
        )

        with (
            patch("dunamodmanager.gui.views.troubleshooting_pane.open_url") as mock_open,
            patch("dunamodmanager.gui.views.troubleshooting_pane.run_in_background") as mock_bg,
        ):
            pane._execute_resolution_action(action)
            mock_open.assert_not_called()
            result = mock_bg.call_args.args[0]()
            if stale:
                pane.context = TroubleshootingContext(game_id="other_test_game")
            mock_bg.call_args.kwargs["on_success"](result)
            if stale:
                mock_open.assert_not_called()
            else:
                mock_open.assert_called_once_with("https://example.com/tool")
            mock_mgr.launch_tool.assert_not_called()

        pane.cleanup()

    @pytest.mark.gui
    def test_tool_launch_failure_preserves_session_state(self) -> None:
        """Tool launch exception must not clear or reset the troubleshooting session."""
        from dunamodmanager.gui.views.troubleshooting_pane import TroubleshootingPane

        mock_window = MagicMock()
        mock_mgr = MagicMock()
        tool_obj = SimpleNamespace(name="Crashing Tool", tool_id="crash_tool")
        mock_mgr.resolve_registered_tool.return_value = tool_obj
        mock_mgr.launch_tool.side_effect = PermissionError("Process fork error")

        pane = TroubleshootingPane(mock_window, mock_mgr)
        saved_ctx = TroubleshootingContext(game_id="game_omega", manager=mock_mgr)
        pane.context = saved_ctx
        pane.active_game_id = "game_omega"
        pane.bisector_engine = MagicMock()

        action = ResolutionAction.launch_tool(tool_id="crash_tool", label="Launch")

        with patch("dunamodmanager.gui.views.troubleshooting_pane.run_in_background") as mock_bg:
            mock_bg.side_effect = lambda fn, on_success, on_error: on_success(fn())
            pane._execute_resolution_action(action)

        mock_mgr.launch_tool.assert_called_once_with("game_omega", "crash_tool")
        assert pane.context is saved_ctx
        assert pane.bisector_engine is not None
        pane.cleanup()


# ── Preflight Checks State Preservation ──────────────────────────────────


class TestPreflightIntegrityContracts:
    """Verify preflight checks preserve error/warning states and never falsely pass."""

    def test_unknown_preflight_tool_returns_error(self) -> None:
        """An unrecognized preflight tool must return status='error'."""
        engine = TroubleshootingEngine()
        context = TroubleshootingContext(game_id="test_game")
        check = PreflightCheck(id="unknown", tool="typo_check", label="Typo Tool")

        res = engine.run_preflight_check(check, context)

        assert res["status"] == "error"
        assert "not recognized" in res["message"].lower() or "unavailable" in res["message"].lower()
        assert res["findings"]

    def test_primary_verifier_failure_records_error_and_does_not_pass(self) -> None:
        """When manager.verify_game_deployment fails, status must be error."""
        engine = TroubleshootingEngine()
        mock_mgr = MagicMock()
        mock_mgr.verify_game_deployment.side_effect = PermissionError("EACCES injected")
        context = TroubleshootingContext(
            game_id="test_game",
            manager=mock_mgr,
        )
        check = PreflightCheck(id="verify", tool="verify_deployments", label="Verify")

        res = engine.run_preflight_check(check, context)

        assert res["status"] == "error"
        assert "EACCES injected" in res["message"] or any("EACCES" in f for f in res["findings"])

    def test_nested_broken_symlinks_detected_by_fallback(self, tmp_path: Path) -> None:
        """Fallback verifier must recursively scan nested directories for broken links."""
        game_root = tmp_path / "game"
        nested_dir = game_root / "subdir" / "nested"
        nested_dir.mkdir(parents=True)
        broken_link = nested_dir / "broken.bin"
        broken_link.symlink_to(game_root / "missing_target.bin")

        engine = TroubleshootingEngine()
        context = TroubleshootingContext(
            game_id="test_game",
            deployment_root=game_root,
        )
        check = PreflightCheck(id="verify", tool="verify_deployments", label="Verify")

        res = engine.run_preflight_check(check, context)

        assert res["status"] == "error"
        assert any("broken.bin" in f for f in res["findings"])

    def test_fallback_read_error_returns_error_status(self, tmp_path: Path) -> None:
        """When directory traversal fails with an OS error, status must be error."""
        game_root = tmp_path / "game"
        game_root.mkdir()

        engine = TroubleshootingEngine()
        context = TroubleshootingContext(
            game_id="test_game",
            deployment_root=game_root,
        )
        check = PreflightCheck(id="verify", tool="verify_deployments", label="Verify")

        with patch("os.walk", side_effect=PermissionError("Permission denied scanning")):
            res = engine.run_preflight_check(check, context)

        assert res["status"] == "error"
        assert "Permission denied scanning" in res["message"] or any(
            "Permission denied" in f for f in res["findings"]
        )

    def test_unavailable_dependency_service_returns_warning(self) -> None:
        """Missing dependency service must report warning, not pass."""
        engine = TroubleshootingEngine()
        context = TroubleshootingContext(game_id="test_game", dependencies=None)
        check = PreflightCheck(id="deps", tool="check_dependencies", label="Dependencies")

        res = engine.run_preflight_check(check, context)

        assert res["status"] == "warning"
        assert "not configured" in res["message"].lower() or "unavailable" in res["message"].lower()

    def test_unavailable_conflict_service_returns_warning(self) -> None:
        """Missing conflict service must report warning, not pass."""
        engine = TroubleshootingEngine()
        context = TroubleshootingContext(game_id="test_game", manager=None)
        check = PreflightCheck(id="conflicts", tool="check_conflicts", label="Conflicts")

        res = engine.run_preflight_check(check, context)

        assert res["status"] == "warning"
        assert "not available" in res["message"].lower() or "unavailable" in res["message"].lower()


# ── Dictionary Hook Resolutions Normalization ────────────────────────────


class TestHookResolutionNormalization:
    """Verify dictionary hook results are normalized into valid ResolutionAction instances."""

    def test_normalize_dict_actions_and_labels(self, tmp_path: Path) -> None:
        """Hook returning dictionary actions must be normalized into ResolutionAction objects."""
        hook_dir = tmp_path / "test_game"
        hook_dir.mkdir(parents=True)
        hook_script = hook_dir / "troubleshoot_hooks.py"
        hook_script.write_text(
            "def probe(ctx):\n"
            "    return {\n"
            "        'is_resolution': True,\n"
            "        'title': 'Test Resolution',\n"
            "        'severity': 'warning',\n"
            "        'description': 'Details',\n"
            "        'actions': [\n"
            "            {'type': 'disable_mod', 'target': 'mod_x'},\n"
            "            {'type': 'open_url', 'url': 'https://example.com'}\n"
            "        ]\n"
            "    }\n"
        )

        loader = TroubleshootingHookLoader(user_dir=tmp_path)
        context = TroubleshootingContext(game_id="test_game")
        result = loader.call_hook("test_game", "probe", context)

        assert result.is_resolution is True
        assert result.resolution_title == "Test Resolution"
        assert result.resolution_severity == TroubleshootSeverity.WARNING
        assert len(result.resolution_actions) == 2

        act1 = result.resolution_actions[0]
        assert isinstance(act1, ResolutionAction)
        assert act1.action_type == ResolutionActionType.DISABLE_MOD
        assert act1.target == "mod_x"
        assert act1.label == "Disable Mod"  # Default label assigned

        act2 = result.resolution_actions[1]
        assert isinstance(act2, ResolutionAction)
        assert act2.action_type == ResolutionActionType.OPEN_URL
        assert act2.url == "https://example.com"
        assert act2.label == "Open Web Page"

    def test_malformed_severity_returns_error(self, tmp_path: Path) -> None:
        """Invalid severity value must return StepResult.error."""
        hook_dir = tmp_path / "test_game"
        hook_dir.mkdir(parents=True)
        hook_script = hook_dir / "troubleshoot_hooks.py"
        hook_script.write_text(
            "def probe(ctx):\n    return {'is_resolution': True, 'severity': 'INVALID_SEV_VALUE'}\n"
        )

        loader = TroubleshootingHookLoader(user_dir=tmp_path)
        context = TroubleshootingContext(game_id="test_game")
        result = loader.call_hook("test_game", "probe", context, fallback_next="fallback_step")

        assert result.error_message is not None
        assert "severity" in result.error_message.lower()
        assert result.next_step_id == "fallback_step"

    def test_malformed_action_item_returns_error(self, tmp_path: Path) -> None:
        """Non-mapping / non-ResolutionAction item in actions list returns StepResult.error."""
        hook_dir = tmp_path / "test_game"
        hook_dir.mkdir(parents=True)
        hook_script = hook_dir / "troubleshoot_hooks.py"
        hook_script.write_text(
            "def probe(ctx):\n    return {'is_resolution': True, 'actions': ['not_a_dict']}\n"
        )

        loader = TroubleshootingHookLoader(user_dir=tmp_path)
        context = TroubleshootingContext(game_id="test_game")
        result = loader.call_hook("test_game", "probe", context, fallback_next="fallback_step")

        assert result.error_message is not None
        assert "action" in result.error_message.lower()
        assert result.next_step_id == "fallback_step"


# ── Custom Branch Condition Evaluation ───────────────────────────────────


class TestBranchConditionOperators:
    """Verify condition predicates derive single effective operator and reject invalid ones."""

    @pytest.mark.parametrize(
        ("check", "key_val", "target_val", "expected"),
        [
            ("ne", 1, 2, True),
            ("ne", 1, 1, False),
            ("gt", 5, 2, True),
            ("gt", 2, 5, False),
            ("lt", 2, 5, True),
            ("lt", 5, 2, False),
            ("gte", 5, 5, True),
            ("gte", 4, 5, False),
            ("lte", 5, 5, True),
            ("lte", 6, 5, False),
            ("contains", ["alpha", "beta"], "alpha", True),
            ("contains", ["alpha", "beta"], "gamma", False),
            ("in", "alpha", ["alpha", "beta"], True),
            ("in", "gamma", ["alpha", "beta"], False),
            ("truthy", "yes", None, True),
            ("truthy", "", None, False),
            ("eq", "test", "test", True),
            ("eq", "test", "other", False),
        ],
    )
    def test_supported_operators_evaluated_accurately(
        self, check: str, key_val: Any, target_val: Any, expected: bool
    ) -> None:
        """Effective operator must match behavior without defaulting to equality."""
        engine = TroubleshootingEngine()
        context = TroubleshootingContext(game_id="test_game")
        context.set_state("test_key", key_val)

        predicate = ConditionPredicate(
            check=check,
            key="test_key",
            value=target_val,
            next="next_step",
        )
        assert engine._evaluate_condition(predicate, context) is expected

    def test_explicit_operator_takes_precedence_over_check(self) -> None:
        """Explicit operator field takes precedence over check identifier."""
        engine = TroubleshootingEngine()
        context = TroubleshootingContext(game_id="test_game")
        context.set_state("count", 10)

        # check is 'state' but operator is 'gt'
        predicate = ConditionPredicate(
            check="state",
            operator="gt",
            key="count",
            value=5,
            next="next_step",
        )
        assert engine._evaluate_condition(predicate, context) is True

    def test_unsupported_operator_rejected_cleanly(self) -> None:
        """Unsupported comparison operator returns False and does not crash."""
        engine = TroubleshootingEngine()
        context = TroubleshootingContext(game_id="test_game")
        context.set_state("count", 10)

        predicate = ConditionPredicate(
            check="bitwise_xor",
            key="count",
            value=10,
            next="next_step",
        )
        assert engine._evaluate_condition(predicate, context) is False


# ── Resolution Compilation & Disabled Flags ──────────────────────────────


class TestResolutionDisabledActions:
    """Verify resolution compilation preserves enabled flags and blocks execution."""

    def test_step_execution_preserves_action_disabled_flag(self) -> None:
        """execute_step must preserve enabled=False on compiled ResolutionAction objects."""
        engine = TroubleshootingEngine()
        context = TroubleshootingContext(game_id="test_game")
        step = TroubleshootStep(
            id="res_step",
            type=TroubleshootNodeType.RESOLUTION,
            actions=[
                ResolutionAction(
                    type=ResolutionActionType.DISABLE_MOD,
                    target="test_mod",
                    enabled=False,
                )
            ],
        )
        config = TroubleshootConfig(steps={"res_step": step})
        result = engine.execute_step(config, "res_step", context)

        assert len(result.resolution_actions) == 1
        assert result.resolution_actions[0].enabled is False

    def test_execute_resolution_action_blocks_disabled_action(self) -> None:
        """Attempting to execute an action with enabled=False returns success=False."""
        engine = TroubleshootingEngine()
        context = TroubleshootingContext(game_id="test_game", manager=MagicMock())
        action = ResolutionAction(
            type=ResolutionActionType.DISABLE_MOD,
            target="test_mod",
            enabled=False,
            label="Disabled Action",
        )

        res = engine.execute_resolution_action(action, context)

        assert res["success"] is False
        assert "disabled and cannot be executed" in res["error"]


# ── Live Troubleshooting Strings via Translation Catalog ─────────────────


class TestTranslationCatalogRouting:
    """Verify live prompts, banners, and busy messages route through i18n catalogs."""

    def test_formatters_route_through_translation_catalog(self) -> None:
        """Prompt titles and messages must return translated strings."""
        title = get_step_prompt_title(BisectorStage.STAGE_0_VANILLA)
        assert title == "Stage 0: Test Vanilla Game Baseline"

        msg = get_step_prompt_message(BisectorStage.STAGE_0_VANILLA, deployed=True)
        assert "All mods have been temporarily undeployed" in msg

        param_title = get_step_prompt_title(
            BisectorStage.STAGE_0_PREREQ_BISECT,
            step_number=3,
        )
        assert param_title == "Stage 0: Save Prerequisite Discovery (Step 3)"

    def test_locale_switching_translates_formatters(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Switching catalog locale translates bisection prompts and messages."""
        catalog = {
            "ui": {
                "troubleshooting": {
                    "prompts": {
                        "titles": {
                            "stage_0_vanilla": "Stufe 0: Vanilla-Basisspiel testen",
                            "stage_0_prereq_bisect": (
                                "Stufe 0: Speicherstand-Voraussetzungen (Schritt {step})"
                            ),
                        },
                        "messages": {
                            "stage_0_vanilla_deployed": "Alle Mods wurden temporär deaktiviert.",
                        },
                    }
                }
            }
        }
        english = i18n._default_manager.translations_dir / "en-US.json"
        (tmp_path / "en-US.json").write_bytes(english.read_bytes())
        (tmp_path / "de-DE.json").write_text(json.dumps(catalog), encoding="utf-8")
        monkeypatch.setattr(i18n, "_default_manager", i18n.I18nManager(translations_dir=tmp_path))
        i18n.set_locale("de-DE")

        de_title = get_step_prompt_title(BisectorStage.STAGE_0_VANILLA)
        assert de_title == "Stufe 0: Vanilla-Basisspiel testen"

        de_msg = get_step_prompt_message(BisectorStage.STAGE_0_VANILLA, deployed=True)
        assert de_msg == "Alle Mods wurden temporär deaktiviert."

        de_step = get_step_prompt_title(BisectorStage.STAGE_0_PREREQ_BISECT, step_number=5)
        assert de_step == "Stufe 0: Speicherstand-Voraussetzungen (Schritt 5)"
