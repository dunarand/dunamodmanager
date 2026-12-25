import errno
import hashlib
import logging
import os
import shutil
import stat
import tempfile
import threading
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from dunamodmanager.core.utils.fs import compute_file_sha256 as compute_file_sha256
from dunamodmanager.core.utils.fs import rename_without_replacing
from dunamodmanager.core.utils.timing import timed

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class DeployResult:
    """Metadata captured directly from a strategy deployment publication."""

    sha256: str | None = None
    dest_stat: os.stat_result | None = None
    symlink_target: str | None = None


def _temporary_prefix(destination: Path) -> str:
    # The candidate must have a different name even when the destination is absent.
    return ".dmm_deploy_" if not destination.name.startswith(".dmm_deploy_") else ".dmm_tmp_"


def _discard_temporary(temporary: Path, owned: os.stat_result) -> None:
    try:
        if os.path.samestat(temporary.lstat(), owned):
            temporary.unlink()
    except FileNotFoundError:
        return
    except OSError as err:
        logger.warning("Failed cleaning up temporary deployment entry %s: %s", temporary, err)


def _publish_link(
    source: Path, destination: Path, create_link: Callable[[Path, Path], None]
) -> None:
    prefix = _temporary_prefix(destination)
    for _ in range(10):
        temporary = destination.with_name(f"{prefix}{uuid.uuid4().hex}")
        try:
            create_link(source, temporary)
        except FileExistsError:
            continue
        break
    else:
        raise FileExistsError(errno.EEXIST, "Cannot reserve deployment link", destination)

    owned = temporary.lstat()
    try:
        os.replace(temporary, destination)
    finally:
        # A hardlink rename can be a no-op if both names are for the same inode.
        _discard_temporary(temporary, owned)


class _PathLockManager:
    """Thread-safe striped path locking manager to serialize concurrent file operations."""

    def __init__(self, num_stripes: int = 256) -> None:
        self._num_stripes = num_stripes
        self._stripes = [threading.Lock() for _ in range(num_stripes)]

    def lock(self, path: Path) -> threading.Lock:
        key = str(path)
        stripe_idx = hash(key) % self._num_stripes
        return self._stripes[stripe_idx]


_path_locks = _PathLockManager()


