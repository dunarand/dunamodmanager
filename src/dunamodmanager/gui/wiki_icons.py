"""Map wiki documentation filenames to bundled symbolic icon names."""

from pathlib import PurePosixPath

from dunamodmanager.gui import symbolic_icons as icons

DEFAULT_WIKI_TOPIC_ICON = icons.DOCUMENT

WIKI_TOPIC_ICONS: dict[str, str] = {
    "Home.md": icons.BRAND,
    "Installation-Guide.md": icons.DOWNLOAD,
    "AppImage-Desktop-Integration.md": icons.DOWNLOAD,
    "Steam-Deck-Setup.md": icons.HANDHELD,
    "Nexus-Mods-Integration.md": icons.GLOBE,
    "GitHub-Token-Setup.md": icons.GLOBE,
    "Quickstart-Tutorial.md": icons.QUICKSTART,
    "Managed-Games.md": icons.GAME,
    "Managing-Mods.md": icons.STAGED,
    "Downloads.md": icons.DOWNLOADS,
    "Mod-Profiles.md": icons.MANAGE_PROFILES,
    "Appearance.md": icons.CHART_THEME,
    "Application-Updates.md": icons.ACTIVITY_UPDATE_AVAILABLE,
    "Application-Logs.md": icons.APP_LOGS,
    "Activity-Feed.md": icons.ACTIVITY_FEED,
    "Mod-Analytics.md": icons.CHART_BAR,
    "Conflict-Resolution.md": icons.CLASH,
    "Deployment-Health.md": icons.CLASH,
    "Deploy-Order.md": icons.DEPLOY_ORDER,
    "Dependency-Analyzer.md": icons.DEPENDENCY_ANALYZER,
    "Dependency-Graph.md": icons.DEPENDENCY_GRAPH,
    "Game-Log-Parser.md": icons.GAME_LOG_PARSER,
    "Multi-Drive-Staging.md": icons.STORAGE_DRIVE,
    "Game-Troubleshooting-Guide.md": icons.GAME_DIAGNOSTICS,
    "DMM-Troubleshooting-Guide.md": icons.NEEDS_REPAIR,
    "Supported-Games.md": icons.GAME,
    "Glossary.md": icons.DOCUMENT,
    "FAQ.md": icons.HELP,
    "Game-Config-Schema.md": icons.SETTINGS_FILE,
    "Plugin-Archetypes-Guide.md": icons.LAYOUT_GRID,
    "Troubleshooter-Schema.md": icons.WORKFLOW,
    "Modding-Tools-Guide.md": icons.MODDING_TOOLS,
    "Architecture.md": icons.ARCHITECTURE,
    "CLI-Reference.md": icons.TERMINAL,
    "Development-Harness.md": icons.DEV_HARNESS,
    "Docker-Dev-Environment.md": icons.CONTAINER,
    "Contributing.md": icons.CONTRIBUTING,
}

_NORMALIZED_WIKI_TOPIC_ICONS: dict[str, str] = {
    PurePosixPath(filename).name.lower(): icon_name
    for filename, icon_name in WIKI_TOPIC_ICONS.items()
}


def get_wiki_topic_icon_name(filename: str) -> str:
    """Return the bundled symbolic icon name for a wiki document filename."""
    basename = PurePosixPath(filename.replace("\\", "/")).name.lower()
    if basename in _NORMALIZED_WIKI_TOPIC_ICONS:
        return _NORMALIZED_WIKI_TOPIC_ICONS[basename]
    if not basename.endswith(".md"):
        return _NORMALIZED_WIKI_TOPIC_ICONS.get(f"{basename}.md", DEFAULT_WIKI_TOPIC_ICON)
    return DEFAULT_WIKI_TOPIC_ICON
