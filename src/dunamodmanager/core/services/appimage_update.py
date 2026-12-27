"""Replace a user-approved portable AppImage without modifying the running inode."""

from __future__ import annotations

import fcntl
import hashlib
import logging
import os
import platform
import re
import secrets
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from dunamodmanager.core.constants.app import APP_NAME
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.utils.fs import exchange_paths, rename_without_replacing

logger = logging.getLogger(__name__)
IMAGE_LIMIT = 256 * 1024 * 1024


@dataclass(frozen=True)
class ImageAsset:
    url: str
    size: int
    sha256: str


@dataclass(frozen=True)
class Replacement:
    backup: Path
    durable: bool


def _identity(info: os.stat_result) -> str:
    return f"{info.st_dev}:{info.st_ino}:{info.st_size}:{int(info.st_mtime)}:{int(info.st_ctime)}"


def eligible_image() -> Path | None:
    """Called off the main loop. AppRun records the runtime identity before Python starts."""
    path = Path(os.environ.get("APPIMAGE", ""))
    if (
        not path.is_absolute()
        or os.environ.get("DMM_APPIMAGE") != "1"
        or os.environ.get("DMM_EXTERNAL_UPDATES") == "1"
        or not os.environ.get("DMM_IMAGE_ID")
        or platform.machine() != "x86_64"
        or Path(sys.executable).parent != Path(os.environ.get("APPDIR", "")) / "usr/bin"
    ):
        return None
    try:
        info = path.lstat()
        parent = path.parent.stat()
        if (
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and info.st_uid == parent.st_uid == os.geteuid() != 0
            and not (parent.st_mode | info.st_mode) & 0o022
            and not info.st_mode & 0o6000
            and path.resolve(strict=True) == path
            and _identity(info) == os.environ["DMM_IMAGE_ID"]
            and os.access(path.parent, os.W_OK | os.X_OK)
            and os.access(path, os.R_OK | os.X_OK)
        ):
            return path
    except OSError:
        logger.debug("Cannot inspect AppImage", exc_info=True)
    return None


def _probe(fd: int, version: str) -> None:
    # Never reuse the running extraction, home, session bus or bundled loader environment.
    with tempfile.TemporaryDirectory() as temp:
        result = subprocess.run(
            [f"/proc/self/fd/{fd}", "--version"],
            pass_fds=(fd,),
            cwd=temp,
            env={
                "HOME": temp,
                "TMPDIR": temp,
                "PATH": "/usr/bin:/bin",
                "APPIMAGE_EXTRACT_AND_RUN": "1",
                "LC_ALL": "C.UTF-8",
            },
            capture_output=True,
            timeout=60,
            check=True,
        )
        if not result.stdout.strip().startswith(f"{APP_NAME} {version} (".encode()):
            raise ValueError(translate("app_update.image_probe_failed"))


def _download(
    output: BinaryIO,
    response: BinaryIO,
    asset: ImageAsset,
    progress: Callable[[str, float], None] | None,
) -> None:
    message = translate("app_update.downloading_package")
    while chunk := response.read(1024 * 1024):
        if output.tell() + len(chunk) > min(asset.size, IMAGE_LIMIT):
            raise ValueError(translate("app_update.package_too_large"))
        output.write(chunk)
        if progress:
            progress(message, 0.8 * output.tell() / asset.size)
    if output.tell() != asset.size:
        raise ValueError(translate("app_update.digest_mismatch"))
    output.flush()
    output.seek(0)
    header = output.read(20)
    if header[:6] != b"\x7fELF\x02\x01" or header[8:11] != b"AI\x02" or header[18:20] != b">\x00":
        raise ValueError(translate("app_update.invalid_asset"))


_PREVIOUS = "user.dunamodmanager.previous"


def _receipt(info: os.stat_result) -> str:
    return f".dmm-{info.st_ino}-{info.st_size}-{info.st_mtime_ns}.receipt"


def _record_backup(
    directory: int, fd: int, token: str, info: os.stat_result
) -> tuple[str, os.stat_result] | None:
    record = f"{token}:{info.st_dev}:{info.st_ino}:{info.st_mtime_ns}".encode()
    try:
        os.setxattr(fd, _PREVIOUS, record)
        return None
    except OSError:
        # The receipt belongs to the incoming inode, so a failed swap cannot
        # overwrite the running image's record. Never replace a preexisting file.
        name = _receipt(os.fstat(fd))
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        with os.fdopen(os.open(name, flags, 0o600, dir_fd=directory), "wb") as stream:
            created = os.fstat(stream.fileno())
            try:
                stream.write(record)
                stream.flush()
                os.fsync(stream.fileno())
            except OSError:
                if _same(directory, name, created):
                    os.unlink(name, dir_fd=directory)
                raise
        return name, created