class DeploymentStrategy(ABC):
    """Abstract base class for deploying files from staging to game root."""

    @abstractmethod
    def deploy(
        self,
        source: Path,
        destination: Path,
        deployment_root: Path,
        deployment_root_resolved: Path | None = None,
        verified_dirs: set[Path] | None = None,
        source_verified: bool = False,
        *,
        allow_replace: bool = True,
        result: DeployResult | None = None,
    ) -> None:
        """Deploy source file to destination in deployment_root."""
        pass

    @abstractmethod
    def undeploy(
        self,
        destination: Path,
        deployment_root: Path,
        cleanup_parents: bool = True,
        deployment_root_resolved: Path | None = None,
    ) -> None:
        """Undeploy/remove destination file from deployment_root."""
        pass

    def cleanup_empty_parents(
        self, parent: Path, root: Path, root_resolved: Path | None = None
    ) -> None:
        """Walk up and prune empty parent directories up to deployment root."""
        self._cleanup_empty_parents(parent, root, root_resolved=root_resolved)

    @staticmethod
    def _validate_parent(parent: Path, root: Path, root_resolved: Path | None = None) -> None:
        """Reject escaping, traversing, or symlinked directories below the configured root."""
        parent_str = os.fspath(parent)
        root_str = os.fspath(root)
        sep = os.sep
        if parent_str == root_str:
            rel_parts: list[str] = []
        else:
            prefix = root_str if root_str.endswith(sep) else root_str + sep
            if parent_str.startswith(prefix):
                raw_parts = parent_str[len(prefix) :].split(sep)
                rel_parts = [p for p in raw_parts if p and p != "."]
            else:
                if not parent.is_relative_to(root):
                    raise ValueError(f"Destination parent {parent} is outside root {root}")
                rel_parts = list(parent.relative_to(root).parts)
        if ".." in rel_parts:
            raise ValueError(f"Destination parent {parent} is outside root {root}")
        try:
            try:
                root_st = os.lstat(root_str)
            except FileNotFoundError:
                root_st = None
            if root_st is not None and stat.S_ISLNK(root_st.st_mode):
                raise ValueError(f"Symlinked deployment root {root}")
            current = root_str.rstrip(sep) or sep
            for part in rel_parts:
                current = f"{current}{sep}{part}" if current != sep else f"{sep}{part}"
                try:
                    cur_st = os.lstat(current)
                except FileNotFoundError:
                    break
                if stat.S_ISLNK(cur_st.st_mode):
                    raise ValueError(f"Symlinked destination parent {current} below root {root}")
            if root_resolved is None:
                root_resolved = Path(os.path.realpath(root_str))
            if rel_parts and not (os.path.isabs(root_str) and os.path.isabs(parent_str)):
                if not parent.resolve().is_relative_to(root_resolved):
                    raise ValueError(f"Destination parent {parent} is outside root {root}")
        except RuntimeError as err:
            raise ValueError(f"Cannot resolve destination parent {parent}") from err

    def _prepare_destination_parent(
        self,
        destination: Path,
        root: Path,
        root_resolved: Path | None,
        verified_dirs: set[Path] | None,
    ) -> None:
        parent = destination.parent
        # A caller's previous checks cannot establish the live directory chain.
        self._validate_parent(parent, root, root_resolved)
        if verified_dirs is None or parent not in verified_dirs or not parent.is_dir():
            parent.mkdir(parents=True, exist_ok=True)
            if verified_dirs is not None:
                verified_dirs.add(parent)

    def _cleanup_empty_parents(
        self, parent: Path, root: Path, root_resolved: Path | None = None
    ) -> None:
        if root_resolved is None:
            try:
                root_resolved = root.resolve()
            except (OSError, RuntimeError) as e:
                logger.debug("Failed resolving cleanup root '%s': %s", root, e)
                return

        curr = parent
        while True:
            if curr == root or curr == root_resolved or curr == curr.parent:
                break
            try:
                self._validate_parent(curr, root, root_resolved)
            except (ValueError, OSError) as e:
                logger.debug("Containment check failed for '%s' against '%s': %s", curr, root, e)
                break

            try:
                curr.rmdir()
                curr = curr.parent
            except FileNotFoundError as e:
                logger.debug("Parent directory '%s' already removed: %s", curr, e)
                curr = curr.parent
            except OSError as e:
                logger.debug("Stopping upward directory cleanup at '%s': %s", curr, e)
                break

    @staticmethod
    def _ensure_executable_if_script(source: Path, destination: Path) -> None:
        """Ensures shell scripts have user executable permissions on disk."""
        if destination.name.endswith(".sh") and source.is_file():
            try:
                cur_mode = os.stat(source).st_mode
                if not (cur_mode & 0o100):
                    os.chmod(source, cur_mode | 0o755)
            except OSError as e:
                logger.debug(
                    "Failed setting executable permissions on source script %s: %s",
                    source,
                    e,
                )


