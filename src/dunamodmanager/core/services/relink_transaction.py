"""Filesystem containment, backups, and recovery journals shared by relink operations."""

import errno
import hashlib
import json
import logging
import os
import shutil
import stat
import time
import uuid
from collections.abc import Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.staging import build_staging_index
from dunamodmanager.core.utils.atomic_io import atomic_write_json

logger = logging.getLogger(__name__)

HARDLINK_FALLBACK_ERRNOS = frozenset({errno.EXDEV, errno.EPERM, errno.EOPNOTSUPP, errno.EMLINK})
RELINK_TXN_PREFIX = ".dmm_relink_txn_"
RELINK_PENDING_DB_PREFIX = ".dmm_relink_pending_db_"
RELINK_RECOVERY_PREFIX = ".dmm_relink_recovery_"
_EVIDENCE_HASH_CHUNK_SIZE = 1024 * 1024
_active_txn_paths: ContextVar[frozenset[Path]] = ContextVar(
    "dmm_active_relink_txn_paths", default=frozenset()
)
_independent_backup_mode: ContextVar[bool] = ContextVar(
    "dmm_independent_backup_mode", default=False
)


class InterruptedRecoveryError(RuntimeError):
    """Raised when interrupted relink recovery cannot safely complete or clear a journal."""


@contextmanager
def independent_entry_backup_scope(enabled: bool = True) -> Generator[None, None, None]:
    """Force regular-file backups created via create_entry_backup to use distinct inodes."""
    token = _independent_backup_mode.set(enabled)
    try:
        yield
    finally:
        _independent_backup_mode.reset(token)


@contextmanager
def active_relink_txn_scope(txn_path: Path | None) -> Generator[None, None, None]:
    """Exclude an in-flight transaction's own journal from nested recovery scans."""
    if txn_path is None:
        yield
        return
    try:
        resolved = txn_path.resolve()
    except OSError:
        resolved = txn_path
    token = _active_txn_paths.set(_active_txn_paths.get() | {resolved})
    try:
        yield
    finally:
        _active_txn_paths.reset(token)


def _hash_regular_file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    fd_owned = True
    try:
        with os.fdopen(fd, "rb") as fh:
            fd_owned = False
            while True:
                chunk = fh.read(_EVIDENCE_HASH_CHUNK_SIZE)
                if not chunk:
                    break
                digest.update(chunk)
    finally:
        if fd_owned:
            os.close(fd)
    return digest.hexdigest()


