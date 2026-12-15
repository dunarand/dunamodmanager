"""Process identity observation without installed games or Steam state."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.services.game_process_observer import (
    GameProcessObserver,
    ProcessIdentity,
    ProcessObservationError,
)


def plugin(root: Path, executable: str = "game.exe") -> BaseGamePlugin:
    return BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=root,
        exe_names=[executable],
        steam_app_id="1234",
    )


def process(
    root: Path,
    pid: int,
    executable: Path,
    argv: list[str],
    *,
    app_id: str = "1234",
    start: int = 100,
    state: str = "S",
) -> Path:
    entry = root / str(pid)
    entry.mkdir(exist_ok=True)
    (entry / "stat").write_text(f"{pid} (a process (name)) {state} " + "0 " * 18 + str(start))
    (entry / "exe").symlink_to(executable)
    (entry / "cmdline").write_bytes(("\0".join(argv) + "\0").encode())
    (entry / "environ").write_bytes(f"SteamAppId={app_id}\0".encode())
    return entry


def test_windows_requires_exact_path_and_game_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc = tmp_path / "proc"
    proc.mkdir()
    root = tmp_path / "game"
    root.mkdir()
    wine = tmp_path / "wine64-preloader"
    wine.touch()
    prefix = tmp_path / "prefix"
    drives = prefix / "dosdevices"
    drives.mkdir(parents=True)
    (drives / "z:").symlink_to("/")
    (drives / "r:").symlink_to(root)
    monkeypatch.setattr(
        "dunamodmanager.core.services.game_process_observer.find_proton_prefix",
        lambda *a, **kw: prefix,
    )
    path = str(root / "game.exe")
    process(proc, 1, wine, ["Z:" + path.replace("/", "\\")])
    process(proc, 2, wine, [str(tmp_path / "unrelated" / "game.exe")])
    process(proc, 3, wine, [path], app_id="9999")
    process(proc, 4, wine, ["editor", "--search", path])
    process(proc, 5, wine, [path + ".backup"])
    process(proc, 6, wine, ["game.exe"])
    process(proc, 7, wine, [r"R:\game.exe"])
    process(proc, 8, wine, [r"Q:\game.exe"])
    observed = GameProcessObserver(plugin(root), proc_root=proc).capture()
    assert observed == {ProcessIdentity(1, 100), ProcessIdentity(7, 100)}


def test_loader_is_not_game_and_zombie_is_exit(tmp_path: Path) -> None:
    proc = tmp_path / "proc"
    proc.mkdir()
    wine = tmp_path / "wine64-preloader"
    wine.touch()
    game = plugin(tmp_path)
    game.preferred_exe = "loader.exe"
    process(proc, 1, wine, [str(tmp_path / "loader.exe")])
    process(proc, 2, wine, [str(tmp_path / "game.exe")], state="Z")
    assert GameProcessObserver(game, proc_root=proc).capture() == frozenset()


def test_start_time_distinguishes_reused_pid(tmp_path: Path) -> None:
    proc = tmp_path / "proc"
    proc.mkdir()
    binary = tmp_path / "game"
    binary.touch()
    entry = process(proc, 42, binary, [str(binary)])
    observer = GameProcessObserver(plugin(tmp_path, "game"), proc_root=proc)
    before = observer.capture()
    assert before == {ProcessIdentity(42, 100)}
    (entry / "stat").write_text("42 (game) S " + "0 " * 18 + "101")
    assert observer.capture() == {ProcessIdentity(42, 101)}
    assert not before.intersection(observer.capture())


def test_unavailable_and_corrupted_observations_are_errors(tmp_path: Path) -> None:
    observer = GameProcessObserver(plugin(tmp_path), proc_root=tmp_path / "missing")
    with pytest.raises(ProcessObservationError):
        observer.capture()
    proc = tmp_path / "proc"
    proc.mkdir()
    binary = tmp_path / "game"
    binary.touch()
    entry = process(proc, 1, binary, [str(binary)])
    (entry / "stat").write_text("corrupt")
    with pytest.raises(ProcessObservationError):
        GameProcessObserver(plugin(tmp_path), proc_root=proc).capture()


def test_real_native_process_has_exact_identity_until_exit(tmp_path: Path) -> None:
    binary = tmp_path / "test_game"
    shutil.copy2("/usr/bin/cat", binary)
    observer = GameProcessObserver(plugin(tmp_path, binary.name))
    assert observer.capture() == frozenset()
    with subprocess.Popen([str(binary)], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL) as child:
        try:
            observed = observer.capture()
            assert len(observed) == 1
            assert next(iter(observed)).pid == child.pid
            assert observer.capture() == observed
        finally:
            assert child.stdin is not None
            child.stdin.close()
            child.wait(timeout=5)
    assert observer.capture() == frozenset()


def test_unlinked_native_binary_remains_observable_until_exit(tmp_path: Path) -> None:
    binary = tmp_path / "test_game"
    shutil.copy2("/usr/bin/cat", binary)
    observer = GameProcessObserver(plugin(tmp_path, binary.name))
    with subprocess.Popen([str(binary)], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL) as child:
        try:
            observed = observer.capture()
            assert len(observed) == 1
            binary.unlink()
            assert observer.capture() == observed
        finally:
            assert child.stdin is not None
            child.stdin.close()
            child.wait(timeout=5)
    assert observer.capture() == frozenset()


def test_inaccessible_baseline_is_not_adopted_and_new_uncertainty_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    proc = tmp_path / "proc"
    proc.mkdir()
    binary = tmp_path / "game"
    binary.touch()
    entry = process(proc, 42, binary, [str(binary)])
    real_readlink = os.readlink
    blocked = {entry / "exe"}

    def readlink(path):
        if Path(path) in blocked:
            raise PermissionError("hidden")
        return real_readlink(path)

    monkeypatch.setattr(os, "readlink", readlink)
    observer = GameProcessObserver(plugin(tmp_path, "game"), proc_root=proc)
    assert not observer.capture()
    assert not observer.capture()
    blocked.clear()
    with pytest.raises(ProcessObservationError, match="already running"):
        observer.capture()
    blocked.add(entry / "exe")
    (entry / "stat").write_text("42 (game) S " + "0 " * 18 + "101")
    with pytest.raises(ProcessObservationError, match="Cannot inspect"):
        observer.capture()
