"""Read-only checks for Cyberpunk 2077 framework loaders."""

from dunamodmanager.core.models.enums import OverrideStatus
from dunamodmanager.core.troubleshooting.context import TroubleshootingContext
from dunamodmanager.core.troubleshooting.models import (
    ResolutionAction,
    StepResult,
    TroubleshootSeverity,
)


def check_proton_loaders(context: TroubleshootingContext) -> StepResult:
    """Look for missing Proton overrides for deployed CET and RED4ext loaders."""
    missing = [
        f"• {result.rule.name} ({result.target_dll}={result.rule.override_type})"
        for result in context.system.evaluate_game_overrides()
        if result.rule.id in {"cet", "red4ext"} and result.status == OverrideStatus.MISSING
    ]
    if not missing:
        return StepResult.next_step("startup_baseline")

    return StepResult.resolution(
        title=context.translate("local.troubleshoot.loader_title"),
        severity=TroubleshootSeverity.WARNING,
        description=context.translate(
            "local.troubleshoot.loader_description", loaders="\n".join(missing)
        ),
        actions=[
            ResolutionAction(
                type="navigate_view",
                target="game_logs",
                label=context.translate("shared.troubleshoot.actions.open_logs"),
            ),
            ResolutionAction.open_url(
                url="https://wiki.redmodding.org/cyberpunk-2077-modding/for-mod-users/users-modding-cyberpunk-2077/modding-on-linux",
                label=context.translate("local.troubleshoot.proton_docs"),
            ),
        ],
    )
