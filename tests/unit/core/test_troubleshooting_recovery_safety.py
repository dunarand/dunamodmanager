"""Behavioral regression tests for troubleshooting checkpoint safety and recovery."""

from __future__ import annotations

import errno
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.parser import clear_game_domain_cache
from dunamodmanager.core.plugins import plugin_registry
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentRule
from dunamodmanager.core.troubleshooting.bisector import BisectorEngine
from dunamodmanager.core.troubleshooting.persistence import (
    CheckpointAvailability,
    TroubleshootingCheckpointError,
    clear_troubleshooting_session,
    get_session_file_path,
    get_troubleshooting_session_status,
    has_saved_troubleshooting_session,
    list_saved_troubleshooting_sessions,
    load_troubleshooting_session,
    load_troubleshooting_session_data,
    save_troubleshooting_session,
)
from dunamodmanager.core.troubleshooting.session import (
    TroubleshootingSessionManager,
    validate_checkpoint_consistency,
)
from tests.unit.identity_support import seed_identity

MOD_A = "10000000-0000-4000-8000-000000000001"
MOD_B = "10000000-0000-4000-8000-000000000002"
MOD_C = "10000000-0000-4000-8000-000000000003"


def _setup_copy_game(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[BaseGamePlugin, Path]:
    """Configure an isolated synthetic copy-deployment game with mods A, B (enabled) and C."""
    game_root = tmp_path / "game_root"
    game_root.mkdir(parents=True, exist_ok=True)
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_root,
        domains={"nexus": "test_game", "thunderstore": None},
        deployment_rules=[DeploymentRule("**", "copy")],
    )
    for key in (plugin.game_id, plugin.display_name.lower(), plugin.domain_name):
        monkeypatch.setitem(plugin_registry._plugins, key, plugin)
    clear_game_domain_cache()

    download_dir = config.get_game_download_dir(plugin.game_id)
    download_dir.mkdir(parents=True, exist_ok=True)
    for letter in ("A", "B", "C"):
        archive_path = download_dir / f"mod_{letter.lower()}.zip"
        with zipfile.ZipFile(archive_path, "w") as zf:
            zf.writestr(f"mods/{letter}.txt", letter)

    return plugin, game_root


def _seed_mods(manager: ModManager, game_id: str) -> dict[str, str]:
    manager.db.profiles.ensure_default_profile(game_id)
    mapping = {MOD_A: "A", MOD_B: "B", MOD_C: "C"}
    for uid, letter in mapping.items():
        seed_identity(manager.db, uid, game_id)
        file_name = f"mod_{letter.lower()}.zip"
        manager.db.save_mod_metadata(game_id, uid, {"name": f"Mod {letter}"})
        manager.db.save_local_file(game_id, uid, file_name, ModStatus.DOWNLOADED)
    manager.enable_mod(game_id, MOD_A, "Mod A", file_name="mod_a.zip")
    manager.enable_mod(game_id, MOD_B, "Mod B", file_name="mod_b.zip")
    return mapping


def _start_stage_0_vanilla(
    manager: ModManager, game_id: str
) -> tuple[TroubleshootingSessionManager, BisectorEngine]:
    session = TroubleshootingSessionManager()
    session.start_session(game_id, manager, entry_step="start_bisection", capture_snapshot=False)
    engine = BisectorEngine(manager=manager, auto_deploy=True)
    session.run_checkpointed_bisection(
        engine,
        manager,
        game_id,
        lambda: engine.start_bisection(game_id),
        starting=True,
    )
    return session, engine


def _enabled_uids(manager: ModManager, game_id: str) -> set[str]:
    return {
        str(mod["mod_uid"])
        for mod in manager.get_local_mods(game_id)
        if mod.get("is_enabled") or mod.get("active_status") == ModStatus.ENABLED
    }


def _create_other_profile_with_c(manager: ModManager, game_id: str) -> str:
    other_id = "other"
    manager.db.profiles.create_profile(game_id, other_id, "Other Profile")
    manager.activate_profile(game_id, other_id)
    manager.enable_mod(game_id, MOD_C, "Mod C", file_name="mod_c.zip")
    return other_id


