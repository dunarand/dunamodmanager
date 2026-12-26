"""Owner-aware catalog synchronization: declared moves, pruning, checkpoints, and rollback."""

from __future__ import annotations

import copy
import json
import os
import stat
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

if __package__:
    from . import i18n_freshness as freshness
else:
    import i18n_freshness as freshness

SYNC_DIR_NAME = "sync"
MIGRATIONS_FILENAME = "migrations.json"
CHECKPOINT_FILENAME = "checkpoint.json"
MIGRATIONS_SCHEMA_VERSION = 1
CHECKPOINT_SCHEMA_VERSION = 1


class SyncError(ValueError):
    """Raised when synchronization stops due to unsafe, conflicting, or corrupt input."""


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for key, value in pairs:
        if key in data:
            raise SyncError(f"Duplicate JSON property '{key}'")
        data[key] = value
    return data


def _write_bytes_atomic(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        mode = 0o644
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile("wb", dir=path.parent, delete=False) as tmp:
            tmp_name = tmp.name
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
        tmp_name = None
    finally:
        if tmp_name and os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


write_bytes_atomic = _write_bytes_atomic


def _serialize_json_bytes(data: dict[str, Any]) -> bytes:
    return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def sync_dir(default_catalog: Path) -> Path:
    path = default_catalog.parent / freshness.METADATA_DIR_NAME / SYNC_DIR_NAME
    if path.is_symlink() or path.parent.is_symlink():
        raise SyncError("Symlinked synchronization directory")
    return path


def migrations_path(default_catalog: Path) -> Path:
    return sync_dir(default_catalog) / MIGRATIONS_FILENAME


def checkpoint_path(default_catalog: Path) -> Path:
    return sync_dir(default_catalog) / CHECKPOINT_FILENAME


def parse_qualified_key(ref: str, *, default_owner: str = "app") -> tuple[str, str]:
    """Parse '[owner::]key' into (owner, key)."""
    if not isinstance(ref, str) or not ref.strip():
        raise SyncError(f"Invalid key reference: {ref!r}")
    text = ref.strip()
    if "::" in text:
        owner, key = text.split("::", 1)
    else:
        owner, key = default_owner, text
    if not owner or not key or "::" in key:
        raise SyncError(f"Invalid owner-qualified key reference: {ref!r}")
    return owner, key


@dataclass(frozen=True)
class MoveDeclaration:
    """Explicit owner-qualified rename or cross-owner move declaration."""

    move_id: str
    from_owner: str
    from_key: str
    to_owner: str
    to_key: str

    @classmethod
    def create(
        cls,
        from_owner: str,
        from_key: str,
        to_owner: str,
        to_key: str,
        *,
        move_id: str | None = None,
    ) -> MoveDeclaration:
        if not from_owner or not from_key or not to_owner or not to_key:
            raise SyncError("Move declaration requires non-empty owner and key fields")
        if any(
            not part or part.strip() != part
            for key in (from_key, to_key)
            for part in key.split(".")
        ):
            raise SyncError("Invalid empty or padded key segment")
        if "::" in from_key or "::" in to_key:
            raise SyncError("Move declaration key fields must not contain '::'")
        if (from_owner, from_key) == (to_owner, to_key):
            raise SyncError(f"Self-move is not allowed: {from_owner}::{from_key}")
        resolved_id = move_id or f"{from_owner}::{from_key}->{to_owner}::{to_key}"
        return cls(
            move_id=resolved_id,
            from_owner=from_owner,
            from_key=from_key,
            to_owner=to_owner,
            to_key=to_key,
        )

    def to_dict(self) -> dict[str, str]:
        return {
            "id": self.move_id,
            "from_owner": self.from_owner,
            "from_key": self.from_key,
            "to_owner": self.to_owner,
            "to_key": self.to_key,
        }

    @classmethod
    def from_dict(cls, data: Any) -> MoveDeclaration:
        if not isinstance(data, dict):
            raise SyncError("Move declaration must be a JSON object")
        move_id = data.get("id")
        if move_id is not None and (not isinstance(move_id, str) or not move_id.strip()):
            raise SyncError(f"Invalid move id: {move_id!r}")

        if "from" in data or "to" in data:
            allowed = {"id", "from", "to"}
            extra = set(data) - allowed
            if extra:
                raise SyncError(f"Unexpected move field(s): {sorted(extra)}")
            if "from" not in data or "to" not in data:
                raise SyncError("Shorthand move requires both 'from' and 'to'")
            from_owner, from_key = parse_qualified_key(data["from"])
            to_owner, to_key = parse_qualified_key(data["to"])
            return cls.create(from_owner, from_key, to_owner, to_key, move_id=move_id)

        allowed = {"id", "from_owner", "from_key", "to_owner", "to_key"}
        extra = set(data) - allowed
        if extra:
            raise SyncError(f"Unexpected move field(s): {sorted(extra)}")
        required = {"from_owner", "from_key", "to_owner", "to_key"}
        missing = required - set(data)
        if missing:
            raise SyncError(f"Move declaration missing field(s): {sorted(missing)}")
        for field in required:
            if not isinstance(data[field], str) or not data[field].strip():
                raise SyncError(f"Move declaration '{field}' must be a non-empty string")
        return cls.create(
            data["from_owner"].strip(),
            data["from_key"].strip(),
            data["to_owner"].strip(),
            data["to_key"].strip(),
            move_id=move_id,
        )


@dataclass(frozen=True)
class MigrationManifest:
    """Declared English key moves and explicit owner retirements."""

    moves: tuple[MoveDeclaration, ...] = ()
    retired_owners: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": MIGRATIONS_SCHEMA_VERSION,
            "moves": [move.to_dict() for move in self.moves],
            "retired_owners": list(self.retired_owners),
        }


