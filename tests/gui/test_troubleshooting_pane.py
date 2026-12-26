"""Unit and integration tests for TroubleshootingPane and related components."""

from unittest.mock import MagicMock, patch

import gi
import pytest

from tests.async_helpers import run_in_background_sync

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # noqa: E402  # type: ignore

from dunamodmanager.core.i18n import translate  # noqa: E402
from dunamodmanager.core.troubleshooting.bisector import (  # noqa: E402
    BisectorStage,
    BisectorStepInfo,
)
from dunamodmanager.core.troubleshooting.context import (  # noqa: E402
    TroubleshootingContext,
)
from dunamodmanager.core.troubleshooting.models import (  # noqa: E402
    PreflightCheck,
    QuestionOption,
    ResolutionAction,
    ResolutionActionType,
    TroubleshootConfig,
    TroubleshootNodeType,
    TroubleshootSeverity,
    TroubleshootStep,
)
from dunamodmanager.core.troubleshooting.session import (  # noqa: E402
    TroubleshootingSessionManager,
)
from dunamodmanager.gui import symbolic_icons as icons  # noqa: E402
from dunamodmanager.gui.components.troubleshooting.bisector_step_view import (  # noqa: E402
    BisectorStepView,
)
from dunamodmanager.gui.components.troubleshooting.pre_bisection_view import (  # noqa: E402
    PreBisectionView,
)
from dunamodmanager.gui.components.troubleshooting.preflight_step_view import (  # noqa: E402
    PreflightStepView,
)
from dunamodmanager.gui.components.troubleshooting.question_step_view import (  # noqa: E402
    QuestionStepView,
)
from dunamodmanager.gui.components.troubleshooting.resolution_step_view import (  # noqa: E402
    ResolutionStepView,
)
from dunamodmanager.gui.components.troubleshooting.step_progress_bar import (  # noqa: E402
    StepProgressBar,
)
from dunamodmanager.gui.library_pane.tools_section import ToolsSection  # noqa: E402
from dunamodmanager.gui.views.troubleshooting_pane import TroubleshootingPane  # noqa: E402


@pytest.fixture
def mock_window() -> MagicMock:
    """Fixture providing a mock MainWindow with stack and toast overlay."""
    win = MagicMock()
    win.stack = MagicMock()
    win.stack.get_visible_child_name.return_value = "list"
    win.toast_overlay = Adw.ToastOverlay()
    win.troubleshoot_banner = MagicMock()
    return win


@pytest.fixture
def sample_config() -> TroubleshootConfig:
    """Fixture providing a sample TroubleshootConfig."""
    return TroubleshootConfig(
        game_id="testgame",
        entry_point="step_symptom",
        preflight_checks=[
            PreflightCheck(id="check_runtime", label="Verify Runtimes", tool="check_runtimes"),
        ],
        steps={
            "step_symptom": TroubleshootStep(
                id="step_symptom",
                type=TroubleshootNodeType.QUESTION,
                title="What symptom are you experiencing?",
                description="Select the closest matching issue.",
                options=[
                    QuestionOption(
                        id="opt_crash_on_launch",
                        label="Crash on Launch",
                        description="Game closes immediately after clicking Play",
                        next="step_bisect",
                    ),
                    QuestionOption(
                        id="opt_visual_glitch",
                        label="Visual Glitch",
                        description="Textures or UI corrupted",
                        next="step_resolution",
                    ),
                ],
            ),
            "step_resolution": TroubleshootStep(
                id="step_resolution",
                type=TroubleshootNodeType.ACTION,
                title="Check Graphics Drivers",
                description="Update Vulkan/GPU drivers.",
                severity=TroubleshootSeverity.INFO,
                actions=[
                    ResolutionAction.open_url(
                        url="https://wiki.example.com",
                        label="Open Wiki",
                    ),
                ],
            ),
        },
    )


def test_troubleshooting_pane_initialization(mock_window: MagicMock) -> None:
    """Test TroubleshootingPane initial state and child widgets."""
    mock_mgr = MagicMock()
    pane = TroubleshootingPane(mock_window, mock_mgr)

    assert pane.stack.get_child_by_name("loading") is not None
    assert pane.stack.get_child_by_name("empty") is not None
    assert pane.stack.get_child_by_name("step") is not None
    assert pane.stack.get_visible_child_name() == "empty"

    assert pane.btn_back is not None
    assert not pane.btn_back.get_sensitive()
    assert pane.title_widget is not None
    assert pane.btn_revert is not None
    assert pane.btn_reset is not None
    assert pane.progress_bar is not None

    pane.cleanup()


def test_troubleshooting_pane_load_empty_when_no_game(mock_window: MagicMock) -> None:
    """Test loading with no active game displays empty page."""
    mock_mgr = MagicMock()
    pane = TroubleshootingPane(mock_window, mock_mgr)

    with patch("dunamodmanager.gui.views.troubleshooting_pane.config") as mock_cfg:
        mock_cfg.get_active_game_id.return_value = ""
        mock_cfg.state.active_game_id = ""
        mock_cfg.active_game_id = ""
        pane.load_for_active_game(None)
        assert pane.stack.get_visible_child_name() == "empty"

    pane.cleanup()


def test_step_progress_bar_stages() -> None:
    """Test StepProgressBar state transitions and CSS styling classes."""
    bar = StepProgressBar()
    assert len(bar._labels) == 4

    bar.set_active_stage(0)
    assert bar._labels[0].has_css_class("accent")
    assert bar._labels[1].has_css_class("dim-label")

    bar.set_active_stage(2)
    assert bar._labels[0].has_css_class("caption")
    assert bar._labels[2].has_css_class("accent")
    assert bar._labels[3].has_css_class("dim-label")


def test_question_step_view(sample_config: TroubleshootConfig) -> None:
    """Test QuestionStepView renders options and triggers selection callback."""
    step = sample_config.steps["step_symptom"]
    on_selected = MagicMock()

    view = QuestionStepView(step, on_option_selected=on_selected)
    assert len(step.options) == 2

    # Simulate selecting the first option
    view._handle_activate("opt_crash_on_launch")
    on_selected.assert_called_once_with("opt_crash_on_launch")


def test_preflight_step_view() -> None:
    """Test PreflightStepView displays check results and executes continue."""
    checks = [
        {"id": "runtimes", "label": "Runtimes", "status": "pass", "message": "All present"},
        {
            "id": "plugins",
            "label": "Plugin Versions",
            "status": "warning",
            "message": "Outdated",
            "findings": ["v1.0 is old"],
        },
    ]
    on_continue = MagicMock()
    on_logs = MagicMock()
    on_run = MagicMock()
    on_single = MagicMock()

    view = PreflightStepView(
        checks_results=checks,
        on_continue=on_continue,
        on_open_log_parser=on_logs,
        on_run_preflights=on_run,
        on_run_single_check=on_single,
        has_run=True,
    )

    # Verify size groups exist for alignment
    assert isinstance(view._status_size_group, Gtk.SizeGroup)
    assert isinstance(view._button_size_group, Gtk.SizeGroup)
    assert isinstance(view._badge_size_group, Gtk.SizeGroup)

    # Verify badge formatting (singular vs plural)
    assert view._row_badges["runtimes"].get_label() == ""
    assert view._row_badges["plugins"].get_label() == "1 issue"

    view._handle_continue()
    on_continue.assert_called_once()

    # Test single check execution
    view._handle_run_single("runtimes")
    on_single.assert_called_once_with("runtimes")

    # Test result update with multiple findings
    view.update_check_result(
        {
            "id": "plugins",
            "status": "error",
            "findings": ["e1", "e2", "e3"],
            "message": "Multiple conflicts",
        }
    )
    assert view._row_badges["plugins"].get_label() == "3 issues"
    assert "(s)" not in view._row_badges["plugins"].get_label()

    # Test result update
    view.update_check_result({"id": "runtimes", "status": "pass", "message": "Verified"})

    view_prompt = PreflightStepView(
        checks_results=checks,
        on_continue=on_continue,
        on_open_log_parser=on_logs,
        on_run_preflights=on_run,
        has_run=False,
    )
    view_prompt._handle_run()
    on_run.assert_called_once()