def test_cross_profile_restore_preserves_both_profiles_and_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, game_root = _setup_copy_game(tmp_path, monkeypatch)
    with ModManager() as manager:
        _seed_mods(manager, plugin.game_id)
        default_profile = manager.db.profiles.get_active_profile(plugin.game_id)
        assert default_profile is not None
        default_pid = str(default_profile["profile_id"])

        session, engine = _start_stage_0_vanilla(manager, plugin.game_id)
        assert session.snapshot is not None
        assert session.snapshot.profile_id == default_pid
        assert engine.profile_id == default_pid
        assert not (game_root / "mods" / "A.txt").exists()
        assert not (game_root / "mods" / "B.txt").exists()

        other_pid = _create_other_profile_with_c(manager, plugin.game_id)
        assert (game_root / "mods" / "C.txt").read_text(encoding="utf-8") == "C"

        reloaded = load_troubleshooting_session(manager, game_id=plugin.game_id)
        assert reloaded is not None
        reloaded_session, reloaded_engine = reloaded
        result = reloaded_session.restore_checkpoint(reloaded_engine, manager, plugin.game_id)

        assert result.conflict_reason == "profile_mismatch"
        assert result.error_count == 1
        assert has_saved_troubleshooting_session(plugin.game_id)
        assert _enabled_uids(manager, plugin.game_id) == {MOD_C}
        assert (game_root / "mods" / "C.txt").read_text(encoding="utf-8") == "C"
        assert not (game_root / "mods" / "A.txt").exists()

        # Verify default profile was not modified either.
        default_states = {
            str(row["mod_uid"]): row["status"]
            for row in manager.db.profiles.get_profile_states(plugin.game_id, default_pid)
        }
        assert default_states[MOD_A] == ModStatus.DISABLED
        assert default_states[MOD_B] == ModStatus.DISABLED

        # Switching back to the original profile allows clean restoration.
        manager.activate_profile(plugin.game_id, default_pid)
        assert manager.db.profiles.get_active_profile(plugin.game_id)["profile_id"] != other_pid
        restored = reloaded_session.restore_checkpoint(reloaded_engine, manager, plugin.game_id)
        assert restored.error_count == 0
        assert (game_root / "mods" / "A.txt").read_text(encoding="utf-8") == "A"
        assert (game_root / "mods" / "B.txt").read_text(encoding="utf-8") == "B"
        assert not has_saved_troubleshooting_session(plugin.game_id)


def test_same_profile_out_of_band_edit_preserves_extra_mod_on_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, game_root = _setup_copy_game(tmp_path, monkeypatch)
    with ModManager() as manager:
        _seed_mods(manager, plugin.game_id)
        _start_stage_0_vanilla(manager, plugin.game_id)

        # User enables C outside troubleshooting after Stage 0.
        manager.enable_mod(plugin.game_id, MOD_C, "Mod C", file_name="mod_c.zip")
        reloaded = load_troubleshooting_session(manager, game_id=plugin.game_id)
        assert reloaded is not None
        reloaded_session, reloaded_engine = reloaded

        result = reloaded_session.restore_checkpoint(reloaded_engine, manager, plugin.game_id)
        assert result.conflict_reason == "loadout_drift"
        assert result.error_count == 1
        assert _enabled_uids(manager, plugin.game_id) == {MOD_C}
        assert (game_root / "mods" / "C.txt").read_text(encoding="utf-8") == "C"
        assert not (game_root / "mods" / "A.txt").exists()
        assert has_saved_troubleshooting_session(plugin.game_id)


