"""Behavioral game lifetime and hook dispatch tests using controlled observations."""

from __future__ import annotations

import threading
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.models.tool import Tool
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.game_launch_session import GameLaunchSession, GameLaunchState
from dunamodmanager.core.services.game_launcher_service import GameLauncherService
from dunamodmanager.core.services.game_process_observer import ProcessIdentity


class ControlledObserver:
    def __init__(self) -> None:
        self.steps: Queue[frozenset[ProcessIdentity]] = Queue()
        self.scanned = threading.Event()
        self.steps.put(frozenset())  # baseline

    def capture(self) -> frozenset[ProcessIdentity]:
        result = self.steps.get(timeout=15)
        self.scanned.set()
        return result


def test_uri_acceptance_waits_for_observed_start_and_exit() -> None:
    observer = ControlledObserver()
    session = GameLaunchSession()
    post = MagicMock()
    session.observe(observer, post, start_timeout=2, interval=0.001)
    session.dispatched(direct=False)
    assert session.snapshot.state == GameLaunchState.WAITING
    post.assert_not_called()
    observer.steps.put(frozenset({ProcessIdentity(123, 42)}))
    observer.steps.put(frozenset({ProcessIdentity(123, 42)}))
    observer.steps.put(frozenset())
    assert session.done.wait(3)
    assert session.snapshot.state == GameLaunchState.EXITED
    session.exited(post)
    post.assert_called_once_with()


def test_never_started_reports_timeout_without_post_hooks() -> None:
    session = GameLaunchSession()
    post = MagicMock()
    observer = MagicMock()
    observer.capture.return_value = frozenset()
    session.observe(observer, post, start_timeout=0.01, interval=0.001)
    session.dispatched(direct=False)
    assert session.done.wait(3)
    assert session.snapshot.state == GameLaunchState.FAILED
    assert "not observed" in (session.snapshot.error or "")
    post.assert_not_called()


def test_preexisting_game_is_not_adopted() -> None:
    session = GameLaunchSession()
    observer = MagicMock()
    observer.capture.return_value = frozenset({ProcessIdentity(123, 42)})
    with pytest.raises(RuntimeError, match="already running"):
        session.observe(observer, MagicMock(), start_timeout=1)


def test_observation_failure_is_not_game_exit() -> None:
    session = GameLaunchSession()
    observer = MagicMock()
    observer.capture.side_effect = [frozenset(), PermissionError("proc hidden")]
    post = MagicMock()
    session.observe(observer, post, start_timeout=1, interval=0.001)
    session.dispatched(direct=False)
    assert session.done.wait(3)
    assert session.snapshot.state == GameLaunchState.FAILED
    post.assert_not_called()


def test_cancellation_and_failure_suppress_late_exit() -> None:
    for action in (lambda s: s.cancel(), lambda s: s.fail(OSError("dispatch failed"))):
        session = GameLaunchSession()
        action(session)
        before = session.snapshot
        callback = MagicMock()
        session.dispatched(direct=False)
        session.exited(callback)
        assert session.snapshot == before
        callback.assert_not_called()


def test_observed_fast_exit_waits_for_dispatch_acceptance() -> None:
    observer = ControlledObserver()
    session = GameLaunchSession()
    post = MagicMock()
    session.observe(observer, post, start_timeout=2, interval=0.001)
    observer.steps.put(frozenset({ProcessIdentity(123, 42)}))
    observer.steps.put(frozenset())
    post.assert_not_called()
    session.dispatched(direct=False)
    assert session.done.wait(3)
    post.assert_called_once_with()


def test_post_failure_remains_observable() -> None:
    session = GameLaunchSession()
    session.dispatched(direct=True)
    session.exited(MagicMock(side_effect=OSError("post failed")))
    assert session.snapshot.state == GameLaunchState.FAILED
    assert session.snapshot.error == "post failed"


