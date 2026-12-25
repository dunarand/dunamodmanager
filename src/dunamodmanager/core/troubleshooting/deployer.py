"""Staging deployment and physical delta application for troubleshooting bisection."""

from __future__ import annotations

import logging
from typing import Any, Callable

logger = logging.getLogger(__name__)


class BisectorDeployer:
    """
    Manages physical mod deployment and fast delta-only linking/unlinking
    during troubleshooting bisection steps.
    """

    def __init__(
        self,
        manager: Any,
        title_resolver: Callable[[str], str] | None = None,
    ) -> None:
        self.manager = manager
        self.title_resolver = title_resolver or (lambda mid: f"Mod {mid}")
        self.has_failure: bool = False
        self.last_error: Exception | None = None
        self.last_failed_items: list[tuple[Any, Exception]] = []

    def apply_deployment(
        self,
        game_id: str,
        to_deploy_ids: set[str],
        initial_active_ids: set[str],
        currently_deployed_ids: set[str],
        mod_metadata: dict[str, tuple[str, str, str]],
        mod_active_items: dict[str, list[tuple[str, str, str]]],
        staging_index: Any | None = None,
        *,
        live_enabled_ids: set[str] | None = None,
    ) -> set[str]:
        """
        Apply active mod configuration strictly by linking or unlinking files.
        Never deletes, unstages, or modifies staging directories.
        Returns the confirmed set of deployed mod IDs.
        """
        self.has_failure = False
        self.last_error = None
        self.last_failed_items = []

        if not self.manager:
            return set(to_deploy_ids)

        effective_deployed = (
            set(live_enabled_ids) if live_enabled_ids is not None else set(currently_deployed_ids)
        )
        if live_enabled_ids is not None:
            unexpected_ids = live_enabled_ids - (
                initial_active_ids | currently_deployed_ids | to_deploy_ids
            )
            if unexpected_ids:
                msg = (
                    "Unexpected mod(s) are enabled outside the active bisection trial: "
                    + ", ".join(sorted(unexpected_ids))
                )
                self.has_failure = True
                self.last_error = RuntimeError(msg)
                self.last_failed_items = [
                    (mid, RuntimeError("Unexpected mod enabled outside bisection"))
                    for mid in sorted(unexpected_ids)
                ]
                logger.warning("Refusing bisection deployment due to live drift: %s", msg)
                return set(live_enabled_ids)

        # Scope deployment strictly to mods active when bisection started
        allowed_enable_ids = (
            to_deploy_ids & initial_active_ids if initial_active_ids else to_deploy_ids
        )

        # Delta calculation: only operate on mods whose deployment state actually changes
        to_disable_ids = effective_deployed - allowed_enable_ids
        to_enable_ids = allowed_enable_ids - effective_deployed

        confirmed_deployed: set[str] = set(effective_deployed)

        if not to_disable_ids and not to_enable_ids:
            return confirmed_deployed

        def _build_items(mids: set[str]) -> list[tuple[str, str, str]]:
            items: list[tuple[str, str, str]] = []
            for mid in sorted(mids):
                if mid in mod_active_items and mod_active_items[mid]:
                    items.extend(mod_active_items[mid])
                elif mid in mod_metadata:
                    items.append(mod_metadata[mid])
                else:
                    title = self.title_resolver(mid)
                    items.append((mid, title, ""))
            return items

        def _extract_ids(items: Any) -> set[str]:
            ids: set[str] = set()
            if not items:
                return ids
            for item in items:
                if isinstance(item, tuple) and len(item) > 0:
                    ids.add(str(item[0]))
                elif isinstance(item, dict):
                    mid = item.get("mod_uid") or item.get("id") or item.get("uid")
                    if mid:
                        ids.add(str(mid))
                elif isinstance(item, str):
                    ids.add(item)
            return ids

        kwargs: dict[str, Any] = {"batch_db_update": True}
        if staging_index is not None:
            kwargs["staging_index"] = staging_index

        def _call_batch(
            action: str, items: list[tuple[str, str, str]]
        ) -> tuple[set[str], list[tuple[Any, Exception]], Exception | None]:
            if not items:
                return set(), [], None
            method_name = f"{action}_mods_batch"
            method = getattr(self.manager, method_name, None)
            if not method:
                return _extract_ids(items), [], None
            try:
                res = method(game_id, items, **kwargs)

                if res is None:
                    return _extract_ids(items), [], None
                if hasattr(res, "successful") and hasattr(res, "failed"):
                    if res.successful:
                        succeeded_ids = _extract_ids(res.successful)
                    elif not res.failed:
                        succeeded_ids = _extract_ids(items)
                    else:
                        succeeded_ids = set()
                    return succeeded_ids, list(res.failed), None
                if isinstance(res, (tuple, list)) and len(res) >= 2:
                    if res[0]:
                        succeeded_ids = _extract_ids(res[0])
                    elif not res[1]:
                        succeeded_ids = _extract_ids(items)
                    else:
                        succeeded_ids = set()
                    return succeeded_ids, list(res[1]), None
                return _extract_ids(items), [], None
            except Exception as exc:
                logger.error("Error during bisection batch %s: %s", action, exc)
                return set(), [(item, exc) for item in items], exc

        def _rollback_batch(action: str, mod_ids: set[str]) -> set[str]:
            succeeded, failed, _ = _call_batch(action, _build_items(mod_ids))
            if failed:
                self.last_failed_items.extend(failed)
                for item, error in failed:
                    logger.error("Bisection rollback could not %s %s: %s", action, item, error)
            return succeeded

        # Phase 1: Disable mods that should not be deployed in this step
        disabled_ids: set[str] = set()
        if to_disable_ids:
            items_to_disable = _build_items(to_disable_ids)
            disabled_ids, disable_failed, disable_exc = _call_batch("disable", items_to_disable)
            confirmed_deployed.difference_update(disabled_ids)

            if disable_failed or disable_exc:
                self.has_failure = True
                self.last_error = disable_exc or (disable_failed[0][1] if disable_failed else None)
                self.last_failed_items = disable_failed

                # Roll back partial changes: re-enable what was successfully disabled
                if disabled_ids:
                    confirmed_deployed.update(_rollback_batch("enable", disabled_ids))

                return confirmed_deployed

        # Phase 2: Enable mods that should be deployed in this step
        if to_enable_ids:
            items_to_enable = _build_items(to_enable_ids)
            enabled_ids, enable_failed, enable_exc = _call_batch("enable", items_to_enable)
            confirmed_deployed.update(enabled_ids)

            if enable_failed or enable_exc:
                self.has_failure = True
                self.last_error = enable_exc or (enable_failed[0][1] if enable_failed else None)
                self.last_failed_items = enable_failed

                # Roll back partial changes:
                # 1. Disable what was successfully enabled
                if enabled_ids:
                    confirmed_deployed.difference_update(_rollback_batch("disable", enabled_ids))

                # 2. Re-enable what was disabled in Phase 1
                if disabled_ids:
                    confirmed_deployed.update(_rollback_batch("enable", disabled_ids))

                return confirmed_deployed

        return confirmed_deployed
