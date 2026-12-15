"""Centralized dictionary deep merge and sparse delta diff utilities.

Used for hierarchical configuration and plugin overlay systems:
- Deep recursive merging of base defaults and user overlays.
- Sparse delta diff calculation to persist only modified settings.
"""

from copy import deepcopy
from typing import Any


def deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge overlay dictionary into base dictionary.

    - If a key exists in both and both values are dicts, recursively merge them.
    - If a key exists in overlay and value is scalar or list, overlay replaces base.
    - All other keys from base and overlay are preserved.

    Returns a new deeply merged dictionary without mutating inputs.
    """
    result = deepcopy(base)
    for key, val in overlay.items():
        if key in result and isinstance(result[key], dict) and isinstance(val, dict):
            result[key] = deep_merge(result[key], val)
        else:
            result[key] = deepcopy(val)
    return result


def sparse_delta_diff(base: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """Compute the minimal sparse delta diff between base defaults and current settings.

    Returns a new dictionary containing only keys and values that differ from base:
    - If a key in current does not exist in base, it is included.
    - If a key in current has a different scalar or list value than base, it is included.
    - If both values are dicts, recursively computes the sub-delta. If the sub-delta
      contains changes, it is included; otherwise omitted.
    - Keys identical to base are omitted.
    """
    delta: dict[str, Any] = {}
    for key, curr_val in current.items():
        if key not in base:
            delta[key] = deepcopy(curr_val)
            continue

        base_val = base[key]
        if isinstance(base_val, dict) and isinstance(curr_val, dict):
            sub_delta = sparse_delta_diff(base_val, curr_val)
            if sub_delta:
                delta[key] = sub_delta
        elif curr_val != base_val:
            delta[key] = deepcopy(curr_val)

    return delta


def clean_empty_structures(d: dict[str, Any]) -> dict[str, Any]:
    """Recursively remove empty nested dictionaries from a dictionary."""
    cleaned: dict[str, Any] = {}
    for key, val in d.items():
        if isinstance(val, dict):
            sub = clean_empty_structures(val)
            if sub:
                cleaned[key] = sub
        else:
            cleaned[key] = val
    return cleaned
