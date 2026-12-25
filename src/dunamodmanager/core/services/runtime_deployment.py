"""Synchronize deployed files for games without a managed load-order manifest."""

from collections import defaultdict
from pathlib import Path

from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.db.repositories.overwrite_repo import OverwriteRepository
from dunamodmanager.core.deployment_lock import hold_deployment_lock
from dunamodmanager.core.models.mod_component import ModComponent
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentManifest, DeploymentManifestError
from dunamodmanager.core.staging import (
    DeploymentOwnershipError,
    RuntimeDeploymentSwitch,
    _deployment_transaction,
    build_staging_index,
    recover_interrupted_lifecycle_journals,
)


class RuntimeInventoryError(RuntimeError):
    """Raised when enabled runtime components cannot be reconciled with staging inventory."""


def _read_staged_marker(directory: Path) -> str | None:
    """Return the archive file name from .dmm_staged if readable, else None."""
    marker = directory / ".dmm_staged"
    try:
        value = marker.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value or None


def _resolve_overwrite_order(
    pending_entries: list[tuple[Path, DeploymentManifest]],
    switch: RuntimeDeploymentSwitch,
    plugin: BaseGamePlugin,
    db: DatabaseManager,
    game_domain: str,
) -> list[tuple[Path, DeploymentManifest]]:
    """Order pending components so saved overwrite rules decide shared destination winners."""
    if len(pending_entries) < 2:
        return pending_entries

    active_profile = db.profiles.get_active_profile(game_domain)
    profile_id = str(active_profile["profile_id"]) if active_profile is not None else "default"
    rules = db.overwrites.get_mod_overwrites(game_domain, profile_id)
    if not rules:
        return pending_entries

    by_dest: dict[tuple[str, str], list[tuple[Path, DeploymentManifest]]] = defaultdict(list)
    for directory, manifest in pending_entries:
        for record in manifest.deployed_files:
            dest_id = switch.destination_id(plugin, record)
            if dest_id == record.target_root:
                continue
            dest_key = (dest_id, record.rel_path.casefold())
            bucket = by_dest[dest_key]
            if all(existing_dir != directory for existing_dir, _ in bucket):
                bucket.append((directory, manifest))

    competing_groups = {k: v for k, v in by_dest.items() if len(v) > 1}
    if not competing_groups:
        return pending_entries

    # Expand rules against both directory-name and archive-name component selectors.
    all_nodes: list[ModComponent] = []
    selectors_by_dir: dict[Path, list[str]] = {}
    for directory, manifest in pending_entries:
        dir_comp = ModComponent(manifest.mod_uid, directory.name)
        file_comp = ModComponent(manifest.mod_uid, manifest.file_name)
        all_nodes.extend((dir_comp, file_comp))
        selectors_by_dir[directory] = list(dict.fromkeys((dir_comp.key, file_comp.key)))

    adjacency = OverwriteRepository.build_graph(rules, all_nodes)

    def _dominates(winner_dir: Path, loser_dir: Path) -> bool:
        win_keys = selectors_by_dir[winner_dir]
        lose_keys = selectors_by_dir[loser_dir]
        win_reaches_lose = any(
            OverwriteRepository._has_path(adjacency, wk, lk) for wk in win_keys for lk in lose_keys
        )
        if not win_reaches_lose:
            return False
        lose_reaches_win = any(
            OverwriteRepository._has_path(adjacency, lk, wk) for lk in lose_keys for wk in win_keys
        )
        return not lose_reaches_win

    before_edges: dict[Path, set[Path]] = defaultdict(set)
    in_degree: dict[Path, int] = {directory: 0 for directory, _ in pending_entries}
    for dest_key, candidates in competing_groups.items():
        winners = [
            cand_dir
            for cand_dir, _ in candidates
            if all(
                other_dir == cand_dir or _dominates(cand_dir, other_dir)
                for other_dir, _ in candidates
            )
        ]
        if len(winners) == 1:
            winner_dir = winners[0]
            switch.preferred_winners[dest_key] = winner_dir
            for other_dir, _ in candidates:
                if other_dir != winner_dir and other_dir not in before_edges[winner_dir]:
                    before_edges[winner_dir].add(other_dir)
                    in_degree[other_dir] += 1

    entry_by_dir = {directory: (directory, manifest) for directory, manifest in pending_entries}
    order_pos = {directory: idx for idx, (directory, _) in enumerate(pending_entries)}
    ready = sorted(
        (directory for directory, deg in in_degree.items() if deg == 0),
        key=lambda d: order_pos[d],
    )
    ordered: list[tuple[Path, DeploymentManifest]] = []
    while ready:
        current = ready.pop(0)
        ordered.append(entry_by_dir[current])
        for nxt in before_edges.get(current, ()):
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                ready.append(nxt)
                ready.sort(key=lambda d: order_pos[d])

    if len(ordered) != len(pending_entries):
        raise DeploymentOwnershipError(
            "Cyclic overwrite rules prevent ordering runtime deployment components"
        )
    return ordered


