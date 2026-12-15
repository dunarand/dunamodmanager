"""Walk the bundled framework troubleshooting flow through GTK controls."""

from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import gi
import pytest

from tests.async_helpers import find_widgets, run_in_background_sync

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from dunamodmanager.core.i18n import translate  # noqa: E402
from dunamodmanager.core.models.enums import OverrideStatus  # noqa: E402
from dunamodmanager.core.models.game_logs import (  # noqa: E402
    CrashSignature,
    DiagnosticSessionReport,
)
from dunamodmanager.core.services.batch_mod_service import BatchResult  # noqa: E402
from dunamodmanager.core.services.logging.diagnostic import LogDiagnosticService  # noqa: E402
from dunamodmanager.core.troubleshooting.bisector import BisectorStage  # noqa: E402
from dunamodmanager.core.troubleshooting.context import LinuxEnvironmentService  # noqa: E402
from dunamodmanager.core.troubleshooting.engine import TroubleshootingEngine  # noqa: E402
from dunamodmanager.core.troubleshooting.persistence import (  # noqa: E402
    has_saved_troubleshooting_session,
)
from dunamodmanager.gui.components.troubleshooting.bisector_step_view import (  # noqa: E402
    BisectorStepView,
)
from dunamodmanager.gui.components.troubleshooting.diagnostic_progress_view import (  # noqa: E402
    DiagnosticProgressView,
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
from dunamodmanager.gui.components.troubleshooting.stage_0_triage_view import (  # noqa: E402
    Stage0TriageView,
)
from dunamodmanager.gui.utils.markup import safe_markup_escape  # noqa: E402
from dunamodmanager.gui.views import troubleshooting_pane as pane_module  # noqa: E402


class DiagnosticTimers:
    """Deliver GLib timeouts explicitly without waiting for the UI debounce."""

    def __init__(self) -> None:
        self.callbacks: dict[int, Callable[[], bool]] = {}
        self.next_id = 1

    def add(self, delay: int, callback: Callable[[], bool]) -> int:
        assert delay > 0
        source_id = self.next_id
        self.next_id += 1
        self.callbacks[source_id] = callback
        return source_id

    def remove(self, source_id: int) -> bool:
        return self.callbacks.pop(source_id, None) is not None

    def finish(self) -> None:
        while self.callbacks:
            callback = self.callbacks.pop(min(self.callbacks))
            assert callback() == GLib.SOURCE_REMOVE


@pytest.fixture(scope="module")
def framework_workflow(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    engine = TroubleshootingEngine(user_dir=tmp_path_factory.mktemp("workflow-overrides"))
    base = engine.bundled_dir
    workflows = [
        (base, path.parent.name)
        for path in base.glob("*/troubleshoot.yaml")
        if "redscript_triage" in engine.load_config(path.parent.name).steps
    ]
    (workflow,) = workflows
    return workflow


@pytest.fixture
def wizard(
    framework_workflow: tuple[Path, str], test_plugin, monkeypatch, tmp_path: Path
) -> Iterator[SimpleNamespace]:
    bundle, game_id = framework_workflow
    timers = DiagnosticTimers()
    monkeypatch.setattr(
        pane_module,
        "GLib",
        SimpleNamespace(
            idle_add=GLib.idle_add,
            source_remove=timers.remove,
            timeout_add=timers.add,
            SOURCE_REMOVE=GLib.SOURCE_REMOVE,
        ),
    )
    monkeypatch.setattr(pane_module, "time", SimpleNamespace(monotonic=lambda: 0.0))
    monkeypatch.setattr(pane_module, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(pane_module, "find_proton_prefix", lambda _plugin: None)
    monkeypatch.setattr(pane_module.plugin_registry, "find_plugin", lambda _game_id: test_plugin)
    log_report = DiagnosticSessionReport(game_id=game_id)
    analyze = Mock(return_value=log_report)
    monkeypatch.setattr(LogDiagnosticService, "analyze_session", analyze)
    overrides = Mock(return_value=[])
    monkeypatch.setattr(LinuxEnvironmentService, "evaluate_game_overrides", overrides)
    open_url = Mock()
    monkeypatch.setattr(pane_module, "open_url", open_url)

    nav = Gtk.Stack()
    window = SimpleNamespace(
        stack=nav,
        toast_overlay=Adw.ToastOverlay(),
        _on_open_game_log_parser=lambda: nav.set_visible_child_name("game_logs"),
        open_deployment_health=lambda: nav.set_visible_child_name("deployment_health"),
    )
    manager = Mock(
        spec=["get_local_mods", "get_all_mod_tags", "enable_mods_batch", "disable_mods_batch"]
    )
    manager.get_local_mods.return_value = []
    manager.get_all_mod_tags.return_value = {}
    pane = pane_module.TroubleshootingPane(window, manager)
    pane.engine = TroubleshootingEngine(user_dir=tmp_path, bundled_dir=bundle)
    nav.add_named(pane, "troubleshoot")
    nav.add_named(Gtk.Box(), "game_logs")
    nav.add_named(Gtk.Box(), "deployment_health")
    try:
        pane.load_config(game_id)
        preflight = current_view(pane, PreflightStepView)
        preflight.btn_continue.emit("clicked")
        yield SimpleNamespace(
            pane=pane,
            nav=nav,
            timers=timers,
            analyze=analyze,
            log_report=log_report,
            overrides=overrides,
            open_url=open_url,
        )
    finally:
        pane.cleanup()


def current_view(pane, view_type):
    assert pane.stack.get_visible_child_name() == "step"
    view = pane.step_container.get_first_child()
    assert isinstance(view, view_type), f"Expected {view_type.__name__}, got {view!r}"
    return view


def question(pane, step_id: str) -> QuestionStepView:
    view = current_view(pane, QuestionStepView)
    assert view.step.id == step_id
    texts = {label.get_text() for label in find_widgets(view, Gtk.Label)}
    assert view.step.title in texts
    if view.step.description:
        assert view.step.description in texts
    assert {row.get_title() for row in find_widgets(view, Adw.ActionRow)} == {
        safe_markup_escape(option.label) for option in view.step.options
    }
    return view


def answer(pane, step_id: str, option_id: str) -> None:
    view = question(pane, step_id)
    (option,) = (option for option in view.step.options if option.id == option_id)
    (row,) = (
        row
        for row in find_widgets(view, Adw.ActionRow)
        if row.get_title() == safe_markup_escape(option.label)
    )
    row.activate()


def back(pane) -> None:
    assert pane.btn_back.get_sensitive()
    pane.btn_back.emit("clicked")


def exercise_actions(wizard, view: ResolutionStepView, targets: tuple[str, ...]) -> None:
    assert (
        tuple(action.action_type if action.url else action.target for action in view.actions)
        == targets
    )
    assert view.desc_label.get_text()
    for row, action in zip(view.action_rows, view.actions, strict=True):
        (button,) = find_widgets(row, Gtk.Button)
        assert button.get_sensitive()
        button.emit("clicked")
        if action.url:
            assert action.url.startswith("https://")
            wizard.open_url.assert_called_once_with(action.url)
        else:
            assert wizard.nav.get_visible_child_name() == action.target
            wizard.nav.set_visible_child_name("troubleshoot")


@pytest.mark.parametrize(
    ("answers", "result", "targets"),
    [
        ((("startup_error", "missing_scripts"),), "verify_game", ("open_url",)),
        ((("startup_error", "red4ext_incompatible"),), "red4ext_help", ("game_logs", "open_url")),
        (
            (("startup_error", "redscript_error"), ("redscript_triage", "review_redscript")),
            "redscript_help",
            ("game_logs", "open_url"),
        ),
        (
            (("startup_error", "missing_archives"), ("archive_triage", "baseline_fail")),
            "verify_game",
            ("open_url",),
        ),
        ((("save_test", "new_game_starts"),), "save_specific", ("game_logs", "open_url")),
        (
            (("save_test", "new_game_crashes"), ("save_general", "intermittent")),
            "collect_logs",
            ("game_logs", "open_url"),
        ),
        ((("gameplay_test", "intermittent"),), "collect_logs", ("game_logs", "open_url")),
        ((("mod_symptom", "cet_missing"),), "cet_help", ("game_logs", "open_url")),
        ((("mod_symptom", "redmod_missing"),), "redmod_help", ("open_url",)),
        (
            (("mod_symptom", "content_missing"),),
            "deployment_help",
            ("deployment_health", "open_url"),
        ),
    ],
)
def test_symptom_answers_reach_actionable_guidance(wizard, answers, result, targets) -> None:
    pane = wizard.pane
    starting_question = answers[0][0]
    answer(
        pane,
        "select_symptom",
        {
            "startup_error": "startup",
            "save_test": "load_save",
            "gameplay_test": "gameplay",
            "mod_symptom": "mods_broken",
        }[starting_question],
    )
    for step_id, option_id in answers:
        answer(pane, step_id, option_id)

    view = current_view(pane, ResolutionStepView)
    assert pane.session_manager.get_current_step() == result
    assert view.title_label.get_text() == pane.config.steps[result].title
    exercise_actions(wizard, view, targets)
    for step_id, _ in reversed(answers):
        back(pane)
        question(pane, step_id)
    back(pane)
    question(pane, "select_symptom")
    back(pane)
    current_view(pane, PreflightStepView)


@pytest.mark.parametrize(
    ("entry", "answers", "bisector_step", "scan_conflicts", "mode"),
    [
        (
            "startup",
            (("startup_error", "redscript_error"), ("redscript_triage", "bisect_redscript")),
            "bisect_scripts",
            False,
            "culprit",
        ),
        (
            "startup",
            (("startup_error", "missing_archives"), ("archive_triage", "baseline_pass")),
            "bisect_archives",
            False,
            "culprit",
        ),
        (
            "load_save",
            (("save_test", "new_game_crashes"), ("save_general", "save_bisect")),
            "start_bisection",
            True,
            "culprit",
        ),
        ("gameplay", (("gameplay_test", "reproducible"),), "start_bisection", True, "culprit"),
        ("mods_broken", (("mod_symptom", "mod_glitch"),), "start_bisection", True, "culprit"),
        (
            "mods_broken",
            (("mod_symptom", "mod_interaction"),),
            "start_conflict_bisection",
            False,
            "conflict",
        ),
    ],
)
def test_symptom_answers_enter_matching_bisection(
    wizard, entry, answers, bisector_step, scan_conflicts, mode
) -> None:
    pane = wizard.pane
    setup_loadout(pane.manager)
    answer(pane, "select_symptom", entry)
    for step_id, option_id in answers:
        answer(pane, step_id, option_id)

    view = current_view(pane, PreBisectionView)
    assert pane.session_manager.get_current_step() == bisector_step
    assert view.mode == mode
    assert view.candidate_count == {"bisect_scripts": 2, "bisect_archives": 1}.get(bisector_step, 3)
    if mode == "culprit":
        assert view.switch_conflict_check.get_active() == scan_conflicts
    assert view.btn_start.get_sensitive()
    back(pane)
    question(pane, answers[-1][0])


def setup_loadout(manager) -> set[str]:
    mods = [
        {
            "mod_uid": f"00000000-0000-4000-8000-{index:012d}",
            "title": f"Fixture Mod {index}",
            "file_name": f"fixture_{index}.zip",
            "staged_files": [path],
            "tier": tier,
        }
        for index, (path, tier) in enumerate(
            [
                ("nested/a.reds", "standard"),
                ("nested/b.reds", "standard"),
                ("nested/c.archive", "standard"),
                ("nested/framework.archive", "core_engine"),
            ],
            1,
        )
    ]
    enabled = {mod["mod_uid"] for mod in mods}
    manager.get_local_mods.side_effect = lambda _game: [
        {**mod, "is_enabled": mod["mod_uid"] in enabled} for mod in mods
    ]

    def enable(_game, items, **_kwargs):
        enabled.update(item[0] for item in items)
        return BatchResult(items, [])

    def disable(_game, items, **_kwargs):
        enabled.difference_update(item[0] for item in items)
        return BatchResult(items, [])

    manager.enable_mods_batch.side_effect = enable
    manager.disable_mods_batch.side_effect = disable
    return enabled


@pytest.mark.parametrize("preview_outcome", ["success", "back", "permission_error"])
def test_bisection_preview_waits_for_worker_and_leaves_loadout_alone(
    wizard, monkeypatch, preview_outcome
) -> None:
    pane = wizard.pane
    enabled = setup_loadout(pane.manager)
    original = enabled.copy()
    answer(pane, "select_symptom", "gameplay")
    pane.config.steps["start_bisection"].capture_snapshot = True
    pane.manager.get_local_mods.reset_mock()
    jobs = []
    monkeypatch.setattr(
        pane_module,
        "run_in_background",
        lambda task, on_success=None, on_error=None: jobs.append((task, on_success, on_error)),
    )

    answer(pane, "gameplay_test", "reproducible")

    pane.manager.get_local_mods.assert_not_called()
    assert pane.stack.get_visible_child_name() == "loading"
    assert pane.session_manager.snapshot is None
    (job,) = jobs
    if preview_outcome == "back":
        back(pane)
        question(pane, "gameplay_test")
        answer(pane, "gameplay_test", "reproducible")
        run_in_background_sync(*job)
        assert pane.stack.get_visible_child_name() == "loading"
        job = jobs[1]
    elif preview_outcome == "permission_error":
        pane.manager.get_local_mods.side_effect = PermissionError("fixture scan denied")
    run_in_background_sync(*job)

    preview = current_view(pane, PreBisectionView)
    assert preview.candidate_count == (0 if preview_outcome == "permission_error" else 3)
    assert preview.btn_start.get_sensitive()
    assert pane.session_manager.snapshot is None
    assert enabled == original


@pytest.mark.parametrize("restore_succeeds", [True, False])
def test_bisection_deploy_failure_allows_retry_and_gates_followup(
    wizard, monkeypatch, restore_succeeds
) -> None:
    pane = wizard.pane
    enabled = setup_loadout(pane.manager)
    original = enabled.copy()
    answer(pane, "select_symptom", "gameplay")
    answer(pane, "gameplay_test", "reproducible")
    current_view(pane, PreBisectionView).btn_start.emit("clicked")

    baseline = current_view(pane, BisectorStepView)
    assert baseline.step_info.stage == BisectorStage.STAGE_0_VANILLA
    assert not baseline.btn_crash.get_sensitive()
    disable = pane.manager.disable_mods_batch
    apply = disable.side_effect
    disable.side_effect = PermissionError("fixture deployment denied")
    baseline.btn_action.emit("clicked")

    failed = current_view(pane, BisectorStepView)
    assert enabled == original
    assert not failed.btn_crash.get_sensitive()
    assert failed.btn_action.get_sensitive()
    disable.side_effect = apply
    failed.btn_action.emit("clicked")

    applied = current_view(pane, BisectorStepView)
    assert not enabled
    assert applied.btn_crash.get_sensitive()
    applied.btn_crash.emit("clicked")
    triage = current_view(pane, Stage0TriageView)
    (new_game_crashes,) = (
        button
        for button in find_widgets(triage, Gtk.Button)
        if button.get_label() == translate("ui.troubleshooting.stage_0.new_game_crashed")
    )
    assert new_game_crashes.get_sensitive()
    if not restore_succeeds:
        monkeypatch.setattr(
            pane_module,
            "_restore_checkpoint",
            lambda *_: pane_module.RestoreResult(0, 1, [("fixture", "Permission denied")]),
        )
    new_game_crashes.emit("clicked")

    resolution = current_view(pane, ResolutionStepView)
    assert resolution.desc_label.get_text() == pane._current_step_info.resolution_description
    proceed = [
        button
        for button in find_widgets(resolution, Gtk.Button)
        if button.get_label() == translate("ui.troubleshooting.diagnostics.proceed_button")
    ]
    if restore_succeeds:
        assert enabled == original
        assert not has_saved_troubleshooting_session(wizard.log_report.game_id)
        (next_step,) = proceed
        next_step.emit("clicked")
        followup = current_view(pane, ResolutionStepView)
        assert [action.target for action in followup.actions] == ["game_logs", None]
        exercise_actions(wizard, followup, ("game_logs", "open_url"))
        back(pane)
        assert current_view(pane, ResolutionStepView).title_label.get_text() == (
            resolution.title_label.get_text()
        )
        assert pane.bisector_engine is None
    else:
        assert not proceed
        assert has_saved_troubleshooting_session(wizard.log_report.game_id)
        assert pane.session_manager.snapshot is not None


@pytest.mark.parametrize(
    ("signature", "outcome"),
    [
        ("REDscript Compilation Failure", "redscript_triage"),
        ("Cyber Engine Tweaks Initialization Error", "cet_help"),
        ("Access Violation (0xC0000005)", "startup_baseline"),
        (None, "startup_baseline"),
    ],
)
def test_startup_log_signatures_route_to_guidance(wizard, signature, outcome) -> None:
    if signature:
        wizard.log_report.crash_signature = CrashSignature(signature, "synthetic match", "test.log")
    answer(wizard.pane, "select_symptom", "startup")
    answer(wizard.pane, "startup_error", "startup_other")
    current_view(wizard.pane, DiagnosticProgressView)
    wizard.timers.finish()

    wizard.analyze.assert_called_once_with(
        game_name=wizard.log_report.game_id,
        force_refresh=True,
    )
    if outcome == "cet_help":
        view = current_view(wizard.pane, ResolutionStepView)
        assert wizard.pane.session_manager.get_current_step() == outcome
        exercise_actions(wizard, view, ("game_logs", "open_url"))
    else:
        question(wizard.pane, outcome)
    if outcome == "startup_baseline":
        wizard.overrides.assert_called_once_with()
    else:
        wizard.overrides.assert_not_called()

    back(wizard.pane)
    question(wizard.pane, "startup_error")


@pytest.mark.parametrize("fail_at", ["logs", "engine", "proton"])
def test_startup_diagnostic_failure_falls_back_to_baseline(wizard, monkeypatch, fail_at) -> None:
    pane = wizard.pane
    if fail_at == "logs":
        wizard.analyze.side_effect = PermissionError("fixture log is unreadable")
    elif fail_at == "engine":
        execute = pane.engine.execute_step

        def execute_with_failed_scan(config, step_id, context, **kwargs):
            if step_id == "analyze_startup_logs":
                raise RuntimeError("fixture worker failed")
            return execute(config, step_id, context, **kwargs)

        wizard.log_report.crash_signature = CrashSignature(
            "REDscript Compilation Failure", "preceding fixture match", "test.log"
        )
        answer(pane, "select_symptom", "startup")
        answer(pane, "startup_error", "startup_other")
        wizard.timers.finish()
        question(pane, "redscript_triage")
        back(pane)
        back(pane)
        monkeypatch.setattr(pane.engine, "execute_step", execute_with_failed_scan)
    else:
        wizard.overrides.side_effect = PermissionError("fixture prefix is unreadable")
    answer(pane, "select_symptom", "startup")
    answer(pane, "startup_error", "startup_other")
    wizard.timers.finish()

    question(pane, "startup_baseline")
    wizard.overrides.assert_called_once_with()
    answer(pane, "startup_baseline", "baseline_fail")
    view = current_view(pane, ResolutionStepView)
    assert pane.session_manager.get_current_step() == "clean_launch"
    exercise_actions(wizard, view, ("game_logs", "open_url"))
    back(pane)
    answer(pane, "startup_baseline", "baseline_pass")
    current_view(pane, PreBisectionView)


@pytest.mark.parametrize("loader_id", ["cet", "red4ext"])
def test_missing_active_proton_override_reaches_loader_guidance(wizard, loader_id) -> None:
    pane = wizard.pane
    wizard.overrides.return_value = [
        SimpleNamespace(
            rule=SimpleNamespace(
                id=loader_id, name="Fixture loader", override_type="native,builtin"
            ),
            target_dll="testproxy",
            status=OverrideStatus.MISSING,
        ),
        SimpleNamespace(
            rule=SimpleNamespace(id="unrelated", name="Unrelated loader"),
            status=OverrideStatus.MISSING,
        ),
    ]
    answer(pane, "select_symptom", "startup")
    answer(pane, "startup_error", "startup_other")
    wizard.timers.finish()

    view = current_view(pane, ResolutionStepView)
    assert view.title_label.get_text()
    assert "testproxy=native,builtin" in view.desc_label.get_text()
    assert "Unrelated loader" not in view.desc_label.get_text()
    exercise_actions(wizard, view, ("game_logs", "open_url"))
    back(pane)
    question(pane, "startup_error")


@pytest.mark.parametrize("cancel_with", ["cancel", "back"])
def test_cancel_startup_analysis_returns_to_same_question_and_discards_delayed_result(
    wizard, cancel_with
) -> None:
    pane = wizard.pane
    answer(pane, "select_symptom", "startup")
    answer(pane, "startup_error", "startup_other")
    progress = current_view(pane, DiagnosticProgressView)
    assert wizard.timers.callbacks
    if cancel_with == "cancel":
        progress.btn_cancel.emit("clicked")
    else:
        back(pane)

    question(pane, "startup_error")
    assert not wizard.timers.callbacks
    wizard.timers.finish()
    question(pane, "startup_error")
    wizard.overrides.assert_not_called()
    answer(pane, "startup_error", "missing_scripts")
    current_view(pane, ResolutionStepView)


def test_late_cancelled_scan_cannot_change_a_new_scan(wizard, monkeypatch) -> None:
    pane = wizard.pane
    answer(pane, "select_symptom", "startup")
    pending_tasks = []

    def defer(task, **callbacks):
        pending_tasks.append((task, callbacks))

    with monkeypatch.context() as patch:
        patch.setattr(pane_module, "run_in_background", defer)
        answer(pane, "startup_error", "startup_other")
        current_view(pane, DiagnosticProgressView).btn_cancel.emit("clicked")
    question(pane, "startup_error")

    answer(pane, "startup_error", "startup_other")
    wizard.log_report.crash_signature = CrashSignature(
        "REDscript Compilation Failure", "late fixture match", "test.log"
    )
    ((task, callbacks),) = pending_tasks
    run_in_background_sync(task, **callbacks)
    wizard.timers.finish()

    question(pane, "startup_baseline")
    assert wizard.analyze.call_count == 2
    wizard.overrides.assert_called_once_with()