@pytest.mark.parametrize("runner", ["steam", "proton"])
def test_external_launch_does_not_use_wrapper_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runner: str
) -> None:
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=tmp_path,
        exe_names=["game.exe"],
        preferred_exe="loader.exe",
        steam_app_id="12345",
        launch_method=runner,
    )
    (tmp_path / "loader.exe").touch()
    observer = ControlledObserver()
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda _: plugin)
    monkeypatch.setattr(
        "dunamodmanager.core.services.game_launcher_service.GameProcessObserver",
        lambda *_a, **_kw: observer,
    )
    monkeypatch.setattr("webbrowser.open", lambda _url: True)
    hooks = MagicMock()
    hooks.run.return_value = []
    post_tool = object()
    repo = SimpleNamespace(
        get_pre_launch_tools=lambda _: [], get_post_launch_tools=lambda _: [post_tool]
    )
    monkeypatch.setattr(
        "dunamodmanager.core.services.game_launcher_service.GameHookService",
        lambda *_a: hooks,
    )
    proton = MagicMock()
    service = GameLauncherService(
        db=SimpleNamespace(tools=repo), tool_runner=MagicMock(), proton_service=proton
    )
    service.launch_game("test_game")
    assert hooks.run.call_count == 1
    if runner == "proton":
        assert proton.launch_proton_executable.call_args.kwargs["on_exit_callback"] is None
    observer.steps.put(frozenset({ProcessIdentity(123, 42)}))
    observer.steps.put(frozenset())
    service.wait_for_launch("test_game", timeout=3)
    assert service.get_launch_state("test_game").state == GameLaunchState.EXITED
    assert hooks.run.call_count == 2
    assert hooks.run.call_args.args[1] == [post_tool]
    service.close()


@pytest.mark.parametrize("runner", ["native", "direct"])
def test_owned_game_exit_runs_post_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runner: str
) -> None:
    game = tmp_path / "game"
    game.write_text("#!/bin/sh\nexit 0\n")
    game.chmod(0o755)
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=tmp_path,
        exe_names=["game"],
        launch_method=runner,
    )
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda _: plugin)
    monkeypatch.setattr(
        "dunamodmanager.core.services.game_launcher_service.config.logs_dir", tmp_path / "logs"
    )
    post = threading.Event()

    def run(_plugin, tools, *_a, **_kw):
        if tools:
            post.set()
        return []

    monkeypatch.setattr(
        "dunamodmanager.core.services.game_launcher_service.GameHookService",
        lambda *_a: SimpleNamespace(run=run),
    )
    repo = SimpleNamespace(
        get_pre_launch_tools=lambda _: [], get_post_launch_tools=lambda _: [object()]
    )
    service = GameLauncherService(db=SimpleNamespace(tools=repo), tool_runner=MagicMock())
    result = service.launch_game("test_game")
    assert result.pid is not None
    assert post.wait(3)
    service.wait_for_launch("test_game", timeout=3)
    assert service.get_launch_state("test_game").state == GameLaunchState.EXITED
    service.close()


def test_required_preparation_failure_prevents_game_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=tmp_path,
    )
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda _: plugin)
    monkeypatch.setattr(
        "dunamodmanager.core.services.game_launcher_service.GameHookService",
        lambda *_a: SimpleNamespace(run=MagicMock(side_effect=RuntimeError("required failure"))),
    )
    dispatch = MagicMock()
    monkeypatch.setattr("webbrowser.open", dispatch)
    repo = SimpleNamespace(
        get_pre_launch_tools=lambda _: [Tool("hook", "test_game", "Hook", "tool")]
    )
    service = GameLauncherService(db=SimpleNamespace(tools=repo), tool_runner=MagicMock())
    with pytest.raises(RuntimeError, match="required failure"):
        service.launch_game("test_game")
    dispatch.assert_not_called()
    assert service.get_launch_state("test_game").state == GameLaunchState.FAILED
    service.close()


def test_close_cancels_lifetime_and_rejects_new_launches(monkeypatch: pytest.MonkeyPatch) -> None:
    plugin = BaseGamePlugin(game_id="test_game", domain_name="test_game", display_name="Test Game")
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda _: plugin)
    service = GameLauncherService()
    session = GameLaunchSession()
    service._sessions["test_game"] = session
    service.close()
    callback = MagicMock()
    session.exited(callback)
    callback.assert_not_called()
    assert service.get_launch_state("test_game").state == GameLaunchState.CANCELLED
    with pytest.raises(RuntimeError, match="closed"):
        service.launch_game("test_game")


