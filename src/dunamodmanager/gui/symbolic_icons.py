"""Bundled GTK symbolic icons and shared widget builders."""

from collections.abc import Sequence
from pathlib import Path

import gi

gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, Gdk, Gtk

ACTIVATE_PROFILE = "dmm-activate-profile-symbolic"
ACTIVE_PROFILE = "dmm-active-profile-symbolic"
ACTIVITY_FEED = "dmm-activity-feed-symbolic"
ACTIVITY_MISCELLANEOUS = "dmm-activity-miscellaneous-symbolic"
ACTIVITY_NEW_BRANCH = "dmm-activity-new-branch-symbolic"
ACTIVITY_UPDATE_AVAILABLE = "dmm-activity-update-available-symbolic"
ADD = "dmm-add-symbolic"
ADD_DEPENDENCY = "dmm-add-dependency-symbolic"
AFFECTED_MODS = "dmm-affected-mods-symbolic"
ANALYTICS = "dmm-analytics-symbolic"
APPLY = "dmm-apply-symbolic"
APP_LOGS = "dmm-app-logs-symbolic"
ARCHITECTURE = "dmm-architecture-symbolic"
ARCHIVE = "dmm-archive-symbolic"
AUDIO = "dmm-audio-symbolic"
AUTO_SORT = "dmm-auto-sort-symbolic"
BACK = "dmm-back-symbolic"
BADGE_CHECK = "dmm-badge-check-symbolic"
BINARY_FILE = "dmm-binary-file-symbolic"
BRAND = "dmm-brand-symbolic"
BROWSE_MODS = "dmm-browse-mods-symbolic"
CARD_STUDIO = "dmm-card-studio-symbolic"
CAUTION = "dmm-caution-symbolic"
CHART_BAR = "dmm-chart-bar-symbolic"
CHART_THEME = "dmm-chart-theme-symbolic"
CHECKED = "dmm-checked-symbolic"
CHEVRON_DOWN = "dmm-chevron-down-symbolic"
CHEVRON_LEFT = "dmm-chevron-left-symbolic"
CHEVRON_RIGHT = "dmm-chevron-right-symbolic"
CHEVRON_UP = "dmm-chevron-up-symbolic"
CHOOSE_CONFLICT_WINNER = "dmm-choose-conflict-winner-symbolic"
CLASH = "dmm-clash-symbolic"
CLEAR_LIST = "dmm-clear-list-symbolic"
CLOSE_PREVIEW = "dmm-close-preview-symbolic"
COLLAPSE_ALL_FILTERS = "dmm-collapse-all-filters-symbolic"
CONTAINER = "dmm-container-symbolic"
CONTINUE = "dmm-continue-symbolic"
CONTRIBUTING = "dmm-contributing-symbolic"
COPY = "dmm-copy-symbolic"
COPY_MARKDOWN = "dmm-copy-markdown-symbolic"
CRITICAL = "dmm-caution-symbolic"
DEBUG = "dmm-debug-symbolic"
DELETE = "dmm-delete-symbolic"
DEPENDENCIES = "dmm-dependencies-symbolic"
DEPENDENCY_ALIAS = "dmm-dependency-alias-symbolic"
DEPENDENCY_ANALYZER = "dmm-dependencies-symbolic"
DEPENDENCY_GRAPH = "dmm-dependency-graph-symbolic"
DEPLOYMENT_HEALTH = "dmm-deployment-health-symbolic"
DEPLOY_ORDER = "dmm-deploy-order-symbolic"
DEV_HARNESS = "dmm-dev-harness-symbolic"
DISABLE = "dmm-disable-symbolic"
DISABLED = "dmm-disable-symbolic"
DISCONNECT_ACCOUNT = "dmm-disconnect-account-symbolic"
DISMISS = "dmm-dismiss-symbolic"
DLC = "dmm-dlc-symbolic"
DOCUMENT = "dmm-document-symbolic"
DOCUMENTATION = "dmm-documentation-symbolic"
DOWNLOAD = "dmm-download-symbolic"
DOWNLOADED = "dmm-downloaded-symbolic"
DOWNLOADS = "dmm-downloads-symbolic"
DOWNLOAD_HISTORY = "dmm-download-history-symbolic"
DRAG_TO_REORDER = "dmm-drag-to-reorder-symbolic"
EDIT = "dmm-edit-symbolic"
EDIT_CONFIG_FILE = "dmm-edit-config-file-symbolic"
EDIT_METADATA = "dmm-edit-metadata-symbolic"
EDIT_RECIPE = "dmm-edit-recipe-symbolic"
EMPTY_ACTIVITY = "dmm-empty-activity-symbolic"
ENABLED = "dmm-checked-symbolic"
ERROR = "dmm-error-symbolic"
EXIT_SESSION = "dmm-exit-session-symbolic"
EXPAND_ALL_FILTERS = "dmm-expand-all-filters-symbolic"
EXPORT_FILE = "dmm-export-file-symbolic"
FILE = "dmm-file-symbolic"
FILE_TYPES = "dmm-file-types-symbolic"
FIRST_PAGE = "dmm-first-page-symbolic"
FIT_GRAPH = "dmm-fit-graph-symbolic"
FOLDER = "dmm-folder-symbolic"
FOLDER_EMPTY = "dmm-folder-empty-symbolic"
FOLDER_FOUND = "dmm-folder-found-symbolic"
FOLDER_MISSING = "dmm-folder-missing-symbolic"
GAME = "dmm-game-symbolic"
GAME_DIAGNOSTICS = "dmm-game-diagnostics-symbolic"
GAME_LOG_PARSER = "dmm-game-log-parser-symbolic"
GENERIC_LINK = "dmm-generic-link-symbolic"
GLOBE = "dmm-globe-symbolic"
GO_BACK = "dmm-back-symbolic"
HANDHELD = "dmm-handheld-symbolic"
HEALTHY = "dmm-healthy-symbolic"
HELP = "dmm-help-symbolic"
HIDE = "dmm-hide-symbolic"
HISTOGRAM = "dmm-histogram-symbolic"
IGNORED_DEPENDENCY = "dmm-hide-symbolic"
IMAGE = "dmm-image-symbolic"
IMPORTANT = "dmm-important-symbolic"
IMPORT_FILE = "dmm-import-file-symbolic"
IMPORT_TEXT = "dmm-import-text-symbolic"
INFORMATION = "dmm-information-symbolic"
JUMP_TO_MOD = "dmm-jump-to-mod-symbolic"
KEYBOARD_SHORTCUTS = "dmm-keyboard-shortcuts-symbolic"
KEYSTONE_MOD = "dmm-keystone-mod-symbolic"
LAST_PAGE = "dmm-skip-baseline-symbolic"
LAUNCH = "dmm-launch-symbolic"
LAYOUT_GRID = "dmm-layout-grid-symbolic"
LEADERBOARD = "dmm-leaderboard-symbolic"
LIBRARY = "dmm-library-symbolic"
LIBRARY_COMPARISON = "dmm-library-comparison-symbolic"
LIST_CHECKS = "dmm-list-checks-symbolic"
MANAGE_CURRENT_GAME = "dmm-manage-current-game-symbolic"
MANAGE_DEPENDENCIES = "dmm-dependencies-symbolic"
MANAGE_PROFILES = "dmm-manage-profiles-symbolic"
MARKUP_FILE = "dmm-markup-file-symbolic"
MISSING_DEPENDENCY = "dmm-missing-dependency-symbolic"
MISSING_REQUIRED = "dmm-missing-required-symbolic"
MODDING_TOOLS = "dmm-modding-tools-symbolic"
MOD_PLACEHOLDER = "dmm-mod-placeholder-symbolic"
MORE_ACTIONS = "dmm-more-actions-symbolic"
MOVE_ROW_DOWN = "dmm-move-row-down-symbolic"
MOVE_ROW_UP = "dmm-move-row-up-symbolic"
NEEDS_REPAIR = "dmm-needs-repair-symbolic"
OPEN_FOLDER = "dmm-open-folder-symbolic"
OPEN_IN_BROWSER = "dmm-open-in-browser-symbolic"
OPEN_LOGS = "dmm-game-log-parser-symbolic"
OPEN_PREVIEW = "dmm-open-preview-symbolic"
OPTIONAL_DEPENDENCY = "dmm-optional-dependency-symbolic"
PACKAGE_SEARCH = "dmm-browse-mods-symbolic"
PARSE_GAME_LOGS = "dmm-parse-game-logs-symbolic"
PASSED = "dmm-badge-check-symbolic"
PAUSE = "dmm-pause-symbolic"
PENDING = "dmm-pending-symbolic"
PIN = "dmm-pin-symbolic"
PIN_TO_HEAD = "dmm-pin-to-head-symbolic"
PIN_TO_TAIL = "dmm-pin-to-tail-symbolic"
PLAY = "dmm-launch-symbolic"
PREFERENCES_BEHAVIOR = "dmm-preferences-behavior-symbolic"
PROFILE_SWITCHER = "dmm-profile-switcher-symbolic"
PROTON_DLL = "dmm-proton-dll-symbolic"
PROTON_PREFIX = "dmm-proton-prefix-symbolic"
QUICKSTART = "dmm-quickstart-symbolic"
READY = "dmm-badge-check-symbolic"
REFRESH = "dmm-refresh-symbolic"
RELINK = "dmm-folder-link-symbolic"
REMOVE_ALIAS = "dmm-remove-alias-symbolic"
REMOVE_CHIP = "dmm-dismiss-symbolic"
REMOVE_ENTRY = "dmm-remove-entry-symbolic"
REMOVE_FROM_QUEUE = "dmm-remove-from-tier-symbolic"
REMOVE_FROM_TIER = "dmm-remove-from-tier-symbolic"
REMOVE_IGNORED_RULE = "dmm-remove-entry-symbolic"
REQUIRED_DEPENDENCY = "dmm-required-dependency-symbolic"
RERUN = "dmm-rerun-symbolic"
RESET_FILTER = "dmm-reset-filter-symbolic"
RESET_FILTERS = "dmm-reset-filter-symbolic"
RESTORE_DEFAULTS = "dmm-restore-defaults-symbolic"
RESTORE_SNAPSHOT = "dmm-restore-snapshot-symbolic"
SAVE = "dmm-save-symbolic"
SAVE_IMAGE = "dmm-save-image-symbolic"
SCAN = "dmm-scan-symbolic"
SCRIPT_FILE = "dmm-game-log-parser-symbolic"
SEARCH = "dmm-search-symbolic"
SELECT_EXECUTABLE = "dmm-select-executable-symbolic"
SETTINGS = "dmm-settings-symbolic"
SETTINGS_FILE = "dmm-settings-file-symbolic"
SHOW = "dmm-show-symbolic"
SHOW_DEPENDENTS = "dmm-show-dependents-symbolic"
SHOW_FILTERS = "dmm-show-filters-symbolic"
SKIP_BASELINE = "dmm-skip-baseline-symbolic"
SOURCE_FILE = "dmm-source-file-symbolic"
SQL_TEMPLATES = "dmm-list-checks-symbolic"
STAGED = "dmm-staged-symbolic"
STAR = "dmm-star-symbolic"
START_DIAGNOSTIC = "dmm-start-diagnostic-symbolic"
STOP = "dmm-stop-symbolic"
STORAGE_DRIVE = "dmm-storage-drive-symbolic"
STRUCTURED_FILE = "dmm-structured-file-symbolic"
SWITCH_GAME = "dmm-switch-game-symbolic"
SYNC_MANIFEST = "dmm-sync-manifest-symbolic"
SYNC_REQUIREMENTS = "dmm-sync-requirements-symbolic"
TAG = "dmm-tag-symbolic"
TARGET = "dmm-target-symbolic"
TECHNICAL_ANALYTICS = "dmm-technical-analytics-symbolic"
TERMINAL = "dmm-terminal-symbolic"
TEST_RULES = "dmm-dev-harness-symbolic"
TEXT_DOCUMENT = "dmm-document-symbolic"
TIP = "dmm-tip-symbolic"
TRANSFORM_BUNDLED = "dmm-mod-placeholder-symbolic"
TRANSFORM_CUSTOM = "dmm-add-dependency-symbolic"
TRANSFORM_MODIFIED = "dmm-edit-config-file-symbolic"
TROUBLESHOOTER = "dmm-start-diagnostic-symbolic"
VERIFY_GAME_FILES = "dmm-verify-game-files-symbolic"
VIEW_PROFILE = "dmm-view-profile-symbolic"
WALLPAPER = "dmm-wallpaper-symbolic"
WARNING = "dmm-warning-symbolic"
WORKFLOW = "dmm-workflow-symbolic"
WRAP_TEXT = "dmm-wrap-text-symbolic"
ZOOM_IN = "dmm-zoom-in-symbolic"
ZOOM_OUT = "dmm-zoom-out-symbolic"