def capture_entry_evidence(path: Path) -> dict[str, Any]:
    """Capture filesystem identity and content digest for a live entry or missing path."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return {"kind": "missing"}
    if stat.S_ISLNK(st.st_mode):
        return {
            "kind": "symlink",
            "link_target": os.readlink(path),
            "st_dev": st.st_dev,
            "st_ino": st.st_ino,
            "st_size": st.st_size,
            "st_mtime_ns": st.st_mtime_ns,
        }
    if stat.S_ISREG(st.st_mode):
        return {
            "kind": "file",
            "st_dev": st.st_dev,
            "st_ino": st.st_ino,
            "st_size": st.st_size,
            "st_mtime_ns": st.st_mtime_ns,
            "sha256": _hash_regular_file_sha256(path),
        }
    return {
        "kind": "other",
        "st_mode": st.st_mode,
        "st_dev": st.st_dev,
        "st_ino": st.st_ino,
    }


def entry_matches_evidence(
    path: Path,
    evidence: Mapping[str, Any] | None,
    *,
    strict_identity: bool = True,
) -> bool:
    """Return True when path matches recorded filesystem identity and content evidence."""
    if not isinstance(evidence, Mapping):
        return False
    kind = evidence.get("kind")
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return kind == "missing"
    except OSError as err:
        logger.debug("Failed inspecting %s against recorded evidence: %s", path, err)
        return False
    if kind == "missing":
        return False
    if kind == "symlink":
        if not stat.S_ISLNK(st.st_mode):
            return False
        try:
            if os.readlink(path) != evidence.get("link_target"):
                return False
        except OSError as err:
            logger.debug("Failed reading symlink target for %s: %s", path, err)
            return False
        if strict_identity:
            for field_name, actual in (
                ("st_dev", st.st_dev),
                ("st_ino", st.st_ino),
                ("st_mtime_ns", st.st_mtime_ns),
            ):
                if field_name in evidence and actual != evidence[field_name]:
                    return False
        return True
    if kind == "file":
        if not stat.S_ISREG(st.st_mode):
            return False
        if "st_size" in evidence and st.st_size != evidence["st_size"]:
            return False
        if strict_identity:
            for field_name, actual in (
                ("st_dev", st.st_dev),
                ("st_ino", st.st_ino),
                ("st_mtime_ns", st.st_mtime_ns),
            ):
                if field_name in evidence and actual != evidence[field_name]:
                    return False
        expected_sha = evidence.get("sha256")
        if isinstance(expected_sha, str) and expected_sha:
            try:
                if _hash_regular_file_sha256(path) != expected_sha:
                    return False
            except OSError as err:
                logger.debug("Failed hashing %s against recorded evidence: %s", path, err)
                return False
        return True
    return False


@dataclass(slots=True)
class CompoundRelinkTxnContext:
    """Coordinates pre-persisted SQLite state with filesystem relink journal recovery."""

    op_id: str
    txn_path: Path
    db_rollback: dict[str, Any]
    anchor_dir_resolved: Path
    entered_executor: bool = False
    retain_txn_journal: bool = False

    def remove_journal(self) -> None:
        verify_journal_parent(self.txn_path, self.anchor_dir_resolved)
        self.txn_path.unlink(missing_ok=True)

    def finalize_committed_journal(self) -> bool:
        """Remove or durably mark a journal committed after a DB-only mutation.

        Returns True when the journal is finalized (removed or marked committed) or
        when the anchor directory was relocated outside the expected staging path.
        Raises OSError when the journal resides in the real anchor directory and can
        neither be removed nor marked committed, so the caller can roll back SQLite.
        """
        try:
            verify_journal_parent(self.txn_path, self.anchor_dir_resolved)
        except (OSError, ValueError) as verify_err:
            logger.warning(
                "Skipping finalization of relocated order txn journal %s: %s",
                self.txn_path,
                verify_err,
            )
            return True
        try:
            self.txn_path.unlink(missing_ok=True)
            return True
        except OSError as unlink_err:
            logger.warning(
                "Failed removing completed txn journal %s (%s); marking committed",
                self.txn_path,
                unlink_err,
            )
            committed_payload = {
                "version": 2,
                "op_id": self.op_id,
                "state": "committed",
                "recorded_at": time.time(),
                "staging_dirs": [str(self.txn_path.parent)],
            }
            verify_journal_parent(self.txn_path, self.anchor_dir_resolved)
            atomic_write_json(self.txn_path, committed_payload, indent=2)
            return True


def create_compound_txn_context(
    game_name: str,
    game_domain: str,
    db_rollback: dict[str, Any],
    *,
    preferred_dirs: Sequence[Path] | None = None,
) -> CompoundRelinkTxnContext | None:
    """Write an initial relink txn journal capturing prior DB state before SQLite mutation."""
    plugin = plugin_registry.find_plugin(game_name) or plugin_registry.find_plugin(game_domain)
    if not plugin or not plugin.deployment_root or not plugin.deployment_root.exists():
        return None
    if not getattr(plugin.deploy_order, "enabled", False):
        return None

    anchor_dir: Path | None = None
    for cand in preferred_dirs or ():
        if cand is not None and cand.exists() and cand.is_dir() and not cand.is_symlink():
            anchor_dir = cand
            break
    if anchor_dir is None:
        try:
            staging_idx = build_staging_index(game_domain)
            for cand in staging_idx.all_dirs:
                if cand.exists() and cand.is_dir() and not cand.is_symlink():
                    anchor_dir = cand
                    break
        except Exception as err:
            logger.debug("Failed resolving staging index for compound txn journal: %s", err)

    if anchor_dir is None:
        return None

    anchor_dir_resolved = anchor_dir.resolve()
    op_id = uuid.uuid4().hex[:12]
    txn_path = anchor_dir / f"{RELINK_TXN_PREFIX}{op_id}.json"
    initial_payload = build_relink_journal_payload(
        op_id=op_id,
        staging_dirs=[anchor_dir],
        db_rollback=db_rollback,
    )
    verify_journal_parent(txn_path, anchor_dir_resolved)
    atomic_write_json(txn_path, initial_payload, indent=2)
    return CompoundRelinkTxnContext(
        op_id=op_id,
        txn_path=txn_path,
        db_rollback=db_rollback,
        anchor_dir_resolved=anchor_dir_resolved,
    )


def build_relink_journal_payload(
    *,
    op_id: str,
    staging_dirs: Sequence[Path | str],
    target_roots: Sequence[tuple[Path, Path]] | None = None,
    temp_files: Sequence[Path | str] = (),
    entry_backups: Sequence[tuple[Path | str, Path | str] | Mapping[str, Any]] = (),
    new_only_targets: Sequence[Path | str | Mapping[str, Any]] = (),
    manifest_backups: Sequence[dict[str, Any]] = (),
    created_dirs: Sequence[Path | str] = (),
    db_rollback: dict[str, Any] | None = None,
    version: int = 1,
) -> dict[str, Any]:
    """Build the canonical .dmm_relink_txn_*.json journal payload."""
    serialized_backups: list[dict[str, Any]] = []
    for entry in entry_backups:
        if isinstance(entry, Mapping):
            serialized_backups.append(dict(entry))
        else:
            target, backup = entry
            serialized_backups.append({"target_path": str(target), "backup_path": str(backup)})

    serialized_new_only: list[str | dict[str, Any]] = []
    for entry in new_only_targets:
        if isinstance(entry, Mapping):
            serialized_new_only.append(dict(entry))
        else:
            serialized_new_only.append(str(entry))

    payload: dict[str, Any] = {
        "version": version,
        "op_id": op_id,
        "recorded_at": time.time(),
        "staging_dirs": [str(sd) for sd in staging_dirs],
    }
    if target_roots is not None:
        payload["target_roots"] = [
            {"root": str(root), "resolved": str(resolved)} for root, resolved in target_roots
        ]
    payload["temp_files"] = [str(p) for p in temp_files]
    payload["entry_backups"] = serialized_backups
    payload["new_only_targets"] = serialized_new_only
    payload["manifest_backups"] = list(manifest_backups)
    payload["created_dirs"] = [str(d) for d in created_dirs]
    if db_rollback:
        payload["db_rollback"] = db_rollback
    return payload


def relink_sibling_temp_path(target_path: Path, op_id: str, index: int, suffix: str) -> Path:
    """Build a bounded-length hidden sibling path in target_path.parent."""
    prefix = f".dmm_relink_{op_id}_{index:04d}_"
    max_base_bytes = max(16, 240 - len(prefix.encode("utf-8")) - len(suffix.encode("utf-8")))
    raw_base = target_path.name.encode("utf-8")
    if len(raw_base) > max_base_bytes:
        safe_base = raw_base[:max_base_bytes].decode("utf-8", errors="ignore")
    else:
        safe_base = target_path.name
    return target_path.parent / f"{prefix}{safe_base}{suffix}"


def _evidence_from_stat_and_hash(
    st: os.stat_result, *, link_target: str | None = None, sha256: str | None = None
) -> dict[str, Any]:
    if stat.S_ISLNK(st.st_mode):
        return {
            "kind": "symlink",
            "link_target": link_target,
            "st_dev": st.st_dev,
            "st_ino": st.st_ino,
            "st_size": st.st_size,
            "st_mtime_ns": st.st_mtime_ns,
        }
    if stat.S_ISREG(st.st_mode):
        return {
            "kind": "file",
            "st_dev": st.st_dev,
            "st_ino": st.st_ino,
            "st_size": st.st_size,
            "st_mtime_ns": st.st_mtime_ns,
            "sha256": sha256,
        }
    return {
        "kind": "other",
        "st_mode": st.st_mode,
        "st_dev": st.st_dev,
        "st_ino": st.st_ino,
    }


def create_entry_backup(live_path: Path, backup_path: Path) -> None:
    """Snapshot live_path to sibling backup_path without removing live_path.

    Inside independent_entry_backup_scope(True), regular files are copied to a
    distinct inode and synced to disk so subsequent in-place edits cannot mutate
    the backup.
    """
    independent_copy = _independent_backup_mode.get()
    backup_path.unlink(missing_ok=True)
    st = os.lstat(live_path)
    if stat.S_ISLNK(st.st_mode):
        os.symlink(os.readlink(live_path), backup_path)
        return
    if stat.S_ISREG(st.st_mode):
        if not independent_copy:
            try:
                os.link(live_path, backup_path)
                return
            except OSError as e:
                if e.errno not in HARDLINK_FALLBACK_ERRNOS:
                    raise
        copy_complete = False
        try:
            if independent_copy:
                with open(live_path, "rb") as src_fh, open(backup_path, "wb") as dst_fh:
                    shutil.copyfileobj(src_fh, dst_fh, length=_EVIDENCE_HASH_CHUNK_SIZE)
                    dst_fh.flush()
                    os.fsync(dst_fh.fileno())
                shutil.copystat(live_path, backup_path)
            else:
                shutil.copy2(live_path, backup_path)
            copy_complete = True
        finally:
            if not copy_complete:
                backup_path.unlink(missing_ok=True)
        return
    raise IsADirectoryError(f"Cannot back up non-file entry '{live_path}'")


def create_entry_backup_with_evidence(
    live_path: Path, backup_path: Path
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Snapshot live_path to backup_path and return (original_evidence, backup_evidence).

    Reuses stat/readlink metadata and hashes hardlinked regular files once (or
    streams the hash during independent copies) while recording identical evidence
    fields to separate capture_entry_evidence calls.
    """
    independent_copy = _independent_backup_mode.get()
    backup_path.unlink(missing_ok=True)
    st = os.lstat(live_path)
    if stat.S_ISLNK(st.st_mode):
        link_target = os.readlink(live_path)
        os.symlink(link_target, backup_path)
        bak_st = os.lstat(backup_path)
        return (
            _evidence_from_stat_and_hash(st, link_target=link_target),
            _evidence_from_stat_and_hash(bak_st, link_target=link_target),
        )
    if stat.S_ISREG(st.st_mode):
        if not independent_copy:
            try:
                os.link(live_path, backup_path)
                sha = _hash_regular_file_sha256(live_path)
                bak_st = os.lstat(backup_path)
                return (
                    _evidence_from_stat_and_hash(st, sha256=sha),
                    _evidence_from_stat_and_hash(bak_st, sha256=sha),
                )
            except OSError as e:
                if e.errno not in HARDLINK_FALLBACK_ERRNOS:
                    raise
        copy_complete = False
        try:
            digest = hashlib.sha256()
            with open(live_path, "rb") as src_fh, open(backup_path, "wb") as dst_fh:
                while chunk := src_fh.read(_EVIDENCE_HASH_CHUNK_SIZE):
                    digest.update(chunk)
                    dst_fh.write(chunk)
                if independent_copy:
                    dst_fh.flush()
                    os.fsync(dst_fh.fileno())
            shutil.copystat(live_path, backup_path)
            copy_complete = True
        finally:
            if not copy_complete:
                backup_path.unlink(missing_ok=True)
        sha = digest.hexdigest()
        bak_st = os.lstat(backup_path)
        bak_sha = (
            sha
            if (bak_st.st_dev == st.st_dev and bak_st.st_ino == st.st_ino)
            else _hash_regular_file_sha256(backup_path)
        )
        return (
            _evidence_from_stat_and_hash(st, sha256=sha),
            _evidence_from_stat_and_hash(bak_st, sha256=bak_sha),
        )
    raise IsADirectoryError(f"Cannot back up non-file entry '{live_path}'")


def replace_entry_handling_same_inode(source_path: Path, target_path: Path) -> None:
    """Replace target_path with source_path, unlinking source_path for same-inode hardlinks.

    On POSIX, rename(old, new) is a kernel no-op without unlinking old when both
    paths are hardlinks to the same inode. When both non-symlink entries already
    reference the exact same (st_dev, st_ino), unlinking source_path completes
    replacement without leaving a stale sibling link behind.
    """
    s_st = os.lstat(source_path)
    if not stat.S_ISLNK(s_st.st_mode):
        try:
            t_st = os.lstat(target_path)
        except FileNotFoundError:
            t_st = None
        if (
            t_st is not None
            and not stat.S_ISLNK(t_st.st_mode)
            and s_st.st_dev == t_st.st_dev
            and s_st.st_ino == t_st.st_ino
        ):
            source_path.unlink()
            return
    os.replace(source_path, target_path)


def restore_backup_entry(backup_path: Path, target_path: Path) -> None:
    """Restore sibling backup_path onto target_path, handling POSIX same-inode links."""
    replace_entry_handling_same_inode(backup_path, target_path)