def test_bisector_step_view() -> None:
    """Test BisectorStepView renders deployed mods and outcome buttons."""
    step_info = BisectorStepInfo(
        stage=BisectorStage.STAGE_2_BISECTION,
        step_number=2,
        total_steps=5,
        deployed_mod_uids={"mod_a", "mod_b"},
        deployed_mod_names=["Mod Alpha", "Mod Beta"],
        deployed_mod_entries=[
            ("mod_a", "Mod Alpha"),
            ("mod_b", "Mod Beta"),
        ],
        prompt_title="Testing Half the Mod Set",
        prompt_message="Does the game crash?",
    )
    on_outcome = MagicMock()
    on_launch = MagicMock()
    on_skip = MagicMock()
    on_scope = MagicMock()
    on_select = MagicMock()

    view = BisectorStepView(
        step_info=step_info,
        on_outcome=on_outcome,
        on_launch_game=on_launch,
        on_skip_to_bisection=on_skip,
        on_configure_scope=on_scope,
        on_select_mod=on_select,
    )

    assert len(step_info.deployed_mod_names) == 2
    assert len(step_info.deployed_mod_entries) == 2
    # Not yet deployed: feedback buttons must be disabled;
    # action button is sensitive to apply loadout
    assert view.action_label.get_label() == "Apply Loadout to Game"
    assert view.btn_action.get_sensitive() is True
    assert view.btn_clean.get_sensitive() is False
    assert view.btn_crash.get_sensitive() is False
    assert hasattr(view, "btn_action")

    view._handle_configure_scope()
    on_scope.assert_called_once()

    on_apply = MagicMock()
    view.on_apply_deployment = on_apply
    view._handle_apply()
    on_apply.assert_called_once()

    view._handle_outcome(True)
    on_outcome.assert_called_once_with(True)

    view._handle_launch()
    on_launch.assert_called_once()

    # When deployed, buttons must be sensitive
    deployed_step_info = BisectorStepInfo(
        stage=BisectorStage.STAGE_2_BISECTION,
        step_number=2,
        total_steps=5,
        deployed_mod_uids={"mod_a", "mod_b"},
        deployed_mod_names=["Mod Alpha", "Mod Beta"],
        is_deployed=True,
        prompt_title="Testing Deployed Set",
        prompt_message="Does the game crash?",
    )
    view_deployed = BisectorStepView(
        step_info=deployed_step_info,
        on_outcome=on_outcome,
        on_launch_game=on_launch,
    )
    assert view_deployed.btn_action.get_sensitive() is True
    assert view_deployed.btn_clean.get_sensitive() is True
    assert view_deployed.btn_crash.get_sensitive() is True

    # Verify skip button appears in baseline stage
    stage0_info = BisectorStepInfo(
        stage=BisectorStage.STAGE_0_VANILLA,
        step_number=1,
        total_steps=4,
        deployed_mod_uids=set(),
        deployed_mod_names=[],
        prompt_title="Testing Vanilla",
        prompt_message="Does it crash without mods?",
    )
    view_stage0 = BisectorStepView(
        step_info=stage0_info,
        on_outcome=on_outcome,
        on_launch_game=on_launch,
        on_skip_to_bisection=on_skip,
    )
    view_stage0._handle_skip()
    on_skip.assert_called_once()


def test_resolution_step_view() -> None:
    """Test ResolutionStepView renders diagnosis and executes resolution action."""
    action = ResolutionAction.reinstall_mod(
        mod_uid="3ddf65b0-091d-543f-8b56-d33dbb644fa2",
        label="Reinstall Mod",
    )
    on_exec = MagicMock()

    view = ResolutionStepView(
        title="Corrupted Mod Identified",
        severity=TroubleshootSeverity.ERROR,
        description="mod_corrupt has invalid binaries.",
        actions=[action],
        on_action_execute=on_exec,
    )

    assert len(view.actions) > 0
    view._handle_execute(action)
    on_exec.assert_called_once_with(action)


def test_resolution_step_view_culprit_mod_details() -> None:
    """Test ResolutionStepView explicitly displays culprit mod name and details."""
    action = ResolutionAction(
        type="disable_mod",
        label="Disable Culprit Mod: CyberVehicleFramework",
        description="Disable CyberVehicleFramework (mod_123) to prevent crashes",
        target="mod_123",
    )
    view = ResolutionStepView(
        title="Faulting Mod Detected: CyberVehicleFramework",
        severity=TroubleshootSeverity.ERROR,
        description=(
            "Log inspection identified 'CyberVehicleFramework' "
            "(ID: mod_123) as the crashing module."
        ),
        actions=[action],
        on_action_execute=MagicMock(),
    )

    assert "CyberVehicleFramework" in view.title_label.get_text()
    assert view.desc_label is not None
    assert "mod_123" in view.desc_label.get_text()
    assert view.desc_label.has_css_class("dim-label")
    assert not view.desc_label.get_use_markup()
    assert len(view.action_rows) == 1
    assert "CyberVehicleFramework" in view.action_rows[0].get_title()
    assert "mod_123" in view.action_rows[0].get_subtitle()


def test_resolution_step_view_action_buttons_vertically_centered() -> None:
    """Resolution action buttons stay vertically centered instead of stretching to row height."""
    enabled_action = ResolutionAction.open_url(
        url="steam://validate/12345",
        label="Verify Game Files",
    )
    disabled_action = ResolutionAction(
        type="parse_logs",
        label="Inspect Logs",
        enabled=False,
    )
    view = ResolutionStepView(
        title="No Mod Issues Detected",
        severity=TroubleshootSeverity.INFO,
        description="No crashes reproduced.",
        actions=[enabled_action, disabled_action],
        on_action_execute=MagicMock(),
    )

    def _find_buttons(widget: Gtk.Widget) -> list[Gtk.Button]:
        found: list[Gtk.Button] = []
        child = widget.get_first_child()
        while child is not None:
            if isinstance(child, Gtk.Button):
                found.append(child)
            found.extend(_find_buttons(child))
            child = child.get_next_sibling()
        return found

    assert len(view.action_rows) == 2
    for row in view.action_rows:
        buttons = _find_buttons(row)
        assert len(buttons) == 1
        assert buttons[0].get_valign() == Gtk.Align.CENTER


def test_troubleshooting_pane_select_mod(mock_window: MagicMock) -> None:
    """Test TroubleshootingPane delegates mod selection to parent window."""
    mock_manager = MagicMock()
    pane = TroubleshootingPane(parent_window=mock_window, manager=mock_manager)
    pane._select_mod_in_library("mod_123")
    mock_window.select_mod_by_id.assert_called_once_with("mod_123")


def test_tools_section_troubleshooting_activation(mock_window: MagicMock) -> None:
    """Test ToolsSection troubleshooting row activates wizard and triggers callback."""
    triggered = []
    tools_section = ToolsSection(
        mock_window,
        on_open_troubleshooting=lambda: triggered.append(True),
    )

    assert tools_section.troubleshooting_row is not None
    # Verify row target_id is troubleshoot
    assert getattr(tools_section.troubleshooting_row, "target_id", None) == "troubleshoot"

    # Activate row callback
    cb = getattr(tools_section.troubleshooting_row, "_action_cb", None)
    assert cb is not None
    cb()
    assert triggered == [True]


def test_troubleshooting_pane_resolution_actions(mock_window: MagicMock) -> None:
    """Test _execute_resolution_action handling for various action types."""
    mock_mgr = MagicMock()
    pane = TroubleshootingPane(mock_window, mock_mgr)
    pane.context = MagicMock()

    # 1. OPEN_URL
    with patch("dunamodmanager.gui.views.troubleshooting_pane.open_url") as mock_open:
        url_action = ResolutionAction.open_url(
            url="https://nexusmods.com",
            label="Open Doc",
        )
        pane._execute_resolution_action(url_action)
        mock_open.assert_called_once_with("https://nexusmods.com")

    # 2. RESTORE_SNAPSHOT
    with patch.object(pane, "_revert_and_exit") as mock_revert:
        snap_action = ResolutionAction.restore_snapshot(
            label="Restore Snapshot",
        )
        pane._execute_resolution_action(snap_action)
        mock_revert.assert_called_once_with()

    pane.cleanup()


@pytest.mark.parametrize(
    "target", ["list", "game_logs", "deployment_health", "downloads", "missing_view", " "]
)
def test_resolution_navigation_switches_pages_or_reports_error(
    mock_window: MagicMock, target: str
) -> None:
    stack = Gtk.Stack()
    for name in ("list", "game_logs", "deployment_health", "downloads", "troubleshoot"):
        stack.add_named(Gtk.Box(), name)
    stack.set_visible_child_name("troubleshoot")
    mock_window.stack = stack
    mock_window.navigation.switch_to_mods.side_effect = lambda: stack.set_visible_child_name("list")
    mock_window._on_open_game_log_parser.side_effect = lambda: stack.set_visible_child_name(
        "game_logs"
    )
    mock_window.open_deployment_health.side_effect = lambda: stack.set_visible_child_name(
        "deployment_health"
    )
    mock_window.toast_overlay = MagicMock()
    pane = TroubleshootingPane(mock_window, MagicMock())
    pane.context = TroubleshootingContext(game_id="test_game")

    action = ResolutionAction(type=ResolutionActionType.NAVIGATE_VIEW, target=target)
    try:
        pane._execute_resolution_action(action)

        if stack.get_child_by_name(target) is not None:
            assert stack.get_visible_child_name() == target
            mock_window.toast_overlay.add_toast.assert_not_called()
            if target == "list":
                mock_window.navigation.switch_to_mods.assert_called_once_with()
            elif target == "game_logs":
                mock_window._on_open_game_log_parser.assert_called_once_with()
            elif target == "deployment_health":
                mock_window.open_deployment_health.assert_called_once_with()
        else:
            assert stack.get_visible_child_name() == "troubleshoot"
            mock_window.toast_overlay.add_toast.assert_called_once()
    finally:
        pane.cleanup()


def test_troubleshooting_pane_on_game_selected(mock_window: MagicMock) -> None:
    """Test pane reloads when active game switch event fires and pane is visible."""
    mock_mgr = MagicMock()
    pane = TroubleshootingPane(mock_window, mock_mgr)
    pane.active_game_id = "testgame"

    mock_window.stack.get_visible_child_name.return_value = "troubleshoot"

    with patch.object(pane, "load_for_active_game") as mock_load:
        pane._on_game_selected("other_game")
        mock_load.assert_called_once_with("other_game")

    pane.cleanup()


def test_main_window_open_troubleshooting_invokes_load(test_plugin) -> None:
    """Opening troubleshooting loads the active game in the real pane."""
    from dunamodmanager.gui.main_window import MainWindow

    win = MainWindow()
    try:
        with patch.object(win.troubleshoot_pane, "load_config") as load:
            win._on_open_troubleshooting()
            assert win.stack.get_visible_child_name() == "troubleshoot"
            load.assert_called_with(test_plugin.game_id)
    finally:
        win.destroy()


