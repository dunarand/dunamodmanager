"""Shared lightweight test doubles and synthetic plugin/identity factories."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import requests

from dunamodmanager.core.db.repositories.mod_identities_repo import ModIdentitiesRepository
from dunamodmanager.core.models.enums import ModSourceType
from dunamodmanager.core.models.mod_identity import ProviderModReference
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeployOrderConfig, LaunchTarget


class DummyHTTPResponse:
    """Minimal requests.Response double for provider unit tests."""

    def __init__(self, status_code: int, payload: Any) -> None:
        self.status_code = status_code
        self._payload = payload
        self.headers: dict[str, str] = {}
        self.closed = False

    def close(self) -> None:
        self.closed = True

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            err = requests.HTTPError(f"HTTP {self.status_code}")
            err.response = self  # type: ignore[assignment]
            raise err

    def json(self) -> Any:
        return self._payload


def create_bethesda_mod_uid(database: Any, domain: str, provider_key: int | str) -> str:
    """Register a synthetic Nexus mod identity and return its mod_uid."""
    conn_mgr = getattr(database, "conn_mgr", database)
    if isinstance(provider_key, int):
        external_id = str(provider_key)
    else:
        external_id = str(abs(hash(provider_key)) % 1000000 + 1000)
    return (
        ModIdentitiesRepository(conn_mgr)
        .get_or_create(ProviderModReference(domain, ModSourceType.NEXUS, external_id))
        .mod_uid
    )


def create_synthetic_bethesda_plugin(
    game_dir: Path,
    staging_dir: Path,
    *,
    game_id: str | None = None,
    domain_name: str = "test_bethesda_game",
    display_name: str | None = None,
    exe_names: list[str] | None = None,
    create_dummy_exe: bool = False,
    prefix_active_asterisk: bool = True,
    sync_file_timestamps: bool = False,
    hardcoded_masters: list[str] | None = None,
    backup_retention: int = 5,
    light_plugins_supported: bool = True,
    medium_plugins_supported: bool = False,
    full_plugin_limit: int = 254,
    light_plugin_limit: int = 4096,
    medium_plugin_limit: int = 256,
    step_size: int = 10,
) -> BaseGamePlugin:
    """Create a synthetic Bethesda-strategy game plugin with configurable options."""
    resolved_game_id = game_id or domain_name
    resolved_display_name = display_name or f"Synthetic {domain_name}"
    launch_targets: list[LaunchTarget] = []

    if create_dummy_exe:
        exe_path = game_dir / "game"
        if not exe_path.is_file():
            exe_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        exe_path.chmod(0o755)
        resolved_exe_names = [exe_path.name]
        launch_targets = [
            LaunchTarget(
                id="direct",
                name="Direct",
                executable=exe_path.name,
                runner="direct",
                default=True,
                requires_steam=False,
            )
        ]
    else:
        resolved_exe_names = exe_names if exe_names is not None else ["Game.exe"]

    return BaseGamePlugin(
        game_id=resolved_game_id,
        domain_name=domain_name,
        display_name=resolved_display_name,
        deployment_root=game_dir,
        staging_root=staging_dir,
        exe_names=resolved_exe_names,
        launch_method="direct",
        launch_targets=launch_targets,
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="plugins_txt",
            plugins_txt_path=str(game_dir / "plugins.txt"),
            loadorder_txt_path=str(game_dir / "loadorder.txt"),
            data_subdir="Data",
            prefix_active_asterisk=prefix_active_asterisk,
            sync_file_timestamps=sync_file_timestamps,
            backup_retention=backup_retention,
            hardcoded_masters=hardcoded_masters
            if hardcoded_masters is not None
            else ["BaseMaster.esm"],
            light_plugins_supported=light_plugins_supported,
            medium_plugins_supported=medium_plugins_supported,
            full_plugin_limit=full_plugin_limit,
            light_plugin_limit=light_plugin_limit,
            medium_plugin_limit=medium_plugin_limit,
            step_size=step_size,
        ),
    )
