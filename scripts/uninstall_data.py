"""Conservative discovery and deletion for the standalone uninstaller.

This module deliberately avoids importing the application: inspection must work
without a usable installation, and must not create or migrate user databases.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any


class UnsafeCleanupError(ValueError):
    """Cleanup cannot establish that user data is safe to remove."""


def mount_points() -> set[Path]:
    """Include bind mounts, which Path.is_mount cannot always distinguish."""
    points = set()
    for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines():
        fields = line.split()
        if len(fields) < 6:
            raise UnsafeCleanupError("Cannot parse filesystem mount information")
        decoded = re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), fields[4])
        points.add(Path(decoded))
    return points


def reject_mounted_contents(root: Path) -> None:
    resolved = root.resolve()
    if any(point.is_relative_to(resolved) for point in mount_points()):
        raise UnsafeCleanupError(f"Refusing cleanup of mounted contents: {root}")


def read_mapping(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if path.is_symlink():
            raise UnsafeCleanupError(f"Broken metadata link: {path}") from None
        return {}
    if not isinstance(data, dict):
        raise UnsafeCleanupError(f"Expected an object in {path}")
    return data


def read_simple_staging_root(path: Path) -> str | None:
    """Accept flat scalar mappings when the full YAML parser is unavailable."""
    message = (
        f"Cannot read plugin configuration in {path} without PyYAML. "
        "Install python3-yaml and retry, or use --keep-data."
    )
    contents = path.read_text(encoding="utf-8")
    if re.search(r"[\x00-\x09\x0b-\x1f\x7f-\x9f\u2028\u2029]", contents):
        raise UnsafeCleanupError(message)

    keys = set()
    staging_root = None
    for line in contents.split("\n"):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        entry = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_-]*):(?: +(.*))?", line)
        if entry is None or entry[1] in keys:
            raise UnsafeCleanupError(message)
        key, scalar = entry.groups()
        keys.add(key)
        scalar = scalar or ""
        if scalar.startswith(("'", '"')):
            quoted = re.fullmatch(r"""('(?:[^']|'')*'|"(?:[^"\\]|\\.)*")(?: +#.*)? *""", scalar)
            if quoted is None:
                raise UnsafeCleanupError(message)
            try:
                value = (
                    quoted[1][1:-1].replace("''", "'")
                    if scalar.startswith("'")
                    else json.loads(quoted[1])
                )
            except ValueError as error:
                raise UnsafeCleanupError(message) from error
            if re.search(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]", value):
                raise UnsafeCleanupError(message)
        else:
            value = re.split(r"(?:^| +)#", scalar, maxsplit=1)[0].rstrip()
            if value in {"", "~", "null", "Null", "NULL"}:
                continue
            if not re.fullmatch(r"[\w./~][\w./~ '()-]*", value):
                raise UnsafeCleanupError(message)
            if key == "staging_root" and (
                not re.match(r"(?:/|~/|\.{1,2}(?:/|$)|[^\W\d])", value)
                or value.lower() in {"null", "true", "false", "yes", "no", "on", "off"}
            ):
                raise UnsafeCleanupError(message)
        if key == "staging_root" and value:
            staging_root = value
    if not keys:
        raise UnsafeCleanupError(message)
    return staging_root


def discover_roots(config_dir: Path) -> list[tuple[str, Path]]:
    """Read only explicit user overrides; do not initialize application state."""
    settings = read_mapping(config_dir / "settings.json")
    roots: set[tuple[str, Path]] = set()
    for key, kind in (("staging_root", "staging"), ("downloaded_mods_root", "downloads")):
        if settings.get(key):
            roots.add((kind, Path(os.path.abspath(Path(settings[key]).expanduser()))))
    files = sorted((config_dir / "plugins").rglob("*.yaml"))
    if not files:
        return sorted(roots)

    try:
        import yaml
    except ModuleNotFoundError:
        for path in files:
            if staging_root := read_simple_staging_root(path):
                roots.add(("staging", Path(os.path.abspath(Path(staging_root).expanduser()))))
    else:
        for path in files:
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8"))
            except yaml.YAMLError as error:
                raise UnsafeCleanupError(
                    f"Invalid plugin configuration in {path}: {error}"
                ) from error
            if not isinstance(data, dict):
                raise UnsafeCleanupError(f"Expected a plugin object in {path}")
            if data.get("staging_root"):
                roots.add(
                    ("staging", Path(os.path.abspath(Path(data["staging_root"]).expanduser())))
                )
    return sorted(roots)