@pytest.mark.gui
def test_startup_recovery_close_defers_and_discard_is_scoped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dunamodmanager.gui import main_window

    session_a = TroubleshootingSessionManager()
    session_a.game_id = "test_game"
    session_a.is_active = True
    session_a.state["restore_pending"] = True
    save_troubleshooting_session(session_a)

    session_b = TroubleshootingSessionManager()
    session_b.game_id = "other_test_game"
    session_b.is_active = True
    session_b.state["restore_pending"] = True
    save_troubleshooting_session(session_b)

    captured_dialogs: list[Any] = []

    class FakeDialog:
        def __init__(self, heading: str = "", body: str = "") -> None:
            self.heading = heading
            self.body = body
            self.responses: dict[str, str] = {}
            self.close_response: str | None = None
            self.default_response: str | None = None
            self.callback: Any = None
            captured_dialogs.append(self)

        def add_response(self, resp_id: str, label: str) -> None:
            self.responses[resp_id] = label

        def set_response_appearance(self, resp_id: str, appearance: Any) -> None:
            self.responses[resp_id] = self.responses.get(resp_id, "")

        def set_default_response(self, resp_id: str) -> None:
            self.default_response = resp_id

        def set_close_response(self, resp_id: str) -> None:
            self.close_response = resp_id

        def connect(self, signal: str, cb: Any) -> None:
            if signal == "response":
                self.callback = cb

        def present(self, _parent: Any) -> None:
            return None

    monkeypatch.setattr(main_window.Adw, "AlertDialog", FakeDialog)
    monkeypatch.setattr(
        main_window,
        "run_in_background",
        lambda task, on_success=None, on_error=None: on_success(task()) if on_success else task(),
    )

    window = SimpleNamespace(
        _subscriptions_cleaned=False,
        show_toast=MagicMock(),
        get_mounted_pane=lambda _name: None,
    )
    saved_data = load_troubleshooting_session_data("test_game")
    assert saved_data is not None

    # Dismissing/closing must defer and keep both checkpoints intact.
    next_calls: list[bool] = []
    main_window.MainWindow._present_troubleshooting_recovery(
        window, saved_data, lambda: next_calls.append(True)
    )
    dlg = captured_dialogs[-1]
    assert dlg.close_response == "defer"
    assert "defer" in dlg.responses
    dlg.callback(dlg, dlg.close_response)
    assert next_calls == [True]
    assert has_saved_troubleshooting_session("test_game")
    assert has_saved_troubleshooting_session("other_test_game")

    # Explicit discard removes only the selected game's checkpoint.
    dlg.callback(dlg, "discard")
    assert not has_saved_troubleshooting_session("test_game")
    assert has_saved_troubleshooting_session("other_test_game")