def test_tool_verify_deployments_uses_manager():
    """Test _tool_verify_deployments leverages manager.verify_game_deployment."""
    from dunamodmanager.core.troubleshooting.engine import TroubleshootingEngine
    from dunamodmanager.core.verifier import GameScanReport, ModVerificationIssue

    engine = TroubleshootingEngine()
    mock_mgr = MagicMock()
    report = GameScanReport(
        game_name="testgame",
        total_enabled=1,
        issues_by_mod={
            "32bcc560-1953-508b-90a0-d841999c94fc": [
                ModVerificationIssue(
                    mod_uid="32bcc560-1953-508b-90a0-d841999c94fc",
                    title="Test Script Extender",
                    file_name="framework.zip",
                    issue_type="missing_symlink",
                    detail="Symlink missing: bin/x64/version.dll",
                )
            ]
        },
        mod_titles={"32bcc560-1953-508b-90a0-d841999c94fc": "Test Script Extender"},
    )
    mock_mgr.verify_game_deployment.return_value = report

    ctx = TroubleshootingContext(
        game_id="testgame",
        manager=mock_mgr,
    )

    res = engine._tool_verify_deployments(ctx, {})
    assert res["status"] == "error"
    assert "Found 1 deployment issue(s)" in res["message"]
    assert any("Test Script Extender" in f for f in res["findings"])


def test_troubleshooting_pane_loads_game_with_base_plugin(mock_window: MagicMock) -> None:
    """Verify load_for_active_game uses display_name instead of non-existent plugin.name."""
    from dunamodmanager.core.plugins.base import BaseGamePlugin

    mock_mgr = MagicMock()
    pane = TroubleshootingPane(mock_window, mock_mgr)

    mock_plugin = BaseGamePlugin.generic(game_id="Test Game", domain_name="testgame")
    mock_plugin.display_name = "Test Game"

    with patch("dunamodmanager.gui.views.troubleshooting_pane.plugin_registry") as mock_reg:
        mock_reg.find_plugin.return_value = mock_plugin
        mock_reg.get_plugin.return_value = mock_plugin

        with patch(
            "dunamodmanager.gui.views.troubleshooting_pane.run_in_background",
            side_effect=run_in_background_sync,
        ) as mock_bg:
            pane.load_for_active_game("Test Game")
            assert pane.active_game_id == "Test Game"
            mock_bg.assert_called_once()

    pane.cleanup()


def test_troubleshooting_pane_return_refreshes_mods(mock_window: MagicMock) -> None:
    """Verify _return_to_mod_list invokes refresh_mods on parent window to sync UI with disk."""
    mock_mgr = MagicMock()
    pane = TroubleshootingPane(mock_window, mock_mgr)

    mock_window.refresh_mods = MagicMock()
    mock_window.navigation = MagicMock()

    pane._return_to_mod_list()
    mock_window.refresh_mods.assert_called_once_with(immediate=True)
    mock_window.navigation.switch_to_mods.assert_called_once()

    pane.cleanup()


def test_troubleshooting_pane_resume_saved_session(mock_window: MagicMock, tmp_path) -> None:
    """Verify resume_saved_session re-establishes session without creating new snapshot."""
    from unittest.mock import patch

    from dunamodmanager.core.troubleshooting.bisector import BisectorEngine, BisectorStage
    from dunamodmanager.core.troubleshooting.persistence import save_troubleshooting_session
    from dunamodmanager.core.troubleshooting.session import (
        ModSnapshot,
        ModSnapshotEntry,
        TroubleshootingSessionManager,
    )

    mock_mgr = MagicMock()
    mock_mgr.get_local_mods.return_value = []
    pane = TroubleshootingPane(mock_window, mock_mgr)

    fake_session_file = tmp_path / "troubleshooting_session.json"
    with patch(
        "dunamodmanager.core.troubleshooting.persistence.get_session_file_path",
        return_value=fake_session_file,
    ):
        session = TroubleshootingSessionManager()
        session.game_id = "test_game"
        session.is_active = True
        session.snapshot = ModSnapshot(
            game_id="test_game",
            mods={
                "b6cc3ced-c898-5804-8ee6-4221d2a23247": ModSnapshotEntry(
                    mod_uid="b6cc3ced-c898-5804-8ee6-4221d2a23247",
                    title="Mod 1",
                    file_name="m1.zip",
                    is_enabled=True,
                    status="enabled",
                )
            },
        )

        bisector = BisectorEngine(manager=mock_mgr)
        bisector.game_id = "test_game"
        bisector.stage = BisectorStage.STAGE_2_BISECTION
        bisector.current_test_group = {"b6cc3ced-c898-5804-8ee6-4221d2a23247"}
        bisector.candidates = ["b6cc3ced-c898-5804-8ee6-4221d2a23247"]
        bisector.step_number = 1
        bisector.total_estimated_steps = 3

        save_troubleshooting_session(session, bisector)

        # Resume saved session
        with patch(
            "dunamodmanager.gui.views.troubleshooting_pane.run_in_background",
            side_effect=lambda task, on_success=None, on_error=None, **_kw: (
                on_success(task()) if on_success else task()
            ),
        ):
            success = pane.resume_saved_session()
        assert success is True
        assert pane.active_game_id == "test_game"
        assert pane.session_manager.is_active is True
        assert pane.bisector_engine is not None
        assert pane.bisector_engine.stage == BisectorStage.STAGE_2_BISECTION
        assert pane._current_step_info is not None
        assert pane._current_step_info.step_number == 1

    pane.cleanup()


def test_troubleshooting_pane_cleanup_persists_session(mock_window: MagicMock, tmp_path) -> None:
    """Verify cleanup() saves the active bisection session rather than aborting."""
    from unittest.mock import patch

    from dunamodmanager.core.troubleshooting.bisector import BisectorEngine, BisectorStage
    from dunamodmanager.core.troubleshooting.persistence import has_saved_troubleshooting_session

    mock_mgr = MagicMock()
    pane = TroubleshootingPane(mock_window, mock_mgr)

    with patch("dunamodmanager.core.troubleshooting.persistence.config.config_dir", tmp_path):
        pane.session_manager.game_id = "test_game"
        pane.session_manager.is_active = True

        bisector = BisectorEngine(manager=mock_mgr)
        bisector.game_id = "test_game"
        bisector.stage = BisectorStage.STAGE_2_BISECTION
        pane.bisector_engine = bisector

        # Cleanup should persist, not abort
        with patch(
            "dunamodmanager.gui.views.troubleshooting_pane.run_in_background",
            side_effect=run_in_background_sync,
        ):
            pane.cleanup()
        assert has_saved_troubleshooting_session()


def test_main_window_check_interrupted_troubleshooting_session(tmp_path) -> None:
    """Verify _check_interrupted_troubleshooting_session presents prompt on saved session."""
    from unittest.mock import MagicMock, patch

    from dunamodmanager.core.troubleshooting.bisector import BisectorEngine, BisectorStage
    from dunamodmanager.core.troubleshooting.persistence import save_troubleshooting_session
    from dunamodmanager.core.troubleshooting.session import (
        ModSnapshot,
        ModSnapshotEntry,
        TroubleshootingSessionManager,
    )
    from dunamodmanager.gui.main_window import MainWindow

    with patch("dunamodmanager.core.troubleshooting.persistence.config.config_dir", tmp_path):
        mock_mgr = MagicMock()
        session = TroubleshootingSessionManager()
        session.game_id = "test_game"
        session.is_active = True
        session.snapshot = ModSnapshot(
            game_id="test_game",
            mods={
                "b6cc3ced-c898-5804-8ee6-4221d2a23247": ModSnapshotEntry(
                    mod_uid="b6cc3ced-c898-5804-8ee6-4221d2a23247",
                    title="Mod 1",
                    file_name="m1.zip",
                    is_enabled=True,
                    status="enabled",
                )
            },
        )
        bisector = BisectorEngine(manager=mock_mgr)
        bisector.game_id = "test_game"
        bisector.stage = BisectorStage.STAGE_2_BISECTION
        bisector.step_number = 2
        bisector.total_estimated_steps = 4
        save_troubleshooting_session(session, bisector)

        win = MainWindow()
        with (
            patch(
                "dunamodmanager.gui.main_window.run_in_background",
                side_effect=lambda task, on_success=None, on_error=None, **_kw: (
                    on_success(task()) if on_success else task()
                ),
            ),
            patch("gi.repository.Adw.AlertDialog.present") as mock_present,
        ):
            res = win._check_interrupted_troubleshooting_session()
            assert res is False
            mock_present.assert_called_once()
        win.destroy()


def test_troubleshooting_pane_back_to_preflights(
    mock_window: MagicMock, sample_config: TroubleshootConfig
) -> None:
    """Verify going back from symptom question to preflight checks step 0."""
    mock_mgr = MagicMock()
    mock_mgr.get_local_mods.return_value = []
    pane = TroubleshootingPane(mock_window, mock_mgr)
    pane.config = sample_config
    session = TroubleshootingSessionManager()
    session.start_session("testgame", mock_mgr, entry_step="__preflight__")
    pane.session_manager = session
    pane.context = TroubleshootingContext(
        game_id="testgame",
        manager=mock_mgr,
        session=session,
    )

    # Initial state at preflight prompt
    pane._show_preflight_prompt()
    assert pane.session_manager.get_current_step() == "__preflight__"
    assert not pane.btn_back.get_sensitive()

    # Advance to question step
    pane._navigate_to_step("step_symptom")
    assert pane.session_manager.get_current_step() == "step_symptom"
    assert pane.btn_back.get_sensitive()

    # Click back: should return to preflight prompt and disable back button
    with patch(
        "dunamodmanager.gui.views.troubleshooting_pane.run_in_background",
        side_effect=lambda task, on_success, on_error: on_success(task()),
    ):
        pane._on_back_clicked()
    assert pane.session_manager.get_current_step() == "__preflight__"
    assert not pane.btn_back.get_sensitive()

    pane.cleanup()


