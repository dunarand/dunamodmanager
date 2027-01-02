"""Dedicated full-page game configuration view with tabbed layout."""

from __future__ import annotations

import logging
import os
import weakref
from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk

from dunamodmanager.core.config import config, validate_game_paths
from dunamodmanager.core.constants.starters import STARTER_TYPES
from dunamodmanager.core.downloader import GameDownloadInProgressError
from dunamodmanager.core.i18n import translate, translate_plural
from dunamodmanager.core.image_cache import MAX_COVER_BYTES
from dunamodmanager.core.models import ModStatus
from dunamodmanager.core.plugins.assets import (
    CoverDownloadError,
    CoverTooLargeError,
    refresh_game_cover,
    reset_game_cover,
    save_remote_game_cover,
    set_custom_game_cover,
)
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.detection import (
    detect_game_plugin_data,
    standardize_nexus_domain,
)
from dunamodmanager.core.plugins.icons import InvalidGameIconError, load_icon_image
from dunamodmanager.core.plugins.models import (
    ArchiveTransformRule,
    DeploymentRule,
    has_active_deployments,
)
from dunamodmanager.core.plugins.paths import to_portable_plugin_path
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.plugins.starters import (
    build_starter_plugin,
    suggest_starter_template,
    valid_domain,
)
from dunamodmanager.core.services.game_removal import GameRemovalOptions
from dunamodmanager.core.services.staging_recipe_service import ArchiveTransformReevaluationSummary
from dunamodmanager.core.steam import find_steam_app_artwork
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.cache.texture_cache import texture_cache
from dunamodmanager.gui.components.game_icon import GameIcon
from dunamodmanager.gui.components.rounded_image import RoundedPicture
from dunamodmanager.gui.game_switcher.archive_transforms_widgets import (
    ArchiveTransformsGroup,
    ArchiveTransformTesterDialog,
    EffectivePluginYamlDialog,
)
from dunamodmanager.gui.game_switcher.game_config_widgets import (
    DeploymentRulesGroup,
    LogDirectoriesGroup,
    PatternChipsGroup,
)
from dunamodmanager.gui.menus.wrapping import update_button_menu_model
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.desktop import reveal_in_file_manager
from dunamodmanager.gui.utils.gtk_types import OrientationValue
from dunamodmanager.gui.utils.markup import (
    make_plain_action_row,
    make_plain_preferences_group,
    make_plain_toast,
)
from dunamodmanager.gui.utils.secondary_staging import (
    check_and_prompt_secondary_staging,
    trigger_game_scan,
)
from dunamodmanager.gui.utils.text_overflow import TextKind, configure_combo_row_overflow
from dunamodmanager.gui.wiki_help_window import WikiHelpWindow
from dunamodmanager.gui.window.pane_lifecycle import dispose_detached_subtree

logger = logging.getLogger(__name__)

COVER_PREVIEW_WIDTH = 96
COVER_PREVIEW_HEIGHT = 54
COVER_PREVIEW_RADIUS = 6.0
PAGE_MAX_WIDTH = 920
PAGE_TIGHTENING_THRESHOLD = 700
_LAUNCH_METHODS = ("steam", "proton", "direct")
_COVER_SOURCES = ("default", "url", "local")


def _template_label(template_id: str) -> str:
    key = template_id.replace("-", "_")
    return translate(f"ui.preferences.dialogs.custom_game.templates.{key}")


class _FixedCoverPicture(RoundedPicture):
    """RoundedPicture with fixed bounds so high-DPI textures never widen row prefixes."""

    def __init__(self, width: int, height: int, radius: float = COVER_PREVIEW_RADIUS) -> None:
        super().__init__(radius=radius)
        self._fixed_width = width
        self._fixed_height = height
        self.set_size_request(width, height)

    def do_measure(self, orientation: OrientationValue, for_size: int) -> tuple[int, int, int, int]:
        if orientation == Gtk.Orientation.HORIZONTAL:
            return self._fixed_width, self._fixed_width, -1, -1
        return self._fixed_height, self._fixed_height, -1, -1


def _build_cover_placeholder() -> Gtk.Image:
    placeholder = icons.create_symbolic_icon(icons.GAME, ["dim-label"])
    placeholder.set_valign(Gtk.Align.CENTER)
    placeholder.set_halign(Gtk.Align.CENTER)
    placeholder.set_vexpand(True)
    placeholder.set_hexpand(True)
    return placeholder


def _make_clamped_tab() -> tuple[Gtk.ScrolledWindow, Gtk.Box]:
    scrolled = Gtk.ScrolledWindow()
    scrolled.set_hexpand(True)
    scrolled.set_vexpand(True)
    scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

    clamp = Adw.Clamp()
    clamp.set_maximum_size(PAGE_MAX_WIDTH)
    clamp.set_tightening_threshold(PAGE_TIGHTENING_THRESHOLD)
    clamp.set_hexpand(True)

    content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
    content.set_margin_top(20)
    content.set_margin_bottom(28)
    content.set_margin_start(24)
    content.set_margin_end(24)
    content.set_hexpand(True)
    clamp.set_child(content)
    scrolled.set_child(clamp)
    return scrolled, content