@pytest.mark.parametrize("read_errno", [errno.EACCES, errno.EIO])
def test_unreadable_checkpoint_blocks_replacement_and_preserves_other_games(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read_errno: int
) -> None:
    plugin, game_root = _setup_copy_game(tmp_path, monkeypatch)
    with ModManager() as manager:
        _seed_mods(manager, plugin.game_id)
        _start_stage_0_vanilla(manager, plugin.game_id)

        other = TroubleshootingSessionManager()
        other.game_id = "other_test_game"
        other.is_active = True
        other.state["restore_pending"] = True
        save_troubleshooting_session(other)

        primary = get_session_file_path(plugin.game_id)
        original_bytes = primary.read_bytes()
        real_open = Path.open

        def fail_primary_read(self_path: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
            if self_path == primary and ("r" in mode or mode == "rb"):
                raise OSError(read_errno, "Fault injected checkpoint read error")
            return real_open(self_path, mode, *args, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(Path, "open", fail_primary_read)
            status = get_troubleshooting_session_status(plugin.game_id)
            assert status.availability == CheckpointAvailability.UNREADABLE

            with pytest.raises(TroubleshootingCheckpointError):
                has_saved_troubleshooting_session(plugin.game_id)

            replacement = TroubleshootingSessionManager()
            replacement.game_id = plugin.game_id
            replacement.is_active = True
            with pytest.raises(TroubleshootingCheckpointError):
                save_troubleshooting_session(replacement)

            with pytest.raises(TroubleshootingCheckpointError):
                clear_troubleshooting_session(plugin.game_id)

            # Unrelated game remains fully accessible.
            listed = list_saved_troubleshooting_sessions()
            assert [item["game_id"] for item in listed] == ["other_test_game"]
            assert has_saved_troubleshooting_session("other_test_game")

        # Original bytes remained completely untouched.
        assert primary.read_bytes() == original_bytes

        # After fault clears, retry restores A and B cleanly.
        reloaded = load_troubleshooting_session(manager, game_id=plugin.game_id)
        assert reloaded is not None
        res = reloaded[0].restore_checkpoint(reloaded[1], manager, plugin.game_id)
        assert res.error_count == 0
        assert (game_root / "mods" / "A.txt").read_text(encoding="utf-8") == "A"
        assert (game_root / "mods" / "B.txt").read_text(encoding="utf-8") == "B"


def test_partial_restore_io_error_reconciles_applied_mod_and_retries_remaining(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, game_root = _setup_copy_game(tmp_path, monkeypatch)
    with ModManager() as manager:
        _seed_mods(manager, plugin.game_id)
        _start_stage_0_vanilla(manager, plugin.game_id)

        real_enable_batch = manager.enable_mods_batch

        def partial_eio(game_name: str, items: list[Any], **kwargs: Any) -> Any:
            real_enable_batch(game_name, [items[0]], **kwargs)
            raise OSError(errno.EIO, "Simulated disk error on second mod")

        reloaded = load_troubleshooting_session(manager, game_id=plugin.game_id)
        assert reloaded is not None
        with monkeypatch.context() as fault:
            fault.setattr(manager, "enable_mods_batch", partial_eio)
            first_result = reloaded[0].restore_checkpoint(reloaded[1], manager, plugin.game_id)

        assert first_result.restored_count == 1
        assert first_result.error_count == 1
        assert first_result.remaining_count == 1
        saved = load_troubleshooting_session_data(plugin.game_id)
        assert saved is not None
        assert saved["session"]["state"]["restore_pending"] is True
        assert saved["bisector"]["is_step_deployed"] is False

        # Retry finishes only the remaining mod without duplicating the first.
        restarted = load_troubleshooting_session(manager, game_id=plugin.game_id)
        assert restarted is not None
        called_items: list[list[Any]] = []

        def record_enable(game_name: str, items: list[Any], **kwargs: Any) -> Any:
            called_items.append(list(items))
            return real_enable_batch(game_name, items, **kwargs)

        with monkeypatch.context() as spy:
            spy.setattr(manager, "enable_mods_batch", record_enable)
            second_result = restarted[0].restore_checkpoint(restarted[1], manager, plugin.game_id)

        assert second_result.error_count == 0
        assert len(called_items) == 1
        assert len(called_items[0]) == 1
        assert called_items[0][0][0] == MOD_B
        assert (game_root / "mods" / "A.txt").read_text(encoding="utf-8") == "A"
        assert (game_root / "mods" / "B.txt").read_text(encoding="utf-8") == "B"
        assert not has_saved_troubleshooting_session(plugin.game_id)


def test_denied_unlink_after_full_restore_enters_cleanup_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, game_root = _setup_copy_game(tmp_path, monkeypatch)
    with ModManager() as manager:
        _seed_mods(manager, plugin.game_id)
        _start_stage_0_vanilla(manager, plugin.game_id)

        primary = get_session_file_path(plugin.game_id)
        real_unlink = Path.unlink

        def deny_primary_unlink(self_path: Path, *args: Any, **kwargs: Any) -> None:
            if self_path == primary:
                raise PermissionError(errno.EACCES, "Cannot unlink checkpoint")
            real_unlink(self_path, *args, **kwargs)

        reloaded = load_troubleshooting_session(manager, game_id=plugin.game_id)
        assert reloaded is not None
        with monkeypatch.context() as fault:
            fault.setattr(Path, "unlink", deny_primary_unlink)
            res = reloaded[0].restore_checkpoint(reloaded[1], manager, plugin.game_id)

        assert res.cleanup_pending is True
        assert (game_root / "mods" / "A.txt").read_text(encoding="utf-8") == "A"
        assert (game_root / "mods" / "B.txt").read_text(encoding="utf-8") == "B"

        saved = load_troubleshooting_session_data(plugin.game_id)
        assert saved is not None
        assert saved["session"]["state"]["cleanup_pending"] is True
        assert not saved["session"]["state"].get("restore_pending")

        # Retrying cleanup performs zero duplicate enable/disable calls and removes checkpoint.
        restarted = load_troubleshooting_session(manager, game_id=plugin.game_id)
        assert restarted is not None
        with (
            monkeypatch.context() as spy,
        ):
            spy.setattr(
                manager, "enable_mods_batch", MagicMock(side_effect=AssertionError("unexpected"))
            )
            spy.setattr(
                manager, "disable_mods_batch", MagicMock(side_effect=AssertionError("unexpected"))
            )
            cleanup_res = restarted[0].restore_checkpoint(restarted[1], manager, plugin.game_id)
        assert cleanup_res.error_count == 0
        assert not cleanup_res.cleanup_pending
        assert not has_saved_troubleshooting_session(plugin.game_id)


def test_live_trial_verification_rejects_drifted_stage_0_resume_and_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, game_root = _setup_copy_game(tmp_path, monkeypatch)
    with ModManager() as manager:
        _seed_mods(manager, plugin.game_id)
        _start_stage_0_vanilla(manager, plugin.game_id)

        # Unchanged trial resumes cleanly.
        unchanged = load_troubleshooting_session(manager, game_id=plugin.game_id)
        assert unchanged is not None and unchanged[1] is not None
        unchanged_info = unchanged[1].get_current_step_info()
        assert unchanged_info.is_deployed is True
        assert unchanged_info.deployment_drifted is False

        # Enable C outside troubleshooting after Stage 0.
        manager.enable_mod(plugin.game_id, MOD_C, "Mod C", file_name="mod_c.zip")
        reopened = load_troubleshooting_session(manager, game_id=plugin.game_id)
        assert reopened is not None and reopened[1] is not None
        drifted_engine = reopened[1]

        info = drifted_engine.get_current_step_info()
        assert info.is_deployed is False
        assert info.deployment_drifted is True
        assert info.drift_reason == "unexpected_enabled_mod"
        assert info.unexpected_mod_uids == [MOD_C]

        # Re-deploying must not overwrite or disable C.
        reapply = drifted_engine.deploy_current_step(plugin.game_id)
        assert reapply.is_deployed is False
        assert reapply.deployment_drifted is True
        assert _enabled_uids(manager, plugin.game_id) == {MOD_C}
        assert (game_root / "mods" / "C.txt").read_text(encoding="utf-8") == "C"

        # Outcome recording must be rejected until reconciled.
        with pytest.raises(RuntimeError, match="drifted|match"):
            drifted_engine.record_outcome(plugin.game_id, crashed=False)


def test_physical_verification_repairs_missing_file_and_retains_on_denied_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, game_root = _setup_copy_game(tmp_path, monkeypatch)
    with ModManager() as manager:
        _seed_mods(manager, plugin.game_id)
        _start_stage_0_vanilla(manager, plugin.game_id)

        # Simulate partial restore where A is enabled, then its deployed file disappears.
        manager.enable_mod(plugin.game_id, MOD_A, "Mod A", file_name="mod_a.zip")
        deployed_a = game_root / "mods" / "A.txt"
        deployed_a.unlink()

        reloaded = load_troubleshooting_session(manager, game_id=plugin.game_id)
        assert reloaded is not None
        reloaded[0].state["restore_pending"] = True
        save_troubleshooting_session(reloaded[0], reloaded[1])

        # Denied repair must retain the checkpoint.
        with monkeypatch.context() as fault:
            fault.setattr(
                "dunamodmanager.core.troubleshooting.session._restore_from_staging",
                MagicMock(side_effect=PermissionError(errno.EACCES, "Repair denied")),
            )
            denied_res = reloaded[0].restore_checkpoint(reloaded[1], manager, plugin.game_id)
        assert denied_res.error_count > 0
        assert has_saved_troubleshooting_session(plugin.game_id)
        assert not deployed_a.exists()

        # Once repair succeeds, both A and B bytes are verified and checkpoint retires.
        retry = load_troubleshooting_session(manager, game_id=plugin.game_id)
        assert retry is not None
        ok_res = retry[0].restore_checkpoint(retry[1], manager, plugin.game_id)
        assert ok_res.error_count == 0
        assert deployed_a.read_text(encoding="utf-8") == "A"
        assert (game_root / "mods" / "B.txt").read_text(encoding="utf-8") == "B"
        assert not has_saved_troubleshooting_session(plugin.game_id)


def test_physical_verification_preserves_external_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, game_root = _setup_copy_game(tmp_path, monkeypatch)
    with ModManager() as manager:
        _seed_mods(manager, plugin.game_id)
        _start_stage_0_vanilla(manager, plugin.game_id)

        # Fully enable A & B then replace A's deployed copy with external content.
        manager.enable_mod(plugin.game_id, MOD_A, "Mod A", file_name="mod_a.zip")
        manager.enable_mod(plugin.game_id, MOD_B, "Mod B", file_name="mod_b.zip")
        deployed_a = game_root / "mods" / "A.txt"
        deployed_a.write_text("external", encoding="utf-8")

        reloaded = load_troubleshooting_session(manager, game_id=plugin.game_id)
        assert reloaded is not None
        reloaded[0].state["restore_pending"] = True
        save_troubleshooting_session(reloaded[0], reloaded[1])

        res = reloaded[0].restore_checkpoint(reloaded[1], manager, plugin.game_id)
        assert res.error_count > 0
        assert deployed_a.read_text(encoding="utf-8") == "external"
        assert has_saved_troubleshooting_session(plugin.game_id)


def test_contradictory_checkpoints_preserved_and_legitimate_empty_or_legacy_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, game_root = _setup_copy_game(tmp_path, monkeypatch)
    with ModManager() as manager:
        _seed_mods(manager, plugin.game_id)
        session, engine = _start_stage_0_vanilla(manager, plugin.game_id)
        primary = get_session_file_path(plugin.game_id)
        base_payload = json.loads(primary.read_text(encoding="utf-8"))

        # Case 1: Empty snapshot.mods while engine retains A/B initial_active_ids.
        case1 = json.loads(json.dumps(base_payload))
        case1["session"]["snapshot"]["mods"] = {}
        primary.write_text(json.dumps(case1), encoding="utf-8")

        loaded1 = load_troubleshooting_session(manager, game_id=plugin.game_id)
        assert loaded1 is not None
        assert loaded1[0].state.get("reconciliation_required") is True
        res1 = loaded1[0].restore_checkpoint(loaded1[1], manager, plugin.game_id)
        assert res1.conflict_reason == "checkpoint_inconsistent"
        assert res1.error_count > 0
        assert primary.exists()
        assert not list(primary.parent.glob(f"{primary.name}.*.corrupt"))

        # Case 2: snapshot is null while deployment_in_progress is True.
        case2 = json.loads(json.dumps(base_payload))
        case2["session"]["snapshot"] = None
        case2["session"]["state"]["deployment_in_progress"] = True
        primary.write_text(json.dumps(case2), encoding="utf-8")

        loaded2 = load_troubleshooting_session(manager, game_id=plugin.game_id)
        assert loaded2 is not None
        assert loaded2[0].state.get("reconciliation_required") is True
        res2 = loaded2[0].restore_checkpoint(loaded2[1], manager, plugin.game_id)
        assert res2.conflict_reason == "checkpoint_inconsistent"
        assert res2.error_count > 0
        assert primary.exists()

        # Legitimate empty loadout is consistent.
        empty_session = TroubleshootingSessionManager()
        empty_session.game_id = plugin.game_id
        empty_session.is_active = True
        empty_session.snapshot = session.snapshot.__class__(game_id=plugin.game_id, mods={})
        empty_engine = BisectorEngine(manager=manager)
        empty_engine.game_id = plugin.game_id
        assert validate_checkpoint_consistency(empty_session, empty_engine) == []

        # Valid legacy record without profile_id loads and restores normally.
        legacy_payload = json.loads(json.dumps(base_payload))
        legacy_payload["session"]["snapshot"].pop("profile_id", None)
        legacy_payload["bisector"].pop("profile_id", None)
        primary.write_text(json.dumps(legacy_payload), encoding="utf-8")

        legacy_loaded = load_troubleshooting_session(manager, game_id=plugin.game_id)
        assert legacy_loaded is not None
        assert legacy_loaded[0].snapshot is not None
        assert legacy_loaded[0].snapshot.profile_id is None
        legacy_res = legacy_loaded[0].restore_checkpoint(legacy_loaded[1], manager, plugin.game_id)
        assert legacy_res.error_count == 0
        assert (game_root / "mods" / "A.txt").read_text(encoding="utf-8") == "A"
        assert (game_root / "mods" / "B.txt").read_text(encoding="utf-8") == "B"


@pytest.mark.gui
def test_startup_dialog_distinguishes_cleanup_pending_and_restore_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dunamodmanager.gui import main_window

    captured: list[Any] = []

    class FakeDialog:
        def __init__(self, heading: str = "", body: str = "") -> None:
            self.heading = heading
            self.body = body
            self.responses: dict[str, str] = {}
            self.close_response: str | None = None
            self.default_response: str | None = None
            captured.append(self)

        def add_response(self, resp_id: str, label: str) -> None:
            self.responses[resp_id] = label

        def set_response_appearance(self, resp_id: str, appearance: Any) -> None:
            self.responses[resp_id] = self.responses.get(resp_id, "")

        def set_default_response(self, resp_id: str) -> None:
            self.default_response = resp_id

        def set_close_response(self, resp_id: str) -> None:
            self.close_response = resp_id

        def connect(self, _signal: str, _cb: Any) -> None:
            return None

        def present(self, _parent: Any) -> None:
            return None

    monkeypatch.setattr(main_window.Adw, "AlertDialog", FakeDialog)
    window = SimpleNamespace(
        _subscriptions_cleaned=False,
        show_toast=MagicMock(),
        get_mounted_pane=lambda _name: None,
    )

    # Pending restoration must offer finish restore / defer / discard — never resume.
    main_window.MainWindow._present_troubleshooting_recovery(
        window,
        {
            "game_id": "test_game",
            "session": {"state": {"restore_pending": True}},
            "bisector": {"stage": "stage_0_vanilla", "step_number": 1, "total_estimated_steps": 3},
        },
        lambda: None,
    )
    restore_dlg = captured[-1]
    assert "resume" not in restore_dlg.responses
    assert "restore" in restore_dlg.responses
    assert restore_dlg.close_response == "defer"

    # Cleanup pending must offer finish cleanup / defer — never resume.
    main_window.MainWindow._present_troubleshooting_recovery(
        window,
        {
            "game_id": "test_game",
            "session": {"state": {"cleanup_pending": True}},
            "bisector": {"stage": "aborted", "step_number": 1, "total_estimated_steps": 3},
        },
        lambda: None,
    )
    cleanup_dlg = captured[-1]
    assert "resume" not in cleanup_dlg.responses
    assert "restore" in cleanup_dlg.responses
    assert "discard" not in cleanup_dlg.responses
    assert cleanup_dlg.close_response == "defer"


@pytest.mark.gui
def test_drifted_step_view_disables_apply_and_outcome_controls() -> None:
    from dunamodmanager.core.troubleshooting.bisector import BisectorStage, BisectorStepInfo
    from dunamodmanager.gui.components.troubleshooting.bisector_step_view import BisectorStepView

    drifted_info = BisectorStepInfo(
        stage=BisectorStage.STAGE_0_VANILLA,
        step_number=1,
        total_steps=3,
        is_deployed=False,
        deployment_drifted=True,
        drift_reason="unexpected_enabled_mod",
        unexpected_mod_uids=[MOD_C],
    )
    view = BisectorStepView(
        step_info=drifted_info,
        on_outcome=lambda _crashed: None,
        on_launch_game=lambda: None,
        on_apply_deployment=lambda: None,
    )
    assert not view.btn_action.get_sensitive()
    assert not view.btn_crash.get_sensitive()
    assert not view.btn_clean.get_sensitive()

    view.set_busy(False)
    assert not view.btn_action.get_sensitive()
    assert not view.btn_crash.get_sensitive()
    assert not view.btn_clean.get_sensitive()