def test_troubleshooting_pane_back_from_automated_branches_no_loop(mock_window: MagicMock) -> None:
    """Verify back navigation from bisection back to question skips automated intermediate steps."""
    mock_mgr = MagicMock()
    mock_mgr.get_local_mods.return_value = [
        {
            "mod_uid": "b6cc3ced-c898-5804-8ee6-4221d2a23247",
            "title": "Mod 1",
            "is_enabled": True,
            "file_name": "m1.zip",
        }
    ]

    branching_cfg = TroubleshootConfig(
        game_id="testgame",
        entry_point="step_symptom",
        preflight_checks=[],
        steps={
            "step_symptom": TroubleshootStep(
                id="step_symptom",
                type=TroubleshootNodeType.QUESTION,
                title="What symptom?",
                description="Select symptom.",
                options=[
                    QuestionOption(
                        id="opt_startup",
                        label="Crash on startup",
                        next="act_startup",
                    ),
                    QuestionOption(
                        id="opt_direct",
                        label="Direct to bisection",
                        next="step_bisect",
                    ),
                ],
            ),
            "act_startup": TroubleshootStep(
                id="act_startup",
                type=TroubleshootNodeType.ACTION,
                tool="verify_deployments",
                next="branch_startup",
            ),
            "branch_startup": TroubleshootStep(
                id="branch_startup",
                type=TroubleshootNodeType.BRANCH,
                default_next="step_bisect",
            ),
            "step_bisect": TroubleshootStep(
                id="step_bisect",
                type=TroubleshootNodeType.BISECTOR,
            ),
        },
    )

    def _sync_bg(task, on_success=None, on_error=None):
        try:
            res = task()
            if on_success:
                on_success(res)
        except Exception as e:
            if on_error:
                on_error(e)
            else:
                raise

    def _immediate_timeout(ms, cb):
        cb()
        return 0

    with (
        patch(
            "dunamodmanager.gui.views.troubleshooting_pane.run_in_background", side_effect=_sync_bg
        ),
        patch(
            "dunamodmanager.gui.views.troubleshooting_pane.GLib.timeout_add",
            side_effect=_immediate_timeout,
        ),
    ):
        pane = TroubleshootingPane(mock_window, mock_mgr)
        pane.config = branching_cfg
        session = TroubleshootingSessionManager()
        session.start_session("testgame", mock_mgr, entry_step="step_symptom")
        pane.session_manager = session
        pane.context = TroubleshootingContext(
            game_id="testgame",
            manager=mock_mgr,
            session=session,
        )

        # 1. Test direct branch
        pane._navigate_to_step("step_symptom")
        pane._navigate_to_step("step_symptom", user_input="opt_direct")
        assert pane.session_manager.get_current_step() == "step_bisect"
        assert isinstance(pane.step_container.get_first_child(), PreBisectionView)
        pane._begin_stage_0_vanilla()
        assert pane.bisector_engine is not None

        # Go back -> must land on step_symptom
        pane._on_back_clicked()
        assert pane.bisector_engine is None
        assert pane.session_manager.get_current_step() == "step_symptom"

        # 2. Test automated action/branch chain
        pane._navigate_to_step("step_symptom", user_input="opt_startup")
        assert pane.session_manager.get_current_step() == "step_bisect"
        assert isinstance(pane.step_container.get_first_child(), PreBisectionView)
        pane._begin_stage_0_vanilla()
        assert pane.bisector_engine is not None
        # Verify intermediate steps (act_startup, branch_startup) were NOT left on navigation stack
        assert pane.session_manager.history_stack == ["step_symptom", "step_bisect"]

        # Go back -> must land directly on step_symptom without being caught in a loop
        pane._on_back_clicked()
        assert pane.bisector_engine is None
        assert pane.session_manager.get_current_step() == "step_symptom"
        assert not pane.btn_back.get_sensitive()

        pane.cleanup()


def test_troubleshooting_pane_auto_restore_on_terminal_resolution(mock_window: MagicMock) -> None:
    """Verify initial mod snapshot is automatically restored on bisection completion."""
    from dunamodmanager.core.troubleshooting.bisector import BisectorStage, BisectorStepInfo
    from dunamodmanager.core.troubleshooting.session import ModSnapshot, ModSnapshotEntry

    mock_mgr = MagicMock()
    mock_mgr.get_local_mods.return_value = [
        {
            "mod_uid": "b6cc3ced-c898-5804-8ee6-4221d2a23247",
            "title": "Mod 1",
            "is_enabled": False,
            "file_name": "m1.zip",
        }
    ]

    pane = TroubleshootingPane(mock_window, mock_mgr)
    session = TroubleshootingSessionManager()
    session.game_id = "testgame"
    session.snapshot = ModSnapshot(
        game_id="testgame",
        mods={
            "b6cc3ced-c898-5804-8ee6-4221d2a23247": ModSnapshotEntry(
                mod_uid="b6cc3ced-c898-5804-8ee6-4221d2a23247",
                title="Mod 1",
                file_name="m1.zip",
                is_enabled=True,
                status="enabled",
                enabled_files=[("Mod 1", "m1.zip")],
            )
        },
    )
    pane.session_manager = session
    pane.context = TroubleshootingContext(
        game_id="testgame",
        manager=mock_mgr,
        session=session,
    )

    def _sync_bg(task, on_success=None, on_error=None):
        try:
            res = task()
            if on_success:
                on_success(res)
        except Exception as e:
            if on_error:
                on_error(e)
            else:
                raise

    from dunamodmanager.core.troubleshooting.session import RestoreResult

    with (
        patch(
            "dunamodmanager.gui.views.troubleshooting_pane.run_in_background",
            side_effect=_sync_bg,
        ),
        patch.object(session, "restore_snapshot", return_value=RestoreResult(1, 0)) as mock_restore,
        patch("dunamodmanager.core.troubleshooting.persistence.save_troubleshooting_session"),
        patch("dunamodmanager.core.troubleshooting.persistence.clear_troubleshooting_session"),
    ):
        terminal_info = BisectorStepInfo(
            stage=BisectorStage.COMPLETE,
            step_number=5,
            total_steps=5,
            is_terminal=True,
            culprit_mod_uid="b6cc3ced-c898-5804-8ee6-4221d2a23247",
            culprit_mod_title="Mod 1",
            resolution_title="Culprit Mod Isolated",
        )
        pane._present_bisector_step(terminal_info)
        mock_restore.assert_called_once_with(
            mock_mgr, engine=None, verify_drift=True, verify_physical=True
        )

    pane.cleanup()


def test_troubleshooting_pane_layout_and_clamp(mock_window: MagicMock) -> None:
    """Verify TroubleshootingPane uses Adw.Clamp with maximum_size=720 for modern layout."""
    mock_mgr = MagicMock()
    pane = TroubleshootingPane(mock_window, mock_mgr)

    assert hasattr(pane, "clamp")
    assert isinstance(pane.clamp, Adw.Clamp)
    assert pane.clamp.get_maximum_size() == 720
    assert pane.clamp.get_child() == pane.step_container
    assert hasattr(pane, "busy_revealer")
    assert pane.busy_revealer.get_reveal_child() is False

    pane.cleanup()


def test_troubleshooting_pane_in_place_busy_state(mock_window: MagicMock) -> None:
    """Verify _set_busy activates in-place notification without switching to loading stack page."""
    mock_mgr = MagicMock()
    pane = TroubleshootingPane(mock_window, mock_mgr)

    # Set busy
    pane._set_busy(True, "Applying mod loadout to game directory...")
    assert pane.busy_revealer.get_reveal_child() is True
    assert pane.busy_label.get_label() == "Applying mod loadout to game directory..."
    assert pane.step_container.get_sensitive() is False
    # Stack must NOT switch to full-page "loading"
    assert pane.stack.get_visible_child_name() != "loading"

    # Clear busy
    pane._set_busy(False)
    assert pane.busy_revealer.get_reveal_child() is False
    assert pane.step_container.get_sensitive() is True

    pane.cleanup()


def test_bisector_step_view_equalized_buttons_and_busy() -> None:
    """Verify BisectorStepView has equalized outcome buttons and in-place apply spinner."""
    step_info = BisectorStepInfo(
        stage=BisectorStage.STAGE_2_BISECTION,
        step_number=1,
        total_steps=5,
        deployed_mod_uids={"b6cc3ced-c898-5804-8ee6-4221d2a23247"},
        deployed_mod_names=["Mod 1"],
        is_deployed=False,
        prompt_title="Testing Loadout",
        prompt_message="Does it crash?",
    )
    on_outcome = MagicMock()
    on_apply = MagicMock()

    view = BisectorStepView(
        step_info=step_info,
        on_outcome=on_outcome,
        on_apply_deployment=on_apply,
    )

    assert hasattr(view, "outcome_group")
    assert isinstance(view.outcome_group, Gtk.SizeGroup)
    assert view.action_spinner.get_visible() is False

    # Set busy
    view.set_busy(True, "Applying...")
    assert view.action_spinner.get_visible() is True
    assert view.btn_action.get_sensitive() is False
    assert view.btn_crash.get_sensitive() is False
    assert view.btn_clean.get_sensitive() is False

    # Clear busy
    view.set_busy(False)
    assert view.action_spinner.get_visible() is False
    assert view.btn_action.get_sensitive() is True


