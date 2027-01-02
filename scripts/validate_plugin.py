#!/usr/bin/env python3
"""Standalone validator for dunamodmanager game plugins.

Validates game.yaml, troubleshoot.yaml, and tools.yaml against
expected schemas and deployment rules.

Usage:
    python scripts/validate_plugin.py <path_to_plugin_dir>
    python scripts/validate_plugin.py --all
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

try:
    import yaml
except ImportError:
    print("Error: PyYAML is required. Run 'pip install pyyaml'.", file=sys.stderr)
    sys.exit(1)


ROOT = Path(__file__).resolve().parent.parent
PLUGINS_DIR = ROOT / "src" / "dunamodmanager" / "configs" / "plugins"

sys.path.insert(0, str(ROOT / "src"))
from dunamodmanager.core.plugins import validation  # noqa: E402
from dunamodmanager.core.plugins.overlay import (  # noqa: E402
    BUNDLED_INDEX_FILENAME,
    build_bundled_plugin_index,
)
from dunamodmanager.core.plugins.validation import (  # noqa: E402
    format_diagnostic,
    plugin_files,
    validate_game_yaml,
)
from dunamodmanager.core.utils.atomic_io import atomic_write_json  # noqa: E402


def bundled_message_errors(path: Path) -> list[str]:
    if (
        path.is_symlink()
        or not path.is_file()
        or not path.resolve().is_relative_to(PLUGINS_DIR.resolve())
    ):
        return []
    if __package__:
        from .plugin_messages import display_fields
    else:
        from plugin_messages import display_fields

    try:
        return [
            f"{path}:{field.line}: error: {field.error}"
            for field in display_fields(path)
            if field.error
        ]
    except (OSError, ValueError, yaml.YAMLError) as exc:
        return [str(exc)]


def validate_troubleshoot_yaml(path: Path) -> list[str]:
    return validation.validate_troubleshoot_yaml(path) + bundled_message_errors(path)


def validate_tools_yaml(path: Path) -> list[str]:
    return validation.validate_tools_yaml(path) + bundled_message_errors(path)


FILE_VALIDATORS = {
    "game.yaml": validate_game_yaml,
    "tools.yaml": validate_tools_yaml,
    "troubleshoot.yaml": validate_troubleshoot_yaml,
    "troubleshooting.yaml": validate_troubleshoot_yaml,
}


def validate_plugin_dir(plugin_dir: Path) -> list[str]:
    """Validate all configuration files within a plugin directory."""
    if not plugin_dir.is_dir():
        return [f"Directory not found: {plugin_dir}"]
    return [
        issue for path in plugin_files(plugin_dir) for issue in FILE_VALIDATORS[path.name](path)
    ]


def validate_bundled_index(plugins_dir: Path = PLUGINS_DIR) -> list[str]:
    """Verify that the bundled plugin alias index matches all bundled game.yaml files."""
    index_path = plugins_dir / BUNDLED_INDEX_FILENAME
    try:
        expected = build_bundled_plugin_index(plugins_dir)
    except (OSError, yaml.YAMLError) as exc:
        return [f"Failed to build bundled plugin index for {plugins_dir}: {exc}"]
    if not index_path.is_file():
        return [
            f"Missing bundled plugin index {index_path}. "
            "Run 'python scripts/validate_plugin.py --write-index' to generate it."
        ]
    try:
        actual = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [
            f"Invalid bundled plugin index {index_path}: {exc}. "
            "Run 'python scripts/validate_plugin.py --write-index' to regenerate it."
        ]
    if actual != expected:
        return [
            f"Stale bundled plugin index {index_path}. "
            "Run 'python scripts/validate_plugin.py --write-index' to update it."
        ]
    return []


def write_bundled_index(plugins_dir: Path = PLUGINS_DIR) -> Path:
    """Regenerate the bundled plugin alias index atomically."""
    index_path = plugins_dir / BUNDLED_INDEX_FILENAME
    atomic_write_json(index_path, build_bundled_plugin_index(plugins_dir))
    return index_path


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Validate dunamodmanager game plugin configurations"
    )
    parser.add_argument("path", nargs="?", help="Path to a plugin directory or supported YAML file")
    parser.add_argument("--all", action="store_true", help="Validate all bundled game plugins")
    parser.add_argument(
        "--write-index",
        action="store_true",
        help="Regenerate the bundled plugin lookup index JSON",
    )

    args = parser.parse_args()

    if args.write_index:
        if args.path:
            parser.error("path and --write-index are mutually exclusive")
        index_path = write_bundled_index(PLUGINS_DIR)
        print(f"Wrote bundled plugin index: {index_path}")
        if not args.all:
            return 0

    if args.all and args.path:
        parser.error("path and --all are mutually exclusive")
    if args.all:
        try:
            targets = [
                d for d in PLUGINS_DIR.iterdir() if d.is_dir() and not d.name.startswith(("_", "."))
            ]
            workflows = PLUGINS_DIR / "_workflows"
            if workflows.is_dir():
                targets.extend(d for d in workflows.iterdir() if d.is_dir())
        except OSError as error:
            print(f"Cannot discover plugins: {error}", file=sys.stderr)
            return 1
        if not targets:
            print(f"No plugin directories found in {PLUGINS_DIR}", file=sys.stderr)
            return 1
    elif args.path:
        target = Path(args.path)
        if not target.exists():
            print(f"Path not found: {target}", file=sys.stderr)
            return 1
        if not target.is_dir() and (not target.is_file() or target.name not in FILE_VALIDATORS):
            print(f"Unsupported configuration target: {target}", file=sys.stderr)
            return 1
        targets = [target]
    else:
        parser.print_help()
        return 1

    total_errors = total_files = 0
    for target in sorted(targets):
        paths = plugin_files(target) if target.is_dir() else [target]
        total_files += len(paths)
        for path in paths:
            errors = FILE_VALIDATORS[path.name](path)
            total_errors += len(errors)
            for err in errors:
                print(format_diagnostic(path, err), file=sys.stderr)

    if args.all:
        index_errors = validate_bundled_index(PLUGINS_DIR)
        total_errors += len(index_errors)
        for err in index_errors:
            print(err, file=sys.stderr)

    if total_errors > 0:
        print(
            f"Plugin validation failed: {total_errors} issue(s) across {total_files} files.",
            file=sys.stderr,
        )
        return 1

    print(
        f"All plugin configurations validated successfully ({total_files} files across {len(targets)} targets)."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
