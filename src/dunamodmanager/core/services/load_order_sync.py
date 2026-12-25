"""Shared load-order publication helpers across deployment, profile, and recovery services."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from dunamodmanager.core.services.bethesda.models import (
    BethesdaLoadOrderState,
    LoadOrderDependencyConfirmation,
)

if TYPE_CHECKING:
    from dunamodmanager.core.db.manager import DatabaseManager
    from dunamodmanager.core.plugins.base import BaseGamePlugin


def sync_order_manifest_files(
    plugin: BaseGamePlugin,
    game_domain: str,
    db: DatabaseManager,
    profile_id: str | None,
    *,
    manager: Any | None = None,
    deploy_order_service: Any | None = None,
    confirm_bethesda_dependencies: LoadOrderDependencyConfirmation | None = None,
    bethesda_state: BethesdaLoadOrderState | None = None,
    preserve_external: bool = False,
    bethesda_sync_service: Any | None = None,
) -> bool:
    """Synchronize external load-order files (Bethesda plugins.txt or manifest).

    Returns True when a file-based load-order sync ran, or False when the plugin
    does not use a file-based load-order strategy.
    """
    order = getattr(plugin, "deploy_order", None)
    if not order or not getattr(order, "enabled", False):
        return False

    order_service = deploy_order_service or getattr(manager, "deploy_order_service", None)
    if getattr(order, "is_bethesda_strategy", False):
        if bethesda_sync_service is not None:
            service = bethesda_sync_service
        else:
            from dunamodmanager.core.services.bethesda.plugins_txt_service import (
                PluginsTxtSyncService,
            )

            service = (
                PluginsTxtSyncService(
                    db,
                    deploy_order_service=order_service,
                    header_parser=bethesda_state.header_parser,
                )
                if bethesda_state is not None
                else PluginsTxtSyncService(db, deploy_order_service=order_service)
            )
        if confirm_bethesda_dependencies is None and bethesda_state is None:
            service.sync_plugins_txt(plugin, profile_id=profile_id)
        else:
            service.sync_plugins_txt(
                plugin,
                profile_id=profile_id,
                confirm_dependencies=confirm_bethesda_dependencies,
                previous_state=bethesda_state,
            )
        return True

    if getattr(order, "is_manifest_strategy", False):
        from dunamodmanager.core.services.manifest.sync_service import ManifestSyncService

        manifest_arg = order_service if order_service is not None else manager
        sync_kwargs: dict[str, Any] = {"profile_id": profile_id, "raise_on_error": True}
        if preserve_external:
            sync_kwargs["preserve_external"] = True
        if not ManifestSyncService(db, manifest_arg).sync_manifest(plugin, **sync_kwargs):
            raise RuntimeError(f"Could not synchronize the deployment manifest for {game_domain}")
        return True

    return False


def sync_deployment_load_order(
    plugin: BaseGamePlugin,
    game_domain: str,
    db: DatabaseManager,
    manager: Any,
    profile_id: str | None,
    *,
    deploy_order_service: Any | None = None,
    confirm_bethesda_dependencies: LoadOrderDependencyConfirmation | None = None,
    bethesda_state: BethesdaLoadOrderState | None = None,
) -> None:
    """Publish the load order as part of the caller's deployment mutation."""
    order = getattr(plugin, "deploy_order", None)
    if not order or not getattr(order, "enabled", False):
        return

    if getattr(order, "is_sequential_strategy", False):
        service = deploy_order_service or getattr(manager, "deploy_order_service", None)
        if service is None:
            from dunamodmanager.core.services.deploy_order_service import DeployOrderService

            service = DeployOrderService(db, manager)
        service.relink_all_orders(game_domain, profile_id=profile_id)
        return

    sync_order_manifest_files(
        plugin,
        game_domain,
        db,
        profile_id,
        manager=manager,
        deploy_order_service=deploy_order_service,
        confirm_bethesda_dependencies=confirm_bethesda_dependencies,
        bethesda_state=bethesda_state,
        preserve_external=True,
    )