class SymlinkStrategy(DeploymentStrategy):
    """Deploys files via symbolic links."""

    @timed("fs")
    def deploy(
        self,
        source: Path,
        destination: Path,
        deployment_root: Path,
        deployment_root_resolved: Path | None = None,
        verified_dirs: set[Path] | None = None,
        source_verified: bool = False,
        *,
        allow_replace: bool = True,
        result: DeployResult | None = None,
    ) -> None:
        if not source_verified and not source.exists():
            raise FileNotFoundError(f"Source path {source} does not exist.")

        with _path_locks.lock(destination):
            self._prepare_destination_parent(
                destination, deployment_root, deployment_root_resolved, verified_dirs
            )
            self._ensure_executable_if_script(source, destination)
            try:
                os.symlink(source, destination)
                if result is not None:
                    result.dest_stat = os.lstat(destination)
                    result.symlink_target = os.readlink(destination)
                logger.debug("Created symlink: %s -> %s", destination, source)
                return
            except FileExistsError:
                if destination.is_dir() and not destination.is_symlink():
                    raise IsADirectoryError(f"Cannot overwrite directory {destination}")
                if not allow_replace:
                    raise

                try:
                    _publish_link(source, destination, os.symlink)
                    if result is not None:
                        result.dest_stat = os.lstat(destination)
                        result.symlink_target = os.readlink(destination)
                    logger.debug("Created symlink: %s -> %s", destination, source)
                except OSError as e:
                    if e.errno == errno.EISDIR or (
                        destination.is_dir() and not destination.is_symlink()
                    ):
                        raise IsADirectoryError(f"Cannot overwrite directory {destination}") from e
                    raise

    @timed("fs")
    def undeploy(
        self,
        destination: Path,
        deployment_root: Path,
        cleanup_parents: bool = True,
        deployment_root_resolved: Path | None = None,
    ) -> None:
        with _path_locks.lock(destination):
            try:
                self._validate_parent(destination.parent, deployment_root, deployment_root_resolved)
                try:
                    os.unlink(destination)
                except (IsADirectoryError, PermissionError) as e:
                    logger.debug(
                        "Skipping unlinking directory destination '%s': %s", destination, e
                    )
                    return
                except FileNotFoundError:
                    logger.debug(
                        "Symlink destination '%s' was already unlinked or missing", destination
                    )
                if cleanup_parents:
                    self._cleanup_empty_parents(
                        destination.parent, deployment_root, deployment_root_resolved
                    )
            except OSError as e:
                logger.debug("Undeploy symlink '%s' handled: %s", destination, e)


class _WritableBytes(Protocol):
    def write(self, data: bytes | bytearray | memoryview, /) -> int: ...


class _HashingWriter:
    """File-like wrapper that computes a SHA-256 digest of bytes written through it."""

    def __init__(self, target: _WritableBytes) -> None:
        self._target = target
        self._hasher = hashlib.sha256()

    def write(self, data: bytes | bytearray | memoryview) -> int:
        written = self._target.write(data)
        self._hasher.update(data)
        return written

    def hexdigest(self) -> str:
        return self._hasher.hexdigest()

    def __getattr__(self, name: str) -> object:
        return getattr(self._target, name)