class GameConfigView(Gtk.Box):
    """Dedicated full-page tabbed editor for a single game's plugin configuration."""

    def __init__(
        self,
        window: Any,
        manager: Any,
        *,
        on_close_cb: Callable[[], None] | None = None,
        on_deleted_cb: Callable[[str], None] | None = None,
        on_saved_cb: Callable[[BaseGamePlugin], None] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.window: Any = window
        self.manager: Any = manager
        self._on_close_cb = on_close_cb
        self._on_deleted_cb = on_deleted_cb
        self._on_saved_cb = on_saved_cb

        self.set_hexpand(True)
        self.set_vexpand(True)
        self.add_css_class("background")

        self._plugin: BaseGamePlugin | None = None
        self._draft_deployment_root: Path | None = None
        self._draft_staging_root: Path | None = None
        self._pending_local_cover: Path | None = None
        self._custom_cover_cleared: bool = False
        self._draft_icon_path: str | None = None
        self._effective_targets: list[Any] = []
        self._working_rules: list[dict[str, str | None]] = []
        self._working_transforms: list[ArchiveTransformRule] = []
        self._bundled_transforms: list[ArchiveTransformRule] = []
        self._working_skips: list[str] = []
        self._working_folders: list[str] = []
        self._working_game_logs: list[str] = []
        self._working_mod_logs: list[str] = []
        self._capability_rows: list[Adw.ActionRow] = []
        self._capability_handlers: list[tuple[Any, int]] = []
        self._signal_connections: list[tuple[Any, int]] = []
        self._initial_snapshot: tuple[Any, ...] = ()

        self._is_bundled = False
        self._has_user_overrides = False
        self._overlay_error: str | None = None
        self._creating = False
        self._on_created_cb: Callable[[BaseGamePlugin], None] | None = None
        self._create_name_edited = False
        self._create_domain_edited = False
        self._create_nexus_edited = False
        self._create_steam_edited = False
        self._create_exe_edited = False
        self._create_template_edited = False
        self._create_rules_edited = False
        self._create_template_slug = "game"
        self._suggesting_domain = False
        self._syncing_nexus = False
        self._detecting_folder = False
        self._detect_generation = 0
        self._template_generation = 0
        self._setting_up = False
        self._saving = False
        self._reevaluating = False
        self._save_op_seq = 0
        self._active_save_op_id: int | None = None
        self._in_flight_save_ops: set[int] = set()
        self._reeval_op_seq = 0
        self._active_reeval_op_id: int | None = None
        self._in_flight_reeval_ops: set[int] = set()
        self._prompting_discard = False
        self._prompting_removal = False
        self._removing_profile = False
        self._disposed = False
        self._generation = 0
        self._cover_generation = 0
        self._chooser_cancel: Gio.Cancellable | None = None
        self._overflow_menu_signature: tuple[bool, bool] | None = None

        self._build_ui()
        self._install_actions()
        self.connect("destroy", GameConfigView._on_destroy)

    def _on_destroy(self) -> None:
        self.dispose()

    @property
    def removing_profile(self) -> bool:
        """Whether game removal confirmation or execution is still active."""
        return self._removing_profile or self._prompting_removal

    @property
    def has_active_operations(self) -> bool:
        """Whether any save, reset, delete, or reevaluation operation is currently in flight."""
        return (
            self._saving
            or self._reevaluating
            or bool(self._in_flight_save_ops)
            or bool(self._in_flight_reeval_ops)
        )

    def _start_save_op(self) -> int:
        self._save_op_seq += 1
        op_id = self._save_op_seq
        self._active_save_op_id = op_id
        self._in_flight_save_ops.add(op_id)
        self._saving = True
        return op_id

    def _finish_save_op(self, op_id: int) -> None:
        self._in_flight_save_ops.discard(op_id)
        if self._active_save_op_id == op_id:
            self._active_save_op_id = None
            self._saving = False

    def _start_reeval_op(self) -> int:
        self._reeval_op_seq += 1
        op_id = self._reeval_op_seq
        self._active_reeval_op_id = op_id
        self._in_flight_reeval_ops.add(op_id)
        self._reevaluating = True
        return op_id

    def _finish_reeval_op(self, op_id: int) -> None:
        self._in_flight_reeval_ops.discard(op_id)
        if self._active_reeval_op_id == op_id:
            self._active_reeval_op_id = None
            self._reevaluating = False

    def invalidate(self) -> None:
        """Invalidate pending async work belonging to a previous game or closed form."""
        self._generation += 1
        self._cover_generation += 1
        self._detect_generation += 1
        self._template_generation += 1
        self._detecting_folder = False
        self._game_icon.reset()
        if self._chooser_cancel is not None:
            self._chooser_cancel.cancel()
            self._chooser_cancel = None
        self.engine_logs_group.invalidate()
        self.mod_logs_group.invalidate()

    def _connect_signal(self, owner: Any, signal_name: str, callback: Any) -> int:
        handler_id = owner.connect(signal_name, callback)
        self._signal_connections.append((owner, handler_id))
        return handler_id

    def _disconnect_capability_handlers(self) -> None:
        for obj, hid in self._capability_handlers:
            try:
                if GObject.signal_handler_is_connected(obj, hid):
                    obj.disconnect(hid)
            except Exception as err:
                logger.debug("Capability signal disconnect skipped: %s", err)
        self._capability_handlers.clear()

    def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        self.invalidate()
        self._prompting_removal = False
        self._prompting_discard = False
        self._active_save_op_id = None
        self._active_reeval_op_id = None
        self._in_flight_save_ops.clear()
        self._in_flight_reeval_ops.clear()
        self._saving = False
        self._reevaluating = False
        self._disconnect_capability_handlers()
        for row in self._capability_rows:
            self.capabilities_group.remove(row)
        self._capability_rows.clear()
        connections = self._signal_connections
        self._signal_connections = []
        for obj, hid in connections:
            try:
                if hid and GObject.signal_handler_is_connected(obj, hid):
                    obj.disconnect(hid)
            except Exception as err:
                logger.debug("GameConfigView signal disconnect skipped: %s", err)
        self.insert_action_group("game_cfg", None)
        self.more_btn.set_popover(None)
        self.more_btn.set_menu_model(None)
        self.view_switcher.set_stack(None)
        if self.cover_preview_box.get_parent() is self.cover_source_row:
            self.cover_source_row.remove(self.cover_preview_box)
        if self.cover_preview_box.get_parent() is None:
            dispose_detached_subtree(self.cover_preview_box)
        self._game_icon.reset()
        if self._game_icon.get_parent() is self.game_icon_row:
            self.game_icon_row.remove(self._game_icon)
        self.archive_transforms_group.dispose()
        for log_group in (self.engine_logs_group, self.mod_logs_group):
            log_group.dispose()
            log_group._get_plugin = None  # type: ignore[assignment]
            log_group._get_deployment_root = None  # type: ignore[assignment]
            log_group._get_parent_window = None  # type: ignore[assignment]
            log_group._on_changed = None
            for row in list(log_group.tracked_rows):
                log_group.remove(row)
            log_group.tracked_rows.clear()
        for group in (
            self.deployment_rules_group,
            self.skip_patterns_group,
            self.custom_folders_group,
        ):
            group._on_changed = None
            for row in list(group.tracked_rows):
                group.remove(row)
            group.tracked_rows.clear()
        self._on_close_cb = None
        self._on_deleted_cb = None
        self._on_saved_cb = None
        self._on_created_cb = None
        self.window = None
        self.manager = None
        self._plugin = None

    @property
    def game_domain(self) -> str | None:
        """The domain of the game currently loaded into the configuration form."""
        return self._plugin.domain_name if self._plugin is not None else None

    def _parent_window(self) -> Gtk.Window | None:
        root = self.get_root()
        if isinstance(root, Gtk.Window):
            return root
        if isinstance(self.window, Gtk.Window):
            return self.window
        return None

    def _show_toast(self, message: str) -> None:
        if self._disposed:
            return
        if hasattr(self.window, "show_toast"):
            self.window.show_toast(message)
        elif hasattr(self.window, "add_toast"):
            self.window.add_toast(make_plain_toast(message))
        elif hasattr(self.window, "toast_overlay") and hasattr(
            self.window.toast_overlay, "add_toast"
        ):
            self.window.toast_overlay.add_toast(make_plain_toast(message))

    def _build_ui(self) -> None:
        # ── Header Bar ───────────────────────────────────────────────────────
        self.header_bar = Adw.HeaderBar()
        self.header_bar.set_show_start_title_buttons(False)
        self.header_bar.set_show_end_title_buttons(True)

        self.back_btn = icons.create_symbolic_button(
            icons.GO_BACK,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.game_config.back_tooltip"),
        )
        self._connect_signal(self.back_btn, "clicked", lambda _b: self.request_close())
        self.header_bar.pack_start(self.back_btn)

        self.title_widget = Adw.WindowTitle(title="", subtitle="")
        self.header_bar.set_title_widget(self.title_widget)

        self.more_btn = Gtk.MenuButton()
        self.more_btn.set_child(icons.create_symbolic_icon(icons.MORE_ACTIONS))
        self.more_btn.add_css_class("flat")
        self.more_btn.add_css_class("header-icon-btn")
        more_label = translate("ui.game_config.more_actions_tooltip")
        self.more_btn.set_tooltip_text(more_label)
        self.more_btn.update_property([Gtk.AccessibleProperty.LABEL], [more_label])
        self.header_bar.pack_end(self.more_btn)

        self.save_btn = Gtk.Button(
            child=icons.create_symbolic_button_content(
                icons.SAVE, translate("ui.game_config.save_button")
            )
        )
        self.save_btn.add_css_class("suggested-action")
        self.save_btn.set_tooltip_text(translate("ui.game_config.save_tooltip"))
        self._connect_signal(self.save_btn, "clicked", lambda _b: self._on_save(close_after=False))
        self.header_bar.pack_end(self.save_btn)

        self.append(self.header_bar)

        # ── Tab Switcher Strip ───────────────────────────────────────────────
        self.view_stack = Adw.ViewStack()
        self.view_stack.set_hexpand(True)
        self.view_stack.set_vexpand(True)

        self.view_switcher = Adw.ViewSwitcher(
            stack=self.view_stack,
            policy=Adw.ViewSwitcherPolicy.WIDE,
        )
        self.view_switcher.set_halign(Gtk.Align.CENTER)
        self.view_switcher.set_margin_top(6)
        self.view_switcher.set_margin_bottom(6)

        switcher_bar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        switcher_bar.append(self.view_switcher)
        switcher_bar.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        self.append(switcher_bar)

        # ── Inline Feedback Banner ───────────────────────────────────────────
        self.banner = Adw.Banner()
        self.banner.set_revealed(False)
        self.append(self.banner)

        # ── Build Tab Pages ──────────────────────────────────────────────────
        self._build_general_tab()
        self._build_deployment_tab()
        self._build_advanced_tab()
        self.append(self.view_stack)

    def _install_actions(self) -> None:
        self._action_group = Gio.SimpleActionGroup()

        self._act_open_yaml = Gio.SimpleAction.new("open_yaml", None)
        self._connect_signal(self._act_open_yaml, "activate", lambda *_: self._on_open_yaml())
        self._action_group.add_action(self._act_open_yaml)

        self._act_reset_prompts = Gio.SimpleAction.new("reset_prompts", None)
        self._connect_signal(
            self._act_reset_prompts, "activate", lambda *_: self._on_reset_proton_prompts()
        )
        self._action_group.add_action(self._act_reset_prompts)

        self._act_reset_defaults = Gio.SimpleAction.new("reset_defaults", None)
        self._connect_signal(
            self._act_reset_defaults, "activate", lambda *_: self._confirm_reset_defaults()
        )
        self._action_group.add_action(self._act_reset_defaults)

        self._act_delete_profile = Gio.SimpleAction.new("delete_profile", None)
        self._connect_signal(
            self._act_delete_profile, "activate", lambda *_: self.confirm_delete_profile()
        )
        self._action_group.add_action(self._act_delete_profile)

        self.insert_action_group("game_cfg", self._action_group)
        self._rebuild_overflow_menu()

    def _rebuild_overflow_menu(self) -> None:
        has_reset_prompts = bool(
            self._plugin
            and (
                self._plugin.proxy_overrides
                or (self._plugin.framework_onboarding and self._plugin.framework_onboarding.enabled)
            )
        )
        signature = (has_reset_prompts, self._is_bundled)
        if signature != self._overflow_menu_signature:
            menu = Gio.Menu.new()

            files_sec = Gio.Menu.new()
            files_sec.append(translate("ui.game_config.menu.open_yaml"), "game_cfg.open_yaml")
            if has_reset_prompts:
                files_sec.append(
                    translate("ui.game_config.menu.reset_prompts"),
                    "game_cfg.reset_prompts",
                )
            menu.append_section(None, files_sec)

            danger_sec = Gio.Menu.new()
            if self._is_bundled:
                danger_sec.append(
                    translate("ui.game_config.menu.reset_defaults"),
                    "game_cfg.reset_defaults",
                )
            danger_sec.append(
                translate("ui.game_config.menu.delete_profile"),
                "game_cfg.delete_profile",
            )
            menu.append_section(None, danger_sec)

            update_button_menu_model(self.more_btn, menu)
            self._overflow_menu_signature = signature

        has_dismissed = bool(
            self._plugin
            and (self._plugin.dismissed_framework_onboarding or self._plugin.ignored_dll_overrides)
        )
        self._act_reset_prompts.set_enabled(
            has_dismissed and not self._saving and not self._reevaluating
        )
        self._act_reset_defaults.set_enabled(
            self._is_bundled
            and (self._has_user_overrides or bool(self._overlay_error))
            and not self._saving
            and not self._reevaluating
        )
        self._act_delete_profile.set_enabled(
            self._plugin is not None and not self._saving and not self._reevaluating
        )
        self._act_open_yaml.set_enabled(self._plugin is not None and not self._saving)

    def _build_general_tab(self) -> None:
        scrolled, content = _make_clamped_tab()

        # 0. New Game Setup (visible only when creating a new game configuration)
        self.new_game_group = make_plain_preferences_group(
            title=translate("ui.game_config.new_game_group_title"),
            description=translate("ui.game_config.new_game_group_desc"),
        )
        self.new_game_group.set_visible(False)
        content.append(self.new_game_group)

        self.template_row = Adw.ComboRow(
            title=translate("ui.preferences.dialogs.custom_game.template_title"),
            subtitle=translate("ui.preferences.dialogs.custom_game.template_subtitle"),
            model=Gtk.StringList.new([_template_label(t) for t in STARTER_TYPES]),
        )
        self.template_row.set_use_markup(False)
        self._connect_signal(self.template_row, "notify::selected", self._on_template_selected)
        self.new_game_group.add(self.template_row)

        self.display_name_row = Adw.EntryRow(
            title=translate("ui.preferences.dialogs.custom_game.game_name_title"),
        )
        self._connect_signal(self.display_name_row, "notify::text", self._on_create_name_changed)
        self.new_game_group.add(self.display_name_row)

        self.domain_slug_row = Adw.EntryRow(
            title=translate("ui.game_config.domain_slug_title"),
        )
        self._connect_signal(self.domain_slug_row, "notify::text", self._on_create_domain_changed)
        self.new_game_group.add(self.domain_slug_row)

        # 1. Directories & Storage
        dirs_group = make_plain_preferences_group(
            title=translate("ui.game_config.general.directories_title"),
            description=translate("ui.game_config.general.directories_desc"),
        )
        content.append(dirs_group)

        self.deployment_dir_row = make_plain_action_row(
            title=translate("ui.game_config.general.deployment_dir_title"),
            subtitle=translate("ui.game_config.general.not_configured"),
        )
        dep_actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        dep_actions.set_valign(Gtk.Align.CENTER)

        self.open_dep_dir_btn = icons.create_symbolic_button(
            icons.OPEN_FOLDER,
            tooltip_text=translate("ui.game_config.general.open_folder_tooltip"),
        )
        self.open_dep_dir_btn.set_valign(Gtk.Align.CENTER)
        self._connect_signal(
            self.open_dep_dir_btn,
            "clicked",
            lambda _b: (
                reveal_in_file_manager(self._draft_deployment_root)
                if self._draft_deployment_root
                else None
            ),
        )
        dep_actions.append(self.open_dep_dir_btn)

        self.select_dep_dir_btn = Gtk.Button(label=translate("ui.game_config.general.select_btn"))
        self.select_dep_dir_btn.set_valign(Gtk.Align.CENTER)
        self._connect_signal(
            self.select_dep_dir_btn, "clicked", lambda _b: self._on_pick_deployment_dir()
        )
        dep_actions.append(self.select_dep_dir_btn)

        self.deployment_dir_row.add_suffix(dep_actions)
        dirs_group.add(self.deployment_dir_row)

        self.staging_dir_row = make_plain_action_row(
            title=translate("ui.game_config.general.staging_dir_title"),
            subtitle=translate("ui.game_config.general.staging_dir_default"),
        )
        stg_actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        stg_actions.set_valign(Gtk.Align.CENTER)

        self.reset_staging_dir_btn = icons.create_symbolic_button(
            icons.RESTORE_DEFAULTS,
            tooltip_text=translate("ui.game_config.general.reset_staging_tooltip"),
        )
        self.reset_staging_dir_btn.set_valign(Gtk.Align.CENTER)
        self._connect_signal(
            self.reset_staging_dir_btn, "clicked", lambda _b: self._on_clear_staging_dir()
        )
        stg_actions.append(self.reset_staging_dir_btn)

        self.open_staging_dir_btn = icons.create_symbolic_button(
            icons.OPEN_FOLDER,
            tooltip_text=translate("ui.game_config.general.open_folder_tooltip"),
        )
        self.open_staging_dir_btn.set_valign(Gtk.Align.CENTER)
        self._connect_signal(
            self.open_staging_dir_btn,
            "clicked",
            lambda _b: (
                reveal_in_file_manager(self._draft_staging_root)
                if self._draft_staging_root
                else None
            ),
        )
        stg_actions.append(self.open_staging_dir_btn)

        self.select_staging_dir_btn = Gtk.Button(
            label=translate("ui.game_config.general.select_btn")
        )
        self.select_staging_dir_btn.set_valign(Gtk.Align.CENTER)
        self._connect_signal(
            self.select_staging_dir_btn, "clicked", lambda _b: self._on_pick_staging_dir()
        )
        stg_actions.append(self.select_staging_dir_btn)

        self._dir_select_size_group = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        self._dir_select_size_group.add_widget(self.select_dep_dir_btn)
        self._dir_select_size_group.add_widget(self.select_staging_dir_btn)

        self.staging_dir_row.add_suffix(stg_actions)
        dirs_group.add(self.staging_dir_row)

        # 2. Launch Configuration
        launch_group = make_plain_preferences_group(
            title=translate("ui.game_config.general.launch_title"),
            description=translate("ui.game_config.general.launch_desc"),
        )
        content.append(launch_group)

        self.launch_method_row = Adw.ComboRow(
            title=translate("ui.game_config.general.launch_method_title"),
            subtitle=translate("ui.game_config.general.launch_method_subtitle"),
        )
        self.launch_method_row.set_model(
            Gtk.StringList.new(
                [
                    translate("ui.game_config.general.launch_steam"),
                    translate("ui.game_config.general.launch_proton"),
                    translate("ui.game_config.general.launch_direct"),
                ]
            )
        )
        self._connect_signal(
            self.launch_method_row, "notify::selected", self._on_launch_controls_changed
        )
        launch_group.add(self.launch_method_row)

        self.launch_target_row = Adw.ComboRow(
            title=translate("ui.game_config.general.launch_target_title"),
            subtitle=translate("ui.game_config.general.launch_target_subtitle"),
        )
        configure_combo_row_overflow(self.launch_target_row, kind=TextKind.IDENTIFIER)
        self.launch_target_row.set_model(
            Gtk.StringList.new([translate("ui.game_config.general.launch_target_auto")])
        )
        self._connect_signal(
            self.launch_target_row, "notify::selected", self._on_launch_controls_changed
        )
        launch_group.add(self.launch_target_row)

        self.pref_exe_row = Adw.ComboRow(
            title=translate("ui.game_config.general.preferred_exe_title"),
            subtitle=translate("ui.game_config.general.preferred_exe_subtitle"),
        )
        configure_combo_row_overflow(self.pref_exe_row, kind=TextKind.IDENTIFIER)
        self.pref_exe_row.set_model(
            Gtk.StringList.new([translate("ui.game_config.general.preferred_exe_auto")])
        )
        self._connect_signal(
            self.pref_exe_row, "notify::selected", lambda *_: self._on_field_changed()
        )
        launch_group.add(self.pref_exe_row)

        # 3. Cover Artwork
        artwork_group = make_plain_preferences_group(
            title=translate("ui.game_config.general.artwork_title"),
            description=translate("ui.game_config.general.artwork_desc"),
        )
        content.append(artwork_group)

        self.cover_source_row = Adw.ComboRow(
            title=translate("ui.game_config.general.cover_source_title"),
            subtitle=translate("ui.game_config.general.cover_source_subtitle"),
        )
        self.cover_source_row.set_model(
            Gtk.StringList.new(
                [
                    translate("ui.game_config.general.source_default"),
                    translate("ui.game_config.general.source_url"),
                    translate("ui.game_config.general.source_local"),
                ]
            )
        )
        self.cover_preview_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.cover_preview_box.set_size_request(COVER_PREVIEW_WIDTH, COVER_PREVIEW_HEIGHT)
        self.cover_preview_box.set_valign(Gtk.Align.CENTER)
        self.cover_preview_box.set_halign(Gtk.Align.CENTER)
        self.cover_preview_box.set_hexpand(False)
        self.cover_preview_box.set_vexpand(False)
        self.cover_preview_box.set_overflow(Gtk.Overflow.HIDDEN)
        self.cover_preview_box.add_css_class("game-cover-banner")
        self.cover_preview_box.add_css_class("card")
        self.cover_preview_box.append(_build_cover_placeholder())
        self.cover_source_row.add_prefix(self.cover_preview_box)
        self._connect_signal(
            self.cover_source_row, "notify::selected", self._on_cover_source_changed
        )
        artwork_group.add(self.cover_source_row)

        self.cover_url_row = Adw.EntryRow(
            title=translate("ui.game_config.general.cover_url_title"),
        )
        self._connect_signal(
            self.cover_url_row, "notify::text", lambda *_: self._on_field_changed()
        )
        artwork_group.add(self.cover_url_row)

        self.cover_limit_row = make_plain_action_row(
            title=translate(
                "ui.game_config.general.cover_url_limit",
                limit=MAX_COVER_BYTES // (1024 * 1024),
            ),
        )
        artwork_group.add(self.cover_limit_row)

        self.custom_cover_row = make_plain_action_row(
            title=translate("ui.game_config.general.custom_cover_title"),
            subtitle=translate("ui.game_config.general.no_file_selected"),
        )
        cover_btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        cover_btns.set_valign(Gtk.Align.CENTER)

        self.browse_cover_btn = Gtk.Button(
            label=translate("ui.game_config.general.select_file_btn")
        )
        self.browse_cover_btn.set_valign(Gtk.Align.CENTER)
        self._connect_signal(
            self.browse_cover_btn, "clicked", lambda _b: self._on_pick_cover_file()
        )
        cover_btns.append(self.browse_cover_btn)

        self.reset_cover_btn = Gtk.Button(label=translate("ui.game_config.general.reset_btn"))
        self.reset_cover_btn.set_valign(Gtk.Align.CENTER)
        self._connect_signal(
            self.reset_cover_btn, "clicked", lambda _b: self._on_clear_local_cover()
        )
        cover_btns.append(self.reset_cover_btn)

        self.custom_cover_row.add_suffix(cover_btns)
        artwork_group.add(self.custom_cover_row)

        self.game_icon_row = make_plain_action_row(
            title=translate("ui.game_config.general.game_icon_title")
        )
        self._game_icon = GameIcon()
        self.game_icon_row.add_prefix(self._game_icon)
        browse_icon_btn = Gtk.Button(
            label=translate("ui.game_config.general.select_file_btn"), valign=Gtk.Align.CENTER
        )
        self._connect_signal(browse_icon_btn, "clicked", self._on_pick_icon_file)
        self.game_icon_row.add_suffix(browse_icon_btn)
        self.reset_icon_btn = Gtk.Button(
            label=translate("ui.game_config.general.reset_btn"), valign=Gtk.Align.CENTER
        )
        self._connect_signal(self.reset_icon_btn, "clicked", self._on_reset_icon)
        self.game_icon_row.add_suffix(self.reset_icon_btn)
        artwork_group.add(self.game_icon_row)

        page = self.view_stack.add_titled_with_icon(
            scrolled,
            "general",
            translate("ui.game_config.tabs.general"),
            icons.SETTINGS,
        )
        page.set_name("general")

    def _build_deployment_tab(self) -> None:
        scrolled, content = _make_clamped_tab()

        self.deployment_rules_group = DeploymentRulesGroup(
            on_changed=self._on_template_derived_field_changed,
        )
        content.append(self.deployment_rules_group)

        self.archive_transforms_group = ArchiveTransformsGroup(
            get_plugin=lambda: self._plugin,
            get_parent_window=self._parent_window,
            on_changed=self._on_template_derived_field_changed,
            on_test_rules=self._on_test_transforms,
            on_reevaluate_mods=self._on_reevaluate_mods,
        )
        content.append(self.archive_transforms_group)

        self.skip_patterns_group = PatternChipsGroup(
            title=translate("ui.game_config.deployment.skip_title"),
            description=translate("ui.game_config.deployment.skip_desc"),
            placeholder_text=translate("ui.game_config.deployment.skip_placeholder"),
            empty_title=translate("ui.game_config.deployment.skip_empty_title"),
            empty_subtitle=translate("ui.game_config.deployment.skip_empty_subtitle"),
            on_changed=self._on_template_derived_field_changed,
        )
        content.append(self.skip_patterns_group)

        self.custom_folders_group = PatternChipsGroup(
            title=translate("ui.game_config.deployment.custom_folders_title"),
            description=translate("ui.game_config.deployment.custom_folders_desc"),
            placeholder_text=translate("ui.game_config.deployment.custom_folders_placeholder"),
            empty_title=translate("ui.game_config.deployment.custom_folders_empty_title"),
            empty_subtitle=translate("ui.game_config.deployment.custom_folders_empty_subtitle"),
            on_changed=self._on_template_derived_field_changed,
        )
        content.append(self.custom_folders_group)

        page = self.view_stack.add_titled_with_icon(
            scrolled,
            "deployment",
            translate("ui.game_config.tabs.deployment"),
            icons.DEPLOY_ORDER,
        )
        page.set_name("deployment")

    def _build_advanced_tab(self) -> None:
        scrolled, content = _make_clamped_tab()

        self.engine_logs_group = LogDirectoriesGroup(
            title=translate("ui.game_config.logs.engine_title"),
            description=translate("ui.game_config.logs.engine_desc"),
            get_plugin=lambda: self._plugin,
            get_deployment_root=lambda: self._draft_deployment_root,
            get_parent_window=self._parent_window,
            dialog_title=translate("ui.game_config.logs.engine_dialog"),
            placeholder_text=translate("ui.game_config.logs.engine_placeholder"),
            empty_title=translate("ui.game_config.logs.engine_empty_title"),
            empty_subtitle=translate("ui.game_config.logs.engine_empty_subtitle"),
            on_changed=self._on_template_derived_field_changed,
        )
        content.append(self.engine_logs_group)

        self.mod_logs_group = LogDirectoriesGroup(
            title=translate("ui.game_config.logs.mod_title"),
            description=translate("ui.game_config.logs.mod_desc"),
            get_plugin=lambda: self._plugin,
            get_deployment_root=lambda: self._draft_deployment_root,
            get_parent_window=self._parent_window,
            dialog_title=translate("ui.game_config.logs.mod_dialog"),
            placeholder_text=translate("ui.game_config.logs.mod_placeholder"),
            empty_title=translate("ui.game_config.logs.mod_empty_title"),
            empty_subtitle=translate("ui.game_config.logs.mod_empty_subtitle"),
            on_changed=self._on_template_derived_field_changed,
        )
        content.append(self.mod_logs_group)

        # Plugin Identity & Executables
        identity_group = make_plain_preferences_group(
            title=translate("ui.game_config.advanced.identity_title"),
            description=translate("ui.game_config.advanced.identity_desc"),
        )
        content.append(identity_group)

        self.steam_id_row = Adw.EntryRow(
            title=translate("ui.game_config.advanced.steam_appid_title"),
        )
        self._connect_signal(self.steam_id_row, "notify::text", self._on_steam_id_changed)
        identity_group.add(self.steam_id_row)

        self.nexus_domain_row = Adw.EntryRow(
            title=translate("ui.game_config.advanced.nexus_domain_title"),
        )
        self._connect_signal(self.nexus_domain_row, "notify::text", self._on_nexus_domain_changed)
        identity_group.add(self.nexus_domain_row)

        self.thunderstore_row = Adw.EntryRow(
            title=translate("ui.game_config.advanced.thunderstore_title"),
        )
        self._connect_signal(
            self.thunderstore_row, "notify::text", lambda *_: self._on_field_changed()
        )
        identity_group.add(self.thunderstore_row)

        self.exe_names_row = Adw.EntryRow(
            title=translate("ui.game_config.advanced.executables_title"),
        )
        self._connect_signal(self.exe_names_row, "notify::text", self._on_exe_names_changed)
        identity_group.add(self.exe_names_row)

        # Read-only YAML Plugin Capabilities Summary
        self.capabilities_group = make_plain_preferences_group(
            title=translate("ui.game_config.advanced.capabilities_title"),
            description=translate("ui.game_config.advanced.capabilities_desc"),
        )
        cap_actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        cap_actions.set_valign(Gtk.Align.CENTER)

        docs_tip = translate("ui.game_config.advanced.schema_docs_tooltip")
        schema_docs_btn = icons.create_symbolic_button(
            icons.DOCUMENTATION,
            tooltip_text=docs_tip,
            accessible_label=translate("ui.game_config.advanced.schema_docs_btn"),
        )
        schema_docs_btn.set_valign(Gtk.Align.CENTER)
        self._connect_signal(schema_docs_btn, "clicked", lambda _b: self._on_open_schema_docs())
        cap_actions.append(schema_docs_btn)

        view_yaml_btn = Gtk.Button(
            child=icons.create_symbolic_button_content(
                icons.SHOW,
                translate("ui.game_config.advanced.view_yaml_btn"),
            )
        )
        view_yaml_btn.add_css_class("flat")
        view_yaml_btn.set_valign(Gtk.Align.CENTER)
        view_yaml_btn.set_tooltip_text(translate("ui.game_config.advanced.view_yaml_tooltip"))
        self._connect_signal(view_yaml_btn, "clicked", lambda _b: self._on_view_effective_yaml())
        cap_actions.append(view_yaml_btn)

        self.open_yaml_btn = Gtk.Button(
            child=icons.create_symbolic_button_content(
                icons.EDIT_CONFIG_FILE,
                translate("ui.game_config.advanced.open_yaml_btn"),
            )
        )
        self.open_yaml_btn.add_css_class("flat")
        self.open_yaml_btn.set_valign(Gtk.Align.CENTER)
        self._connect_signal(self.open_yaml_btn, "clicked", lambda _b: self._on_open_yaml())
        cap_actions.append(self.open_yaml_btn)

        self.capabilities_group.set_header_suffix(cap_actions)
        content.append(self.capabilities_group)

        page = self.view_stack.add_titled_with_icon(
            scrolled,
            "advanced",
            translate("ui.game_config.tabs.advanced"),
            icons.SETTINGS_FILE,
        )
        page.set_name("advanced")

    # ── Setup & State Population ─────────────────────────────────────────────

    def _set_save_button_mode(self, *, creating: bool) -> None:
        label = (
            translate("ui.preferences.dialogs.custom_game.save_button")
            if creating
            else translate("ui.game_config.save_button")
        )
        self.save_btn.set_child(icons.create_symbolic_button_content(icons.SAVE, label))

    def _update_save_button_sensitivity(self) -> None:
        if self._saving or self._reevaluating:
            self.save_btn.set_sensitive(False)
            return
        if self._creating:
            can_save = (
                not self._detecting_folder
                and self._draft_deployment_root is not None
                and bool(self.display_name_row.get_text().strip())
                and bool(self.domain_slug_row.get_text().strip())
            )
            self.save_btn.set_sensitive(can_save)
            return
        self.save_btn.set_sensitive(True)

    def _apply_plugin_rules_and_capabilities(self, plugin: BaseGamePlugin) -> None:
        """Populate Deployment, Logs, and Capabilities tabs from a plugin definition."""
        self._working_rules = [
            {
                "pattern": rule.pattern,
                "strategy": rule.strategy,
                "fallback": rule.fallback,
                "target_root": rule.target_root or "game_root",
            }
            for rule in plugin.deployment_rules
            if rule.strategy.lower() != "ignore"
        ]
        self._working_skips = [
            rule.pattern for rule in plugin.deployment_rules if rule.strategy.lower() == "ignore"
        ]
        self._working_transforms = [deepcopy(rule) for rule in plugin.archive_transforms]
        self._bundled_transforms = []
        self._working_folders = list(plugin.allowed_custom_folders)

        self.deployment_rules_group.set_rules(self._working_rules, plugin.target_roots)
        self.archive_transforms_group.set_rules(
            self._working_transforms,
            self._bundled_transforms,
            is_bundled_game=False,
        )
        self.skip_patterns_group.set_items(self._working_skips)
        self.custom_folders_group.set_items(self._working_folders)

        self._working_game_logs = list(plugin.game_log_dirs)
        self._working_mod_logs = list(plugin.mod_log_dirs)
        self.engine_logs_group.set_dirs(self._working_game_logs)
        self.mod_logs_group.set_dirs(self._working_mod_logs)
        self._populate_capabilities_summary(plugin)

    def setup_new_game(
        self,
        *,
        initial_path: Path | None = None,
        initial_name: str | None = None,
        initial_domain: str | None = None,
        initial_tab: str = "general",
        on_created_cb: Callable[[BaseGamePlugin], None] | None = None,
    ) -> None:
        """Open the tabbed editor in create mode for a new custom game configuration."""
        self.invalidate()
        self._setting_up = True
        self._active_save_op_id = None
        self._saving = False
        self._creating = True
        self._on_created_cb = on_created_cb
        self._create_name_edited = bool(initial_name)
        self._create_domain_edited = bool(initial_domain)
        self._create_nexus_edited = bool(initial_domain)
        self._create_steam_edited = False
        self._create_exe_edited = False
        self._create_template_edited = False
        self._create_rules_edited = False
        self._create_template_slug = "game"
        self._detecting_folder = False

        base_plugin = BaseGamePlugin.generic()
        base_plugin.deployment_root = None
        base_plugin.staging_root = None
        base_plugin.display_name = (initial_name or "").strip()
        suggested = (
            initial_domain.strip().lower()
            if initial_domain
            else standardize_nexus_domain(base_plugin.display_name)
        )
        base_plugin.domain_name = suggested
        base_plugin.game_id = base_plugin.display_name or suggested
        base_plugin.domains = {"nexus": suggested or None, "thunderstore": None}

        self._plugin = base_plugin
        self._draft_deployment_root = None
        self._draft_staging_root = None
        self._pending_local_cover = None
        self._custom_cover_cleared = False
        self._draft_icon_path = None
        self._is_bundled = False
        self._has_user_overrides = False
        self._overlay_error = None
        self._active_reeval_op_id = None
        self._reevaluating = False

        self.banner.set_revealed(False)
        self.new_game_group.set_visible(True)
        self.more_btn.set_visible(False)
        self.open_yaml_btn.set_sensitive(False)
        self._set_save_button_mode(creating=True)
        self.archive_transforms_group.reeval_btn.set_sensitive(False)
        self.set_sensitive(True)
        self.view_stack.set_visible_child_name(initial_tab)

        self.template_row.set_selected(0)
        self.display_name_row.set_text(base_plugin.display_name)
        self.domain_slug_row.set_text(suggested)

        self._refresh_directory_rows()
        self.launch_method_row.set_selected(0)
        self._effective_targets = []
        self.launch_target_row.set_model(
            Gtk.StringList.new([translate("ui.game_config.general.launch_target_auto")])
        )
        self.launch_target_row.set_selected(0)

        self.exe_names_row.set_text("")
        self._sync_preferred_exe_options(preferred=None)
        self._update_preferred_exe_visibility()

        self.steam_id_row.set_text("")
        self.nexus_domain_row.set_text(suggested)
        self.thunderstore_row.set_text("")

        self.cover_url_row.set_text("")
        self.cover_source_row.set_selected(0)
        self._refresh_cover_rows()
        self._set_cover_preview_texture(None)
        self._refresh_icon_row()

        self._apply_plugin_rules_and_capabilities(base_plugin)
        self._initial_snapshot = self._snapshot()
        self._setting_up = False
        self._update_header_title()
        self._update_save_button_sensitivity()
        self._rebuild_overflow_menu()

        if initial_path is not None:
            self._detect_folder_for_new_game(initial_path, is_initial=True)

    def _detect_folder_for_new_game(self, path: Path, *, is_initial: bool = False) -> None:
        if not self._creating or self._disposed:
            return
        self._detect_generation += 1
        detect_gen = self._detect_generation
        generation = self._generation
        tpl_gen = self._template_generation
        self._detecting_folder = True
        self._draft_deployment_root = None
        self.deployment_dir_row.set_subtitle(
            translate("ui.preferences.dialogs.custom_game.game_dir_checking")
        )
        self.open_dep_dir_btn.set_sensitive(False)
        self._update_save_button_sensitivity()

        user_template_edited = self._create_template_edited
        current_tpl_idx = self.template_row.get_selected()
        current_template = (
            STARTER_TYPES[current_tpl_idx]
            if 0 <= current_tpl_idx < len(STARTER_TYPES)
            else "generic"
        )
        entered_domain = self.domain_slug_row.get_text().strip().lower()

        def _task() -> tuple[BaseGamePlugin, str, BaseGamePlugin | None, Path | None, str] | None:
            if not path.is_dir():
                return None
            detected = detect_game_plugin_data(path)
            suggested_tpl = suggest_starter_template(path)
            is_bundled_preset = (
                detected.domain_name != "generic"
                and plugin_registry.overlay_loader.find_bundled_game_yaml(
                    detected.domain_name, canonical_only=True
                )
                is not None
            )
            chosen_tpl = current_template if user_template_edited else suggested_tpl
            slug = (
                entered_domain
                if valid_domain(entered_domain)
                else (detected.domain_name if valid_domain(detected.domain_name) else "game")
            )
            starter_plugin: BaseGamePlugin | None = None
            if not (is_bundled_preset and not user_template_edited):
                starter_plugin = build_starter_plugin(
                    domain=slug,
                    template=chosen_tpl,
                    display_name=detected.display_name or slug,
                    deployment_root=path,
                )
            local_cover = (
                find_steam_app_artwork(detected.steam_app_id, prefer_high_resolution=True)
                if detected.steam_app_id
                else None
            )
            return (detected, suggested_tpl, starter_plugin, local_cover, slug)

        def _done(
            result: tuple[BaseGamePlugin, str, BaseGamePlugin | None, Path | None, str] | None,
        ) -> None:
            if (
                self._disposed
                or not self._creating
                or generation != self._generation
                or detect_gen != self._detect_generation
            ):
                return
            self._detecting_folder = False
            if result is None:
                self._draft_deployment_root = None
                self.deployment_dir_row.set_subtitle(
                    translate("ui.preferences.dialogs.custom_game.game_dir_unavailable")
                )
                self.open_dep_dir_btn.set_sensitive(False)
                self._update_save_button_sensitivity()
                return

            detected, suggested_tpl, starter_plugin, local_cover, used_slug = result
            template_changed_in_flight = tpl_gen != self._template_generation or (
                not user_template_edited and self._create_template_edited
            )
            self._draft_deployment_root = path
            was_setting = self._setting_up
            self._setting_up = True
            try:
                if not self._create_template_edited and suggested_tpl in STARTER_TYPES:
                    self.template_row.set_selected(STARTER_TYPES.index(suggested_tpl))
                if not self._create_name_edited:
                    self.display_name_row.set_text(detected.display_name)
                    if not self._create_domain_edited:
                        self.domain_slug_row.set_text(detected.domain_name)
                    if not self._create_nexus_edited:
                        self.nexus_domain_row.set_text(detected.domain_name)
                elif not self._create_domain_edited and not self.domain_slug_row.get_text().strip():
                    self.domain_slug_row.set_text(detected.domain_name)
                    if not self._create_nexus_edited:
                        self.nexus_domain_row.set_text(detected.domain_name)
                if not self._create_steam_edited:
                    self.steam_id_row.set_text(str(detected.steam_app_id or ""))
                if not self._create_exe_edited:
                    self.exe_names_row.set_text(", ".join(detected.exe_names))
                    self._sync_preferred_exe_options(preferred=detected.preferred_exe)
                    self._update_preferred_exe_visibility()

                if not template_changed_in_flight:
                    rules_source = starter_plugin if starter_plugin is not None else detected
                    self._create_template_slug = used_slug
                    if self._plugin is not None:
                        self._plugin = replace(
                            self._plugin,
                            domain_name=self.domain_slug_row.get_text().strip().lower()
                            or detected.domain_name,
                            steam_app_id=self.steam_id_row.get_text().strip() or None,
                            exe_names=self._parsed_exe_names(),
                            target_roots=dict(rules_source.target_roots),
                            deploy_order=deepcopy(rules_source.deploy_order),
                            proxy_overrides=list(rules_source.proxy_overrides),
                            framework_onboarding=deepcopy(rules_source.framework_onboarding),
                            deployment_rules=list(rules_source.deployment_rules),
                            archive_transforms=[
                                deepcopy(r) for r in rules_source.archive_transforms
                            ],
                            allowed_custom_folders=list(rules_source.allowed_custom_folders),
                            game_log_dirs=list(rules_source.game_log_dirs),
                            mod_log_dirs=list(rules_source.mod_log_dirs),
                        )
                    self._apply_plugin_rules_and_capabilities(rules_source)
                elif self._plugin is not None:
                    self._plugin = replace(
                        self._plugin,
                        domain_name=self.domain_slug_row.get_text().strip().lower()
                        or detected.domain_name,
                        steam_app_id=self.steam_id_row.get_text().strip() or None,
                        exe_names=self._parsed_exe_names(),
                    )
                self._refresh_directory_rows()
                self._refresh_icon_row()
                if self.cover_source_row.get_selected() == 0:
                    if not self._create_steam_edited:
                        if local_cover is not None:
                            self._load_local_cover_preview(local_cover)
                        else:
                            self._set_cover_preview_texture(None)
                    else:
                        steam_id = self.steam_id_row.get_text().strip() or None
                        self._preview_local_steam_cover(steam_id)
                self.engine_logs_group.refresh_resolutions()
                self.mod_logs_group.refresh_resolutions()
                if is_initial and not template_changed_in_flight:
                    self._initial_snapshot = self._snapshot()
            finally:
                self._setting_up = was_setting
            self._update_header_title()
            self._update_save_button_sensitivity()

        def _error(err: Exception) -> None:
            if (
                self._disposed
                or not self._creating
                or generation != self._generation
                or detect_gen != self._detect_generation
            ):
                return
            logger.debug("Folder detection failed for %s: %s", path, err)
            self._detecting_folder = False
            self._draft_deployment_root = None
            self.deployment_dir_row.set_subtitle(
                translate("ui.preferences.dialogs.custom_game.game_dir_unavailable")
            )
            self.open_dep_dir_btn.set_sensitive(False)
            self._update_save_button_sensitivity()

        run_in_background(_task, _done, _error)

    def _apply_starter_template_async(self, template_id: str, *, slug: str) -> None:
        display_name = self.display_name_row.get_text().strip() or slug
        dep_root = self._draft_deployment_root

        self._template_generation += 1
        tpl_gen = self._template_generation
        generation = self._generation

        def _task() -> BaseGamePlugin:
            return build_starter_plugin(
                domain=slug,
                template=template_id,
                display_name=display_name,
                deployment_root=dep_root,
            )

        def _done(starter_plugin: BaseGamePlugin) -> None:
            if (
                self._disposed
                or not self._creating
                or generation != self._generation
                or tpl_gen != self._template_generation
            ):
                return
            was_setting = self._setting_up
            self._setting_up = True
            try:
                self._create_template_slug = slug
                if self._plugin is not None:
                    self._plugin = replace(
                        self._plugin,
                        target_roots=dict(starter_plugin.target_roots),
                        deploy_order=deepcopy(starter_plugin.deploy_order),
                        proxy_overrides=list(starter_plugin.proxy_overrides),
                        framework_onboarding=deepcopy(starter_plugin.framework_onboarding),
                        deployment_rules=list(starter_plugin.deployment_rules),
                        archive_transforms=[deepcopy(r) for r in starter_plugin.archive_transforms],
                        allowed_custom_folders=list(starter_plugin.allowed_custom_folders),
                        game_log_dirs=list(starter_plugin.game_log_dirs),
                        mod_log_dirs=list(starter_plugin.mod_log_dirs),
                    )
                self._apply_plugin_rules_and_capabilities(starter_plugin)
            finally:
                self._setting_up = was_setting
            self._on_field_changed()

        def _error(err: Exception) -> None:
            logger.warning("Failed loading starter template %s: %s", template_id, err)

        run_in_background(_task, _done, _error)

    def _on_template_selected(self, _row: Adw.ComboRow, _pspec: Any) -> None:
        if self._setting_up or not self._creating:
            return
        self._create_template_edited = True
        self._create_rules_edited = False
        idx = self.template_row.get_selected()
        template_id = STARTER_TYPES[idx] if 0 <= idx < len(STARTER_TYPES) else "generic"
        raw_domain = self.domain_slug_row.get_text().strip().lower()
        slug = raw_domain if valid_domain(raw_domain) else "game"
        self._apply_starter_template_async(template_id, slug=slug)

    def _refresh_template_domain_substitution(self) -> None:
        if not self._creating or self._create_rules_edited:
            return
        idx = self.template_row.get_selected()
        template_id = STARTER_TYPES[idx] if 0 <= idx < len(STARTER_TYPES) else "generic"
        if template_id == "generic":
            return
        raw_domain = self.domain_slug_row.get_text().strip().lower()
        if valid_domain(raw_domain) and raw_domain != self._create_template_slug:
            self._apply_starter_template_async(template_id, slug=raw_domain)

    def _on_create_name_changed(self, entry: Adw.EntryRow, _pspec: Any) -> None:
        if self._setting_up or not self._creating:
            return
        self._create_name_edited = True
        if not self._create_domain_edited:
            suggested = standardize_nexus_domain(entry.get_text())
            self._suggesting_domain = True
            try:
                self.domain_slug_row.set_text(suggested)
            finally:
                self._suggesting_domain = False
            if not self._create_nexus_edited:
                self._syncing_nexus = True
                try:
                    self.nexus_domain_row.set_text(suggested)
                finally:
                    self._syncing_nexus = False
            self._refresh_template_domain_substitution()
        self._update_save_button_sensitivity()
        self._on_field_changed()

    def _on_create_domain_changed(self, entry: Adw.EntryRow, _pspec: Any) -> None:
        if self._setting_up or not self._creating:
            return
        if not self._suggesting_domain:
            self._create_domain_edited = True
        if not self._create_nexus_edited:
            self._syncing_nexus = True
            try:
                self.nexus_domain_row.set_text(entry.get_text().strip().lower())
            finally:
                self._syncing_nexus = False
        self._refresh_template_domain_substitution()
        self._update_save_button_sensitivity()
        self._on_field_changed()

    def _on_steam_id_changed(self, *_args: Any) -> None:
        if self._setting_up:
            return
        if self._creating:
            self._create_steam_edited = True
            self._refresh_icon_row()
            if self.cover_source_row.get_selected() == 0:
                self._preview_local_steam_cover(self.steam_id_row.get_text().strip() or None)
        self._on_field_changed()

    def _on_nexus_domain_changed(self, *_args: Any) -> None:
        if self._setting_up:
            return
        if self._creating and not self._syncing_nexus:
            self._create_nexus_edited = True
        self._on_field_changed()

    def setup_game(self, plugin: BaseGamePlugin, *, initial_tab: str = "general") -> None:
        """Load a game plugin into the tabbed editor."""
        self.invalidate()
        self._setting_up = True
        self._active_save_op_id = None
        self._saving = False
        self._creating = False
        self._on_created_cb = None
        self._detecting_folder = False
        self._plugin = replace(plugin)
        self._draft_deployment_root = plugin.deployment_root
        self._draft_staging_root = plugin.staging_root
        self._pending_local_cover = None
        self._custom_cover_cleared = False
        self._draft_icon_path = plugin.custom_icon_path
        self._is_bundled = False
        self._has_user_overrides = False
        self._overlay_error = None
        self._active_reeval_op_id = None
        self._reevaluating = False

        self.banner.set_revealed(False)
        self.new_game_group.set_visible(False)
        self.more_btn.set_visible(True)
        self.open_yaml_btn.set_sensitive(True)
        self._set_save_button_mode(creating=False)
        self.save_btn.set_sensitive(True)
        self.archive_transforms_group.reeval_btn.set_sensitive(True)
        self.set_sensitive(True)
        self.view_stack.set_visible_child_name(initial_tab)

        # Directories
        self._refresh_directory_rows()

        # Launch controls
        lm = (plugin.launch_method or "steam").lower()
        lm_idx = _LAUNCH_METHODS.index(lm) if lm in _LAUNCH_METHODS else 0
        self.launch_method_row.set_selected(lm_idx)

        self._effective_targets = plugin.get_effective_launch_targets()
        target_options = [translate("ui.game_config.general.launch_target_auto")] + [
            t.name for t in self._effective_targets
        ]
        self.launch_target_row.set_model(Gtk.StringList.new(target_options))
        sel_target_idx = 0
        if plugin.active_launch_target:
            for idx, target in enumerate(self._effective_targets):
                if target.id == plugin.active_launch_target:
                    sel_target_idx = idx + 1
                    break
        self.launch_target_row.set_selected(sel_target_idx)

        # Executables & Preferred Exe
        exe_str = ", ".join(plugin.exe_names) if plugin.exe_names else ""
        self.exe_names_row.set_text(exe_str)
        self._sync_preferred_exe_options(preferred=plugin.preferred_exe)
        self._update_preferred_exe_visibility()

        # Identity
        self.steam_id_row.set_text(str(plugin.steam_app_id) if plugin.steam_app_id else "")
        self.nexus_domain_row.set_text(plugin.nexus_domain or "")
        self.thunderstore_row.set_text(plugin.thunderstore_community or "")

        # Artwork
        self.cover_url_row.set_text(plugin.cover_url or "")
        if plugin.custom_cover_path:
            init_source_idx = 2
        elif plugin.cover_url and not (
            plugin.steam_app_id and f"apps/{plugin.steam_app_id}" in plugin.cover_url
        ):
            init_source_idx = 1
        else:
            init_source_idx = 0
        self.cover_source_row.set_selected(init_source_idx)
        self._refresh_cover_rows()
        self._load_plugin_cover_preview(plugin)
        self._refresh_icon_row()

        # Deployment Rules, Skip Patterns, Custom Folders
        self._working_rules = [
            {
                "pattern": rule.pattern,
                "strategy": rule.strategy,
                "fallback": rule.fallback,
                "target_root": rule.target_root or "game_root",
            }
            for rule in plugin.deployment_rules
            if rule.strategy.lower() != "ignore"
        ]
        self._working_skips = [
            rule.pattern for rule in plugin.deployment_rules if rule.strategy.lower() == "ignore"
        ]
        self._working_transforms = [deepcopy(rule) for rule in plugin.archive_transforms]
        self._bundled_transforms = []
        self._working_folders = list(plugin.allowed_custom_folders)

        self.deployment_rules_group.set_rules(self._working_rules, plugin.target_roots)
        self.archive_transforms_group.set_rules(
            self._working_transforms,
            self._bundled_transforms,
            is_bundled_game=False,
        )
        self.skip_patterns_group.set_items(self._working_skips)
        self.custom_folders_group.set_items(self._working_folders)

        # Log Directories
        self._working_game_logs = list(plugin.game_log_dirs)
        self._working_mod_logs = list(plugin.mod_log_dirs)
        self.engine_logs_group.set_dirs(self._working_game_logs)
        self.mod_logs_group.set_dirs(self._working_mod_logs)

        # Capabilities Summary
        self._populate_capabilities_summary(plugin)

        self._initial_snapshot = self._snapshot()
        self._setting_up = False
        self._update_header_title()
        self._rebuild_overflow_menu()
        self._load_overlay_metadata_async(plugin.domain_name)

    def _load_overlay_metadata_async(self, domain_name: str) -> None:
        generation = self._generation

        def _task() -> tuple[bool, bool, list[ArchiveTransformRule], str | None, list[str]]:
            loader = plugin_registry.overlay_loader
            bundled = loader.load_bundled_raw(domain_name)
            overlay = loader.load_user_overlay_raw(domain_name)
            is_bundled = bundled is not None
            non_path_keys = (
                {k for k in overlay if k not in ("deployment_root", "staging_root")}
                if isinstance(overlay, dict)
                else set()
            )
            bundled_transforms: list[ArchiveTransformRule] = []
            if isinstance(bundled, dict):
                for item in bundled.get("archive_transforms", []):
                    if isinstance(item, dict) and item.get("id"):
                        bundled_transforms.append(ArchiveTransformRule.from_dict(item))
            raw_err = (
                loader.get_overlay_error(domain_name)
                if hasattr(loader, "get_overlay_error")
                else None
            )
            overlay_error = raw_err if isinstance(raw_err, str) else None
            raw_warns = (
                loader.get_overlay_validation_warnings(domain_name)
                if hasattr(loader, "get_overlay_validation_warnings")
                else []
            )
            overlay_warnings = (
                [str(w) for w in raw_warns] if isinstance(raw_warns, (list, tuple)) else []
            )
            return (
                is_bundled,
                bool(non_path_keys),
                bundled_transforms,
                overlay_error,
                overlay_warnings,
            )

        view_ref = weakref.ref(self)

        def _done(
            res: tuple[bool, bool, list[ArchiveTransformRule], str | None, list[str]],
        ) -> None:
            view = view_ref()
            if view is None or view._disposed or generation != view._generation:
                return
            (
                view._is_bundled,
                view._has_user_overrides,
                bundled_transforms,
                overlay_error,
                overlay_warnings,
            ) = res
            view._bundled_transforms = bundled_transforms
            view._overlay_error = overlay_error
            view.archive_transforms_group.set_bundled_reference(
                view._bundled_transforms,
                is_bundled_game=view._is_bundled,
            )
            if overlay_error:
                view.banner.set_title(
                    translate("ui.game_config.advanced.overlay_corrupt_banner", error=overlay_error)
                )
                view.banner.set_revealed(True)
            elif overlay_warnings:
                view.banner.set_title(
                    translate(
                        "ui.game_config.advanced.overlay_warnings_banner",
                        count=len(overlay_warnings),
                        first=overlay_warnings[0],
                    )
                )
                view.banner.set_revealed(True)
            view._update_header_title()
            view._rebuild_overflow_menu()

        run_in_background(_task, _done, lambda _err: None)

    def _update_header_title(self) -> None:
        if self._plugin is None:
            self.title_widget.set_title("")
            self.title_widget.set_subtitle("")
            return
        if self._creating:
            typed_name = self.display_name_row.get_text().strip()
            typed_domain = self.domain_slug_row.get_text().strip().lower()
            self.title_widget.set_title(
                typed_name or translate("ui.preferences.dialogs.custom_game.window_title")
            )
            parts: list[str] = []
            if typed_domain:
                parts.append(typed_domain)
            parts.append(translate("ui.game_config.status_new"))
            if self.is_dirty():
                parts.append(translate("ui.game_config.status_unsaved"))
            self.title_widget.set_subtitle(" • ".join(parts))
            return
        self.title_widget.set_title(self._plugin.display_name)
        parts = [self._plugin.domain_name]
        if self._is_bundled:
            parts.append(
                translate("ui.game_config.status_bundled_customized")
                if self._has_user_overrides
                else translate("ui.game_config.status_bundled")
            )
        else:
            parts.append(translate("ui.game_config.status_custom"))
        if self.is_dirty():
            parts.append(translate("ui.game_config.status_unsaved"))
        self.title_widget.set_subtitle(" • ".join(parts))

    def _refresh_directory_rows(self) -> None:
        if self._draft_deployment_root:
            self.deployment_dir_row.set_subtitle(str(self._draft_deployment_root))
            self.open_dep_dir_btn.set_sensitive(True)
        else:
            self.deployment_dir_row.set_subtitle(translate("ui.game_config.general.not_configured"))
            self.open_dep_dir_btn.set_sensitive(False)

        if self._draft_staging_root:
            self.staging_dir_row.set_subtitle(str(self._draft_staging_root))
            self.open_staging_dir_btn.set_sensitive(True)
            self.reset_staging_dir_btn.set_sensitive(True)
        else:
            self.staging_dir_row.set_subtitle(
                translate("ui.game_config.general.staging_dir_default")
            )
            self.open_staging_dir_btn.set_sensitive(False)
            self.reset_staging_dir_btn.set_sensitive(False)

    def _parsed_exe_names(self) -> list[str]:
        return [x.strip() for x in self.exe_names_row.get_text().split(",") if x.strip()]

    def _sync_preferred_exe_options(self, *, preferred: str | None = None) -> None:
        exes = self._parsed_exe_names()
        if preferred is None:
            prev_idx = self.pref_exe_row.get_selected()
            prev_model = self.pref_exe_row.get_model()
            if prev_idx > 0 and isinstance(prev_model, Gtk.StringList):
                preferred = prev_model.get_string(prev_idx)
        options = [translate("ui.game_config.general.preferred_exe_auto")] + exes
        self.pref_exe_row.set_model(Gtk.StringList.new(options))
        sel_idx = exes.index(preferred) + 1 if preferred and preferred in exes else 0
        self.pref_exe_row.set_selected(sel_idx)

    def _update_preferred_exe_visibility(self) -> None:
        lm_idx = self.launch_method_row.get_selected()
        method = _LAUNCH_METHODS[lm_idx] if 0 <= lm_idx < len(_LAUNCH_METHODS) else "steam"
        selected_target = self.launch_target_row.get_selected()
        show = method != "steam" and selected_target == 0
        self.pref_exe_row.set_visible(show)

    def _refresh_cover_rows(self) -> None:
        sel = self.cover_source_row.get_selected()
        self.cover_url_row.set_visible(sel == 1)
        self.cover_limit_row.set_visible(sel == 1)
        self.custom_cover_row.set_visible(sel == 2)

        active_path: Path | None = None
        if self._pending_local_cover is not None:
            active_path = self._pending_local_cover
        elif (
            not self._custom_cover_cleared
            and self._plugin is not None
            and self._plugin.custom_cover_path
        ):
            active_path = Path(self._plugin.custom_cover_path)

        if active_path is not None:
            self.custom_cover_row.set_subtitle(
                translate("ui.game_config.general.active_cover", name=active_path.name)
            )
            self.reset_cover_btn.set_sensitive(True)
        else:
            self.custom_cover_row.set_subtitle(translate("ui.game_config.general.no_file_selected"))
            self.reset_cover_btn.set_sensitive(False)

    def _set_cover_preview_texture(self, tex: Gdk.Texture | None) -> None:
        child = self.cover_preview_box.get_first_child()
        while child is not None:
            self.cover_preview_box.remove(child)
            child = self.cover_preview_box.get_first_child()
        if tex is not None:
            self.cover_preview_box.remove_css_class("card")
            pic = _FixedCoverPicture(
                COVER_PREVIEW_WIDTH,
                COVER_PREVIEW_HEIGHT,
                radius=COVER_PREVIEW_RADIUS,
            )
            pic.set_paintable(tex)
            pic.set_can_shrink(True)
            pic.set_hexpand(True)
            pic.set_vexpand(True)
            pic.set_content_fit(Gtk.ContentFit.COVER)
            self.cover_preview_box.append(pic)
        else:
            self.cover_preview_box.add_css_class("card")
            self.cover_preview_box.append(_build_cover_placeholder())

    def _refresh_icon_row(self) -> None:
        if self._plugin is None:
            return
        path = self._draft_icon_path
        subtitle = (
            translate("ui.game_config.general.active_cover", name=Path(path).name)
            if path
            else translate("ui.game_config.general.game_icon_automatic")
        )
        self.game_icon_row.set_subtitle(subtitle)
        self.reset_icon_btn.set_sensitive(bool(path))
        self._game_icon.load(
            replace(
                self._plugin,
                custom_icon_path=path,
                deployment_root=self._draft_deployment_root,
                steam_app_id=self.steam_id_row.get_text().strip() or None,
            )
        )

    def _load_plugin_cover_preview(
        self,
        plugin: BaseGamePlugin,
        on_loaded: Callable[[Gdk.Texture | None], None] | None = None,
    ) -> None:
        self._cover_generation += 1
        ticket = self._cover_generation
        view_ref = weakref.ref(self)

        def _loaded(tex: Gdk.Texture | None) -> None:
            view = view_ref()
            if view is None or view._disposed or ticket != view._cover_generation:
                return
            view._set_cover_preview_texture(tex)
            if on_loaded is not None:
                on_loaded(tex)

        texture_cache.load_game_cover_async(
            plugin,
            _loaded,
            COVER_PREVIEW_WIDTH,
            COVER_PREVIEW_HEIGHT,
            "cover",
        )

    def _preview_local_steam_cover(self, steam_app_id: str | None) -> None:
        """Preview local Steam librarycache artwork without touching disk caches or network."""
        self._cover_generation += 1
        ticket = self._cover_generation
        if not steam_app_id:
            self._set_cover_preview_texture(None)
            return

        def _read_local() -> bytes | None:
            local = find_steam_app_artwork(steam_app_id, prefer_high_resolution=True)
            if local is not None and local.is_file():
                return local.read_bytes()
            return None

        def _loaded(data: bytes | None) -> None:
            if self._disposed or ticket != self._cover_generation:
                return
            if not data:
                self._set_cover_preview_texture(None)
                return
            try:
                tex = Gdk.Texture.new_from_bytes(GLib.Bytes.new(data))
                self._set_cover_preview_texture(tex)
            except Exception as err:
                logger.debug("Could not decode local Steam cover preview: %s", err)
                self._set_cover_preview_texture(None)

        run_in_background(_read_local, _loaded, lambda _err: _loaded(None))

    def _load_local_cover_preview(self, path: Path) -> None:
        self._cover_generation += 1
        ticket = self._cover_generation

        def _read_bytes() -> bytes:
            return path.read_bytes()

        def _loaded(data: bytes) -> None:
            if self._disposed or ticket != self._cover_generation:
                return
            try:
                tex = Gdk.Texture.new_from_bytes(GLib.Bytes.new(data))
                self._set_cover_preview_texture(tex)
            except Exception as err:
                logger.debug("Could not preview selected local cover %s: %s", path, err)

        run_in_background(_read_bytes, _loaded, lambda _err: None)

    def _populate_capabilities_summary(self, plugin: BaseGamePlugin) -> None:
        self._disconnect_capability_handlers()
        for row in self._capability_rows:
            self.capabilities_group.remove(row)
        self._capability_rows.clear()

        def _add_row(title: str, subtitle: str) -> None:
            row = make_plain_action_row(title=title, subtitle=subtitle)
            row.set_subtitle_lines(2)
            self.capabilities_group.add(row)
            self._capability_rows.append(row)

        if plugin.target_roots:
            roots_desc = ", ".join(
                f"{cfg.label} ({rid})" if cfg.label and cfg.label != rid else rid
                for rid, cfg in plugin.target_roots.items()
            )
            _add_row(translate("ui.game_config.advanced.cap_target_roots"), roots_desc)

        if plugin.deploy_order and plugin.deploy_order.enabled:
            order_desc = f"{plugin.deploy_order.strategy} ({plugin.deploy_order.rule})"
            _add_row(translate("ui.game_config.advanced.cap_deploy_order"), order_desc)

        if plugin.proxy_overrides:
            proxy_desc = ", ".join(f"{p.name} ({p.target_dll})" for p in plugin.proxy_overrides)
            _add_row(translate("ui.game_config.advanced.cap_proxy_overrides"), proxy_desc)

        if plugin.archive_transforms:
            count_text = translate_plural(
                "ui.game_config.advanced.cap_archive_transforms_count",
                len(plugin.archive_transforms),
            )
            hint_text = translate("ui.game_config.advanced.cap_archive_transforms_hint")
            trans_row = make_plain_action_row(
                title=translate("ui.game_config.advanced.cap_archive_transforms"),
                subtitle=f"{count_text} • {hint_text}",
            )
            trans_row.set_subtitle_lines(2)
            trans_row.set_activatable(True)
            trans_row.add_suffix(icons.create_symbolic_icon(icons.CHEVRON_RIGHT, ["dim-label"]))
            self._capability_handlers.append(
                (
                    trans_row,
                    trans_row.connect(
                        "activated", lambda _r: self.view_stack.set_visible_child_name("deployment")
                    ),
                )
            )
            self.capabilities_group.add(trans_row)
            self._capability_rows.append(trans_row)

        if not self._capability_rows:
            _add_row(
                translate("ui.game_config.advanced.cap_none_title"),
                translate("ui.game_config.advanced.cap_none_subtitle"),
            )

    # ── Change Tracking & Dirty State ────────────────────────────────────────

    def _snapshot(self) -> tuple[Any, ...]:
        lm_idx = self.launch_method_row.get_selected()
        launch_method = _LAUNCH_METHODS[lm_idx] if 0 <= lm_idx < len(_LAUNCH_METHODS) else "steam"

        lt_idx = self.launch_target_row.get_selected()
        active_target = (
            self._effective_targets[lt_idx - 1].id
            if lt_idx > 0 and (lt_idx - 1) < len(self._effective_targets)
            else None
        )

        exes = self._parsed_exe_names()
        pe_idx = self.pref_exe_row.get_selected()
        pref_exe = exes[pe_idx - 1] if pe_idx > 0 and (pe_idx - 1) < len(exes) else None

        cs_idx = self.cover_source_row.get_selected()
        cover_source = _COVER_SOURCES[cs_idx] if 0 <= cs_idx < len(_COVER_SOURCES) else "default"

        return (
            self.display_name_row.get_text().strip() if self._creating else None,
            self.domain_slug_row.get_text().strip().lower() if self._creating else None,
            self.template_row.get_selected() if self._creating else None,
            str(self._draft_deployment_root) if self._draft_deployment_root else None,
            str(self._draft_staging_root) if self._draft_staging_root else None,
            launch_method,
            active_target,
            pref_exe,
            cover_source,
            self.cover_url_row.get_text().strip() if cover_source == "url" else None,
            str(self._pending_local_cover) if self._pending_local_cover else None,
            self._custom_cover_cleared,
            self._draft_icon_path,
            self.steam_id_row.get_text().strip() or None,
            self.nexus_domain_row.get_text().strip() or None,
            self.thunderstore_row.get_text().strip() or None,
            tuple(exes),
            tuple(
                (
                    str(r.get("pattern") or ""),
                    str(r.get("strategy") or "symlink"),
                    r.get("fallback"),
                    str(r.get("target_root") or "game_root"),
                )
                for r in self._working_rules
            ),
            tuple(
                (
                    r.id,
                    r.name,
                    r.description,
                    r.unwrap_single_folder,
                    r.enabled,
                    tuple(r.when.has_any),
                    tuple(r.when.missing_all),
                    tuple((m.match, m.to, tuple(m.exclude)) for m in r.route),
                )
                for r in self._working_transforms
            ),
            tuple(self._working_skips),
            tuple(self._working_folders),
            tuple(self._working_game_logs),
            tuple(self._working_mod_logs),
        )

    def is_dirty(self) -> bool:
        """Return True if the draft differs from the last loaded or saved state."""
        return (
            not self._setting_up
            and self._plugin is not None
            and self._snapshot() != self._initial_snapshot
        )

    def _on_template_derived_field_changed(self) -> None:
        if self._setting_up:
            return
        if self._creating:
            self._create_rules_edited = True
        self._on_field_changed()

    def _effective_display_name(self) -> str:
        if self._creating:
            typed = self.display_name_row.get_text().strip()
            return typed or translate("ui.preferences.dialogs.custom_game.window_title")
        if self._plugin is not None and self._plugin.display_name:
            return self._plugin.display_name
        return translate("ui.preferences.dialogs.custom_game.window_title")

    def _on_field_changed(self) -> None:
        if self._setting_up:
            return
        if not self._overlay_error:
            self.banner.set_revealed(False)
        self._update_header_title()

    def _on_launch_controls_changed(self, *_args: Any) -> None:
        if self._setting_up:
            return
        self._update_preferred_exe_visibility()
        self._on_field_changed()

    def _on_exe_names_changed(self, *_args: Any) -> None:
        if self._setting_up:
            return
        if self._creating:
            self._create_exe_edited = True
        was_setting = self._setting_up
        self._setting_up = True
        try:
            self._sync_preferred_exe_options()
        finally:
            self._setting_up = was_setting
        self._on_field_changed()

    def _on_cover_source_changed(self, *_args: Any) -> None:
        if self._setting_up:
            return
        self._refresh_cover_rows()
        if self._creating and self.cover_source_row.get_selected() == 0:
            self._preview_local_steam_cover(self.steam_id_row.get_text().strip() or None)
        self._on_field_changed()

    # ── Pickers ──────────────────────────────────────────────────────────────

    def _new_chooser_cancellable(self) -> Gio.Cancellable:
        if self._chooser_cancel is not None:
            self._chooser_cancel.cancel()
        self._chooser_cancel = Gio.Cancellable()
        return self._chooser_cancel

    def _on_pick_deployment_dir(self) -> None:
        if self._plugin is None or self._saving:
            return
        generation = self._generation
        dlg = Gtk.FileDialog(
            title=(
                translate("ui.preferences.dialogs.custom_game.select_game_dir_dialog")
                if self._creating
                else translate(
                    "ui.game_config.general.select_deployment_dialog",
                    game=self._plugin.display_name,
                )
            )
        )
        if self._draft_deployment_root is not None:
            dlg.set_initial_folder(Gio.File.new_for_path(str(self._draft_deployment_root)))

        def _finish(source: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
            if self._disposed or generation != self._generation:
                return
            try:
                folder = source.select_folder_finish(res)
                if folder and (path := folder.get_path()):
                    if self._creating:
                        self._detect_folder_for_new_game(Path(path))
                    else:
                        self._draft_deployment_root = Path(path)
                        self._refresh_directory_rows()
                        self.engine_logs_group.refresh_resolutions()
                        self.mod_logs_group.refresh_resolutions()
                        self._on_field_changed()
            except GLib.Error as err:
                logger.debug("Deployment folder selection cancelled or failed: %s", err)

        dlg.select_folder(self._parent_window(), self._new_chooser_cancellable(), _finish)

    def _on_pick_staging_dir(self) -> None:
        if self._plugin is None or self._saving:
            return
        generation = self._generation
        dlg = Gtk.FileDialog(
            title=translate(
                "ui.game_config.general.select_staging_dialog",
                game=self._effective_display_name(),
            )
        )
        if self._draft_staging_root is not None:
            dlg.set_initial_folder(Gio.File.new_for_path(str(self._draft_staging_root)))

        def _finish(source: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
            if self._disposed or generation != self._generation:
                return
            try:
                folder = source.select_folder_finish(res)
                if folder and (path := folder.get_path()):
                    self._draft_staging_root = Path(path)
                    self._refresh_directory_rows()
                    self._on_field_changed()
            except GLib.Error as err:
                logger.debug("Staging folder selection cancelled or failed: %s", err)

        dlg.select_folder(self._parent_window(), self._new_chooser_cancellable(), _finish)

    def _on_clear_staging_dir(self) -> None:
        if self._saving:
            return
        self._draft_staging_root = None
        self._refresh_directory_rows()
        self._on_field_changed()

    def _on_pick_cover_file(self) -> None:
        if self._plugin is None or self._saving:
            return

        def _picked(path: Path) -> None:
            self._pending_local_cover = path
            self._custom_cover_cleared = False
            self._refresh_cover_rows()
            self._load_local_cover_preview(path)
            self._on_field_changed()

        self._choose_artwork_file(
            translate(
                "ui.game_config.general.select_cover_title", name=self._effective_display_name()
            ),
            _picked,
        )

    def _on_pick_icon_file(self, _button: Gtk.Button) -> None:
        if self._plugin is None or self._saving:
            return

        def _picked(path: Path) -> None:
            self._draft_icon_path = str(path)
            self._refresh_icon_row()
            self._on_field_changed()

        self._choose_artwork_file(
            translate(
                "ui.game_config.general.select_icon_title", name=self._effective_display_name()
            ),
            _picked,
        )

    def _on_reset_icon(self, _button: Gtk.Button) -> None:
        if self._saving:
            return
        self._draft_icon_path = None
        self._refresh_icon_row()
        self._on_field_changed()

    def _choose_artwork_file(self, title: str, on_selected: Callable[[Path], None]) -> None:
        generation = self._generation
        file_dlg = Gtk.FileDialog(title=title)
        img_filter = Gtk.FileFilter()
        img_filter.set_name(translate("ui.game_config.general.images_filter"))
        img_filter.add_mime_type("image/png")
        img_filter.add_mime_type("image/jpeg")
        img_filter.add_mime_type("image/webp")
        img_filter.add_pattern("*.png")
        img_filter.add_pattern("*.jpg")
        img_filter.add_pattern("*.jpeg")
        img_filter.add_pattern("*.webp")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(img_filter)
        file_dlg.set_filters(filters)
        file_dlg.set_default_filter(img_filter)

        def _finish(source: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
            if self._disposed or self._saving or generation != self._generation:
                return
            try:
                gfile = source.open_finish(res)
                if gfile and (path_str := gfile.get_path()):
                    on_selected(Path(path_str))
            except GLib.Error as err:
                logger.debug("Artwork selection cancelled or failed: %s", err)

        file_dlg.open(self._parent_window(), self._new_chooser_cancellable(), _finish)

    def _on_clear_local_cover(self) -> None:
        if self._saving:
            return
        self._pending_local_cover = None
        self._custom_cover_cleared = True
        self._refresh_cover_rows()
        self._set_cover_preview_texture(None)
        self._on_field_changed()

    # ── Saving & Navigation ──────────────────────────────────────────────────

    def _collect_plugin(self, previous: BaseGamePlugin) -> BaseGamePlugin:
        exes = self._parsed_exe_names()

        lm_idx = self.launch_method_row.get_selected()
        launch_method = _LAUNCH_METHODS[lm_idx] if 0 <= lm_idx < len(_LAUNCH_METHODS) else "steam"

        lt_idx = self.launch_target_row.get_selected()
        eff_targets = previous.get_effective_launch_targets()
        active_launch_target = (
            eff_targets[lt_idx - 1].id if lt_idx > 0 and (lt_idx - 1) < len(eff_targets) else None
        )

        pe_idx = self.pref_exe_row.get_selected()
        preferred_exe = exes[pe_idx - 1] if pe_idx > 0 and (pe_idx - 1) < len(exes) else None

        source_idx = self.cover_source_row.get_selected()
        cover_source = (
            _COVER_SOURCES[source_idx] if 0 <= source_idx < len(_COVER_SOURCES) else "default"
        )
        cover_url = self.cover_url_row.get_text().strip() or None if cover_source == "url" else None
        custom_cover_path: str | None
        if cover_source == "local":
            custom_cover_path = None if self._custom_cover_cleared else previous.custom_cover_path
        else:
            custom_cover_path = None

        rules: list[DeploymentRule] = []
        catch_all_skips: list[DeploymentRule] = []
        # Emit specific ignore/skip rules before deployment rules because rule matching is
        # first-match-wins, while keeping catch-all ignore rules (e.g. '**') at the end so they
        # do not shadow deployment rules.
        for skip_pat in self._working_skips:
            cleaned = skip_pat.strip()
            if not cleaned:
                continue
            rule = DeploymentRule(pattern=cleaned, strategy="ignore")
            if cleaned.replace("\\", "/").strip("/") in {"**", "**/*"}:
                catch_all_skips.append(rule)
            else:
                rules.append(rule)
        for item in self._working_rules:
            pat = str(item.get("pattern") or "").strip()
            if not pat:
                continue
            strat = str(item.get("strategy") or "symlink").strip().lower()
            fallback = item.get("fallback") if strat == "hardlink" else None
            target_root = str(item.get("target_root") or "game_root").strip() or "game_root"
            rules.append(
                DeploymentRule(
                    pattern=pat,
                    strategy=strat,
                    fallback=fallback,
                    target_root=target_root,
                )
            )
        rules.extend(catch_all_skips)

        deployment_changed = previous.deployment_root != self._draft_deployment_root
        dismissed_secondary = False if deployment_changed else previous.dismissed_secondary_staging
        domains = dict(previous.domains)
        domains["nexus"] = self.nexus_domain_row.get_text().strip() or None
        domains["thunderstore"] = self.thunderstore_row.get_text().strip() or None

        extra_identity: dict[str, Any] = {}
        if self._creating:
            name = self.display_name_row.get_text().strip()
            domain = self.domain_slug_row.get_text().strip().lower()
            extra_identity = {
                "display_name": name,
                "game_id": name,
                "domain_name": domain,
            }

        return replace(
            previous,
            **extra_identity,
            deployment_root=self._draft_deployment_root,
            staging_root=self._draft_staging_root,
            dismissed_secondary_staging=dismissed_secondary,
            exe_names=exes,
            launch_method=launch_method,
            active_launch_target=active_launch_target,
            preferred_exe=preferred_exe,
            steam_app_id=self.steam_id_row.get_text().strip() or None,
            domains=domains,
            cover_url=cover_url,
            custom_cover_path=custom_cover_path,
            custom_icon_path=self._draft_icon_path,
            deployment_rules=rules,
            archive_transforms=[deepcopy(r) for r in self._working_transforms],
            allowed_custom_folders=[x.strip() for x in self._working_folders if x.strip()],
            game_log_dirs=[x.strip() for x in self._working_game_logs if x.strip()],
            mod_log_dirs=[x.strip() for x in self._working_mod_logs if x.strip()],
        )

    def _has_active_game_mods(
        self, domain: str, deployment_root: Path | None, *, manager: Any = None
    ) -> bool:
        target_manager = self.manager if manager is None else manager
        try:
            db = getattr(target_manager, "db", None)
            if db is not None and hasattr(db, "get_local_file_candidates"):
                files = db.get_local_file_candidates(domain)
                if isinstance(files, list) and any(
                    isinstance(f, dict)
                    and f.get("status") in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL)
                    for f in files
                ):
                    return True
        except Exception as err:
            logger.warning("Could not query active mods for %s: %s", domain, err)
            return True
        try:
            game_staging = config.get_game_staging_dir(domain, create=False)
            return has_active_deployments(game_staging, deployment_root)
        except Exception as err:
            logger.warning("Could not inspect staging manifests for %s: %s", domain, err)
            return True

    def _on_save(self, *, close_after: bool = False) -> None:
        if self._saving or self._reevaluating or self._plugin is None:
            return
        was_creating = self._creating
        if was_creating:
            name = self.display_name_row.get_text().strip()
            domain = self.domain_slug_row.get_text().strip().lower()
            if self._draft_deployment_root is None or not name or not domain:
                return
            if not valid_domain(domain):
                message = translate("ui.game_config.validation.invalid_domain")
                self.banner.set_title(message)
                self.banner.set_revealed(True)
                self._show_toast(message)
                return
            previous = self._plugin
        else:
            previous = plugin_registry.find_plugin(self._plugin.domain_name) or self._plugin
        updated = self._collect_plugin(previous)

        source_idx = self.cover_source_row.get_selected()
        cover_source = (
            _COVER_SOURCES[source_idx] if 0 <= source_idx < len(_COVER_SOURCES) else "default"
        )
        pending_local = self._pending_local_cover
        pending_icon = (
            Path(updated.custom_icon_path)
            if updated.custom_icon_path
            and updated.custom_icon_path != self._plugin.custom_icon_path
            else None
        )
        custom_cleared = self._custom_cover_cleared
        deployment_changed = previous.deployment_root != updated.deployment_root
        staging_changed = previous.staging_root != updated.staging_root
        cover_changed = (
            (
                previous.steam_app_id,
                previous.cover_url,
                previous.custom_cover_path,
            )
            != (
                updated.steam_app_id,
                updated.cover_url,
                updated.custom_cover_path,
            )
            or pending_local is not None
            or custom_cleared
        )

        generation = self._generation
        manager = self.manager
        save_op_id = self._start_save_op()
        self.save_btn.set_sensitive(False)
        self.banner.set_revealed(False)
        self._rebuild_overflow_menu()

        def _task() -> BaseGamePlugin:
            if was_creating and (
                updated.deployment_root is None or not updated.deployment_root.is_dir()
            ):
                raise ValueError(
                    translate("ui.preferences.dialogs.custom_game.game_dir_unavailable")
                )
            validate_game_paths(
                updated,
                app_config=config,
                other_plugins=plugin_registry.get_all_plugins(),
            )
            if not was_creating and (
                (deployment_changed and previous.deployment_root is not None) or staging_changed
            ):
                if self._has_active_game_mods(
                    updated.domain_name, previous.deployment_root, manager=manager
                ):
                    if deployment_changed and previous.deployment_root is not None:
                        raise ValueError(
                            translate(
                                "ui.game_config.validation.cannot_change_deployment_active_mods"
                            )
                        )
                    raise ValueError(
                        translate("ui.game_config.validation.cannot_change_staging_active_mods")
                    )
            if pending_icon is not None:
                if load_icon_image(pending_icon) is None:
                    raise InvalidGameIconError(f"Could not load game icon {pending_icon}")
                updated.custom_icon_path = to_portable_plugin_path(pending_icon, updated)
            if was_creating:
                if cover_source == "url":
                    save_remote_game_cover(updated, create_only=True)
                elif cover_source == "local" and pending_local is not None:
                    result = set_custom_game_cover(updated, pending_local, create_only=True)
                    if result is None:
                        raise CoverDownloadError("Could not read selected local cover image")
                else:
                    plugin_registry.save_plugin(
                        updated,
                        app_config=config,
                        create_only=True,
                    )
                return updated
            if cover_source == "url":
                if cover_changed:
                    save_remote_game_cover(updated)
                else:
                    plugin_registry.save_plugin(updated)
            elif cover_source == "local":
                if pending_local is not None:
                    result = set_custom_game_cover(updated, pending_local)
                    if result is None:
                        raise CoverDownloadError("Could not read selected local cover image")
                elif custom_cleared:
                    reset_game_cover(updated)
                else:
                    plugin_registry.save_plugin(updated)
            else:
                if previous.custom_cover_path:
                    reset_game_cover(updated)
                else:
                    plugin_registry.save_plugin(updated)
                    if cover_changed:
                        refresh_game_cover(updated)
            return updated

        def _finish_saving() -> bool:
            self._finish_save_op(save_op_id)
            if self._disposed or generation != self._generation:
                return False
            self._update_save_button_sensitivity()
            self._rebuild_overflow_menu()
            return True

        def _on_error(error: Exception) -> None:
            if not _finish_saving():
                return
            if isinstance(error, CoverTooLargeError):
                message = translate(
                    "ui.game_config.general.cover_url_too_large",
                    limit=MAX_COVER_BYTES // (1024 * 1024),
                )
            elif isinstance(error, CoverDownloadError):
                message = translate("ui.game_config.general.cover_url_failed")
            elif isinstance(error, InvalidGameIconError):
                message = translate("ui.game_config.general.game_icon_failed")
            elif self._overlay_error:
                message = translate(
                    "ui.game_config.advanced.overlay_corrupt_banner",
                    error=self._overlay_error,
                )
            elif isinstance(error, ValueError):
                message = str(error)
            else:
                message = translate("ui.game_config.save_failed_toast")
            self.banner.set_title(message)
            self.banner.set_revealed(True)
            self._show_toast(message)

        def _on_saved(saved_plugin: BaseGamePlugin) -> None:
            if not _finish_saving():
                return
            created_cb = self._on_created_cb if was_creating else None
            if was_creating:
                self._creating = False
                self._on_created_cb = None
                self.new_game_group.set_visible(False)
                self.more_btn.set_visible(True)
                self.open_yaml_btn.set_sensitive(True)
                self._set_save_button_mode(creating=False)
                self.archive_transforms_group.reeval_btn.set_sensitive(True)
            self._plugin = replace(saved_plugin)
            self._pending_local_cover = None
            self._custom_cover_cleared = False
            self._draft_icon_path = saved_plugin.custom_icon_path
            self._initial_snapshot = self._snapshot()
            self._refresh_cover_rows()
            self._refresh_icon_row()
            self._populate_capabilities_summary(saved_plugin)
            self._update_header_title()
            self._load_overlay_metadata_async(saved_plugin.domain_name)

            if hasattr(self.window, "_rebuild_launch_target_menu"):
                self.window._rebuild_launch_target_menu(saved_plugin.domain_name)
            if hasattr(self.window, "_refresh_game_banner"):
                self.window._refresh_game_banner(saved_plugin.game_id)

            if self._on_saved_cb is not None:
                self._on_saved_cb(saved_plugin)
            if created_cb is not None:
                created_cb(saved_plugin)

            if deployment_changed or staging_changed:
                from dunamodmanager.core.events import LibraryRootsChanged, event_bus

                event_bus.publish(LibraryRootsChanged())

            def _after_cover(texture: Gdk.Texture | None = None) -> None:
                if self._disposed or generation != self._generation:
                    return
                if cover_source == "url" and texture is None:
                    self._show_toast(translate("ui.game_config.general.cover_preview_failed"))
                elif was_creating:
                    self._show_toast(
                        translate(
                            "ui.preferences.dialogs.custom_game.added_toast",
                            name=saved_plugin.display_name,
                        )
                    )
                else:
                    self._show_toast(
                        translate(
                            "ui.game_config.saved_toast",
                            name=saved_plugin.display_name,
                        )
                    )

                if deployment_changed and saved_plugin.deployment_root is not None:
                    dep_root = saved_plugin.deployment_root
                    parent_win = self._parent_window() or self.window
                    check_and_prompt_secondary_staging(
                        parent_window=parent_win,
                        plugin=saved_plugin,
                        game_path=dep_root,
                        on_complete=lambda: trigger_game_scan(
                            parent_win, self.manager, saved_plugin.domain_name, dep_root
                        ),
                    )

                if (close_after and not (was_creating and created_cb is not None)) or (
                    was_creating and created_cb is None
                ):
                    self._close_immediately()

            if cover_changed:
                self._load_plugin_cover_preview(saved_plugin, _after_cover)
            else:
                _after_cover()

        try:
            run_in_background(_task, _on_saved, _on_error)
        except Exception:
            _finish_saving()
            raise

    def _close_immediately(self) -> None:
        self.invalidate()
        self.banner.set_revealed(False)
        if self._on_close_cb is not None:
            self._on_close_cb()

    def request_close(self) -> bool:
        """Close the editor, prompting first when unsaved changes exist.

        Returns True if closed immediately, False if awaiting user confirmation.
        """
        if self._saving or self._reevaluating:
            return False
        if not self.is_dirty():
            self._close_immediately()
            return True
        if self._prompting_discard:
            return False

        self._prompting_discard = True
        dialog = Adw.AlertDialog.new(
            translate("ui.game_config.unsaved_changes_heading"),
            translate("ui.game_config.unsaved_changes_body"),
        )
        dialog.set_body_use_markup(False)
        can_save = not self._creating or self.save_btn.get_sensitive()
        dialog.add_response("cancel", translate("ui.common.cancel"))
        dialog.add_response("discard", translate("ui.game_config.discard_button"))
        if can_save:
            dialog.add_response("save", translate("ui.common.save"))
            dialog.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_response_appearance("discard", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def _on_response(_dlg: Any, response: str) -> None:
            self._prompting_discard = False
            if self._disposed:
                return
            if response == "discard":
                self._close_immediately()
            elif response == "save":
                self._on_save(close_after=True)

        dialog.connect("response", _on_response)
        dialog.present(self._parent_window())
        return False

    # ── Overflow Menu Actions ────────────────────────────────────────────────

    def _on_open_yaml(self) -> None:
        if self._plugin is None or self._saving:
            return
        plugin = plugin_registry.find_plugin(self._plugin.domain_name) or self._plugin
        generation = self._generation

        def _task() -> Path:
            loader = plugin_registry.overlay_loader
            existing = (
                loader.find_user_overlay_path(plugin.domain_name)
                if hasattr(loader, "find_user_overlay_path")
                else None
            )
            if existing is not None and os.path.lexists(existing):
                return existing
            return plugin_registry.save_plugin(plugin)

        def _done(cfg_path: Path) -> None:
            if self._disposed or generation != self._generation:
                return
            if os.path.lexists(cfg_path):
                reveal_in_file_manager(cfg_path)

        def _error(err: Exception) -> None:
            if self._disposed or generation != self._generation:
                return
            logger.warning("Failed opening game YAML config: %s", err)
            if self._overlay_error:
                message = translate(
                    "ui.game_config.advanced.overlay_corrupt_banner",
                    error=self._overlay_error,
                )
            else:
                message = translate("ui.game_config.save_failed_toast")
            self._show_toast(message)

        run_in_background(_task, _done, _error)

    def _on_view_effective_yaml(self) -> None:
        if self._plugin is None or self._saving:
            return
        draft_plugin = self._collect_plugin(self._plugin)
        dlg = EffectivePluginYamlDialog(
            parent=self._parent_window(),
            plugin=draft_plugin,
        )
        dlg.present()

    def _on_open_schema_docs(self) -> None:
        WikiHelpWindow.open(
            transient_for=self._parent_window(),
            initial_file="Game-Config-Schema.md",
        )

    def _on_test_transforms(self) -> None:
        if self._plugin is None or self._saving:
            return
        draft_plugin = self._collect_plugin(self._plugin)
        dlg = ArchiveTransformTesterDialog(
            parent=self._parent_window(),
            manager=self.manager,
            plugin=draft_plugin,
            draft_rules=self._working_transforms,
        )
        dlg.present()

    def _on_reevaluate_mods(self) -> None:
        if self._plugin is None or self._saving or self._reevaluating:
            return
        if self.is_dirty():
            self._show_toast(translate("ui.game_config.transforms.reeval_save_first_toast"))
            return
        service = getattr(self.manager, "staging_recipe_service", None)
        if service is None or not hasattr(service, "reevaluate_auto_transformed_mods"):
            return

        domain = self._plugin.domain_name
        display_name = self._plugin.display_name
        generation = self._generation

        dialog = Adw.AlertDialog.new(
            translate("ui.game_config.transforms.reeval_confirm_heading"),
            translate("ui.game_config.transforms.reeval_confirm_body", game=display_name),
        )
        dialog.set_body_use_markup(False)
        dialog.add_response("cancel", translate("ui.common.cancel"))
        dialog.add_response("reeval", translate("ui.game_config.transforms.reeval_confirm_btn"))
        dialog.set_response_appearance("reeval", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def _on_response(_dlg: Any, response: str) -> None:
            if response != "reeval" or self._disposed or generation != self._generation:
                return
            if self._reevaluating or self._saving:
                return
            reeval_op_id = self._start_reeval_op()
            self.archive_transforms_group.reeval_btn.set_sensitive(False)
            self.save_btn.set_sensitive(False)
            self._rebuild_overflow_menu()

            def _finish_reeval() -> bool:
                self._finish_reeval_op(reeval_op_id)
                if self._disposed or generation != self._generation:
                    return False
                self.archive_transforms_group.reeval_btn.set_sensitive(True)
                self.save_btn.set_sensitive(not self._saving)
                self._rebuild_overflow_menu()
                return True

            def _task() -> ArchiveTransformReevaluationSummary:
                return service.reevaluate_auto_transformed_mods(domain)

            def _done(summary: ArchiveTransformReevaluationSummary) -> None:
                if not _finish_reeval():
                    return
                skipped = summary.skipped_missing_archive + summary.failed
                if skipped > 0:
                    self._show_toast(
                        translate(
                            "ui.game_config.transforms.reeval_done_skipped_toast",
                            evaluated=summary.evaluated,
                            updated=summary.updated,
                            unchanged=summary.unchanged,
                            skipped=skipped,
                        )
                    )
                else:
                    self._show_toast(
                        translate(
                            "ui.game_config.transforms.reeval_done_toast",
                            evaluated=summary.evaluated,
                            updated=summary.updated,
                            unchanged=summary.unchanged,
                        )
                    )

            def _error(err: Exception) -> None:
                if not _finish_reeval():
                    return
                logger.warning("Failed re-evaluating staged mods for %s: %s", domain, err)
                self._show_toast(translate("ui.game_config.transforms.reeval_failed_toast"))

            try:
                run_in_background(_task, _done, _error)
            except Exception:
                _finish_reeval()
                raise

        dialog.connect("response", _on_response)
        dialog.present(self._parent_window())

    def _on_reset_proton_prompts(self) -> None:
        if self._plugin is None or self._saving or self._reevaluating:
            return
        domain = self._plugin.domain_name
        display_name = self._plugin.display_name
        game_id = self._plugin.game_id
        generation = self._generation

        def _task() -> BaseGamePlugin:
            current = replace(
                plugin_registry.find_plugin(domain) or self._plugin,  # type: ignore[arg-type]
                dismissed_framework_onboarding=False,
                ignored_dll_overrides=[],
            )
            plugin_registry.save_plugin(current)
            return current

        def _done(updated: BaseGamePlugin) -> None:
            if self._disposed or generation != self._generation:
                return
            if self._plugin is not None:
                self._plugin.dismissed_framework_onboarding = False
                self._plugin.ignored_dll_overrides = []
            self._rebuild_overflow_menu()
            if hasattr(self.window, "_refresh_framework_onboarding"):
                self.window._refresh_framework_onboarding(game_id)
            self._show_toast(
                translate("ui.game_config.menu.reset_prompts_toast", name=display_name)
            )

        run_in_background(
            _task,
            _done,
            lambda err: logger.warning("Failed resetting Proton prompts: %s", err),
        )

    def _confirm_reset_defaults(self) -> None:
        if self._plugin is None or self._saving or self._reevaluating or not self._is_bundled:
            return
        name = self._plugin.display_name
        dialog = Adw.AlertDialog.new(
            translate("ui.game_config.reset_defaults_heading", name=name),
            translate("ui.game_config.reset_defaults_body", name=name),
        )
        dialog.set_body_use_markup(False)
        dialog.add_response("cancel", translate("ui.common.cancel"))
        dialog.add_response("reset", translate("ui.game_config.reset_defaults_button"))
        dialog.set_response_appearance("reset", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def _on_response(_dlg: Any, response: str) -> None:
            if response == "reset" and not self._disposed:
                self._execute_reset_defaults()

        dialog.connect("response", _on_response)
        dialog.present(self._parent_window())

    def _execute_reset_defaults(self) -> None:
        if self._plugin is None or self._saving or self._reevaluating:
            return
        domain = self._plugin.domain_name
        keep_dep_root = self._plugin.deployment_root
        keep_stg_root = self._plugin.staging_root
        generation = self._generation
        reset_op_id = self._start_save_op()
        self.save_btn.set_sensitive(False)
        self._rebuild_overflow_menu()

        def _task() -> BaseGamePlugin | None:
            bundled_raw = plugin_registry.overlay_loader.load_bundled_raw(domain)
            if bundled_raw is None:
                return None
            restored = BaseGamePlugin.from_dict(bundled_raw)
            restored = replace(
                restored,
                deployment_root=keep_dep_root,
                staging_root=keep_stg_root,
            )
            # Atomically overwrite any corrupt or customized user overlay without deleting first.
            plugin_registry.save_plugin(restored, force_replace=True)
            return plugin_registry.find_plugin(domain) or restored

        def _done(restored: BaseGamePlugin | None) -> None:
            self._finish_save_op(reset_op_id)
            if self._disposed or generation != self._generation:
                return
            self.save_btn.set_sensitive(True)
            if restored is None:
                self._rebuild_overflow_menu()
                return
            current_tab = self.view_stack.get_visible_child_name() or "general"
            self.setup_game(restored, initial_tab=current_tab)
            if hasattr(self.window, "_rebuild_launch_target_menu"):
                self.window._rebuild_launch_target_menu(restored.domain_name)
            self._show_toast(
                translate("ui.game_config.reset_defaults_toast", name=restored.display_name)
            )

        def _error(err: Exception) -> None:
            self._finish_save_op(reset_op_id)
            if self._disposed or generation != self._generation:
                return
            self.save_btn.set_sensitive(True)
            self._rebuild_overflow_menu()
            logger.error("Failed resetting %s to bundled defaults: %s", domain, err)
            self._show_toast(translate("ui.game_config.save_failed_toast"))

        try:
            run_in_background(_task, _done, _error)
        except Exception:
            self._finish_save_op(reset_op_id)
            if not self._disposed and generation == self._generation:
                self.save_btn.set_sensitive(True)
                self._rebuild_overflow_menu()
            raise

    def confirm_delete_profile(self, plugin: BaseGamePlugin | None = None) -> None:
        """Prompt for game configuration removal from either game menu."""
        plugin = plugin or self._plugin
        if plugin is None or self._saving or self._prompting_removal or self._disposed:
            return
        self._prompting_removal = True
        dialog = Adw.AlertDialog.new(
            translate("ui.game_config.delete_confirm_heading", name=plugin.display_name),
            translate("ui.game_config.delete_confirm_body"),
        )
        dialog.set_body_use_markup(False)
        choices = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        staging = Gtk.CheckButton(label=translate("ui.game_config.delete_staging"))
        staging.set_tooltip_text(translate("ui.game_config.delete_staging_tooltip"))
        downloads = Gtk.CheckButton(label=translate("ui.game_config.delete_downloads"))
        downloads.set_tooltip_text(translate("ui.game_config.delete_downloads_tooltip"))
        deployed = Gtk.CheckButton(label=translate("ui.game_config.delete_deployed"))
        deployed.set_tooltip_text(translate("ui.game_config.delete_deployed_tooltip"))
        for choice in (staging, downloads, deployed):
            choices.append(choice)
        note = Gtk.Label(label=translate("ui.game_config.delete_confirm_note"))
        note.set_wrap(True)
        note.set_xalign(0.0)
        note.set_max_width_chars(44)
        note.add_css_class("dim-label")
        note.add_css_class("caption")
        note.set_margin_top(4)
        choices.append(note)
        dialog.set_extra_child(choices)
        dialog.add_response("cancel", translate("ui.common.cancel"))
        dialog.add_response("continue", translate("ui.game_config.delete_continue"))
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def _on_response(_dlg: Adw.AlertDialog, response: str) -> None:
            if response == "continue" and not self._disposed:
                self._confirm_database_removal(
                    plugin,
                    GameRemovalOptions(
                        staging=staging.get_active(),
                        downloads=downloads.get_active(),
                        deployed=deployed.get_active(),
                    ),
                )
            else:
                self._prompting_removal = False

        dialog.connect("response", _on_response)
        dialog.present(self._parent_window())

    def _confirm_database_removal(
        self, plugin: BaseGamePlugin, options: GameRemovalOptions
    ) -> None:
        body = translate("ui.game_config.delete_database_body", name=plugin.display_name)
        selected_items: list[str] = []
        if options.staging:
            selected_items.append(translate("ui.game_config.delete_staging"))
        if options.downloads:
            selected_items.append(translate("ui.game_config.delete_downloads"))
        if options.deployed:
            selected_items.append(translate("ui.game_config.delete_deployed"))
        if selected_items:
            body = f"{body}\n\n" + translate(
                "ui.game_config.delete_database_files_summary",
                items=", ".join(selected_items),
            )

        dialog = Adw.AlertDialog.new(
            translate("ui.game_config.delete_database_heading"),
            body,
        )
        dialog.set_body_use_markup(False)
        dialog.add_response("cancel", translate("ui.common.cancel"))
        dialog.add_response("keep", translate("ui.game_config.delete_database_keep"))
        dialog.add_response("prune", translate("ui.game_config.delete_database_prune"))
        for response in ("keep", "prune"):
            dialog.set_response_appearance(response, Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def _on_response(_dlg: Adw.AlertDialog, response: str) -> None:
            self._prompting_removal = False
            if response in ("keep", "prune") and not self._disposed:
                self._execute_delete_profile(
                    plugin, replace(options, prune_database=response == "prune")
                )

        dialog.connect("response", _on_response)
        dialog.present(self._parent_window())

    def _execute_delete_profile(self, plugin: BaseGamePlugin, options: GameRemovalOptions) -> None:
        manager = self.manager
        window = self.window
        if self._saving or manager is None:
            return
        domain = plugin.domain_name
        task_id = f"remove-game:{domain}"
        self._removing_profile = True
        delete_op_id = self._start_save_op()
        self.save_btn.set_sensitive(False)
        self._rebuild_overflow_menu()
        if hasattr(window, "start_batch_task"):
            window.start_batch_task(
                task_id,
                translate("ui.game_config.deleting_profile_task", name=plugin.display_name),
            )

        def _finish_batch_task(summary: str, *, success: bool) -> None:
            if self._disposed:
                if hasattr(window, "remove_batch_task"):
                    window.remove_batch_task(task_id)
            elif hasattr(window, "finish_batch_task"):
                window.finish_batch_task(task_id, summary, success=success)
            elif hasattr(window, "remove_batch_task"):
                window.remove_batch_task(task_id)

        def _task() -> bool:
            return manager.remove_game(domain, options)

        def _done(cleanup_complete: bool) -> None:
            self._removing_profile = False
            self._finish_save_op(delete_op_id)
            message = (
                translate("ui.game_config.deleted_profile_toast", name=plugin.display_name)
                if cleanup_complete
                else translate("ui.game_config.delete_cleanup_incomplete", name=plugin.display_name)
            )
            _finish_batch_task(message, success=cleanup_complete)
            if self._disposed:
                return
            self.save_btn.set_sensitive(True)
            self._show_toast(message)
            matches_loaded = self._plugin is not None and self._plugin.domain_name == domain
            if matches_loaded:
                self.invalidate()
                self.banner.set_revealed(False)
            if self._on_deleted_cb is not None:
                self._on_deleted_cb(domain)
            elif self._on_close_cb is not None:
                self._on_close_cb()
            if matches_loaded:
                self._plugin = None
                self._is_bundled = False
                self._has_user_overrides = False
                self._update_header_title()
            self._rebuild_overflow_menu()

        def _error(err: Exception) -> None:
            self._removing_profile = False
            self._finish_save_op(delete_op_id)
            if isinstance(err, GameDownloadInProgressError):
                message = translate("ui.game_config.delete_downloads_busy")
            else:
                logger.error("Failed deleting game configuration %s: %s", domain, err)
                message = translate("ui.game_config.delete_failed_toast", name=plugin.display_name)
            _finish_batch_task(message, success=False)
            if self._disposed:
                return
            self.save_btn.set_sensitive(True)
            self._rebuild_overflow_menu()
            self._show_toast(message)

        try:
            run_in_background(_task, _done, _error)
        except Exception:
            self._removing_profile = False
            self._finish_save_op(delete_op_id)
            if not self._disposed:
                self.save_btn.set_sensitive(True)
                self._rebuild_overflow_menu()
            raise
