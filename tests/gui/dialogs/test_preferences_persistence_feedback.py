"""Tests for Preferences persistence banners, page feedback, credentials, and alias UID lookup."""

import errno
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from gi.repository import Adw, GLib, Gtk

from dunamodmanager.core.config import AppConfig
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.state import StateManager
from dunamodmanager.gui.dependency_graph.dialogs.dependency_alias import DependencyAliasDialog
from dunamodmanager.gui.preferences import (
    PreferencesWindow,
    behavior_page,
    general_page,
    logging_page,
    mod_list_columns,
)
from dunamodmanager.gui.preferences import window as preferences_window_module
from tests.async_helpers import run_in_background_sync, wait_until


def _build_isolated_config(tmp_path: Path) -> AppConfig:
    state = StateManager(state_dir=tmp_path / "state")
    cfg = AppConfig(config_dir=tmp_path / "config", state_manager=state)
    cfg.enable_background_persistence()
    return cfg


def _drain_main_context() -> None:
    ctx = GLib.MainContext.default()
    while ctx.pending():
        ctx.iteration(False)


@pytest.mark.parametrize("target", ["settings", "state"])
def test_preferences_banner_shows_retry_on_async_enospc_and_clears_on_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    cfg = _build_isolated_config(tmp_path)
    monkeypatch.setattr(preferences_window_module, "config", cfg)
    monkeypatch.setattr(preferences_window_module, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(general_page, "config", cfg)
    monkeypatch.setattr(behavior_page, "config", cfg)

    fail_path = cfg.settings_path if target == "settings" else cfg.state.state_path
    should_fail = True
    from dunamodmanager.core.utils import persistence_queue as pq_mod

    real_write = pq_mod.atomic_write_json

    def _flaky_write(path: Path, data: dict, **kwargs):
        if should_fail and Path(path) == fail_path:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write(path, data, **kwargs)

    monkeypatch.setattr(pq_mod, "atomic_write_json", _flaky_write)

    win = PreferencesWindow(manager=MagicMock())
    try:
        assert not win._persistence_banner.get_revealed()
        if target == "settings":
            cfg.auto_check_app_updates = False
            cfg.save_settings()
        else:
            cfg.state.set_ui_state("sort_col", "title", auto_save=True)

        wait_until(lambda: fail_path in cfg.get_persistence_errors())
        _drain_main_context()

        assert win._persistence_banner.get_revealed()
        assert win._persistence_banner.get_title() == translate(
            "ui.preferences.persistence.save_failed_banner"
        )
        assert win._persistence_banner.get_button_label() == translate("ui.common.retry")

        # Retrying while disk is still full keeps banner visible and shows toast
        toasts: list[Adw.Toast] = []
        win.add_toast = lambda t: toasts.append(t)  # type: ignore[method-assign]
        win._persistence_banner.emit("button-clicked")
        assert win._persistence_banner.get_revealed()
        assert any(
            t.get_title() == translate("ui.preferences.persistence.retry_failed_toast")
            for t in toasts
        )

        # Once disk space returns, retry clears the error and banner
        should_fail = False
        win._persistence_banner.emit("button-clicked")
        assert not cfg.get_persistence_errors()
        assert not win._persistence_banner.get_revealed()
    finally:
        win.destroy()
        cfg.flush_background_persistence()


@pytest.mark.parametrize("broken_target", ["settings", "state"])
def test_preferences_banner_shows_reload_on_load_failure_and_clears_after_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken_target: str
) -> None:
    cfg_dir = tmp_path / "config"
    state_dir = tmp_path / "state"
    cfg_dir.mkdir()
    state_dir.mkdir()
    if broken_target == "settings":
        (cfg_dir / "settings.json").write_text("{broken json", encoding="utf-8")
    else:
        (state_dir / "state.json").write_text("{broken json", encoding="utf-8")

    state = StateManager(state_dir=state_dir)
    cfg = AppConfig(config_dir=cfg_dir, state_manager=state)
    assert cfg.settings_load_failed if broken_target == "settings" else cfg.state.load_failed

    monkeypatch.setattr(preferences_window_module, "config", cfg)
    monkeypatch.setattr(preferences_window_module, "run_in_background", run_in_background_sync)

    win = PreferencesWindow(manager=MagicMock())
    try:
        assert win._persistence_banner.get_revealed()
        assert win._persistence_banner.get_title() == translate(
            "ui.preferences.persistence.load_failed_banner"
        )
        assert win._persistence_banner.get_button_label() == translate(
            "ui.preferences.persistence.reload_button"
        )

        toasts: list[Adw.Toast] = []
        win.add_toast = lambda t: toasts.append(t)  # type: ignore[method-assign]

        # Clicking Reload while still broken keeps load guard and shows failure toast
        win._persistence_banner.emit("button-clicked")
        assert win._persistence_banner.get_revealed()
        assert cfg.settings_load_failed if broken_target == "settings" else cfg.state.load_failed
        assert toasts[-1].get_title() == translate("ui.preferences.persistence.reload_failed_toast")

        # Repair file and reload clears banner and shows success toast
        if broken_target == "settings":
            (cfg_dir / "settings.json").write_text("{}", encoding="utf-8")
        else:
            (state_dir / "state.json").write_text("{}", encoding="utf-8")

        win._persistence_banner.emit("button-clicked")
        assert not cfg.settings_load_failed
        assert not cfg.state.load_failed
        assert not win._persistence_banner.get_revealed()
        assert toasts[-1].get_title() == translate(
            "ui.preferences.persistence.reload_succeeded_toast"
        )
    finally:
        win.destroy()