@dataclass(frozen=True)
class SyncCheckpoint:
    """Last successfully landed synchronization checkpoint."""

    last_synced_revision: str | None = None
    applied_move_ids: tuple[str, ...] = ()
    known_owners: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": CHECKPOINT_SCHEMA_VERSION,
            "last_synced_revision": self.last_synced_revision,
            "applied_move_ids": list(self.applied_move_ids),
            "known_owners": sorted(set(self.known_owners)),
        }


@dataclass(frozen=True)
class SyncResult:
    """Summary of a synchronization run."""

    changed: bool
    applied_moves: tuple[str, ...]
    pruned_keys: dict[str, list[str]]
    affected_locales: tuple[str, ...]
    files_written: tuple[Path, ...]
    files_removed: tuple[Path, ...]
    checkpoint_revision: str | None


def load_migrations(path: Path) -> MigrationManifest:
    """Load and validate declared moves and owner retirements."""
    if not path.exists():
        return MigrationManifest()
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f, object_pairs_hook=_unique_json_object)
    except json.JSONDecodeError as exc:
        raise SyncError(f"{path}:{exc.lineno}:{exc.colno}: error: {exc.msg}") from exc
    except OSError as exc:
        raise SyncError(f"{path}: error: {exc}") from exc

    if not isinstance(raw, dict):
        raise SyncError(f"{path}: migration manifest must be a JSON object")
    if raw.get("version") != MIGRATIONS_SCHEMA_VERSION:
        raise SyncError(f"{path}: unsupported migration manifest version {raw.get('version')!r}")
    raw_moves = raw.get("moves", [])
    if not isinstance(raw_moves, list):
        raise SyncError(f"{path}: 'moves' must be a JSON array")
    moves: list[MoveDeclaration] = []
    seen_ids: set[str] = set()
    for item in raw_moves:
        move = MoveDeclaration.from_dict(item)
        if move.move_id in seen_ids:
            raise SyncError(f"{path}: duplicate move id '{move.move_id}'")
        seen_ids.add(move.move_id)
        moves.append(move)

    raw_retired = raw.get("retired_owners", [])
    if not isinstance(raw_retired, list) or not all(
        isinstance(item, str) and item.strip() for item in raw_retired
    ):
        raise SyncError(f"{path}: 'retired_owners' must be a list of non-empty strings")

    return MigrationManifest(
        moves=tuple(moves),
        retired_owners=tuple(sorted(set(raw_retired))),
    )


def save_migrations(path: Path, manifest: MigrationManifest) -> None:
    _write_bytes_atomic(path, _serialize_json_bytes(manifest.to_dict()))


