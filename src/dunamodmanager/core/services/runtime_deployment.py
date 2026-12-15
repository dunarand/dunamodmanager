"""Synchronize deployed files for games without a managed load-order manifest."""

from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.deployment_lock import hold_deployment_lock
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentManifest
from dunamodmanager.core.staging import RuntimeDeploymentSwitch, build_staging_index


def sync_runtime_deployment(plugin: BaseGamePlugin, db: DatabaseManager) -> None:
    """Move enabled components to the selected runtime before game launch."""
    if not plugin.deployment_root:
        return
    game_domain = plugin.domain_name or plugin.game_id
    with hold_deployment_lock(game_domain, db=db):
        switch = RuntimeDeploymentSwitch(plugin.get_runtime_target_ids())
        if not switch.target_ids:
            return
        enabled = db.profiles.get_active_enabled_components(game_domain)
        if not enabled:
            return
        index = build_staging_index(game_domain, mod_uids={uid for uid, _ in enabled})
        pending = []
        for uid, directories in index.mod_uid_dirs.items():
            for directory in sorted(directories):
                if directory.is_symlink():
                    continue
                manifest = DeploymentManifest.load(directory / ".dmm_manifest.json")
                if (
                    manifest is not None
                    and manifest.mod_uid == uid
                    and (uid, manifest.file_name) in enabled
                    and switch.needs_move(plugin, manifest)
                ):
                    pending.append(directory)
        if pending:
            switch.move(pending, plugin)
