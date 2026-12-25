"""Shared low-level helpers for extracting manifest/profile fields from DB rows."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from typing import Any


def _extract_profile_id_from_row(row: Any) -> str | None:
    """Extract profile_id safely from dict, sqlite3.Row, or string values."""
    if row is None:
        return None
    if isinstance(row, Mapping):
        val = row.get("profile_id")
        if isinstance(val, (str, int)) and not isinstance(val, bool) and str(val):
            return str(val)
        return None
    if isinstance(row, sqlite3.Row):
        if "profile_id" in row.keys():
            val = row["profile_id"]
            if isinstance(val, (str, int)) and not isinstance(val, bool) and str(val):
                return str(val)
        return None
    if isinstance(row, str) and row:
        return row
    return None