def load_checkpoint(path: Path) -> SyncCheckpoint:
    """Load and validate the synchronization checkpoint."""
    if not path.exists():
        return SyncCheckpoint()
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f, object_pairs_hook=_unique_json_object)
    except json.JSONDecodeError as exc:
        raise SyncError(f"{path}:{exc.lineno}:{exc.colno}: error: {exc.msg}") from exc
    except OSError as exc:
        raise SyncError(f"{path}: error: {exc}") from exc

    if not isinstance(raw, dict):
        raise SyncError(f"{path}: checkpoint must be a JSON object")
    if raw.get("version") != CHECKPOINT_SCHEMA_VERSION:
        raise SyncError(f"{path}: unsupported checkpoint version {raw.get('version')!r}")
    rev = raw.get("last_synced_revision")
    if rev is not None and (not isinstance(rev, str) or not rev.strip()):
        raise SyncError(f"{path}: invalid last_synced_revision {rev!r}")
    applied = raw.get("applied_move_ids", [])
    if not isinstance(applied, list) or not all(isinstance(x, str) and x for x in applied):
        raise SyncError(f"{path}: 'applied_move_ids' must be a list of non-empty strings")
    owners = raw.get("known_owners", [])
    if not isinstance(owners, list) or not all(isinstance(x, str) and x for x in owners):
        raise SyncError(f"{path}: 'known_owners' must be a list of non-empty strings")

    return SyncCheckpoint(
        last_synced_revision=rev,
        applied_move_ids=tuple(applied),
        known_owners=tuple(sorted(set(owners))),
    )


def detect_ambiguous_renames(
    base_english: Mapping[str, Mapping[str, Any]],
    head_english: Mapping[str, Mapping[str, Any]],
    declared_moves: Sequence[MoveDeclaration],
) -> list[tuple[tuple[str, str], tuple[str, str]]]:
    """Flag undeclared simultaneous removals and additions with identical English wording."""
    moved_sources = {(m.from_owner, m.from_key) for m in declared_moves}
    moved_targets = {(m.to_owner, m.to_key) for m in declared_moves}

    removed_by_fp: dict[str, list[tuple[str, str]]] = {}
    added_by_fp: dict[str, list[tuple[str, str]]] = {}

    all_owners = sorted(set(base_english) | set(head_english))
    for owner in all_owners:
        old_map = base_english.get(owner, {})
        new_map = head_english.get(owner, {})
        for key in sorted(set(old_map) - set(new_map)):
            if (owner, key) in moved_sources:
                continue
            try:
                fp = freshness.message_fingerprint(old_map[key])
            except ValueError:
                continue
            removed_by_fp.setdefault(fp, []).append((owner, key))
        for key in sorted(set(new_map) - set(old_map)):
            if (owner, key) in moved_targets:
                continue
            try:
                fp = freshness.message_fingerprint(new_map[key])
            except ValueError:
                continue
            added_by_fp.setdefault(fp, []).append((owner, key))

    ambiguous: list[tuple[tuple[str, str], tuple[str, str]]] = []
    for fp in sorted(set(removed_by_fp) & set(added_by_fp)):
        for src in removed_by_fp[fp]:
            for dst in added_by_fp[fp]:
                ambiguous.append((src, dst))
    return ambiguous