def test_bisector_step_view_outcome_actions() -> None:
    """Verify outcome buttons emit the corresponding bisector result."""
    step_info = BisectorStepInfo(
        stage=BisectorStage.STAGE_2_BISECTION,
        step_number=1,
        total_steps=5,
        deployed_mod_uids={"b6cc3ced-c898-5804-8ee6-4221d2a23247"},
        deployed_mod_names=["Mod 1"],
        is_deployed=True,
        prompt_title="Testing Loadout",
        prompt_message="Does it reproduce?",
    )
    on_outcome = MagicMock()
    view = BisectorStepView(
        step_info=step_info,
        on_outcome=on_outcome,
    )

    assert view.btn_crash.get_label() == "Issue Occurred"
    assert view.btn_clean.get_label() == "Issue Resolved"

    view.btn_crash.emit("clicked")
    on_outcome.assert_called_with(True)

    view.btn_clean.emit("clicked")
    on_outcome.assert_called_with(False)


def test_preflight_gamelogs_parser_redirect_and_in_place_updates() -> None:
    """Verify gamelogs_parser row morphs into redirect link and updates description."""
    checks = [
        {
            "id": "staging_integrity",
            "tool": "verify_deployments",
            "label": "Deployments",
            "status": "pending",
        },
        {
            "id": "gamelogs_parser",
            "tool": "gamelogs_parser",
            "label": "Parse Latest Game Logs",
            "status": "pending",
        },
    ]
    on_continue = MagicMock()
    on_logs = MagicMock()
    on_single = MagicMock()

    view = PreflightStepView(
        checks_results=checks,
        on_continue=on_continue,
        on_open_log_parser=on_logs,
        on_run_single_check=on_single,
        has_run=False,
    )

    # Initially, both are pending; continue button says "Skip to Symptom Selection ->"
    assert view.btn_continue.get_label() == "Skip to Symptom Selection"
    assert "flat" in view.btn_continue.get_css_classes()

    # Click gamelogs_parser when pending -> runs single check
    row_btn = view._row_buttons["gamelogs_parser"]
    btn_child = row_btn.get_child()
    assert isinstance(btn_child, Gtk.Image)
    assert btn_child.get_icon_name() == icons.TROUBLESHOOTER
    row_btn.emit("clicked")
    on_single.assert_called_once_with("gamelogs_parser")
    on_logs.assert_not_called()

    # Now update gamelogs_parser with result
    view.update_check_result(
        {
            "id": "gamelogs_parser",
            "tool": "gamelogs_parser",
            "status": "error",
            "message": "2 critical, 1 error(s), 3 warning(s) found",
            "critical_count": 2,
            "error_count": 1,
            "warning_count": 3,
        }
    )

    # Action button for gamelogs_parser should now have redirect icon
    assert row_btn.get_child() is btn_child
    assert btn_child.get_icon_name() == icons.OPEN_LOGS
    assert row_btn.get_tooltip_text() == translate("ui.troubleshooting.preflight.open_game_logs")

    # Clicking it now invokes on_open_log_parser
    row_btn.emit("clicked")
    on_logs.assert_called_once()

    # Other check is still pending, so still skip button
    assert view.btn_continue.get_label() == "Skip to Symptom Selection"

    # Update second check so all are completed
    view.update_check_result(
        {
            "id": "staging_integrity",
            "tool": "verify_deployments",
            "status": "pass",
            "message": "All verified",
        }
    )

    # Button transitions to "Continue with Diagnosis ->" with suggested-action
    assert view.btn_continue.get_label() == "Continue with Diagnosis"
    assert "suggested-action" in view.btn_continue.get_css_classes()
    assert view.btn_run_all.get_label() == "Re-run All Checks"

    # Update all results in-place
    view.update_all_results(
        [
            {"id": "staging_integrity", "status": "pass", "message": "Re-verified"},
            {
                "id": "gamelogs_parser",
                "tool": "gamelogs_parser",
                "status": "pass",
                "message": "0 critical, 0 error(s), 0 warning(s) found",
            },
        ]
    )
    assert view.btn_continue.get_label() == "Continue with Diagnosis"


def test_bisector_step_view_deployment_gating() -> None:
    """Verify bisector outcome buttons remain disabled until deployment is applied."""
    step_info = BisectorStepInfo(
        stage=BisectorStage.STAGE_2_BISECTION,
        step_number=1,
        total_steps=5,
        deployed_mod_uids={"b6cc3ced-c898-5804-8ee6-4221d2a23247"},
        deployed_mod_names=["Mod 1"],
        is_deployed=False,
        prompt_title="Testing Loadout",
        prompt_message="Does it crash?",
    )
    view = BisectorStepView(
        step_info=step_info,
        on_outcome=MagicMock(),
        on_launch_game=MagicMock(),
        on_apply_deployment=MagicMock(),
    )

    # Outcome reporting must be gated behind deployment application
    assert view.btn_action.get_sensitive() is True
    assert view.btn_crash.get_sensitive() is False
    assert view.btn_clean.get_sensitive() is False


def test_troubleshooting_pane_reset_view_state(mock_window: MagicMock) -> None:
    """Verify reset_view_state cleanly restores all wizard attributes."""
    pane = TroubleshootingPane(mock_window, MagicMock())
    pane.context = MagicMock()
    pane.config = MagicMock()
    pane.active_game_id = "test_game"
    pane.bisector_engine = MagicMock()
    pane.progress_bar.set_active_stage(2)

    pane.reset_state(Gtk.AccessibleState.BUSY)
    assert pane.active_game_id == "test_game"
    assert pane.context is not None

    pane.reset_view_state()

    assert pane.context is None
    assert pane.config is None
    assert pane.active_game_id is None
    assert pane.bisector_engine is None
    assert pane.step_container.get_first_child() is None
    assert pane.stack.get_visible_child_name() == "empty"


def test_navigation_switch_to_troubleshoot() -> None:
    """Verify NavigationController has switch_to_troubleshoot method."""
    from dunamodmanager.gui.controllers.navigation import NavigationController

    mock_win = MagicMock()
    nav = NavigationController(mock_win)
    nav.switch_to_troubleshoot()
    mock_win._on_open_troubleshooting.assert_called_once()


def test_has_saved_troubleshooting_session_only_for_bisection(tmp_path) -> None:
    """Verify has_saved_troubleshooting_session only returns True when bisection was in progress."""
    from unittest.mock import patch

    from dunamodmanager.core.troubleshooting.bisector import BisectorEngine, BisectorStage
    from dunamodmanager.core.troubleshooting.persistence import (
        clear_troubleshooting_session,
        has_saved_troubleshooting_session,
        save_troubleshooting_session,
    )
    from dunamodmanager.core.troubleshooting.session import TroubleshootingSessionManager

    fake_file = tmp_path / "session.json"
    with patch(
        "dunamodmanager.core.troubleshooting.persistence.get_session_file_path",
        return_value=fake_file,
    ):
        # 1. Passive session without bisector -> should NOT report saved session
        session = TroubleshootingSessionManager()
        session.game_id = "test_game"
        session.is_active = True
        save_troubleshooting_session(session, bisector=None)
        assert not has_saved_troubleshooting_session()

        # 2. Bisection in progress -> SHOULD report saved session
        bisector = BisectorEngine(manager=MagicMock())
        bisector.game_id = "test_game"
        bisector.stage = BisectorStage.STAGE_2_BISECTION
        save_troubleshooting_session(session, bisector=bisector)
        assert has_saved_troubleshooting_session()

        # 3. Complete bisection -> should NOT report saved session
        bisector.stage = BisectorStage.COMPLETE
        save_troubleshooting_session(session, bisector=bisector)
        assert not has_saved_troubleshooting_session()

        clear_troubleshooting_session()
        assert not has_saved_troubleshooting_session()


def test_pre_bisection_view_actions() -> None:
    """Verify PreBisectionView displays methodology guide and invokes callbacks."""
    on_start_full = MagicMock()
    on_scope = MagicMock()
    on_skip = MagicMock()

    view = PreBisectionView(
        on_start_full=on_start_full,
        on_configure_scope=on_scope,
        on_skip_to_bisection=on_skip,
        candidate_count=42,
    )

    assert hasattr(view, "btn_start")
    assert hasattr(view, "btn_scope")
    assert hasattr(view, "btn_skip")
    assert hasattr(view, "switch_conflict_check")
    assert view.switch_conflict_check.get_active() is True
    assert "42 enabled mods to test" in view.candidate_info.get_label()

    view._handle_start_full()
    on_start_full.assert_called_once_with(True)

    view._handle_configure_scope()
    on_scope.assert_called_once()

    view._handle_skip()
    on_skip.assert_called_once_with(True)

    # Test toggling off conflict check
    view.switch_conflict_check.set_active(False)
    view._handle_start_full()
    assert on_start_full.call_args[0][0] is False
    view._handle_skip()
    assert on_skip.call_args[0][0] is False

    # Test initialized with initial_conflict_check=False
    view_disabled = PreBisectionView(
        on_start_full=on_start_full,
        on_configure_scope=on_scope,
        on_skip_to_bisection=on_skip,
        candidate_count=10,
        initial_conflict_check=False,
    )
    assert view_disabled.switch_conflict_check.get_active() is False


