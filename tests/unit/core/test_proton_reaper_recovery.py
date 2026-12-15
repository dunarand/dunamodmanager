"""Dispatch recovery when a Proton wrapper cannot acquire its reaper thread."""

import subprocess
import sys
from pathlib import Path

import pytest

from dunamodmanager.core.services.proton.execution import ProtonExecutionService


def test_failed_reaper_start_reaps_owned_child_and_closes_log(tmp_path, monkeypatch):
    service = ProtonExecutionService()
    log_path = tmp_path / "launch.log"
    handle = log_path.open("wb")
    children = []
    popen = subprocess.Popen

    def spawn(command, **kwargs):
        child = popen(command, **kwargs)
        children.append(child)
        return child

    def fail_start(_thread):
        raise RuntimeError("Cannot start reaper")

    monkeypatch.setattr(
        service,
        "build_proton_command",
        lambda **_: [sys.executable, "-c", "import signal; signal.pause()"],
    )
    monkeypatch.setattr(service, "build_launch_environment", lambda *_a, **_kw: {})
    monkeypatch.setattr(service, "rotate_and_open_launch_log", lambda *_: (log_path, handle))
    monkeypatch.setattr("dunamodmanager.core.services.proton.execution.subprocess.Popen", spawn)
    monkeypatch.setattr(
        "dunamodmanager.core.services.proton.execution.threading.Thread.start", fail_start
    )
    try:
        with pytest.raises(RuntimeError, match="Cannot start reaper"):
            service.launch_proton_executable(
                "test_game",
                "12345",
                Path(sys.executable),
                working_dir=tmp_path,
                require_initialized_prefix=False,
            )

        assert len(children) == 1
        assert children[0].poll() is not None
        assert children[0].wait(timeout=3) != 0
        assert handle.closed
        assert not service.is_running("test_game")
        assert service.get_running_process("test_game") is None
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=3)
        handle.close()