def sync_runtime_deployment(plugin: BaseGamePlugin, db: DatabaseManager) -> None:
    """Move enabled components to the selected runtime before game launch."""
    if not plugin.deployment_root:
        return
    game_domain = plugin.domain_name or plugin.game_id
    with hold_deployment_lock(game_domain, db=db):
        if _deployment_transaction.get() is None:
            recover_interrupted_lifecycle_journals(game_domain, db=db)
        switch = RuntimeDeploymentSwitch(plugin.get_runtime_target_ids())
        if not switch.target_ids:
            return
        enabled = db.profiles.get_active_enabled_components(game_domain)
        if not enabled:
            return
        enabled_uids = {uid for uid, _ in enabled}
        index = build_staging_index(game_domain, mod_uids=enabled_uids)
        matched: set[tuple[str, str]] = set()
        enabled_entries: list[tuple[Path, DeploymentManifest]] = []
        inventory_errors: list[str] = []

        for uid in sorted(enabled_uids):
            directories = sorted(index.mod_uid_dirs.get(uid, ()))
            for directory in directories:
                if directory.is_symlink():
                    continue
                manifest_path = directory / ".dmm_manifest.json"
                staged_name = _read_staged_marker(directory)
                try:
                    manifest = DeploymentManifest.load_strict(manifest_path)
                except DeploymentManifestError as err:
                    if staged_name is None or (uid, staged_name) in enabled:
                        inventory_errors.append(str(err))
                    continue
                if manifest is None:
                    if staged_name is not None and (uid, staged_name) in enabled:
                        inventory_errors.append(
                            f"Missing deployment manifest for enabled component "
                            f"'{staged_name}' at '{directory}'"
                        )
                    continue
                if manifest.mod_uid != uid:
                    if (uid, manifest.file_name) in enabled or (
                        staged_name is not None and (uid, staged_name) in enabled
                    ):
                        inventory_errors.append(
                            f"Deployment manifest UID mismatch at '{manifest_path}': "
                            f"expected '{uid}', found '{manifest.mod_uid}'"
                        )
                    continue
                comp_key = (uid, manifest.file_name)
                if comp_key in enabled:
                    matched.add(comp_key)
                    enabled_entries.append((directory, manifest))

        missing = sorted(enabled - matched)
        if missing:
            for uid, file_name in missing:
                inventory_errors.append(
                    f"Unresolved staging inventory for enabled component '{file_name}' ({uid})"
                )
        if inventory_errors:
            unique_errors = list(dict.fromkeys(inventory_errors))
            raise RuntimeInventoryError(
                f"Cannot synchronize runtime deployment for '{game_domain}': "
                + "; ".join(unique_errors)
            )

        pending_entries: list[tuple[Path, DeploymentManifest]] = []
        active_entries: list[tuple[Path, DeploymentManifest]] = []
        for entry in enabled_entries:
            if switch.needs_move(plugin, entry[1]):
                pending_entries.append(entry)
            else:
                active_entries.append(entry)

        if active_entries:
            issues = switch.verify_active_deployments(active_entries, plugin)
            if issues:
                raise DeploymentOwnershipError(
                    f"Active runtime deployment for '{game_domain}' requires recovery: "
                    + "; ".join(issues)
                )

        if pending_entries:
            ordered_pending = _resolve_overwrite_order(
                pending_entries, switch, plugin, db, game_domain
            )
            switch.move([directory for directory, _ in ordered_pending], plugin, db=db)