def test_pre_bisection_view_expandable_scope_preview() -> None:
    """Verify PreBisectionView reorders actions and embeds expandable scope preview."""
    on_start_full = MagicMock()
    on_scope = MagicMock()
    on_skip = MagicMock()

    # Case 1: Empty pinned and excluded
    view_empty = PreBisectionView(
        on_start_full=on_start_full,
        on_configure_scope=on_scope,
        on_skip_to_bisection=on_skip,
        candidate_count=10,
    )
    assert hasattr(view_empty, "scope_expander")
    assert isinstance(view_empty.scope_expander, Adw.ExpanderRow)
    assert "0 Pinned, 0 Excluded" in view_empty.scope_expander.get_title()

    # Case 2: Populated pinned and excluded
    view_populated = PreBisectionView(
        on_start_full=on_start_full,
        on_configure_scope=on_scope,
        on_skip_to_bisection=on_skip,
        candidate_count=8,
        pinned_mods=[("cyber_engine_tweaks", "Test Script Extender")],
        excluded_mods=[("test_script", "TestScript")],
    )
    assert "1 Pinned, 1 Excluded" in view_populated.scope_expander.get_title()


def test_troubleshooting_pane_present_pre_bisection_filtered_candidates(monkeypatch) -> None:
    """Verify _present_pre_bisection calculates candidate count from enabled mods."""
    parent = MagicMock()
    mgr = MagicMock()
    mgr.get_local_mods.return_value = [
        {"mod_uid": "b6cc3ced-c898-5804-8ee6-4221d2a23247", "title": "Mod 1", "is_enabled": True},
        {"mod_uid": "ed7d6a70-d847-574c-b674-4cc3f3077f17", "title": "Mod 2", "is_enabled": True},
        {
            "mod_uid": "7ac2493d-2f22-5051-bc32-1d06676b896e",
            "title": "Mod 3",
            "is_enabled": False,
        },  # disabled -> should not be candidate
        {
            "mod_uid": "a7fd66fb-26f5-5046-ae54-e6d44a71ed26",
            "title": "Pinned Mod",
            "is_enabled": True,
        },
        {
            "mod_uid": "e563c351-971d-540f-9bc6-f9cd5120ed00",
            "title": "Core Engine",
            "is_enabled": True,
        },
    ]
    mgr.get_all_mod_tags.return_value = {
        "a7fd66fb-26f5-5046-ae54-e6d44a71ed26": [{"tag_id": "__dmm_ts_always_include"}],
    }
    dep_svc = MagicMock()
    dep_svc.get_core_mod_uids.return_value = {"e563c351-971d-540f-9bc6-f9cd5120ed00"}
    mgr.dependency_service = dep_svc

    pane = TroubleshootingPane(parent_window=parent, manager=mgr)
    context = TroubleshootingContext(
        game_id="testgame",
        manager=mgr,
    )
    pane.context = context

    monkeypatch.setattr(
        "dunamodmanager.gui.views.troubleshooting_pane.run_in_background", run_in_background_sync
    )
    pane._present_pre_bisection()
    current_view = pane.step_container.get_first_child()
    assert isinstance(current_view, PreBisectionView)
    # Active: m1, m2, pinned_mod, core_engine (4).
    # Pinned: pinned_mod (1). Frameworks are NOT artificially pinned in pre-bisection.
    # Candidates: m1, m2, core_engine (3).
    assert current_view.candidate_count == 3
    assert len(current_view.pinned_mods) == 1
    assert current_view.pinned_mods[0][0] == "a7fd66fb-26f5-5046-ae54-e6d44a71ed26"
    assert len(current_view.excluded_mods) == 0


def test_bisector_step_view_alternating_action_button() -> None:
    """Verify primary action button alters between Apply and Launch based on deployment."""
    step_info = BisectorStepInfo(
        stage=BisectorStage.STAGE_1_FRAMEWORK,
        step_number=2,
        total_steps=12,
        deployed_mod_uids={"mod_1"},
        deployed_mod_names=["Test Script Extender"],
        deployed_mod_entries=[("mod_1", "Test Script Extender")],
        prompt_title="Stage 1: Test Core Engine Frameworks",
        prompt_message="Verify game boots cleanly with core framework hooks.",
        is_deployed=False,
    )
    on_outcome = MagicMock()
    on_launch = MagicMock()
    on_apply = MagicMock()

    view = BisectorStepView(
        step_info=step_info,
        on_outcome=on_outcome,
        on_launch_game=on_launch,
        on_apply_deployment=on_apply,
    )

    # 1. When not deployed: Action button says "Apply Loadout to Game"
    assert view.action_label.get_label() == "Apply Loadout to Game"
    assert "suggested-action" in view.btn_action.get_css_classes()
    assert view.btn_action.get_sensitive() is True
    assert view.btn_crash.get_sensitive() is False
    assert view.btn_clean.get_sensitive() is False

    # Clicking the alternating action button triggers apply
    view._handle_primary_action()
    on_apply.assert_called_once()

    # 2. When deployed: Action button says "Launch Game for Testing"
    deployed_info = BisectorStepInfo(
        stage=BisectorStage.STAGE_1_FRAMEWORK,
        step_number=2,
        total_steps=12,
        deployed_mod_uids={"mod_1"},
        deployed_mod_names=["Test Script Extender"],
        prompt_title="Stage 1: Test Core Engine Frameworks",
        prompt_message="Verify game boots cleanly.",
        is_deployed=True,
    )
    view_deployed = BisectorStepView(
        step_info=deployed_info,
        on_outcome=on_outcome,
        on_launch_game=on_launch,
        on_apply_deployment=on_apply,
    )

    assert view_deployed.action_label.get_label() == "Launch Game for Testing"
    assert view_deployed.btn_action.get_sensitive() is True
    assert view_deployed.btn_crash.get_sensitive() is True
    assert view_deployed.btn_clean.get_sensitive() is True

    # Clicking the alternating action button now triggers launch
    view_deployed._handle_primary_action()
    on_launch.assert_called_once()


def test_bisector_step_view_header_formatting() -> None:
    """Verify header badge renders 'Stage 1' and title strips redundant 'Stage 1:' prefix."""
    step_info = BisectorStepInfo(
        stage=BisectorStage.STAGE_1_FRAMEWORK,
        step_number=2,
        total_steps=12,
        deployed_mod_uids={"mod_core"},
        deployed_mod_names=["TestExtender"],
        deployed_mod_entries=[("mod_core", "TestExtender")],
        prompt_title="Stage 1: Test Core Engine Frameworks",
        prompt_message="Verify frameworks boot without crash.",
        is_deployed=True,
    )

    view = BisectorStepView(
        step_info=step_info,
        on_outcome=MagicMock(),
    )

    # Verify rendered stage badge and stripped prompt title
    labels: list[str] = []

    def _collect_labels(widget: Gtk.Widget) -> None:
        if isinstance(widget, Gtk.Label):
            labels.append(widget.get_text() or widget.get_label() or "")
        child = widget.get_first_child()
        while child:
            _collect_labels(child)
            child = child.get_next_sibling()

    _collect_labels(view)
    assert any("Stage 1" in text for text in labels)
    assert "Step 2 of ~12" in labels
    assert any("Test Core Engine Frameworks" in text for text in labels)
    assert not any("Stage 1: Test Core Engine Frameworks" in text for text in labels)


def test_troubleshooting_pane_start_bisection_shows_pre_bisection(
    mock_window: MagicMock, monkeypatch
) -> None:
    """Verify _start_bisection_flow initially presents PreBisectionView before starting engine."""
    pane = TroubleshootingPane(mock_window, MagicMock())
    pane.context = MagicMock()
    pane.context.game_id = "test_game"
    pane.context.database.get_all_mods.return_value = [
        "b6cc3ced-c898-5804-8ee6-4221d2a23247",
        "ed7d6a70-d847-574c-b674-4cc3f3077f17",
        "7ac2493d-2f22-5051-bc32-1d06676b896e",
    ]

    monkeypatch.setattr(
        "dunamodmanager.gui.views.troubleshooting_pane.run_in_background", run_in_background_sync
    )
    pane._start_bisection_flow()

    current_view = pane.step_container.get_first_child()
    assert isinstance(current_view, PreBisectionView)
    assert "3 enabled mods to test" in current_view.candidate_info.get_label()
    # BisectorEngine must NOT be started or created yet (avoiding false positive session alerts)
    assert pane.bisector_engine is None


def test_troubleshooting_pane_start_bisection_flow_public_conflict_mode(
    mock_window: MagicMock, monkeypatch
) -> None:
    """Verify public start_bisection_flow invokes bisection in conflict mode."""
    pane = TroubleshootingPane(mock_window, MagicMock())
    pane.context = MagicMock()
    pane.context.game_id = "test_game"
    pane.active_game_id = "test_game"
    pane.context.database.get_all_mods.return_value = [
        "b6cc3ced-c898-5804-8ee6-4221d2a23247",
        "ed7d6a70-d847-574c-b674-4cc3f3077f17",
    ]

    monkeypatch.setattr(
        "dunamodmanager.gui.views.troubleshooting_pane.run_in_background", run_in_background_sync
    )
    pane.start_bisection_flow(mode="conflict", game_id="test_game")

    current_view = pane.step_container.get_first_child()
    assert isinstance(current_view, PreBisectionView)
    assert current_view.mode == "conflict"


