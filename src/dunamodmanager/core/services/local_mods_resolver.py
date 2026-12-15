"""Shared local-mod provider resolution helper across core services."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any


def resolve_local_mods(
    manager: Any,
    provider_fn: Callable[..., list[dict[str, Any]]] | None,
    game_name: str,
    *,
    prefer_provider: bool = False,
    required_owner: str | None = None,
    **kwargs: Any,
) -> list[dict[str, Any]]:
    """Resolve local mods from either a manager facade or an explicit provider callable."""
    if prefer_provider:
        if provider_fn is not None:
            return provider_fn(game_name, **kwargs)
        if manager is not None and hasattr(manager, "get_local_mods"):
            return manager.get_local_mods(game_name, **kwargs)
    else:
        if manager is not None and hasattr(manager, "get_local_mods"):
            return manager.get_local_mods(game_name, **kwargs)
        if provider_fn is not None:
            return provider_fn(game_name, **kwargs)

    if required_owner is not None:
        raise RuntimeError(f"Local mods provider not configured on {required_owner}")
    return []
