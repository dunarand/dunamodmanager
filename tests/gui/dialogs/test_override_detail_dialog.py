from dataclasses import replace
from unittest.mock import MagicMock

import pytest
from gi.repository import Gdk, Gtk

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models.enums import OverrideStatus, ProtonPrefixState
from dunamodmanager.core.plugins.models import ProxyOverrideRule
from dunamodmanager.core.services.proton.environment import (
    OverrideEvaluationResult,
    ProtonEnvironmentService,
)
from dunamodmanager.gui.dialogs import override_detail_dialog as detail
from tests.async_helpers import run_in_background_sync, wait_until


@pytest.fixture
def override_dialog(monkeypatch, test_plugin, tmp_path):
    service = MagicMock(spec=ProtonEnvironmentService)
    changed = MagicMock()
    evaluation = OverrideEvaluationResult(
        rule=ProxyOverrideRule(
            id="test_framework",
            name="Sample Framework",
            target_dll="example",
            override_type="native,builtin",
        ),
        status=OverrideStatus.MISSING,
        prefix_state=ProtonPrefixState.READY,
        prefix_path=tmp_path / "pfx",
        all_probes_present=True,
        matched_files=["example.dll"],
        prefix_override_value=None,
        steam_override_value=None,
        merged_launch_options='WINEDLLOVERRIDES="example=n,b" %command%',
    )
    dialog = detail.OverrideDetailDialog(
        parent=None,
        game_id=test_plugin.game_id,
        evaluation=evaluation,
        proton_service=service,
        on_changed=changed,
        show_ignore_button=True,
    )
    pending = MagicMock()
    toasts = MagicMock()
    monkeypatch.setattr(detail, "run_in_background", pending)
    monkeypatch.setattr(dialog.toast_overlay, "add_toast", toasts)
    try:
        yield dialog, service, changed, toasts, pending
    finally:
        dialog.destroy()


@pytest.mark.parametrize(
    ("prefix_state", "error_key"),
    [
        (ProtonPrefixState.UNINITIALIZED, "apply_error_uninitialized_toast"),
        (ProtonPrefixState.BUSY, "apply_error_busy_toast"),
        (ProtonPrefixState.READY, "apply_error_toast"),
    ],
)
def test_override_apply_failure_reports_current_prefix_state(
    override_dialog, test_plugin, prefix_state, error_key
):
    dialog, service, changed, toasts, pending = override_dialog
    initial = dialog.evaluation
    assert dialog.btn_apply_prefix.get_sensitive()
    service.apply_prefix_override.return_value = False
    service.evaluate_game_overrides.return_value = [replace(initial, prefix_state=prefix_state)]

    dialog.btn_apply_prefix.emit("clicked")
    assert not dialog.btn_apply_prefix.get_sensitive()
    pending.assert_called_once()
    service.apply_prefix_override.assert_not_called()
    run_in_background_sync(*pending.call_args.args)

    service.apply_prefix_override.assert_called_once_with(
        test_plugin, "example", "native,builtin", prefix_dir=initial.prefix_path
    )
    assert dialog.btn_apply_prefix.get_sensitive() == (prefix_state == ProtonPrefixState.READY)
    assert dialog.prefix_warning_label.get_visible() == (prefix_state != ProtonPrefixState.READY)
    toasts.assert_called_once()
    assert toasts.call_args.args[0].get_title() == translate(f"ui.proton_overrides.{error_key}")
    changed.assert_not_called()


def test_override_apply_background_exception_restores_retry(override_dialog):
    dialog, service, changed, toasts, pending = override_dialog
    service.apply_prefix_override.side_effect = OSError("cannot write user.reg")
    dialog.btn_apply_prefix.emit("clicked")
    assert not dialog.btn_apply_prefix.get_sensitive()
    pending.assert_called_once()
    run_in_background_sync(*pending.call_args.args)

    assert dialog.btn_apply_prefix.get_sensitive()
    service.apply_prefix_override.assert_called_once()
    service.evaluate_game_overrides.assert_not_called()
    toasts.assert_called_once()
    assert toasts.call_args.args[0].get_title() == translate(
        "ui.proton_overrides.apply_error_toast"
    )
    changed.assert_not_called()


def test_override_copies_displayed_launch_options(override_dialog):
    dialog, _, _, toasts, pending = override_dialog
    clipboard = Gdk.Display.get_default().get_clipboard()
    copied = []

    def read_clipboard(source, result):
        copied.append(source.read_text_finish(result))

    try:
        dialog.btn_copy_launch_options.emit("clicked")
        clipboard.read_text_async(None, read_clipboard)
        wait_until(lambda: bool(copied))
        assert copied == [dialog.evaluation.merged_launch_options]
        toasts.assert_called_once()
        assert toasts.call_args.args[0].get_title() == translate(
            "ui.proton_overrides.copied_launch_options_toast"
        )
        pending.assert_not_called()
    finally:
        clipboard.set_content(None)


@pytest.mark.parametrize("operation", ["apply", "ignore"])
@pytest.mark.parametrize("fails", [False, True])
def test_override_ignores_callbacks_after_close(override_dialog, monkeypatch, operation, fails):
    dialog, service, changed, toasts, pending = override_dialog
    close = MagicMock()
    monkeypatch.setattr(dialog, "close", close)
    if operation == "apply":
        button = dialog.btn_apply_prefix
        worker = service.apply_prefix_override
        worker.return_value = True
        service.evaluate_game_overrides.return_value = [
            replace(dialog.evaluation, status=OverrideStatus.SATISFIED_PREFIX)
        ]
    else:
        button = dialog.btn_ignore
        worker = service.ignore_dll_override
    if fails:
        worker.side_effect = OSError("cannot save override")

    button.emit("clicked")
    pending.assert_called_once()
    assert dialog.emit("close-request") is False
    run_in_background_sync(*pending.call_args.args)

    worker.assert_called_once()
    assert dialog.evaluation.status == OverrideStatus.MISSING
    changed.assert_not_called()
    toasts.assert_not_called()
    close.assert_not_called()
    assert dialog.btn_apply_prefix.get_sensitive() == (operation == "ignore")
    button.emit("clicked")
    pending.assert_called_once()


def test_override_launch_options_uses_selectable_wrapping_label(override_dialog):
    dialog, _, _, _, _ = override_dialog
    widget = dialog.launch_options_entry
    assert isinstance(widget, Gtk.Label)
    assert widget.get_selectable() is True
    assert widget.get_wrap() is True
    assert widget.get_text() == dialog.evaluation.merged_launch_options

    updated = 'WINEDLLOVERRIDES="example=n,b;other=n" %command%'
    dialog.evaluation = replace(dialog.evaluation, merged_launch_options=updated)
    dialog._refresh_state_widgets()
    assert widget.get_text() == updated
