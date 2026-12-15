"""Localized labels shared by mod views."""

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models.enums import ModSourceType, ModStatus
from dunamodmanager.gui import symbolic_icons as icons

EXTERNAL_OR_MISSING_STATUS = "external_or_missing"

MOD_STATUS_ICONS: dict[str, str] = {
    ModStatus.DOWNLOADED: icons.DOWNLOADED,
    ModStatus.STAGED: icons.STAGED,
    ModStatus.ENABLED: icons.ENABLED,
    ModStatus.ACTIVE_TOOL: icons.TERMINAL,
    ModStatus.DISABLED: icons.DISABLED,
}

MOD_STATUS_CSS_CLASSES: dict[str, str] = {
    ModStatus.DOWNLOADED: "mod-status-downloaded",
    ModStatus.ENABLED: "mod-status-enabled",
    ModStatus.ACTIVE_TOOL: "mod-status-active-tool",
    ModStatus.DISABLED: "mod-status-disabled",
    ModStatus.STAGED: "mod-status-disabled",
}


def mod_source_label(source: str) -> str:
    match source:
        case ModSourceType.OFFSITE:
            return translate("ui.library.filter.sources.local")
        case ModSourceType.GITHUB:
            return translate("ui.library.filter.sources.github")
        case ModSourceType.THUNDERSTORE:
            return translate("ui.library.filter.sources.thunderstore")
        case ModSourceType.NEXUS:
            return translate("ui.library.filter.sources.nexus")
        case _:
            return translate("ui.common.unknown")


def mod_status_label(status: str) -> str:
    """Translate a known status while preserving provider-specific values."""
    norm = status.strip().lower().replace(" ", "_").replace("-", "_")
    match norm:
        case "enabled":
            return translate("ui.common.mod_status.enabled")
        case "disabled":
            return translate("ui.common.mod_status.disabled")
        case "staged":
            return translate("ui.common.mod_status.staged")
        case "downloaded":
            return translate("ui.common.mod_status.downloaded")
        case "active_tool":
            return translate("ui.common.mod_status.active_tool")
        case "uninstalled":
            return translate("ui.common.mod_status.uninstalled")
        case "installed":
            return translate("ui.common.mod_status.installed")
        case "needs_repair":
            return translate("ui.common.mod_status.needs_repair")
        case "corrupted":
            return translate("ui.common.mod_status.corrupted")
        case "deleted":
            return translate("ui.common.mod_status.deleted")
        case "active":
            return translate("ui.common.mod_status.active")
        case "missing":
            return translate("ui.common.mod_status.missing")
        case "broken":
            return translate("ui.common.mod_status.broken")
        case "error":
            return translate("ui.common.mod_status.error")
        case "outdated":
            return translate("ui.common.mod_status.outdated")
        case "warning":
            return translate("ui.common.mod_status.warning")
        case "update":
            return translate("ui.common.mod_status.update")
        case "installed_disabled":
            return translate("ui.common.mod_status.installed_disabled")
        case "orphaned":
            return translate("ui.common.mod_status.orphaned")
        case "optional":
            return translate("ui.common.mod_status.optional")
        case "missing_optional":
            return translate("ui.common.mod_status.missing_optional")
        case "ignored":
            return translate("ui.common.mod_status.ignored")
        case "external":
            return translate("ui.common.mod_status.external")
        case "external_or_missing":
            return translate("ui.common.mod_status.external_or_missing")
        case _:
            return status