class CopyStrategy(DeploymentStrategy):
    """
    Deploys files by copying them. Used for mods/scripts that fail when
    symlinked (e.g. Cyber Engine Tweaks .lua scripts in Cyberpunk 2077).
    """

    def __init__(self, *, make_source_executable: bool = True) -> None:
        self._make_source_executable = make_source_executable

    @timed("fs")
    def deploy(
        self,
        source: Path,
        destination: Path,
        deployment_root: Path,
        deployment_root_resolved: Path | None = None,
        verified_dirs: set[Path] | None = None,
        source_verified: bool = False,
        *,
        allow_replace: bool = True,
        result: DeployResult | None = None,
    ) -> None:
        if not source_verified and not source.exists():
            raise FileNotFoundError(f"Source path {source} does not exist.")

        with _path_locks.lock(destination):
            self._prepare_destination_parent(
                destination, deployment_root, deployment_root_resolved, verified_dirs
            )
            if self._make_source_executable:
                self._ensure_executable_if_script(source, destination)
            if destination.exists() and destination.is_dir() and not destination.is_symlink():
                raise IsADirectoryError(f"Cannot overwrite directory {destination}")
            if not allow_replace and os.path.lexists(destination):
                raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(destination))

            try:
                output = tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=destination.parent,
                    prefix=_temporary_prefix(destination),
                    delete=False,
                )
                temporary = Path(output.name)
                owned = None
                published = False
                remove_temp_after_publish = False
                copied_sha256: str | None = None
                try:
                    with output:
                        fd = output.fileno()
                        owned = os.fstat(fd)
                        if stat.S_ISFIFO(source.stat().st_mode):
                            raise shutil.SpecialFileError(f"Cannot copy named pipe {source}")
                        hashing_output = _HashingWriter(output)
                        with source.open("rb") as input_file:
                            shutil.copyfileobj(input_file, hashing_output)
                            output.flush()
                            # Linux descriptor paths keep copystat on the files we opened.
                            shutil.copystat(
                                f"/proc/self/fd/{input_file.fileno()}", f"/proc/self/fd/{fd}"
                            )
                        copied_sha256 = hashing_output.hexdigest()
                        if destination.name.endswith(".sh"):
                            try:
                                cur_mode = os.fstat(fd).st_mode
                                if not (cur_mode & 0o100):
                                    os.fchmod(fd, cur_mode | 0o755)
                            except OSError as e:
                                logger.debug(
                                    "Could not make copied script %s executable: %s",
                                    destination,
                                    e,
                                )
                        owned = os.fstat(fd)
                    self._validate_parent(
                        destination.parent, deployment_root, deployment_root_resolved
                    )
                    if not os.path.samestat(temporary.lstat(), owned):
                        raise OSError(errno.ESTALE, "Temporary deployment entry changed", temporary)
                    if allow_replace:
                        os.replace(temporary, destination)
                    else:
                        try:
                            rename_without_replacing(temporary, destination)
                        except OSError as rename_err:
                            if rename_err.errno == errno.EEXIST:
                                raise FileExistsError(
                                    errno.EEXIST, os.strerror(errno.EEXIST), str(destination)
                                ) from rename_err
                            if rename_err.errno not in {
                                errno.ENOSYS,
                                errno.EINVAL,
                                errno.EOPNOTSUPP,
                            }:
                                raise
                            # Fallback to hardlink publication, which is atomic and never replaces.
                            os.link(temporary, destination)
                            remove_temp_after_publish = True
                    published = True
                    if result is not None:
                        result.sha256 = copied_sha256
                        result.dest_stat = owned
                finally:
                    if owned is not None and (not published or remove_temp_after_publish):
                        _discard_temporary(temporary, owned)
                logger.debug("Copied file: %s -> %s", source, destination)
            except OSError as e:
                if e.errno == errno.EISDIR or (
                    destination.is_dir() and not destination.is_symlink()
                ):
                    raise IsADirectoryError(f"Cannot overwrite directory {destination}") from e
                raise

    @timed("fs")
    def undeploy(
        self,
        destination: Path,
        deployment_root: Path,
        cleanup_parents: bool = True,
        deployment_root_resolved: Path | None = None,
    ) -> None:
        with _path_locks.lock(destination):
            try:
                self._validate_parent(destination.parent, deployment_root, deployment_root_resolved)
                if destination.is_dir() and not destination.is_symlink():
                    return
                if destination.is_symlink():
                    return
                destination.unlink(missing_ok=True)
                if cleanup_parents:
                    self._cleanup_empty_parents(
                        destination.parent, deployment_root, deployment_root_resolved
                    )
            except (FileNotFoundError, OSError) as e:
                logger.debug("Undeploy copy '%s' handled: %s", destination, e)


class IgnoreStrategy(DeploymentStrategy):
    """
    Ignores files during deployment. Used for documentation, readme files,
    previews, and archive extras so they remain in staging without being
    deployed to the game directory.
    """

    def deploy(
        self,
        source: Path,
        destination: Path,
        deployment_root: Path,
        deployment_root_resolved: Path | None = None,
        verified_dirs: set[Path] | None = None,
        source_verified: bool = False,
        *,
        allow_replace: bool = True,
        result: DeployResult | None = None,
    ) -> None:
        logger.debug("Ignoring non-deployable file: %s", source)

    def undeploy(
        self,
        destination: Path,
        deployment_root: Path,
        cleanup_parents: bool = True,
        deployment_root_resolved: Path | None = None,
    ) -> None:
        pass