def test_native_loader_exit_does_not_trigger_post_hooks(tmp_path, monkeypatch):
    from dunamodmanager.core.plugins.models import LaunchTarget

    loader = tmp_path / "loader"
    loader.write_text("#!/bin/sh\nexit 0\n")
    loader.chmod(0o755)
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=tmp_path,
        exe_names=["actual_game"],
        launch_targets=[
            LaunchTarget(id="loader", name="Loader", runner="native", executable="loader")
        ],
    )
    observer = ControlledObserver()
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda _: plugin)
    monkeypatch.setattr(
        "dunamodmanager.core.services.game_launcher_service.GameProcessObserver",
        lambda *_a, **_kw: observer,
    )
    monkeypatch.setattr(
        "dunamodmanager.core.services.game_launcher_service.config.logs_dir", tmp_path / "logs"
    )
    service = GameLauncherService()
    reaped = threading.Event()
    original = service._start_reaper

    def start(proc, callback):
        def reap():
            callback()
            reaped.set()

        original(proc, reap)

    monkeypatch.setattr(service, "_start_reaper", start)
    try:
        service.launch_game("test_game")
        assert reaped.wait(15)
        assert service.get_launch_state("test_game").state == GameLaunchState.WAITING
        observer.steps.put(frozenset({ProcessIdentity(42, 123)}))
        observer.steps.put(frozenset())
        assert service.wait_for_launch("test_game", 15).state == GameLaunchState.EXITED
    finally:
        service.close()


def test_cancelled_preparation_never_dispatches_even_with_optional_hooks(tmp_path, monkeypatch):
    from concurrent.futures import CancelledError

    plugin = BaseGamePlugin(game_id="test_game", domain_name="test_game", display_name="Test Game")
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda _: plugin)
    monkeypatch.setattr(
        "dunamodmanager.core.services.game_launcher_service.GameHookService",
        lambda *_a: SimpleNamespace(run=MagicMock(side_effect=CancelledError())),
    )
    dispatch = MagicMock()
    monkeypatch.setattr("webbrowser.open", dispatch)
    repo = SimpleNamespace(
        get_pre_launch_tools=lambda _: [Tool("hook", "test_game", "Hook", "tool")]
    )
    service = GameLauncherService(db=SimpleNamespace(tools=repo), tool_runner=MagicMock())
    with pytest.raises(CancelledError):
        service.launch_game("test_game", optional_tool_ids=frozenset({"hook"}))
    dispatch.assert_not_called()
    assert service.get_launch_state("test_game").state == GameLaunchState.CANCELLED
    service.close()


def test_nonzero_direct_exit_fails_without_running_post_hooks(tmp_path, monkeypatch):
    game = tmp_path / "crashing_game"
    game.write_text("#!/bin/sh\nexit 139\n")
    game.chmod(0o755)
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=tmp_path,
        exe_names=["crashing_game"],
        launch_method="native",
    )
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda _: plugin)
    monkeypatch.setattr(
        "dunamodmanager.core.services.game_launcher_service.config.logs_dir", tmp_path / "logs"
    )
    post_called = threading.Event()

    def run(_plugin, tools, *_a, **_kw):
        if tools:
            post_called.set()
        return []

    monkeypatch.setattr(
        "dunamodmanager.core.services.game_launcher_service.GameHookService",
        lambda *_a: SimpleNamespace(run=run),
    )
    repo = SimpleNamespace(
        get_pre_launch_tools=lambda _: [], get_post_launch_tools=lambda _: [object()]
    )
    service = GameLauncherService(db=SimpleNamespace(tools=repo), tool_runner=MagicMock())
    service.launch_game("test_game")
    snapshot = service.wait_for_launch("test_game", timeout=3)
    assert snapshot.state == GameLaunchState.FAILED
    assert "139" in (snapshot.error or "")
    assert not post_called.is_set()
    service.close()


def test_cancelled_native_launch_preserves_prior_log_generations(tmp_path, monkeypatch):
    game = tmp_path / "game"
    game.write_text("#!/bin/sh\nexit 0\n")
    game.chmod(0o755)
    logs_dir = tmp_path / "logs"
    launch_dir = logs_dir / "launch"
    launch_dir.mkdir(parents=True)
    current_log = launch_dir / "test_game.log"
    older_log = launch_dir / "test_game.log.old"
    current_log.write_text("RECENT_GOOD_LOG\n", encoding="utf-8")
    older_log.write_text("OLDER_GOOD_LOG\n", encoding="utf-8")

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=tmp_path,
        exe_names=["game"],
        launch_method="native",
    )
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda _: plugin)
    monkeypatch.setattr(
        "dunamodmanager.core.services.game_launcher_service.config.logs_dir", logs_dir
    )
    cancel = threading.Event()
    cancel.set()
    service = GameLauncherService()
    with pytest.raises(InterruptedError):
        service.launch_game("test_game", cancel_event=cancel)
    assert current_log.read_text(encoding="utf-8") == "RECENT_GOOD_LOG\n"
    assert older_log.read_text(encoding="utf-8") == "OLDER_GOOD_LOG\n"
    service.close()
