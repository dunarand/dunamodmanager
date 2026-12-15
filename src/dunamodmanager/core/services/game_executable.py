"""Authorization for executables selected by the game launcher and onboarding."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from dunamodmanager.core.config import config
from dunamodmanager.core.plugins.models import DeploymentManifest
from dunamodmanager.core.utils.strings import extract_mod_uid_from_staging_dir_name

if TYPE_CHECKING:
    from dunamodmanager.core.plugins.base import BaseGamePlugin


@dataclass(frozen=True)
class LaunchExecutable:
    """Keep the logical loader path alongside the regular file it authorizes."""

    path: Path
    resolved: Path
    identity: tuple[int, int]
    may_set_mode: bool = False

    @classmethod
    def capture(cls, path: Path, *, may_set_mode: bool = False) -> LaunchExecutable:
        resolved = path.resolve(strict=True)
        info = resolved.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise PermissionError(f"Launch executable is not a regular file: {path}")
        return cls(path, resolved, (info.st_dev, info.st_ino), may_set_mode)

    def check_current(self) -> None:
        if self != self.capture(self.path, may_set_mode=self.may_set_mode):
            raise PermissionError(f"Launch executable changed during preparation: {self.path}")

    def ensure_owner_executable(self) -> bool:
        """Set the owner execute bit on the verified inode, without following links."""
        self.check_current()
        if not self.may_set_mode:
            raise PermissionError(f"Permission change is not authorized for {self.path}")
        if self.resolved.stat().st_mode & stat.S_IXUSR:
            return True

        # Pin each directory before opening the next component. O_NOFOLLOW on
        # the leaf alone would still let a replaced parent redirect the open.
        directory_flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
        directory = os.open(self.resolved.anchor, directory_flags)
        try:
            for part in self.resolved.parts[1:-1]:
                child = os.open(part, directory_flags, dir_fd=directory)
                os.close(directory)
                directory = child
            fd = os.open(
                self.resolved.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory
            )
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != self.identity:
                    raise PermissionError(f"Launch executable changed before chmod: {self.path}")
                if not info.st_mode & stat.S_IXUSR:
                    if info.st_uid != os.geteuid() or info.st_nlink != 1:
                        raise PermissionError(f"Cannot change permissions on {self.path}")
                    os.fchmod(fd, stat.S_IMODE(info.st_mode) | stat.S_IXUSR)
            finally:
                os.close(fd)
        finally:
            os.close(directory)
        return True


def authorize_game_executable(plugin: BaseGamePlugin, path: Path) -> LaunchExecutable:
    """Allow a game-local file or the current source of its recorded deployment link."""
    if not plugin.deployment_root:
        raise PermissionError(f"No game root authorizes {path}")
    root = Path(os.path.abspath(plugin.deployment_root))
    if not path.is_relative_to(root):
        raise PermissionError(f"Launch executable is outside the game root: {path}")
    relative = path.relative_to(root)
    game_root = root.resolve(strict=True)
    parent = path.parent.resolve(strict=True)
    executable = LaunchExecutable.capture(path, may_set_mode=True)
    if parent.is_relative_to(game_root) and executable.resolved.is_relative_to(game_root):
        return executable
    if (
        parent == game_root / relative.parent
        and path.is_symlink()
        and _is_managed_link(plugin, executable, relative)
    ):
        return executable
    raise PermissionError(f"Launch executable is outside the game or its deployment: {path}")


def _is_managed_link(
    plugin: BaseGamePlugin, executable: LaunchExecutable, destination: Path
) -> bool:
    staging = Path(
        os.path.abspath(
            plugin.staging_root or config.get_game_staging_dir(plugin.game_id, create=False)
        )
    )
    staging_root = staging.resolve()
    if not executable.resolved.is_relative_to(staging_root):
        return False
    relative = executable.resolved.relative_to(staging_root)
    if len(relative.parts) < 2:
        return False
    package = staging_root / relative.parts[0]
    uid = extract_mod_uid_from_staging_dir_name(package.name)
    if not uid:
        return False
    manifest = DeploymentManifest.load(package / ".dmm_manifest.json")
    if manifest is None or manifest.mod_uid != uid:
        return False
    link = Path(os.path.abspath(executable.path.parent / executable.path.readlink()))
    for record in manifest.deployed_files:
        if (
            record.target_root == "game_root"
            and record.rel_path == destination.as_posix()
            and record.strategy == "symlink"
            and not record.overridden_by
        ):
            source = package / (record.source_rel_path or record.rel_path)
            if (
                link in (source, staging / source.relative_to(staging_root))
                and not source.is_symlink()
                and source.parent.resolve(strict=True) == source.parent
                and source.resolve(strict=True) == executable.resolved
            ):
                return True
    return False
