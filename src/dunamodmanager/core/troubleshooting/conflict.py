"""
Conflict handoff models and helper utilities for dunamodmanager troubleshooting.

Encapsulates narrowed candidate pools from bisection rounds to seed
combinatorial conflict analysis without re-testing from scratch.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class ConflictHandoffPackage:
    """Standardized handoff payload for the conflict-aware bisector engine.

    Represents the minimal set of mods confirmed to trigger an issue
    during bisection when individual isolated verification passes cleanly.
    """

    game_id: str
    source_bisection_step: int
    mod_uids: list[str]
    mod_titles: dict[str, str] = field(default_factory=dict)
    total_original_mods: int = 0
    narrowed_candidate_count: int = 0
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.narrowed_candidate_count:
            self.narrowed_candidate_count = len(self.mod_uids)

    def to_dict(self) -> dict[str, Any]:
        """Serialize handoff package to JSON-safe dictionary."""
        return {
            "game_id": self.game_id,
            "source_bisection_step": self.source_bisection_step,
            "mod_uids": list(self.mod_uids),
            "mod_titles": dict(self.mod_titles),
            "total_original_mods": self.total_original_mods,
            "narrowed_candidate_count": self.narrowed_candidate_count,
            "timestamp": self.timestamp,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ConflictHandoffPackage:
        """Deserialize handoff package from dictionary."""
        return cls(
            game_id=str(data.get("game_id", "")),
            source_bisection_step=int(data.get("source_bisection_step", 0)),
            mod_uids=[str(m) for m in data.get("mod_uids", [])],
            mod_titles={str(k): str(v) for k, v in data.get("mod_titles", {}).items()},
            total_original_mods=int(data.get("total_original_mods", 0)),
            narrowed_candidate_count=int(
                data.get("narrowed_candidate_count", len(data.get("mod_uids", [])))
            ),
            timestamp=str(data.get("timestamp", datetime.now(timezone.utc).isoformat())),
            metadata=dict(data.get("metadata", {})),
        )


def build_conflict_handoff_package(
    game_id: str,
    source_bisection_step: int,
    failing_mod_uids: list[str],
    title_resolver: Any = None,
    total_original_mods: int = 0,
    metadata: dict[str, Any] | None = None,
) -> ConflictHandoffPackage:
    """Construct a ConflictHandoffPackage from the minimal reproducing group.

    Args:
        game_id: Target game identifier.
        source_bisection_step: Step number where the reproducing group crashed.
        failing_mod_uids: List of mod IDs in the minimal reproducing group.
        title_resolver: Callable or dict mapping mod_uid -> human title.
        total_original_mods: Total mods in initial bisection candidate pool.
        metadata: Optional auxiliary diagnostics or tags.
    """
    mod_titles: dict[str, str] = {}
    for mid in failing_mod_uids:
        if callable(title_resolver):
            try:
                mod_titles[mid] = str(title_resolver(mid))
            except Exception as e:
                logger.debug("Failed resolving title for mod %s: %s", mid, e)
                mod_titles[mid] = mid
        elif isinstance(title_resolver, dict):
            mod_titles[mid] = str(title_resolver.get(mid, mid))
        else:
            mod_titles[mid] = mid

    pkg = ConflictHandoffPackage(
        game_id=game_id,
        source_bisection_step=source_bisection_step,
        mod_uids=failing_mod_uids,
        mod_titles=mod_titles,
        total_original_mods=total_original_mods,
        narrowed_candidate_count=len(failing_mod_uids),
        metadata=metadata or {},
    )
    logger.info(
        "Constructed ConflictHandoffPackage for game '%s' from step %d (%d mods)",
        game_id,
        source_bisection_step,
        len(failing_mod_uids),
    )
    return pkg
