"""Read-only Linux game process identity observations for launch lifecycles."""

from __future__ import annotations

import os
from copy import copy
from dataclasses import dataclass
from pathlib import Path

from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.paths import find_proton_prefix


class ProcessObservationError(RuntimeError):
    """The game lifetime cannot safely be inferred from the available process data."""


@dataclass(frozen=True)
class ProcessIdentity:
    """A Linux process incarnation, resistant to PID reuse."""

    pid: int
    start_time: int


class GameProcessObserver:
    """Match configured executable paths, never a process basename or substring.

    Native binaries are matched by /proc/exe. Wine processes require a full
    executable argv path plus matching Steam identity or the resolved prefix.
    Only the current user's processes are considered. Namespaces that conceal
    process identity are unsupported and must not be treated as observed exit.
    Polling can miss a game that starts and exits entirely between observations;
    callers must report a start timeout rather than run post-game hooks then.
    """

    def __init__(
        self,
        plugin: BaseGamePlugin,
        steam_app_id: str | int | None = None,
        *,
        proc_root: Path = Path("/proc"),
    ) -> None:
        if not plugin.deployment_root:
            raise ProcessObservationError("Game process observation requires a game root")
        root = Path(plugin.deployment_root).absolute()
        names = list(plugin.exe_names)
        if not names and plugin.preferred_exe:
            names.append(plugin.preferred_exe)
        if not names:
            raise ProcessObservationError("Game process observation requires game executables")
        paths: set[Path] = set()
        for name in names:
            relative = Path(name)
            if relative.is_absolute() or ".." in relative.parts:
                raise ProcessObservationError("Game executable must be relative to game root")
            paths.add(root / relative)
            if (root / "Game" / relative).is_file():
                paths.add(root / "Game" / relative)
        if any(not path.parent.resolve().is_relative_to(root.resolve()) for path in paths):
            raise ProcessObservationError("Game executable parent is outside game root")
        self._native_paths = {path.resolve() for path in paths if path.suffix.lower() != ".exe"}
        self._windows_paths = {
            str(path).casefold() for path in paths if path.suffix.lower() == ".exe"
        }
        self._app_id = str(steam_app_id or plugin.steam_app_id or "")
        context = copy(plugin)
        context.steam_app_id = self._app_id or None
        self._prefix = find_proton_prefix(context, allow_simulation=False)
        self._proc_root = proc_root
        self._baseline_hidden: set[ProcessIdentity] = set()
        self._baseline_complete = False

    @staticmethod
    def _stat(entry: Path) -> tuple[str, int]:
        # comm can contain spaces and parentheses; fields after its last ')' start at state.
        fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
        return fields[0], int(fields[19])

    def _windows_match(self, entry: Path, executable: Path) -> bool:
        argv = (
            (entry / "cmdline").read_bytes().decode("utf-8", errors="surrogateescape").split("\0")
        )
        candidates = argv[:1]
        if executable.name in {"wine", "wine64", "wine-preloader", "wine64-preloader"}:
            candidates += argv[1:2]
        matches = False
        for argument in candidates:
            candidate = argument.replace("\\", "/")
            if len(candidate) >= 3 and candidate[1:3] == ":/":
                if self._prefix is None:
                    continue
                drive = self._prefix / "dosdevices" / f"{candidate[0].lower()}:"
                if not drive.is_symlink():
                    continue
                drive_root = drive.resolve(strict=True)
                mapped = Path(os.path.abspath(drive_root / candidate[3:]))
                if not mapped.resolve().is_relative_to(drive_root):
                    continue
                candidate = str(mapped)
            if candidate.casefold() in self._windows_paths:
                matches = True
                break
        if not matches:
            return False
        environment = dict(
            part.split("=", 1)
            for part in (entry / "environ")
            .read_bytes()
            .decode("utf-8", errors="surrogateescape")
            .split("\0")
            if "=" in part
        )
        ids = {environment[key] for key in ("SteamAppId", "SteamGameId") if environment.get(key)}
        if ids and self._app_id:
            return ids == {self._app_id}
        prefix = environment.get("WINEPREFIX")
        return bool(prefix and self._prefix and Path(prefix).resolve() == self._prefix.resolve())

    def capture(self) -> frozenset[ProcessIdentity]:
        """Return currently observable game process incarnations or raise on uncertainty."""
        found: set[ProcessIdentity] = set()
        try:
            entries = list(self._proc_root.iterdir())
        except OSError as error:
            raise ProcessObservationError("Cannot enumerate game processes") from error
        for entry in entries:
            if not entry.name.isdigit():
                continue
            identity = None
            try:
                if entry.stat().st_uid != os.getuid():
                    continue
                state, start_time = self._stat(entry)
                identity = ProcessIdentity(int(entry.name), start_time)
                if state in {"Z", "X"}:
                    continue
                # A running binary can be unlinked; /proc/exe then has a deleted suffix.
                executable = Path(os.readlink(entry / "exe").removesuffix(" (deleted)"))
                matches = executable in self._native_paths
                if not matches and self._windows_paths:
                    matches = self._windows_match(entry, executable)
                if matches:
                    if identity in self._baseline_hidden:
                        raise ProcessObservationError(
                            "A previously hidden game was already running"
                        )
                    current_state, current_start = self._stat(entry)
                    if current_start == start_time and current_state not in {"Z", "X"}:
                        found.add(ProcessIdentity(int(entry.name), start_time))
            except FileNotFoundError, ProcessLookupError:
                continue
            except PermissionError as error:
                # Sandboxed processes owned by this user may deny ptrace reads.
                # Only baseline incarnations may be excluded; a newly hidden
                # process could be the game and makes lifetime inference unsafe.
                if identity is not None and not self._baseline_complete:
                    self._baseline_hidden.add(identity)
                elif identity not in self._baseline_hidden:
                    raise ProcessObservationError(f"Cannot inspect process {entry.name}") from error
            except (OSError, ValueError, IndexError) as error:
                raise ProcessObservationError(f"Cannot inspect process {entry.name}") from error
        self._baseline_complete = True
        return frozenset(found)