def _validate_move_plan(
    pending_moves: Sequence[MoveDeclaration],
    english_by_owner: Mapping[str, Mapping[str, Any]],
) -> None:
    """Validate destination existence, duplicate sources, collisions, and cycles."""
    # Check duplicate sources within a single pending batch and cycle detection.
    edges: dict[tuple[str, str], tuple[str, str]] = {}
    in_degree: dict[tuple[str, str], int] = {}
    for move in pending_moves:
        src = (move.from_owner, move.from_key)
        dst = (move.to_owner, move.to_key)
        if src == dst:
            raise SyncError(f"Self-move is not allowed: {move.from_owner}::{move.from_key}")
        if src in edges:
            raise SyncError(
                f"Duplicate move source '{move.from_owner}::{move.from_key}' in migration manifest"
            )
        edges[src] = dst
        in_degree[dst] = in_degree.get(dst, 0) + 1

    # Detect cycles by walking every chain.
    for start in edges:
        visited: set[tuple[str, str]] = set()
        curr: tuple[str, str] | None = start
        while curr is not None and curr in edges:
            if curr in visited:
                raise SyncError(
                    f"Cycle detected in move declarations involving {curr[0]}::{curr[1]}"
                )
            visited.add(curr)
            curr = edges[curr]

    # Detect colliding destinations (two distinct moves landing on the same node).
    for dst, count in in_degree.items():
        if count > 1:
            raise SyncError(f"Move destination collision on '{dst[0]}::{dst[1]}'")

    # Verify final destinations of chains exist in current English catalogs.
    later_sources: set[tuple[str, str]] = set()
    for move in reversed(pending_moves):
        later_sources.add((move.from_owner, move.from_key))
        dst = (move.to_owner, move.to_key)
        if dst in later_sources:
            # Intermediate node in a chain (e.g. A -> B -> C); final target checked on B -> C.
            continue
        owner_entries = english_by_owner.get(move.to_owner)
        if owner_entries is None:
            raise SyncError(f"Move '{move.move_id}' targets unknown owner '{move.to_owner}'")
        if move.to_key not in owner_entries:
            raise SyncError(
                f"Move '{move.move_id}' destination '{move.to_owner}::{move.to_key}' "
                "does not exist in the English catalog"
            )


def _find_key_collision(
    existing_keys: Mapping[str, Any], candidate: str, *, ignore_key: str | None = None
) -> str | None:
    """Return an exact, ancestor, or descendant key colliding with candidate."""
    if candidate in existing_keys and candidate != ignore_key:
        return candidate
    candidate_prefix = f"{candidate}."
    for existing in existing_keys:
        if existing == ignore_key:
            continue
        if existing.startswith(candidate_prefix) or candidate.startswith(f"{existing}."):
            return existing
    return None


def _set_nested(data: dict[str, Any], key_path: str, value: Any) -> None:
    parts = key_path.strip().split(".")
    curr = data
    for part in parts[:-1]:
        if part not in curr:
            curr[part] = {}
        elif not isinstance(curr[part], dict):
            raise SyncError(f"Cannot set '{key_path}': intermediate key '{part}' is not a mapping")
        curr = curr[part]
    curr[parts[-1]] = value


def _delete_nested(data: dict[str, Any], key_path: str) -> bool:
    parts = key_path.strip().split(".")
    curr = data
    stack: list[tuple[dict[str, Any], str]] = []
    for part in parts[:-1]:
        if not isinstance(curr, dict) or part not in curr:
            return False
        stack.append((curr, part))
        curr = curr[part]
    last = parts[-1]
    if isinstance(curr, dict) and last in curr:
        del curr[last]
        for parent, key in reversed(stack):
            if isinstance(parent.get(key), dict) and not parent[key]:
                del parent[key]
            else:
                break
        return True
    return False


def _build_nested_catalog(entries: Mapping[str, Any]) -> dict[str, Any]:
    nested: dict[str, Any] = {}
    for key in sorted(entries):
        _set_nested(nested, key, copy.deepcopy(entries[key]))
    return nested


