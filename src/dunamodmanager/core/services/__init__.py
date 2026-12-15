"""Core service exports, resolved only when requested by a caller."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from dunamodmanager.core.services.activity_service import ActivityService
    from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine
    from dunamodmanager.core.services.batch_mod_service import BatchModService, BatchResult
    from dunamodmanager.core.services.conflict_service import (
        CollisionType,
        ConflictService,
        DeploymentHealthReport,
        FileCollision,
    )
    from dunamodmanager.core.services.dependency import (
        DependencyService,
        GraphBuilder,
        RequirementChecker,
        RequirementsSyncService,
        TierClassifier,
    )
    from dunamodmanager.core.services.deploy_order_service import DeployOrderService
    from dunamodmanager.core.services.dmm_update_service import (
        DmmInstallType,
        DmmReleaseInfo,
        DmmUpdateResult,
        DmmUpdateService,
    )
    from dunamodmanager.core.services.game_launcher_service import GameLauncherService
    from dunamodmanager.core.services.github_service import (
        GitHubModService,
        GitHubRelease,
        GitHubReleaseAsset,
        GitHubRepoSummary,
    )
    from dunamodmanager.core.services.local_mod_scanner import LocalModScanner
    from dunamodmanager.core.services.logging import (
        LogDiagnosticService,
        LogDiscoveryService,
        LogParserEngine,
    )
    from dunamodmanager.core.services.mod_inspector_service import ModInspectorService
    from dunamodmanager.core.services.mod_service import ModService
    from dunamodmanager.core.services.nexus_service import NexusService
    from dunamodmanager.core.services.nxm_service import NxmService
    from dunamodmanager.core.services.offsite_service import OffsiteModService
    from dunamodmanager.core.services.post_download_service import (
        PostDownloadScheduler,
        get_post_download_scheduler,
    )
    from dunamodmanager.core.services.profile_service import ProfileService
    from dunamodmanager.core.services.repair_service import RepairService
    from dunamodmanager.core.services.staging_recipe_service import StagingRecipeService
    from dunamodmanager.core.services.thunderstore_service import (
        SYSTEM_TAG_DEPRECATED,
        ThunderstoreModService,
        ThunderstorePackageSummary,
        ThunderstoreVersion,
    )
    from dunamodmanager.core.services.tool_discovery_service import ToolDiscoveryService
    from dunamodmanager.core.services.tool_runner_service import ToolRunnerService
    from dunamodmanager.core.services.update_service import UpdateService
    from dunamodmanager.core.services.wiki_docs_service import (
        WikiCategory,
        WikiDocsService,
        WikiTopic,
    )


_EXPORTS = {
    "ActivityService": ("dunamodmanager.core.services.activity_service", "ActivityService"),
    "ArchiveTransformEngine": (
        "dunamodmanager.core.services.archive_transform_service",
        "ArchiveTransformEngine",
    ),
    "BatchModService": ("dunamodmanager.core.services.batch_mod_service", "BatchModService"),
    "BatchResult": ("dunamodmanager.core.services.batch_mod_service", "BatchResult"),
    "CollisionType": ("dunamodmanager.core.services.conflict_service", "CollisionType"),
    "ConflictService": ("dunamodmanager.core.services.conflict_service", "ConflictService"),
    "DeploymentHealthReport": (
        "dunamodmanager.core.services.conflict_service",
        "DeploymentHealthReport",
    ),
    "FileCollision": ("dunamodmanager.core.services.conflict_service", "FileCollision"),
    "DependencyService": ("dunamodmanager.core.services.dependency", "DependencyService"),
    "GraphBuilder": ("dunamodmanager.core.services.dependency", "GraphBuilder"),
    "RequirementChecker": ("dunamodmanager.core.services.dependency", "RequirementChecker"),
    "RequirementsSyncService": (
        "dunamodmanager.core.services.dependency",
        "RequirementsSyncService",
    ),
    "TierClassifier": ("dunamodmanager.core.services.dependency", "TierClassifier"),
    "DeployOrderService": (
        "dunamodmanager.core.services.deploy_order_service",
        "DeployOrderService",
    ),
    "DmmInstallType": ("dunamodmanager.core.services.dmm_update_service", "DmmInstallType"),
    "DmmReleaseInfo": ("dunamodmanager.core.services.dmm_update_service", "DmmReleaseInfo"),
    "DmmUpdateResult": ("dunamodmanager.core.services.dmm_update_service", "DmmUpdateResult"),
    "DmmUpdateService": ("dunamodmanager.core.services.dmm_update_service", "DmmUpdateService"),
    "GameLauncherService": (
        "dunamodmanager.core.services.game_launcher_service",
        "GameLauncherService",
    ),
    "GitHubModService": ("dunamodmanager.core.services.github_service", "GitHubModService"),
    "GitHubRelease": ("dunamodmanager.core.services.github_service", "GitHubRelease"),
    "GitHubReleaseAsset": ("dunamodmanager.core.services.github_service", "GitHubReleaseAsset"),
    "GitHubRepoSummary": ("dunamodmanager.core.services.github_service", "GitHubRepoSummary"),
    "LocalModScanner": ("dunamodmanager.core.services.local_mod_scanner", "LocalModScanner"),
    "LogDiagnosticService": ("dunamodmanager.core.services.logging", "LogDiagnosticService"),
    "LogDiscoveryService": ("dunamodmanager.core.services.logging", "LogDiscoveryService"),
    "LogParserEngine": ("dunamodmanager.core.services.logging", "LogParserEngine"),
    "ModInspectorService": (
        "dunamodmanager.core.services.mod_inspector_service",
        "ModInspectorService",
    ),
    "ModService": ("dunamodmanager.core.services.mod_service", "ModService"),
    "NexusService": ("dunamodmanager.core.services.nexus_service", "NexusService"),
    "NxmService": ("dunamodmanager.core.services.nxm_service", "NxmService"),
    "OffsiteModService": ("dunamodmanager.core.services.offsite_service", "OffsiteModService"),
    "PostDownloadScheduler": (
        "dunamodmanager.core.services.post_download_service",
        "PostDownloadScheduler",
    ),
    "get_post_download_scheduler": (
        "dunamodmanager.core.services.post_download_service",
        "get_post_download_scheduler",
    ),
    "ProfileService": ("dunamodmanager.core.services.profile_service", "ProfileService"),
    "RepairService": ("dunamodmanager.core.services.repair_service", "RepairService"),
    "StagingRecipeService": (
        "dunamodmanager.core.services.staging_recipe_service",
        "StagingRecipeService",
    ),
    "SYSTEM_TAG_DEPRECATED": (
        "dunamodmanager.core.services.thunderstore_service",
        "SYSTEM_TAG_DEPRECATED",
    ),
    "ThunderstoreModService": (
        "dunamodmanager.core.services.thunderstore_service",
        "ThunderstoreModService",
    ),
    "ThunderstorePackageSummary": (
        "dunamodmanager.core.services.thunderstore_service",
        "ThunderstorePackageSummary",
    ),
    "ThunderstoreVersion": (
        "dunamodmanager.core.services.thunderstore_service",
        "ThunderstoreVersion",
    ),
    "ToolDiscoveryService": (
        "dunamodmanager.core.services.tool_discovery_service",
        "ToolDiscoveryService",
    ),
    "ToolRunnerService": ("dunamodmanager.core.services.tool_runner_service", "ToolRunnerService"),
    "UpdateService": ("dunamodmanager.core.services.update_service", "UpdateService"),
    "WikiCategory": ("dunamodmanager.core.services.wiki_docs_service", "WikiCategory"),
    "WikiDocsService": ("dunamodmanager.core.services.wiki_docs_service", "WikiDocsService"),
    "WikiTopic": ("dunamodmanager.core.services.wiki_docs_service", "WikiTopic"),
}

__all__ = [
    "ActivityService",
    "ArchiveTransformEngine",
    "BatchModService",
    "BatchResult",
    "CollisionType",
    "ConflictService",
    "DependencyService",
    "DeployOrderService",
    "DeploymentHealthReport",
    "DmmInstallType",
    "DmmReleaseInfo",
    "DmmUpdateResult",
    "DmmUpdateService",
    "FileCollision",
    "GameLauncherService",
    "GitHubModService",
    "GitHubRelease",
    "GitHubReleaseAsset",
    "GitHubRepoSummary",
    "GraphBuilder",
    "LocalModScanner",
    "LogDiagnosticService",
    "LogDiscoveryService",
    "LogParserEngine",
    "ModInspectorService",
    "ModService",
    "NexusService",
    "NxmService",
    "OffsiteModService",
    "PostDownloadScheduler",
    "ProfileService",
    "RepairService",
    "RequirementChecker",
    "RequirementsSyncService",
    "SYSTEM_TAG_DEPRECATED",
    "StagingRecipeService",
    "ThunderstoreModService",
    "ThunderstorePackageSummary",
    "ThunderstoreVersion",
    "TierClassifier",
    "ToolDiscoveryService",
    "ToolRunnerService",
    "UpdateService",
    "WikiCategory",
    "WikiDocsService",
    "WikiTopic",
    "get_post_download_scheduler",
]


def __getattr__(name: str) -> Any:
    if name not in _EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attribute = _EXPORTS[name]
    value = getattr(import_module(module_name), attribute)
    globals()[name] = value
    return value
