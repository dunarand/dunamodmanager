from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

from dunamodmanager.gui.views.mod_column_view import (
    COLUMN_CONFIG,
    MOD_ROW_HEIGHT,
    ModColumnView,
)
from dunamodmanager.gui.views.status_cell import (
    apply_status_css,
    bind_status_cell,
    get_next_status,
    setup_status_cell,
    unbind_status_cell,
)
from dunamodmanager.gui.views.text_cells import (
    bind_text_cell,
    refresh_item_inplace,
    refresh_items_batch,
    setup_text_cell,
    unbind_text_cell,
)

if TYPE_CHECKING:
    from dunamodmanager.gui.views.dependency_analyzer_pane import DependencyAnalyzerPane
    from dunamodmanager.gui.views.deploy_order_view import DeployOrderPane
    from dunamodmanager.gui.views.deployment_health_view import DeploymentHealthPane
    from dunamodmanager.gui.views.modding_tools_pane import ModdingToolsPane
    from dunamodmanager.gui.views.onboarding_view import FirstRunOnboardingView

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "DependencyAnalyzerPane": (
        "dunamodmanager.gui.views.dependency_analyzer_pane",
        "DependencyAnalyzerPane",
    ),
    "DeployOrderPane": ("dunamodmanager.gui.views.deploy_order_view", "DeployOrderPane"),
    "DeploymentHealthPane": (
        "dunamodmanager.gui.views.deployment_health_view",
        "DeploymentHealthPane",
    ),
    "FirstRunOnboardingView": (
        "dunamodmanager.gui.views.onboarding_view",
        "FirstRunOnboardingView",
    ),
    "ModdingToolsPane": ("dunamodmanager.gui.views.modding_tools_pane", "ModdingToolsPane"),
}

__all__ = [
    "COLUMN_CONFIG",
    "DependencyAnalyzerPane",
    "DeployOrderPane",
    "DeploymentHealthPane",
    "FirstRunOnboardingView",
    "MOD_ROW_HEIGHT",
    "ModColumnView",
    "ModdingToolsPane",
    "apply_status_css",
    "bind_status_cell",
    "bind_text_cell",
    "get_next_status",
    "refresh_item_inplace",
    "refresh_items_batch",
    "setup_status_cell",
    "setup_text_cell",
    "unbind_status_cell",
    "unbind_text_cell",
]


def __getattr__(name: str) -> Any:
    if name not in _LAZY_EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = _LAZY_EXPORTS[name]
    value = getattr(import_module(module_name), attr_name)
    globals()[name] = value
    return value