def verify_contained_parent_chain(
    dest_parent: Path,
    root_dir: Path,
    root_resolved: Path,
    *,
    kind: str = "Destination",
    root_label: str = "target root",
    allow_missing: bool = False,
    created_dirs: list[Path] | None = None,
    verified_live_cache: dict[tuple[Path, str], tuple[tuple[int, ...], Path]] | None = None,
) -> Path:
    """Verify parent directories under root_dir live via lstat, creating missing ones."""
    sep = os.sep
    root_str = os.fspath(root_dir).rstrip(sep) or sep
    parent_str = os.fspath(dest_parent).rstrip(sep) or sep
    rel_parts: tuple[str, ...] | None = None
    if parent_str == root_str:
        rel_parts = ()
    elif root_str == sep and parent_str.startswith(sep):
        tail_parts = parent_str[1:].split(sep) if len(parent_str) > 1 else []
        if "." not in tail_parts and ".." not in tail_parts and "" not in tail_parts:
            rel_parts = tuple(tail_parts)
    elif parent_str.startswith(root_str + sep):
        tail_parts = parent_str[len(root_str) + 1 :].split(sep)
        if "." not in tail_parts and ".." not in tail_parts and "" not in tail_parts:
            rel_parts = tuple(tail_parts)
    if rel_parts is None:
        try:
            rel_parts = dest_parent.relative_to(root_dir).parts
        except ValueError:
            raise ValueError(
                f"{kind} parent '{dest_parent}' escapes {root_label} '{root_dir}'"
            ) from None

    if ".." in rel_parts:
        raise ValueError(f"{kind} parent '{dest_parent}' escapes {root_label} '{root_dir}'")

    try:
        root_st = os.lstat(root_str)
    except FileNotFoundError:
        raise FileNotFoundError(
            f"Missing {root_label} directory '{root_dir}' for {kind.lower()}"
        ) from None
    if root_label == "staging directory":
        if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
            raise ValueError(f"Staging directory '{root_dir}' is not a real directory")
    elif not stat.S_ISDIR(root_st.st_mode) and not stat.S_ISLNK(root_st.st_mode):
        raise ValueError(f"{root_label.capitalize()} '{root_dir}' is not a directory")
    sig_parts: list[int] = [root_st.st_mode, root_st.st_dev, root_st.st_ino]

    missing_chain: list[Path] = []
    missing_start_idx = len(rel_parts)
    missing_seen = False
    base_prefix = "" if root_str == sep else root_str
    curr_str = root_str
    deepest_str = root_str
    for idx, part in enumerate(rel_parts):
        curr_str = f"{base_prefix}{sep}{part}" if idx == 0 else f"{curr_str}{sep}{part}"
        try:
            st = os.lstat(curr_str)
        except FileNotFoundError:
            if not allow_missing:
                raise FileNotFoundError(
                    f"Missing {kind.lower()} parent directory '{curr_str}' "
                    f"under {root_label} '{root_dir}'"
                ) from None
            if not missing_seen:
                missing_seen = True
                missing_start_idx = idx
            missing_chain.append(Path(curr_str))
            continue
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(
                f"{kind} parent '{curr_str}' under {root_label} '{root_dir}' must not be a symlink"
            )
        if not stat.S_ISDIR(st.st_mode):
            raise ValueError(
                f"{kind} parent '{curr_str}' under {root_label} '{root_dir}' is not a directory"
            )
        if missing_seen:
            raise ValueError(
                f"{kind} parent '{dest_parent}' changed concurrently under "
                f"{root_label} '{root_dir}'"
            )
        deepest_str = curr_str
        sig_parts.extend((st.st_mode, st.st_dev, st.st_ino))

    chain_sig = tuple(sig_parts)
    root_resolved_str = os.fspath(root_resolved)
    if os.path.realpath(root_str) != root_resolved_str:
        raise ValueError(f"{kind} parent '{dest_parent}' escapes {root_label} '{root_dir}'")
    cache_key = (root_resolved, deepest_str)
    resolved_existing: Path | None = None
    if verified_live_cache is not None:
        cached = verified_live_cache.get(cache_key)
        if cached is not None and cached[0] == chain_sig:
            resolved_existing = cached[1]
    if resolved_existing is None:
        resolved_existing = Path(deepest_str).resolve()
        if not resolved_existing.is_relative_to(root_resolved):
            raise ValueError(f"{kind} parent '{dest_parent}' escapes {root_label} '{root_dir}'")
        if verified_live_cache is not None:
            verified_live_cache[cache_key] = (chain_sig, resolved_existing)

    if not missing_chain:
        return resolved_existing
    if created_dirs is None:
        return resolved_existing.joinpath(*rel_parts[missing_start_idx:])

    new_sig_parts = list(chain_sig)
    for d in missing_chain:
        if d.is_symlink():
            raise ValueError(
                f"{kind} parent '{d}' under {root_label} '{root_dir}' must not be a symlink"
            )
        try:
            d.mkdir(exist_ok=False)
            created_dirs.append(d)
            st_new = os.lstat(d)
        except FileExistsError:
            st_new = os.lstat(d)
            if stat.S_ISLNK(st_new.st_mode) or not stat.S_ISDIR(st_new.st_mode):
                raise ValueError(
                    f"{kind} parent '{d}' under {root_label} '{root_dir}' is not a real directory"
                ) from None
        new_sig_parts.extend((st_new.st_mode, st_new.st_dev, st_new.st_ino))
    if os.path.realpath(root_str) != root_resolved_str:
        raise ValueError(f"{kind} parent '{dest_parent}' escapes {root_label} '{root_dir}'")
    resolved_parent = dest_parent.resolve()
    if not resolved_parent.is_relative_to(root_resolved):
        raise ValueError(f"{kind} parent '{dest_parent}' escapes {root_label} '{root_dir}'")
    if verified_live_cache is not None:
        verified_live_cache[(root_resolved, parent_str)] = (
            tuple(new_sig_parts),
            resolved_parent,
        )
    return resolved_parent