def register_symbolic_icons() -> None:
    """Register the package icon search path before creating application windows."""
    display = Gdk.Display.get_default()
    if display is not None:
        Gtk.IconTheme.get_for_display(display).add_search_path(str(Path(__file__).parent / "icons"))


def create_symbolic_icon(icon_name: str, css_classes: Sequence[str] | None = None) -> Gtk.Image:
    """Build a decorative icon for a control that already has a label."""
    image = Gtk.Image(icon_name=icon_name, accessible_role=Gtk.AccessibleRole.PRESENTATION)
    image.add_css_class("symbolic-icon")
    for css_class in css_classes or ():
        image.add_css_class(css_class)
    return image


def create_symbolic_button(
    icon_name: str,
    css_classes: Sequence[str] | None = None,
    *,
    tooltip_text: str | None = None,
    accessible_label: str | None = None,
) -> Gtk.Button:
    button = Gtk.Button(child=create_symbolic_icon(icon_name), tooltip_text=tooltip_text)
    button.add_css_class("flat")
    for css_class in css_classes or ():
        button.add_css_class(css_class)
    label = accessible_label or tooltip_text
    if label:
        button.update_property([Gtk.AccessibleProperty.LABEL], [label])
    return button


def create_symbolic_button_content(icon_name: str, label: str) -> Adw.ButtonContent:
    return Adw.ButtonContent(icon_name=icon_name, label=label)


