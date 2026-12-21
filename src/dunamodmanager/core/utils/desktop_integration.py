"""Refresh per-user desktop integration from a managed installation."""

from __future__ import annotations

import logging
import os
import shlex
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from dunamodmanager.core.utils.atomic_io import atomic_write_text

logger = logging.getLogger(__name__)
_APP_ID = "com.github.dunarand.dunamodmanager"
_LAUNCHER_MARKER = "# DMM_MANAGED_LAUNCHER v1"


def _quoted_argument(value: str) -> str:
    # xdg-open's generic launcher treats unnecessary quotes as literal characters.
    if value and all(char.isascii() and (char.isalnum() or char in "/._-") for char in value):
        return value
    return '"' + "".join("\\" + char if char in '\\"$`' else char for char in value) + '"'


def _keyfile_string(value: str) -> str:
    return (
        value.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    )


@contextmanager
def _snapshot(path: Path) -> Iterator[Path]:
    """Keep a same-filesystem preimage for atomic restoration on failure."""
    path.parent.mkdir(parents=True, exist_ok=True)
    parent = path.parent.stat()
    directory = Path(tempfile.mkdtemp(prefix=".dmm-integration-", dir=path.parent))
    original = directory / "original"
    retain_backup = False
    try:
        if path.is_symlink() or path.is_file():
            shutil.copy2(path, original, follow_symlinks=False)
        elif path.exists():
            raise OSError(f"Expected a regular file or link at {path}")
        completed = False
        try:
            yield directory
            completed = True
        finally:
            if not completed:
                retain_backup = True
                if not os.path.samestat(parent, path.parent.stat()):
                    raise OSError(f"Parent of {path} changed during desktop refresh")
                if os.path.lexists(original):
                    os.replace(original, path)
                else:
                    path.unlink(missing_ok=True)
                retain_backup = False
    finally:
        # Leave the preimage available if restoration itself failed.
        if retain_backup:
            logger.error("Desktop integration recovery directory retained at %s", directory)
        else:
            try:
                if os.path.samestat(parent, path.parent.stat()):
                    shutil.rmtree(directory)
            except OSError as err:
                logger.warning("Could not clean up desktop snapshot %s: %s", directory, err)


_DBUS_RELOAD_COMMANDS: tuple[list[str], ...] = (
    [
        "busctl",
        "--user",
        "call",
        "org.freedesktop.DBus",
        "/org/freedesktop/DBus",
        "org.freedesktop.DBus",
        "ReloadConfig",
    ],
    [
        "gdbus",
        "call",
        "--session",
        "--dest",
        "org.freedesktop.DBus",
        "--object-path",
        "/org/freedesktop/DBus",
        "--method",
        "org.freedesktop.DBus.ReloadConfig",
    ],
    [
        "dbus-send",
        "--session",
        "--print-reply",
        "--dest=org.freedesktop.DBus",
        "/org/freedesktop/DBus",
        "org.freedesktop.DBus.ReloadConfig",
    ],
)


def _reload_dbus_session_config() -> None:
    """Ask the active session D-Bus daemon to rescan user service definitions."""
    for command in _DBUS_RELOAD_COMMANDS:
        if not shutil.which(command[0]):
            continue
        try:
            subprocess.run(command, capture_output=True, check=True, timeout=15)
            return
        except (OSError, subprocess.SubprocessError) as err:
            logger.debug("Session D-Bus config reload failed via %s: %s", command[0], err)


def _refresh_caches(applications: Path, theme: Path) -> None:
    for command in (
        ["update-desktop-database", str(applications)],
        ["gtk-update-icon-cache", "-f", "-t", str(theme)],
    ):
        if shutil.which(command[0]):
            try:
                subprocess.run(command, capture_output=True, check=True, timeout=15)
            except (OSError, subprocess.SubprocessError) as err:
                logger.warning("Desktop cache refresh failed for %s: %s", command[0], err)
    _reload_dbus_session_config()