def safe_root(path: Path, data_dir: Path) -> Path:
    """Reject broad directories, aliases, and roots containing other app data."""
    absolute = Path(os.path.abspath(path.expanduser()))
    logical_home = Path(os.path.abspath(Path.home()))
    physical_home = logical_home.resolve()
    if absolute.is_relative_to(logical_home):
        absolute = physical_home / absolute.relative_to(logical_home)
    resolved = absolute.resolve()
    protected = {physical_home, data_dir.resolve()}
    protected.update(Path(name) for name in ("/home", "/root", "/etc", "/usr", "/var", "/opt"))
    if absolute != resolved:
        raise UnsafeCleanupError(f"Refusing cleanup through a symlink: {path}")
    if any(root.is_relative_to(resolved) for root in protected):
        raise UnsafeCleanupError(f"Refusing cleanup of a broad directory: {path}")
    if resolved.is_mount():
        raise UnsafeCleanupError(f"Refusing cleanup of a mount point: {path}")
    return resolved


def staged_mods(root: Path) -> list[Path]:
    """A mod marker owns that mod directory, never an arbitrary ancestor."""
    if not root.is_dir() or root.is_symlink():
        return []
    if (root / ".dmm_staged").is_file() and not (root / ".dmm_staged").is_symlink():
        return [root]
    mods: list[Path] = []
    for child in root.iterdir():
        if not child.is_dir() or child.is_symlink():
            continue
        if (child / ".dmm_staged").is_file() and not (child / ".dmm_staged").is_symlink():
            mods.append(child)
        else:
            mods.extend(
                mod
                for mod in child.iterdir()
                if mod.is_dir()
                and not mod.is_symlink()
                and (mod / ".dmm_staged").is_file()
                and not (mod / ".dmm_staged").is_symlink()
            )
    return mods


