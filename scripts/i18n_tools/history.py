"""Read catalog snapshots and verify synchronization history in Git."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from dunamodmanager.core.message_contracts import locale_entry_problem

from . import catalog as catalogs
from .sync import (
    SyncError,
    load_migrations,
    migrations_path,
)


def _git(*args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=catalogs.ROOT, capture_output=True, text=True, check=False
    )
    if result.returncode:
        raise SyncError(result.stderr.strip() or "Git inventory read failed")
    return result.stdout


def commit(ref: str) -> str:
    return _git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").strip()


def git_masters(revision: str) -> dict[str, Path]:
    names = _git(
        "ls-tree",
        "-r",
        "--name-only",
        "-z",
        revision,
        "--",
        "src/dunamodmanager/translations",
        "src/dunamodmanager/configs/plugins",
    )
    paths = [
        catalogs.ROOT / name
        for name in names.split("\0")
        if name.endswith("/translations/en-US.json")
        or name.endswith("/translations/game_plugins/en-US.json")
    ]
    return {catalogs.catalog_owner(path): path for path in paths}


def load_git_catalog(base_ref: str, path: Path) -> dict[str, Any] | None:
    rel = path.relative_to(catalogs.ROOT).as_posix()
    if not _git("ls-tree", base_ref, "--", rel):
        return None
    data = json.loads(
        _git("show", f"{base_ref}:{rel}"), object_pairs_hook=catalogs.unique_catalog_object
    )
    if not isinstance(data, dict):
        raise ValueError(f"{base_ref}:{rel}: catalog root must be a JSON object")
    return data


def verify_history(previous: str, target: str) -> bool:
    start, end = commit(previous), commit(target)
    if _git("merge-base", start, end).strip() != start:
        return False
    revisions = _git(
        "rev-list",
        "--reverse",
        "--first-parent",
        f"{start}..{end}",
        "--",
        "src/dunamodmanager/translations/en-US.json",
        ":(glob)src/dunamodmanager/configs/plugins/**/translations/en-US.json",
    ).splitlines()
    inventory: dict[str, dict[str, Any]] = {}
    removed: set[tuple[str, str]] = set()
    retired = set(load_migrations(migrations_path(catalogs.DEFAULT_CATALOG)).retired_owners)
    for revision in (start, *revisions):
        current = {}
        for owner, path in git_masters(revision).items():
            catalog = load_git_catalog(revision, path)
            if catalog is None:
                raise SyncError(f"Missing {owner} at {revision}")
            current[owner] = dict(catalogs.flatten_catalog(catalog))
            for key, value in current[owner].items():
                if not isinstance(value, (str, dict)) or locale_entry_problem(value, value):
                    raise SyncError(f"Invalid English {owner}::{key} at {revision}")
        lost = set(inventory) - set(current) - retired
        if "app" not in current or lost:
            raise SyncError(f"Incomplete inventory at {revision}: {sorted(lost)}")
        for owner, old in inventory.items():
            removed.update((owner, key) for key in old.keys() - current.get(owner, {}).keys())
        # Reintroducing a deleted key before the bot lands a cleanup would
        # silently attach old translations to a potentially unrelated message.
        reused = {(o, k) for o, k in removed if k in current.get(o, {})}
        if reused:
            print(
                f"Review deleted and reintroduced keys at {revision}: {sorted(reused)}",
                file=sys.stderr,
            )
            removed.difference_update(reused)
        inventory = current
    return True