def synchronize_locales(
    *,
    owner_masters: Mapping[str, Path],
    default_catalog: Path,
    locales: Sequence[str],
    load_catalog_fn: Callable[[Path], dict[str, Any]],
    flatten_catalog_fn: Callable[..., list[tuple[str, Any]]],
    approvals_by_locale: Mapping[str, Sequence[freshness.ReviewApproval]] | None = None,
    target_revision: str | None = None,
    verify_revision_fn: Callable[[str], bool] | None = None,
    dry_run: bool = False,
) -> SyncResult:
    """Synchronize all locale catalogs and review metadata transactionally.

    1. Validates all English catalogs, migration declarations, checkpoint state, and
       existing locale/metadata files before any write.
    2. Rejects undeclared owner removals, stale checkpoints, collisions, and cycles.
    3. Applies declared moves in order (transferring translations and review records
       together, including cross-owner and chained moves) before pruning deleted keys.
    4. Reconciles version-bound review approvals if provided.
    5. Writes only changed files atomically, rolling back every file if any write fails.
    """
    for master in owner_masters.values():
        if master.parent.resolve() != master.parent.absolute() or any(
            path.is_symlink() for path in master.parent.rglob("*")
        ):
            raise SyncError(f"Symlinked catalog tree: {master.parent}")
    mig_path = migrations_path(default_catalog)
    chk_path = checkpoint_path(default_catalog)
    manifest = load_migrations(mig_path)
    checkpoint = load_checkpoint(chk_path)

    # Validate checkpoint revision if verifier provided (detects stale/missing git history).
    if (
        checkpoint.last_synced_revision is not None
        and verify_revision_fn is not None
        and not verify_revision_fn(checkpoint.last_synced_revision)
    ):
        raise SyncError(
            f"Stale or unreachable synchronization checkpoint revision "
            f"'{checkpoint.last_synced_revision}'"
        )

    # Check undeclared owner removal before touching any locale.
    retired = set(manifest.retired_owners)
    current_owners = {o for o, p in owner_masters.items() if o not in retired or p.is_file()}
    missing_owners = sorted(set(checkpoint.known_owners) - current_owners - retired)
    if missing_owners:
        raise SyncError(
            "Undeclared owner removal detected (add to retired_owners to authorize): "
            + ", ".join(missing_owners)
        )

    # Load and validate all English catalogs.
    english_by_owner: dict[str, dict[str, Any]] = {}
    for owner, master in sorted(owner_masters.items()):
        if owner not in current_owners:
            continue
        if not master.is_file():
            raise SyncError(f"English catalog missing for owner '{owner}': {master}")
        try:
            english_by_owner[owner] = dict(flatten_catalog_fn(load_catalog_fn(master)))
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise SyncError(
                f"Failed to load English catalog for '{owner}' ({master}): {exc}"
            ) from exc

    applied_set = set(checkpoint.applied_move_ids)
    pending_moves = [move for move in manifest.moves if move.move_id not in applied_set]
    _validate_move_plan(pending_moves, english_by_owner)
    for move in pending_moves:
        if move.from_owner not in owner_masters or move.to_owner not in owner_masters:
            raise SyncError(f"Missing owner directory for move {move.move_id}")

    # Keep retired catalogs available as move sources until their entries are transferred.
    owner_masters = dict(owner_masters)
    all_locales = set(locales)
    for owner in retired - current_owners:
        master = owner_masters.get(owner)
        if master is None:
            continue
        english_by_owner[owner] = {}
        for folder in (master.parent, master.parent / freshness.METADATA_DIR_NAME):
            all_locales.update(
                f.stem
                for f in folder.glob("*.json")
                if f.name not in {"aliases.json", "en-US.json"}
            )
    # Plan all writes and removals in memory first.
    planned_writes: dict[Path, bytes] = {}
    planned_removals: set[Path] = set()
    pruned_keys: dict[str, list[str]] = {}
    affected_locales: set[str] = set()

    for locale in sorted(all_locales):
        safe_locale = freshness.validate_locale_code(locale)
        if safe_locale.casefold() == "en-us":
            raise SyncError("Cannot synchronize English as a community locale")
        locale_nested: dict[str, dict[str, Any]] = {}
        locale_flat: dict[str, dict[str, Any]] = {}
        locale_existed: dict[str, bool] = {}
        records_by_owner: dict[str, dict[str, freshness.ReviewRecord]] = {}
        meta_existed: dict[str, bool] = {}

        # Load every owner's locale catalog and review metadata strictly.
        for owner, master in sorted(owner_masters.items()):
            loc_file = master.parent / f"{safe_locale}.json"
            locale_existed[owner] = loc_file.is_file()
            if loc_file.is_file():
                try:
                    nested = load_catalog_fn(loc_file)
                    flat = dict(
                        flatten_catalog_fn(nested, master_keys=set(english_by_owner[owner]))
                    )
                except (OSError, ValueError, json.JSONDecodeError) as exc:
                    raise SyncError(
                        f"Malformed locale catalog for '{safe_locale}' ({loc_file}): {exc}"
                    ) from exc
                locale_nested[owner] = copy.deepcopy(nested)
                locale_flat[owner] = flat
            else:
                locale_nested[owner] = {}
                locale_flat[owner] = {}

            meta_file = freshness.metadata_path(master, safe_locale)
            meta_existed[owner] = meta_file.is_file()
            try:
                records_by_owner[owner] = dict(
                    freshness.load_review_metadata(
                        meta_file, expected_locale=safe_locale, expected_owner=owner
                    )
                )
            except ValueError as exc:
                raise SyncError(
                    f"Malformed review metadata for '{safe_locale}' ({meta_file}): {exc}"
                ) from exc

        # 1. Apply declared moves in declaration order before pruning.
        for move in pending_moves:
            src_owner, src_key = move.from_owner, move.from_key
            dst_owner, dst_key = move.to_owner, move.to_key

            has_tr = src_key in locale_flat[src_owner]
            has_rec = src_key in records_by_owner[src_owner]

            if has_tr:
                colliding = _find_key_collision(
                    locale_flat[dst_owner],
                    dst_key,
                    ignore_key=src_key if src_owner == dst_owner else None,
                )
                if colliding == dst_key:
                    raise SyncError(
                        f"Collision in locale '{safe_locale}': move '{move.move_id}' would "
                        f"overwrite existing translation at '{dst_owner}::{dst_key}'"
                    )
                if colliding is not None:
                    raise SyncError(
                        f"Collision in locale '{safe_locale}': move '{move.move_id}' "
                        f"to '{dst_owner}::{dst_key}' conflicts with existing translation "
                        f"at '{dst_owner}::{colliding}'"
                    )
                val = locale_flat[src_owner].pop(src_key)
                _delete_nested(locale_nested[src_owner], src_key)
                locale_flat[dst_owner][dst_key] = val
                _set_nested(locale_nested[dst_owner], dst_key, val)
                affected_locales.add(safe_locale)

            if has_rec:
                if dst_key in records_by_owner[dst_owner]:
                    raise SyncError(
                        f"Collision in locale '{safe_locale}': move '{move.move_id}' would "
                        f"overwrite existing review record at '{dst_owner}::{dst_key}'"
                    )
                rec = records_by_owner[src_owner].pop(src_key)
                records_by_owner[dst_owner][dst_key] = rec
                affected_locales.add(safe_locale)

        # 2. Reconcile version-bound approvals for this locale if supplied.
        locale_approvals = (
            list(approvals_by_locale.get(safe_locale, ())) if approvals_by_locale else []
        )
        for move in pending_moves:
            locale_approvals = [
                replace(approval, owner=move.to_owner, key=move.to_key)
                if (approval.owner, approval.key) == (move.from_owner, move.from_key)
                else approval
                for approval in locale_approvals
            ]
        for owner in sorted(owner_masters):
            reconciled, _ = freshness.reconcile_approvals(
                owner,
                english_entries=english_by_owner[owner],
                locale_entries=locale_flat[owner],
                existing_records=records_by_owner[owner],
                approvals=locale_approvals,
            )
            records_by_owner[owner] = reconciled

        # 3. Prune obsolete keys (absent from English) and their review records.
        for owner, master in sorted(owner_masters.items()):
            en_keys = set(english_by_owner[owner])
            obsolete_tr = sorted(set(locale_flat[owner]) - en_keys)
            for obs_key in obsolete_tr:
                locale_flat[owner].pop(obs_key, None)
                _delete_nested(locale_nested[owner], obs_key)
                pruned_keys.setdefault(safe_locale, []).append(f"{owner}::{obs_key}")
                affected_locales.add(safe_locale)

            obsolete_rec = sorted(set(records_by_owner[owner]) - en_keys)
            for obs_key in obsolete_rec:
                records_by_owner[owner].pop(obs_key, None)
                affected_locales.add(safe_locale)

            # Plan locale catalog write/removal only when content differs from disk.
            loc_file = master.parent / f"{safe_locale}.json"
            if locale_flat[owner]:
                new_bytes = _serialize_json_bytes(locale_nested[owner])
                old_bytes = loc_file.read_bytes() if locale_existed[owner] else None
                if old_bytes != new_bytes:
                    planned_writes[loc_file] = new_bytes
                    affected_locales.add(safe_locale)
            elif locale_existed[owner] and not locale_nested[owner]:
                # All entries were moved or pruned; remove empty locale file.
                planned_removals.add(loc_file)
                affected_locales.add(safe_locale)

            # Plan review metadata write/removal only when content differs from disk.
            meta_file = freshness.metadata_path(master, safe_locale)
            if records_by_owner[owner]:
                meta_payload = {
                    "version": freshness.METADATA_SCHEMA_VERSION,
                    "locale": safe_locale,
                    "owner": owner,
                    "entries": {
                        k: records_by_owner[owner][k].to_dict()
                        for k in sorted(records_by_owner[owner])
                    },
                }
                new_meta_bytes = _serialize_json_bytes(meta_payload)
                old_meta_bytes = meta_file.read_bytes() if meta_existed[owner] else None
                if old_meta_bytes != new_meta_bytes:
                    planned_writes[meta_file] = new_meta_bytes
                    affected_locales.add(safe_locale)
            elif meta_existed[owner]:
                planned_removals.add(meta_file)
                affected_locales.add(safe_locale)

    # Revision churn alone must never open a new synchronization PR.
    new_applied = list(checkpoint.applied_move_ids) + [m.move_id for m in pending_moves]
    new_checkpoint = SyncCheckpoint(
        last_synced_revision=(
            target_revision if target_revision is not None else checkpoint.last_synced_revision
        ),
        applied_move_ids=tuple(new_applied),
        known_owners=tuple(sorted(current_owners)),
    )
    checkpoint_bytes = _serialize_json_bytes(new_checkpoint.to_dict())
    checkpoint_changed = (
        bool(planned_writes)
        or bool(planned_removals)
        or bool(pending_moves)
        or checkpoint.known_owners != new_checkpoint.known_owners
    )
    if checkpoint_changed:
        planned_writes[chk_path] = checkpoint_bytes

    if not planned_writes and not planned_removals:
        return SyncResult(
            changed=False,
            applied_moves=(),
            pruned_keys={},
            affected_locales=(),
            files_written=(),
            files_removed=(),
            checkpoint_revision=checkpoint.last_synced_revision,
        )

    if dry_run:
        return SyncResult(
            changed=True,
            applied_moves=tuple(m.move_id for m in pending_moves),
            pruned_keys=pruned_keys,
            affected_locales=tuple(sorted(affected_locales)),
            files_written=tuple(sorted(planned_writes)),
            files_removed=tuple(sorted(planned_removals)),
            checkpoint_revision=new_checkpoint.last_synced_revision,
        )

    # Transactional commit with full rollback on any I/O failure.
    # Execute data writes and removals before checkpoint so a partial failure never advances it.
    data_writes = [
        (path, payload) for path, payload in sorted(planned_writes.items()) if path != chk_path
    ]
    ordered_writes = list(data_writes)
    if chk_path in planned_writes:
        ordered_writes.append((chk_path, planned_writes[chk_path]))

    backups: dict[Path, bytes | None] = {}
    for path, _ in ordered_writes:
        backups[path] = path.read_bytes() if path.is_file() else None
    for path in sorted(planned_removals):
        backups[path] = path.read_bytes() if path.is_file() else None

    try:
        for path, payload in data_writes:
            _write_bytes_atomic(path, payload)
        for path in sorted(planned_removals):
            if path.exists():
                path.unlink()
            if path.parent.name == freshness.METADATA_DIR_NAME and path.parent.is_dir():
                try:
                    path.parent.rmdir()
                except OSError:
                    pass
        if chk_path in planned_writes:
            _write_bytes_atomic(chk_path, planned_writes[chk_path])
    except OSError as exc:
        # Roll back every touched path to its exact pre-operation state.
        for path, original in backups.items():
            try:
                if original is None:
                    if path.exists():
                        path.unlink()
                else:
                    _write_bytes_atomic(path, original)
            except OSError:
                pass
        raise SyncError(f"Synchronization write failed and was rolled back: {exc}") from exc

    return SyncResult(
        changed=True,
        applied_moves=tuple(m.move_id for m in pending_moves),
        pruned_keys=pruned_keys,
        affected_locales=tuple(sorted(affected_locales)),
        files_written=tuple(path for path, _ in ordered_writes),
        files_removed=tuple(sorted(planned_removals)),
        checkpoint_revision=new_checkpoint.last_synced_revision,
    )