def create_icon_preferences_section(
    icon_name: str,
    title: str,
    *,
    description: str | None = None,
    header_suffix: Gtk.Widget | None = None,
    dynamic_description: bool = False,
) -> tuple[Gtk.Box, Adw.PreferencesGroup, Gtk.Label | None]:
    """Build a preferences section with a symbolic icon prefix in its heading row."""
    container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)

    header_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    header_row.set_hexpand(True)

    text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    text_box.set_hexpand(True)
    text_box.set_valign(Gtk.Align.CENTER)

    title_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    title_row.set_valign(Gtk.Align.CENTER)

    icon = create_symbolic_icon(icon_name, css_classes=["dim-label"])
    icon.set_valign(Gtk.Align.CENTER)
    title_row.append(icon)

    title_lbl = Gtk.Label(label=title)
    title_lbl.add_css_class("heading")
    title_lbl.set_halign(Gtk.Align.START)
    title_lbl.set_xalign(0.0)
    title_lbl.set_wrap(True)
    title_row.append(title_lbl)
    text_box.append(title_row)

    desc_lbl: Gtk.Label | None = None
    if description is not None or dynamic_description:
        desc_lbl = Gtk.Label()
        desc_lbl.add_css_class("dim-label")
        desc_lbl.add_css_class("caption")
        desc_lbl.set_halign(Gtk.Align.START)
        desc_lbl.set_xalign(0.0)
        desc_lbl.set_wrap(True)
        if description is not None:
            desc_lbl.set_text(description)
        else:
            desc_lbl.set_visible(False)
        text_box.append(desc_lbl)

    header_row.append(text_box)

    if header_suffix is not None:
        header_suffix.set_valign(Gtk.Align.CENTER)
        header_row.append(header_suffix)

    container.append(header_row)

    group = Adw.PreferencesGroup()
    container.append(group)
    return container, group, desc_lbl
