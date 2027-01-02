import functools
import logging
import os
from pathlib import Path

from dunamodmanager.core.utils.formatting import format_date
from dunamodmanager.gui.file_icons import get_file_icon_name
from dunamodmanager.gui.utils.desktop import (
    reveal_in_file_manager as show_in_file_manager,
)

logger = logging.getLogger(__name__)


def format_iso_time(val: str | None) -> str:
    """Format an ISO time string using the centralized date formatter."""
    return format_date(val)


def format_archive_tree(paths: list[str]) -> str:
    """Format a list of file paths into a directory tree string."""
    tree = {}
    for path in paths:
        parts = [p for p in path.replace("\\", "/").split("/") if p]
        current = tree
        for part in parts:
            if part not in current:
                current[part] = {}
            current = current[part]

    def build_tree_string(node: dict, prefix: str = "") -> list[str]:
        lines = []
        keys = sorted(node.keys())
        for i, key in enumerate(keys):
            is_last = i == len(keys) - 1
            pointer = "└── " if is_last else "├── "

            lines.append(prefix + pointer + key)

            if node[key]:
                extension = "    " if is_last else "│   "
                lines.extend(build_tree_string(node[key], prefix + extension))
        return lines

    if not tree:
        return "Empty archive."
    return "\n".join(build_tree_string(tree))


def build_nested_file_tree(paths: list[str]) -> dict:
    """
    Given a list of path strings, returns a nested dictionary representing
    the directory hierarchy.
    """
    root: dict = {}
    for p in paths:
        is_explicit_dir = p.endswith(("/", "\\"))
        norm = p.replace("\\", "/").strip("/")
        if not norm:
            continue
        parts = norm.split("/")
        curr = root
        for idx, part in enumerate(parts):
            is_last = idx == len(parts) - 1
            if is_last and not is_explicit_dir:
                if part not in curr or curr[part] is None:
                    curr[part] = None
            else:
                if part not in curr or curr[part] is None:
                    curr[part] = {}
                curr = curr[part]
    return root


@functools.lru_cache(maxsize=128)
def get_archive_contents(archive_path: Path) -> list[str]:
    """Inspect and return list of file paths inside a compressed archive."""
    from dunamodmanager.core.archive import get_archive_file_list

    return get_archive_file_list(archive_path)


_get_cached_archive_contents = get_archive_contents


def get_staged_entries_and_size(staging_dir: Path) -> tuple[list[str], int]:
    """Return all relative paths and total size in staging directory in a single pass."""
    if not staging_dir.exists() or not staging_dir.is_dir():
        return [], 0

    entries: list[str] = []
    total_size = 0
    for root, dirs, files in os.walk(staging_dir):
        root_path = Path(root)
        try:
            rel_root = root_path.relative_to(staging_dir)
        except ValueError as e:
            logger.debug("Path %s not relative to staging_dir %s: %s", root_path, staging_dir, e)
            continue

        for d in sorted(dirs):
            if d.startswith(".dmm_"):
                continue
            rel_dir = (rel_root / d).as_posix() + "/"
            entries.append(rel_dir)

        for f in sorted(files):
            if f.startswith(".dmm_"):
                continue
            f_path = root_path / f
            try:
                total_size += f_path.stat().st_size
            except OSError as e:
                logger.debug("Failed stating %s during size calculation: %s", f_path, e)
            rel_f = (rel_root / f).as_posix()
            entries.append(rel_f)

    return entries, total_size


def get_staged_entries(staging_dir: Path) -> list[str]:
    """Return all relative paths in staging directory."""
    entries, _ = get_staged_entries_and_size(staging_dir)
    return entries


def get_effective_scale_factor(widget: object) -> int:
    """Return display scale factor (1 or 2), checking parent/root when unrealized."""
    scales: list[int] = []
    for candidate in (widget,):
        fn = getattr(candidate, "get_scale_factor", None)
        if callable(fn):
            val = fn()
            if isinstance(val, int) and val > 0:
                scales.append(val)
    realized_fn = getattr(widget, "get_realized", None)
    is_realized = bool(realized_fn()) if callable(realized_fn) else True
    if not is_realized:
        for parent_attr in ("get_transient_for", "get_root"):
            parent_fn = getattr(widget, parent_attr, None)
            parent = parent_fn() if callable(parent_fn) else None
            if parent is not None and parent is not widget:
                p_scale_fn = getattr(parent, "get_scale_factor", None)
                if callable(p_scale_fn):
                    val = p_scale_fn()
                    if isinstance(val, int) and val > 0:
                        scales.append(val)
    if not scales:
        return 2
    return max(1, min(2, max(scales)))


__all__ = [
    "format_iso_time",
    "format_archive_tree",
    "get_file_icon_name",
    "build_nested_file_tree",
    "show_in_file_manager",
    "get_archive_contents",
    "get_staged_entries_and_size",
    "get_staged_entries",
    "get_effective_scale_factor",
    "_get_cached_archive_contents",
]
