"""Behavioral GUI tests for FrameworkOnboardingCard and OverrideDetailDialog."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from gi.repository import Gtk

from dunamodmanager.core.config import config
from dunamodmanager.core.models.enums import ModStatus, OverrideStatus, ProtonPrefixState
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import FrameworkOnboardingConfig, ProxyOverrideRule
from dunamodmanager.core.services.batch_mod_service import BatchResult
from dunamodmanager.core.services.proton.environment import (
    OverrideEvaluationResult,
    ProtonEnvironmentService,
)
from dunamodmanager.gui.components.framework_onboarding_card import (
    FrameworkOnboardingCard,
)
from dunamodmanager.gui.dialogs.override_detail_dialog import OverrideDetailDialog
from dunamodmanager.gui.main_window import MainWindow
from tests.async_helpers import run_in_background_sync


@pytest.fixture
def onboarding_plugin(test_plugin):
    test_plugin.framework_onboarding = FrameworkOnboardingConfig(
        enabled=True,
        rule_id="test_framework",
        title="Test Framework Setup",
    )
    return test_plugin


@pytest.fixture
def onboarding_service(monkeypatch, onboarding_plugin):
    monkeypatch.setattr(
        "dunamodmanager.gui.components.framework_onboarding_card.run_in_background",
        run_in_background_sync,
    )
    service = MagicMock(spec=ProtonEnvironmentService)
    service.detect_installed_binary_platform.return_value = "windows"
    service.is_proton_environment_applicable.return_value = True
    return service


def _make_evaluation(
    *,
    status: OverrideStatus = OverrideStatus.MISSING,
    prefix_state: ProtonPrefixState = ProtonPrefixState.READY,
    all_probes_present: bool = False,
    prefix_path: Path | None = None,
) -> OverrideEvaluationResult:
    rule = ProxyOverrideRule(
        id="test_framework",
        name="TestFramework",
        target_dll="dinput8",
        override_type="native,builtin",
        probe_patterns=["dinput8.dll", "framework/core.dll"],
        url="https://example.invalid/framework",
        nexus_mod_ids=["101"],
    )
    return OverrideEvaluationResult(
        rule=rule,
        status=status,
        prefix_state=prefix_state,
        prefix_path=prefix_path,
        matched_files=["dinput8.dll", "framework/core.dll"] if all_probes_present else [],
        all_probes_present=all_probes_present,
        prefix_override_value=(
            "native,builtin"
            if status in (OverrideStatus.SATISFIED_PREFIX, OverrideStatus.SATISFIED_BOTH)
            else None
        ),
        steam_override_value=(
            "n,b"
            if status in (OverrideStatus.SATISFIED_STEAM, OverrideStatus.SATISFIED_BOTH)
            else None
        ),
        merged_launch_options='WINEDLLOVERRIDES="dinput8=n,b" %command%',
    )


def test_onboarding_card_uninitialized_prefix_disables_apply(
    tmp_path: Path,
    onboarding_service,
) -> None:
    """When user.reg is uninitialized, Apply to Proton Prefix is disabled with guidance."""
    card = FrameworkOnboardingCard(proton_service=onboarding_service)
    onboarding_service.evaluate_framework_onboarding.return_value = _make_evaluation(
        status=OverrideStatus.MISSING,
        prefix_state=ProtonPrefixState.UNINITIALIZED,
        all_probes_present=False,
        prefix_path=tmp_path / "compatdata" / "999999" / "pfx",
    )

    card.refresh_for_game("test_game")

    assert card.get_visible() is True
    assert card.btn_apply_prefix is not None
    assert card.btn_apply_prefix.get_sensitive() is False
    assert card.dll_override_row is not None
    assert isinstance(card.dll_override_row.get_parent(), Gtk.ListBox)
    assert card.core_files_row is not None
    assert isinstance(card.core_files_row.get_parent(), Gtk.ListBox)
    subtitle = card.dll_override_row.get_subtitle() or ""
    assert "Steam" in subtitle


def test_onboarding_card_ready_prefix_applies_override_and_dismisses(
    tmp_path: Path,
    onboarding_plugin,
    onboarding_service,
) -> None:
    """Ready prefix enables Apply; clicking it calls apply_prefix_override and shows toast."""
    onboarding_service.apply_prefix_override.return_value = True

    toasts: list[str] = []
    card = FrameworkOnboardingCard(
        proton_service=onboarding_service,
        on_toast=toasts.append,
    )
    pfx_dir = tmp_path / "compatdata" / "999999" / "pfx"
    onboarding_service.evaluate_framework_onboarding.return_value = _make_evaluation(
        status=OverrideStatus.MISSING,
        prefix_state=ProtonPrefixState.READY,
        all_probes_present=True,
        prefix_path=pfx_dir,
    )

    card.refresh_for_game("test_game")
    assert card.btn_apply_prefix is not None
    assert card.btn_apply_prefix.get_sensitive() is True

    card.btn_apply_prefix.emit("clicked")
    onboarding_service.apply_prefix_override.assert_called_once_with(
        onboarding_plugin,
        "dinput8",
        "native,builtin",
        prefix_dir=pfx_dir,
    )
    assert len(toasts) == 1
    assert "dinput8" in toasts[0]

    # Dismissing hides the card and persists dismissal to the plugin overlay
    card.btn_dismiss.emit("clicked")
    assert card.get_visible() is False
    onboarding_service.dismiss_framework_onboarding.assert_called_once_with("test_game", True)


def test_onboarding_card_hides_when_fully_satisfied(onboarding_service) -> None:
    """When both core files and Proton override are configured, the onboarding card auto-hides."""
    card = FrameworkOnboardingCard(proton_service=onboarding_service)
    onboarding_service.evaluate_framework_onboarding.return_value = _make_evaluation()
    card.refresh_for_game("test_game")
    assert card.get_visible() is True

    onboarding_service.evaluate_framework_onboarding.return_value = _make_evaluation(
        status=OverrideStatus.SATISFIED_PREFIX,
        prefix_state=ProtonPrefixState.READY,
        all_probes_present=True,
    )

    card.refresh_for_game("test_game")
    assert card.get_visible() is False


def test_onboarding_card_enable_local_framework_mod(onboarding_service) -> None:
    """When a disabled framework mod is in the library, the card can enable it directly."""
    enabled_requests: list[tuple[str, str]] = []
    card = FrameworkOnboardingCard(
        proton_service=onboarding_service,
        has_disabled_framework_mod=lambda game_id, ev: game_id == "test_game",
        on_enable_mod=lambda game_id, ev: enabled_requests.append((game_id, ev.rule.id)) or True,
    )
    onboarding_service.evaluate_framework_onboarding.return_value = _make_evaluation(
        status=OverrideStatus.MISSING,
        prefix_state=ProtonPrefixState.READY,
        all_probes_present=False,
    )

    card.refresh_for_game("test_game")
    assert card.btn_core_action is not None
    assert card.btn_core_action.get_sensitive() is True

    card.btn_core_action.emit("clicked")
    assert enabled_requests == [("test_game", "test_framework")]


def test_onboarding_enable_stages_and_checks_downloaded_framework(
    monkeypatch, onboarding_service, test_plugin
) -> None:
    monkeypatch.setattr(
        "dunamodmanager.gui.utils.async_helpers.run_in_background", run_in_background_sync
    )
    game_id = test_plugin.game_id
    ev = _make_evaluation()
    onboarding_service.evaluate_framework_onboarding.return_value = ev
    mod_uid = "03ffdce4-013c-5f50-8dec-2c5d99c109f8"
    archive = "framework.zip"
    manager = MagicMock()
    manager.nexus_fetch_queue = None
    manager.get_known_games.return_value = [game_id]
    manager.get_local_mods.return_value = [
        {
            "mod_uid": mod_uid,
            "source": "nexus",
            "provider_mod_id": ev.rule.nexus_mod_ids[0],
            "title": ev.rule.name,
            "active_file_name": archive,
            "files": [{"file_name": archive, "status": ModStatus.DOWNLOADED}],
        }
    ]
    manager.stage_mods_batch.side_effect = lambda _game_id, items, **_: BatchResult(items, [])
    manager.get_mod_issues.return_value = {"has_deployable_files": False}
    manager.discover_candidate_tools_for_mod.return_value = []
    manager.enable_mods_batch.return_value = BatchResult([], [])
    warning = MagicMock()
    monkeypatch.setattr(
        "dunamodmanager.gui.main_window.ModManager",
        lambda *, defer_nexus_download_info=False: manager,
    )
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.mod_actions.lifecycle.Adw.AlertDialog.new",
        lambda *_: warning,
    )

    window = MainWindow()
    window.refresh_mods()
    item = window.get_mod_item_by_id(mod_uid)
    assert item is not None and item.active_status == ModStatus.DOWNLOADED
    card = window.framework_onboarding_card
    card.proton_service = onboarding_service
    card.refresh_for_game(game_id)
    assert card.btn_core_action is not None and card.btn_core_action.get_sensitive()

    with monkeypatch.context() as stale_card:
        stale_card.setattr(config.state, "active_game_id", "other_game")
        card.btn_core_action.emit("clicked")
    manager.stage_mods_batch.assert_not_called()
    manager.enable_mods_batch.assert_not_called()

    card.btn_core_action.emit("clicked")

    assert item.active_status == ModStatus.STAGED
    manager.get_mod_issues.assert_called_once_with(game_id, mod_uid, ev.rule.name)
    warning.present.assert_called_once_with(window)
    manager.enable_mods_batch.assert_not_called()


def test_override_detail_dialog_states_and_actions(
    monkeypatch,
    tmp_path: Path,
) -> None:
    """OverrideDetailDialog reflects prefix states and executes apply and ignore actions."""
    monkeypatch.setattr(
        "dunamodmanager.gui.dialogs.override_detail_dialog.run_in_background",
        lambda task, on_success=None, on_error=None: on_success(task()) if on_success else task(),
    )

    fake_plugin = MagicMock(spec=BaseGamePlugin)
    fake_plugin.game_id = "test_game"
    monkeypatch.setattr(
        "dunamodmanager.gui.dialogs.override_detail_dialog.plugin_registry.find_plugin",
        lambda gid: fake_plugin if gid == "test_game" else None,
    )

    pfx_dir = tmp_path / "compatdata" / "999999" / "pfx"
    uninit_eval = _make_evaluation(
        status=OverrideStatus.MISSING,
        prefix_state=ProtonPrefixState.UNINITIALIZED,
        prefix_path=pfx_dir,
    )
    configured_eval = _make_evaluation(
        status=OverrideStatus.SATISFIED_PREFIX,
        prefix_state=ProtonPrefixState.READY,
        prefix_path=pfx_dir,
    )

    mock_service = MagicMock(spec=ProtonEnvironmentService)
    mock_service.apply_prefix_override.return_value = True
    mock_service.evaluate_game_overrides.return_value = [configured_eval]

    parent = Gtk.Window()
    changed_calls: list[bool] = []
    dialog = OverrideDetailDialog(
        parent=parent,
        game_id="test_game",
        evaluation=uninit_eval,
        proton_service=mock_service,
        on_changed=lambda: changed_calls.append(True),
        show_ignore_button=True,
    )
    try:
        # Uninitialized state disables Apply button and shows warning banner
        assert dialog.btn_apply_prefix.get_sensitive() is False
        assert dialog.prefix_warning_label.get_visible() is True
        assert dialog.launch_options_entry.get_text() == 'WINEDLLOVERRIDES="dinput8=n,b" %command%'

        # Transition to READY state with missing override
        ready_eval = _make_evaluation(
            status=OverrideStatus.MISSING,
            prefix_state=ProtonPrefixState.READY,
            prefix_path=pfx_dir,
        )
        dialog.evaluation = ready_eval
        dialog._refresh_state_widgets()
        assert dialog.btn_apply_prefix.get_sensitive() is True
        assert dialog.prefix_warning_label.get_visible() is False

        # Clicking Apply updates the evaluation to SATISFIED_PREFIX and triggers on_changed
        dialog.btn_apply_prefix.emit("clicked")
        mock_service.apply_prefix_override.assert_called_once_with(
            fake_plugin,
            "dinput8",
            "native,builtin",
            prefix_dir=pfx_dir,
        )
        assert dialog.evaluation.status == OverrideStatus.SATISFIED_PREFIX
        assert dialog.btn_apply_prefix.get_sensitive() is False
        assert len(changed_calls) == 1

        # Clicking Ignore persists the ignore setting and triggers on_changed
        dialog.btn_ignore.emit("clicked")
        mock_service.ignore_dll_override.assert_called_once_with("test_game", "dinput8", True)
        assert len(changed_calls) == 2

        # Escape key closes the detail dialog
        from unittest.mock import patch

        from gi.repository import Gdk

        with patch.object(dialog, "close") as mock_close:
            controllers = dialog.observe_controllers()
            handled = False
            for idx in range(controllers.get_n_items()):
                ctrl = controllers.get_item(idx)
                if isinstance(ctrl, Gtk.EventControllerKey):
                    if ctrl.emit("key-pressed", Gdk.KEY_Escape, 0, Gdk.ModifierType(0)):
                        handled = True
                        break
            assert handled is True
            mock_close.assert_called_once()
    finally:
        dialog.destroy()
        parent.destroy()


def test_onboarding_card_refresh_renders_after_dispatch_and_hides_on_error(
    monkeypatch,
    onboarding_plugin,
    onboarding_service,
) -> None:
    """A refresh renders the worker result and hides the card if evaluation fails."""
    dispatch = MagicMock()
    monkeypatch.setattr(
        "dunamodmanager.gui.components.framework_onboarding_card.run_in_background",
        dispatch,
    )

    ev = _make_evaluation(
        status=OverrideStatus.MISSING,
        prefix_state=ProtonPrefixState.READY,
        all_probes_present=False,
    )

    onboarding_service.evaluate_framework_onboarding.return_value = ev
    card = FrameworkOnboardingCard(proton_service=onboarding_service)
    card.refresh_for_game("test_game")
    onboarding_service.evaluate_framework_onboarding.assert_not_called()
    assert card.dll_override_row is None
    run_in_background_sync(*dispatch.call_args.args)
    onboarding_service.evaluate_framework_onboarding.assert_called_once_with(onboarding_plugin)
    assert card.get_visible() is True
    assert card.dll_override_row is not None

    onboarding_service.evaluate_framework_onboarding.side_effect = OSError("prefix unavailable")
    card.refresh_for_game("test_game")
    assert card.get_visible() is True
    run_in_background_sync(*dispatch.call_args.args)
    assert card.get_visible() is False


def test_onboarding_card_linux_native_start_game_test_framework_row(onboarding_service) -> None:
    """Native framework launch evaluation renders an actionable onboarding row."""
    rule = ProxyOverrideRule(
        id="test_framework",
        name="Test Framework",
        target_dll="winhttp",
        override_type="native,builtin",
        probe_patterns=["start_game_test_framework.sh", "Test Framework/core/Test Framework.dll"],
    )
    ev = OverrideEvaluationResult(
        rule=rule,
        status=OverrideStatus.MISSING,
        prefix_state=ProtonPrefixState.NOT_APPLICABLE,
        prefix_path=None,
        matched_files=["start_game_test_framework.sh"],
        all_probes_present=False,
        merged_launch_options="./start_game_test_framework.sh %command%",
        is_linux_native=True,
        linux_loader_executable=True,
        linux_wrapper_name="start_game_test_framework.sh",
    )

    onboarding_service.detect_installed_binary_platform.return_value = "linux"
    onboarding_service.evaluate_framework_onboarding.return_value = ev
    card = FrameworkOnboardingCard(proton_service=onboarding_service)
    card.refresh_for_game("test_game")

    assert card.dll_override_row is not None
    assert "start_game_test_framework.sh" in card.dll_override_row.get_title()
    assert "./start_game_test_framework.sh %command%" in card.dll_override_row.get_subtitle()


def test_pending_apply_is_ignored_after_game_change_or_destruction(monkeypatch):
    callbacks = []
    monkeypatch.setattr(
        "dunamodmanager.gui.components.framework_onboarding_card.run_in_background",
        lambda task, on_success, on_error: callbacks.append((on_success, on_error)),
    )
    toasts = []
    card = FrameworkOnboardingCard(proton_service=MagicMock(), on_toast=toasts.append)
    card.game_id = "test_game"
    card._on_apply_prefix_clicked(Gtk.Button(), _make_evaluation())
    card.game_id = "other_game"
    callbacks.pop()[0](True)
    assert not toasts
    card.game_id = "test_game"
    card._on_apply_prefix_clicked(Gtk.Button(), _make_evaluation())
    card._on_destroy()
    callbacks.pop()[0](True)
    assert not toasts


def test_onboarding_card_recheck_button_refreshes_and_pending_wrapper_disables_copy(
    onboarding_service,
) -> None:
    """Clicking Re-check re-evaluates onboarding, and missing Linux wrapper disables Copy."""
    rule = ProxyOverrideRule(
        id="test_framework",
        name="Test Framework",
        target_dll="winhttp",
        override_type="native,builtin",
        probe_patterns=["winhttp.dll", "Test Framework/core/Test Framework.dll"],
    )
    pending_ev = OverrideEvaluationResult(
        rule=rule,
        status=OverrideStatus.MISSING,
        prefix_state=ProtonPrefixState.NOT_APPLICABLE,
        prefix_path=None,
        matched_files=[],
        all_probes_present=False,
        merged_launch_options="",
        is_linux_native=True,
        linux_loader_executable=True,
        linux_wrapper_name="",
    )

    onboarding_service.detect_installed_binary_platform.return_value = "linux"
    onboarding_service.evaluate_framework_onboarding.side_effect = [
        pending_ev,
        replace(
            pending_ev,
            linux_wrapper_name="start_game.sh",
            merged_launch_options="./start_game.sh %command%",
        ),
    ]
    card = FrameworkOnboardingCard(proton_service=onboarding_service)
    card.refresh_for_game("test_game")

    assert card.btn_copy_steam_option is not None
    assert card.btn_copy_steam_option.get_sensitive() is False
    description = card.preferences_group.get_description() or ""
    assert "Proton" not in description

    card.btn_recheck.emit("clicked")
    assert onboarding_service.evaluate_framework_onboarding.call_count == 2
    assert card.btn_copy_steam_option is not None
    assert card.btn_copy_steam_option.get_sensitive() is True


@pytest.mark.parametrize("dpi", [96 * 1024, 144 * 1024])
@pytest.mark.parametrize(
    "state", ["ready", "busy", "uninitialized", "installed", "disabled", "linux", "linux_pending"]
)
def test_real_card_actions_survive_resize_and_failure(
    onboarding_service,
    monkeypatch,
    dpi,
    state,
):
    """Mapped actions remain reachable and keep their domain behavior across resize."""
    from tests.async_helpers import wait_until

    settings = Gtk.Settings.get_default()
    original = settings.get_property("gtk-xft-dpi")
    settings.set_property("gtk-xft-dpi", dpi)
    ev = _make_evaluation(
        prefix_state={
            "busy": ProtonPrefixState.BUSY,
            "uninitialized": ProtonPrefixState.UNINITIALIZED,
        }.get(state, ProtonPrefixState.READY),
        all_probes_present=state == "installed",
    )
    if state.startswith("linux"):
        ev = replace(
            ev,
            is_linux_native=True,
            linux_wrapper_name="start_test.sh" if state == "linux" else "",
            linux_loader_executable=False,
        )
    onboarding_service.evaluate_framework_onboarding.return_value = ev
    onboarding_service.apply_prefix_override.side_effect = PermissionError("synthetic denied")
    toasts = []
    enabled = []
    card = FrameworkOnboardingCard(
        proton_service=onboarding_service,
        on_toast=toasts.append,
        has_disabled_framework_mod=lambda *_: state == "disabled",
        on_enable_mod=lambda *args: enabled.append(args) or True,
    )
    win = Gtk.Window()
    scroll = Gtk.ScrolledWindow()
    scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
    scroll.set_child(card)
    win.set_child(scroll)
    try:
        card.refresh_for_game("test_game")
        win.set_default_size(540, 700)
        Gtk.Widget.set_visible(win, True)
        button = card.btn_copy_steam_option
        row = card.dll_override_row
        assert button is not None and row is not None
        wait_until(lambda: button.get_mapped() and button.get_width() > 0)

        def below_text():
            ok, bounds = button.compute_bounds(row)
            return ok and bounds.get_y() >= row.get_height()

        wait_until(below_text)
        assert scroll.get_hadjustment().get_upper() <= scroll.get_hadjustment().get_page_size()
        if button.get_sensitive():
            button.grab_focus()
        win.set_default_size(1200, 700)
        wait_until(lambda: win.get_width() >= 1100)
        if dpi > 96 * 1024:
            # The 1280px headless display cannot always fit side-by-side actions at 1.5x DPI.
            settings.set_property("gtk-xft-dpi", 96 * 1024)
        wait_until(lambda: button.compute_bounds(row)[1].get_y() < row.get_height())
        assert card.btn_copy_steam_option is button
        if dpi > 96 * 1024:
            settings.set_property("gtk-xft-dpi", dpi)
        win.set_default_size(540, 700)
        wait_until(lambda: win.get_width() < 600 and below_text())
        if button.get_sensitive():
            assert win.get_focus() is button
            button.emit("clicked")
            assert toasts
        assert card.btn_apply_prefix.get_sensitive() == (state not in ("busy", "uninitialized"))
        if state == "ready":
            card.btn_apply_prefix.emit("clicked")
            onboarding_service.apply_prefix_override.assert_called_once()
            assert len(toasts) == 2
            assert card.btn_apply_prefix.get_sensitive()
        if state == "disabled":
            card.btn_core_action.emit("clicked")
            assert enabled and enabled[0][0] == "test_game"
        if state == "linux":
            onboarding_service.ensure_loader_executable.return_value = False
            card.btn_apply_prefix.emit("clicked")
            onboarding_service.ensure_loader_executable.assert_called_once()
            assert card.btn_apply_prefix.get_sensitive()
            assert len(toasts) == 2
        card.btn_dismiss.emit("clicked")
        assert not card.get_visible()
        onboarding_service.dismiss_framework_onboarding.assert_called_once()
    finally:
        win.destroy()
        settings.set_property("gtk-xft-dpi", original)
