"""Capture Bethesda load-order state only for deployments that can change plugins."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentManifest
from dunamodmanager.core.plugins.strategies import IgnoreStrategy
from dunamodmanager.core.services.bethesda.models import BethesdaLoadOrderState
from dunamodmanager.core.services.bethesda.plugins_txt_service import PluginsTxtSyncService
from dunamodmanager.core.staging import StagingIndex, build_staging_index, get_mod_staging_dir

_PLUGIN_EXTENSIONS = (".esm", ".esp", ".esl")


def prepare_plugin_deployment(
    plugin: BaseGamePlugin,
    items: list[tuple[str, str, str]],
    db: Any,
    manager: Any,
    profile_id: str | None,
    staging_index: StagingIndex | None = None,
) -> BethesdaLoadOrderState | None:
    """Return None when neither new payloads nor replaced deployments contain plugins.

    Inspect only selected staging directories and their old manifests. Unstaged
    archives remain conservative; their eventual payload is not known yet.
    """
    index = staging_index or build_staging_index(plugin.domain_name)
    changes_plugins = False
    for uid, title, filename in items:
        for directory in index.mod_uid_dirs.get(uid, ()):
            manifest_path = directory / ".dmm_manifest.json"
            if not manifest_path.exists():
                continue
            manifest = DeploymentManifest.load(manifest_path)
            if manifest is None or any(
                (record.target_root or "game_root") == "game_root"
                and record.strategy != "superseded"
                and record.rel_path.lower().endswith(_PLUGIN_EXTENSIONS)
                for record in manifest.deployed_files
            ):
                changes_plugins = True
                break
        if changes_plugins:
            break
        directory = get_mod_staging_dir(
            plugin.domain_name,
            uid,
            title,
            staging_index=index,
            file_name=filename,
        )
        if not directory.is_dir() or (filename and index.staged_files.get(directory) != filename):
            changes_plugins = True
            break
        for root, _dirs, files in os.walk(directory):
            for name in files:
                if not name.lower().endswith(_PLUGIN_EXTENSIONS):
                    continue
                rel = (Path(root) / name).relative_to(directory)
                rule = plugin.get_deployment_rule(rel)
                if (rule is None or rule.target_root == "game_root") and not isinstance(
                    plugin.get_deployment_strategy(rel), IgnoreStrategy
                ):
                    changes_plugins = True
                    break
            if changes_plugins:
                break
        if changes_plugins:
            break
    if not changes_plugins:
        return None
    service = PluginsTxtSyncService(
        db, deploy_order_service=getattr(manager, "deploy_order_service", None)
    )
    return service.capture_deployment_state(
        plugin,
        frozenset(uid for uid, _, _ in items),
        profile_id=profile_id,
    )
