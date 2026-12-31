"""Shared lightweight test doubles and synthetic plugin/identity factories."""

from __future__ import annotations

import struct
from pathlib import Path
from typing import Any

import requests

from dunamodmanager.core.db.repositories.mod_identities_repo import ModIdentitiesRepository
from dunamodmanager.core.models.enums import ModSourceType
from dunamodmanager.core.models.mod_identity import ProviderModReference
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentRule, DeployOrderConfig, LaunchTarget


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


def mod_identity(database: Any, game_domain: str, provider_id: str) -> str:
    """Allocate a Nexus mod identity through the real registry and return its mod_uid."""
    connection = getattr(database, "conn_mgr", database)
    return (
        ModIdentitiesRepository(connection)
        .get_or_create(ProviderModReference(game_domain, ModSourceType.NEXUS, str(provider_id)))
        .mod_uid
    )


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
    ccc_file_path: str | None = None,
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
            ccc_file_path=ccc_file_path,
            light_plugins_supported=light_plugins_supported,
            medium_plugins_supported=medium_plugins_supported,
            full_plugin_limit=full_plugin_limit,
            light_plugin_limit=light_plugin_limit,
            medium_plugin_limit=medium_plugin_limit,
            step_size=step_size,
        ),
    )


def create_test_plugin(
    deployment_root: Path | None = None,
    *,
    game_id: str = "test_game",
    domain_name: str | None = None,
    display_name: str = "Test Game",
    strategy: str = "symlink",
    deployment_rules: list[DeploymentRule] | None = None,
    deploy_order: DeployOrderConfig | None = None,
    **overrides: Any,
) -> BaseGamePlugin:
    """Create a generic synthetic game plugin with sensible defaults."""
    resolved_domain = domain_name or game_id
    rules = (
        deployment_rules
        if deployment_rules is not None
        else [DeploymentRule(pattern="**", strategy=strategy)]
    )
    return BaseGamePlugin(
        game_id=game_id,
        domain_name=resolved_domain,
        display_name=display_name,
        deployment_root=deployment_root,
        deployment_rules=rules,
        deploy_order=deploy_order if deploy_order is not None else DeployOrderConfig(),
        **overrides,
    )


def create_prefix_order_plugin(
    deployment_root: Path,
    *,
    game_id: str = "test_game",
    domain_name: str | None = None,
    display_name: str = "Test Game",
    rule: str = "last_wins",
    target_patterns: tuple[str, ...] | list[str] = ("archive/pc/mod/*.archive",),
    prefix_format: str = "{index:04d}_",
    tail_prefix_format: str = "~{index:04d}_",
    step_size: int = 10,
    conflicting_order_files: list[str] | None = None,
    deployment_rules: list[DeploymentRule] | None = None,
    **overrides: Any,
) -> BaseGamePlugin:
    """Create a synthetic prefix-rename deploy-order game plugin."""
    return create_test_plugin(
        deployment_root,
        game_id=game_id,
        domain_name=domain_name,
        display_name=display_name,
        deployment_rules=deployment_rules,
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            rule=rule,
            target_patterns=list(target_patterns),
            prefix_format=prefix_format,
            tail_prefix_format=tail_prefix_format,
            step_size=step_size,
            conflicting_order_files=list(conflicting_order_files or []),
        ),
        **overrides,
    )


def create_manifest_plugin(
    deployment_root: Path | None = None,
    *,
    game_id: str = "test_game",
    domain_name: str | None = None,
    display_name: str = "Test Game",
    strategy: str = "text_lines",
    output_file: str = "loadorder.txt",
    entry_mapping: dict[str, Any] | None = None,
    hardcoded_masters: list[str] | None = None,
    backup_retention: int = 3,
    deployment_rules: list[DeploymentRule] | None = None,
    **overrides: Any,
) -> BaseGamePlugin:
    """Create a synthetic manifest/text-lines deploy-order game plugin."""
    order_kwargs: dict[str, Any] = {
        "enabled": True,
        "strategy": strategy,
        "output_file": output_file,
        "backup_retention": backup_retention,
    }
    if entry_mapping is not None:
        order_kwargs["entry_mapping"] = entry_mapping
    if hardcoded_masters is not None:
        order_kwargs["hardcoded_masters"] = hardcoded_masters
    return create_test_plugin(
        deployment_root,
        game_id=game_id,
        domain_name=domain_name,
        display_name=display_name,
        deployment_rules=deployment_rules,
        deploy_order=DeployOrderConfig(**order_kwargs),
        **overrides,
    )


def build_tes4_record(
    flags: int = 0,
    masters: list[str] | None = None,
    author: str = "",
    description: str = "",
    is_oblivion: bool = False,
) -> bytes:
    """Build a synthetic TES4 plugin header record in memory."""
    subrecords = bytearray()

    hedr_payload = b"\x00" * 12
    subrecords.extend(b"HEDR")
    subrecords.extend(struct.pack("<H", len(hedr_payload)))
    subrecords.extend(hedr_payload)

    if author:
        cnam_payload = author.encode("utf-8") + b"\x00"
        subrecords.extend(b"CNAM")
        subrecords.extend(struct.pack("<H", len(cnam_payload)))
        subrecords.extend(cnam_payload)

    if description:
        snam_payload = description.encode("utf-8") + b"\x00"
        subrecords.extend(b"SNAM")
        subrecords.extend(struct.pack("<H", len(snam_payload)))
        subrecords.extend(snam_payload)

    if masters:
        for master in masters:
            master_payload = master.encode("utf-8") + b"\x00"
            subrecords.extend(b"MAST")
            subrecords.extend(struct.pack("<H", len(master_payload)))
            subrecords.extend(master_payload)
            subrecords.extend(b"DATA")
            subrecords.extend(struct.pack("<H", 8))
            subrecords.extend(b"\x00" * 8)

    rec = bytearray()
    rec.extend(b"TES4")
    rec.extend(struct.pack("<II", len(subrecords), flags))
    rec.extend(b"\x00" * (8 if is_oblivion else 12))
    rec.extend(subrecords)
    return bytes(rec)
