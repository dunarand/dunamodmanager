#!/usr/bin/env python3
"""
i18n.py — Token-efficient CLI and management tool for translation catalogs.

Provides sub-commands to search, inspect, update, merge, and validate
nested JSON catalogs in src/dunamodmanager/translations/. The default audit checks
application, legacy and scoped plugin catalogs. Use --file to edit a specific catalog.

Usage:
    i18n.py inventory [--owner OWNER | --plugin ID | --workflow ID] [--json]
    i18n.py get <key>
    i18n.py set <key> <value> [--json]
    i18n.py merge <namespace> '<json_string>'
    i18n.py delete <key>
    i18n.py search <query> [--scope all|keys|values] [--limit N]
    i18n.py validate [--check-code]
"""

import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from scripts.i18n_tools.catalog import (
    deep_merge,
    delete_nested,
    flatten_catalog,
    get_nested,
    load_catalog,
    save_catalog_atomic,
    set_nested,
)
from scripts.i18n_tools.cli import main

# Repository translation integrations also import these catalog operations directly.
__all__ = [
    "deep_merge",
    "delete_nested",
    "flatten_catalog",
    "get_nested",
    "load_catalog",
    "main",
    "save_catalog_atomic",
    "set_nested",
]

if __name__ == "__main__":
    sys.exit(main())