@contextmanager
def refresh_desktop_integration(source: Path, data_home: Path) -> Iterator[None]:
    """Render the active release and retain rollback copies through the caller's commit."""
    share = source / "share"
    interpreter = str(source / ".venv/bin/python")
    applications = data_home / "applications"
    desktop_name = f"{_APP_ID}.desktop"
    desktop = (share / f"{desktop_name}.in").read_text(encoding="utf-8")
    desktop = desktop.replace(
        "@VENV_PYTHON@", _keyfile_string(_quoted_argument(interpreter.replace("%", "%%")))
    )
    desktop = desktop.replace("@PROJECT_DIR@", _keyfile_string(str(source)))
    service = Path("dbus-1/services") / f"{_APP_ID}.service"
    service_template = share / f"{service}.in"
    icon = Path("icons/hicolor/scalable/apps") / f"{_APP_ID}.svg"
    icon_source = share / icon
    files = {applications / desktop_name: desktop}
    if service_template.is_file():
        dbus = service_template.read_text(encoding="utf-8")
        files[data_home / service] = dbus.replace("@VENV_PYTHON@", _quoted_argument(interpreter))
    if icon_source.is_file():
        files[data_home / icon] = icon_source.read_text(encoding="utf-8")
    launcher = Path.home() / ".local/bin/dmm"
    config = Path(os.environ.get("XDG_CONFIG_HOME", ""))
    if not config.is_absolute():
        config = Path.home() / ".config"

    with ExitStack() as snapshots:
        for target, content in files.items():
            snapshots.enter_context(_snapshot(target))
            atomic_write_text(target, content)
        if icon_source.is_file():
            for name in ("dunamodmanager.svg", "dmm.svg"):
                alias = (data_home / icon).with_name(name)
                temporary = snapshots.enter_context(_snapshot(alias)) / "link"
                temporary.symlink_to(icon.name)
                os.replace(temporary, alias)

        if not launcher.is_symlink() and launcher.is_file():
            with launcher.open("rb") as stream:
                owned = any(line.rstrip(b"\n") == _LAUNCHER_MARKER.encode() for line in stream)
            if owned:
                snapshots.enter_context(_snapshot(launcher))
                atomic_write_text(
                    launcher,
                    f"#!/usr/bin/env bash\n{_LAUNCHER_MARKER}\n"
                    f'exec {shlex.quote(interpreter)} -m dunamodmanager.cli "$@"\n',
                    mode=(launcher.stat().st_mode & 0o777) | 0o100,
                )

        if shutil.which("xdg-mime"):
            # xdg-mime can write through existing mimeapps.list symlinks.
            mime_paths = [config / "mimeapps.list", applications / "mimeapps.list"]
            writable_targets: list[Path] = []
            for mime_path in mime_paths:
                if mime_path.is_symlink():
                    try:
                        resolved = mime_path.resolve()
                    except OSError:
                        continue
                    if resolved.is_file() and os.access(resolved.parent, os.W_OK):
                        writable_targets.append(resolved)
            for path in dict.fromkeys([*writable_targets, *mime_paths]):
                snapshots.enter_context(_snapshot(path))
            for scheme in ("nxm", "ror2mm"):
                mime = f"x-scheme-handler/{scheme}"
                query = subprocess.run(
                    ["xdg-mime", "query", "default", mime],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                previous = query.stdout.strip() if query.returncode == 0 else ""
                backup = data_home / "dunamodmanager" / f".prev_{scheme}_handler"
                if previous and previous != desktop_name and not os.path.lexists(backup):
                    snapshots.enter_context(_snapshot(backup))
                    atomic_write_text(backup, previous)
                subprocess.run(
                    ["xdg-mime", "default", desktop_name, mime],
                    check=True,
                    capture_output=True,
                    timeout=15,
                )

        yield

    _refresh_caches(applications, data_home / "icons/hicolor")