def persist_recovery_ledger(
    recovery_path: Path,
    payload: dict[str, Any],
) -> bool:
    """Write failed-restoration recovery metadata via atomic write or direct fallback."""
    try:
        atomic_write_json(recovery_path, payload, indent=2)
        return True
    except OSError as atomic_err:
        logger.error(
            "Atomic write failed for relink recovery ledger %s, attempting direct write: %s",
            recovery_path,
            atomic_err,
        )
    try:
        with open(recovery_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        return True
    except OSError as direct_err:
        logger.error(
            "Direct write also failed for relink recovery ledger %s: %s",
            recovery_path,
            direct_err,
        )
        return False


def match_contained_root(
    path: Path,
    roots: Sequence[tuple[Path, Path]],
) -> tuple[Path, Path] | None:
    """Return the deepest (root_dir, root_resolved) lexically containing path."""
    for root_dir, root_resolved in roots:
        if path == root_dir or path.is_relative_to(root_dir):
            return root_dir, root_resolved
    return None


def lexical_path_key(path: Path, resolved_parents: dict[Path, Path] | None = None) -> Path:
    """Normalize parent symlinks without following a leaf symlink at path."""
    parent = path.parent
    if resolved_parents is not None:
        cached_parent = resolved_parents.get(parent)
        if cached_parent is not None:
            return cached_parent / path.name
    try:
        resolved_parent = parent.resolve()
    except OSError as e:
        logger.debug("Failed resolving parent of %s: %s", path, e)
        return path
    if resolved_parents is not None:
        resolved_parents[parent] = resolved_parent
    return resolved_parent / path.name


def validate_staging_dir(staging_dir: Path) -> Path:
    """Ensure staging_dir is a real directory and its manifest is not a symlink."""
    if not staging_dir.exists() or not staging_dir.is_dir() or staging_dir.is_symlink():
        raise ValueError(f"Staging directory '{staging_dir}' is invalid or a symlink")
    manifest_path = staging_dir / ".dmm_manifest.json"
    if manifest_path.is_symlink():
        raise ValueError(f"Deployment manifest '{manifest_path}' must not be a symlink")
    return staging_dir.resolve()


@dataclass(slots=True)
class RollbackTempEntry:
    """Prepared temporary file to remove during filesystem rollback."""

    parent_dir: Path
    root_dir: Path | None
    root_resolved: Path | None
    temp_path: Path


@dataclass(slots=True)
class RollbackTargetEntry:
    """Newly created deployment path (with no prior occupant) to remove on rollback."""

    root_dir: Path | None
    root_resolved: Path | None
    target_path: Path


@dataclass(slots=True)
class RollbackBackupEntry:
    """Sibling backup entry to restore (if mutated) or discard (if untouched) on rollback."""

    root_dir: Path | None
    root_resolved: Path | None
    target_path: Path
    backup_path: Path
    was_mutated: bool
    original_evidence: Mapping[str, Any] | None = None
    backup_evidence: Mapping[str, Any] | None = None


def _record_rebound_copy_identity(
    rebound_by_orig: dict[tuple[int, int], list[tuple[Path, str | None, os.stat_result]]],
    target_path: Path,
    original_evidence: Mapping[str, Any] | None,
    backup_evidence: Mapping[str, Any] | None = None,
) -> None:
    """Record a copy-file inode change caused by restoring an independent backup."""
    if not isinstance(original_evidence, Mapping) or original_evidence.get("kind") != "file":
        return
    orig_dev = original_evidence.get("st_dev")
    orig_ino = original_evidence.get("st_ino")
    if not isinstance(orig_dev, int) or not isinstance(orig_ino, int):
        return
    try:
        restored_st = os.lstat(target_path)
    except OSError as err:
        logger.debug(
            "Failed inspecting restored entry %s for manifest rebind: %s", target_path, err
        )
        return
    if not stat.S_ISREG(restored_st.st_mode):
        return
    if (restored_st.st_dev, restored_st.st_ino) == (orig_dev, orig_ino):
        return
    if isinstance(backup_evidence, Mapping) and not entry_matches_evidence(
        target_path, backup_evidence, strict_identity=True
    ):
        return
    orig_sha = original_evidence.get("sha256")
    resolved_target = target_path.resolve(strict=False)
    rebound_by_orig.setdefault((orig_dev, orig_ino), []).append(
        (resolved_target, orig_sha if isinstance(orig_sha, str) else None, restored_st)
    )


def _rebind_restored_manifest_identities(
    manifest_paths: Sequence[Path],
    rebound_by_orig: Mapping[tuple[int, int], list[tuple[Path, str | None, os.stat_result]]],
    restoration_errors: list[str],
) -> None:
    """Update restored copy-deployment manifest records whose inode changed on backup restore."""
    if not rebound_by_orig or not manifest_paths:
        return
    from dunamodmanager.core.plugins.models import DeploymentManifest

    seen: set[Path] = set()
    for manifest_path in manifest_paths:
        if manifest_path in seen:
            continue
        seen.add(manifest_path)
        if manifest_path.is_symlink() or not manifest_path.is_file():
            continue
        try:
            manifest = DeploymentManifest.load_strict(manifest_path)
            if manifest is None or not manifest.deployed_files:
                continue
            updated_records = list(manifest.deployed_files)
            changed = False
            for idx, record in enumerate(updated_records):
                if record.strategy != "copy" or record.dest_dev is None or record.dest_ino is None:
                    continue
                candidates = rebound_by_orig.get((record.dest_dev, record.dest_ino))
                if not candidates:
                    continue
                for target_resolved, orig_sha, restored_st in candidates:
                    if (
                        orig_sha is not None
                        and record.sha256 is not None
                        and record.sha256 != orig_sha
                    ):
                        continue
                    if record.physical_root:
                        expected_resolved = (
                            Path(record.physical_root).resolve(strict=False) / record.rel_path
                        ).resolve(strict=False)
                        if expected_resolved != target_resolved:
                            continue
                    elif target_resolved.name != Path(record.rel_path).name:
                        continue
                    updated_records[idx] = replace(
                        record,
                        dest_dev=restored_st.st_dev,
                        dest_ino=restored_st.st_ino,
                        dest_size=restored_st.st_size,
                        dest_mtime_ns=restored_st.st_mtime_ns,
                    )
                    changed = True
                    break
            if changed:
                replace(manifest, deployed_files=updated_records).save(manifest_path)
        except (OSError, ValueError) as err:
            logger.error(
                "Failed rebinding restored manifest %s after backup restore: %s", manifest_path, err
            )
            restoration_errors.append(f"rebind manifest '{manifest_path}': {err}")


@dataclass(slots=True)
class RollbackManifestEntry:
    """Manifest snapshot to restore (if touched) or discard (if untouched) on rollback."""

    staging_dir: Path
    staging_dir_resolved: Path | None
    manifest_path: Path
    backup_path: Path | None
    prior_existed: bool
    was_touched: bool


@dataclass(slots=True)
class RelinkRollbackOutcome:
    """Summary of a unified journaled filesystem rollback."""

    restoration_errors: list[str] = field(default_factory=list)
    retained_backups: list[dict[str, str]] = field(default_factory=list)
    primary_staging_safe: bool = True
    primary_staging_error: Exception | None = None
    wrote_ledger: bool = False
    ledger_path: Path | None = None
    retain_txn_journal: bool = False


def _verify_rollback_target_parent(
    parent_dir: Path,
    root_dir: Path | None,
    root_resolved: Path | None,
    *,
    subject_path: Path,
    live_cache: dict[tuple[Path, str], tuple[tuple[int, ...], Path]],
) -> None:
    if root_dir is None or root_resolved is None or ".." in subject_path.parts:
        raise ValueError(f"Deployment path '{subject_path}' escapes recorded target roots")
    verify_contained_parent_chain(
        parent_dir,
        root_dir,
        root_resolved,
        kind="Destination",
        root_label="target root",
        allow_missing=True,
        verified_live_cache=live_cache,
    )


def rollback_filesystem_transaction(
    *,
    op_id: str,
    original_error: BaseException,
    primary_staging_dir: Path | None,
    primary_staging_expected: Path | None,
    txn_path: Path | None,
    txn_written: bool,
    temp_entries: Sequence[RollbackTempEntry] = (),
    new_only_entries: Sequence[RollbackTargetEntry] = (),
    backup_entries: Sequence[RollbackBackupEntry] = (),
    manifest_entries: Sequence[RollbackManifestEntry] = (),
    created_dirs: Sequence[RollbackTargetEntry] = (),
    live_mutated: bool = True,
    extra_errors: Sequence[str] = (),
    db_rollback: dict[str, Any] | None = None,
    narrow_db_rollback_on_clean_fs: bool = False,
    staging_dirs_for_narrow: Sequence[Path | str] = (),
) -> RelinkRollbackOutcome:
    """Roll back filesystem changes under live containment verification and manage journals."""
    restoration_errors = list(extra_errors)
    retained_backups: list[dict[str, str]] = []
    rollback_live_root_cache: dict[tuple[Path, str], tuple[tuple[int, ...], Path]] = {}

    # 1. Remove any unplaced prepared temp files
    for temp_entry in temp_entries:
        try:
            _verify_rollback_target_parent(
                temp_entry.parent_dir,
                temp_entry.root_dir,
                temp_entry.root_resolved,
                subject_path=temp_entry.temp_path,
                live_cache=rollback_live_root_cache,
            )
        except (OSError, ValueError) as verify_err:
            restoration_errors.append(f"verify temp parent '{temp_entry.temp_path}': {verify_err}")
            continue
        if os.path.lexists(temp_entry.temp_path):
            try:
                temp_entry.temp_path.unlink()
            except OSError as cleanup_err:
                logger.warning(
                    "Failed cleaning up prepared relink temp %s: %s",
                    temp_entry.temp_path,
                    cleanup_err,
                )

    # 2. Remove newly placed destinations that had no prior occupant
    for new_entry in new_only_entries:
        try:
            _verify_rollback_target_parent(
                new_entry.target_path.parent,
                new_entry.root_dir,
                new_entry.root_resolved,
                subject_path=new_entry.target_path,
                live_cache=rollback_live_root_cache,
            )
            if os.path.lexists(new_entry.target_path):
                new_entry.target_path.unlink()
        except (OSError, ValueError) as restore_err:
            restoration_errors.append(
                f"unlink newly placed '{new_entry.target_path}': {restore_err}"
            )

    # 3. Restore mutated backed-up entries; unlink untouched backups
    rebound_copy_identities: dict[
        tuple[int, int], list[tuple[Path, str | None, os.stat_result]]
    ] = {}
    for entry in backup_entries:
        try:
            _verify_rollback_target_parent(
                entry.target_path.parent,
                entry.root_dir,
                entry.root_resolved,
                subject_path=entry.target_path,
                live_cache=rollback_live_root_cache,
            )
        except (OSError, ValueError) as verify_err:
            restoration_errors.append(f"verify backup parent '{entry.target_path}': {verify_err}")
            if entry.was_mutated or os.path.lexists(entry.backup_path):
                retained_backups.append(
                    {"target_path": str(entry.target_path), "backup_path": str(entry.backup_path)}
                )
            continue
        if entry.was_mutated:
            if os.path.lexists(entry.backup_path):
                if isinstance(entry.original_evidence, Mapping) and entry_matches_evidence(
                    entry.target_path, entry.original_evidence, strict_identity=True
                ):
                    try:
                        entry.backup_path.unlink(missing_ok=True)
                    except OSError as cleanup_err:
                        logger.warning(
                            "Failed cleaning up redundant relink backup %s: %s",
                            entry.backup_path,
                            cleanup_err,
                        )
                    continue
                try:
                    restore_backup_entry(entry.backup_path, entry.target_path)
                    _record_rebound_copy_identity(
                        rebound_copy_identities,
                        entry.target_path,
                        entry.original_evidence,
                        entry.backup_evidence,
                    )
                except OSError as restore_err:
                    restoration_errors.append(
                        f"restore '{entry.backup_path}' -> '{entry.target_path}': {restore_err}"
                    )
                    retained_backups.append(
                        {
                            "target_path": str(entry.target_path),
                            "backup_path": str(entry.backup_path),
                        }
                    )
            else:
                restoration_errors.append(
                    f"missing backup '{entry.backup_path}' for mutated '{entry.target_path}'"
                )
        elif os.path.lexists(entry.backup_path):
            try:
                entry.backup_path.unlink()
            except OSError as cleanup_err:
                logger.warning(
                    "Failed cleaning up unused relink backup %s: %s",
                    entry.backup_path,
                    cleanup_err,
                )
                if live_mutated:
                    retained_backups.append(
                        {
                            "target_path": str(entry.target_path),
                            "backup_path": str(entry.backup_path),
                        }
                    )

    # 4. Restore touched manifests; clean up untouched manifest backups
    verified_manifest_paths: list[Path] = []
    for m_entry in manifest_entries:
        try:
            if m_entry.staging_dir_resolved is not None:
                verify_contained_parent_chain(
                    m_entry.staging_dir,
                    m_entry.staging_dir,
                    m_entry.staging_dir_resolved,
                    kind="Staging",
                    root_label="staging directory",
                    allow_missing=False,
                    verified_live_cache=rollback_live_root_cache,
                )
            elif m_entry.staging_dir.is_symlink() or not m_entry.staging_dir.is_dir():
                raise ValueError(
                    f"Staging directory '{m_entry.staging_dir}' is invalid or a symlink"
                )
            if (
                m_entry.manifest_path.parent != m_entry.staging_dir
                or m_entry.manifest_path.is_symlink()
            ):
                raise ValueError(
                    f"Deployment manifest '{m_entry.manifest_path}' must not be a symlink"
                )
        except (OSError, ValueError) as verify_err:
            restoration_errors.append(f"verify manifest '{m_entry.manifest_path}': {verify_err}")
            if (
                m_entry.backup_path is not None
                and not m_entry.backup_path.is_symlink()
                and os.path.lexists(m_entry.backup_path)
            ):
                retained_backups.append(
                    {
                        "target_path": str(m_entry.manifest_path),
                        "backup_path": str(m_entry.backup_path),
                    }
                )
            continue
        if m_entry.was_touched:
            if m_entry.prior_existed and m_entry.backup_path is not None:
                if (
                    m_entry.backup_path.parent != m_entry.staging_dir
                    or m_entry.backup_path.is_symlink()
                ):
                    restoration_errors.append(
                        f"unsafe manifest backup '{m_entry.backup_path}' "
                        f"for '{m_entry.manifest_path}'"
                    )
                    retained_backups.append(
                        {
                            "target_path": str(m_entry.manifest_path),
                            "backup_path": str(m_entry.backup_path),
                        }
                    )
                elif os.path.lexists(m_entry.backup_path):
                    try:
                        restore_backup_entry(m_entry.backup_path, m_entry.manifest_path)
                        verified_manifest_paths.append(m_entry.manifest_path)
                    except OSError as restore_err:
                        restoration_errors.append(
                            f"restore manifest '{m_entry.backup_path}' -> "
                            f"'{m_entry.manifest_path}': {restore_err}"
                        )
                        retained_backups.append(
                            {
                                "target_path": str(m_entry.manifest_path),
                                "backup_path": str(m_entry.backup_path),
                            }
                        )
                else:
                    restoration_errors.append(
                        f"missing manifest backup '{m_entry.backup_path}' "
                        f"for '{m_entry.manifest_path}'"
                    )
            elif not m_entry.prior_existed and os.path.lexists(m_entry.manifest_path):
                try:
                    m_entry.manifest_path.unlink()
                except OSError as restore_err:
                    restoration_errors.append(
                        f"unlink created manifest '{m_entry.manifest_path}': {restore_err}"
                    )
        elif (
            m_entry.backup_path is not None
            and m_entry.backup_path.parent == m_entry.staging_dir
            and not m_entry.backup_path.is_symlink()
            and os.path.lexists(m_entry.backup_path)
        ):
            try:
                m_entry.backup_path.unlink()
            except OSError as cleanup_err:
                logger.warning(
                    "Failed cleaning up unused manifest backup %s: %s",
                    m_entry.backup_path,
                    cleanup_err,
                )
            if m_entry.prior_existed:
                verified_manifest_paths.append(m_entry.manifest_path)
        elif m_entry.prior_existed:
            verified_manifest_paths.append(m_entry.manifest_path)

    _rebind_restored_manifest_identities(
        verified_manifest_paths, rebound_copy_identities, restoration_errors
    )

    # 5. Prune newly created empty directories (non-empty rmdir is non-fatal)
    for dir_entry in reversed(created_dirs):
        created_dir = dir_entry.target_path
        try:
            _verify_rollback_target_parent(
                created_dir.parent,
                dir_entry.root_dir,
                dir_entry.root_resolved,
                subject_path=created_dir,
                live_cache=rollback_live_root_cache,
            )
        except (OSError, ValueError) as verify_err:
            restoration_errors.append(f"verify created dir '{created_dir}': {verify_err}")
            continue
        if created_dir.exists() and created_dir.is_dir() and not created_dir.is_symlink():
            try:
                created_dir.rmdir()
            except OSError as dir_err:
                logger.debug(
                    "Skipping non-empty created dir %s during rollback: %s",
                    created_dir,
                    dir_err,
                )

    # 6. Verify primary staging directory live before touching journals/ledgers
    primary_staging_safe = True
    primary_staging_error: Exception | None = None
    if primary_staging_dir is not None and primary_staging_expected is not None:
        try:
            verify_contained_parent_chain(
                primary_staging_dir,
                primary_staging_dir,
                primary_staging_expected,
                kind="Staging",
                root_label="staging directory",
                allow_missing=False,
                verified_live_cache=rollback_live_root_cache,
            )
        except (OSError, ValueError) as sdir_err:
            primary_staging_safe = False
            primary_staging_error = sdir_err
            restoration_errors.append(
                f"verify recovery staging directory '{primary_staging_dir}': {sdir_err}"
            )

    wrote_ledger = False
    ledger_path: Path | None = None
    retain_txn_journal = False

    if restoration_errors and primary_staging_dir is not None:
        recovery_path = primary_staging_dir / f"{RELINK_RECOVERY_PREFIX}{op_id}.json"
        recovery_payload: dict[str, Any] = {
            "version": 1,
            "op_id": op_id,
            "recorded_at": time.time(),
            "original_error": repr(original_error),
            "restoration_errors": restoration_errors,
            "retained_backups": retained_backups,
        }
        if db_rollback:
            recovery_payload["db_rollback"] = db_rollback
        if primary_staging_safe:
            wrote_ledger = persist_recovery_ledger(recovery_path, recovery_payload)
        if wrote_ledger:
            ledger_path = recovery_path
            if txn_path is not None and txn_written:
                try:
                    txn_path.unlink(missing_ok=True)
                except OSError as txn_err:
                    logger.warning(
                        "Failed removing txn journal %s after writing recovery ledger: %s",
                        txn_path,
                        txn_err,
                    )
        else:
            retain_txn_journal = True
            ledger_path = txn_path
    elif txn_path is not None and txn_written:
        if narrow_db_rollback_on_clean_fs and db_rollback:
            try:
                atomic_write_json(
                    txn_path,
                    build_relink_journal_payload(
                        op_id=op_id,
                        staging_dirs=staging_dirs_for_narrow or [txn_path.parent],
                        db_rollback=db_rollback,
                    ),
                    indent=2,
                )
            except OSError as txn_err:
                logger.warning(
                    "Failed narrowing txn journal %s to db_rollback after fs rollback: %s",
                    txn_path,
                    txn_err,
                )
        else:
            try:
                txn_path.unlink(missing_ok=True)
            except OSError as txn_err:
                logger.warning("Failed removing rolled-back txn journal %s: %s", txn_path, txn_err)

    return RelinkRollbackOutcome(
        restoration_errors=restoration_errors,
        retained_backups=retained_backups,
        primary_staging_safe=primary_staging_safe,
        primary_staging_error=primary_staging_error,
        wrote_ledger=wrote_ledger,
        ledger_path=ledger_path,
        retain_txn_journal=retain_txn_journal,
    )


def cleanup_committed_backups(
    *,
    entry_backups: Sequence[tuple[Path | None, Path | None, Path]],
    manifest_backups: Sequence[tuple[Path, Path | None, Path | None]],
    verify_containment: bool = False,
) -> None:
    """Remove sibling target and manifest backups after a transaction commits."""
    live_cache: dict[tuple[Path, str], tuple[tuple[int, ...], Path]] = {}
    for root_dir, root_resolved, bak_path in entry_backups:
        try:
            if verify_containment:
                _verify_rollback_target_parent(
                    bak_path.parent,
                    root_dir,
                    root_resolved,
                    subject_path=bak_path,
                    live_cache=live_cache,
                )
            bak_path.unlink(missing_ok=True)
        except (ValueError, OSError) as cleanup_err:
            logger.warning("Failed cleaning up committed backup %s: %s", bak_path, cleanup_err)

    for staging_dir, staging_resolved, m_bak in manifest_backups:
        if m_bak is None:
            continue
        try:
            if verify_containment:
                if staging_resolved is None:
                    raise ValueError(f"Missing resolved staging root for manifest backup '{m_bak}'")
                verify_contained_parent_chain(
                    staging_dir,
                    staging_dir,
                    staging_resolved,
                    kind="Staging",
                    root_label="staging directory",
                    allow_missing=False,
                    verified_live_cache=live_cache,
                )
                if m_bak.parent != staging_dir or m_bak.is_symlink():
                    raise ValueError(
                        f"Manifest backup '{m_bak}' escapes staging directory '{staging_dir}'"
                    )
            m_bak.unlink(missing_ok=True)
        except (ValueError, OSError) as cleanup_err:
            logger.warning(
                "Failed cleaning up committed manifest backup %s: %s", m_bak, cleanup_err
            )


def verify_journal_parent(txn_path: Path, expected_resolved: Path) -> None:
    """Verify the journal anchor without depending on its deployment manifest."""
    verify_contained_parent_chain(
        txn_path.parent,
        txn_path.parent,
        expected_resolved,
        kind="Staging",
        root_label="staging directory",
        allow_missing=False,
    )


def _run_db_rollback_snapshots(
    db_rollback: Mapping[str, Any],
    *,
    db: Any | None,
    restoration_errors: list[str],
) -> tuple[dict[str, Any] | None, bool]:
    """Apply pending SQLite snapshot restorations.

    Returns (pending_db_rollback_or_none, retain_original_txn_journal).
    When restoration methods are unavailable, the caller retains the original
    transaction journal intact. When a callable restoration method raises, the
    caller persists a replayable pending-DB record.
    """
    rb_game = str(db_rollback.get("game_id") or "")
    rb_prof = str(db_rollback.get("profile_id") or "")
    if not (rb_game and rb_prof):
        return None, False

    rb_orders = db_rollback.get("deploy_orders")
    rb_overwrites = db_rollback.get("overwrites")
    snapshots: list[tuple[str, Any, Any]] = []
    if isinstance(rb_orders, dict):
        order_repo = getattr(db, "deploy_order", None)
        snapshots.append(
            (
                "deploy_orders",
                rb_orders,
                getattr(order_repo, "restore_profile_orders", None),
            )
        )
    if isinstance(rb_overwrites, list):
        overwrite_repo = getattr(db, "overwrites", None)
        snapshots.append(
            (
                "overwrites",
                rb_overwrites,
                getattr(overwrite_repo, "restore_profile_overwrites", None),
            )
        )

    pending_fields: dict[str, Any] = {}
    retain_original = False
    for name, snapshot, restore in snapshots:
        operation = f"restore db {name} ({rb_game}/{rb_prof})"
        if not callable(restore):
            restoration_errors.append(f"{operation}: restoration unavailable")
            pending_fields[name] = snapshot
            retain_original = True
            continue
        try:
            restore(rb_game, rb_prof, snapshot)
        except Exception as db_err:
            logger.error("Failed to %s during replay: %s", operation, db_err)
            restoration_errors.append(f"{operation}: {db_err}")
            pending_fields[name] = snapshot

    if not pending_fields:
        return None, retain_original
    return {"game_id": rb_game, "profile_id": rb_prof, **pending_fields}, retain_original


def replay_interrupted_relink_journals(
    staging_dirs: Iterable[Path],
    *,
    db: Any | None = None,
    conflict_service: Any | None = None,
    exclude_txn_paths: set[Path] | None = None,
    game_id: str | None = None,
    scan_siblings: bool = True,
) -> int:
    """Replay leftover relink transaction and pending-DB recovery journals idempotently.

    Restores pre-operation deployed files, .dmm_manifest.json files, and any
    journaled SQLite order/overwrite snapshots when a previous operation terminated
    during commit. Preserves user edits, divergent replacements, and unreadable
    journals instead of overwriting or ignoring them.
    """
    game_label = f"game '{game_id}'" if game_id else "staging recovery"
    excluded_resolved: set[Path] = set(_active_txn_paths.get())
    for ex_p in exclude_txn_paths or ():
        try:
            excluded_resolved.add(ex_p.resolve())
        except OSError:
            excluded_resolved.add(ex_p)

    candidate_dirs: set[Path] = set()
    scanned_parents: set[Path] = set()
    parent_scan_errors: dict[Path, OSError] = {}
    replay_errors: list[str] = []
    recovery_paths: list[Path] = []
    journal_prefixes = (RELINK_TXN_PREFIX, RELINK_PENDING_DB_PREFIX)
    resolved_parents: dict[Path, Path | None] = {}
    for sdir in staging_dirs:
        if scan_siblings:
            parent = sdir.parent
            if parent not in resolved_parents:
                if parent.exists() and parent.is_dir() and not parent.is_symlink():
                    try:
                        resolved_parents[parent] = parent.resolve()
                    except OSError:
                        resolved_parents[parent] = parent
                else:
                    resolved_parents[parent] = None
            parent_res = resolved_parents[parent]
            if parent not in scanned_parents and parent_res is not None:
                try:
                    with os.scandir(parent) as it:
                        for entry in it:
                            if entry.is_dir(follow_symlinks=False):
                                candidate_dirs.add(parent_res / entry.name)
                    scanned_parents.add(parent)
                    parent_scan_errors.pop(parent, None)
                except OSError as e:
                    logger.warning(
                        "Failed scanning sibling staging dirs in %s for %s: %s",
                        parent,
                        game_label,
                        e,
                    )
                    parent_scan_errors[parent] = e
        else:
            if sdir.is_symlink() or not sdir.is_dir():
                continue
            parent = sdir.parent
            if parent not in resolved_parents:
                try:
                    resolved_parents[parent] = parent.resolve()
                except OSError:
                    resolved_parents[parent] = None
            parent_res = resolved_parents[parent]
            if parent_res is not None:
                candidate_dirs.add(parent_res / sdir.name)
                continue
        if scan_siblings and parent_res is not None and parent in scanned_parents:
            # Sibling scan already added every non-symlink subdirectory in parent.
            continue
        if sdir.exists() and sdir.is_dir() and not sdir.is_symlink():
            candidate_dirs.add(sdir.resolve())

    for parent, scan_err in parent_scan_errors.items():
        if parent not in scanned_parents:
            logger.error(
                "Staging root %s remained unreadable for %s: %s",
                parent,
                game_label,
                scan_err,
            )
            replay_errors.append(f"{game_label}: unreadable staging root '{parent}': {scan_err}")

    journal_paths: list[tuple[Path, str]] = []
    for cdir in candidate_dirs:
        found_in_dir: list[tuple[Path, str]] = []
        try:
            with os.scandir(cdir) as it:
                for entry in it:
                    name = entry.name
                    if not name.endswith(".json") or not name.startswith(journal_prefixes):
                        continue
                    kind = "txn" if name.startswith(RELINK_TXN_PREFIX) else "pending_db"
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    entry_path = cdir / name
                    try:
                        entry_resolved = entry_path.resolve()
                    except OSError:
                        entry_resolved = entry_path
                    if entry_resolved not in excluded_resolved:
                        found_in_dir.append((entry_path, kind))
        except OSError as e:
            logger.error(
                "Failed listing staging dir %s for relink journals (%s): %s",
                cdir,
                game_label,
                e,
            )
            replay_errors.append(f"{game_label}: unreadable staging directory '{cdir}': {e}")
            continue
        if found_in_dir:
            journal_paths.extend(found_in_dir)
    if len(journal_paths) > 1:
        journal_paths.sort(key=lambda item: (str(item[0].parent), item[0].name))

    recovered_count = 0
    for txn_path, journal_kind in journal_paths:
        # Candidate directories were resolved when discovered.
        txn_parent_resolved = txn_path.parent
        verify_journal_parent(txn_path, txn_parent_resolved)
        try:
            data = json.loads(txn_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            logger.error(
                "Failed reading interrupted relink journal %s (%s): %s",
                txn_path,
                game_label,
                e,
            )
            replay_errors.append(f"{game_label}: unreadable relink journal '{txn_path}': {e}")
            recovery_paths.append(txn_path)
            continue
        if not isinstance(data, dict):
            logger.error(
                "Malformed interrupted relink journal %s (%s): expected JSON object",
                txn_path,
                game_label,
            )
            replay_errors.append(
                f"{game_label}: malformed relink journal '{txn_path}': expected JSON object"
            )
            recovery_paths.append(txn_path)
            continue

        if data.get("state") == "committed":
            try:
                verify_journal_parent(txn_path, txn_parent_resolved)
                txn_path.unlink(missing_ok=True)
            except (OSError, ValueError) as e:
                logger.warning(
                    "Failed removing already-committed relink journal %s: %s",
                    txn_path,
                    e,
                )
            continue

        prefix = RELINK_PENDING_DB_PREFIX if journal_kind == "pending_db" else RELINK_TXN_PREFIX
        op_id = str(data.get("op_id") or txn_path.stem.removeprefix(prefix))
        restoration_errors: list[str] = []
        retained_backups: list[dict[str, str]] = []

        if journal_kind == "pending_db":
            pending_db_payload = data.get("db_rollback")
            if not isinstance(pending_db_payload, dict):
                replay_errors.append(
                    f"{game_label}: malformed pending DB recovery record '{txn_path}'"
                )
                recovery_paths.append(txn_path)
                continue
            remaining_db, _retain_orig = _run_db_rollback_snapshots(
                pending_db_payload,
                db=db,
                restoration_errors=restoration_errors,
            )
            if conflict_service is not None and hasattr(conflict_service, "clear_cache"):
                try:
                    conflict_service.clear_cache(clear_manifests=True)
                except Exception as cache_err:
                    logger.debug(
                        "Failed clearing conflict cache on pending DB replay: %s", cache_err
                    )

            verify_journal_parent(txn_path, txn_parent_resolved)
            if restoration_errors:
                if remaining_db is not None:
                    updated_pending = {
                        **data,
                        "recorded_at": time.time(),
                        "db_rollback": remaining_db,
                        "restoration_errors": restoration_errors,
                    }
                    try:
                        atomic_write_json(txn_path, updated_pending, indent=2)
                    except OSError as update_err:
                        logger.error(
                            "Failed updating pending DB recovery record %s: %s",
                            txn_path,
                            update_err,
                        )
                recovery_paths.append(txn_path)
                replay_errors.append(
                    f"{game_label} operation '{op_id}': {'; '.join(restoration_errors)}"
                )
                continue

            txn_path.unlink(missing_ok=True)
            recovered_count += 1
            continue

        replay_live_cache: dict[tuple[Path, str], tuple[tuple[int, ...], Path]] = {}
        defer_db_rollback = False

        raw_target_roots = data.get("target_roots")
        has_explicit_roots = isinstance(raw_target_roots, list)
        valid_target_roots: list[tuple[Path, Path]] = []
        if has_explicit_roots:
            for root_entry in raw_target_roots:
                if isinstance(root_entry, dict):
                    r_raw = root_entry.get("root")
                    rr_raw = root_entry.get("resolved")
                    if not r_raw or not rr_raw:
                        continue
                    r_path = Path(str(r_raw))
                    rr_path = Path(str(rr_raw))
                else:
                    r_path = Path(str(root_entry))
                    try:
                        rr_path = r_path.resolve()
                    except OSError:
                        continue
                valid_target_roots.append((r_path, rr_path))
            valid_target_roots.sort(key=lambda pair: len(os.fspath(pair[0])), reverse=True)

        def _verify_replay_parent(raw_path: object) -> Path:
            if not isinstance(raw_path, str) or not raw_path:
                raise ValueError("Recovery path is empty or invalid")
            path = Path(raw_path)
            if not path.parts or ".." in path.parts:
                raise ValueError(f"Invalid recovery path '{path}'")
            if has_explicit_roots:
                matched_root = match_contained_root(path.parent, valid_target_roots)
                if matched_root is None:
                    raise ValueError(f"Recovery path '{path}' escapes recorded target roots")
                verify_contained_parent_chain(
                    path.parent,
                    matched_root[0],
                    matched_root[1],
                    allow_missing=True,
                    verified_live_cache=replay_live_cache,
                )
            else:
                for parent in path.parents:
                    if parent.is_symlink():
                        raise ValueError(f"Recovery parent '{parent}' must not be a symlink")
            return path

        for tmp_str in data.get("temp_files", []):
            try:
                tmp_p = _verify_replay_parent(tmp_str)
            except (OSError, ValueError) as e:
                logger.warning("Skipping unsafe leftover temp path %s: %s", tmp_str, e)
                restoration_errors.append(f"verify temp parent '{tmp_str}': {e}")
                continue
            if os.path.lexists(tmp_p):
                try:
                    tmp_p.unlink()
                except OSError as e:
                    logger.warning("Failed unlinking leftover temp file %s: %s", tmp_p, e)

        for new_entry in data.get("new_only_targets", []):
            if isinstance(new_entry, dict):
                new_only_str = new_entry.get("target_path", "")
                new_pub_ev = new_entry.get("published_evidence")
            else:
                new_only_str = new_entry
                new_pub_ev = None
            try:
                new_p = _verify_replay_parent(new_only_str)
                if os.path.lexists(new_p):
                    if isinstance(new_pub_ev, Mapping) and not entry_matches_evidence(
                        new_p, new_pub_ev, strict_identity=True
                    ):
                        restoration_errors.append(
                            f"preserve modified new target '{new_only_str}': "
                            "entry no longer matches published state"
                        )
                        defer_db_rollback = True
                        continue
                    new_p.unlink()
            except (OSError, ValueError) as e:
                restoration_errors.append(f"unlink new target '{new_only_str}': {e}")

        replay_rebound_copy_identities: dict[
            tuple[int, int], list[tuple[Path, str | None, os.stat_result]]
        ] = {}
        for eb in data.get("entry_backups", []):
            if not isinstance(eb, dict):
                continue
            target_raw = eb.get("target_path", "")
            backup_raw = eb.get("backup_path", "")
            orig_ev = eb.get("original_evidence")
            bak_ev = eb.get("backup_evidence")
            raw_pub_ev = eb.get("published_evidence")
            pub_ev_list: list[Mapping[str, Any]] | None = None
            if isinstance(raw_pub_ev, list):
                pub_ev_list = [item for item in raw_pub_ev if isinstance(item, Mapping)]
            elif isinstance(raw_pub_ev, Mapping):
                pub_ev_list = [raw_pub_ev]

            try:
                target_p = _verify_replay_parent(target_raw)
                backup_p = _verify_replay_parent(backup_raw)
                if backup_p.parent != target_p.parent:
                    raise ValueError(
                        f"Backup '{backup_p}' is outside target parent '{target_p.parent}'"
                    )

                def _matches_original(
                    path: Path = target_p,
                    o_ev: Any = orig_ev,
                    b_ev: Any = bak_ev,
                ) -> bool:
                    return (
                        isinstance(o_ev, Mapping)
                        and entry_matches_evidence(path, o_ev, strict_identity=True)
                    ) or (
                        isinstance(b_ev, Mapping)
                        and entry_matches_evidence(path, b_ev, strict_identity=True)
                    )

                if not os.path.lexists(backup_p):
                    if _matches_original():
                        continue
                    restoration_errors.append(
                        f"missing backup '{backup_raw}' for unverified '{target_raw}'"
                    )
                    retained_backups.append(
                        {"target_path": str(target_raw), "backup_path": str(backup_raw)}
                    )
                    defer_db_rollback = True
                    continue

                if isinstance(bak_ev, Mapping) and not entry_matches_evidence(
                    backup_p, bak_ev, strict_identity=True
                ):
                    restoration_errors.append(
                        f"corrupted backup '{backup_raw}' for '{target_raw}': "
                        "backup does not match recorded evidence"
                    )
                    retained_backups.append(
                        {"target_path": str(target_raw), "backup_path": str(backup_raw)}
                    )
                    defer_db_rollback = True
                    continue

                if _matches_original():
                    try:
                        backup_p.unlink(missing_ok=True)
                    except OSError as cleanup_err:
                        logger.warning(
                            "Failed removing redundant backup %s: %s", backup_p, cleanup_err
                        )
                    continue

                if pub_ev_list is not None and not any(
                    entry_matches_evidence(target_p, ev, strict_identity=True) for ev in pub_ev_list
                ):
                    restoration_errors.append(
                        f"preserve modified target '{target_raw}': "
                        "entry no longer matches published or original state"
                    )
                    retained_backups.append(
                        {"target_path": str(target_raw), "backup_path": str(backup_raw)}
                    )
                    defer_db_rollback = True
                    continue

                restore_backup_entry(backup_p, target_p)
                _record_rebound_copy_identity(
                    replay_rebound_copy_identities, target_p, orig_ev, bak_ev
                )
            except (OSError, ValueError) as e:
                restoration_errors.append(f"restore '{backup_raw}' -> '{target_raw}': {e}")
                retained_backups.append(
                    {"target_path": str(target_raw), "backup_path": str(backup_raw)}
                )

        replay_manifest_paths: list[Path] = []
        for mb in data.get("manifest_backups", []):
            if not isinstance(mb, dict):
                continue
            manifest_p = Path(str(mb.get("manifest_path", "")))
            staging_raw = mb.get("staging_dir")
            m_sdir = Path(str(staging_raw)) if staging_raw else manifest_p.parent
            staging_resolved_raw = mb.get("staging_dir_resolved")
            backup_str = mb.get("backup_path")
            prior_existed = bool(mb.get("prior_existed", True))
            orig_ev = mb.get("original_evidence")
            bak_ev = mb.get("backup_evidence")
            try:
                if staging_resolved_raw:
                    verify_contained_parent_chain(
                        m_sdir,
                        m_sdir,
                        Path(str(staging_resolved_raw)),
                        kind="Staging",
                        root_label="staging directory",
                        allow_missing=False,
                        verified_live_cache=replay_live_cache,
                    )
                elif m_sdir.is_symlink() or not m_sdir.is_dir():
                    raise ValueError(f"Staging directory '{m_sdir}' is invalid or a symlink")
                if manifest_p.parent != m_sdir or manifest_p.is_symlink():
                    raise ValueError(f"Deployment manifest '{manifest_p}' must not be a symlink")
            except (OSError, ValueError) as e:
                restoration_errors.append(f"verify manifest '{manifest_p}': {e}")
                if backup_str:
                    retained_backups.append(
                        {"target_path": str(manifest_p), "backup_path": str(backup_str)}
                    )
                continue
            if prior_existed and backup_str:
                backup_p = Path(str(backup_str))
                if backup_p.parent != m_sdir or backup_p.is_symlink():
                    restoration_errors.append(
                        f"Unsafe manifest backup '{backup_p}' for '{manifest_p}'"
                    )
                    retained_backups.append(
                        {"target_path": str(manifest_p), "backup_path": str(backup_p)}
                    )
                    continue

                def _manifest_matches_original(
                    path: Path = manifest_p,
                    o_ev: Any = orig_ev,
                    b_ev: Any = bak_ev,
                ) -> bool:
                    return (
                        isinstance(o_ev, Mapping)
                        and entry_matches_evidence(path, o_ev, strict_identity=True)
                    ) or (
                        isinstance(b_ev, Mapping)
                        and entry_matches_evidence(path, b_ev, strict_identity=True)
                    )

                if not os.path.lexists(backup_p):
                    if _manifest_matches_original():
                        replay_manifest_paths.append(manifest_p)
                        continue
                    restoration_errors.append(
                        f"missing manifest backup '{backup_p}' for unverified '{manifest_p}'"
                    )
                    retained_backups.append(
                        {"target_path": str(manifest_p), "backup_path": str(backup_p)}
                    )
                    defer_db_rollback = True
                    continue

                if isinstance(bak_ev, Mapping) and not entry_matches_evidence(
                    backup_p, bak_ev, strict_identity=True
                ):
                    restoration_errors.append(
                        f"corrupted manifest backup '{backup_p}' for '{manifest_p}'"
                    )
                    retained_backups.append(
                        {"target_path": str(manifest_p), "backup_path": str(backup_p)}
                    )
                    defer_db_rollback = True
                    continue

                if _manifest_matches_original():
                    try:
                        backup_p.unlink(missing_ok=True)
                    except OSError as cleanup_err:
                        logger.warning(
                            "Failed removing redundant manifest backup %s: %s",
                            backup_p,
                            cleanup_err,
                        )
                    replay_manifest_paths.append(manifest_p)
                    continue

                try:
                    restore_backup_entry(backup_p, manifest_p)
                    replay_manifest_paths.append(manifest_p)
                except OSError as e:
                    restoration_errors.append(
                        f"restore manifest '{backup_p}' -> '{manifest_p}': {e}"
                    )
                    retained_backups.append(
                        {"target_path": str(manifest_p), "backup_path": str(backup_p)}
                    )
            elif not prior_existed and os.path.lexists(manifest_p):
                try:
                    manifest_p.unlink()
                except OSError as e:
                    restoration_errors.append(f"unlink created manifest '{manifest_p}': {e}")

        _rebind_restored_manifest_identities(
            replay_manifest_paths, replay_rebound_copy_identities, restoration_errors
        )

        for dir_str in reversed(data.get("created_dirs", [])):
            try:
                dir_p = _verify_replay_parent(dir_str)
            except (OSError, ValueError) as e:
                restoration_errors.append(f"verify created dir '{dir_str}': {e}")
                continue
            if dir_p.exists() and dir_p.is_dir() and not dir_p.is_symlink():
                try:
                    dir_p.rmdir()
                except OSError as e:
                    logger.debug("Skipping non-empty created dir %s during replay: %s", dir_p, e)

        db_rollback = data.get("db_rollback")
        pending_db_rollback: dict[str, Any] | None = None
        retain_journal = defer_db_rollback
        if not defer_db_rollback and isinstance(db_rollback, dict):
            pending_db_rollback, retain_orig_for_db = _run_db_rollback_snapshots(
                db_rollback,
                db=db,
                restoration_errors=restoration_errors,
            )
            if retain_orig_for_db:
                retain_journal = True

        if conflict_service is not None and hasattr(conflict_service, "clear_cache"):
            try:
                conflict_service.clear_cache(clear_manifests=True)
            except Exception as cache_err:
                logger.debug("Failed clearing conflict cache on replay: %s", cache_err)

        verify_journal_parent(txn_path, txn_parent_resolved)
        if restoration_errors:
            recovery_path = txn_path.parent / f"{RELINK_RECOVERY_PREFIX}{op_id}.json"
            payload: dict[str, Any] = {
                "version": 1,
                "op_id": op_id,
                "recorded_at": time.time(),
                "source": "interrupted_journal_replay",
                "restoration_errors": restoration_errors,
                "retained_backups": retained_backups,
                "journal_path": str(txn_path),
            }
            if isinstance(db_rollback, dict):
                payload["db_rollback"] = db_rollback
            ledger_written = persist_recovery_ledger(recovery_path, payload)
            if ledger_written:
                recovery_paths.append(recovery_path)

            pending_db_written = False
            if not defer_db_rollback and not retain_journal and pending_db_rollback is not None:
                pending_db_path = txn_path.parent / f"{RELINK_PENDING_DB_PREFIX}{op_id}.json"
                pending_payload: dict[str, Any] = {
                    "version": 2,
                    "op_id": op_id,
                    "recorded_at": time.time(),
                    "source": "interrupted_journal_replay",
                    "staging_dirs": [str(txn_path.parent)],
                    "db_rollback": pending_db_rollback,
                    "restoration_errors": restoration_errors,
                }
                pending_db_written = persist_recovery_ledger(pending_db_path, pending_payload)
                if pending_db_written:
                    recovery_paths.append(pending_db_path)
                else:
                    retain_journal = True

            can_remove_txn = (
                ledger_written
                and not retain_journal
                and (pending_db_rollback is None or pending_db_written)
            )
            if can_remove_txn:
                try:
                    verify_journal_parent(txn_path, txn_parent_resolved)
                    txn_path.unlink()
                except (OSError, ValueError) as e:
                    logger.warning("Failed removing replayed txn journal %s: %s", txn_path, e)
            else:
                recovery_paths.append(txn_path)
            replay_errors.append(
                f"{game_label} operation '{op_id}': {'; '.join(restoration_errors)}"
            )
            continue

        txn_path.unlink()
        recovered_count += 1

    if replay_errors:
        err = InterruptedRecoveryError(
            f"Interrupted relink recovery failed for {'; '.join(replay_errors)}"
        )
        for recovery_path in dict.fromkeys(recovery_paths):
            err.add_note(f"Recovery ledger: {recovery_path}")
        raise err
    return recovered_count