def check_database_cleanup(data_dir: Path, *, check_enabled: bool) -> None:
    for filename in ("dmm.sqlite", "dunamodmanager.db"):
        database = data_dir / filename
        if database.is_symlink():
            raise UnsafeCleanupError(f"Cannot verify a linked database: {database}")
        if not database.exists():
            continue
        with closing(
            sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
        ) as connection:
            tables = {
                row[0]
                for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if (
                "game_removal_journal" in tables
                and connection.execute("SELECT 1 FROM game_removal_journal LIMIT 1").fetchone()
            ):
                raise UnsafeCleanupError(
                    "Game removal recovery is pending. Start DMM to recover before purging data."
                )
            if (
                check_enabled
                and "local_files" in tables
                and connection.execute(
                    "SELECT 1 FROM local_files WHERE status = 'Enabled' LIMIT 1"
                ).fetchone()
            ):
                raise UnsafeCleanupError(
                    "Mods are still enabled. Disable them in DMM before removing staging or metadata."
                )


def check_deployments(data_dir: Path, roots: list[Path]) -> None:
    """Fail closed before deleting records needed by canonical undeployment."""
    check_database_cleanup(data_dir, check_enabled=True)
    for root in roots:
        root = safe_root(root, data_dir)
        if root.exists():
            reject_mounted_contents(root)
        # Include legacy manifests whose extraction marker was lost. Deletion
        # still requires an extraction marker, but preflight must see deployments.
        mods = set(staged_mods(root))
        if root.is_dir():
            for pattern in (".dmm_manifest.json", "*/.dmm_manifest.json", "*/*/.dmm_manifest.json"):
                mods.update(path.parent for path in root.glob(pattern))
        for mod in mods:
            manifest = read_mapping(mod / ".dmm_manifest.json")
            if manifest.get("deployed_files"):
                raise UnsafeCleanupError(
                    f"Deployed files remain for {mod}. Disable the mod in DMM first."
                )


def delete_staging(root: Path, data_dir: Path) -> bool:
    root = safe_root(root, data_dir)
    if not root.exists():
        return True
    check_deployments(data_dir, [root])
    # Only known mod directories are owned. Even a default staging root can
    # contain unrelated files; a nested marker never authorizes removing them.
    parents = set()
    for mod in staged_mods(root):
        safe_root(mod, data_dir)
        print(f"Removing staged mod: {mod}")
        shutil.rmtree(mod)
        if mod != root:
            parents.add(mod.parent)
    if not root.exists():
        return True
    # Remove empty game containers, but preserve unknown files and directories.
    for child in parents:
        if child != root:
            try:
                child.rmdir()
            except OSError:
                if not any(child.iterdir()):
                    raise
    try:
        root.rmdir()
    except OSError:
        if not any(root.iterdir()):
            raise
        print(f"Preserving unrecognized staging contents: {root}", file=sys.stderr)
        return False
    return True


def check_downloads(root: Path, data_dir: Path, staging_roots: list[Path]) -> None:
    check_database_cleanup(data_dir, check_enabled=False)
    resolved = safe_root(root, data_dir)
    if not resolved.exists():
        return
    reject_mounted_contents(resolved)
    for staging in [data_dir / "staging", *staging_roots]:
        if staging.exists() or staging.is_symlink():
            staged = staging.resolve()
            if resolved.is_relative_to(staged) or staged.is_relative_to(resolved):
                raise UnsafeCleanupError(f"Downloads overlap staging: {root} and {staging}")


def delete_downloads(root: Path, data_dir: Path, staging_roots: list[Path] | None = None) -> bool:
    check_downloads(root, data_dir, staging_roots or [])
    if not root.exists():
        return True
    root = safe_root(root, data_dir)
    if root == (data_dir / "downloads").resolve():
        print(f"Removing downloaded archives: {root}")
        shutil.rmtree(root)
        return True
    # A custom root may be a shared Downloads folder. Database records identify
    # archives DMM downloaded; never recursively delete an arbitrary override.
    database = data_dir / "dmm.sqlite"
    if not database.exists():
        print(
            f"Preserving custom downloads without database ownership records: {root}",
            file=sys.stderr,
        )
        return False
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "downloaded_archives" not in tables:
            print(f"Preserving custom downloads without archive records: {root}", file=sys.stderr)
            return False
        records = connection.execute(
            "SELECT game_id, file_name FROM downloaded_archives"
        ).fetchall()
    parents = set()
    for game_id, file_name in records:
        # Database contents are untrusted too. Only direct game/archive names
        # may select a file; no absolute paths, traversal, or linked parents.
        if any(
            not name or Path(name).name != name or name in {".", ".."}
            for name in (game_id, file_name)
        ):
            raise UnsafeCleanupError("Invalid archive path in database")
        archive = root / game_id / file_name
        if archive.resolve().parent != root / game_id or archive.parent.is_symlink():
            raise UnsafeCleanupError(f"Archive escapes its download directory: {archive}")
        if archive.is_file() and not archive.is_symlink():
            print(f"Removing downloaded archive: {archive}")
            archive.unlink()
            parents.add(archive.parent)
    for child in parents:
        if not any(child.iterdir()):
            child.rmdir()
    if any(root.iterdir()):
        print(f"Preserving unrecognized custom download contents: {root}", file=sys.stderr)
        return False
    root.rmdir()
    return True


def _is_owned_clone_dir(clone: Path, data_dir: Path) -> bool:
    """Return True if ``clone`` is a DMM-owned staged update clone directory."""
    marker = clone / ".dmm_install_marker"
    if marker.is_file() and not marker.is_symlink():
        safe_root(marker, data_dir)
        if marker.read_bytes().rstrip(b"\n") == b"dunamodmanager-install-v1":
            return True
    pyproject = clone / "pyproject.toml"
    init_py = clone / "src" / "dunamodmanager" / "__init__.py"
    if (
        pyproject.is_file()
        and not pyproject.is_symlink()
        and init_py.is_file()
        and not init_py.is_symlink()
    ):
        safe_root(pyproject, data_dir)
        safe_root(init_py, data_dir)
        import tomllib

        try:
            project = tomllib.loads(pyproject.read_text(encoding="utf-8")).get("project")
        except OSError, ValueError:
            return False
        return isinstance(project, dict) and project.get("name") == "dunamodmanager"
    return False


def delete_backups(data_dir: Path) -> bool:
    """Remove marked installer trees, updater containers, and owned clone orphans."""
    complete = True
    owned = []
    for backup in sorted(data_dir.glob("app.backup.*")):
        safe_root(backup, data_dir)
        if not backup.is_dir():
            print(f"Preserving unrecognized application backup: {backup}", file=sys.stderr)
            complete = False
            continue
        reject_mounted_contents(backup)
        # The installer moves the old tree directly; the updater wraps it in
        # a container with recovery metadata. A name alone never proves ownership.
        tree = backup
        marker = tree / ".dmm_install_marker"
        if not marker.exists() and not marker.is_symlink():
            tree = backup / "app"
            marker = tree / ".dmm_install_marker"
        safe_root(tree, data_dir)
        if (
            not marker.is_file()
            or marker.is_symlink()
            or marker.read_bytes().rstrip(b"\n") != b"dunamodmanager-install-v1"
            or (
                tree != backup
                and any(
                    child.name not in {"app", ".dmm_update_recovery.json"}
                    or (child.name != "app" and (child.is_symlink() or not child.is_file()))
                    for child in backup.iterdir()
                )
            )
        ):
            print(f"Preserving unrecognized application backup: {backup}", file=sys.stderr)
            complete = False
            continue
        owned.append(backup)
    for clone in sorted(data_dir.glob("app.clone.*")):
        safe_root(clone, data_dir)
        if not clone.is_dir():
            print(f"Preserving unrecognized application clone: {clone}", file=sys.stderr)
            complete = False
            continue
        reject_mounted_contents(clone)
        if not _is_owned_clone_dir(clone, data_dir):
            print(f"Preserving unrecognized application clone: {clone}", file=sys.stderr)
            complete = False
            continue
        owned.append(clone)
    for path in owned:
        if path.name.startswith("app.clone."):
            print(f"Removing orphaned application clone: {path}")
        else:
            print(f"Removing previous application backup: {path}")
        shutil.rmtree(path)
    return complete


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=(
            "discover",
            "check-deployments",
            "check-downloads",
            "staging",
            "downloads",
            "backups",
        ),
    )
    parser.add_argument("data_dir", type=Path)
    parser.add_argument("paths", nargs="+", type=Path)
    parser.add_argument("--staging-root", action="append", type=Path, default=[])
    args = parser.parse_args()
    try:
        if args.command == "discover":
            for kind, path in discover_roots(args.paths[0]):
                sys.stdout.buffer.write(f"{kind}\0{path}\0".encode())
        elif args.command == "check-deployments":
            check_deployments(args.data_dir, args.paths)
        elif args.command == "check-downloads":
            for path in args.paths:
                check_downloads(path, args.data_dir, args.staging_root)
        elif args.command == "staging":
            return 0 if delete_staging(args.paths[0], args.data_dir) else 2
        elif args.command == "backups":
            return 0 if delete_backups(args.data_dir) else 2
        else:
            return 0 if delete_downloads(args.paths[0], args.data_dir, args.staging_root) else 2
    except (OSError, ValueError, TypeError, sqlite3.Error, ImportError) as error:
        print(f"Cannot safely clean DMM data: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
