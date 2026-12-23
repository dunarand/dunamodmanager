"""Canonical XDG Base Directory resolution helpers."""

from __future__ import annotations

import os
from pathlib import Path


def resolve_xdg_dir(env_var: str, fallback_relative: tuple[str, ...]) -> Path:
    """Resolve an XDG base directory, ignoring unset, empty, or relative values.

    Per the XDG Base Directory Specification, only absolute paths from the
    environment variable are honored; otherwise the standard fallback relative
    to the user's home directory is returned.
    """
    raw = os.getenv(env_var)
    if raw:
        candidate = Path(raw)
        if candidate.is_absolute():
            return candidate
    return Path.home().joinpath(*fallback_relative)


def xdg_config_home() -> Path:
    """Return the resolved XDG configuration base directory."""
    return resolve_xdg_dir("XDG_CONFIG_HOME", (".config",))


def xdg_data_home() -> Path:
    """Return the resolved XDG data base directory."""
    return resolve_xdg_dir("XDG_DATA_HOME", (".local", "share"))


def xdg_cache_home() -> Path:
    """Return the resolved XDG cache base directory."""
    return resolve_xdg_dir("XDG_CACHE_HOME", (".cache",))


def xdg_state_home() -> Path:
    """Return the resolved XDG state base directory."""
    return resolve_xdg_dir("XDG_STATE_HOME", (".local", "state"))


__all__ = [
    "resolve_xdg_dir",
    "xdg_cache_home",
    "xdg_config_home",
    "xdg_data_home",
    "xdg_state_home",
]