def test_behavior_logging_and_columns_surface_save_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    toasts: list[Adw.Toast] = []
    refreshed: list[bool] = []
    win = SimpleNamespace(
        _closed=False,
        manager=MagicMock(),
        add_toast=lambda t: toasts.append(t),
        _refresh_persistence_banner=lambda: refreshed.append(True),
        get_transient_for=lambda: None,
        _default_col_order=["Status", "Title", "Version"],
        _rebuild_columns_list=lambda: None,
    )

    fake_cfg = SimpleNamespace(
        focus_downloads_on_start=False,
        log_retention=5,
        debug_memory=False,
        nexus_download_fetch_queue_enabled=False,
        ui_state={"columns_order": ["Status", "Title", "Version"], "visible_columns": {}},
        save_settings=lambda: False,
        save_ui_state=lambda: False,
    )
    from dunamodmanager.gui.preferences import persistence_feedback

    monkeypatch.setattr(persistence_feedback, "config", fake_cfg)
    monkeypatch.setattr(behavior_page, "config", fake_cfg)
    monkeypatch.setattr(behavior_page, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(logging_page, "config", fake_cfg)
    monkeypatch.setattr(logging_page.logger, "set_debug_memory_enabled", lambda _v: None)
    monkeypatch.setattr(logging_page.logger, "prune_old_logs", lambda _v: None)
    monkeypatch.setattr(mod_list_columns, "config", fake_cfg)

    # Behavior sync save failure shows toast
    behavior_page.on_focus_downloads_changed(win, SimpleNamespace(get_active=lambda: True), None)
    assert len(toasts) == 1
    assert toasts[-1].get_title() == translate("ui.preferences.general.save_failed_toast")
    assert toasts[-1].get_button_label() == translate("ui.common.retry")

    # Behavior async fetch save failure reverts and shows toast
    reverted = []
    behavior_page._save_fetch_preferences(win, on_revert=lambda: reverted.append(True))
    assert reverted == [True]
    assert toasts[-1].get_title() == translate("ui.downloads.fetch_queue.action_failed")

    # Logging page handlers surface save failure toast
    before = len(toasts)
    logging_page.on_debug_memory_changed(win, SimpleNamespace(get_active=lambda: True), None)
    logging_page.on_log_retention_changed(win, SimpleNamespace(get_selected=lambda: 2), None)
    assert len(toasts) == before + 2

    # Column reorder surfaces UI state save failure toast
    before = len(toasts)
    mod_list_columns.reorder_column_drag(win, 0, 2)
    assert len(toasts) == before + 1
    assert refreshed


def test_general_page_credential_clear_and_flush_failures_surface_toasts(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    scheduled: list = []

    def _capture_timeout(_ms: int, cb) -> int:
        scheduled.append(cb)
        return len(scheduled)

    monkeypatch.setattr(general_page.GLib, "timeout_add", _capture_timeout)
    monkeypatch.setattr(general_page.GLib, "source_remove", lambda _id: None)
    monkeypatch.setattr(general_page, "run_in_background", run_in_background_sync)

    win_toasts: list[Adw.Toast] = []
    parent_toasts: list[str] = []
    manager = MagicMock()
    manager.delete_api_key.side_effect = RuntimeError("keyring locked")
    manager.delete_github_token.side_effect = RuntimeError("dbus unavailable")
    parent = SimpleNamespace(_closed=False, show_toast=lambda msg: parent_toasts.append(msg))
    win = SimpleNamespace(
        _closed=False,
        _suppress_api_key_change=False,
        _suppress_github_token_change=False,
        _api_key_debounce_id=None,
        _github_token_debounce_id=None,
        _pending_api_key_save=None,
        _pending_github_token_save=None,
        manager=manager,
        add_toast=lambda t: win_toasts.append(t),
        get_transient_for=lambda: parent,
    )

    general_page.on_api_key_changed(win, SimpleNamespace(get_text=lambda: ""), None)
    scheduled.pop()()
    assert win_toasts[-1].get_title() == translate(
        "ui.preferences.general.nexus_api.api_key_delete_failed", error="keyring locked"
    )

    general_page.on_github_token_changed(win, SimpleNamespace(get_text=lambda: ""), None)
    scheduled.pop()()
    assert win_toasts[-1].get_title() == translate(
        "ui.preferences.general.github_api.token_delete_failed", error="dbus unavailable"
    )

    # Flush failure logs error and notifies parent window
    win._pending_api_key_save = ""
    win._api_key_debounce_id = 99
    with caplog.at_level("ERROR"):
        general_page.cleanup_and_flush_general_page(win, close_manager_after=False)
    assert any("Failed to flush pending credential changes" in r.message for r in caplog.records)
    assert parent_toasts == [
        translate("ui.preferences.general.credentials_flush_failed", error="keyring locked")
    ]


def test_dependency_alias_resolve_uid_returns_canonical_uid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    input_uuid = "11111111-1111-4111-8111-111111111111"
    canonical_uid = "22222222-2222-4222-8222-222222222222"
    recorded: dict[str, str] = {}

    manager = MagicMock()
    manager.db.identities.get.return_value = SimpleNamespace(mod_uid=canonical_uid)
    manager.db.identities.get_by_provider_id.return_value = None

    def _record_alias(_game: str, source_mod_uid: str, target_mod_uid: str, **_kw: object) -> None:
        recorded.update(source=source_mod_uid, target=target_mod_uid)

    manager.set_dependency_alias.side_effect = _record_alias

    monkeypatch.setattr(
        DependencyAliasDialog,
        "_run_task",
        lambda _self, fn, on_ok=None, on_err=None: run_in_background_sync(fn, on_ok, on_err),
    )

    parent = Gtk.Window()
    dlg = DependencyAliasDialog(
        parent=parent,
        manager=manager,
        game_name="test_game",
        existing_alias=None,
    )
    try:
        from tests.async_helpers import find_widgets

        entries = find_widgets(dlg, Adw.EntryRow)
        entries[0].set_text(input_uuid)
        entries[1].set_text("33333333-3333-4333-8333-333333333333")
        save_btn = next(
            btn
            for btn in find_widgets(dlg, Gtk.Button)
            if btn.get_label() == translate("ui.common.add")
        )
        save_btn.emit("clicked")
        assert recorded["source"] == canonical_uid
        assert recorded["target"] == canonical_uid
    finally:
        dlg.destroy()
        parent.destroy()