def test_troubleshooting_pane_uses_configured_bisection_conflict_check(
    mock_window: MagicMock, monkeypatch
) -> None:
    pane = TroubleshootingPane(mock_window, MagicMock())
    pane.context = TroubleshootingContext(game_id="test_game")
    pane.config = TroubleshootConfig(
        steps={
            "isolate_scripts": TroubleshootStep(
                id="isolate_scripts",
                type=TroubleshootNodeType.BISECTOR,
                initial_conflict_check=False,
            )
        }
    )

    monkeypatch.setattr(
        "dunamodmanager.gui.views.troubleshooting_pane.run_in_background", run_in_background_sync
    )
    pane._navigate_to_step("isolate_scripts")

    view = pane.step_container.get_first_child()
    assert isinstance(view, PreBisectionView)
    assert not view.switch_conflict_check.get_active()


def test_troubleshooting_pane_pre_bisection_conflict_check_toggle(
    mock_window: MagicMock,
) -> None:
    """Verify toggling conflict check in pre-bisection propagates to bisector creation."""
    pane = TroubleshootingPane(mock_window, MagicMock())
    pane.context = MagicMock()
    pane.context.game_id = "test_game"
    pane.context.database.get_all_mods.return_value = [
        "b6cc3ced-c898-5804-8ee6-4221d2a23247",
        "ed7d6a70-d847-574c-b674-4cc3f3077f17",
        "7ac2493d-2f22-5051-bc32-1d06676b896e",
    ]
    pane.engine = MagicMock()
    mock_bisector = MagicMock()
    pane.engine.create_bisector.return_value = mock_bisector

    # Initial state is True
    assert pane._initial_conflict_check is True

    def _sync_bg(task, on_success=None, on_error=None):
        try:
            res = task()
            if on_success:
                on_success(res)
        except Exception as e:
            if on_error:
                on_error(e)
            else:
                raise

    with (
        patch(
            "dunamodmanager.gui.views.troubleshooting_pane.run_in_background",
            side_effect=_sync_bg,
        ),
        patch("dunamodmanager.core.troubleshooting.persistence.save_troubleshooting_session"),
    ):
        # Call _begin_stage_0_vanilla with False
        pane._begin_stage_0_vanilla(initial_conflict_check=False)
        assert pane._initial_conflict_check is False

        # Call _on_skip_to_bisection with True
        pane.bisector_engine = None
        pane._on_skip_to_bisection(initial_conflict_check=True)
        assert pane._initial_conflict_check is True
        pane.engine.create_bisector.assert_called_with(pane.context, initial_conflict_check=True)

        # Calling reset_view_state resets back to True
        pane.reset_view_state()
        assert pane._initial_conflict_check is True


def test_troubleshooting_pane_forwards_pending_filter_rules_on_skip(
    mock_window: MagicMock,
) -> None:
    """Verify pending filter_rules and depends_on are passed to create_bisector when skipping."""
    pane = TroubleshootingPane(mock_window, MagicMock())
    pane.context = MagicMock()
    pane.context.game_id = "test_game"
    pane.engine = MagicMock()
    mock_bisector = MagicMock()
    pane.engine.create_bisector.return_value = mock_bisector

    pane._pending_depends_on = ["107"]
    pane._pending_path_patterns = ["bin/x64/plugins/**"]
    pane._pending_filter_rules = {"depends_on": ["107"]}

    pane.bisector_engine = None
    pane._on_skip_to_bisection(initial_conflict_check=False)

    pane.engine.create_bisector.assert_called_with(
        pane.context,
        initial_conflict_check=False,
        depends_on=["107"],
        path_patterns=["bin/x64/plugins/**"],
        filter_rules={"depends_on": ["107"]},
    )


def test_troubleshooting_pane_execute_resolution_action_focuses_mod(
    mock_window: MagicMock,
) -> None:
    """Verify executing resolution action (e.g. disabling culprit mod) focuses mod in library."""
    pane = TroubleshootingPane(mock_window, MagicMock())
    pane.context = MagicMock()
    pane.engine = MagicMock()
    pane.engine.execute_resolution_action.return_value = {
        "success": True,
        "message": "Mod disabled",
    }

    action = ResolutionAction.disable_mod(
        mod_uid="db320353-9df0-5ab0-be79-ddf65979c281", label="Disable Culprit"
    )

    with patch(
        "dunamodmanager.gui.views.troubleshooting_pane.run_in_background",
        side_effect=lambda fn, on_success, on_error: on_success(fn()),
    ):
        pane._execute_resolution_action(action)

    mock_window.select_mod_by_id.assert_called_once_with("db320353-9df0-5ab0-be79-ddf65979c281")


def test_troubleshooting_pane_run_preflights_updates_results_without_skipping(
    mock_window: MagicMock,
) -> None:
    """Verify preflights update in-place via get_first_child and don't skip to diagnostics."""
    pane = TroubleshootingPane(mock_window, MagicMock())
    pane.config = MagicMock()
    pane.config.entry_point = "step_diagnostics"
    pane.context = MagicMock()
    pane.active_game_id = "test_game"
    pane.engine = MagicMock()

    check_results = [{"id": "c1", "status": "pass", "message": "All good"}]
    pane.engine.run_all_preflights.return_value = check_results

    # Put initial PreflightStepView into step_container
    initial_view = PreflightStepView(
        checks_results=[],
        on_continue=MagicMock(),
        on_open_log_parser=MagicMock(),
        on_run_preflights=pane._run_preflights,
        has_run=False,
    )
    pane._present_step_view(initial_view)

    pane._navigate_to_step = MagicMock()

    with patch(
        "dunamodmanager.gui.views.troubleshooting_pane.run_in_background",
        side_effect=lambda fn, on_success, on_error: on_success(fn()),
    ):
        pane._run_preflights()

    # Must NOT have skipped to entry point
    pane._navigate_to_step.assert_not_called()
    current_view = pane.step_container.get_first_child()
    assert isinstance(current_view, PreflightStepView)
    assert current_view.has_run is True


def test_troubleshooting_pane_pre_bisection_and_scoping_suppresses_banner(
    mock_window: MagicMock, monkeypatch
) -> None:
    """Verify sticky banner is hidden during pre-bisection overview and scope configuration."""
    pane = TroubleshootingPane(mock_window, MagicMock())
    pane.context = MagicMock()
    pane.context.game_id = "test_game"
    pane.context.database.get_all_mods.return_value = []
    pane._hide_banner = MagicMock()
    pane._update_banner_status = MagicMock()

    monkeypatch.setattr(
        "dunamodmanager.gui.views.troubleshooting_pane.run_in_background", run_in_background_sync
    )
    pane._present_pre_bisection()
    pane._hide_banner.assert_called()
    pane._update_banner_status.assert_not_called()

    # Test STAGE_SCOPE_CONFIG step presentation suppresses banner
    pane._hide_banner.reset_mock()
    pane._update_banner_status.reset_mock()
    step_info = BisectorStepInfo(
        stage=BisectorStage.STAGE_SCOPE_CONFIG,
        step_number=1,
        total_steps=5,
        prompt_title="Scope Configuration",
        prompt_message="Configure scope",
    )
    pane._present_bisector_step(step_info)
    pane._hide_banner.assert_called()
    pane._update_banner_status.assert_not_called()


def test_troubleshooting_pane_launch_game_delegates_to_launcher(mock_window: MagicMock) -> None:
    """Verify _on_launch_game delegates to parent_window.game_launcher.launch_game."""
    pane = TroubleshootingPane(mock_window, MagicMock())
    pane.active_game_id = "testgame"
    mock_window.game_launcher = MagicMock()

    pane._on_launch_game()
    mock_window.game_launcher.launch_game.assert_called_once_with("testgame")


def test_troubleshooting_pane_launch_game_fallback_to_window_action(mock_window: MagicMock) -> None:
    """Verify _on_launch_game falls back to on_launch_game_clicked when game_launcher is absent."""
    pane = TroubleshootingPane(mock_window, MagicMock())
    pane.active_game_id = "testgame"
    del mock_window.game_launcher
    mock_window.on_launch_game_clicked = MagicMock()

    pane._on_launch_game()
    mock_window.on_launch_game_clicked.assert_called_once()


def test_troubleshooting_pane_terminal_step_preserves_session_until_action(
    mock_window: MagicMock,
) -> None:
    """Verify terminal bisection step retains session until user restores or resolves."""
    pane = TroubleshootingPane(mock_window, MagicMock())
    pane.context = MagicMock()
    pane.context.game_id = "test_game"
    pane.bisector_engine = MagicMock()
    pane.bisector_engine.game_id = "test_game"

    terminal_step = BisectorStepInfo(
        stage=BisectorStage.COMPLETE,
        step_number=5,
        total_steps=5,
        is_terminal=True,
        resolution_title="Multi-Mod Conflict Confirmed",
        resolution_actions=[ResolutionAction.restore_snapshot(label="Restore Initial Mod Loadout")],
    )

    def _sync_bg(task, on_success=None, on_error=None):
        try:
            res = task()
            if on_success:
                on_success(res)
        except Exception as e:
            if on_error:
                on_error(e)
            else:
                raise

    with (
        patch(
            "dunamodmanager.gui.views.troubleshooting_pane.run_in_background",
            side_effect=_sync_bg,
        ),
        patch(
            "dunamodmanager.core.troubleshooting.persistence.clear_troubleshooting_session"
        ) as mock_clear,
        patch(
            "dunamodmanager.core.troubleshooting.persistence.save_troubleshooting_session"
        ) as mock_save,
    ):
        pane._present_bisector_step(terminal_step)
        # Pre-restore checkpoint is saved once, then cleared after 0-error restoration.
        assert mock_save.call_count == 1
        mock_clear.assert_called_once()
        assert pane.bisector_engine is None


