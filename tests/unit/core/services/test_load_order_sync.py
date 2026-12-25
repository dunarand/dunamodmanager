"""Unit tests for shared load-order synchronization dispatch."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeployOrderConfig
from dunamodmanager.core.services.deploy_order_service import DeployOrderService
from dunamodmanager.core.services.load_order_sync import (
    sync_deployment_load_order,
    sync_order_manifest_files,
)


def _plugin(tmp_path: Path, strategy: str, *, enabled: bool = True) -> BaseGamePlugin:
    return BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=tmp_path,
        deploy_order=DeployOrderConfig(
            enabled=enabled,
            strategy=strategy,
            output_file="order.txt",
        ),
    )


def test_sync_deployment_load_order_forwards_deploy_order_service_to_bethesda(
    tmp_path: Path,
) -> None:
    """Bethesda load-order sync receives manager.deploy_order_service."""
    db = MagicMock()
    order_svc = MagicMock()
    manager = SimpleNamespace(deploy_order_service=order_svc)
    plugin = _plugin(tmp_path, "plugins_txt")

    with patch(
        "dunamodmanager.core.services.bethesda.plugins_txt_service.PluginsTxtSyncService"
    ) as mock_cls:
        sync_deployment_load_order(plugin, "test_game", db, manager, "prof_1")

    mock_cls.assert_called_once_with(db, deploy_order_service=order_svc)
    mock_cls.return_value.sync_plugins_txt.assert_called_once_with(plugin, profile_id="prof_1")


def test_sync_deployment_load_order_raises_when_manifest_sync_returns_false(
    tmp_path: Path,
) -> None:
    """Manifest sync returning False raises RuntimeError instead of succeeding silently."""
    db = MagicMock()
    order_svc = MagicMock()
    manager = SimpleNamespace(deploy_order_service=order_svc)
    plugin = _plugin(tmp_path, "text_lines")

    with patch(
        "dunamodmanager.core.services.manifest.sync_service.ManifestSyncService"
    ) as mock_cls:
        mock_cls.return_value.sync_manifest.return_value = False
        with pytest.raises(RuntimeError, match="test_game"):
            sync_deployment_load_order(plugin, "test_game", db, manager, "prof_1")

    mock_cls.assert_called_once_with(db, order_svc)
    mock_cls.return_value.sync_manifest.assert_called_once_with(
        plugin, profile_id="prof_1", raise_on_error=True, preserve_external=True
    )


def test_sync_deployment_load_order_sequential_uses_manager_service(tmp_path: Path) -> None:
    """Sequential strategy delegates relink_all_orders to manager.deploy_order_service."""
    db = MagicMock()
    order_svc = MagicMock()
    manager = SimpleNamespace(deploy_order_service=order_svc)
    plugin = _plugin(tmp_path, "sequential_index")

    sync_deployment_load_order(plugin, "test_game", db, manager, "prof_2")

    order_svc.relink_all_orders.assert_called_once_with("test_game", profile_id="prof_2")


def test_sync_order_manifest_files_does_not_relink_sequential(tmp_path: Path) -> None:
    """File-only load-order sync is a no-op for sequential strategies."""
    db = MagicMock()
    order_svc = MagicMock()
    plugin = _plugin(tmp_path, "sequential_index")

    assert (
        sync_order_manifest_files(plugin, "test_game", db, "prof_1", deploy_order_service=order_svc)
        is False
    )
    order_svc.relink_all_orders.assert_not_called()


def test_deploy_order_service_sync_order_files_raises_on_false_manifest_and_forwards_self(
    tmp_path: Path,
) -> None:
    """DeployOrderService._sync_order_files forwards self and rejects False manifest results."""
    db = MagicMock()
    service = DeployOrderService(db)

    bethesda_plugin = _plugin(tmp_path, "plugins_txt")
    with patch(
        "dunamodmanager.core.services.bethesda.plugins_txt_service.PluginsTxtSyncService"
    ) as bethesda_cls:
        service._sync_order_files(bethesda_plugin, "default")
    bethesda_cls.assert_called_once_with(db, deploy_order_service=service)
    bethesda_cls.return_value.sync_plugins_txt.assert_called_once_with(
        bethesda_plugin, profile_id="default"
    )

    manifest_plugin = _plugin(tmp_path, "text_lines")
    with patch(
        "dunamodmanager.core.services.manifest.sync_service.ManifestSyncService"
    ) as manifest_cls:
        manifest_cls.return_value.sync_manifest.return_value = False
        with pytest.raises(RuntimeError, match="test_game"):
            service._sync_order_files(manifest_plugin, "default")
    manifest_cls.assert_called_once_with(db, service)