def _prune_previous(directory: int, live: int) -> None:
    """Only retire the last backup on a subsequent successful upgrade."""
    try:
        receipt = None
        try:
            record = os.getxattr(live, _PREVIOUS)
        except OSError:
            name = _receipt(os.fstat(live))
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(name, flags, dir_fd=directory), "rb") as stream:
                receipt = os.fstat(stream.fileno())
                if (
                    not stat.S_ISREG(receipt.st_mode)
                    or receipt.st_uid != os.geteuid()
                    or receipt.st_nlink != 1
                    or receipt.st_mode & 0o022
                ):
                    return
                record = stream.read(128)
        match = re.fullmatch(rb"([0-9a-f]{32}):([0-9]{1,20}):([0-9]{1,20}):([0-9]{1,20})", record)
        if not match:
            return
        name = f".dmm-{match[1].decode('ascii')}.previous"
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if (
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.geteuid()
            and info.st_nlink == 1
            and (info.st_dev, info.st_ino, info.st_mtime_ns) == tuple(map(int, match.groups()[1:]))
        ):
            os.unlink(name, dir_fd=directory)
            if receipt is not None:
                receipt_name = _receipt(os.fstat(live))
                if _same(directory, receipt_name, receipt):
                    os.unlink(receipt_name, dir_fd=directory)
    except OSError:
        logger.debug("No removable previous AppImage backup", exc_info=True)


def _same(directory: int, name: str, info: os.stat_result) -> bool:
    current = os.stat(name, dir_fd=directory, follow_symlinks=False)
    return os.path.samestat(current, info)


def replace_image(
    path: Path,
    asset: ImageAsset,
    response: BinaryIO,
    version: str,
    progress: Callable[[str, float], None] | None,
) -> Replacement:
    """Serialize DMM writers on the old inode. Other managers must be disabled."""
    if eligible_image() != path:
        raise ValueError(translate("app_update.image_changed"))
    directory = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with os.fdopen(
            os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory), "rb"
        ) as live:
            try:
                fcntl.flock(live, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ValueError(translate("app_update.lock_busy")) from exc
            original = os.fstat(live.fileno())
            if _identity(original) != os.environ.get("DMM_IMAGE_ID"):
                raise ValueError(translate("app_update.image_changed"))
            outcome = _install(directory, original, path, asset, response, version, progress)
            if outcome.durable:
                _prune_previous(directory, live.fileno())
            return outcome
    finally:
        os.close(directory)


def _install(
    directory: int,
    original: os.stat_result,
    path: Path,
    asset: ImageAsset,
    response: BinaryIO,
    version: str,
    progress: Callable[[str, float], None] | None,
) -> Replacement:
    token = secrets.token_hex(16)
    stage = f".dmm-{token}.part"
    backup = path.with_name(f".dmm-{token}.previous")
    committed = False
    receipt = None
    parent = Path(f"/proc/self/fd/{directory}")
    fd = os.open(stage, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    candidate = os.fstat(fd)
    try:
        with os.fdopen(fd, "w+b") as output:
            _download(output, response, asset, progress)
            candidate = os.fstat(fd)
        if progress:
            progress(translate("app_update.image_verifying"), 0.9)
        with os.fdopen(
            os.open(stage, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory), "rb"
        ) as verified:
            current = os.fstat(verified.fileno())
            if not os.path.samestat(current, candidate) or current.st_nlink != 1:
                raise ValueError(translate("app_update.image_changed"))
            # Verify the actual closed writer's output before executing those bytes.
            if hashlib.file_digest(verified, "sha256").hexdigest() != asset.sha256:
                raise ValueError(translate("app_update.digest_mismatch"))
            if os.fstat(verified.fileno()).st_ctime_ns != current.st_ctime_ns:
                raise ValueError(translate("app_update.image_changed"))
            os.fchmod(verified.fileno(), original.st_mode & 0o755)
            current = os.fstat(verified.fileno())
            _probe(verified.fileno(), version)
            if (
                not _same(directory, stage, current)
                or os.fstat(verified.fileno()).st_ctime_ns != current.st_ctime_ns
            ):
                raise ValueError(translate("app_update.image_changed"))
            receipt = _record_backup(directory, verified.fileno(), token, original)
            # Reserve the eventual backup name without modifying the running inode.
            # A hard link to the original would strand it with two links if killed.
            rename_without_replacing(parent / stage, parent / backup.name)
            stage = backup.name
            renamed = os.fstat(verified.fileno())
            if renamed.st_mtime_ns != current.st_mtime_ns or renamed.st_nlink != 1:
                raise ValueError(translate("app_update.image_changed"))
            os.fsync(verified.fileno())
            os.fsync(directory)
            if (
                eligible_image() != path
                or not os.path.samestat(path.parent.stat(), os.fstat(directory))
                or not _same(directory, path.name, original)
                or path.lstat().st_ctime_ns != original.st_ctime_ns
                or not _same(directory, stage, current)
                or os.fstat(verified.fileno()).st_ctime_ns != renamed.st_ctime_ns
            ):
                raise ValueError(translate("app_update.image_changed"))
            # Swap both names in one operation. Never drop the prior executable,
            # even on interruption between the syscall and Python's next line.
            exchange_paths(parent / stage, parent / path.name)
            committed = True
            if not _same(directory, stage, original) or not _same(directory, path.name, candidate):
                # A non-cooperating writer raced the swap. Undo only our own install.
                if _same(directory, path.name, candidate):
                    exchange_paths(parent / stage, parent / path.name)
                    committed = False
                raise ValueError(translate("app_update.image_changed"))
        try:
            os.fsync(directory)
        except OSError:
            logger.exception("AppImage replaced but directory sync failed")
            return Replacement(backup, durable=False)
        return Replacement(backup, durable=True)
    finally:
        if not committed:
            try:
                if receipt is not None and _same(directory, *receipt):
                    os.unlink(receipt[0], dir_fd=directory)
                if _same(directory, stage, candidate):
                    os.unlink(stage, dir_fd=directory)
            except OSError:
                logger.warning("Could not clean up %s", stage, exc_info=True)