class HardlinkStrategy(DeploymentStrategy):
    """
    Deploys files via hardlinks. Provides instant deployment with zero extra space
    and native file compatibility.
    """

    @timed("fs")
    def deploy(
        self,
        source: Path,
        destination: Path,
        deployment_root: Path,
        deployment_root_resolved: Path | None = None,
        verified_dirs: set[Path] | None = None,
        source_verified: bool = False,
        *,
        allow_replace: bool = True,
        result: DeployResult | None = None,
    ) -> None:
        if not source_verified and not source.exists():
            raise FileNotFoundError(f"Source path {source} does not exist.")

        with _path_locks.lock(destination):
            self._prepare_destination_parent(
                destination, deployment_root, deployment_root_resolved, verified_dirs
            )
            self._ensure_executable_if_script(source, destination)
            if destination.exists() and destination.is_dir() and not destination.is_symlink():
                raise IsADirectoryError(f"Cannot overwrite directory {destination}")

            if not allow_replace:
                try:
                    os.link(source, destination)
                    if result is not None:
                        result.dest_stat = os.lstat(destination)
                    logger.debug("Created hardlink: %s -> %s", destination, source)
                    return
                except OSError as e:
                    if e.errno == errno.EISDIR or (
                        destination.is_dir() and not destination.is_symlink()
                    ):
                        raise IsADirectoryError(f"Cannot overwrite directory {destination}") from e
                    if e.errno == errno.EXDEV:
                        logger.warning(
                            "Cannot hardlink across devices (%s -> %s). Cross-device link error.",
                            source,
                            destination,
                        )
                    raise

            # If destination already points to the exact same source file, deployment is a no-op
            try:
                if (
                    destination.is_file()
                    and not destination.is_symlink()
                    and os.path.samefile(source, destination)
                ):
                    if result is not None:
                        result.dest_stat = os.lstat(destination)
                    logger.debug(
                        "Destination %s already hardlinked to source %s", destination, source
                    )
                    return
            except OSError as e:
                logger.debug(
                    "Failed checking samefile for '%s' and '%s': %s", source, destination, e
                )

            try:
                _publish_link(source, destination, os.link)
                if result is not None:
                    result.dest_stat = os.lstat(destination)
                logger.debug("Created hardlink: %s -> %s", destination, source)
            except OSError as e:
                if e.errno == errno.EISDIR or (
                    destination.is_dir() and not destination.is_symlink()
                ):
                    raise IsADirectoryError(f"Cannot overwrite directory {destination}") from e
                if e.errno == errno.EXDEV:
                    logger.warning(
                        "Cannot hardlink across devices (%s -> %s). Cross-device link error.",
                        source,
                        destination,
                    )
                raise

    @timed("fs")
    def undeploy(
        self,
        destination: Path,
        deployment_root: Path,
        cleanup_parents: bool = True,
        deployment_root_resolved: Path | None = None,
    ) -> None:
        with _path_locks.lock(destination):
            try:
                self._validate_parent(destination.parent, deployment_root, deployment_root_resolved)
                try:
                    os.unlink(destination)
                except (IsADirectoryError, PermissionError) as e:
                    logger.debug(
                        "Skipping unlinking directory destination '%s': %s", destination, e
                    )
                    return
                except FileNotFoundError:
                    logger.debug(
                        "Hardlink destination '%s' was already unlinked or missing", destination
                    )
                if cleanup_parents:
                    self._cleanup_empty_parents(
                        destination.parent, deployment_root, deployment_root_resolved
                    )
            except (FileNotFoundError, OSError) as e:
                logger.debug("Undeploy hardlink '%s' handled: %s", destination, e)