def test_troubleshooting_pane_bisector_step_back(
    mock_window: MagicMock,
) -> None:
    """Verify _on_back_clicked rolls back step when can_step_back is True."""
    pane = TroubleshootingPane(mock_window, MagicMock())
    pane.context = MagicMock()
    pane.context.game_id = "test_game"
    pane.bisector_engine = MagicMock()
    pane.bisector_engine.can_step_back.return_value = True

    with patch.object(pane, "_on_bisector_step_back") as mock_step_back:
        pane._on_back_clicked()
        mock_step_back.assert_called_once_with()
    pane.cleanup()


def test_troubleshooting_pane_exit_button_deferred_snapshot(mock_window: MagicMock) -> None:
    """Verify exit button shows Exit initially and Revert & Exit once snapshot is created."""
    mock_mgr = MagicMock()
    mock_mgr.get_local_mods.return_value = [
        {
            "mod_uid": "b6cc3ced-c898-5804-8ee6-4221d2a23247",
            "title": "Mod 1",
            "is_enabled": True,
            "file_name": "m1.zip",
        }
    ]
    pane = TroubleshootingPane(mock_window, mock_mgr)

    # Initial state exits the view directly.
    assert pane.session_manager.snapshot is None
    assert pane.btn_revert.get_tooltip_text() == translate("ui.troubleshooting.header.exit_tooltip")

    # Clicking Exit when no snapshot exits cleanly without calling _revert_and_exit
    with (
        patch.object(pane, "_exit_without_revert") as mock_exit,
        patch.object(pane, "_revert_and_exit") as mock_revert,
    ):
        pane._on_revert_clicked()
        mock_exit.assert_called_once_with()
        mock_revert.assert_not_called()

    # Capture snapshot on session manager
    pane.session_manager.game_id = "test_game"
    pane.session_manager.capture_session_snapshot(mock_mgr)
    pane._update_revert_button()

    # Now button reflects "Revert & Exit" tooltip
    assert pane.session_manager.snapshot is not None
    assert pane.btn_revert.get_tooltip_text() == translate(
        "ui.troubleshooting.header.revert_tooltip"
    )

    # Clicking now calls _revert_and_exit
    with (
        patch.object(pane, "_exit_without_revert") as mock_exit,
        patch.object(pane, "_revert_and_exit") as mock_revert,
    ):
        pane._on_revert_clicked()
        mock_revert.assert_called_once_with()
        mock_exit.assert_not_called()

    pane.cleanup()


def test_troubleshooting_views_use_semantic_styles_and_unescaped_tooltips(
    sample_config: TroubleshootConfig,
) -> None:
    """Verify troubleshooting views use semantic styling and unescaped tooltips."""
    from dunamodmanager.gui.components.troubleshooting.scope_config_step_view import (
        ScopeConfigStepView,
    )

    def _collect_labels(root: Gtk.Widget) -> list[Gtk.Label]:
        labels: list[Gtk.Label] = []
        child = root.get_first_child()
        while child is not None:
            if isinstance(child, Gtk.Label):
                labels.append(child)
            labels.extend(_collect_labels(child))
            child = child.get_next_sibling()
        return labels

    # 1. ScopeConfigStepView candidate stat card uses "card" rather than "accent"
    step_info = BisectorStepInfo(
        stage=BisectorStage.STAGE_2_BISECTION,
        step_number=1,
        total_steps=3,
        deployed_mod_uids={"mod_1"},
        deployed_mod_names=["Mod 1"],
        candidate_pool_size=8,
        prompt_title="Stage 2: Isolation",
        prompt_message="Test description & notes",
        is_deployed=True,
    )
    scope_view = ScopeConfigStepView(
        step_info=step_info,
        on_refine_scope=lambda: None,
        on_proceed_bisection=lambda _chk: None,
    )

    def _walk_widgets(root: Gtk.Widget) -> list[Gtk.Widget]:
        out: list[Gtk.Widget] = [root]
        child = root.get_first_child()
        while child is not None:
            out.extend(_walk_widgets(child))
            child = child.get_next_sibling()
        return out

    scope_widgets = _walk_widgets(scope_view)
    card_widgets = [w for w in scope_widgets if w.has_css_class("card")]
    accent_widgets = [w for w in scope_widgets if w.has_css_class("accent")]
    assert len(card_widgets) >= 3
    assert accent_widgets == []

    # 2. Troubleshooting step views avoid hardcoded <span color='gray'>
    bisector_view = BisectorStepView(step_info=step_info, on_outcome=lambda _c: None)
    pre_view = PreBisectionView(
        on_start_full=lambda _c: None,
        on_configure_scope=lambda: None,
        on_skip_to_bisection=lambda _c: None,
    )
    q_view = QuestionStepView(
        sample_config.steps["step_symptom"], on_option_selected=lambda _o: None
    )
    preflight_view = PreflightStepView(
        checks_results=[
            {
                "id": "tools_check",
                "label": "Tools & 'Plugins'",
                "status": "pending",
                "message": "Waiting",
            }
        ],
        on_continue=lambda: None,
        on_run_single_check=lambda _cid: None,
        has_run=False,
    )

    for view in (bisector_view, pre_view, q_view, preflight_view):
        labels = _collect_labels(view)
        assert labels
        for lbl in labels:
            assert "<span color='gray'>" not in lbl.get_label()

    # 3. PreflightStepView plain-text tooltips do not leak XML entities
    btn = preflight_view._row_buttons["tools_check"]
    initial_tip = btn.get_tooltip_text() or ""
    assert "Tools & 'Plugins'" in initial_tip
    assert "&amp;" not in initial_tip
    assert "&apos;" not in initial_tip

    preflight_view.update_check_result({"id": "tools_check", "status": "pass", "message": "OK"})
    updated_tip = btn.get_tooltip_text() or ""
    assert "Tools & 'Plugins'" in updated_tip
    assert "&amp;" not in updated_tip
    assert "&apos;" not in updated_tip


pytestmark = pytest.mark.usefixtures("test_plugin")


def test_language_refresh_keeps_active_question_and_rejects_late_display(
    mock_window, monkeypatch, tmp_path
):
    from dunamodmanager.core import i18n

    (tmp_path / "en-US.json").write_text('{"question":"Which?"}')
    (tmp_path / "de-DE.json").write_text('{"question":"Welche?"}')
    monkeypatch.setattr(i18n, "_default_manager", i18n.I18nManager(tmp_path))
    pane = TroubleshootingPane(mock_window, MagicMock())
    jobs = []
    monkeypatch.setattr(
        "dunamodmanager.gui.views.troubleshooting_pane.run_in_background",
        lambda task, success, error: jobs.append((task(), success)),
    )
    try:
        pane.config = TroubleshootConfig.from_dict(
            {
                "entry_point": "start",
                "steps": {
                    "start": {"type": "question"},
                    "next": {
                        "type": "question",
                        "title": "i18n:question",
                        "options": [{"id": "answer", "label": "Choice", "next": "start"}],
                    },
                },
            }
        )
        pane.context = TroubleshootingContext("test_game", game_path=tmp_path)
        pane.session_manager.push_step("start")
        pane._navigate_to_step("next")
        pane.refresh_language()
        i18n.set_locale("de-DE")
        pane.refresh_language()
        for result, success in reversed(jobs):
            success(result)
        view = pane.step_container.get_first_child()
        assert isinstance(view, QuestionStepView)
        assert view.step.title == "Welche?"
        assert pane.session_manager.history_stack == ["start", "next"]
        view.on_option_selected("answer")
        assert pane.session_manager.get_current_step() == "start"
    finally:
        pane.cleanup()


@pytest.mark.parametrize("mode", ["single", "all", "error", "diagnostic"])
def test_language_refresh_during_pending_work(mock_window, monkeypatch, mode):
    jobs = []
    monkeypatch.setattr(
        "dunamodmanager.gui.views.troubleshooting_pane.run_in_background",
        lambda task, on_success, on_error: jobs.append((task, on_success, on_error)),
    )
    pane = TroubleshootingPane(mock_window, MagicMock())
    pane.active_game_id = "test_game"
    pane.context = TroubleshootingContext("test_game")
    pane.config = TroubleshootConfig.from_dict(
        {
            "preflight_checks": [{"id": "check", "tool": "verify_deployments", "label": "Check"}],
            "entry_point": "probe",
            "steps": {"probe": {"type": "action", "next": "done"}, "done": {"type": "question"}},
        }
    )
    try:
        if mode == "diagnostic":
            pane._navigate_to_step("probe")
        else:
            pane._show_preflight_prompt()
            if mode == "all":
                pane._run_preflights()
            else:
                pane._run_single_preflight("check", pane.step_container.get_first_child())
        original = pane.step_container.get_first_child()
        _, complete, fail = jobs.pop(0)
        pane.refresh_language()
        refresh, display, _ = jobs.pop(0)
        display(refresh())
        assert pane.step_container.get_first_child() is original
        if mode == "diagnostic":
            from dunamodmanager.core.troubleshooting.models import StepResult

            transitions = []
            monkeypatch.setattr(
                pane, "_schedule_source", lambda fn, cb, **kwargs: transitions.append(cb) or 0
            )
            complete(StepResult.next_step("done"))
            for callback in transitions:
                callback()
            assert pane.session_manager.get_current_step() == "done"
            return
        result = {"id": "check", "status": "pass", "message": "Checked"}
        if mode == "error":
            fail(OSError("offline"))
        else:
            complete([result] if mode == "all" else result)
        for job, success, _ in jobs:
            success(job())
        current = pane.step_container.get_first_child()
        assert current.checks_results[0]["status"] == ("error" if mode == "error" else "pass")
        if mode == "all":
            assert current.has_run
    finally:
        pane.cleanup()
