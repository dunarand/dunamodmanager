"""Read and edit individual catalogs from the command line."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import catalog as catalogs


def cmd_get(args: argparse.Namespace) -> int:
    catalog_path = Path(args.file) if args.file else catalogs.DEFAULT_CATALOG
    data = catalogs.load_catalog(catalog_path)
    val = catalogs.get_nested(data, args.key)
    if val is None:
        print(f"Key not found: {args.key}", file=sys.stderr)
        return 1
    if isinstance(val, (dict, list)):
        print(json.dumps(val, indent=2, ensure_ascii=False))
    else:
        print(val)
    return 0


def cmd_set(args: argparse.Namespace) -> int:
    catalog_path = Path(args.file) if args.file else catalogs.DEFAULT_CATALOG
    data = catalogs.load_catalog(catalog_path)

    raw_val = args.value
    if args.json:
        try:
            val = json.loads(raw_val, object_pairs_hook=catalogs.unique_catalog_object)
        except (json.JSONDecodeError, ValueError) as exc:
            print(f"Error parsing JSON value: {exc}", file=sys.stderr)
            return 1
    else:
        val = raw_val

    catalogs.set_nested(data, args.key, val)
    catalogs.save_catalog_atomic(catalog_path, data)
    print(f"✓ Updated '{args.key}' in {catalog_path}")
    return 0


def cmd_merge(args: argparse.Namespace) -> int:
    catalog_path = Path(args.file) if args.file else catalogs.DEFAULT_CATALOG
    data = catalogs.load_catalog(catalog_path)

    try:
        if args.data.startswith("@"):
            content = Path(args.data[1:]).read_text(encoding="utf-8")
        else:
            content = args.data
        incoming = json.loads(content, object_pairs_hook=catalogs.unique_catalog_object)
        if not isinstance(incoming, dict):
            raise ValueError("Merged payload must be a JSON object.")
    except Exception as exc:
        print(f"Error parsing merge payload: {exc}", file=sys.stderr)
        return 1

    if args.namespace:
        curr = catalogs.get_nested(data, args.namespace)
        if curr is None or not isinstance(curr, dict):
            catalogs.set_nested(data, args.namespace, {})
            curr = catalogs.get_nested(data, args.namespace)
        catalogs.deep_merge(curr, incoming)
    else:
        catalogs.deep_merge(data, incoming)

    catalogs.save_catalog_atomic(catalog_path, data)
    print(f"✓ Merged namespace '{args.namespace or '<root>'} into {catalog_path}")
    return 0


def cmd_delete(args: argparse.Namespace) -> int:
    catalog_path = Path(args.file) if args.file else catalogs.DEFAULT_CATALOG
    data = catalogs.load_catalog(catalog_path)
    if catalogs.delete_nested(data, args.key):
        catalogs.save_catalog_atomic(catalog_path, data)
        print(f"✓ Deleted '{args.key}' from {catalog_path}")
        return 0
    print(f"Key not found: {args.key}", file=sys.stderr)
    return 1


def cmd_search(args: argparse.Namespace) -> int:
    catalog_path = Path(args.file) if args.file else catalogs.DEFAULT_CATALOG
    data = catalogs.load_catalog(catalog_path)
    query = args.query.lower()
    scope = args.scope
    limit = args.limit

    flattened = catalogs.flatten_catalog(data)
    matches: list[tuple[str, Any]] = []

    for full_key, val in flattened:
        key_matches = query in full_key.lower()
        val_str = json.dumps(val, ensure_ascii=False) if isinstance(val, dict) else str(val)
        val_matches = query in val_str.lower()

        if scope == "keys" and key_matches:
            matches.append((full_key, val))
        elif scope == "values" and val_matches:
            matches.append((full_key, val))
        elif scope == "all" and (key_matches or val_matches):
            matches.append((full_key, val))

    if not matches:
        print(f"No translation entries found matching: '{args.query}'")
        return 0

    print(f"Found {len(matches)} matching translation(s):")
    for k, v in matches[:limit]:
        if isinstance(v, dict):
            val_repr = json.dumps(v, ensure_ascii=False)
        else:
            val_repr = f'"{v}"'
        print(f"  {k}: {val_repr}")

    if len(matches) > limit:
        print(f"  ... and {len(matches) - limit} more (increase --limit to view all)")
    return 0
