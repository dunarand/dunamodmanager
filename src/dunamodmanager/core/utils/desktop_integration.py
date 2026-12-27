"""Refresh per-user desktop integration from a managed installation."""

from __future__ import annotations

import logging
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from dunamodmanager.core.utils.atomic_io import atomic_write_text
from dunamodmanager.core.utils.xdg import xdg_config_home

logger = logging.getLogger(__name__)
_APP_ID = "com.github.dunarand.dunamodmanager"
_LAUNCHER_MARKER = "# DMM_MANAGED_LAUNCHER v1"
_SNAPSHOT_PREFIX = ".dmm-integration-"
_ALLOWED_SNAPSHOT_ENTRIES = frozenset({"original", "link"})


def _validate_no_control_chars(value: str, label: str) -> None:
    """Reject ASCII control characters (including newlines, CR, and NUL) in desktop values."""
    if any(ord(char) < 0x20 or char == "\x7f" for char in value):
        raise ValueError(f"{label} contains forbidden control characters")


def _read_share_file(source_root: Path, candidate: Path) -> str:
    """Read a regular non-symlink file contained strictly inside ``source_root``."""
    if candidate.is_symlink():
        raise ValueError(f"Refusing symlinked desktop integration source: {candidate}")
    st = os.lstat(candidate)
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Expected regular file for desktop integration source: {candidate}")
    resolved = candidate.resolve(strict=True)
    if not resolved.is_relative_to(source_root):
        raise ValueError(f"Desktop integration source escapes installation root: {candidate}")
    return resolved.read_text(encoding="utf-8")


def _quoted_argument(value: str) -> str:
    _validate_no_control_chars(value, "Desktop command argument")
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


def cleanup_stale_desktop_snapshots(data_home: Path) -> int:
    """Remove orphaned desktop integration snapshot directories left by abrupt exits.

    Callers should hold the shared installation lock so active refresh snapshots
    are never touched. Returns the number of snapshot directories removed.
    """
    config_home = xdg_config_home()
    directories = (
        data_home / "applications",
        data_home / "dbus-1/services",
        data_home / "icons/hicolor/scalable/apps",
        data_home / "dunamodmanager",
        Path.home() / ".local/bin",
        config_home,
    )
    removed = 0
    seen: set[Path] = set()
    for parent in directories:
        try:
            if not parent.exists() or parent.is_symlink() or not parent.is_dir():
                continue
            resolved_parent = parent.resolve()
            if resolved_parent in seen:
                continue
            seen.add(resolved_parent)
            parent_stat = resolved_parent.stat()
            for entry in list(resolved_parent.iterdir()):
                if not entry.name.startswith(_SNAPSHOT_PREFIX):
                    continue
                if entry.is_symlink() or not entry.is_dir():
                    continue
                try:
                    children = list(entry.iterdir())
                    if any(
                        child.name not in _ALLOWED_SNAPSHOT_ENTRIES
                        or (child.is_dir() and not child.is_symlink())
                        for child in children
                    ):
                        logger.warning(
                            "Preserving unexpected desktop integration snapshot %s", entry
                        )
                        continue
                    if not os.path.samestat(parent_stat, resolved_parent.stat()):
                        break
                    shutil.rmtree(entry)
                    removed += 1
                except OSError as err:
                    logger.warning("Could not remove stale desktop snapshot %s: %s", entry, err)
        except OSError as err:
            logger.debug("Skipping desktop snapshot scan for %s: %s", parent, err)
    return removed


@contextmanager
def _ensure_icon_alias(icon: Path, name: str) -> Iterator[None]:
    """Mirror install.sh's ownership witness without replacing personal aliases."""
    alias = icon.with_name(name)
    witness = icon.with_name(f".{icon.name}.{name}")
    if os.path.lexists(alias) or os.path.lexists(witness):
        yield
        return
    witness.symlink_to(icon.name)
    identity = witness.lstat()
    completed = False
    try:
        os.link(witness, alias, follow_symlinks=False)
        yield
        completed = True
    finally:
        if not completed:
            for path in (alias, witness):
                try:
                    if os.path.samestat(identity, path.lstat()):
                        path.unlink()
                except FileNotFoundError:
                    continue


@contextmanager
def refresh_desktop_integration(source: Path, data_home: Path) -> Iterator[None]:
    """Render the active release and retain rollback copies through the caller's commit."""
    _validate_no_control_chars(str(source), "Installation source path")
    source_root = source.resolve()
    share = source / "share"
    interpreter = str(source / ".venv/bin/python")
    _validate_no_control_chars(interpreter, "Virtual environment interpreter path")
    applications = data_home / "applications"
    desktop_name = f"{_APP_ID}.desktop"
    desktop = _read_share_file(source_root, share / f"{desktop_name}.in")
    desktop = desktop.replace(
        "@VENV_PYTHON@", _keyfile_string(_quoted_argument(interpreter.replace("%", "%%")))
    )
    desktop = desktop.replace("@PROJECT_DIR@", _keyfile_string(str(source)))
    service = Path("dbus-1/services") / f"{_APP_ID}.service"
    service_template = share / f"{service}.in"
    icon = Path("icons/hicolor/scalable/apps") / f"{_APP_ID}.svg"
    icon_source = share / icon
    # A personal AppImage or its manager can own this ID. Preserve its desktop
    # entry and associations while still updating our managed CLI launcher.
    entry = applications / desktop_name
    managed_desktop = not os.path.lexists(entry) or (
        not entry.is_symlink()
        and entry.is_file()
        and re.search(rb"^Exec=.* -m dunamodmanager\.cli(?:\s|$)", entry.read_bytes(), re.MULTILINE)
        is not None
    )
    files = {entry: desktop} if managed_desktop else {}
    if not managed_desktop:
        logger.info("Preserving independently managed desktop entry %s", entry)

    if managed_desktop and os.path.lexists(service_template):
        dbus = _read_share_file(source_root, service_template)
        files[data_home / service] = dbus.replace("@VENV_PYTHON@", _quoted_argument(interpreter))
    has_icon = managed_desktop and os.path.lexists(icon_source)
    if has_icon:
        files[data_home / icon] = _read_share_file(source_root, icon_source)
    launcher = Path.home() / ".local/bin/dmm"
    config = xdg_config_home()
    cleanup_stale_desktop_snapshots(data_home)

    with ExitStack() as snapshots:
        for target, content in files.items():
            if target.is_symlink():
                logger.warning("Preserving symlinked desktop integration file %s", target)
                continue
            snapshots.enter_context(_snapshot(target))
            atomic_write_text(target, content, mode=0o644)
        if has_icon and not (data_home / icon).is_symlink():
            for name in ("dunamodmanager.svg", "dmm.svg"):
                snapshots.enter_context(_ensure_icon_alias(data_home / icon, name))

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

        if managed_desktop and shutil.which("xdg-mime"):
            mime_env = {
                **os.environ,
                "XDG_DATA_HOME": str(data_home),
                "XDG_CONFIG_HOME": str(config),
            }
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
                    env=mime_env,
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
                    env=mime_env,
                )

        yield

    _refresh_caches(applications, data_home / "icons/hicolor")
