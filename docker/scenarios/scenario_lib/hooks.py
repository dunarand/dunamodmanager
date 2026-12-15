"""Post-seeding database hooks for dependency aliases and requirement overrides."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from docker.scenarios.scenario_lib.identities import scenario_mod_uid

if TYPE_CHECKING:
    from dunamodmanager.core.db.manager import DatabaseManager

logger = logging.getLogger(__name__)


def apply_scenario_hooks(
    db: DatabaseManager,
    game_domain: str,
    hooks: list[dict[str, Any]],
) -> None:
    """Execute declarative post-seed configuration hooks against the database."""
    for hook in hooks:
        hook_type = str(hook.get("type", "")).lower()
        try:
            if hook_type == "dependency_alias":
                src = scenario_mod_uid(db, game_domain, hook["source_mod_id"])
                tgt = scenario_mod_uid(db, game_domain, hook["target_mod_id"])
                tgt_name = str(hook.get("target_mod_name", f"Mod {tgt}"))
                is_global = bool(hook.get("is_global", True))
                scoped_mid = (
                    scenario_mod_uid(db, game_domain, hook["scoped_mod_id"])
                    if hook.get("scoped_mod_id")
                    else None
                )
                notes = str(hook.get("notes", "Scenario seeded alias"))
                db.requirements.set_dependency_alias(
                    game_id=game_domain,
                    source_mod_uid=src,
                    target_mod_uid=tgt,
                    target_mod_name=tgt_name,
                    is_global=is_global,
                    scoped_mod_uid=scoped_mid,
                    notes=notes,
                )
                logger.info(
                    "Hook: Created dependency alias %s -> %s (global=%s)", src, tgt, is_global
                )

            elif hook_type == "optional_override":
                mod_uid = scenario_mod_uid(db, game_domain, hook["mod_id"])
                req_mod_uid = scenario_mod_uid(db, game_domain, hook["req_mod_id"])
                db.requirements.set_requirement_override(
                    game_id=game_domain,
                    mod_uid=mod_uid,
                    req_mod_uid=req_mod_uid,
                    is_optional=True,
                )
                logger.info(
                    "Hook: Set requirement override (optional) on mod %s req %s",
                    mod_uid,
                    req_mod_uid,
                )

            elif hook_type == "ignore_override":
                mod_uid = scenario_mod_uid(db, game_domain, hook["mod_id"])
                req_mod_uid = scenario_mod_uid(db, game_domain, hook["req_mod_id"])
                db.requirements.set_requirement_override(
                    game_id=game_domain,
                    mod_uid=mod_uid,
                    req_mod_uid=req_mod_uid,
                    is_ignored=True,
                )
                logger.info(
                    "Hook: Set requirement override (ignored) on mod %s req %s",
                    mod_uid,
                    req_mod_uid,
                )

            else:
                logger.warning("Unknown scenario hook type: %s", hook_type)
        except Exception as e:
            logger.error("Failed to execute scenario hook %s: %s", hook, e)
            raise
